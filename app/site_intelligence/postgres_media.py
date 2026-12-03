"""Durable upload-session and immutable evidence persistence for Postgres."""

from __future__ import annotations

import copy
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Iterator
from uuid import UUID

from psycopg import Connection, sql
from psycopg.errors import UniqueViolation
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool

from .errors import SiteIntelligenceError, not_found
from .postgres_repository import SCHEMA, _uuid


def _iso(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).isoformat()
    return value


class PostgresUploadSessionRepository:
    """Store upload intent and evidence acceptance in one isolated schema.

    ``mark_verified`` inserts the immutable ``si_evidence`` row in the same
    transaction that advances the upload receipt. A verified replay returns the
    original evidence rather than writing a second version.
    """

    def __init__(
        self,
        database_url: str | None = None,
        *,
        pool: ConnectionPool | None = None,
        min_pool_size: int = 1,
        max_pool_size: int = 4,
        open_timeout_seconds: float = 10,
    ) -> None:
        if pool is None and not str(database_url or "").strip():
            raise ValueError("Site Intelligence database URL or pool is required")
        self._owns_pool = pool is None
        self.pool = pool or ConnectionPool(
            conninfo=str(database_url),
            min_size=max(1, int(min_pool_size)),
            max_size=max(1, int(max_pool_size)),
            timeout=max(1.0, float(open_timeout_seconds)),
            kwargs={"row_factory": dict_row, "autocommit": False},
            configure=self._configure_connection,
            open=False,
            name="trt-site-intelligence-media",
        )
        if self._owns_pool:
            self.pool.open(wait=True, timeout=max(1.0, float(open_timeout_seconds)))
        self.assert_ready()

    @staticmethod
    def _configure_connection(connection: Connection) -> None:
        connection.execute(sql.SQL("SET search_path TO {}, public").format(sql.Identifier(SCHEMA)))
        connection.commit()

    def close(self) -> None:
        if self._owns_pool:
            self.pool.close()

    @contextmanager
    def _connection(self) -> Iterator[Connection]:
        with self.pool.connection() as connection:
            with connection.transaction():
                yield connection

    def assert_ready(self) -> dict[str, bool]:
        with self.pool.connection() as connection:
            row = connection.execute(
                """
                SELECT
                  to_regclass(%s) IS NOT NULL AS uploads_ready,
                  to_regclass(%s) IS NOT NULL AS evidence_ready,
                  EXISTS (
                    SELECT 1 FROM information_schema.columns
                    WHERE table_schema=%s AND table_name='si_uploads'
                      AND column_name='client_operation_id'
                  ) AS durable_intent_ready
                """,
                (
                    f"{SCHEMA}.si_uploads",
                    f"{SCHEMA}.si_evidence",
                    SCHEMA,
                ),
            ).fetchone()
        result = dict(row or {})
        if not result or not all(result.values()):
            raise RuntimeError("Site Intelligence upload/evidence schema is not ready")
        return result

    @staticmethod
    def _evidence(connection: Connection, project_id: str, upload_id: UUID | str) -> dict[str, Any] | None:
        row = connection.execute(
            """
            SELECT e.*, u.completed_at AS accepted_at
            FROM si_evidence e
            JOIN si_uploads u ON u.upload_id=e.upload_id AND u.project_id=e.project_id
            WHERE e.project_id=%s AND e.upload_id=%s
            """,
            (project_id, _uuid(upload_id, "Upload ID")),
        ).fetchone()
        if not row:
            return None
        return {
            "evidence_id": str(row["evidence_id"]),
            "project_id": row["project_id"],
            "evidence_type": row["evidence_type"],
            "original_name": row["original_name"],
            "mime_type": row["mime_type"],
            "bytes": int(row["bytes"]),
            "sha256": row["sha256"],
            "object_key": row["object_key"],
            "captured_at": _iso(row["captured_at"]),
            "captured_by": row["captured_by"],
            "accepted_at": _iso(row["accepted_at"]),
        }

    @classmethod
    def _session(cls, connection: Connection, row: dict[str, Any]) -> dict[str, Any]:
        session = {
            "upload_id": str(row["upload_id"]),
            "project_id": row["project_id"],
            "evidence_id": str(row["evidence_id"]),
            "client_operation_id": str(row["client_operation_id"]),
            "request_sha256": row["request_sha256"],
            "evidence_type": row["evidence_type"],
            "original_name": row["original_name"],
            "mime_type": row["expected_mime_type"],
            "bytes": int(row["expected_bytes"]),
            "sha256": row["expected_sha256"],
            "object_key": row["object_key"],
            "captured_at": _iso(row["captured_at"]),
            "created_by": row["created_by"],
            "status": row["status"],
            "expires_at": _iso(row["expires_at"]),
            "created_at": _iso(row["created_at"]),
            "updated_at": _iso(row["updated_at"]),
        }
        if row.get("rejection_reason"):
            session["rejection_reason"] = row["rejection_reason"]
        if row["status"] == "verified":
            evidence = cls._evidence(connection, row["project_id"], row["upload_id"])
            if not evidence:
                raise RuntimeError("verified Site Intelligence upload is missing immutable evidence")
            session["evidence"] = evidence
        return session

    @staticmethod
    def _select(
        connection: Connection,
        *,
        project_id: str,
        upload_id: UUID | str | None = None,
        client_operation_id: UUID | str | None = None,
        for_update: bool = False,
    ) -> dict[str, Any] | None:
        if upload_id is not None:
            predicate = "project_id=%s AND upload_id=%s"
            values = (project_id, _uuid(upload_id, "Upload ID"))
        elif client_operation_id is not None:
            predicate = "project_id=%s AND client_operation_id=%s"
            values = (project_id, _uuid(client_operation_id, "Client operation ID"))
        else:
            raise ValueError("upload_id or client_operation_id is required")
        return connection.execute(
            f"SELECT * FROM si_uploads WHERE {predicate}{' FOR UPDATE' if for_update else ''}",
            values,
        ).fetchone()

    def create(self, session: dict[str, Any]) -> dict[str, Any]:
        with self._connection() as connection:
            try:
                row = connection.execute(
                    """
                    INSERT INTO si_uploads(
                      upload_id, project_id, evidence_id, client_operation_id,
                      request_sha256, evidence_type, original_name, captured_at,
                      created_by, object_key, expected_mime_type, expected_bytes,
                      expected_sha256, status, expires_at, created_at
                    ) VALUES (
                      %s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'created',%s,%s
                    ) RETURNING *
                    """,
                    (
                        _uuid(session["upload_id"], "Upload ID"),
                        session["project_id"],
                        _uuid(session["evidence_id"], "Evidence ID"),
                        _uuid(session["client_operation_id"], "Client operation ID"),
                        session["request_sha256"],
                        session["evidence_type"],
                        session["original_name"],
                        session["captured_at"],
                        session["created_by"],
                        session["object_key"],
                        session["mime_type"],
                        session["bytes"],
                        session["sha256"],
                        session["expires_at"],
                        session["created_at"],
                    ),
                ).fetchone()
            except UniqueViolation as exc:
                raise SiteIntelligenceError(
                    "resource_id_conflict",
                    "This upload, evidence, or media operation ID is already in use",
                    status_code=409,
                ) from exc
            return self._session(connection, row)

    def renew(self, project_id, upload_id, expires_at):
        with self._connection() as connection:
            row = self._select(connection, project_id=project_id, upload_id=upload_id, for_update=True)
            if not row:
                raise not_found('Upload')
            if row['status'] == 'rejected' and row.get('rejection_reason') != 'expired':
                raise SiteIntelligenceError('upload_rejected', 'This upload was rejected', 409)
            if row['status'] != 'verified':
                row = connection.execute('''UPDATE si_uploads SET status='created', expires_at=%s,
                    rejection_reason=NULL, updated_at=clock_timestamp()
                    WHERE project_id=%s AND upload_id=%s RETURNING *''',
                    (expires_at,project_id,_uuid(upload_id,'Upload ID'))).fetchone()
            return self._session(connection,row)

    def get(self, project_id: str, upload_id: UUID | str) -> dict[str, Any] | None:
        with self.pool.connection() as connection:
            row = self._select(connection, project_id=project_id, upload_id=upload_id)
            return self._session(connection, row) if row else None

    def find_by_operation(
        self, project_id: str, client_operation_id: UUID | str
    ) -> dict[str, Any] | None:
        with self.pool.connection() as connection:
            row = self._select(
                connection,
                project_id=project_id,
                client_operation_id=client_operation_id,
            )
            return self._session(connection, row) if row else None

    def get_evidence(self, project_id: str, evidence_id: UUID | str) -> dict[str, Any]:
        with self.pool.connection() as connection:
            row = connection.execute(
                'SELECT upload_id FROM si_evidence WHERE project_id=%s AND evidence_id=%s',
                (project_id, _uuid(evidence_id, 'Evidence ID')),
            ).fetchone()
            evidence = self._evidence(connection, project_id, row['upload_id']) if row else None
        if not evidence:
            raise not_found('Evidence')
        return evidence

    def mark_verified(
        self,
        project_id: str,
        upload_id: UUID | str,
        evidence: dict[str, Any],
    ) -> dict[str, Any]:
        with self._connection() as connection:
            connection.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",
                (f"upload-complete:{project_id}:{upload_id}",),
            )
            row = self._select(
                connection,
                project_id=project_id,
                upload_id=upload_id,
                for_update=True,
            )
            if not row:
                raise not_found("Upload")
            if row["status"] == "verified":
                return self._session(connection, row)
            if row["status"] in {"rejected", "expired"}:
                raise SiteIntelligenceError(
                    "upload_rejected",
                    "This upload can no longer become accepted evidence",
                    status_code=409,
                )
            immutable_fields = {
                "evidence_id": str(row["evidence_id"]),
                "project_id": row["project_id"],
                "evidence_type": row["evidence_type"],
                "original_name": row["original_name"],
                "mime_type": row["expected_mime_type"],
                "bytes": int(row["expected_bytes"]),
                "sha256": row["expected_sha256"],
                "object_key": row["object_key"],
                "captured_at": _iso(row["captured_at"]),
                "captured_by": row["created_by"],
            }
            supplied = {key: evidence.get(key) for key in immutable_fields}
            if supplied != immutable_fields:
                raise SiteIntelligenceError(
                    "evidence_receipt_mismatch",
                    "Accepted evidence metadata does not match the server-created upload intent",
                    status_code=409,
                )
            connection.execute(
                """
                INSERT INTO si_evidence(
                  evidence_id, project_id, upload_id, evidence_type,
                  original_name, mime_type, bytes, sha256, object_key,
                  captured_at, captured_by
                ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                """,
                (
                    row["evidence_id"], row["project_id"], row["upload_id"],
                    row["evidence_type"], row["original_name"],
                    row["expected_mime_type"], row["expected_bytes"],
                    row["expected_sha256"], row["object_key"],
                    row["captured_at"], row["created_by"],
                ),
            )
            accepted_at = evidence.get("accepted_at") or datetime.now(timezone.utc).isoformat()
            updated = connection.execute(
                """
                UPDATE si_uploads
                SET status='verified', completed_at=%s,
                    server_metadata=%s::jsonb, rejection_reason=NULL
                WHERE project_id=%s AND upload_id=%s
                RETURNING *
                """,
                (
                    accepted_at,
                    Jsonb({
                        "accepted_at": accepted_at,
                        "verified_sha256": evidence["sha256"],
                        "verified_bytes": evidence["bytes"],
                        "verified_mime_type": evidence["mime_type"],
                    }),
                    project_id,
                    row["upload_id"],
                ),
            ).fetchone()
            return copy.deepcopy(self._session(connection, updated))

    def mark_rejected(self, project_id: str, upload_id: UUID | str, reason: str) -> None:
        safe_reason = str(reason or "rejected")[:500]
        with self._connection() as connection:
            row = self._select(
                connection,
                project_id=project_id,
                upload_id=upload_id,
                for_update=True,
            )
            if not row:
                raise not_found("Upload")
            if row["status"] == "verified":
                raise SiteIntelligenceError(
                    "evidence_is_immutable",
                    "Accepted Site Intelligence evidence cannot be rejected or replaced",
                    status_code=409,
                )
            connection.execute(
                """
                UPDATE si_uploads
                SET status='rejected', rejection_reason=%s,
                    completed_at=NULL, server_metadata=NULL
                WHERE project_id=%s AND upload_id=%s
                """,
                (safe_reason, project_id, row["upload_id"]),
            )


__all__ = ["PostgresUploadSessionRepository"]
