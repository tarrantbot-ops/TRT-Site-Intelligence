"""API contract tests for the isolated Site Intelligence router."""

from __future__ import annotations

from datetime import datetime, timezone
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.site_intelligence import (
    Actor,
    MemorySiteIntelligenceRepository,
    SiteIntelligenceRuntime,
    create_router,
)
from app.site_intelligence.repository import payload_sha256


NOW = "2026-08-13T10:42:17-05:00"
ALL_CAPABILITIES = frozenset(
    {
        "site_intelligence.view",
        "site_intelligence.capture",
        "site_intelligence.correct_pin",
        "site_intelligence.verify",
        "site_intelligence.manage_layers",
        "site_intelligence.manage_repairs",
        "site_intelligence.publish_report",
    }
)


def _world() -> dict:
    return {
        "latitude": 32.75511,
        "longitude": -97.33082,
        "gps_accuracy_meters": 2.8,
        "heading_degrees": 271,
    }


def _site(x: float = 0.643, y: float = 0.287, method: str = "camera_proposal") -> dict:
    return {
        "map_layer_id": "roof_aerial_2026",
        "roof_section_id": "roof_a",
        "normalized_x": x,
        "normalized_y": y,
        "placement_method": method,
    }


@pytest.fixture
def harness():
    projects = {
        "Tarrant-260813-182": {
            "project_id": "Tarrant-260813-182",
            "project_name": "Tarrant Site Walk Pilot",
            "roofing_type": "commercial",
            "address": "Fort Worth, TX",
        },
        "OTHER-COMMERCIAL": {
            "project_id": "OTHER-COMMERCIAL",
            "project_name": "Other Commercial",
            "roofing_type": "commercial",
        },
        "RESIDENTIAL-1": {
            "project_id": "RESIDENTIAL-1",
            "project_name": "Residence",
            "roofing_type": "residential",
        },
    }
    actor = Actor(user="Shane", role="super_admin", capabilities=ALL_CAPABILITIES)
    repository = MemorySiteIntelligenceRepository(test_mode=True, first_observation_number=47)
    documents = {
        "project_id": "Tarrant-260813-182",
        "stages": [
            {
                "code": "C1",
                "label": "Bid Intake",
                "classes": [
                    {
                        "class": "provided",
                        "label": "Provided documentation",
                        "origin": "project_folder",
                        "files": [
                            {
                                "name": "Roof A Site Plan.pdf",
                                "path": "/project/Plans/Roof A Site Plan.pdf",
                                "relative_path": "Plans/Roof A Site Plan.pdf",
                                "bytes": 1200,
                            },
                            {
                                "name": "Bid Form.xlsx",
                                "path": "/project/Bid Form.xlsx",
                                "relative_path": "Bid Form.xlsx",
                                "bytes": 400,
                            },
                        ],
                    }
                ],
            }
        ],
    }
    runtime = SiteIntelligenceRuntime(
        repository=repository,
        project_lookup=projects.get,
        actor_lookup=lambda _request: actor,
        authorize_project=lambda _project, _actor, _capability: True,
        document_lookup=lambda _project_id: documents,
        enabled=True,
    )
    app = FastAPI()
    app.include_router(create_router(runtime))
    return TestClient(app), runtime, repository


def _base(project_id: str = "Tarrant-260813-182") -> str:
    return f"/api/batcher/projects/{project_id}/site-intelligence"


def _start_payload(*, walk_id=None, operation_id=None) -> dict:
    return {
        "walk_id": str(walk_id or uuid4()),
        "client_operation_id": str(operation_id or uuid4()),
        "site_id": "main_site",
        "map_layer_id": "roof_aerial_2026",
        "device_started_at": NOW,
        "location_consent": True,
        "device_installation_id": str(uuid4()),
    }


def _observation_payload(walk_id: str, *, observation_id=None, operation_id=None) -> dict:
    return {
        "observation_id": str(observation_id or uuid4()),
        "client_operation_id": str(operation_id or uuid4()),
        "walk_id": walk_id,
        "captured_at": NOW,
        "raw_position": _world(),
        "site_position": _site(),
        "title": "Open Seam — High Priority",
        "spoken_note": (
            "There is an open TPO seam about eighteen inches long immediately west "
            "of RTU four. Membrane is pulling apart and moisture may be getting underneath."
        ),
        "category": "repair",
        "severity": "high",
        "evidence_ids": [],
    }


def test_bootstrap_uses_existing_commercial_project_and_project_documents(harness):
    client, _runtime, _repository = harness
    response = client.get(f"{_base()}/bootstrap", headers={"X-Correlation-ID": "field-test-1"})
    assert response.status_code == 200
    body = response.json()
    assert body["project"]["project_id"] == "Tarrant-260813-182"
    assert body["actor"]["user"] == "Shane"
    assert body["feature_flags"]["server_sync"] is True
    assert response.headers["x-correlation-id"] == "field-test-1"

    documents = client.get(f"{_base()}/project-documents").json()["eligible_map_sources"]
    assert [item["name"] for item in documents] == ["Roof A Site Plan.pdf"]
    assert documents[0]["stage_code"] == "C1"


def test_residential_project_is_not_a_site_intelligence_authority(harness):
    client, _runtime, _repository = harness
    response = client.get(f"{_base('RESIDENTIAL-1')}/bootstrap")
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "not_found"


def test_walk_track_and_end_are_idempotent(harness):
    client, _runtime, _repository = harness
    start = _start_payload()
    first = client.post(f"{_base()}/walks", json=start)
    replay = client.post(f"{_base()}/walks", json=start)
    assert first.status_code == replay.status_code == 201
    assert first.json()["idempotency"] == "applied"
    assert replay.json()["idempotency"] == "duplicate_same_payload"
    walk_id = first.json()["walk"]["walk_id"]

    point = {
        "client_point_id": str(uuid4()),
        "sequence": 0,
        "captured_at": NOW,
        "position": _world(),
    }
    track = {"client_operation_id": str(uuid4()), "points": [point]}
    appended = client.post(f"{_base()}/walks/{walk_id}/track-points:batch", json=track)
    duplicate = client.post(f"{_base()}/walks/{walk_id}/track-points:batch", json=track)
    assert appended.json()["track"]["track_point_count"] == 1
    assert duplicate.json()["idempotency"] == "duplicate_same_payload"

    ended = {"client_operation_id": str(uuid4()), "device_ended_at": NOW}
    end = client.post(f"{_base()}/walks/{walk_id}:end", json=ended)
    end_replay = client.post(f"{_base()}/walks/{walk_id}:end", json=ended)
    assert end.json()["walk"]["status"] == "ended"
    assert end_replay.json()["idempotency"] == "duplicate_same_payload"


def test_second_active_walk_conflicts_with_recoverable_walk_id(harness):
    client, _runtime, _repository = harness
    first = client.post(f"{_base()}/walks", json=_start_payload()).json()["walk"]
    second = client.post(f"{_base()}/walks", json=_start_payload())
    assert second.status_code == 409
    assert second.json()["error"]["code"] == "active_walk_exists"
    assert second.json()["error"]["context"]["active_walk_id"] == first["walk_id"]


def test_pin_revision_never_rewrites_raw_gps_and_keeps_obs_0047(harness):
    client, _runtime, _repository = harness
    walk_id = client.post(f"{_base()}/walks", json=_start_payload()).json()["walk"]["walk_id"]
    created = client.post(f"{_base()}/observations", json=_observation_payload(walk_id))
    assert created.status_code == 201
    observation = created.json()["observation"]
    assert observation["display_code"] == "OBS-0047"
    original_raw = observation["raw_position"]
    original_site = observation["initial_site_position"]

    correction = {
        "client_operation_id": str(uuid4()),
        "site_position": _site(0.655, 0.291, "manual"),
        "reason": "Dragged about five feet west to the visible seam",
    }
    corrected = client.post(
        f"{_base()}/observations/{observation['observation_id']}/pin-revisions",
        json=correction,
    ).json()["observation"]

    assert corrected["raw_position"] == original_raw
    assert corrected["initial_site_position"] == original_site
    assert corrected["current_site_position"]["normalized_x"] == 0.655
    assert len(corrected["pin_revisions"]) == 2
    assert corrected["pin_revisions"][1]["actor"] == "Shane"


def test_observation_without_gps_fix_syncs_as_explicitly_unavailable(harness):
    client, _runtime, _repository = harness
    walk_id = client.post(f"{_base()}/walks", json=_start_payload()).json()["walk"]["walk_id"]
    payload = _observation_payload(walk_id)
    payload["raw_position"] = None

    created = client.post(f"{_base()}/observations", json=payload)

    assert created.status_code == 201
    observation = created.json()["observation"]
    assert observation["raw_position"] is None
    assert observation["current_site_position"]["normalized_x"] == pytest.approx(0.643)


def test_idempotency_key_with_changed_payload_is_a_409(harness):
    client, _runtime, _repository = harness
    walk_id = client.post(f"{_base()}/walks", json=_start_payload()).json()["walk"]["walk_id"]
    operation_id = uuid4()
    payload = _observation_payload(walk_id, operation_id=operation_id)
    assert client.post(f"{_base()}/observations", json=payload).status_code == 201
    payload["title"] = "Different finding under the same operation"
    conflict = client.post(f"{_base()}/observations", json=payload)
    assert conflict.status_code == 409
    assert conflict.json()["error"]["code"] == "idempotency_conflict"


def test_later_evidence_attaches_to_the_existing_observation_idempotently(harness):
    client, _runtime, _repository = harness
    walk_id = client.post(f"{_base()}/walks", json=_start_payload()).json()["walk"]["walk_id"]
    observation = client.post(
        f"{_base()}/observations", json=_observation_payload(walk_id)
    ).json()["observation"]
    operation_id = uuid4()
    evidence_id = uuid4()
    payload = {
        "client_operation_id": str(operation_id),
        "evidence_ids": [str(evidence_id)],
        "relationship": "supporting",
    }
    first = client.post(
        f"{_base()}/observations/{observation['observation_id']}/evidence", json=payload
    )
    replay = client.post(
        f"{_base()}/observations/{observation['observation_id']}/evidence", json=payload
    )
    assert first.status_code == replay.status_code == 201
    assert first.json()["observation"]["observation_id"] == observation["observation_id"]
    assert first.json()["observation"]["display_code"] == "OBS-0047"
    assert first.json()["observation"]["evidence_ids"] == [str(evidence_id)]
    assert replay.json()["idempotency"] == "duplicate_same_payload"

    payload["relationship"] = "after"
    conflict = client.post(
        f"{_base()}/observations/{observation['observation_id']}/evidence", json=payload
    )
    assert conflict.status_code == 409
    assert conflict.json()["error"]["code"] == "idempotency_conflict"


def test_cross_project_observation_uuid_does_not_disclose(harness):
    client, _runtime, _repository = harness
    walk_id = client.post(f"{_base()}/walks", json=_start_payload()).json()["walk"]["walk_id"]
    observation_id = client.post(
        f"{_base()}/observations", json=_observation_payload(walk_id)
    ).json()["observation"]["observation_id"]

    hidden = client.get(f"{_base('OTHER-COMMERCIAL')}/observations/{observation_id}")
    assert hidden.status_code == 404
    assert hidden.json()["error"]["code"] == "not_found"


def test_sync_returns_one_receipt_per_operation_and_blocks_dependencies(harness):
    client, _runtime, _repository = harness
    walk_id = uuid4()
    start_id = uuid4()
    observation_id = uuid4()
    start_payload = _start_payload(walk_id=walk_id)
    start_payload.pop("client_operation_id")
    observation_payload = _observation_payload(str(walk_id), observation_id=observation_id)
    observation_payload.pop("client_operation_id")
    bad_payload = {"walk_id": str(walk_id), "points": []}
    bad_id = uuid4()
    dependent_id = uuid4()
    body = {
        "device_installation_id": start_payload["device_installation_id"],
        "operations": [
            {
                "client_operation_id": str(start_id),
                "type": "start_walk",
                "depends_on": [],
                "payload_sha256": payload_sha256(start_payload),
                "payload": start_payload,
            },
            {
                "client_operation_id": str(bad_id),
                "type": "append_track_points",
                "depends_on": [str(start_id)],
                "payload_sha256": "0" * 64,
                "payload": bad_payload,
            },
            {
                "client_operation_id": str(dependent_id),
                "type": "create_observation",
                "depends_on": [str(bad_id)],
                "payload_sha256": payload_sha256(observation_payload),
                "payload": observation_payload,
            },
        ],
    }
    response = client.post(f"{_base()}/sync", json=body)
    assert response.status_code == 207
    states = [receipt["state"] for receipt in response.json()["receipts"]]
    assert states == ["applied", "permanent_error", "blocked_dependency"]


def test_sync_accepts_dependency_committed_in_an_earlier_batch(harness):
    client, _runtime, _repository = harness
    walk_id = uuid4()
    start_id = uuid4()
    start_payload = _start_payload(walk_id=walk_id)
    device_id = start_payload["device_installation_id"]
    start_payload.pop("client_operation_id")
    first = client.post(f"{_base()}/sync", json={
        "device_installation_id": device_id,
        "operations": [{
            "client_operation_id": str(start_id),
            "type": "start_walk",
            "depends_on": [],
            "payload_sha256": payload_sha256(start_payload),
            "payload": start_payload,
        }],
    })
    assert first.status_code == 207
    assert first.json()["receipts"][0]["state"] == "applied"

    observation_id = uuid4()
    observation_payload = _observation_payload(str(walk_id), observation_id=observation_id)
    observation_payload.pop("client_operation_id")
    second = client.post(f"{_base()}/sync", json={
        "device_installation_id": device_id,
        "operations": [{
            "client_operation_id": str(uuid4()),
            "type": "create_observation",
            "depends_on": [str(start_id)],
            "payload_sha256": payload_sha256(observation_payload),
            "payload": observation_payload,
        }],
    })
    assert second.status_code == 207
    receipt = second.json()["receipts"][0]
    assert receipt["state"] == "applied"
    assert receipt["resource"]["display_code"] == "OBS-0047"


def test_disabled_runtime_is_readable_but_refuses_server_writes(harness):
    client, runtime, _repository = harness
    runtime.enabled = False
    bootstrap = client.get(f"{_base()}/bootstrap")
    assert bootstrap.status_code == 200
    assert bootstrap.json()["enabled"] is False
    refused = client.post(f"{_base()}/walks", json=_start_payload())
    assert refused.status_code == 503
    assert refused.json()["error"]["code"] == "site_intelligence_disabled"


def test_media_routes_fail_closed_without_provider_and_work_with_injected_fake(harness):
    import hashlib

    from app.site_intelligence.media import (
        MediaCoordinator,
        MemoryObjectStore,
        MemoryUploadSessionRepository,
    )

    client, runtime, _repository = harness
    body_bytes = b"controlled photo evidence"
    payload = {
        "evidence_id": str(uuid4()),
        "client_operation_id": str(uuid4()),
        "evidence_type": "photo",
        "original_name": "photo_0047.jpg",
        "mime_type": "image/jpeg",
        "bytes": len(body_bytes),
        "sha256": hashlib.sha256(body_bytes).hexdigest(),
        "captured_at": NOW,
    }
    unavailable = client.post(f"{_base()}/uploads", json=payload)
    assert unavailable.status_code == 503
    assert unavailable.json()["error"]["code"] == "site_intelligence_media_unavailable"

    store = MemoryObjectStore(test_mode=True)
    sessions = MemoryUploadSessionRepository(test_mode=True)
    runtime.media_coordinator = MediaCoordinator(
        store=store,
        sessions=sessions,
        max_media_bytes=10_000,
    )
    created = client.post(f"{_base()}/uploads", json=payload)
    replay = client.post(f"{_base()}/uploads", json=payload)
    assert created.status_code == replay.status_code == 201
    session = created.json()["upload_session"]
    assert replay.json()["upload_session"]["idempotency"] == "duplicate_same_payload"
    stored = sessions.get("Tarrant-260813-182", session["upload_id"])
    store.put_for_test(stored["object_key"], body_bytes, declared_mime_type="image/jpeg")
    complete = client.post(f"{_base()}/uploads/{session['upload_id']}:complete")
    assert complete.status_code == 200
    assert complete.json()["evidence"]["sha256"] == payload["sha256"]


def test_report_route_is_queued_only_through_an_injected_coordinator(harness):
    client, runtime, _repository = harness
    walk_id = client.post(f"{_base()}/walks", json=_start_payload()).json()["walk"]["walk_id"]
    report_id = uuid4()
    observation_id = uuid4()
    payload = {
        "report_id": str(report_id),
        "client_operation_id": str(uuid4()),
        "report_type": "site_inspection",
        "walk_id": walk_id,
        "observation_ids": [str(observation_id)],
        "source_plan": {
            "name": "Roof A Site Plan.pdf",
            "relative_path": "Plans/Roof A Site Plan.pdf",
            "page": 1,
            "source_sha256": "c" * 64,
        },
    }
    unavailable = client.post(f"{_base()}/reports", json=payload)
    assert unavailable.status_code == 503
    assert unavailable.json()["error"]["code"] == "site_intelligence_reports_unavailable"

    class Coordinator:
        def __init__(self):
            self.jobs = {}

        def enqueue(self, project_id, project, actor, body):
            job = {
                "report_id": str(body.report_id),
                "project_id": project_id,
                "state": "queued",
                "requested_by": actor.user,
                "report_type": body.report_type,
                "source_plan": body.source_plan.model_dump(mode="json"),
            }
            self.jobs[(project_id, str(body.report_id))] = job
            return job

        def get(self, project_id, selected_report_id):
            return self.jobs[(project_id, str(selected_report_id))]

    runtime.report_coordinator = Coordinator()
    queued = client.post(f"{_base()}/reports", json=payload)
    assert queued.status_code == 202
    assert queued.json()["report"]["state"] == "queued"
    assert queued.json()["report"]["requested_by"] == "Shane"
    readback = client.get(f"{_base()}/reports/{report_id}")
    assert readback.status_code == 200
    assert readback.json()["report"]["source_plan"]["relative_path"] == "Plans/Roof A Site Plan.pdf"

    payload["source_plan"]["relative_path"] = "../../outside.pdf"
    traversal = client.post(f"{_base()}/reports", json=payload)
    assert traversal.status_code == 422
    assert traversal.json()["error"]["code"] == "invalid_request"


def test_standalone_wires_the_router_fail_closed_until_spatial_storage_exists():
    from app import main
    from app.site_intelligence import UnavailableSiteIntelligenceRepository

    paths = {route.path for route in main.app.routes}
    assert "/api/batcher/projects/{project_id}/site-intelligence/bootstrap" in paths
    assert main.app.state.site_runtime.enabled is False
    assert isinstance(
        main.app.state.site_runtime.repository,
        UnavailableSiteIntelligenceRepository,
    )
