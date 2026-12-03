"""Postgres state machine for immutable Site Intelligence report jobs."""

from __future__ import annotations

import copy
import hashlib
import json
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Iterator
from uuid import UUID, uuid4

from psycopg import Connection
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool

from .errors import SiteIntelligenceError, not_found
from .postgres_repository import SCHEMA, _uuid
from .reports import ReportCreate


def _iso(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).isoformat()
    return value


def _digest(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    ).hexdigest()


class PostgresReportRepository:
    def __init__(self, *, pool: ConnectionPool) -> None:
        self.pool = pool
        self.assert_ready()

    @contextmanager
    def _connection(self) -> Iterator[Connection]:
        with self.pool.connection() as connection:
            with connection.transaction():
                yield connection

    def assert_ready(self) -> dict[str, bool]:
        with self.pool.connection() as connection:
            row = connection.execute(
                "SELECT to_regclass(%s) IS NOT NULL AS reports_ready, to_regclass(%s) IS NOT NULL AS jobs_ready",
                (f"{SCHEMA}.si_reports", f"{SCHEMA}.si_jobs"),
            ).fetchone()
        result = dict(row or {})
        if not result or not all(result.values()):
            raise RuntimeError("Site Intelligence report/job schema is not ready")
        return result

    @staticmethod
    def _lock(connection: Connection, key: str) -> None:
        connection.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", (key,))

    @staticmethod
    def _job(row: dict[str, Any] | None) -> dict[str, Any] | None:
        if not row:
            return None
        return {
            "job_id": str(row["job_id"]),
            "project_id": row["project_id"],
            "state": row["state"],
            "attempt_count": int(row["attempt_count"]),
            "retryable": row["state"] == "retry_wait",
            "safe_error": copy.deepcopy(row.get("safe_error")),
            "result": copy.deepcopy(row.get("result")),
            "created_at": _iso(row["created_at"]),
            "updated_at": _iso(row["updated_at"]),
            "started_at": _iso(row.get("started_at")),
            "completed_at": _iso(row.get("completed_at")),
        }

    @classmethod
    def _report(cls, row: dict[str, Any], job: dict[str, Any] | None = None) -> dict[str, Any]:
        return {
            "report_id": str(row["report_id"]),
            "project_id": row["project_id"],
            "report_type": row["report_type"],
            "version": int(row["version"]),
            "state": row["state"],
            "snapshot": copy.deepcopy(row["snapshot"]),
            "snapshot_sha256": row["snapshot_sha256"],
            "template_version": row["template_version"],
            "published_relative_path": row["published_relative_path"],
            "pdf_sha256": row["pdf_sha256"],
            "pdf_bytes": row["pdf_bytes"],
            "page_count": row["page_count"],
            "milestone_code": row["milestone_code"],
            "created_by": row["created_by"],
            "created_at": _iso(row["created_at"]),
            "updated_at": _iso(row["updated_at"]),
            "published_at": _iso(row["published_at"]),
            "job": cls._job(job),
        }

    def _get_rows(
        self,
        connection: Connection,
        project_id: str,
        report_id: UUID | str,
    ) -> tuple[dict[str, Any], dict[str, Any] | None]:
        selected_id = _uuid(report_id, "Report ID")
        report = connection.execute(
            "SELECT * FROM si_reports WHERE project_id=%s AND report_id=%s",
            (project_id, selected_id),
        ).fetchone()
        if not report:
            raise not_found("Site Intelligence report")
        job = connection.execute(
            """
            SELECT * FROM si_jobs WHERE project_id=%s AND job_type='report_publish'
              AND resource_id=%s ORDER BY created_at DESC LIMIT 1
            """,
            (project_id, selected_id),
        ).fetchone()
        return report, job

    def enqueue_report(
        self,
        project_id: str,
        actor: str,
        request: ReportCreate,
        snapshot: dict[str, Any],
    ) -> dict[str, Any]:
        selected_id = _uuid(request.report_id, "Report ID")
        snapshot_sha = str(snapshot["snapshot_sha256"])
        request_payload = request.model_dump(mode="json")
        normalized = {
            "report_id": str(selected_id),
            "report_type": request.report_type,
            "snapshot_sha256": snapshot_sha,
        }
        # Idempotency is the caller's immutable request, not the wall-clock
        # timestamp inside a freshly materialized snapshot. A replay returns
        # the first frozen version even if current project state has moved on.
        request_sha = _digest(request_payload)
        idempotency_key = f"report:{request.client_operation_id}"
        with self._connection() as connection:
            self._lock(connection, f"{project_id}:{idempotency_key}")
            prior = connection.execute(
                "SELECT * FROM si_jobs WHERE project_id=%s AND idempotency_key=%s FOR UPDATE",
                (project_id, idempotency_key),
            ).fetchone()
            if prior:
                if prior["request_sha256"] != request_sha:
                    raise SiteIntelligenceError(
                        "idempotency_conflict",
                        "This report operation ID was reused with different frozen inputs",
                        status_code=409,
                    )
                report, job = self._get_rows(connection, project_id, prior["resource_id"])
                return self._report(report, job)
            conflict = connection.execute(
                "SELECT * FROM si_reports WHERE report_id=%s",
                (selected_id,),
            ).fetchone()
            if conflict:
                raise SiteIntelligenceError(
                    "resource_id_conflict",
                    "This report ID is already in use",
                    status_code=409,
                )
            self._lock(connection, f"report-version:{project_id}:{request.report_type}")
            version = connection.execute(
                "SELECT COALESCE(max(version),0)+1 AS version FROM si_reports WHERE project_id=%s AND report_type=%s",
                (project_id, request.report_type),
            ).fetchone()["version"]
            report = connection.execute(
                """
                INSERT INTO si_reports(
                  report_id,project_id,report_type,version,state,snapshot,
                  snapshot_sha256,template_version,created_by
                ) VALUES (%s,%s,%s,%s,'frozen',%s::jsonb,%s,%s,%s)
                RETURNING *
                """,
                (
                    selected_id,
                    project_id,
                    request.report_type,
                    version,
                    Jsonb(snapshot),
                    snapshot_sha,
                    snapshot["template_version"],
                    actor,
                ),
            ).fetchone()
            job = connection.execute(
                """
                INSERT INTO si_jobs(
                  job_id,project_id,job_type,resource_type,resource_id,idempotency_key,
                  request_sha256,request_payload,state,requested_by
                ) VALUES (%s,%s,'report_publish','report',%s,%s,%s,%s::jsonb,'queued',%s)
                RETURNING *
                """,
                (
                    uuid4(),
                    project_id,
                    selected_id,
                    idempotency_key,
                    request_sha,
                    Jsonb({**request_payload, **normalized}),
                    actor,
                ),
            ).fetchone()
            return self._report(report, job)

    def claim_report_job(self, project_id: str, report_id: UUID | str) -> dict[str, Any] | None:
        selected_id = _uuid(report_id, "Report ID")
        with self._connection() as connection:
            job = connection.execute(
                """
                UPDATE si_jobs SET state='running',attempt_count=attempt_count+1,
                       started_at=clock_timestamp(),safe_error=NULL,next_attempt_at=NULL
                WHERE project_id=%s AND job_type='report_publish' AND resource_id=%s
                  AND state IN ('queued','retry_wait')
                  AND (next_attempt_at IS NULL OR next_attempt_at<=clock_timestamp())
                RETURNING *
                """,
                (project_id, selected_id),
            ).fetchone()
            if not job:
                return None
            report = connection.execute(
                "UPDATE si_reports SET state='rendering' WHERE project_id=%s AND report_id=%s RETURNING *",
                (project_id, selected_id),
            ).fetchone()
            return self._report(report, job)

    def complete_report(
        self,
        project_id: str,
        report_id: UUID | str,
        receipt: dict[str, Any],
    ) -> dict[str, Any]:
        selected_id = _uuid(report_id, "Report ID")
        with self._connection() as connection:
            report = connection.execute(
                """
                UPDATE si_reports SET state='published',published_relative_path=%s,
                  pdf_sha256=%s,pdf_bytes=%s,page_count=%s,milestone_code=%s,published_at=%s
                WHERE project_id=%s AND report_id=%s
                RETURNING *
                """,
                (
                    receipt["relative_path"],
                    receipt["sha256"],
                    receipt["bytes"],
                    receipt["page_count"],
                    receipt["milestone"],
                    receipt["published_at"],
                    project_id,
                    selected_id,
                ),
            ).fetchone()
            if not report:
                raise not_found("Site Intelligence report")
            job = connection.execute(
                """
                UPDATE si_jobs SET state='complete',result=%s::jsonb,
                  completed_at=clock_timestamp(),safe_error=NULL
                WHERE project_id=%s AND job_type='report_publish' AND resource_id=%s
                RETURNING *
                """,
                (Jsonb(receipt), project_id, selected_id),
            ).fetchone()
            return self._report(report, job)

    def fail_report(
        self,
        project_id: str,
        report_id: UUID | str,
        *,
        code: str,
        message: str,
        retryable: bool,
    ) -> None:
        selected_id = _uuid(report_id, "Report ID")
        safe_error = {
            "code": str(code or "report_publish_failed")[:120],
            "message": str(message or "Report publication failed")[:1000],
            "retryable": bool(retryable),
        }
        with self._connection() as connection:
            job = connection.execute(
                """
                SELECT attempt_count FROM si_jobs
                WHERE project_id=%s AND job_type='report_publish' AND resource_id=%s
                FOR UPDATE
                """,
                (project_id, selected_id),
            ).fetchone()
            if not job:
                return
            retry = bool(retryable and int(job["attempt_count"]) < 5)
            safe_error["retryable"] = retry
            retry_delay_seconds = min(900, 30 * (2 ** max(0, int(job["attempt_count"]) - 1)))
            connection.execute(
                "UPDATE si_reports SET state=%s WHERE project_id=%s AND report_id=%s",
                ("frozen" if retry else "failed", project_id, selected_id),
            )
            connection.execute(
                """
                UPDATE si_jobs SET state=%s,safe_error=%s::jsonb,
                  next_attempt_at=CASE WHEN %s THEN clock_timestamp()+(%s * interval '1 second') ELSE NULL END,
                  completed_at=CASE WHEN %s THEN NULL ELSE clock_timestamp() END
                WHERE project_id=%s AND job_type='report_publish' AND resource_id=%s
                """,
                (
                    "retry_wait" if retry else "failed",
                    Jsonb(safe_error),
                    retry,
                    retry_delay_seconds,
                    retry,
                    project_id,
                    selected_id,
                ),
            )

    def get_report(self, project_id: str, report_id: UUID | str) -> dict[str, Any]:
        with self.pool.connection() as connection:
            report, job = self._get_rows(connection, project_id, report_id)
            return self._report(report, job)

    def ready_reports(self, *, limit: int = 100) -> list[dict[str, Any]]:
        with self.pool.connection() as connection:
            rows = connection.execute(
                """
                SELECT r.project_id,r.report_id FROM si_reports r
                JOIN si_jobs j ON j.project_id=r.project_id AND j.resource_id=r.report_id
                WHERE j.job_type='report_publish' AND j.state IN ('queued','retry_wait')
                  AND (j.next_attempt_at IS NULL OR j.next_attempt_at<=clock_timestamp())
                ORDER BY j.created_at LIMIT %s
                """,
                (max(1, min(int(limit), 1000)),),
            ).fetchall()
        return [{"project_id": row["project_id"], "report_id": str(row["report_id"])} for row in rows]


__all__ = ["PostgresReportRepository"]
