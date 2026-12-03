"""PostGIS persistence for project-owned map layers and normalized geometry."""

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

from .errors import SiteIntelligenceError, not_found
from .maps import (
    CalibrationCreate,
    ComponentCreate,
    MapLayerApprove,
    MapLayerCreate,
    RoofSectionCreate,
    derive_affine_calibration,
)
from .postgres_repository import SCHEMA, _uuid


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


def _closed_points(points: list[Any], *, world: bool = False) -> list[tuple[float, float]]:
    rendered = [
        (float(point.longitude), float(point.latitude))
        if world else (float(point.x), float(point.y))
        for point in points
    ]
    if len(set(rendered)) < 3:
        raise SiteIntelligenceError(
            "geometry_invalid",
            "A roof boundary needs at least three distinct coordinates",
            status_code=422,
        )
    if rendered[0] != rendered[-1]:
        rendered.append(rendered[0])
    return rendered


def _polygon_wkt(points: list[Any], *, world: bool = False) -> str:
    coordinates = _closed_points(points, world=world)
    return "POLYGON((" + ",".join(f"{x:.12f} {y:.12f}" for x, y in coordinates) + "))"


class PostgresMapRepository:
    def __init__(
        self,
        database_url: str | None = None,
        *,
        pool: ConnectionPool | None = None,
        max_calibration_residual_meters: float = 8.0,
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
            name="trt-site-intelligence-maps",
        )
        if self._owns_pool:
            self.pool.open(wait=True, timeout=max(1.0, float(open_timeout_seconds)))
        self.max_calibration_residual_meters = max(0.1, float(max_calibration_residual_meters))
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
                  to_regclass(%s) IS NOT NULL AS layers_ready,
                  to_regclass(%s) IS NOT NULL AS jobs_ready,
                  EXISTS (
                    SELECT 1 FROM information_schema.columns
                    WHERE table_schema=%s AND table_name='si_jobs'
                      AND column_name='request_sha256'
                  ) AS durable_jobs_ready
                """,
                (f"{SCHEMA}.si_map_layers", f"{SCHEMA}.si_jobs", SCHEMA),
            ).fetchone()
        result = dict(row or {})
        if not result or not all(result.values()):
            raise RuntimeError("Site Intelligence map/job schema is not ready")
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

    @staticmethod
    def _registration(connection: Connection, project_id: str, map_layer_id: UUID) -> dict[str, Any] | None:
        row = connection.execute(
            """
            SELECT * FROM si_layer_registrations
            WHERE project_id=%s AND map_layer_id=%s
            ORDER BY version DESC LIMIT 1
            """,
            (project_id, map_layer_id),
        ).fetchone()
        if not row:
            return None
        return {
            "registration_id": str(row["registration_id"]),
            "version": int(row["version"]),
            "method": row["method"],
            "control_points": copy.deepcopy(row["control_points"] or []),
            "transform": copy.deepcopy(row["transform"]),
            "residual_meters": row["residual_meters"],
            "local_scale_meters_per_unit": row["local_scale_meters_per_unit"],
            "accepted": bool(row["accepted"]),
            "accepted_by": row["accepted_by"],
            "accepted_at": _iso(row["accepted_at"]),
            "created_by": row["created_by"],
            "created_at": _iso(row["created_at"]),
        }

    @classmethod
    def _layer(cls, connection: Connection, row: dict[str, Any]) -> dict[str, Any]:
        return {
            "map_layer_id": str(row["map_layer_id"]),
            "project_id": row["project_id"],
            "site_id": str(row["site_id"]) if row["site_id"] else None,
            "version": int(row["version"]),
            "state": row["state"],
            "source_relative_path": row["source_relative_path"],
            "source_name": row["source_name"],
            "source_sha256": row["source_sha256"],
            "source_page": int(row["source_page"]),
            "source_bytes": int(row["source_bytes"]),
            "provider": row["provider"],
            "provider_layer_id": row["provider_layer_id"],
            "attribution": row["attribution"],
            "raster_object_key": row["raster_object_key"],
            "raster_sha256": row["raster_sha256"],
            "pixel_width": row["pixel_width"],
            "pixel_height": row["pixel_height"],
            "approved_by": row["approved_by"],
            "approved_at": _iso(row["approved_at"]),
            "created_by": row["created_by"],
            "created_at": _iso(row["created_at"]),
            "updated_at": _iso(row["updated_at"]),
            "registration": cls._registration(connection, row["project_id"], row["map_layer_id"]),
        }

    def get_layer(self, project_id: str, layer_id: UUID | str) -> dict[str, Any]:
        with self.pool.connection() as connection:
            row = connection.execute(
                "SELECT * FROM si_map_layers WHERE project_id=%s AND map_layer_id=%s",
                (project_id, _uuid(layer_id, "Map layer ID")),
            ).fetchone()
            if not row:
                raise not_found("Map layer")
            return self._layer(connection, row)

    def get_job(self, project_id: str, job_id: UUID | str) -> dict[str, Any]:
        with self.pool.connection() as connection:
            row = connection.execute(
                "SELECT * FROM si_jobs WHERE project_id=%s AND job_id=%s",
                (project_id, _uuid(job_id, "Job ID")),
            ).fetchone()
            if not row:
                raise not_found("Site Intelligence job")
            return self._job(row)

    def ready_map_jobs(self, *, limit: int = 100) -> list[dict[str, Any]]:
        with self.pool.connection() as connection:
            rows = connection.execute(
                """
                SELECT * FROM si_jobs WHERE job_type='map_derivative'
                  AND state IN ('queued','retry_wait')
                  AND (next_attempt_at IS NULL OR next_attempt_at<=clock_timestamp())
                ORDER BY created_at LIMIT %s
                """,
                (max(1, min(int(limit), 1000)),),
            ).fetchall()
        return [self._job(row) for row in rows]

    def list_context(self, project_id: str) -> dict[str, Any]:
        with self.pool.connection() as connection:
            sites = connection.execute(
                """
                SELECT site_id, name, created_by, created_at,
                       CASE WHEN boundary_world IS NULL THEN NULL ELSE ST_AsGeoJSON(boundary_world)::jsonb END AS boundary
                FROM si_sites WHERE project_id=%s ORDER BY created_at, site_id
                """,
                (project_id,),
            ).fetchall()
            layers = connection.execute(
                "SELECT * FROM si_map_layers WHERE project_id=%s ORDER BY created_at DESC, map_layer_id",
                (project_id,),
            ).fetchall()
            roofs = connection.execute(
                """
                SELECT *, ST_AsGeoJSON(normalized_boundary)::jsonb AS normalized_geojson,
                       CASE WHEN world_boundary IS NULL THEN NULL ELSE ST_AsGeoJSON(world_boundary)::jsonb END AS world_geojson
                FROM si_roof_sections WHERE project_id=%s ORDER BY created_at, roof_section_id
                """,
                (project_id,),
            ).fetchall()
            components = connection.execute(
                """
                SELECT *, ST_AsGeoJSON(normalized_geometry)::jsonb AS normalized_geojson,
                       CASE WHEN world_geometry IS NULL THEN NULL ELSE ST_AsGeoJSON(world_geometry)::jsonb END AS world_geojson
                FROM si_components WHERE project_id=%s ORDER BY created_at, component_id
                """,
                (project_id,),
            ).fetchall()
            return {
                "sites": [
                    {
                        "site_id": str(row["site_id"]),
                        "name": row["name"],
                        "boundary_world": copy.deepcopy(row["boundary"]),
                        "created_by": row["created_by"],
                        "created_at": _iso(row["created_at"]),
                    }
                    for row in sites
                ],
                "map_layers": [self._layer(connection, row) for row in layers],
                "roof_sections": [
                    {
                        "roof_section_id": str(row["roof_section_id"]),
                        "map_layer_id": str(row["map_layer_id"]),
                        "version": int(row["version"]),
                        "name": row["name"],
                        "normalized_boundary": copy.deepcopy(row["normalized_geojson"]),
                        "world_boundary": copy.deepcopy(row["world_geojson"]),
                        "created_by": row["created_by"],
                        "created_at": _iso(row["created_at"]),
                    }
                    for row in roofs
                ],
                "components": [
                    {
                        "component_id": str(row["component_id"]),
                        "roof_section_id": str(row["roof_section_id"]),
                        "version": int(row["version"]),
                        "name": row["name"],
                        "component_type": row["component_type"],
                        "normalized_geometry": copy.deepcopy(row["normalized_geojson"]),
                        "world_geometry": copy.deepcopy(row["world_geojson"]),
                        "created_by": row["created_by"],
                        "created_at": _iso(row["created_at"]),
                    }
                    for row in components
                ],
            }

    def enqueue_layer(
        self,
        *,
        project_id: str,
        actor: str,
        request: MapLayerCreate,
        source_name: str,
        source_sha256: str,
        source_bytes: int,
    ) -> dict[str, Any]:
        payload = {
            **request.model_dump(mode="json", exclude={"client_operation_id"}),
            "source_name": source_name,
            "source_sha256": source_sha256,
            "source_bytes": int(source_bytes),
        }
        request_sha = _digest(payload)
        idempotency_key = f"map-layer:{request.client_operation_id}"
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
                        "This map registration operation ID was reused with different source data",
                        status_code=409,
                    )
                layer = connection.execute(
                    "SELECT * FROM si_map_layers WHERE project_id=%s AND map_layer_id=%s",
                    (project_id, prior["resource_id"]),
                ).fetchone()
                if not layer:
                    raise RuntimeError("map registration job lost its layer")
                return {"map_layer": self._layer(connection, layer), "job": self._job(prior), "idempotency": "duplicate_same_payload"}

            if request.site_id:
                site = connection.execute(
                    "SELECT site_id FROM si_sites WHERE project_id=%s AND site_id=%s",
                    (project_id, request.site_id),
                ).fetchone()
                if not site:
                    raise not_found("Site")
                site_id = site["site_id"]
            else:
                site = connection.execute(
                    "SELECT site_id FROM si_sites WHERE project_id=%s AND lower(name)=lower(%s) ORDER BY created_at LIMIT 1",
                    (project_id, request.site_name),
                ).fetchone()
                site_id = site["site_id"] if site else uuid4()
                if not site:
                    connection.execute(
                        "INSERT INTO si_sites(site_id,project_id,name,created_by) VALUES(%s,%s,%s,%s)",
                        (site_id, project_id, request.site_name, actor),
                    )

            existing = connection.execute(
                """
                SELECT * FROM si_map_layers
                WHERE project_id=%s AND source_relative_path=%s
                  AND source_page=%s AND source_sha256=%s
                ORDER BY version DESC LIMIT 1
                """,
                (project_id, request.source_relative_path, request.source_page, source_sha256),
            ).fetchone()
            job_id = uuid4()
            if existing:
                result = {"map_layer_id": str(existing["map_layer_id"]), "reused": True}
                job = connection.execute(
                    """
                    INSERT INTO si_jobs(
                      job_id,project_id,job_type,resource_type,resource_id,
                      idempotency_key,request_sha256,request_payload,state,
                      result,requested_by,completed_at
                    ) VALUES (%s,%s,'map_derivative','map_layer',%s,%s,%s,%s::jsonb,'complete',%s::jsonb,%s,clock_timestamp())
                    RETURNING *
                    """,
                    (
                        job_id, project_id, existing["map_layer_id"], idempotency_key,
                        request_sha, Jsonb(payload), Jsonb(result), actor,
                    ),
                ).fetchone()
                return {"map_layer": self._layer(connection, existing), "job": self._job(job), "idempotency": "applied"}

            self._lock(connection, f"map-source:{project_id}:{request.source_relative_path}:{request.source_page}")
            version = connection.execute(
                """
                SELECT COALESCE(max(version),0)+1 AS version FROM si_map_layers
                WHERE project_id=%s AND source_relative_path=%s AND source_page=%s
                """,
                (project_id, request.source_relative_path, request.source_page),
            ).fetchone()["version"]
            connection.execute(
                """
                UPDATE si_map_layers SET state='changed'
                WHERE project_id=%s AND source_relative_path=%s AND source_page=%s
                  AND source_sha256<>%s AND state NOT IN ('changed','rejected')
                """,
                (project_id, request.source_relative_path, request.source_page, source_sha256),
            )
            map_layer_id = uuid4()
            layer = connection.execute(
                """
                INSERT INTO si_map_layers(
                  map_layer_id,project_id,site_id,version,state,
                  source_relative_path,source_name,source_sha256,source_page,
                  source_bytes,provider,provider_layer_id,attribution,created_by
                ) VALUES (%s,%s,%s,%s,'queued',%s,%s,%s,%s,%s,'project_document',%s,%s,%s)
                RETURNING *
                """,
                (
                    map_layer_id, project_id, site_id, version,
                    request.source_relative_path, source_name, source_sha256,
                    request.source_page, source_bytes,
                    f"{request.source_relative_path}#page={request.source_page}",
                    f"TRT project document: {source_name}", actor,
                ),
            ).fetchone()
            job = connection.execute(
                """
                INSERT INTO si_jobs(
                  job_id,project_id,job_type,resource_type,resource_id,
                  idempotency_key,request_sha256,request_payload,state,requested_by
                ) VALUES (%s,%s,'map_derivative','map_layer',%s,%s,%s,%s::jsonb,'queued',%s)
                RETURNING *
                """,
                (job_id, project_id, map_layer_id, idempotency_key, request_sha, Jsonb(payload), actor),
            ).fetchone()
            return {"map_layer": self._layer(connection, layer), "job": self._job(job), "idempotency": "applied"}

    def claim_job(self, project_id: str, job_id: UUID | str, *, job_type: str) -> dict[str, Any] | None:
        with self._connection() as connection:
            row = connection.execute(
                """
                UPDATE si_jobs
                SET state='running', attempt_count=attempt_count+1,
                    started_at=clock_timestamp(), safe_error=NULL
                WHERE project_id=%s AND job_id=%s AND job_type=%s
                  AND (state='queued' OR (state='retry_wait' AND COALESCE(next_attempt_at,clock_timestamp())<=clock_timestamp()))
                RETURNING *
                """,
                (project_id, _uuid(job_id, "Job ID"), job_type),
            ).fetchone()
            if not row:
                return None
            if job_type == "map_derivative":
                connection.execute(
                    "UPDATE si_map_layers SET state='processing' WHERE project_id=%s AND map_layer_id=%s AND state='queued'",
                    (project_id, row["resource_id"]),
                )
            return self._job(row)

    def complete_layer_job(
        self,
        project_id: str,
        job_id: UUID | str,
        layer_id: UUID | str,
        *,
        raster_object_key: str,
        raster_sha256: str,
        pixel_width: int,
        pixel_height: int,
    ) -> None:
        result = {
            "map_layer_id": str(layer_id),
            "raster_sha256": raster_sha256,
            "pixel_width": int(pixel_width),
            "pixel_height": int(pixel_height),
        }
        with self._connection() as connection:
            updated = connection.execute(
                """
                UPDATE si_map_layers
                SET state='preview', raster_object_key=%s, raster_sha256=%s,
                    pixel_width=%s, pixel_height=%s
                WHERE project_id=%s AND map_layer_id=%s AND state='processing'
                RETURNING map_layer_id
                """,
                (
                    raster_object_key, raster_sha256, pixel_width, pixel_height,
                    project_id, _uuid(layer_id, "Map layer ID"),
                ),
            ).fetchone()
            if not updated:
                raise SiteIntelligenceError(
                    "map_layer_state_conflict",
                    "The map layer changed while its derivative was rendering",
                    status_code=409,
                )
            connection.execute(
                """
                UPDATE si_jobs
                SET state='complete', result=%s::jsonb, completed_at=clock_timestamp(),
                    next_attempt_at=NULL, safe_error=NULL
                WHERE project_id=%s AND job_id=%s AND state='running'
                """,
                (Jsonb(result), project_id, _uuid(job_id, "Job ID")),
            )

    def mark_layer_changed(self, project_id: str, layer_id: UUID | str, reason: str) -> None:
        del reason
        with self._connection() as connection:
            connection.execute(
                "UPDATE si_map_layers SET state='changed' WHERE project_id=%s AND map_layer_id=%s",
                (project_id, _uuid(layer_id, "Map layer ID")),
            )

    def fail_job(
        self,
        project_id: str,
        job_id: UUID | str,
        *,
        code: str,
        message: str,
        retryable: bool,
    ) -> None:
        error = {"code": str(code)[:120], "message": str(message)[:500], "retryable": bool(retryable)}
        with self._connection() as connection:
            row = connection.execute(
                "SELECT attempt_count,resource_type,resource_id FROM si_jobs WHERE project_id=%s AND job_id=%s FOR UPDATE",
                (project_id, _uuid(job_id, "Job ID")),
            ).fetchone()
            if not row:
                return
            retry = bool(retryable and int(row["attempt_count"]) < 3)
            error["retryable"] = retry
            retry_delay_seconds = min(900, 30 * (2 ** max(0, int(row["attempt_count"]) - 1)))
            connection.execute(
                """
                UPDATE si_jobs SET state=%s, safe_error=%s::jsonb,
                  next_attempt_at=CASE WHEN %s THEN clock_timestamp()+(%s * interval '1 second') ELSE NULL END,
                  completed_at=CASE WHEN %s THEN NULL ELSE clock_timestamp() END
                WHERE project_id=%s AND job_id=%s
                """,
                (
                    "retry_wait" if retry else "failed", Jsonb(error), retry,
                    retry_delay_seconds, retry,
                    project_id, _uuid(job_id, "Job ID"),
                ),
            )
            if row["resource_type"] == "map_layer":
                connection.execute(
                    "UPDATE si_map_layers SET state=%s WHERE project_id=%s AND map_layer_id=%s AND state='processing'",
                    ("queued" if retry else "rejected", project_id, row["resource_id"]),
                )

    def save_calibration(
        self,
        project_id: str,
        layer_id: UUID | str,
        actor: str,
        request: CalibrationCreate,
    ) -> dict[str, Any]:
        selected_id = _uuid(layer_id, "Map layer ID")
        digest = _digest(request.model_dump(mode="json", exclude={"client_operation_id"}))
        with self._connection() as connection:
            self._lock(connection, f"calibration:{project_id}:{selected_id}")
            prior = connection.execute(
                "SELECT * FROM si_layer_registrations WHERE project_id=%s AND client_operation_id=%s",
                (project_id, request.client_operation_id),
            ).fetchone()
            if prior:
                if prior["request_sha256"] != digest:
                    raise SiteIntelligenceError(
                        "idempotency_conflict",
                        "This calibration operation ID was reused with different points",
                        status_code=409,
                    )
                layer = connection.execute(
                    "SELECT * FROM si_map_layers WHERE project_id=%s AND map_layer_id=%s",
                    (project_id, prior["map_layer_id"]),
                ).fetchone()
                return {"map_layer": self._layer(connection, layer), "idempotency": "duplicate_same_payload"}
            layer = connection.execute(
                "SELECT * FROM si_map_layers WHERE project_id=%s AND map_layer_id=%s FOR UPDATE",
                (project_id, selected_id),
            ).fetchone()
            if not layer:
                raise not_found("Map layer")
            if layer["state"] != "preview":
                raise SiteIntelligenceError(
                    "map_layer_not_calibratable",
                    "A rendered preview layer must be selected before calibration",
                    status_code=409,
                    context={"state": layer["state"]},
                )
            version = connection.execute(
                "SELECT COALESCE(max(version),0)+1 AS version FROM si_layer_registrations WHERE map_layer_id=%s",
                (selected_id,),
            ).fetchone()["version"]
            if request.method == "normalized_only":
                transform = None
                residual = None
                scale = None
            else:
                transform = derive_affine_calibration(request.control_points)
                residual = transform["residual_meters_rms"]
                scale = transform["local_scale_meters_per_unit"]
            connection.execute(
                """
                INSERT INTO si_layer_registrations(
                  registration_id,project_id,map_layer_id,client_operation_id,
                  request_sha256,version,method,control_points,transform,
                  residual_meters,local_scale_meters_per_unit,created_by
                ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s::jsonb,%s,%s,%s)
                """,
                (
                    uuid4(), project_id, selected_id, request.client_operation_id,
                    digest, version, request.method,
                    Jsonb([point.model_dump(mode="json") for point in request.control_points]),
                    Jsonb(transform) if transform else None, residual, scale, actor,
                ),
            )
            refreshed = connection.execute(
                "SELECT * FROM si_map_layers WHERE project_id=%s AND map_layer_id=%s",
                (project_id, selected_id),
            ).fetchone()
            return {"map_layer": self._layer(connection, refreshed), "idempotency": "applied"}

    def approve_layer(
        self,
        project_id: str,
        layer_id: UUID | str,
        actor: str,
        request: MapLayerApprove,
    ) -> dict[str, Any]:
        selected_id = _uuid(layer_id, "Map layer ID")
        digest = _digest(request.model_dump(mode="json", exclude={"client_operation_id"}))
        with self._connection() as connection:
            self._lock(connection, f"layer-approve:{project_id}:{selected_id}")
            layer = connection.execute(
                "SELECT * FROM si_map_layers WHERE project_id=%s AND map_layer_id=%s FOR UPDATE",
                (project_id, selected_id),
            ).fetchone()
            if not layer:
                raise not_found("Map layer")
            if layer["approval_operation_id"]:
                if layer["approval_operation_id"] == request.client_operation_id and layer["approval_request_sha256"] == digest:
                    return {"map_layer": self._layer(connection, layer), "idempotency": "duplicate_same_payload"}
                if layer["approval_operation_id"] == request.client_operation_id:
                    raise SiteIntelligenceError(
                        "idempotency_conflict",
                        "This approval operation ID was reused with different data",
                        status_code=409,
                    )
            if layer["state"] == "approved":
                raise SiteIntelligenceError(
                    "map_layer_already_approved",
                    "This layer is already approved under a different operation receipt",
                    status_code=409,
                )
            if layer["state"] != "preview":
                raise SiteIntelligenceError(
                    "map_layer_not_ready",
                    "Wait for the plan preview and calibration before approval",
                    status_code=409,
                    context={"state": layer["state"]},
                )
            registration = connection.execute(
                """
                SELECT * FROM si_layer_registrations
                WHERE project_id=%s AND map_layer_id=%s ORDER BY version DESC LIMIT 1
                FOR UPDATE
                """,
                (project_id, selected_id),
            ).fetchone()
            if not registration:
                raise SiteIntelligenceError(
                    "map_calibration_required",
                    "Choose normalized-only or save a world calibration before approval",
                    status_code=422,
                )
            if (
                registration["method"] != "normalized_only"
                and float(registration["residual_meters"] or 0) > self.max_calibration_residual_meters
            ):
                raise SiteIntelligenceError(
                    "calibration_residual_too_high",
                    f"Calibration residual exceeds the {self.max_calibration_residual_meters:g} m field threshold",
                    status_code=422,
                    context={"residual_meters": registration["residual_meters"]},
                )
            connection.execute(
                """
                UPDATE si_layer_registrations
                SET accepted=true,accepted_by=%s,accepted_at=clock_timestamp()
                WHERE registration_id=%s
                """,
                (actor, registration["registration_id"]),
            )
            refreshed = connection.execute(
                """
                UPDATE si_map_layers
                SET state='approved',approved_by=%s,approved_at=clock_timestamp(),
                    approval_operation_id=%s,approval_request_sha256=%s
                WHERE project_id=%s AND map_layer_id=%s
                RETURNING *
                """,
                (actor, request.client_operation_id, digest, project_id, selected_id),
            ).fetchone()
            return {"map_layer": self._layer(connection, refreshed), "idempotency": "applied"}

    def create_roof_section(
        self,
        project_id: str,
        actor: str,
        request: RoofSectionCreate,
    ) -> dict[str, Any]:
        digest = _digest(request.model_dump(mode="json", exclude={"client_operation_id"}))
        normalized_wkt = _polygon_wkt(request.normalized_boundary)
        world_wkt = _polygon_wkt(request.world_boundary, world=True) if request.world_boundary else None
        with self._connection() as connection:
            self._lock(connection, f"roof-section:{project_id}:{request.client_operation_id}")
            prior = connection.execute(
                "SELECT * FROM si_roof_sections WHERE project_id=%s AND client_operation_id=%s",
                (project_id, request.client_operation_id),
            ).fetchone()
            if prior:
                if prior["request_sha256"] != digest:
                    raise SiteIntelligenceError("idempotency_conflict", "Roof-section operation ID conflict", 409)
                return {"roof_section": self._roof_projection(connection, prior), "idempotency": "duplicate_same_payload"}
            layer = connection.execute(
                "SELECT state FROM si_map_layers WHERE project_id=%s AND map_layer_id=%s",
                (project_id, request.map_layer_id),
            ).fetchone()
            if not layer:
                raise not_found("Map layer")
            if layer["state"] != "approved":
                raise SiteIntelligenceError("map_layer_not_approved", "Roof sections require an approved map layer", 409)
            row = connection.execute(
                """
                INSERT INTO si_roof_sections(
                  roof_section_id,project_id,map_layer_id,client_operation_id,
                  request_sha256,version,name,normalized_boundary,world_boundary,created_by
                ) VALUES (
                  %s,%s,%s,%s,%s,1,%s,
                  ST_GeomFromText(%s::text,0),
                  CASE WHEN %s::text IS NULL THEN NULL ELSE ST_GeomFromText(%s::text,4326) END,
                  %s
                ) RETURNING *
                """,
                (
                    request.roof_section_id, project_id, request.map_layer_id,
                    request.client_operation_id, digest, request.name,
                    normalized_wkt, world_wkt, world_wkt, actor,
                ),
            ).fetchone()
            return {"roof_section": self._roof_projection(connection, row), "idempotency": "applied"}

    @staticmethod
    def _roof_projection(connection: Connection, row: dict[str, Any]) -> dict[str, Any]:
        geometry = connection.execute(
            """
            SELECT ST_AsGeoJSON(normalized_boundary)::jsonb AS normalized,
                   CASE WHEN world_boundary IS NULL THEN NULL ELSE ST_AsGeoJSON(world_boundary)::jsonb END AS world
            FROM si_roof_sections WHERE roof_section_id=%s
            """,
            (row["roof_section_id"],),
        ).fetchone()
        return {
            "roof_section_id": str(row["roof_section_id"]),
            "project_id": row["project_id"],
            "map_layer_id": str(row["map_layer_id"]),
            "version": int(row["version"]),
            "name": row["name"],
            "normalized_boundary": copy.deepcopy(geometry["normalized"]),
            "world_boundary": copy.deepcopy(geometry["world"]),
            "created_by": row["created_by"],
            "created_at": _iso(row["created_at"]),
        }

    def create_component(
        self,
        project_id: str,
        actor: str,
        request: ComponentCreate,
    ) -> dict[str, Any]:
        digest = _digest(request.model_dump(mode="json", exclude={"client_operation_id"}))
        geometry = request.normalized_geometry.model_dump(mode="json")
        with self._connection() as connection:
            self._lock(connection, f"component:{project_id}:{request.client_operation_id}")
            prior = connection.execute(
                "SELECT * FROM si_components WHERE project_id=%s AND client_operation_id=%s",
                (project_id, request.client_operation_id),
            ).fetchone()
            if prior:
                if prior["request_sha256"] != digest:
                    raise SiteIntelligenceError("idempotency_conflict", "Component operation ID conflict", 409)
                return {"component": self._component_projection(connection, prior), "idempotency": "duplicate_same_payload"}
            roof = connection.execute(
                "SELECT roof_section_id FROM si_roof_sections WHERE project_id=%s AND roof_section_id=%s",
                (project_id, request.roof_section_id),
            ).fetchone()
            if not roof:
                raise not_found("Roof section")
            row = connection.execute(
                """
                INSERT INTO si_components(
                  component_id,project_id,roof_section_id,client_operation_id,
                  request_sha256,version,name,component_type,
                  normalized_geometry,created_by
                ) VALUES (%s,%s,%s,%s,%s,1,%s,%s,ST_SetSRID(ST_GeomFromGeoJSON(%s),0),%s)
                RETURNING *
                """,
                (
                    request.component_id, project_id, request.roof_section_id,
                    request.client_operation_id, digest, request.name,
                    request.component_type, json.dumps(geometry), actor,
                ),
            ).fetchone()
            return {"component": self._component_projection(connection, row), "idempotency": "applied"}

    @staticmethod
    def _component_projection(connection: Connection, row: dict[str, Any]) -> dict[str, Any]:
        geometry = connection.execute(
            """
            SELECT ST_AsGeoJSON(normalized_geometry)::jsonb AS normalized,
                   CASE WHEN world_geometry IS NULL THEN NULL ELSE ST_AsGeoJSON(world_geometry)::jsonb END AS world
            FROM si_components WHERE component_id=%s
            """,
            (row["component_id"],),
        ).fetchone()
        return {
            "component_id": str(row["component_id"]),
            "project_id": row["project_id"],
            "roof_section_id": str(row["roof_section_id"]),
            "version": int(row["version"]),
            "name": row["name"],
            "component_type": row["component_type"],
            "normalized_geometry": copy.deepcopy(geometry["normalized"]),
            "world_geometry": copy.deepcopy(geometry["world"]),
            "created_by": row["created_by"],
            "created_at": _iso(row["created_at"]),
        }


__all__ = ["PostgresMapRepository"]
