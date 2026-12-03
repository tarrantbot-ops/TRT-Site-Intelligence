"""Provider-neutral map registration, calibration, and placement contracts."""

from __future__ import annotations

import hashlib
import json
import math
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .errors import SiteIntelligenceError
from .plans import (
    plan_source_facts,
    render_plan_preview,
    resolve_project_plan_record,
)


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class MapLayerCreate(StrictModel):
    client_operation_id: UUID
    source_relative_path: str = Field(min_length=1, max_length=1000)
    source_page: int = Field(default=1, ge=1, le=10_000)
    site_id: UUID | None = None
    site_name: str = Field(default="Main site", min_length=1, max_length=240)

    @field_validator("source_relative_path")
    @classmethod
    def project_relative_source(cls, value: str) -> str:
        path = Path(value)
        if path.is_absolute() or ".." in path.parts or "\x00" in value:
            raise ValueError("map source must be a project-relative document path")
        return path.as_posix()


class CalibrationPoint(StrictModel):
    normalized_x: float = Field(ge=0, le=1)
    normalized_y: float = Field(ge=0, le=1)
    latitude: float = Field(ge=-90, le=90)
    longitude: float = Field(ge=-180, le=180)
    label: str = Field(default="", max_length=240)


class CalibrationCreate(StrictModel):
    client_operation_id: UUID
    method: Literal["georeferenced", "control_points", "normalized_only"]
    control_points: list[CalibrationPoint] = Field(default_factory=list, max_length=100)

    @model_validator(mode="after")
    def mode_shape(self):
        if self.method == "normalized_only" and self.control_points:
            raise ValueError("normalized-only layers do not accept world control points")
        if self.method != "normalized_only" and len(self.control_points) < 3:
            raise ValueError("world calibration requires at least three control points")
        pairs = {(point.normalized_x, point.normalized_y) for point in self.control_points}
        if len(pairs) != len(self.control_points):
            raise ValueError("calibration control points must use distinct plan coordinates")
        return self


class MapLayerApprove(StrictModel):
    client_operation_id: UUID
    note: str = Field(default="", max_length=2000)


class NormalizedPoint(StrictModel):
    x: float = Field(ge=0, le=1)
    y: float = Field(ge=0, le=1)


class WorldPoint(StrictModel):
    latitude: float = Field(ge=-90, le=90)
    longitude: float = Field(ge=-180, le=180)


class RoofSectionCreate(StrictModel):
    roof_section_id: UUID
    client_operation_id: UUID
    map_layer_id: UUID
    name: str = Field(min_length=1, max_length=240)
    normalized_boundary: list[NormalizedPoint] = Field(min_length=3, max_length=2000)
    world_boundary: list[WorldPoint] | None = Field(default=None, min_length=3, max_length=2000)


class NormalizedGeometry(StrictModel):
    type: Literal["Point", "LineString", "Polygon"]
    coordinates: Any

    @model_validator(mode="after")
    def bounded_shape(self):
        def point(value: Any) -> tuple[float, float]:
            if not isinstance(value, (list, tuple)) or len(value) != 2:
                raise ValueError("geometry points must contain normalized X and Y")
            x, y = float(value[0]), float(value[1])
            if not 0 <= x <= 1 or not 0 <= y <= 1:
                raise ValueError("geometry coordinates must remain between zero and one")
            return x, y

        if self.type == "Point":
            point(self.coordinates)
        elif self.type == "LineString":
            if not isinstance(self.coordinates, list) or len(self.coordinates) < 2:
                raise ValueError("a component line requires at least two points")
            for value in self.coordinates:
                point(value)
        else:
            rings = self.coordinates
            if not isinstance(rings, list) or not rings or not isinstance(rings[0], list) or len(rings[0]) < 3:
                raise ValueError("a component polygon requires an exterior ring")
            for ring in rings:
                for value in ring:
                    point(value)
        return self


class ComponentCreate(StrictModel):
    component_id: UUID
    client_operation_id: UUID
    roof_section_id: UUID
    name: str = Field(min_length=1, max_length=240)
    component_type: str = Field(min_length=1, max_length=120)
    normalized_geometry: NormalizedGeometry


def _canonical_sha256(value: Any) -> str:
    if hasattr(value, "model_dump"):
        value = value.model_dump(mode="json")
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    ).hexdigest()


def _solve_three(matrix: list[list[float]], vector: list[float]) -> list[float]:
    augmented = [list(row) + [float(vector[index])] for index, row in enumerate(matrix)]
    for column in range(3):
        pivot = max(range(column, 3), key=lambda row: abs(augmented[row][column]))
        if abs(augmented[pivot][column]) < 1e-12:
            raise SiteIntelligenceError(
                "calibration_geometry_invalid",
                "Calibration points must span the plan rather than lie on one line",
                status_code=422,
            )
        augmented[column], augmented[pivot] = augmented[pivot], augmented[column]
        divisor = augmented[column][column]
        augmented[column] = [value / divisor for value in augmented[column]]
        for row in range(3):
            if row == column:
                continue
            factor = augmented[row][column]
            augmented[row] = [
                augmented[row][index] - factor * augmented[column][index]
                for index in range(4)
            ]
    return [augmented[index][3] for index in range(3)]


def _least_squares(points: list[CalibrationPoint], target: str) -> list[float]:
    rows = [[point.normalized_x, point.normalized_y, 1.0] for point in points]
    values = [float(getattr(point, target)) for point in points]
    normal = [[sum(row[i] * row[j] for row in rows) for j in range(3)] for i in range(3)]
    projected = [sum(row[i] * value for row, value in zip(rows, values)) for i in range(3)]
    return _solve_three(normal, projected)


def _haversine_meters(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    radius = 6_371_008.8
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dlat = p2 - p1
    dlon = math.radians(lon2 - lon1)
    value = math.sin(dlat / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dlon / 2) ** 2
    return radius * 2 * math.atan2(math.sqrt(value), math.sqrt(max(0.0, 1 - value)))


def derive_affine_calibration(points: list[CalibrationPoint]) -> dict[str, Any]:
    """Fit normalized plan XY to WGS84 and report honest residual/scale."""

    longitude = _least_squares(points, "longitude")
    latitude = _least_squares(points, "latitude")
    errors = []
    for point in points:
        predicted_lon = longitude[0] * point.normalized_x + longitude[1] * point.normalized_y + longitude[2]
        predicted_lat = latitude[0] * point.normalized_x + latitude[1] * point.normalized_y + latitude[2]
        errors.append(_haversine_meters(point.latitude, point.longitude, predicted_lat, predicted_lon))
    rms = math.sqrt(sum(value * value for value in errors) / len(errors))
    center_lat = sum(point.latitude for point in points) / len(points)
    meters_per_lon_degree = 111_320.0 * max(0.01, math.cos(math.radians(center_lat)))
    meters_per_lat_degree = 110_574.0
    x_scale = math.hypot(longitude[0] * meters_per_lon_degree, latitude[0] * meters_per_lat_degree)
    y_scale = math.hypot(longitude[1] * meters_per_lon_degree, latitude[1] * meters_per_lat_degree)
    determinant = longitude[0] * latitude[1] - longitude[1] * latitude[0]
    if abs(determinant) < 1e-14:
        raise SiteIntelligenceError(
            "calibration_geometry_invalid",
            "The fitted plan-to-world transform cannot be inverted",
            status_code=422,
        )
    return {
        "type": "affine_wgs84_v1",
        "longitude": longitude,
        "latitude": latitude,
        "determinant": determinant,
        "residual_meters_rms": rms,
        "max_error_meters": max(errors),
        "control_point_count": len(points),
        "local_scale_meters_per_unit": (x_scale + y_scale) / 2,
    }


def world_to_normalized(transform: dict[str, Any], *, latitude: float, longitude: float) -> tuple[float, float]:
    lon = [float(value) for value in transform["longitude"]]
    lat = [float(value) for value in transform["latitude"]]
    determinant = lon[0] * lat[1] - lon[1] * lat[0]
    if abs(determinant) < 1e-14:
        raise SiteIntelligenceError(
            "spatial_scale_unavailable",
            "This plan calibration cannot convert a GPS position",
            status_code=422,
        )
    shifted_lon = float(longitude) - lon[2]
    shifted_lat = float(latitude) - lat[2]
    x = (shifted_lon * lat[1] - lon[1] * shifted_lat) / determinant
    y = (lon[0] * shifted_lat - shifted_lon * lat[0]) / determinant
    return x, y


class MapCoordinator:
    """Durable map-layer job coordinator with a bounded local worker pool."""

    def __init__(
        self,
        *,
        repository: Any,
        document_lookup: Any,
        object_store: Any,
        download_ttl_seconds: int = 300,
        max_preview_dimension: int = 2400,
        max_workers: int = 2,
    ) -> None:
        self.repository = repository
        self.document_lookup = document_lookup
        self.object_store = object_store
        self.download_ttl_seconds = max(30, min(int(download_ttl_seconds), 3600))
        self.max_preview_dimension = max(640, min(int(max_preview_dimension), 4096))
        self.executor = ThreadPoolExecutor(
            max_workers=max(1, min(int(max_workers), 4)),
            thread_name_prefix="trt-si-map",
        )

    def close(self) -> None:
        self.executor.shutdown(wait=False, cancel_futures=False)

    def enqueue(self, project_id: str, actor: str, request: MapLayerCreate) -> dict[str, Any]:
        source = resolve_project_plan_record(
            self.document_lookup(project_id),
            request.source_relative_path,
        )
        facts = plan_source_facts(source.path)
        result = self.repository.enqueue_layer(
            project_id=project_id,
            actor=actor,
            request=request,
            source_name=source.name,
            source_sha256=facts.sha256,
            source_bytes=facts.bytes,
        )
        if result["job"]["state"] in {"queued", "retry_wait"}:
            self.executor.submit(self.process_job, project_id, result["job"]["job_id"])
        return result

    def process_job(self, project_id: str, job_id: UUID | str) -> None:
        job = self.repository.claim_job(project_id, job_id, job_type="map_derivative")
        if not job:
            return
        try:
            layer = self.repository.get_layer(project_id, job["resource_id"])
            source = resolve_project_plan_record(
                self.document_lookup(project_id),
                layer["source_relative_path"],
            )
            preview = render_plan_preview(
                source.path,
                page=int(layer["source_page"]),
                max_dimension=self.max_preview_dimension,
            )
            if (
                preview.source_sha256 != layer["source_sha256"]
                or preview.source_bytes != layer["source_bytes"]
            ):
                self.repository.mark_layer_changed(
                    project_id,
                    layer["map_layer_id"],
                    "source_document_drift",
                )
                raise SiteIntelligenceError(
                    "plan_source_changed",
                    "The project plan changed after map registration; register the new version",
                    status_code=409,
                )
            object_key = (
                f"projects/{hashlib.sha256(project_id.encode()).hexdigest()[:12]}"
                f"/site-intelligence/maps/{layer['map_layer_id']}/page-{layer['source_page']}.png"
            )
            receipt = self.object_store.put_private(
                object_key,
                preview.content,
                mime_type="image/png",
            )
            self.repository.complete_layer_job(
                project_id,
                job_id,
                layer["map_layer_id"],
                raster_object_key=receipt["object_key"],
                raster_sha256=receipt["sha256"],
                pixel_width=preview.width,
                pixel_height=preview.height,
            )
        except Exception as exc:
            self.repository.fail_job(
                project_id,
                job_id,
                code=getattr(exc, "code", "map_derivative_failed"),
                message=str(getattr(exc, "message", "Map derivative generation failed")),
                retryable=bool(getattr(exc, "retryable", False)),
            )

    def get_layer(self, project_id: str, layer_id: UUID | str) -> dict[str, Any]:
        layer = self.repository.get_layer(project_id, layer_id)
        object_key = layer.pop("raster_object_key", None)
        if object_key:
            layer["raster_access"] = self.object_store.create_download_url(
                object_key,
                ttl_seconds=self.download_ttl_seconds,
            )
        return layer

    def resume_pending(self, *, limit: int = 100) -> int:
        jobs = self.repository.ready_map_jobs(limit=limit)
        for job in jobs:
            self.executor.submit(self.process_job, job["project_id"], job["job_id"])
        return len(jobs)


__all__ = [
    "CalibrationCreate",
    "CalibrationPoint",
    "ComponentCreate",
    "MapCoordinator",
    "MapLayerApprove",
    "MapLayerCreate",
    "NormalizedGeometry",
    "RoofSectionCreate",
    "derive_affine_calibration",
    "world_to_normalized",
]
