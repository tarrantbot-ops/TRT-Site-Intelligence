"""Durable PostgreSQL/PostGIS repository for TRT Site Intelligence.

The adapter implements the same domain contract as the test-only memory
repository while keeping raw coordinates, evidence links, pin revisions, AI
versions, human verifications, repair history, and lifecycle events in their
normalized append-only tables. Every public mutation is idempotent inside the
same database transaction as its domain writes.
"""

from __future__ import annotations

import copy
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Callable, Iterator
from uuid import UUID, uuid4

from psycopg import Connection, sql
from psycopg.errors import UniqueViolation
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool

from .ai import VerificationRequest, accept_provider_output, verify_draft
from .errors import SiteIntelligenceError, not_found
from .lifecycle import (
    ObservationEventCreate,
    RepairCreate,
    RepairEvidenceCreate,
    VerificationCreate,
    apply_event,
)
from .repository import OperationResult, payload_sha256
from .schemas import (
    Actor,
    ObservationCreate,
    ObservationEvidenceCreate,
    PinRevisionCreate,
    TrackPointBatch,
    WalkCreate,
    WalkEnd,
)


SCHEMA = "trt_site_intelligence"


def _iso(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).isoformat()
    return value


def _json_copy(value: Any) -> Any:
    return copy.deepcopy(value)


def _uuid(value: Any, resource: str) -> UUID:
    try:
        return UUID(str(value))
    except (TypeError, ValueError) as exc:
        raise SiteIntelligenceError(
            "invalid_resource_id",
            f"{resource} must be an approved Site Intelligence UUID",
            status_code=422,
        ) from exc


class PostgresSiteIntelligenceRepository:
    """Synchronous psycopg adapter used from FastAPI's worker thread pool."""

    def __init__(
        self,
        database_url: str,
        *,
        min_pool_size: int = 1,
        max_pool_size: int = 8,
        open_timeout_seconds: float = 10,
    ) -> None:
        if not str(database_url or "").strip():
            raise ValueError("Site Intelligence database URL is required")
        self.pool = ConnectionPool(
            conninfo=database_url,
            min_size=max(1, int(min_pool_size)),
            max_size=max(1, int(max_pool_size)),
            timeout=max(1.0, float(open_timeout_seconds)),
            kwargs={"row_factory": dict_row, "autocommit": False},
            configure=self._configure_connection,
            open=False,
            name="trt-site-intelligence",
        )
        self.pool.open(wait=True, timeout=max(1.0, float(open_timeout_seconds)))
        self.assert_ready()

    @staticmethod
    def _configure_connection(connection: Connection) -> None:
        connection.execute(sql.SQL("SET search_path TO {}, public").format(sql.Identifier(SCHEMA)))
        connection.commit()

    def close(self) -> None:
        self.pool.close()

    @contextmanager
    def _connection(self) -> Iterator[Connection]:
        with self.pool.connection() as connection:
            with connection.transaction():
                yield connection

    def assert_ready(self) -> dict[str, Any]:
        with self.pool.connection() as connection:
            row = connection.execute(
                """
                SELECT
                    current_database() AS database_name,
                    EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'postgis') AS postgis,
                    to_regnamespace(%s) IS NOT NULL AS schema_ready,
                    to_regclass(%s) IS NOT NULL AS observations_ready
                """,
                (SCHEMA, f"{SCHEMA}.si_observations"),
            ).fetchone()
        if not row or not row["postgis"] or not row["schema_ready"] or not row["observations_ready"]:
            raise RuntimeError("Site Intelligence PostgreSQL/PostGIS schema is not ready")
        return dict(row)

    def record_audit(
        self,
        project_id: str,
        *,
        actor: str,
        action: str,
        resource_type: str,
        resource_id: str,
        correlation_id: str,
        before: Any | None = None,
        after: Any | None = None,
        context: dict[str, Any] | None = None,
    ) -> None:
        """Append a safe audit receipt without storing raw evidence or secrets."""

        with self._connection() as connection:
            connection.execute(
                """
                INSERT INTO si_audit_log(
                  project_id,actor,action,resource_type,resource_id,
                  correlation_id,before_sha256,after_sha256,context
                ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb)
                """,
                (
                    project_id,
                    str(actor)[:500],
                    str(action)[:200],
                    str(resource_type)[:120],
                    str(resource_id)[:500],
                    str(correlation_id)[:128],
                    payload_sha256(before) if before is not None else None,
                    payload_sha256(after) if after is not None else None,
                    Jsonb(copy.deepcopy(context or {})),
                ),
            )

    def ensure_project_binding(
        self,
        project_id: str,
        project: dict[str, Any],
        actor: Actor,
    ) -> None:
        snapshot = {
            "project_id": project_id,
            "project_name": project.get("project_name") or project_id,
            "customer": project.get("customer") or project.get("builder"),
            "address": project.get("address"),
            "roofing_type": "commercial",
        }
        with self._connection() as connection:
            connection.execute(
                """
                INSERT INTO si_project_bindings(project_id, project_snapshot)
                VALUES (%s, %s::jsonb)
                ON CONFLICT (project_id) DO UPDATE
                SET project_snapshot = EXCLUDED.project_snapshot
                """,
                (project_id, Jsonb(snapshot)),
            )

    def _request_payload(self, request: Any) -> dict[str, Any]:
        return request.model_dump(mode="json", exclude={"client_operation_id"})

    @staticmethod
    def _lock_operation(connection: Connection, project_id: str, operation_id: UUID | str) -> None:
        connection.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
            (f"{project_id}:{operation_id}",),
        )

    def _device_for_walk(self, connection: Connection, project_id: str, walk_id: UUID | str) -> UUID:
        row = connection.execute(
            "SELECT device_installation_id FROM si_walks WHERE project_id=%s AND walk_id=%s",
            (project_id, _uuid(walk_id, "Walk ID")),
        ).fetchone()
        if not row:
            raise not_found("Site walk")
        return row["device_installation_id"]

    def _device_for_observation(
        self, connection: Connection, project_id: str, observation_id: UUID | str
    ) -> UUID:
        row = connection.execute(
            """
            SELECT w.device_installation_id
            FROM si_observations o
            JOIN si_walks w ON w.project_id=o.project_id AND w.walk_id=o.walk_id
            WHERE o.project_id=%s AND o.observation_id=%s
            """,
            (project_id, _uuid(observation_id, "Observation ID")),
        ).fetchone()
        if not row:
            raise not_found("Observation")
        return row["device_installation_id"]

    def _device_for_repair(self, connection: Connection, project_id: str, repair_id: UUID | str) -> UUID:
        row = connection.execute(
            """
            SELECT w.device_installation_id
            FROM si_repairs r
            JOIN si_observations o ON o.project_id=r.project_id AND o.observation_id=r.observation_id
            JOIN si_walks w ON w.project_id=o.project_id AND w.walk_id=o.walk_id
            WHERE r.project_id=%s AND r.repair_id=%s
            """,
            (project_id, _uuid(repair_id, "Repair ID")),
        ).fetchone()
        if not row:
            raise not_found("Repair")
        return row["device_installation_id"]

    def _idempotent(
        self,
        connection: Connection,
        *,
        project_id: str,
        operation_id: UUID | str,
        operation_type: str,
        digest: str,
        device_installation_id: UUID,
        apply: Callable[[], tuple[dict[str, Any], str, UUID | None]],
    ) -> OperationResult:
        self._lock_operation(connection, project_id, operation_id)
        prior = connection.execute(
            """
            SELECT payload_sha256, state, receipt
            FROM si_sync_operations
            WHERE project_id=%s AND client_operation_id=%s
            FOR UPDATE
            """,
            (project_id, _uuid(operation_id, "Client operation ID")),
        ).fetchone()
        if prior:
            if prior["payload_sha256"] != digest:
                raise SiteIntelligenceError(
                    "idempotency_conflict",
                    "This client operation ID was already used with different data",
                    status_code=409,
                    context={"client_operation_id": str(operation_id)},
                )
            value = dict(prior["receipt"] or {}).get("value")
            if prior["state"] not in {"applied", "duplicate_same_payload"} or not isinstance(value, dict):
                raise SiteIntelligenceError(
                    "operation_not_applied",
                    "The prior operation did not commit successfully",
                    status_code=409,
                )
            return OperationResult(_json_copy(value), duplicate=True)

        value, resource_type, resource_id = apply()
        connection.execute(
            """
            INSERT INTO si_sync_operations(
                project_id, device_installation_id, client_operation_id,
                operation_type, payload_sha256, state, resource_type,
                resource_id, receipt
            ) VALUES (%s,%s,%s,%s,%s,'applied',%s,%s,%s::jsonb)
            """,
            (
                project_id,
                device_installation_id,
                _uuid(operation_id, "Client operation ID"),
                operation_type,
                digest,
                resource_type,
                resource_id,
                Jsonb({"value": value}),
            ),
        )
        return OperationResult(_json_copy(value), duplicate=False)

    def operation_applied(self, project_id: str, operation_id: UUID | str) -> bool:
        with self.pool.connection() as connection:
            row = connection.execute(
                """
                SELECT 1 FROM si_sync_operations
                WHERE project_id=%s AND client_operation_id=%s
                  AND state IN ('applied','duplicate_same_payload')
                """,
                (project_id, _uuid(operation_id, "Client operation ID")),
            ).fetchone()
        return bool(row)

    def active_walk(self, project_id: str, actor_user: str) -> dict[str, Any] | None:
        with self.pool.connection() as connection:
            row = connection.execute(
                """
                SELECT walk_id FROM si_walks
                WHERE project_id=%s AND inspector=%s AND status='active'
                ORDER BY server_started_at DESC LIMIT 1
                """,
                (project_id, actor_user),
            ).fetchone()
            return self._walk(connection, project_id, row["walk_id"]) if row else None

    def project_activation(self, project_id: str) -> bool:
        with self.pool.connection() as connection:
            row = connection.execute('SELECT enabled FROM si_project_activation WHERE project_id=%s', (project_id,)).fetchone()
            return bool(row and row['enabled'])

    def activate_project(self, project_id: str, actor: Actor, enabled: bool = True):
        with self._connection() as connection:
            row = connection.execute('''INSERT INTO si_project_activation(project_id,enabled,changed_by)
                VALUES (%s,%s,%s) ON CONFLICT(project_id) DO UPDATE
                SET enabled=excluded.enabled,changed_by=excluded.changed_by,changed_at=clock_timestamp()
                RETURNING project_id,enabled,changed_by,changed_at''',(project_id,enabled,actor.user)).fetchone()
            return {key:_iso(value) for key,value in row.items()}

    def _walk(self, connection: Connection, project_id: str, walk_id: UUID | str) -> dict[str, Any]:
        row = connection.execute(
            """
            SELECT w.*,
              (SELECT count(*) FROM si_track_points t WHERE t.walk_id=w.walk_id) AS track_point_count,
              (SELECT coalesce(max(sequence),0) FROM si_track_points t WHERE t.walk_id=w.walk_id) AS last_track_sequence,
              (SELECT count(*) FROM si_observations o WHERE o.walk_id=w.walk_id) AS observation_count
            FROM si_walks w WHERE w.project_id=%s AND w.walk_id=%s
            """,
            (project_id, _uuid(walk_id, "Walk ID")),
        ).fetchone()
        if not row:
            raise not_found("Site walk")
        return {
            "schema_version": 1,
            "walk_id": str(row["walk_id"]),
            "project_id": row["project_id"],
            "site_id": str(row["site_id"]) if row["site_id"] else None,
            "map_layer_id": str(row["map_layer_id"]),
            "device_installation_id": str(row["device_installation_id"]),
            "inspector": row["inspector"],
            "status": row["status"],
            "device_started_at": _iso(row["device_started_at"]),
            "server_started_at": _iso(row["server_started_at"]),
            "device_ended_at": _iso(row["device_ended_at"]),
            "server_ended_at": _iso(row["server_ended_at"]),
            "track_point_count": int(row["track_point_count"]),
            "last_track_sequence": int(row["last_track_sequence"]),
            "observation_count": int(row["observation_count"]),
            "updated_at": _iso(row["updated_at"]),
        }

    def start_walk(self, project_id: str, actor: Actor, request: WalkCreate) -> OperationResult:
        digest = payload_sha256(self._request_payload(request))
        map_layer_id = _uuid(request.map_layer_id, "Map layer ID")
        site_id = _uuid(request.site_id, "Site ID") if request.site_id else None
        with self._connection() as connection:
            def apply() -> tuple[dict[str, Any], str, UUID]:
                layer = connection.execute(
                    """
                    SELECT map_layer_id, site_id FROM si_map_layers
                    WHERE project_id=%s AND map_layer_id=%s AND state='approved'
                    """,
                    (project_id, map_layer_id),
                ).fetchone()
                if not layer:
                    raise SiteIntelligenceError(
                        "map_layer_not_approved",
                        "Choose an approved project map layer before starting a site walk",
                        status_code=409,
                    )
                selected_site = site_id or layer["site_id"]
                if site_id and layer["site_id"] and site_id != layer["site_id"]:
                    raise SiteIntelligenceError(
                        "map_layer_site_mismatch",
                        "The selected map layer does not belong to this site",
                        status_code=409,
                    )
                if not request.location_consent:
                    raise SiteIntelligenceError(
                        "location_consent_required",
                        "Location consent is required before a site walk can start",
                        status_code=422,
                    )
                active = connection.execute(
                    """
                    SELECT walk_id FROM si_walks
                    WHERE project_id=%s AND inspector=%s AND status='active'
                    """,
                    (project_id, actor.user),
                ).fetchone()
                if active:
                    raise SiteIntelligenceError(
                        "active_walk_exists",
                        "End or resume the current site walk before starting another",
                        status_code=409,
                        context={"active_walk_id": str(active["walk_id"])},
                    )
                try:
                    connection.execute(
                        """
                        INSERT INTO si_walks(
                          walk_id, project_id, site_id, map_layer_id, inspector,
                          device_installation_id, status, location_consent_at,
                          device_started_at
                        ) VALUES (%s,%s,%s,%s,%s,%s,'active',%s,%s)
                        """,
                        (
                            request.walk_id,
                            project_id,
                            selected_site,
                            map_layer_id,
                            actor.user,
                            request.device_installation_id,
                            request.device_started_at,
                            request.device_started_at,
                        ),
                    )
                except UniqueViolation as exc:
                    raise SiteIntelligenceError(
                        "resource_id_conflict", "This walk ID is already in use", 409
                    ) from exc
                return self._walk(connection, project_id, request.walk_id), "walk", request.walk_id

            return self._idempotent(
                connection,
                project_id=project_id,
                operation_id=request.client_operation_id,
                operation_type="start_walk",
                digest=digest,
                device_installation_id=request.device_installation_id,
                apply=apply,
            )

    def get_walk(self, project_id: str, walk_id: UUID | str) -> dict[str, Any]:
        with self.pool.connection() as connection:
            return self._walk(connection, project_id, walk_id)

    def append_track_points(
        self,
        project_id: str,
        walk_id: UUID | str,
        actor: Actor,
        request: TrackPointBatch,
    ) -> OperationResult:
        del actor
        digest = payload_sha256(self._request_payload(request))
        selected_walk_id = _uuid(walk_id, "Walk ID")
        with self._connection() as connection:
            device_id = self._device_for_walk(connection, project_id, selected_walk_id)

            def apply() -> tuple[dict[str, Any], str, UUID]:
                walk = connection.execute(
                    "SELECT status FROM si_walks WHERE project_id=%s AND walk_id=%s FOR UPDATE",
                    (project_id, selected_walk_id),
                ).fetchone()
                if not walk:
                    raise not_found("Site walk")
                if walk["status"] != "active":
                    raise SiteIntelligenceError(
                        "walk_not_active",
                        "This site walk has ended and cannot accept new GPS points",
                        status_code=409,
                    )
                appended = 0
                duplicate_points = 0
                for point in request.points:
                    prior = connection.execute(
                        """
                        SELECT sequence, captured_at,
                               ST_Y(world_point::geometry) AS latitude,
                               ST_X(world_point::geometry) AS longitude,
                               altitude_meters, gps_accuracy_meters,
                               heading_degrees, pitch_degrees, roll_degrees
                        FROM si_track_points
                        WHERE walk_id=%s AND client_point_id=%s
                        """,
                        (selected_walk_id, point.client_point_id),
                    ).fetchone()
                    expected = point.model_dump(mode="json")
                    if prior:
                        existing = {
                            "client_point_id": str(point.client_point_id),
                            "sequence": prior["sequence"],
                            "captured_at": _iso(prior["captured_at"]),
                            "position": {
                                "latitude": prior["latitude"],
                                "longitude": prior["longitude"],
                                "altitude_meters": prior["altitude_meters"],
                                "gps_accuracy_meters": prior["gps_accuracy_meters"],
                                "heading_degrees": prior["heading_degrees"],
                                "pitch_degrees": prior["pitch_degrees"],
                                "roll_degrees": prior["roll_degrees"],
                            },
                        }
                        if payload_sha256(existing) != payload_sha256(expected):
                            raise SiteIntelligenceError(
                                "track_point_conflict",
                                "A GPS point ID was replayed with different evidence",
                                status_code=409,
                                context={"client_point_id": str(point.client_point_id)},
                            )
                        duplicate_points += 1
                        continue
                    position = point.position
                    try:
                        connection.execute(
                            """
                            INSERT INTO si_track_points(
                              track_point_id, project_id, walk_id, client_point_id,
                              sequence, captured_at, world_point, altitude_meters,
                              gps_accuracy_meters, heading_degrees, pitch_degrees,
                              roll_degrees
                            ) VALUES (
                              %s,%s,%s,%s,%s,%s,
                              ST_SetSRID(ST_MakePoint(%s,%s),4326)::geography,
                              %s,%s,%s,%s,%s
                            )
                            """,
                            (
                                uuid4(), project_id, selected_walk_id, point.client_point_id,
                                point.sequence, point.captured_at,
                                position.longitude, position.latitude,
                                position.altitude_meters, position.gps_accuracy_meters,
                                position.heading_degrees, position.pitch_degrees,
                                position.roll_degrees,
                            ),
                        )
                    except UniqueViolation as exc:
                        raise SiteIntelligenceError(
                            "track_sequence_conflict",
                            "A GPS sequence number is already used by different evidence",
                            status_code=409,
                            context={"sequence": point.sequence},
                        ) from exc
                    appended += 1
                count = connection.execute(
                    "SELECT count(*) AS count FROM si_track_points WHERE walk_id=%s",
                    (selected_walk_id,),
                ).fetchone()["count"]
                return ({
                    "walk_id": str(selected_walk_id),
                    "appended": appended,
                    "duplicate_points": duplicate_points,
                    "track_point_count": int(count),
                }, "walk", selected_walk_id)

            return self._idempotent(
                connection,
                project_id=project_id,
                operation_id=request.client_operation_id,
                operation_type="append_track_points",
                digest=digest,
                device_installation_id=device_id,
                apply=apply,
            )

    def end_walk(
        self,
        project_id: str,
        walk_id: UUID | str,
        actor: Actor,
        request: WalkEnd,
    ) -> OperationResult:
        del actor
        digest = payload_sha256(self._request_payload(request))
        selected_walk_id = _uuid(walk_id, "Walk ID")
        with self._connection() as connection:
            device_id = self._device_for_walk(connection, project_id, selected_walk_id)

            def apply() -> tuple[dict[str, Any], str, UUID]:
                row = connection.execute(
                    "SELECT status FROM si_walks WHERE project_id=%s AND walk_id=%s FOR UPDATE",
                    (project_id, selected_walk_id),
                ).fetchone()
                if not row:
                    raise not_found("Site walk")
                if row["status"] == "active":
                    connection.execute(
                        """
                        UPDATE si_walks SET status='ended', device_ended_at=%s,
                          server_ended_at=clock_timestamp()
                        WHERE project_id=%s AND walk_id=%s
                        """,
                        (request.device_ended_at, project_id, selected_walk_id),
                    )
                return self._walk(connection, project_id, selected_walk_id), "walk", selected_walk_id

            return self._idempotent(
                connection,
                project_id=project_id,
                operation_id=request.client_operation_id,
                operation_type="end_walk",
                digest=digest,
                device_installation_id=device_id,
                apply=apply,
            )

    def _observation(self, connection: Connection, project_id: str, observation_id: UUID | str) -> dict[str, Any]:
        selected_id = _uuid(observation_id, "Observation ID")
        row = connection.execute(
            """
            SELECT o.*,
              ST_Y(o.raw_world_point::geometry) AS latitude,
              ST_X(o.raw_world_point::geometry) AS longitude
            FROM si_observations o
            WHERE o.project_id=%s AND o.observation_id=%s
            """,
            (project_id, selected_id),
        ).fetchone()
        if not row:
            raise not_found("Observation")
        revisions = connection.execute(
            """
            SELECT * FROM si_pin_revisions
            WHERE project_id=%s AND observation_id=%s
            ORDER BY revision_number
            """,
            (project_id, selected_id),
        ).fetchall()
        links = connection.execute(
            """
            SELECT evidence_id, relationship, attached_by, attached_at
            FROM si_observation_evidence
            WHERE project_id=%s AND observation_id=%s
            ORDER BY attached_at, evidence_id
            """,
            (project_id, selected_id),
        ).fetchall()
        drafts = connection.execute(
            """
            SELECT ai_interpretation_id, draft FROM si_ai_interpretations
            WHERE project_id=%s AND observation_id=%s ORDER BY version
            """,
            (project_id, selected_id),
        ).fetchall()
        verifications = connection.execute(
            """
            SELECT verification_id, ai_interpretation_id, version, decision,
                   verified_finding, reason, actor, created_at
            FROM si_verifications
            WHERE project_id=%s AND observation_id=%s ORDER BY version
            """,
            (project_id, selected_id),
        ).fetchall()
        events = connection.execute(
            """
            SELECT event_id, event_type, payload, actor, created_at
            FROM si_observation_events
            WHERE project_id=%s AND observation_id=%s ORDER BY created_at, event_id
            """,
            (project_id, selected_id),
        ).fetchall()
        repairs = connection.execute(
            """
            SELECT * FROM si_repairs
            WHERE project_id=%s AND observation_id=%s ORDER BY attempt_number
            """,
            (project_id, selected_id),
        ).fetchall()
        rendered_repairs = []
        for repair in repairs:
            evidence = connection.execute(
                """
                SELECT evidence_id, phase, note, attached_by, attached_at
                FROM si_repair_evidence
                WHERE project_id=%s AND repair_id=%s
                ORDER BY attached_at, evidence_id
                """,
                (project_id, repair["repair_id"]),
            ).fetchall()
            rendered_repairs.append({
                "repair_id": str(repair["repair_id"]),
                "attempt_number": repair["attempt_number"],
                "work_order_reference": repair["work_order_reference"],
                "assigned_to": repair["assigned_to"],
                "note": repair["note"],
                "evidence": [{
                    "evidence_id": str(item["evidence_id"]),
                    "phase": item["phase"],
                    "note": item["note"],
                    "attached_by": item["attached_by"],
                    "attached_at": _iso(item["attached_at"]),
                } for item in evidence],
                "created_by": repair["created_by"],
                "created_at": _iso(repair["created_at"]),
            })
        rendered_revisions = [{
            "revision_id": str(item["pin_revision_id"]),
            "revision_number": item["revision_number"],
            "site_position": {
                "map_layer_id": str(item["map_layer_id"]),
                "roof_section_id": str(item["roof_section_id"]) if item["roof_section_id"] else None,
                "normalized_x": item["normalized_x"],
                "normalized_y": item["normalized_y"],
                "placement_method": item["placement_method"],
                "placement_accuracy_meters": item["placement_accuracy_meters"],
            },
            "reason": item["reason"],
            "actor": item["actor"],
            "created_at": _iso(item["created_at"]),
        } for item in revisions]
        current_site = rendered_revisions[-1]["site_position"] if rendered_revisions else None
        initial_site = rendered_revisions[0]["site_position"] if rendered_revisions else {
            "map_layer_id": str(row["initial_map_layer_id"]),
            "roof_section_id": str(row["initial_roof_section_id"]) if row["initial_roof_section_id"] else None,
            "normalized_x": row["initial_normalized_x"],
            "normalized_y": row["initial_normalized_y"],
            "placement_method": "capture_tap",
            "placement_accuracy_meters": None,
        }
        rendered_events = []
        for item in events:
            payload = dict(item["payload"] or {})
            payload.update({
                "event_id": str(item["event_id"]),
                "event_type": item["event_type"],
                "actor": item["actor"],
                "occurred_at": payload.get("occurred_at") or _iso(item["created_at"]),
            })
            rendered_events.append(payload)
        rendered_verifications = [{
            "verification_id": str(item["verification_id"]),
            "ai_interpretation_id": str(item["ai_interpretation_id"]) if item["ai_interpretation_id"] else None,
            "version": item["version"],
            "decision": item["decision"],
            "verified_finding": item["verified_finding"],
            "reason": item["reason"],
            "actor": item["actor"],
            "created_at": _iso(item["created_at"]),
        } for item in verifications]
        verified_finding = next(
            (item["verified_finding"] for item in reversed(rendered_verifications) if item["verified_finding"]),
            None,
        )
        raw_position = None
        if row["latitude"] is not None and row["longitude"] is not None:
            raw_position = {
                "latitude": row["latitude"],
                "longitude": row["longitude"],
                "altitude_meters": row["raw_altitude_meters"],
                "gps_accuracy_meters": row["raw_gps_accuracy_meters"],
                "heading_degrees": row["raw_heading_degrees"],
                "pitch_degrees": (row["raw_orientation"] or {}).get("pitch_degrees"),
                "roll_degrees": (row["raw_orientation"] or {}).get("roll_degrees"),
            }
        return {
            "schema_version": 1,
            "observation_id": str(row["observation_id"]),
            "display_code": row["display_code"],
            "project_id": row["project_id"],
            "walk_id": str(row["walk_id"]),
            "inspector": row["inspector"],
            "captured_at": _iso(row["captured_at"]),
            "created_at": _iso(row["created_at"]),
            "title": row["title"],
            "spoken_note": row["spoken_note"],
            "category": row["category"],
            "severity": row["severity"],
            "status": row["status"],
            "raw_position": raw_position,
            "initial_site_position": initial_site,
            "current_site_position": current_site or initial_site,
            "pin_revisions": rendered_revisions,
            "evidence_ids": list(dict.fromkeys(str(item["evidence_id"]) for item in links)),
            "evidence_links": [{
                "evidence_id": str(item["evidence_id"]),
                "relationship": item["relationship"],
                "attached_by": item["attached_by"],
                "attached_at": _iso(item["attached_at"]),
            } for item in links],
            "ai_interpretations": [_json_copy(item["draft"]) for item in drafts],
            "verifications": rendered_verifications,
            "verified_finding": verified_finding,
            "events": rendered_events,
            "repairs": rendered_repairs,
            "updated_at": _iso(row["created_at"] if not rendered_events else rendered_events[-1]["occurred_at"]),
        }

    def create_observation(
        self,
        project_id: str,
        actor: Actor,
        request: ObservationCreate,
    ) -> OperationResult:
        digest = payload_sha256(self._request_payload(request))
        with self._connection() as connection:
            device_id = self._device_for_walk(connection, project_id, request.walk_id)

            def apply() -> tuple[dict[str, Any], str, UUID]:
                walk = connection.execute(
                    "SELECT status FROM si_walks WHERE project_id=%s AND walk_id=%s FOR UPDATE",
                    (project_id, request.walk_id),
                ).fetchone()
                if not walk:
                    raise not_found("Site walk")
                if walk["status"] != "active":
                    raise SiteIntelligenceError(
                        "walk_not_active", "This site walk cannot accept a new observation", 409
                    )
                map_layer_id = _uuid(request.site_position.map_layer_id, "Map layer ID")
                roof_section_id = (
                    _uuid(request.site_position.roof_section_id, "Roof section ID")
                    if request.site_position.roof_section_id else None
                )
                layer = connection.execute(
                    "SELECT 1 FROM si_map_layers WHERE project_id=%s AND map_layer_id=%s AND state='approved'",
                    (project_id, map_layer_id),
                ).fetchone()
                if not layer:
                    raise SiteIntelligenceError(
                        "map_layer_not_approved", "The observation must use an approved map layer", 409
                    )
                if request.evidence_ids:
                    count = connection.execute(
                        "SELECT count(*) AS count FROM si_evidence WHERE project_id=%s AND evidence_id=ANY(%s)",
                        (project_id, request.evidence_ids),
                    ).fetchone()["count"]
                    if count != len(set(request.evidence_ids)):
                        raise not_found("Evidence")
                connection.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",
                    (f"observation-code:{project_id}",),
                )
                number = connection.execute(
                    "SELECT COALESCE(max(display_number),0)+1 AS number FROM si_observations WHERE project_id=%s",
                    (project_id,),
                ).fetchone()["number"]
                raw = request.raw_position
                raw_longitude = raw.longitude if raw is not None else None
                raw_latitude = raw.latitude if raw is not None else None
                site = request.site_position
                try:
                    connection.execute(
                        """
                        INSERT INTO si_observations(
                          observation_id, project_id, walk_id, display_number,
                          captured_at, inspector, category, severity, status,
                          title, spoken_note, raw_world_point, raw_altitude_meters,
                          raw_gps_accuracy_meters, raw_heading_degrees,
                          raw_orientation, initial_map_layer_id,
                          initial_roof_section_id, initial_normalized_x,
                          initial_normalized_y
                        ) VALUES (
                          %s,%s,%s,%s,%s,%s,%s,%s,'observed',%s,%s,
                          CASE WHEN %s::double precision IS NULL THEN NULL
                               ELSE ST_SetSRID(ST_MakePoint(%s,%s),4326)::geography END,
                          %s,%s,%s,%s::jsonb,%s,%s,%s,%s
                        )
                        """,
                        (
                            request.observation_id, project_id, request.walk_id, number,
                            request.captured_at, actor.user, request.category, request.severity,
                            request.title, request.spoken_note,
                            raw_longitude, raw_longitude, raw_latitude,
                            raw.altitude_meters if raw is not None else None,
                            raw.gps_accuracy_meters if raw is not None else None,
                            raw.heading_degrees if raw is not None else None,
                            Jsonb({
                                "pitch_degrees": raw.pitch_degrees if raw is not None else None,
                                "roll_degrees": raw.roll_degrees if raw is not None else None,
                            }),
                            map_layer_id, roof_section_id,
                            site.normalized_x, site.normalized_y,
                        ),
                    )
                except UniqueViolation as exc:
                    raise SiteIntelligenceError(
                        "resource_id_conflict", "This observation ID is already in use", 409
                    ) from exc
                connection.execute(
                    """
                    INSERT INTO si_pin_revisions(
                      pin_revision_id, project_id, observation_id, revision_number,
                      map_layer_id, roof_section_id, normalized_x, normalized_y,
                      placement_method, placement_accuracy_meters, reason, actor
                    ) VALUES (%s,%s,%s,1,%s,%s,%s,%s,%s,%s,%s,%s)
                    """,
                    (
                        uuid4(), project_id, request.observation_id,
                        map_layer_id, roof_section_id, site.normalized_x,
                        site.normalized_y, site.placement_method,
                        site.placement_accuracy_meters, "Initial capture placement", actor.user,
                    ),
                )
                for evidence_id in request.evidence_ids:
                    connection.execute(
                        """
                        INSERT INTO si_observation_evidence(
                          project_id, observation_id, evidence_id, relationship, attached_by
                        ) VALUES (%s,%s,%s,'capture',%s)
                        """,
                        (project_id, request.observation_id, evidence_id, actor.user),
                    )
                return self._observation(connection, project_id, request.observation_id), "observation", request.observation_id

            return self._idempotent(
                connection,
                project_id=project_id,
                operation_id=request.client_operation_id,
                operation_type="create_observation",
                digest=digest,
                device_installation_id=device_id,
                apply=apply,
            )

    def get_observation(self, project_id: str, observation_id: UUID | str) -> dict[str, Any]:
        with self.pool.connection() as connection:
            return self._observation(connection, project_id, observation_id)

    def list_observations(self, project_id: str, **filters: Any) -> list[dict[str, Any]]:
        with self.pool.connection() as connection:
            conditions = ["o.project_id=%s"]
            parameters: list[Any] = [project_id]
            if filters.get("walk_id"):
                conditions.append("o.walk_id=%s")
                parameters.append(_uuid(filters["walk_id"], "Walk ID"))
            for key, column in (
                ("status", "status"),
                ("category", "category"),
                ("severity", "severity"),
            ):
                if filters.get(key):
                    conditions.append(f"o.{column}=%s")
                    parameters.append(str(filters[key]))
            if filters.get("captured_after"):
                conditions.append("o.captured_at>=%s")
                parameters.append(filters["captured_after"])
            if filters.get("captured_before"):
                conditions.append("o.captured_at<=%s")
                parameters.append(filters["captured_before"])
            if filters.get("assignee"):
                conditions.append(
                    "EXISTS (SELECT 1 FROM si_repairs r WHERE r.project_id=o.project_id AND r.observation_id=o.observation_id AND r.assigned_to=%s)"
                )
                parameters.append(str(filters["assignee"]))
            if filters.get("roof_section_id"):
                conditions.append(
                    "EXISTS (SELECT 1 FROM si_observation_current_pin cp WHERE cp.project_id=o.project_id AND cp.observation_id=o.observation_id AND cp.roof_section_id=%s)"
                )
                parameters.append(_uuid(filters["roof_section_id"], "Roof section ID"))
            if filters.get("near_component_id"):
                component_id = _uuid(filters["near_component_id"], "Component ID")
                component = connection.execute(
                    """
                    SELECT c.component_id,c.normalized_geometry,c.world_geometry,
                           rs.map_layer_id,
                           (
                             SELECT lr.local_scale_meters_per_unit
                             FROM si_layer_registrations lr
                             WHERE lr.project_id=c.project_id AND lr.map_layer_id=rs.map_layer_id
                               AND lr.accepted=true
                             ORDER BY lr.version DESC LIMIT 1
                           ) AS local_scale_meters_per_unit
                    FROM si_components c
                    JOIN si_roof_sections rs
                      ON rs.project_id=c.project_id AND rs.roof_section_id=c.roof_section_id
                    WHERE c.project_id=%s AND c.component_id=%s
                    """,
                    (project_id, component_id),
                ).fetchone()
                if not component:
                    raise not_found("Site component")
                radius_meters = float(filters.get("radius_meters") or 0)
                if component["world_geometry"] is not None:
                    conditions.append(
                        "ST_DWithin(o.raw_world_point,(SELECT world_geometry::geography FROM si_components WHERE project_id=%s AND component_id=%s),%s)"
                    )
                    parameters.extend((project_id, component_id, radius_meters))
                else:
                    scale = component["local_scale_meters_per_unit"]
                    if scale is None or float(scale) <= 0:
                        raise SiteIntelligenceError(
                            "spatial_scale_unavailable",
                            "This component has no world geometry or accepted local-meter calibration",
                            status_code=422,
                        )
                    conditions.append(
                        """
                        EXISTS (
                          SELECT 1 FROM si_observation_current_pin cp
                          WHERE cp.project_id=o.project_id AND cp.observation_id=o.observation_id
                            AND cp.map_layer_id=%s
                            AND ST_DWithin(
                              ST_SetSRID(ST_MakePoint(cp.normalized_x,cp.normalized_y),0),
                              (SELECT normalized_geometry FROM si_components WHERE project_id=%s AND component_id=%s),
                              %s
                            )
                        )
                        """
                    )
                    parameters.extend(
                        (
                            component["map_layer_id"],
                            project_id,
                            component_id,
                            radius_meters / float(scale),
                        )
                    )
            where = " AND ".join(conditions)
            rows = connection.execute(
                f"""
                SELECT observation_id FROM si_observations
                o WHERE {where} ORDER BY captured_at DESC, display_code DESC
                """,
                parameters,
            ).fetchall()
            return [self._observation(connection, project_id, row["observation_id"]) for row in rows]

    def append_pin_revision(
        self,
        project_id: str,
        observation_id: UUID | str,
        actor: Actor,
        request: PinRevisionCreate,
    ) -> OperationResult:
        digest = payload_sha256(self._request_payload(request))
        selected_id = _uuid(observation_id, "Observation ID")
        with self._connection() as connection:
            device_id = self._device_for_observation(connection, project_id, selected_id)

            def apply() -> tuple[dict[str, Any], str, UUID]:
                connection.execute(
                    "SELECT observation_id FROM si_observations WHERE project_id=%s AND observation_id=%s FOR UPDATE",
                    (project_id, selected_id),
                ).fetchone() or (_ for _ in ()).throw(not_found("Observation"))
                site = request.site_position
                map_layer_id = _uuid(site.map_layer_id, "Map layer ID")
                roof_section_id = _uuid(site.roof_section_id, "Roof section ID") if site.roof_section_id else None
                layer = connection.execute(
                    "SELECT 1 FROM si_map_layers WHERE project_id=%s AND map_layer_id=%s AND state='approved'",
                    (project_id, map_layer_id),
                ).fetchone()
                if not layer:
                    raise SiteIntelligenceError(
                        "map_layer_not_approved", "Pin corrections must use an approved map layer", 409
                    )
                revision_number = connection.execute(
                    "SELECT COALESCE(max(revision_number),0)+1 AS number FROM si_pin_revisions WHERE observation_id=%s",
                    (selected_id,),
                ).fetchone()["number"]
                connection.execute(
                    """
                    INSERT INTO si_pin_revisions(
                      pin_revision_id, project_id, observation_id, revision_number,
                      map_layer_id, roof_section_id, normalized_x, normalized_y,
                      placement_method, placement_accuracy_meters, reason, actor
                    ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                    """,
                    (
                        uuid4(), project_id, selected_id, revision_number,
                        map_layer_id, roof_section_id, site.normalized_x, site.normalized_y,
                        site.placement_method, site.placement_accuracy_meters,
                        request.reason, actor.user,
                    ),
                )
                return self._observation(connection, project_id, selected_id), "observation", selected_id

            return self._idempotent(
                connection,
                project_id=project_id,
                operation_id=request.client_operation_id,
                operation_type="append_pin_revision",
                digest=digest,
                device_installation_id=device_id,
                apply=apply,
            )

    def attach_observation_evidence(
        self,
        project_id: str,
        observation_id: UUID | str,
        actor: Actor,
        request: ObservationEvidenceCreate,
    ) -> OperationResult:
        digest = payload_sha256(self._request_payload(request))
        selected_id = _uuid(observation_id, "Observation ID")
        with self._connection() as connection:
            device_id = self._device_for_observation(connection, project_id, selected_id)

            def apply() -> tuple[dict[str, Any], str, UUID]:
                for evidence_id in request.evidence_ids:
                    exists = connection.execute(
                        "SELECT 1 FROM si_evidence WHERE project_id=%s AND evidence_id=%s",
                        (project_id, evidence_id),
                    ).fetchone()
                    if not exists:
                        raise not_found("Evidence")
                    connection.execute(
                        """
                        INSERT INTO si_observation_evidence(
                          project_id, observation_id, evidence_id, relationship, attached_by
                        ) VALUES (%s,%s,%s,%s,%s)
                        ON CONFLICT DO NOTHING
                        """,
                        (project_id, selected_id, evidence_id, request.relationship, actor.user),
                    )
                return self._observation(connection, project_id, selected_id), "observation", selected_id

            return self._idempotent(
                connection,
                project_id=project_id,
                operation_id=request.client_operation_id,
                operation_type="attach_observation_evidence",
                digest=digest,
                device_installation_id=device_id,
                apply=apply,
            )

    def record_ai_interpretation(
        self,
        project_id: str,
        observation_id: UUID | str,
        provider_payload: dict[str, Any],
    ) -> dict[str, Any]:
        draft = accept_provider_output(provider_payload)
        selected_id = _uuid(observation_id, "Observation ID")
        with self._connection() as connection:
            self._device_for_observation(connection, project_id, selected_id)
            connection.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",
                (f"ai-version:{selected_id}",),
            )
            prior = connection.execute(
                """
                SELECT draft FROM si_ai_interpretations
                WHERE project_id=%s AND observation_id=%s
                  AND pipeline_version=%s AND evidence_set_sha256=%s
                """,
                (
                    project_id,
                    selected_id,
                    draft["pipeline_version"],
                    draft["evidence_set_sha256"],
                ),
            ).fetchone()
            if prior:
                return _json_copy(prior["draft"])
            version = connection.execute(
                "SELECT COALESCE(max(version),0)+1 AS version FROM si_ai_interpretations WHERE observation_id=%s",
                (selected_id,),
            ).fetchone()["version"]
            connection.execute(
                """
                INSERT INTO si_ai_interpretations(
                  ai_interpretation_id, project_id, observation_id, version,
                  provider, model, pipeline_version, evidence_set_sha256,
                  draft, confidence, processing_started_at,
                  processing_completed_at
                ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s::jsonb,%s,%s)
                """,
                (
                    _uuid(draft["ai_interpretation_id"], "AI interpretation ID"),
                    project_id, selected_id, version,
                    draft["provider"], draft["model"], draft["pipeline_version"],
                    draft["evidence_set_sha256"], Jsonb(draft), Jsonb({
                        key: draft[key].get("confidence")
                        for key in ("title", "category", "severity", "location_label", "condition", "risk", "recommended_action")
                    }),
                    draft["processing_started_at"], draft["processing_completed_at"],
                ),
            )
        return draft

    def append_verification(
        self,
        project_id: str,
        observation_id: UUID | str,
        actor: Actor,
        request: VerificationCreate,
    ) -> OperationResult:
        digest = payload_sha256(self._request_payload(request))
        selected_id = _uuid(observation_id, "Observation ID")
        with self._connection() as connection:
            device_id = self._device_for_observation(connection, project_id, selected_id)

            def apply() -> tuple[dict[str, Any], str, UUID]:
                connection.execute(
                    "SELECT observation_id FROM si_observations WHERE project_id=%s AND observation_id=%s FOR UPDATE",
                    (project_id, selected_id),
                ).fetchone() or (_ for _ in ()).throw(not_found("Observation"))
                row = connection.execute(
                    """
                    SELECT draft FROM si_ai_interpretations
                    WHERE project_id=%s AND observation_id=%s AND ai_interpretation_id=%s
                    """,
                    (project_id, selected_id, request.ai_interpretation_id),
                ).fetchone()
                if not row:
                    raise not_found("AI interpretation")
                version = connection.execute(
                    "SELECT COALESCE(max(version),0)+1 AS version FROM si_verifications WHERE observation_id=%s",
                    (selected_id,),
                ).fetchone()["version"]
                verification = verify_draft(
                    row["draft"],
                    VerificationRequest(
                        decision=request.decision,
                        reason=request.reason,
                        corrected_finding=request.corrected_finding,
                    ),
                    actor=actor.user,
                    version=version,
                )
                verification_id = _uuid(verification["verification_id"], "Verification ID")
                connection.execute(
                    """
                    INSERT INTO si_verifications(
                      verification_id, project_id, observation_id,
                      ai_interpretation_id, version, decision,
                      verified_finding, reason, actor, created_at
                    ) VALUES (%s,%s,%s,%s,%s,%s,%s::jsonb,%s,%s,%s)
                    """,
                    (
                        verification_id, project_id, selected_id,
                        request.ai_interpretation_id, version, request.decision,
                        Jsonb(verification["verified_finding"]), request.reason, actor.user,
                        verification["created_at"],
                    ),
                )
                if verification["verified_finding"] is not None:
                    prior = connection.execute(
                        "SELECT status FROM si_observations WHERE observation_id=%s",
                        (selected_id,),
                    ).fetchone()["status"]
                    connection.execute(
                        "UPDATE si_observations SET status='verified' WHERE observation_id=%s",
                        (selected_id,),
                    )
                    event_id = uuid4()
                    connection.execute(
                        """
                        INSERT INTO si_observation_events(
                          event_id, project_id, observation_id, event_type,
                          payload, actor, created_at
                        ) VALUES (%s,%s,%s,'verified',%s::jsonb,%s,%s)
                        """,
                        (
                            event_id, project_id, selected_id,
                            Jsonb({
                                "from_status": prior,
                                "to_status": "verified",
                                "repair_id": None,
                                "occurred_at": verification["created_at"],
                                "reason": request.reason,
                                "disposition": None,
                            }),
                            actor.user, verification["created_at"],
                        ),
                    )
                return self._observation(connection, project_id, selected_id), "observation", selected_id

            return self._idempotent(
                connection,
                project_id=project_id,
                operation_id=request.client_operation_id,
                operation_type="append_verification",
                digest=digest,
                device_installation_id=device_id,
                apply=apply,
            )

    def create_repair(
        self,
        project_id: str,
        observation_id: UUID | str,
        actor: Actor,
        request: RepairCreate,
    ) -> OperationResult:
        digest = payload_sha256(self._request_payload(request))
        selected_id = _uuid(observation_id, "Observation ID")
        with self._connection() as connection:
            device_id = self._device_for_observation(connection, project_id, selected_id)

            def apply() -> tuple[dict[str, Any], str, UUID]:
                row = connection.execute(
                    "SELECT status FROM si_observations WHERE project_id=%s AND observation_id=%s FOR UPDATE",
                    (project_id, selected_id),
                ).fetchone()
                if not row:
                    raise not_found("Observation")
                if row["status"] not in {"verified", "reopened"}:
                    raise SiteIntelligenceError(
                        "invalid_lifecycle_transition",
                        "A work order can be linked only to a verified or reopened observation",
                        409,
                        context={"current_status": row["status"]},
                    )
                attempt = connection.execute(
                    "SELECT COALESCE(max(attempt_number),0)+1 AS attempt FROM si_repairs WHERE observation_id=%s",
                    (selected_id,),
                ).fetchone()["attempt"]
                try:
                    connection.execute(
                        """
                        INSERT INTO si_repairs(
                          repair_id, project_id, observation_id, attempt_number,
                          work_order_reference, assigned_to, note, created_by
                        ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
                        """,
                        (
                            request.repair_id, project_id, selected_id, attempt,
                            request.work_order_reference, request.assigned_to,
                            request.note, actor.user,
                        ),
                    )
                except UniqueViolation as exc:
                    raise SiteIntelligenceError(
                        "resource_id_conflict", "This repair ID is already in use", 409
                    ) from exc
                connection.execute(
                    "UPDATE si_observations SET status='work_ordered' WHERE observation_id=%s",
                    (selected_id,),
                )
                connection.execute(
                    """
                    INSERT INTO si_observation_events(
                      event_id, project_id, observation_id, event_type,
                      payload, actor
                    ) VALUES (%s,%s,%s,'work_order_linked',%s::jsonb,%s)
                    """,
                    (
                        uuid4(), project_id, selected_id,
                        Jsonb({
                            "from_status": row["status"], "to_status": "work_ordered",
                            "repair_id": str(request.repair_id),
                            "occurred_at": datetime.now(timezone.utc).isoformat(),
                            "reason": request.note, "disposition": None,
                            "work_order_reference": request.work_order_reference,
                        }),
                        actor.user,
                    ),
                )
                return self._observation(connection, project_id, selected_id), "observation", selected_id

            return self._idempotent(
                connection,
                project_id=project_id,
                operation_id=request.client_operation_id,
                operation_type="create_repair",
                digest=digest,
                device_installation_id=device_id,
                apply=apply,
            )

    def append_repair_evidence(
        self,
        project_id: str,
        repair_id: UUID | str,
        actor: Actor,
        request: RepairEvidenceCreate,
    ) -> OperationResult:
        digest = payload_sha256(self._request_payload(request))
        selected_repair_id = _uuid(repair_id, "Repair ID")
        with self._connection() as connection:
            device_id = self._device_for_repair(connection, project_id, selected_repair_id)

            def apply() -> tuple[dict[str, Any], str, UUID]:
                repair = connection.execute(
                    "SELECT observation_id FROM si_repairs WHERE project_id=%s AND repair_id=%s",
                    (project_id, selected_repair_id),
                ).fetchone()
                if not repair:
                    raise not_found("Repair")
                linked = []
                for evidence_id in request.evidence_ids:
                    exists = connection.execute(
                        "SELECT 1 FROM si_evidence WHERE project_id=%s AND evidence_id=%s",
                        (project_id, evidence_id),
                    ).fetchone()
                    if not exists:
                        raise not_found("Evidence")
                    inserted = connection.execute(
                        """
                        INSERT INTO si_repair_evidence(
                          project_id, repair_id, evidence_id, phase, note, attached_by
                        ) VALUES (%s,%s,%s,%s,%s,%s)
                        ON CONFLICT DO NOTHING RETURNING attached_at
                        """,
                        (
                            project_id, selected_repair_id, evidence_id,
                            request.phase, request.note, actor.user,
                        ),
                    ).fetchone()
                    if inserted:
                        linked.append({
                            "evidence_id": str(evidence_id), "phase": request.phase,
                            "note": request.note, "attached_by": actor.user,
                            "attached_at": _iso(inserted["attached_at"]),
                        })
                observation = self._observation(connection, project_id, repair["observation_id"])
                selected_repair = next(item for item in observation["repairs"] if item["repair_id"] == str(selected_repair_id))
                value = {
                    "observation_id": observation["observation_id"],
                    "repair_id": str(selected_repair_id),
                    "linked": linked,
                    "repair": selected_repair,
                }
                return value, "repair", selected_repair_id

            return self._idempotent(
                connection,
                project_id=project_id,
                operation_id=request.client_operation_id,
                operation_type="append_repair_evidence",
                digest=digest,
                device_installation_id=device_id,
                apply=apply,
            )

    def append_observation_event(
        self,
        project_id: str,
        observation_id: UUID | str,
        actor: Actor,
        request: ObservationEventCreate,
    ) -> OperationResult:
        digest = payload_sha256(self._request_payload(request))
        selected_id = _uuid(observation_id, "Observation ID")
        with self._connection() as connection:
            device_id = self._device_for_observation(connection, project_id, selected_id)

            def apply() -> tuple[dict[str, Any], str, UUID]:
                connection.execute(
                    "SELECT observation_id FROM si_observations WHERE project_id=%s AND observation_id=%s FOR UPDATE",
                    (project_id, selected_id),
                ).fetchone() or (_ for _ in ()).throw(not_found("Observation"))
                current = self._observation(connection, project_id, selected_id)
                event_id = uuid4()
                projected = apply_event(current, request, actor=actor.user, event_id=event_id)
                event = projected["events"][-1]
                connection.execute(
                    "UPDATE si_observations SET status=%s WHERE observation_id=%s",
                    (projected["status"], selected_id),
                )
                connection.execute(
                    """
                    INSERT INTO si_observation_events(
                      event_id, project_id, observation_id, event_type,
                      payload, actor, created_at
                    ) VALUES (%s,%s,%s,%s,%s::jsonb,%s,%s)
                    """,
                    (
                        event_id, project_id, selected_id, request.event_type,
                        Jsonb({key: value for key, value in event.items() if key not in {"event_id", "event_type", "actor"}}),
                        actor.user, request.occurred_at,
                    ),
                )
                return self._observation(connection, project_id, selected_id), "observation", selected_id

            return self._idempotent(
                connection,
                project_id=project_id,
                operation_id=request.client_operation_id,
                operation_type="append_observation_event",
                digest=digest,
                device_installation_id=device_id,
                apply=apply,
            )


__all__ = ["PostgresSiteIntelligenceRepository"]
