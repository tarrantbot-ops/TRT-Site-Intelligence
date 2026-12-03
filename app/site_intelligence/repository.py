"""Persistence interface and a deliberately test-only in-memory adapter.

Production must supply the Postgres/PostGIS implementation described by the
Site Intelligence specification.  The memory adapter exists so the HTTP,
authorization, idempotency, and immutable-evidence contracts can be tested
without implying that SQLite or process memory is production spatial storage.
"""

from __future__ import annotations

import copy
import hashlib
import json
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Protocol
from uuid import UUID, uuid4

from .errors import SiteIntelligenceError, not_found
from .ai import VerificationRequest, accept_provider_output, verify_draft
from .lifecycle import (
    ObservationEventCreate,
    RepairCreate,
    RepairEvidenceCreate,
    VerificationCreate,
    apply_event,
)
from .schemas import (
    Actor,
    ObservationCreate,
    ObservationEvidenceCreate,
    PinRevisionCreate,
    TrackPointBatch,
    WalkCreate,
    WalkEnd,
)


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def payload_sha256(payload: Any) -> str:
    if hasattr(payload, "model_dump"):
        payload = payload.model_dump(mode="json")
    encoded = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


@dataclass(slots=True)
class OperationResult:
    value: dict[str, Any]
    duplicate: bool = False


class SiteIntelligenceRepository(Protocol):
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
    ) -> None: ...
    def operation_applied(self, project_id: str, operation_id: UUID | str) -> bool: ...
    def active_walk(self, project_id: str, actor_user: str) -> dict[str, Any] | None: ...
    def start_walk(self, project_id: str, actor: Actor, request: WalkCreate) -> OperationResult: ...
    def get_walk(self, project_id: str, walk_id: UUID | str) -> dict[str, Any]: ...
    def append_track_points(
        self,
        project_id: str,
        walk_id: UUID | str,
        actor: Actor,
        request: TrackPointBatch,
    ) -> OperationResult: ...
    def end_walk(
        self,
        project_id: str,
        walk_id: UUID | str,
        actor: Actor,
        request: WalkEnd,
    ) -> OperationResult: ...
    def create_observation(
        self,
        project_id: str,
        actor: Actor,
        request: ObservationCreate,
    ) -> OperationResult: ...
    def get_observation(self, project_id: str, observation_id: UUID | str) -> dict[str, Any]: ...
    def list_observations(self, project_id: str, **filters: Any) -> list[dict[str, Any]]: ...
    def append_pin_revision(
        self,
        project_id: str,
        observation_id: UUID | str,
        actor: Actor,
        request: PinRevisionCreate,
    ) -> OperationResult: ...
    def attach_observation_evidence(
        self,
        project_id: str,
        observation_id: UUID | str,
        actor: Actor,
        request: ObservationEvidenceCreate,
    ) -> OperationResult: ...
    def append_verification(
        self,
        project_id: str,
        observation_id: UUID | str,
        actor: Actor,
        request: VerificationCreate,
    ) -> OperationResult: ...
    def create_repair(
        self,
        project_id: str,
        observation_id: UUID | str,
        actor: Actor,
        request: RepairCreate,
    ) -> OperationResult: ...
    def append_repair_evidence(
        self,
        project_id: str,
        repair_id: UUID | str,
        actor: Actor,
        request: RepairEvidenceCreate,
    ) -> OperationResult: ...
    def append_observation_event(
        self,
        project_id: str,
        observation_id: UUID | str,
        actor: Actor,
        request: ObservationEventCreate,
    ) -> OperationResult: ...


class UnavailableSiteIntelligenceRepository:
    """Fail closed until the configured Postgres/PostGIS adapter is installed."""

    @staticmethod
    def _disabled(*_args, **_kwargs):
        raise SiteIntelligenceError(
            "site_intelligence_storage_unavailable",
            "Site Intelligence spatial storage is not configured",
            status_code=503,
            retryable=False,
        )

    operation_applied = _disabled
    record_audit = _disabled
    active_walk = _disabled
    start_walk = _disabled
    get_walk = _disabled
    append_track_points = _disabled
    end_walk = _disabled
    create_observation = _disabled
    get_observation = _disabled
    list_observations = _disabled
    append_pin_revision = _disabled
    attach_observation_evidence = _disabled
    append_verification = _disabled
    create_repair = _disabled
    append_repair_evidence = _disabled
    append_observation_event = _disabled


class MemorySiteIntelligenceRepository:
    """Thread-safe contract fake.  Refuses construction unless marked for tests."""

    def __init__(self, *, test_mode: bool = False, first_observation_number: int = 1):
        if not test_mode:
            raise RuntimeError(
                "MemorySiteIntelligenceRepository is test-only; configure Postgres/PostGIS for runtime use"
            )
        self._lock = threading.RLock()
        self._walks: dict[str, dict[str, Any]] = {}
        self._track_points: dict[str, dict[str, dict[str, Any]]] = {}
        self._observations: dict[str, dict[str, Any]] = {}
        self._operations: dict[tuple[str, str], dict[str, Any]] = {}
        self.audit_log: list[dict[str, Any]] = []
        self._observation_numbers: dict[str, int] = {}
        self._first_observation_number = max(1, int(first_observation_number))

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
        with self._lock:
            self.audit_log.append({
                "project_id": project_id,
                "actor": str(actor),
                "action": str(action),
                "resource_type": str(resource_type),
                "resource_id": str(resource_id),
                "correlation_id": str(correlation_id),
                "before_sha256": payload_sha256(before) if before is not None else None,
                "after_sha256": payload_sha256(after) if after is not None else None,
                "context": self._copy(context or {}),
                "created_at": utc_now(),
            })

    @staticmethod
    def _copy(value: Any) -> Any:
        return copy.deepcopy(value)

    @staticmethod
    def _request_payload(request: Any) -> dict[str, Any]:
        return request.model_dump(mode="json", exclude={"client_operation_id"})

    def _idempotent(
        self,
        project_id: str,
        operation_id: UUID | str,
        digest: str,
        apply: Callable[[], dict[str, Any]],
    ) -> OperationResult:
        key = (project_id, str(operation_id))
        prior = self._operations.get(key)
        if prior:
            if prior["payload_sha256"] != digest:
                raise SiteIntelligenceError(
                    "idempotency_conflict",
                    "This client operation ID was already used with different data",
                    status_code=409,
                    context={"client_operation_id": str(operation_id)},
                )
            return OperationResult(self._copy(prior["value"]), duplicate=True)
        value = apply()
        self._operations[key] = {
            "payload_sha256": digest,
            "value": self._copy(value),
            "applied_at": utc_now(),
        }
        return OperationResult(self._copy(value), duplicate=False)

    def operation_applied(self, project_id: str, operation_id: UUID | str) -> bool:
        """Return true only for a successfully committed idempotent operation."""
        with self._lock:
            return (project_id, str(operation_id)) in self._operations

    def active_walk(self, project_id: str, actor_user: str) -> dict[str, Any] | None:
        with self._lock:
            for walk in self._walks.values():
                if (
                    walk["project_id"] == project_id
                    and walk["inspector"] == actor_user
                    and walk["status"] == "active"
                ):
                    return self._copy(walk)
        return None

    def start_walk(self, project_id: str, actor: Actor, request: WalkCreate) -> OperationResult:
        digest = payload_sha256(self._request_payload(request))
        with self._lock:
            def apply() -> dict[str, Any]:
                active = self.active_walk(project_id, actor.user)
                if active:
                    raise SiteIntelligenceError(
                        "active_walk_exists",
                        "End or resume the current site walk before starting another",
                        status_code=409,
                        context={"active_walk_id": active["walk_id"]},
                    )
                walk_id = str(request.walk_id)
                existing = self._walks.get(walk_id)
                if existing:
                    raise SiteIntelligenceError(
                        "resource_id_conflict",
                        "This walk ID is already in use",
                        status_code=409,
                    )
                if not request.location_consent:
                    raise SiteIntelligenceError(
                        "location_consent_required",
                        "Location consent is required before a site walk can start",
                        status_code=422,
                    )
                record = {
                    "schema_version": 1,
                    "walk_id": walk_id,
                    "project_id": project_id,
                    "site_id": request.site_id,
                    "map_layer_id": request.map_layer_id,
                    "device_installation_id": str(request.device_installation_id),
                    "inspector": actor.user,
                    "status": "active",
                    "device_started_at": request.device_started_at.isoformat(),
                    "server_started_at": utc_now(),
                    "device_ended_at": None,
                    "server_ended_at": None,
                    "track_point_count": 0,
                    "observation_count": 0,
                }
                self._walks[walk_id] = record
                self._track_points[walk_id] = {}
                return record

            return self._idempotent(project_id, request.client_operation_id, digest, apply)

    def get_walk(self, project_id: str, walk_id: UUID | str) -> dict[str, Any]:
        with self._lock:
            walk = self._walks.get(str(walk_id))
            if not walk or walk["project_id"] != project_id:
                raise not_found("Site walk")
            return self._copy(walk)

    def append_track_points(
        self,
        project_id: str,
        walk_id: UUID | str,
        actor: Actor,
        request: TrackPointBatch,
    ) -> OperationResult:
        digest = payload_sha256(self._request_payload(request))
        with self._lock:
            def apply() -> dict[str, Any]:
                walk = self.get_walk(project_id, walk_id)
                if walk["status"] != "active":
                    raise SiteIntelligenceError(
                        "walk_not_active",
                        "This site walk has ended and cannot accept new GPS points",
                        status_code=409,
                    )
                points = self._track_points[str(walk_id)]
                appended = 0
                duplicates = 0
                for point in request.points:
                    key = str(point.client_point_id)
                    record = point.model_dump(mode="json")
                    prior = points.get(key)
                    if prior:
                        if payload_sha256(prior) != payload_sha256(record):
                            raise SiteIntelligenceError(
                                "track_point_conflict",
                                "A GPS point ID was replayed with different evidence",
                                status_code=409,
                                context={"client_point_id": key},
                            )
                        duplicates += 1
                        continue
                    points[key] = record
                    appended += 1
                stored = self._walks[str(walk_id)]
                stored["track_point_count"] = len(points)
                stored["updated_at"] = utc_now()
                return {
                    "walk_id": str(walk_id),
                    "appended": appended,
                    "duplicate_points": duplicates,
                    "track_point_count": len(points),
                }

            return self._idempotent(project_id, request.client_operation_id, digest, apply)

    def end_walk(
        self,
        project_id: str,
        walk_id: UUID | str,
        actor: Actor,
        request: WalkEnd,
    ) -> OperationResult:
        digest = payload_sha256(self._request_payload(request))
        with self._lock:
            def apply() -> dict[str, Any]:
                current = self.get_walk(project_id, walk_id)
                stored = self._walks[str(walk_id)]
                if current["status"] == "active":
                    stored["status"] = "ended"
                    stored["device_ended_at"] = request.device_ended_at.isoformat()
                    stored["server_ended_at"] = utc_now()
                return stored

            return self._idempotent(project_id, request.client_operation_id, digest, apply)

    def _next_observation_code(self, project_id: str) -> str:
        number = self._observation_numbers.get(project_id, self._first_observation_number - 1) + 1
        self._observation_numbers[project_id] = number
        return f"OBS-{number:04d}"

    def create_observation(
        self,
        project_id: str,
        actor: Actor,
        request: ObservationCreate,
    ) -> OperationResult:
        digest = payload_sha256(self._request_payload(request))
        with self._lock:
            def apply() -> dict[str, Any]:
                walk = self.get_walk(project_id, request.walk_id)
                observation_id = str(request.observation_id)
                if observation_id in self._observations:
                    raise SiteIntelligenceError(
                        "resource_id_conflict",
                        "This observation ID is already in use",
                        status_code=409,
                    )
                raw_position = (
                    request.raw_position.model_dump(mode="json")
                    if request.raw_position is not None
                    else None
                )
                initial_site_position = request.site_position.model_dump(mode="json")
                now = utc_now()
                first_revision = {
                    "revision_id": str(uuid4()),
                    "revision_number": 1,
                    "site_position": self._copy(initial_site_position),
                    "reason": "Initial capture placement",
                    "actor": actor.user,
                    "created_at": now,
                }
                record = {
                    "schema_version": 1,
                    "observation_id": observation_id,
                    "display_code": self._next_observation_code(project_id),
                    "project_id": project_id,
                    "walk_id": str(request.walk_id),
                    "inspector": actor.user,
                    "captured_at": request.captured_at.isoformat(),
                    "created_at": now,
                    "title": request.title,
                    "spoken_note": request.spoken_note,
                    "category": request.category,
                    "severity": request.severity,
                    "status": "observed",
                    # Raw evidence is never rewritten by pin correction.
                    "raw_position": raw_position,
                    "initial_site_position": self._copy(initial_site_position),
                    "current_site_position": self._copy(initial_site_position),
                    "pin_revisions": [first_revision],
                    "evidence_ids": [str(item) for item in request.evidence_ids],
                    "evidence_links": [
                        {
                            "evidence_id": str(item),
                            "relationship": "capture",
                            "attached_by": actor.user,
                            "attached_at": now,
                        }
                        for item in request.evidence_ids
                    ],
                    "ai_interpretations": [],
                    "verifications": [],
                    "events": [],
                    "repairs": [],
                }
                self._observations[observation_id] = record
                self._walks[str(request.walk_id)]["observation_count"] += 1
                return record

            return self._idempotent(project_id, request.client_operation_id, digest, apply)

    def attach_observation_evidence(
        self,
        project_id: str,
        observation_id: UUID | str,
        actor: Actor,
        request: ObservationEvidenceCreate,
    ) -> OperationResult:
        digest = payload_sha256(self._request_payload(request))
        with self._lock:
            def apply() -> dict[str, Any]:
                self.get_observation(project_id, observation_id)
                stored = self._observations[str(observation_id)]
                prior = {
                    (item["evidence_id"], item["relationship"])
                    for item in stored.get("evidence_links") or []
                }
                now = utc_now()
                for evidence_id in request.evidence_ids:
                    key = (str(evidence_id), request.relationship)
                    if key in prior:
                        continue
                    stored.setdefault("evidence_ids", []).append(str(evidence_id))
                    stored.setdefault("evidence_links", []).append({
                        "evidence_id": str(evidence_id),
                        "relationship": request.relationship,
                        "attached_by": actor.user,
                        "attached_at": now,
                    })
                    prior.add(key)
                stored["evidence_ids"] = list(dict.fromkeys(stored["evidence_ids"]))
                stored["updated_at"] = now
                return stored

            return self._idempotent(project_id, request.client_operation_id, digest, apply)

    def get_observation(self, project_id: str, observation_id: UUID | str) -> dict[str, Any]:
        with self._lock:
            observation = self._observations.get(str(observation_id))
            if not observation or observation["project_id"] != project_id:
                raise not_found("Observation")
            return self._copy(observation)

    def list_observations(self, project_id: str, **filters: Any) -> list[dict[str, Any]]:
        with self._lock:
            records = [
                self._copy(record)
                for record in self._observations.values()
                if record["project_id"] == project_id
            ]
        if filters.get("near_component_id"):
            raise SiteIntelligenceError(
                "spatial_scale_unavailable",
                "Physical-distance filtering requires PostGIS component geometry and an accepted scale",
                status_code=422,
            )
        if filters.get("walk_id"):
            records = [item for item in records if str(item.get("walk_id")) == str(filters["walk_id"])]
        if filters.get("roof_section_id"):
            records = [
                item for item in records
                if str((item.get("current_site_position") or item.get("site_position") or {}).get("roof_section_id"))
                == str(filters["roof_section_id"])
            ]
        for key in ("status", "category", "severity"):
            if filters.get(key):
                records = [item for item in records if str(item.get(key)) == str(filters[key])]
        if filters.get("assignee"):
            records = [
                item for item in records
                if any(str(repair.get("assigned_to")) == str(filters["assignee"]) for repair in item.get("repairs") or [])
            ]
        if filters.get("captured_after"):
            threshold = filters["captured_after"].isoformat()
            records = [item for item in records if str(item.get("captured_at") or "") >= threshold]
        if filters.get("captured_before"):
            threshold = filters["captured_before"].isoformat()
            records = [item for item in records if str(item.get("captured_at") or "") <= threshold]
        records.sort(key=lambda item: (item["captured_at"], item["display_code"]), reverse=True)
        return records

    def append_pin_revision(
        self,
        project_id: str,
        observation_id: UUID | str,
        actor: Actor,
        request: PinRevisionCreate,
    ) -> OperationResult:
        digest = payload_sha256(self._request_payload(request))
        with self._lock:
            def apply() -> dict[str, Any]:
                current = self.get_observation(project_id, observation_id)
                stored = self._observations[str(observation_id)]
                revision = {
                    "revision_id": str(uuid4()),
                    "revision_number": len(current["pin_revisions"]) + 1,
                    "site_position": request.site_position.model_dump(mode="json"),
                    "reason": request.reason,
                    "actor": actor.user,
                    "created_at": utc_now(),
                }
                stored["pin_revisions"].append(revision)
                stored["current_site_position"] = self._copy(revision["site_position"])
                stored["updated_at"] = revision["created_at"]
                return stored

            return self._idempotent(project_id, request.client_operation_id, digest, apply)

    def add_ai_draft_for_test(
        self,
        project_id: str,
        observation_id: UUID | str,
        provider_payload: dict[str, Any],
    ) -> dict[str, Any]:
        """Worker-boundary helper available only on the explicit test fake."""
        with self._lock:
            self.get_observation(project_id, observation_id)
            draft = accept_provider_output(provider_payload)
            stored = self._observations[str(observation_id)]
            stored["ai_interpretations"].append(self._copy(draft))
            return self._copy(draft)

    def append_verification(
        self,
        project_id: str,
        observation_id: UUID | str,
        actor: Actor,
        request: VerificationCreate,
    ) -> OperationResult:
        digest = payload_sha256(self._request_payload(request))
        with self._lock:
            def apply() -> dict[str, Any]:
                current = self.get_observation(project_id, observation_id)
                draft = next(
                    (
                        item
                        for item in current["ai_interpretations"]
                        if item.get("ai_interpretation_id") == str(request.ai_interpretation_id)
                    ),
                    None,
                )
                if not draft:
                    raise not_found("AI interpretation")
                verification = verify_draft(
                    draft,
                    VerificationRequest(
                        decision=request.decision,
                        reason=request.reason,
                        corrected_finding=request.corrected_finding,
                    ),
                    actor=actor.user,
                    version=len(current["verifications"]) + 1,
                )
                stored = self._observations[str(observation_id)]
                stored["verifications"].append(verification)
                if verification["verified_finding"] is not None:
                    stored["verified_finding"] = self._copy(verification["verified_finding"])
                    prior = stored["status"]
                    stored["status"] = "verified"
                    stored["events"].append({
                        "event_id": str(uuid4()),
                        "event_type": "verified",
                        "from_status": prior,
                        "to_status": "verified",
                        "repair_id": None,
                        "occurred_at": verification["created_at"],
                        "reason": request.reason,
                        "disposition": None,
                        "actor": actor.user,
                    })
                stored["updated_at"] = verification["created_at"]
                return stored

            return self._idempotent(project_id, request.client_operation_id, digest, apply)

    def create_repair(
        self,
        project_id: str,
        observation_id: UUID | str,
        actor: Actor,
        request: RepairCreate,
    ) -> OperationResult:
        digest = payload_sha256(self._request_payload(request))
        with self._lock:
            def apply() -> dict[str, Any]:
                current = self.get_observation(project_id, observation_id)
                if current["status"] not in {"verified", "reopened"}:
                    raise SiteIntelligenceError(
                        "invalid_lifecycle_transition",
                        "A work order can be linked only to a verified or reopened observation",
                        status_code=409,
                        context={"current_status": current["status"]},
                    )
                if any(item["repair_id"] == str(request.repair_id) for item in current["repairs"]):
                    raise SiteIntelligenceError("resource_id_conflict", "This repair ID is already in use", 409)
                now = utc_now()
                repair = {
                    "repair_id": str(request.repair_id),
                    "attempt_number": len(current["repairs"]) + 1,
                    "work_order_reference": request.work_order_reference,
                    "assigned_to": request.assigned_to,
                    "note": request.note,
                    "evidence": [],
                    "created_by": actor.user,
                    "created_at": now,
                }
                stored = self._observations[str(observation_id)]
                prior = stored["status"]
                stored["repairs"].append(repair)
                stored["status"] = "work_ordered"
                stored["events"].append({
                    "event_id": str(uuid4()),
                    "event_type": "work_order_linked",
                    "from_status": prior,
                    "to_status": "work_ordered",
                    "repair_id": repair["repair_id"],
                    "occurred_at": now,
                    "reason": request.note,
                    "disposition": None,
                    "actor": actor.user,
                    "work_order_reference": request.work_order_reference,
                })
                stored["updated_at"] = now
                return stored

            return self._idempotent(project_id, request.client_operation_id, digest, apply)

    def _observation_for_repair(self, project_id: str, repair_id: UUID | str) -> dict[str, Any]:
        for observation in self._observations.values():
            if observation["project_id"] != project_id:
                continue
            if any(item["repair_id"] == str(repair_id) for item in observation["repairs"]):
                return observation
        raise not_found("Repair")

    def append_repair_evidence(
        self,
        project_id: str,
        repair_id: UUID | str,
        actor: Actor,
        request: RepairEvidenceCreate,
    ) -> OperationResult:
        digest = payload_sha256(self._request_payload(request))
        with self._lock:
            def apply() -> dict[str, Any]:
                observation = self._observation_for_repair(project_id, repair_id)
                repair = next(item for item in observation["repairs"] if item["repair_id"] == str(repair_id))
                existing = {
                    (item["evidence_id"], item["phase"])
                    for item in repair["evidence"]
                }
                linked = []
                for evidence_id in request.evidence_ids:
                    key = (str(evidence_id), request.phase)
                    if key in existing:
                        continue
                    record = {
                        "evidence_id": str(evidence_id),
                        "phase": request.phase,
                        "note": request.note,
                        "attached_by": actor.user,
                        "attached_at": utc_now(),
                    }
                    repair["evidence"].append(record)
                    linked.append(record)
                observation["updated_at"] = utc_now()
                return {
                    "observation_id": observation["observation_id"],
                    "repair_id": str(repair_id),
                    "linked": self._copy(linked),
                    "repair": self._copy(repair),
                }

            return self._idempotent(project_id, request.client_operation_id, digest, apply)

    def append_observation_event(
        self,
        project_id: str,
        observation_id: UUID | str,
        actor: Actor,
        request: ObservationEventCreate,
    ) -> OperationResult:
        digest = payload_sha256(self._request_payload(request))
        with self._lock:
            def apply() -> dict[str, Any]:
                current = self.get_observation(project_id, observation_id)
                projected = apply_event(current, request, actor=actor.user, event_id=uuid4())
                self._observations[str(observation_id)] = self._copy(projected)
                return projected

            return self._idempotent(project_id, request.client_operation_id, digest, apply)
