"""Append-only observation lifecycle rules for one permanent map pin."""

from __future__ import annotations

import copy
from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .ai import HumanFinding
from .errors import SiteIntelligenceError


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class VerificationCreate(StrictModel):
    client_operation_id: UUID
    ai_interpretation_id: UUID
    decision: Literal["accepted", "corrected", "rejected"]
    reason: str = Field(default="", max_length=4000)
    corrected_finding: HumanFinding | None = None

    @model_validator(mode="after")
    def correction_shape(self):
        if self.decision == "corrected" and self.corrected_finding is None:
            raise ValueError("corrected_finding is required when decision is corrected")
        if self.decision != "corrected" and self.corrected_finding is not None:
            raise ValueError("corrected_finding is allowed only for a corrected decision")
        return self


class RepairCreate(StrictModel):
    repair_id: UUID
    client_operation_id: UUID
    work_order_reference: str = Field(min_length=1, max_length=300)
    assigned_to: str | None = Field(default=None, max_length=300)
    note: str = Field(default="", max_length=4000)


class RepairEvidenceCreate(StrictModel):
    client_operation_id: UUID
    phase: Literal["before", "during", "after", "qa"]
    evidence_ids: list[UUID] = Field(min_length=1, max_length=100)
    note: str = Field(default="", max_length=4000)


class ObservationEventCreate(StrictModel):
    client_operation_id: UUID
    event_type: Literal[
        "repair_started",
        "repair_completed",
        "qa_passed",
        "qa_failed",
        "closed",
        "reopened",
    ]
    repair_id: UUID | None = None
    occurred_at: datetime
    reason: str = Field(default="", max_length=4000)
    disposition: str | None = Field(default=None, max_length=4000)


TRANSITIONS: dict[str, tuple[frozenset[str], str]] = {
    "repair_started": (frozenset({"work_ordered", "reopened"}), "repair_in_progress"),
    "repair_completed": (frozenset({"repair_in_progress"}), "repaired"),
    "qa_passed": (frozenset({"repaired"}), "qa_passed"),
    "qa_failed": (frozenset({"repaired"}), "qa_failed"),
    "reopened": (frozenset({"qa_failed", "qa_passed", "closed"}), "reopened"),
}


def _repair_exists(observation: dict[str, Any], repair_id: UUID | None) -> bool:
    if repair_id is None:
        return False
    return any(str(item.get("repair_id")) == str(repair_id) for item in observation.get("repairs") or [])


def apply_event(
    observation: dict[str, Any],
    request: ObservationEventCreate,
    *,
    actor: str,
    event_id: UUID,
) -> dict[str, Any]:
    """Return a new projection; never rewrite evidence, pin, or prior events."""
    current = str(observation.get("status") or "observed")
    event_type = request.event_type
    if event_type in {"repair_started", "repair_completed"} and not _repair_exists(
        observation, request.repair_id
    ):
        raise SiteIntelligenceError(
            "repair_not_found",
            "The lifecycle event must reference a repair under this observation",
            status_code=404,
        )

    if event_type == "closed":
        category = str(observation.get("category") or "information")
        if current == "verified" and category in {"information", "good"}:
            if not str(request.disposition or "").strip():
                raise SiteIntelligenceError(
                    "disposition_required",
                    "Closing a no-repair finding requires a recorded disposition",
                    status_code=422,
                )
        elif current != "qa_passed":
            raise SiteIntelligenceError(
                "invalid_lifecycle_transition",
                "A repair finding can close only after QA passes",
                status_code=409,
                context={"current_status": current, "event_type": event_type},
            )
        next_status = "closed"
    else:
        allowed, next_status = TRANSITIONS[event_type]
        if current not in allowed:
            raise SiteIntelligenceError(
                "invalid_lifecycle_transition",
                f"{event_type.replace('_', ' ').title()} is not allowed while the observation is {current}",
                status_code=409,
                context={"current_status": current, "event_type": event_type},
            )
        if event_type == "reopened" and not str(request.reason or "").strip():
            raise SiteIntelligenceError(
                "reopen_reason_required",
                "Reopening an observation requires a reason",
                status_code=422,
            )

    projected = copy.deepcopy(observation)
    event = {
        "event_id": str(event_id),
        "event_type": event_type,
        "from_status": current,
        "to_status": next_status,
        "repair_id": str(request.repair_id) if request.repair_id else None,
        "occurred_at": request.occurred_at.isoformat(),
        "reason": request.reason,
        "disposition": request.disposition,
        "actor": str(actor),
    }
    projected.setdefault("events", []).append(event)
    projected["status"] = next_status
    projected["updated_at"] = event["occurred_at"]
    return projected
