"""One observation owns verification, repair evidence, QA, close, and reopen."""

from __future__ import annotations

from uuid import uuid4

from .test_site_intelligence_api import _base, _observation_payload, _start_payload, harness


NOW = "2026-08-13T10:42:17-05:00"


def _ai_payload() -> dict:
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


def _event(client, observation_id: str, event_type: str, **values):
    return client.post(
        f"{_base()}/observations/{observation_id}/events",
        json={
            "client_operation_id": str(uuid4()),
            "event_type": event_type,
            "occurred_at": NOW,
            **values,
        },
    )


def _verified_observation(harness, *, category: str = "repair"):
    client, _runtime, repository = harness
    walk_id = client.post(f"{_base()}/walks", json=_start_payload()).json()["walk"]["walk_id"]
    payload = _observation_payload(walk_id)
    payload["category"] = category
    observation = client.post(f"{_base()}/observations", json=payload).json()["observation"]
    draft = repository.add_ai_draft_for_test(
        "Tarrant-260813-182", observation["observation_id"], _ai_payload()
    )
    response = client.post(
        f"{_base()}/observations/{observation['observation_id']}/verifications",
        json={
            "client_operation_id": str(uuid4()),
            "ai_interpretation_id": draft["ai_interpretation_id"],
            "decision": "accepted",
            "reason": "Matched transcript and field evidence",
        },
    )
    assert response.status_code == 201
    return client, repository, response.json()["observation"]


def test_canonical_repair_history_stays_under_obs_0047_and_one_pin(harness):
    client, _repository, observation = _verified_observation(harness)
    observation_id = observation["observation_id"]
    raw_position = observation["raw_position"]
    pin_revisions = observation["pin_revisions"]
    assert observation["display_code"] == "OBS-0047"
    assert observation["status"] == "verified"
    assert observation["verified_finding"]["verified_by"] == "Shane"

    repair_id = str(uuid4())
    repair = client.post(
        f"{_base()}/observations/{observation_id}/repairs",
        json={
            "repair_id": repair_id,
            "client_operation_id": str(uuid4()),
            "work_order_reference": "WO-260813-47",
            "assigned_to": "TRT Service Crew",
            "note": "Repair original open seam observation",
        },
    )
    assert repair.status_code == 201
    assert repair.json()["observation"]["status"] == "work_ordered"

    linked_evidence = [str(uuid4()), str(uuid4()), str(uuid4())]
    for phase, evidence_id in zip(("before", "during", "after"), linked_evidence):
        link = client.post(
            f"{_base()}/repairs/{repair_id}/evidence",
            json={
                "client_operation_id": str(uuid4()),
                "phase": phase,
                "evidence_ids": [evidence_id],
                "note": f"{phase.title()} repair evidence",
            },
        )
        assert link.status_code == 201
        assert link.json()["repair_evidence"]["observation_id"] == observation_id

    started = _event(client, observation_id, "repair_started", repair_id=repair_id)
    assert started.json()["observation"]["status"] == "repair_in_progress"
    completed = _event(client, observation_id, "repair_completed", repair_id=repair_id)
    assert completed.json()["observation"]["status"] == "repaired"
    qa = _event(client, observation_id, "qa_passed", reason="Weld probed and passed")
    assert qa.json()["observation"]["status"] == "qa_passed"
    closed = _event(client, observation_id, "closed", reason="QA verified")
    assert closed.json()["observation"]["status"] == "closed"
    reopened = _event(client, observation_id, "reopened", reason="Leak report requires reinspection")
    final = reopened.json()["observation"]

    assert reopened.status_code == 201
    assert final["status"] == "reopened"
    assert final["observation_id"] == observation_id
    assert final["display_code"] == "OBS-0047"
    assert final["raw_position"] == raw_position
    assert final["pin_revisions"] == pin_revisions
    assert len(final["repairs"]) == 1
    assert {item["phase"] for item in final["repairs"][0]["evidence"]} == {
        "before", "during", "after"
    }
    assert [item["event_type"] for item in final["events"]] == [
        "verified",
        "work_order_linked",
        "repair_started",
        "repair_completed",
        "qa_passed",
        "closed",
        "reopened",
    ]


def test_repair_finding_cannot_close_before_qa(harness):
    client, _repository, observation = _verified_observation(harness)
    repair_id = str(uuid4())
    response = client.post(
        f"{_base()}/observations/{observation['observation_id']}/repairs",
        json={
            "repair_id": repair_id,
            "client_operation_id": str(uuid4()),
            "work_order_reference": "WO-47",
        },
    )
    assert response.status_code == 201
    refused = _event(client, observation["observation_id"], "closed", reason="Too early")
    assert refused.status_code == 409
    assert refused.json()["error"]["code"] == "invalid_lifecycle_transition"


def test_verified_informational_observation_requires_close_disposition(harness):
    client, _repository, observation = _verified_observation(harness, category="information")
    refused = _event(client, observation["observation_id"], "closed")
    assert refused.status_code == 422
    accepted = _event(
        client,
        observation["observation_id"],
        "closed",
        disposition="Documented condition; no repair required",
    )
    assert accepted.status_code == 201
    assert accepted.json()["observation"]["status"] == "closed"
