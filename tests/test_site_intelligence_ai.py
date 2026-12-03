"""AI output remains a draft until a named person verifies it."""

from __future__ import annotations

import copy

import pytest
from pydantic import ValidationError

from app.site_intelligence.ai import (
    VerificationRequest,
    accept_provider_output,
    verify_draft,
)
from app.site_intelligence.errors import SiteIntelligenceError


def _provider_payload() -> dict:
    return {
        "schema_version": 1,
        "provider": "fixture-provider",
        "model": "fixture-model-v1",
        "pipeline_version": "site-intelligence-fixture-v1",
        "evidence_ids": [],
        "evidence_set_sha256": "d" * 64,
        "transcript": (
            "There is an open TPO seam about eighteen inches long immediately west "
            "of RTU four. Membrane is pulling apart and moisture may be getting underneath."
        ),
        "title": {"value": "Open Seam — High Priority", "confidence": 0.96},
        "category": {"value": "repair", "confidence": 0.94},
        "severity": {"value": "high", "confidence": 0.95},
        "location_label": {"value": "Roof A / RTU-4", "confidence": 0.91},
        "condition": {"value": '18" seam separation', "confidence": 0.90},
        "measurement": {
            "value": 18,
            "unit": "in",
            "source": "speech",
            "confidence": 0.90,
        },
        "risk": {"value": "Water intrusion may be occurring", "confidence": 0.72},
        "recommended_action": {
            "value": "Probe seam and repair/weld affected section.",
            "confidence": 0.86,
        },
        "description": {
            "value": "Open TPO seam immediately west of RTU-4.",
            "confidence": 0.93,
        },
        "uncertainties": ["Moisture intrusion was spoken as a possibility, not confirmed."],
        "processing_started_at": "2026-08-13T10:42:18-05:00",
        "processing_completed_at": "2026-08-13T10:42:20-05:00",
        "created_at": "2026-08-13T10:42:20-05:00",
    }


def test_provider_output_is_schema_validated_but_never_human_authority():
    draft = accept_provider_output(_provider_payload())
    assert draft["authority_state"] == "ai_draft_unverified"
    assert draft["verified_finding"] is None
    assert len(draft["draft_sha256"]) == 64
    assert draft["provider"] == "fixture-provider"
    assert draft["measurement"]["source"] == "speech"


def test_provider_cannot_silently_remove_spoken_uncertainty():
    payload = _provider_payload()
    payload["risk"]["value"] = "Water intrusion"
    payload["uncertainties"] = []
    with pytest.raises(ValidationError, match="removed an explicit uncertainty"):
        accept_provider_output(payload)


def test_provider_cannot_reference_unrelated_evidence():
    payload = _provider_payload()
    payload["condition"]["evidence_refs"] = ["b615f1ec-9bbb-4b6e-985e-17b1a2340f2e"]
    with pytest.raises(ValidationError, match="outside its immutable evidence set"):
        accept_provider_output(payload)


def test_uncalibrated_visual_analysis_cannot_invent_a_measurement():
    payload = _provider_payload()
    payload["measurement"] = {
        "value": 18,
        "unit": "in",
        "source": "visual_uncalibrated",
        "confidence": 0.51,
    }
    with pytest.raises(ValidationError, match="uncalibrated visual analysis"):
        accept_provider_output(payload)


def test_named_human_acceptance_creates_report_eligible_finding():
    draft = accept_provider_output(_provider_payload())
    verification = verify_draft(
        draft,
        VerificationRequest(decision="accepted", reason="Matched field evidence"),
        actor="Shane",
        version=1,
    )
    finding = verification["verified_finding"]
    assert verification["decision"] == "accepted"
    assert finding["verified_by"] == "Shane"
    assert finding["title"] == "Open Seam — High Priority"
    assert "may" in finding["risk"]


def test_correction_is_a_new_record_and_does_not_rewrite_the_ai_draft():
    draft = accept_provider_output(_provider_payload())
    original = copy.deepcopy(draft)
    corrected = {
        "title": "Open TPO Seam — High Priority",
        "category": "repair",
        "severity": "high",
        "location": "Roof A / west of RTU-4",
        "condition": '18" seam separation confirmed by probe',
        "measurement": {
            "value": 18,
            "unit": "in",
            "source": "speech",
            "confidence": 0.90,
        },
        "risk": "Potential water intrusion",
        "recommended_action": "Clean, probe, and hot-air weld the affected seam.",
        "description": "Inspector corrected the location label after field review.",
        "uncertainties": ["Sub-membrane moisture still requires testing."],
    }
    verification = verify_draft(
        draft,
        VerificationRequest(
            decision="corrected",
            reason="Field probe added detail",
            corrected_finding=corrected,
        ),
        actor="Shane",
        version=2,
    )
    assert draft == original
    assert verification["version"] == 2
    assert verification["verified_finding"]["verified_by"] == "Shane"
    assert verification["verified_finding"]["condition"].endswith("confirmed by probe")


def test_rejection_and_unnamed_verification_cannot_create_a_finding():
    draft = accept_provider_output(_provider_payload())
    rejected = verify_draft(
        draft,
        VerificationRequest(decision="rejected", reason="Wrong roof section"),
        actor="Shane",
        version=1,
    )
    assert rejected["verified_finding"] is None
    with pytest.raises(SiteIntelligenceError) as raised:
        verify_draft(
            draft,
            VerificationRequest(decision="accepted"),
            actor="",
            version=1,
        )
    assert raised.value.code == "named_verifier_required"
