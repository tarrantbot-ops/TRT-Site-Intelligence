"""Durable provider-neutral AI jobs preserve evidence and human authority."""

from __future__ import annotations

import hashlib
import os
import time
from datetime import datetime, timezone
from uuid import uuid4

import psycopg
import pytest

from app.site_intelligence.ai import AIJobCoordinator, AIJobCreate
from app.site_intelligence.media import (
    MediaCoordinator,
    MemoryObjectStore,
    UploadCreate,
)
from app.site_intelligence.postgres_ai import PostgresAIJobRepository
from app.site_intelligence.postgres_media import PostgresUploadSessionRepository
from app.site_intelligence.postgres_repository import PostgresSiteIntelligenceRepository
from app.site_intelligence.schemas import Actor, ObservationCreate, WalkCreate


DATABASE_URL = os.environ.get("TRT_SITE_INTELLIGENCE_TEST_DATABASE_URL", "")
pytestmark = pytest.mark.skipif(
    not DATABASE_URL,
    reason="set TRT_SITE_INTELLIGENCE_TEST_DATABASE_URL for durable AI jobs",
)


def _guard() -> None:
    with psycopg.connect(DATABASE_URL) as connection:
        database_name = connection.execute("SELECT current_database()").fetchone()[0]
    if "test" not in str(database_name).lower():
        pytest.fail("refusing AI job checks against a non-test database")


def _seed(repository: PostgresSiteIntelligenceRepository):
    actor = Actor(user="AI Contract Tester", role="admin")
    project_id = f"AI-{uuid4()}"
    repository.ensure_project_binding(
        project_id,
        {"project_id": project_id, "project_name": "AI Test", "roofing_type": "commercial"},
        actor,
    )
    site_id, layer_id = uuid4(), uuid4()
    with psycopg.connect(DATABASE_URL) as connection:
        connection.execute("SET search_path TO trt_site_intelligence, public")
        connection.execute(
            "INSERT INTO si_sites(site_id,project_id,name,created_by) VALUES(%s,%s,'Main',%s)",
            (site_id, project_id, actor.user),
        )
        connection.execute(
            """
            INSERT INTO si_map_layers(
              map_layer_id,project_id,site_id,state,source_relative_path,source_name,
              source_sha256,source_bytes,approved_by,approved_at,created_by
            ) VALUES(%s,%s,%s,'approved','Plans/ai.pdf','ai.pdf',%s,10,%s,clock_timestamp(),%s)
            """,
            (layer_id, project_id, site_id, "a" * 64, actor.user, actor.user),
        )
    now = datetime.now(timezone.utc)
    walk_id = uuid4()
    repository.start_walk(
        project_id,
        actor,
        WalkCreate(
            walk_id=walk_id,
            client_operation_id=uuid4(),
            site_id=str(site_id),
            map_layer_id=str(layer_id),
            device_started_at=now,
            location_consent=True,
            device_installation_id=uuid4(),
        ),
    )
    body = b"fixture voice evidence"
    store = MemoryObjectStore(test_mode=True)
    media = MediaCoordinator(
        store=store,
        sessions=PostgresUploadSessionRepository(pool=repository.pool),
        max_media_bytes=1024 * 1024,
    )
    evidence_id = uuid4()
    upload = UploadCreate(
        evidence_id=evidence_id,
        client_operation_id=uuid4(),
        evidence_type="audio",
        original_name="field-note.wav",
        mime_type="audio/wav",
        bytes=len(body),
        sha256=hashlib.sha256(body).hexdigest(),
        captured_at=now,
    )
    session = media.create_upload(project_id, actor.user, upload)
    stored_session = media.sessions.get(project_id, session["upload_id"])
    store.put_for_test(
        stored_session["object_key"],
        body,
        declared_mime_type="audio/wav",
    )
    media.complete_upload(project_id, session["upload_id"])
    observation_id = uuid4()
    repository.create_observation(
        project_id,
        actor,
        ObservationCreate(
            observation_id=observation_id,
            client_operation_id=uuid4(),
            walk_id=walk_id,
            captured_at=now,
            raw_position={
                "latitude": 32.755,
                "longitude": -97.331,
                "gps_accuracy_meters": 3.2,
            },
            site_position={
                "map_layer_id": str(layer_id),
                "normalized_x": 0.64,
                "normalized_y": 0.29,
                "placement_method": "capture_tap",
            },
            title="Spoken seam observation",
            spoken_note="The seam may be open and water could be entering.",
            category="repair",
            severity="high",
            evidence_ids=[evidence_id],
        ),
    )
    return project_id, actor, observation_id, evidence_id


class _Provider:
    def __init__(self, *, mismatch: bool = False):
        self.calls = 0
        self.mismatch = mismatch

    def process(self, job_input):
        self.calls += 1
        now = datetime.now(timezone.utc).isoformat()
        return {
            "schema_version": 1,
            "provider": "fixture-provider",
            "model": "fixture-model",
            "pipeline_version": job_input["request"]["pipeline_version"],
            "evidence_ids": [item["evidence_id"] for item in job_input["evidence"]],
            "evidence_set_sha256": "0" * 64 if self.mismatch else job_input["evidence_set_sha256"],
            "transcript": "The seam may be open and water could be entering.",
            "title": {"value": "Possible open seam", "confidence": 0.91},
            "category": {"value": "repair", "confidence": 0.90},
            "severity": {"value": "high", "confidence": 0.86},
            "location_label": {"value": "Roof A", "confidence": 0.75},
            "condition": {"value": "Seam may be open", "confidence": 0.76},
            "measurement": {"value": None, "unit": None, "source": "unknown", "confidence": 0.2},
            "risk": {"value": "Water could enter", "confidence": 0.70},
            "recommended_action": {"value": "Have a roofer probe the seam", "confidence": 0.82},
            "description": {"value": "Possible seam opening", "confidence": 0.80},
            "uncertainties": ["The seam opening and water entry are not confirmed."],
            "processing_started_at": now,
            "processing_completed_at": now,
            "created_at": now,
        }


def _wait(repository: PostgresAIJobRepository, project_id: str, job_id: str) -> dict:
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline:
        job = repository.get_ai_job(project_id, job_id)
        if job["state"] in {"complete", "failed"}:
            return job
        time.sleep(0.05)
    raise AssertionError("AI job did not reach a terminal state")


def test_ai_job_is_durable_deduplicated_and_stays_unverified():
    _guard()
    domain = PostgresSiteIntelligenceRepository(DATABASE_URL, min_pool_size=1, max_pool_size=4)
    project_id, actor, observation_id, evidence_id = _seed(domain)
    jobs = PostgresAIJobRepository(domain_repository=domain, pool=domain.pool)
    provider = _Provider()
    coordinator = AIJobCoordinator(repository=jobs, provider=provider, max_workers=1)
    try:
        request = AIJobCreate(
            client_operation_id=uuid4(),
            pipeline_version="fixture-pipeline-v1",
            evidence_ids=[evidence_id],
        )
        first = coordinator.enqueue(project_id, observation_id, actor.user, request)
        complete = _wait(jobs, project_id, first["job_id"])
        replay = coordinator.enqueue(
            project_id,
            observation_id,
            actor.user,
            AIJobCreate(
                client_operation_id=uuid4(),
                pipeline_version="fixture-pipeline-v1",
                evidence_ids=[evidence_id],
            ),
        )
        observation = domain.get_observation(project_id, observation_id)
        assert complete["state"] == "complete"
        assert replay["job_id"] == first["job_id"]
        assert provider.calls == 1
        assert len(observation["ai_interpretations"]) == 1
        assert observation["verified_finding"] is None
        assert observation["status"] == "observed"
        assert observation["ai_interpretations"][0]["authority_state"] == "ai_draft_unverified"
    finally:
        coordinator.close()
        domain.close()


def test_ai_provider_cannot_swap_the_immutable_evidence_set():
    _guard()
    domain = PostgresSiteIntelligenceRepository(DATABASE_URL, min_pool_size=1, max_pool_size=4)
    project_id, actor, observation_id, evidence_id = _seed(domain)
    jobs = PostgresAIJobRepository(domain_repository=domain, pool=domain.pool)
    coordinator = AIJobCoordinator(repository=jobs, provider=_Provider(mismatch=True), max_workers=1)
    try:
        queued = coordinator.enqueue(
            project_id,
            observation_id,
            actor.user,
            AIJobCreate(
                client_operation_id=uuid4(),
                pipeline_version="fixture-pipeline-bad",
                evidence_ids=[evidence_id],
            ),
        )
        failed = _wait(jobs, project_id, queued["job_id"])
        assert failed["state"] == "failed"
        assert failed["safe_error"]["code"] == "ai_evidence_mismatch"
        assert domain.get_observation(project_id, observation_id)["ai_interpretations"] == []
    finally:
        coordinator.close()
        domain.close()


def test_retry_wait_resumes_same_durable_job_without_duplicate_draft():
    _guard()
    domain = PostgresSiteIntelligenceRepository(DATABASE_URL, min_pool_size=1, max_pool_size=4)
    project_id, actor, observation_id, evidence_id = _seed(domain)
    jobs = PostgresAIJobRepository(domain_repository=domain, pool=domain.pool)
    request = AIJobCreate(
        client_operation_id=uuid4(),
        pipeline_version="fixture-retry-v1",
        evidence_ids=[evidence_id],
    )
    queued = jobs.enqueue_ai_job(project_id, observation_id, actor.user, request)
    claimed = jobs.claim_ai_job(project_id, queued["job_id"])
    assert claimed and claimed["attempt_count"] == 1
    jobs.fail_ai_job(
        project_id,
        queued["job_id"],
        code="fixture_transient",
        message="Temporary fixture outage",
        retryable=True,
    )
    waiting = jobs.get_ai_job(project_id, queued["job_id"])
    assert waiting["state"] == "retry_wait"
    assert waiting["retryable"] is True
    with psycopg.connect(DATABASE_URL) as connection:
        connection.execute("SET search_path TO trt_site_intelligence, public")
        connection.execute(
            "UPDATE si_jobs SET next_attempt_at=clock_timestamp() WHERE job_id=%s",
            (queued["job_id"],),
        )
    provider = _Provider()
    coordinator = AIJobCoordinator(repository=jobs, provider=provider, max_workers=1)
    try:
        assert coordinator.resume_pending() == 1
        completed = _wait(jobs, project_id, queued["job_id"])
        replay = jobs.enqueue_ai_job(
            project_id,
            observation_id,
            actor.user,
            AIJobCreate(
                client_operation_id=uuid4(),
                pipeline_version="fixture-retry-v1",
                evidence_ids=[evidence_id],
            ),
        )
        assert completed["state"] == "complete"
        assert completed["attempt_count"] == 2
        assert replay["job_id"] == queued["job_id"]
        assert len(domain.get_observation(project_id, observation_id)["ai_interpretations"]) == 1
    finally:
        coordinator.close()
        domain.close()
