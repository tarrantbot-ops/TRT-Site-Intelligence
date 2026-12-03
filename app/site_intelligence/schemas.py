"""Versioned request contracts for TRT Site Intelligence v1."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Actor(StrictModel):
    user: str = Field(min_length=1, max_length=160)
    role: str = Field(min_length=1, max_length=80)
    capabilities: frozenset[str] = Field(default_factory=frozenset)


class WorldPosition(StrictModel):
    latitude: float = Field(ge=-90, le=90)
    longitude: float = Field(ge=-180, le=180)
    altitude_meters: float | None = None
    gps_accuracy_meters: float = Field(ge=0, le=100_000)
    heading_degrees: float | None = Field(default=None, ge=0, lt=360)
    pitch_degrees: float | None = Field(default=None, ge=-180, le=180)
    roll_degrees: float | None = Field(default=None, ge=-180, le=180)


class SitePosition(StrictModel):
    map_layer_id: str = Field(min_length=1, max_length=160)
    roof_section_id: str | None = Field(default=None, max_length=160)
    normalized_x: float = Field(ge=0, le=1)
    normalized_y: float = Field(ge=0, le=1)
    placement_method: Literal["gps_transform", "camera_proposal", "manual", "capture_tap"]
    placement_accuracy_meters: float | None = Field(default=None, ge=0)


class WalkCreate(StrictModel):
    walk_id: UUID
    client_operation_id: UUID
    site_id: str | None = Field(default=None, max_length=160)
    map_layer_id: str = Field(min_length=1, max_length=160)
    device_started_at: datetime
    location_consent: bool
    device_installation_id: UUID


class TrackPoint(StrictModel):
    client_point_id: UUID
    sequence: int = Field(ge=0)
    captured_at: datetime
    position: WorldPosition


class TrackPointBatch(StrictModel):
    client_operation_id: UUID
    points: list[TrackPoint] = Field(min_length=1, max_length=500)

    @field_validator("points")
    @classmethod
    def unique_point_ids(cls, value: list[TrackPoint]) -> list[TrackPoint]:
        ids = [point.client_point_id for point in value]
        if len(ids) != len(set(ids)):
            raise ValueError("client_point_id must be unique within a batch")
        return value


class WalkEnd(StrictModel):
    client_operation_id: UUID
    device_ended_at: datetime


class ObservationCreate(StrictModel):
    observation_id: UUID
    client_operation_id: UUID
    walk_id: UUID
    captured_at: datetime
    # Location permission can be denied or a fix can be unavailable at capture
    # time. Preserve that absence instead of inventing a zero coordinate.
    raw_position: WorldPosition | None = None
    site_position: SitePosition
    title: str = Field(min_length=1, max_length=240)
    spoken_note: str = Field(default="", max_length=20_000)
    category: Literal["information", "good", "maintenance", "repair", "critical"] = "information"
    severity: Literal["info", "low", "medium", "high", "critical"] = "info"
    evidence_ids: list[UUID] = Field(default_factory=list, max_length=100)


class PinRevisionCreate(StrictModel):
    client_operation_id: UUID
    site_position: SitePosition
    reason: str = Field(min_length=1, max_length=1000)


class ObservationEvidenceCreate(StrictModel):
    client_operation_id: UUID
    evidence_ids: list[UUID] = Field(min_length=1, max_length=100)
    relationship: Literal["supporting", "before", "during", "after", "qa"] = "supporting"


class SyncOperation(StrictModel):
    client_operation_id: UUID
    type: Literal[
        "start_walk",
        "append_track_points",
        "end_walk",
        "create_observation",
        "append_pin_revision",
        "attach_observation_evidence",
    ]
    depends_on: list[UUID] = Field(default_factory=list, max_length=100)
    payload_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    payload: dict[str, Any]


class SyncRequest(StrictModel):
    device_installation_id: UUID
    operations: list[SyncOperation] = Field(min_length=1, max_length=100)

    @field_validator("operations")
    @classmethod
    def unique_operation_ids(cls, value: list[SyncOperation]) -> list[SyncOperation]:
        ids = [operation.client_operation_id for operation in value]
        if len(ids) != len(set(ids)):
            raise ValueError("client_operation_id must be unique within a sync request")
        return value
