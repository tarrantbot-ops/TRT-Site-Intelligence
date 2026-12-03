"""Provider-neutral AI draft and named-human verification contracts."""

from __future__ import annotations

import copy
import hashlib
import json
import logging
import re
import shutil
import subprocess
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from typing import Any, Literal, Protocol
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .errors import SiteIntelligenceError


LOGGER = logging.getLogger(__name__)


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class DraftValue(StrictModel):
    value: str | float | None
    confidence: float = Field(ge=0, le=1)
    evidence_refs: list[UUID] = Field(default_factory=list, max_length=100)


class DraftMeasurement(StrictModel):
    value: float | None = None
    unit: str | None = Field(default=None, max_length=40)
    source: Literal["speech", "visual_calibrated", "visual_uncalibrated", "unknown"]
    confidence: float = Field(ge=0, le=1)
    evidence_refs: list[UUID] = Field(default_factory=list, max_length=100)

    @model_validator(mode="after")
    def calibrated_visual_scale(self):
        if self.source == "visual_uncalibrated" and self.value is not None:
            raise ValueError("uncalibrated visual analysis cannot assert a measurement")
        if self.value is not None and not self.unit:
            raise ValueError("a measurement value requires a unit")
        return self


class FindingDraft(StrictModel):
    schema_version: Literal[1] = 1
    provider: str = Field(min_length=1, max_length=120)
    model: str = Field(min_length=1, max_length=200)
    pipeline_version: str = Field(min_length=1, max_length=120)
    evidence_ids: list[UUID] = Field(default_factory=list, max_length=100)
    evidence_set_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    transcript: str = Field(min_length=1, max_length=50_000)
    title: DraftValue
    category: DraftValue
    severity: DraftValue
    location_label: DraftValue
    condition: DraftValue
    measurement: DraftMeasurement
    risk: DraftValue
    recommended_action: DraftValue
    description: DraftValue
    uncertainties: list[str] = Field(default_factory=list, max_length=100)
    processing_started_at: datetime
    processing_completed_at: datetime
    created_at: datetime

    @model_validator(mode="after")
    def preserve_spoken_uncertainty(self):
        evidence_ids = set(self.evidence_ids)
        for field in (self.title, self.category, self.severity, self.location_label,
                      self.condition, self.measurement, self.risk,
                      self.recommended_action, self.description):
            if not set(field.evidence_refs).issubset(evidence_ids):
                raise ValueError("AI finding references evidence outside its immutable evidence set")
        if self.processing_completed_at < self.processing_started_at:
            raise ValueError("AI processing completion cannot precede its start")
        transcript = self.transcript.lower()
        explicit_hedge = any(
            re.search(pattern, transcript)
            for pattern in (r"\bmay\b", r"\bmight\b", r"\bcould\b", r"\bpossibly?\b", r"\bappears?\b")
        )
        if explicit_hedge:
            rendered = " ".join(
                str(value.value or "")
                for value in (self.risk, self.description, self.condition)
            ).lower()
            rendered += " " + " ".join(self.uncertainties).lower()
            if not any(token in rendered for token in ("may", "might", "could", "possible", "potential", "uncertain")):
                raise ValueError("AI draft removed an explicit uncertainty from the spoken evidence")
        return self


class HumanFinding(StrictModel):
    """Structured content a named person can accept or correct."""

    title: str = Field(min_length=1, max_length=500)
    category: str | None = Field(default=None, max_length=160)
    severity: str | None = Field(default=None, max_length=160)
    location: str | None = Field(default=None, max_length=500)
    condition: str | None = Field(default=None, max_length=4000)
    measurement: DraftMeasurement | None = None
    risk: str | None = Field(default=None, max_length=4000)
    recommended_action: str | None = Field(default=None, max_length=4000)
    description: str | None = Field(default=None, max_length=20_000)
    uncertainties: list[str] = Field(default_factory=list, max_length=100)


class VerificationRequest(StrictModel):
    decision: Literal["accepted", "corrected", "rejected"]
    reason: str = Field(default="", max_length=4000)
    corrected_finding: HumanFinding | None = None

    @model_validator(mode="after")
    def correction_requires_content(self):
        if self.decision == "corrected" and not self.corrected_finding:
            raise ValueError("a corrected verification requires corrected_finding")
        if self.decision == "rejected" and self.corrected_finding is not None:
            raise ValueError("a rejected draft cannot also become a verified finding")
        return self


class AIJobCreate(StrictModel):
    """One retry-safe request over an immutable evidence set."""

    client_operation_id: UUID
    pipeline_version: str = Field(min_length=1, max_length=120)
    evidence_ids: list[UUID] = Field(default_factory=list, max_length=100)
    tasks: list[Literal["transcription", "vision", "extraction"]] = Field(
        default_factory=lambda: ["transcription", "vision", "extraction"],
        min_length=1,
        max_length=3,
    )

    @model_validator(mode="after")
    def unique_tasks_and_evidence(self):
        if len(set(self.tasks)) != len(self.tasks):
            raise ValueError("AI job tasks must be unique")
        if len(set(self.evidence_ids)) != len(self.evidence_ids):
            raise ValueError("AI job evidence IDs must be unique")
        return self


class AIProvider(Protocol):
    """Approved provider boundary; implementations return the strict draft schema."""

    def process(self, job_input: dict[str, Any]) -> dict[str, Any]: ...


class CommandAIProvider:
    """Non-shell bridge to an approved, separately operated provider worker."""

    def __init__(
        self,
        command: list[str] | tuple[str, ...],
        *,
        timeout_seconds: int = 900,
        max_output_bytes: int = 2 * 1024 * 1024,
    ) -> None:
        self.command = tuple(str(value) for value in command if str(value))
        self.timeout_seconds = max(10, min(int(timeout_seconds), 3600))
        self.max_output_bytes = max(1024, min(int(max_output_bytes), 10 * 1024 * 1024))
        self.assert_ready()

    def assert_ready(self) -> dict[str, bool]:
        if not self.command or shutil.which(self.command[0]) is None:
            raise RuntimeError("the approved Site Intelligence AI provider command is unavailable")
        return {"provider_command": True}

    def process(self, job_input: dict[str, Any]) -> dict[str, Any]:
        encoded = json.dumps(job_input, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        try:
            completed = subprocess.run(
                list(self.command),
                input=encoded,
                capture_output=True,
                check=False,
                timeout=self.timeout_seconds,
            )
        except subprocess.TimeoutExpired as exc:
            raise SiteIntelligenceError(
                "ai_provider_timeout",
                "The AI provider timed out; the immutable evidence remains queued for safe retry",
                status_code=503,
                retryable=True,
            ) from exc
        if completed.returncode != 0:
            raise SiteIntelligenceError(
                "ai_provider_failed",
                "The AI provider did not return a draft; original evidence is unchanged",
                status_code=503,
                retryable=True,
            )
        if len(completed.stdout) > self.max_output_bytes:
            raise SiteIntelligenceError(
                "ai_provider_output_too_large",
                "The AI provider returned an oversized draft",
                status_code=502,
            )
        try:
            payload = json.loads(completed.stdout.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise SiteIntelligenceError(
                "ai_provider_output_invalid",
                "The AI provider returned an invalid structured draft",
                status_code=502,
            ) from exc
        if not isinstance(payload, dict):
            raise SiteIntelligenceError(
                "ai_provider_output_invalid",
                "The AI provider returned an invalid structured draft",
                status_code=502,
            )
        return payload


class AIJobRepository(Protocol):
    def enqueue_ai_job(
        self,
        project_id: str,
        observation_id: UUID | str,
        actor: str,
        request: AIJobCreate,
    ) -> dict[str, Any]: ...

    def claim_ai_job(self, project_id: str, job_id: UUID | str) -> dict[str, Any] | None: ...
    def ai_job_input(self, project_id: str, job_id: UUID | str) -> dict[str, Any]: ...
    def complete_ai_job(
        self,
        project_id: str,
        job_id: UUID | str,
        provider_payload: dict[str, Any],
    ) -> dict[str, Any]: ...
    def fail_ai_job(
        self,
        project_id: str,
        job_id: UUID | str,
        *,
        code: str,
        message: str,
        retryable: bool,
    ) -> None: ...
    def get_ai_job(self, project_id: str, job_id: UUID | str) -> dict[str, Any]: ...
    def ready_ai_jobs(self, *, limit: int = 100) -> list[dict[str, Any]]: ...


class AIJobCoordinator:
    """Bounded worker pool around a durable provider-neutral job ledger."""

    def __init__(
        self,
        *,
        repository: AIJobRepository,
        provider: AIProvider,
        object_store: Any | None = None,
        media_access_ttl_seconds: int = 600,
        max_workers: int = 2,
    ) -> None:
        self.repository = repository
        self.provider = provider
        self.object_store = object_store
        self.media_access_ttl_seconds = max(60, min(int(media_access_ttl_seconds), 1800))
        self.executor = ThreadPoolExecutor(
            max_workers=max(1, min(int(max_workers), 4)),
            thread_name_prefix="trt-si-ai",
        )

    def close(self) -> None:
        self.executor.shutdown(wait=False, cancel_futures=False)

    def enqueue(
        self,
        project_id: str,
        observation_id: UUID | str,
        actor: str,
        request: AIJobCreate,
    ) -> dict[str, Any]:
        job = self.repository.enqueue_ai_job(project_id, observation_id, actor, request)
        if job["state"] in {"queued", "retry_wait"}:
            self.executor.submit(self.process_job, project_id, job["job_id"])
        return job

    def process_job(self, project_id: str, job_id: UUID | str) -> None:
        job = self.repository.claim_ai_job(project_id, job_id)
        if not job:
            return
        try:
            job_input = self.repository.ai_job_input(project_id, job_id)
            provider_input = copy.deepcopy(job_input)
            for item in provider_input.get("evidence") or []:
                object_key = item.pop("object_key", None)
                if object_key and self.object_store is not None:
                    item["media_access"] = self.object_store.create_download_url(
                        object_key,
                        ttl_seconds=self.media_access_ttl_seconds,
                    )
            provider_payload = self.provider.process(provider_input)
            draft = FindingDraft.model_validate(provider_payload)
            expected_pipeline = str(job_input["request"]["pipeline_version"])
            expected_evidence_sha = str(job_input["evidence_set_sha256"])
            if draft.pipeline_version != expected_pipeline:
                raise SiteIntelligenceError(
                    "ai_pipeline_mismatch",
                    "The AI response did not match the requested pipeline version",
                    status_code=502,
                )
            if draft.evidence_set_sha256 != expected_evidence_sha:
                raise SiteIntelligenceError(
                    "ai_evidence_mismatch",
                    "The AI response did not preserve the immutable evidence set",
                    status_code=502,
                )
            if {str(value) for value in draft.evidence_ids} != {
                str(item["evidence_id"]) for item in job_input["evidence"]
            }:
                raise SiteIntelligenceError(
                    "ai_evidence_mismatch",
                    "The AI response referenced a different evidence set",
                    status_code=502,
                )
            completed = self.repository.complete_ai_job(
                project_id,
                job_id,
                draft.model_dump(mode="json"),
            )
            domain_repository = getattr(self.repository, "domain_repository", None)
            audit = getattr(domain_repository, "record_audit", None)
            if callable(audit):
                try:
                    audit(
                        project_id,
                        actor=str(job.get("requested_by") or "site-intelligence-worker"),
                        action="ai_draft_completed",
                        resource_type="ai_job",
                        resource_id=str(job_id),
                        correlation_id=f"worker:{job_id}",
                        after=completed,
                        context={"observation_id": str(job.get("resource_id"))},
                    )
                except Exception:
                    LOGGER.exception("Site Intelligence AI completion audit failed")
        except Exception as exc:  # provider failures become safe durable state
            self.repository.fail_ai_job(
                project_id,
                job_id,
                code=str(getattr(exc, "code", "ai_processing_failed")),
                message=str(
                    getattr(
                        exc,
                        "message",
                        "AI draft processing failed; original evidence is unchanged",
                    )
                ),
                retryable=bool(getattr(exc, "retryable", False)),
            )

    def get(self, project_id: str, job_id: UUID | str) -> dict[str, Any]:
        return self.repository.get_ai_job(project_id, job_id)

    def resume_pending(self, *, limit: int = 100) -> int:
        jobs = self.repository.ready_ai_jobs(limit=limit)
        for job in jobs:
            self.executor.submit(self.process_job, job["project_id"], job["job_id"])
        return len(jobs)


def _canonical_sha(value: Any) -> str:
    if hasattr(value, "model_dump"):
        value = value.model_dump(mode="json")
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def accept_provider_output(payload: dict[str, Any]) -> dict[str, Any]:
    """Validate and version an AI output without creating human authority."""
    draft = FindingDraft.model_validate(payload)
    record = draft.model_dump(mode="json")
    record.update({
        "ai_interpretation_id": str(uuid4()),
        "draft_sha256": _canonical_sha(record),
        "authority_state": "ai_draft_unverified",
        "verified_finding": None,
    })
    return record


def verify_draft(
    draft_record: dict[str, Any],
    request: VerificationRequest,
    *,
    actor: str,
    version: int,
) -> dict[str, Any]:
    if not str(actor or "").strip():
        raise SiteIntelligenceError("named_verifier_required", "A named human verifier is required", 422)
    # Re-validate the immutable draft before referencing it. A caller cannot
    # smuggle a previously unvalidated dictionary into the verified record.
    immutable_draft = FindingDraft.model_validate({
        key: draft_record[key]
        for key in FindingDraft.model_fields
        if key in draft_record
    })
    verified_at = datetime.now(timezone.utc).isoformat()
    if request.decision == "accepted":
        verified_finding = HumanFinding(
            title=str(immutable_draft.title.value or "Untitled finding"),
            category=(str(immutable_draft.category.value) if immutable_draft.category.value is not None else None),
            severity=(str(immutable_draft.severity.value) if immutable_draft.severity.value is not None else None),
            location=(str(immutable_draft.location_label.value) if immutable_draft.location_label.value is not None else None),
            condition=(str(immutable_draft.condition.value) if immutable_draft.condition.value is not None else None),
            measurement=copy.deepcopy(immutable_draft.measurement),
            risk=(str(immutable_draft.risk.value) if immutable_draft.risk.value is not None else None),
            recommended_action=(str(immutable_draft.recommended_action.value) if immutable_draft.recommended_action.value is not None else None),
            description=(str(immutable_draft.description.value) if immutable_draft.description.value is not None else None),
            uncertainties=copy.deepcopy(immutable_draft.uncertainties),
        ).model_dump(mode="json")
    elif request.decision == "corrected":
        verified_finding = request.corrected_finding.model_dump(mode="json")
    else:
        verified_finding = None
    if verified_finding is not None:
        verified_finding["verified_by"] = str(actor)
        verified_finding["verified_at"] = verified_at
    record = {
        "verification_id": str(uuid4()),
        "ai_interpretation_id": draft_record.get("ai_interpretation_id"),
        "draft_sha256": draft_record.get("draft_sha256") or _canonical_sha(immutable_draft),
        "version": max(1, int(version)),
        "decision": request.decision,
        "reason": request.reason,
        "verified_finding": verified_finding,
        "actor": str(actor),
        "created_at": verified_at,
    }
    record["verification_sha256"] = _canonical_sha(record)
    return record
