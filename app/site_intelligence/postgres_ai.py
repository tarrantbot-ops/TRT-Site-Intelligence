"""Durable Postgres job adapter for Site Intelligence AI drafts."""

from __future__ import annotations

import copy
import hashlib
import json
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Iterator
from uuid import UUID, uuid4

from psycopg import Connection, sql
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool

from .ai import AIJobCreate
from .errors import SiteIntelligenceError, not_found
from .postgres_repository import SCHEMA, PostgresSiteIntelligenceRepository, _uuid


def _iso(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).isoformat()
    return value


def _digest(value: Any) -> str:
    if hasattr(value, "model_dump"):
        value = value.model_dump(mode="json")
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    ).hexdigest()


class PostgresAIJobRepository:
    def __init__(
        self,
        *,
        domain_repository: PostgresSiteIntelligenceRepository,
        pool: ConnectionPool | None = None,
    ) -> None:
        self.domain_repository = domain_repository
        self.pool = pool or domain_repository.pool
        self.assert_ready()

    @contextmanager
    def _connection(self) -> Iterator[Connection]:
        with self.pool.connection() as connection:
            with connection.transaction():
                yield connection

    def assert_ready(self) -> dict[str, bool]:
        with self.pool.connection() as connection:
            row = connection.execute(
                """
                SELECT to_regclass(%s) IS NOT NULL AS jobs_ready,
                       to_regclass(%s) IS NOT NULL AS ai_ready,
                       to_regclass(%s) IS NOT NULL AS evidence_ready
                """,
                (
                    f"{SCHEMA}.si_jobs",
                    f"{SCHEMA}.si_ai_interpretations",
                    f"{SCHEMA}.si_evidence",
                ),
            ).fetchone()
        result = dict(row or {})
        if not result or not all(result.values()):
            raise RuntimeError("Site Intelligence AI job schema is not ready")
        return result

    @staticmethod
    def _lock(connection: Connection, key: str) -> None:
        connection.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", (key,))

    @staticmethod
    def _job(row: dict[str, Any]) -> dict[str, Any]:
        return {
            "job_id": str(row["job_id"]),
            "project_id": row["project_id"],
            "job_type": row["job_type"],
            "resource_type": row["resource_type"],
            "resource_id": str(row["resource_id"]),
            "state": row["state"],
            "attempt_count": int(row["attempt_count"]),
            "retryable": row["state"] == "retry_wait",
            "safe_error": copy.deepcopy(row.get("safe_error")),
            "result": copy.deepcopy(row.get("result")),
            "requested_by": row["requested_by"],
            "created_at": _iso(row["created_at"]),
            "updated_at": _iso(row["updated_at"]),
            "started_at": _iso(row.get("started_at")),
            "completed_at": _iso(row.get("completed_at")),
        }

    def _evidence(
        self,
        connection: Connection,
        project_id: str,
        observation_id: UUID,
        requested_ids: list[UUID],
    ) -> list[dict[str, Any]]:
        rows = connection.execute(
            """
            SELECT e.evidence_id,e.evidence_type,e.original_name,e.mime_type,
                   e.bytes,e.sha256,e.object_key,e.captured_at
            FROM si_observation_evidence oe
            JOIN si_evidence e
              ON e.project_id=oe.project_id AND e.evidence_id=oe.evidence_id
            WHERE oe.project_id=%s AND oe.observation_id=%s
            ORDER BY e.evidence_id
            """,
            (project_id, observation_id),
        ).fetchall()
        available = {row["evidence_id"]: row for row in rows}
        selected_ids = requested_ids or list(available)
        if not selected_ids:
            raise SiteIntelligenceError(
                "ai_evidence_required",
                "Attach accepted evidence before requesting an AI draft",
                status_code=409,
            )
        if any(value not in available for value in selected_ids):
            raise not_found("Observation evidence")
        return [
            {
                "evidence_id": str(available[value]["evidence_id"]),
                "evidence_type": available[value]["evidence_type"],
                "original_name": available[value]["original_name"],
                "mime_type": available[value]["mime_type"],
                "bytes": int(available[value]["bytes"]),
                "sha256": available[value]["sha256"],
                "object_key": available[value]["object_key"],
                "captured_at": _iso(available[value]["captured_at"]),
            }
            for value in sorted(selected_ids, key=str)
        ]

    def enqueue_ai_job(
        self,
        project_id: str,
        observation_id: UUID | str,
        actor: str,
        request: AIJobCreate,
    ) -> dict[str, Any]:
        selected_id = _uuid(observation_id, "Observation ID")
        request_payload = request.model_dump(mode="json")
        with self._connection() as connection:
            observation = connection.execute(
                "SELECT observation_id FROM si_observations WHERE project_id=%s AND observation_id=%s",
                (project_id, selected_id),
            ).fetchone()
            if not observation:
                raise not_found("Observation")
            evidence = self._evidence(
                connection,
                project_id,
                selected_id,
                list(request.evidence_ids),
            )
            evidence_set_sha256 = _digest(
                [{"evidence_id": item["evidence_id"], "sha256": item["sha256"]} for item in evidence]
            )
            normalized = {
                "observation_id": str(selected_id),
                "pipeline_version": request.pipeline_version,
                "tasks": sorted(request.tasks),
                "evidence_ids": [item["evidence_id"] for item in evidence],
                "evidence_set_sha256": evidence_set_sha256,
            }
            request_sha = _digest(normalized)
            operation_key = f"ai-operation:{request.client_operation_id}"
            deterministic_key = f"ai:{selected_id}:{request.pipeline_version}:{evidence_set_sha256}"
            self._lock(connection, f"{project_id}:{operation_key}")
            prior_operation = connection.execute(
                """
                SELECT * FROM si_jobs
                WHERE project_id=%s AND job_type='ai_interpretation'
                  AND request_payload->>'client_operation_id'=%s
                FOR UPDATE
                """,
                (project_id, str(request.client_operation_id)),
            ).fetchone()
            if prior_operation:
                if prior_operation["request_sha256"] != request_sha:
                    raise SiteIntelligenceError(
                        "idempotency_conflict",
                        "This AI operation ID was reused with different inputs",
                        status_code=409,
                    )
                return self._job(prior_operation)
            self._lock(connection, f"{project_id}:{deterministic_key}")
            prior = connection.execute(
                "SELECT * FROM si_jobs WHERE project_id=%s AND idempotency_key=%s FOR UPDATE",
                (project_id, deterministic_key),
            ).fetchone()
            if prior:
                return self._job(prior)
            job_id = uuid4()
            row = connection.execute(
                """
                INSERT INTO si_jobs(
                  job_id,project_id,job_type,resource_type,resource_id,
                  idempotency_key,request_sha256,request_payload,state,requested_by
                ) VALUES (%s,%s,'ai_interpretation','observation',%s,%s,%s,%s::jsonb,'queued',%s)
                RETURNING *
                """,
                (
                    job_id,
                    project_id,
                    selected_id,
                    deterministic_key,
                    request_sha,
                    Jsonb({**request_payload, **normalized}),
                    actor,
                ),
            ).fetchone()
            return self._job(row)

    def claim_ai_job(self, project_id: str, job_id: UUID | str) -> dict[str, Any] | None:
        with self._connection() as connection:
            row = connection.execute(
                """
                UPDATE si_jobs SET state='running',attempt_count=attempt_count+1,
                       started_at=clock_timestamp(),safe_error=NULL,next_attempt_at=NULL
                WHERE project_id=%s AND job_id=%s AND job_type='ai_interpretation'
                  AND state IN ('queued','retry_wait')
                  AND (next_attempt_at IS NULL OR next_attempt_at<=clock_timestamp())
                RETURNING *
                """,
                (project_id, _uuid(job_id, "AI job ID")),
            ).fetchone()
            return self._job(row) if row else None

    def ai_job_input(self, project_id: str, job_id: UUID | str) -> dict[str, Any]:
        with self.pool.connection() as connection:
            row = connection.execute(
                "SELECT * FROM si_jobs WHERE project_id=%s AND job_id=%s AND job_type='ai_interpretation'",
                (project_id, _uuid(job_id, "AI job ID")),
            ).fetchone()
            if not row:
                raise not_found("AI job")
            payload = dict(row["request_payload"] or {})
            evidence_ids = [_uuid(value, "Evidence ID") for value in payload.get("evidence_ids") or []]
            evidence = self._evidence(connection, project_id, row["resource_id"], evidence_ids)
        observation = self.domain_repository.get_observation(project_id, row["resource_id"])
        return {
            "job_id": str(row["job_id"]),
            "project_id": project_id,
            "observation": observation,
            "evidence": evidence,
            "evidence_set_sha256": payload["evidence_set_sha256"],
            "request": {
                "pipeline_version": payload["pipeline_version"],
                "tasks": list(payload.get("tasks") or []),
            },
        }

    def complete_ai_job(
        self,
        project_id: str,
        job_id: UUID | str,
        provider_payload: dict[str, Any],
    ) -> dict[str, Any]:
        selected_job_id = _uuid(job_id, "AI job ID")
        with self.pool.connection() as connection:
            row = connection.execute(
                "SELECT resource_id FROM si_jobs WHERE project_id=%s AND job_id=%s AND job_type='ai_interpretation'",
                (project_id, selected_job_id),
            ).fetchone()
        if not row:
            raise not_found("AI job")
        draft = self.domain_repository.record_ai_interpretation(
            project_id,
            row["resource_id"],
            provider_payload,
        )
        with self._connection() as connection:
            updated = connection.execute(
                """
                UPDATE si_jobs SET state='complete',result=%s::jsonb,
                       completed_at=clock_timestamp(),safe_error=NULL
                WHERE project_id=%s AND job_id=%s AND job_type='ai_interpretation'
                RETURNING *
                """,
                (
                    Jsonb({
                        "observation_id": str(row["resource_id"]),
                        "ai_interpretation_id": draft["ai_interpretation_id"],
                        "authority_state": "ai_draft_unverified",
                    }),
                    project_id,
                    selected_job_id,
                ),
            ).fetchone()
            return self._job(updated)

    def fail_ai_job(
        self,
        project_id: str,
        job_id: UUID | str,
        *,
        code: str,
        message: str,
        retryable: bool,
    ) -> None:
        safe_error = {
            "code": str(code or "ai_processing_failed")[:120],
            "message": str(message or "AI draft processing failed")[:1000],
            "retryable": bool(retryable),
        }
        with self._connection() as connection:
            row = connection.execute(
                """
                SELECT attempt_count FROM si_jobs
                WHERE project_id=%s AND job_id=%s AND job_type='ai_interpretation'
                FOR UPDATE
                """,
                (project_id, _uuid(job_id, "AI job ID")),
            ).fetchone()
            if not row:
                return
            retry = bool(retryable and int(row["attempt_count"]) < 5)
            safe_error["retryable"] = retry
            retry_delay_seconds = min(900, 30 * (2 ** max(0, int(row["attempt_count"]) - 1)))
            connection.execute(
                """
                UPDATE si_jobs SET state=%s,safe_error=%s::jsonb,
                       next_attempt_at=CASE WHEN %s THEN clock_timestamp()+(%s * interval '1 second') ELSE NULL END,
                       completed_at=CASE WHEN %s THEN NULL ELSE clock_timestamp() END
                WHERE project_id=%s AND job_id=%s AND job_type='ai_interpretation'
                """,
                (
                    "retry_wait" if retry else "failed",
                    Jsonb(safe_error),
                    retry,
                    retry_delay_seconds,
                    retry,
                    project_id,
                    _uuid(job_id, "AI job ID"),
                ),
            )

    def get_ai_job(self, project_id: str, job_id: UUID | str) -> dict[str, Any]:
        with self.pool.connection() as connection:
            row = connection.execute(
                "SELECT * FROM si_jobs WHERE project_id=%s AND job_id=%s AND job_type='ai_interpretation'",
                (project_id, _uuid(job_id, "AI job ID")),
            ).fetchone()
        if not row:
            raise not_found("AI job")
        return self._job(row)

    def ready_ai_jobs(self, *, limit: int = 100) -> list[dict[str, Any]]:
        with self.pool.connection() as connection:
            rows = connection.execute(
                """
                SELECT * FROM si_jobs WHERE job_type='ai_interpretation'
                  AND state IN ('queued','retry_wait')
                  AND (next_attempt_at IS NULL OR next_attempt_at<=clock_timestamp())
                ORDER BY created_at LIMIT %s
                """,
                (max(1, min(int(limit), 1000)),),
            ).fetchall()
        return [self._job(row) for row in rows]


__all__ = ["PostgresAIJobRepository"]
