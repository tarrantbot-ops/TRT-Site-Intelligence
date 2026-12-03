"""Durable media intent and immutable evidence checks on disposable PostGIS."""

from __future__ import annotations

import hashlib
import os
from uuid import uuid4

import psycopg
import pytest

from app.site_intelligence.media import (
    MediaCoordinator,
    MemoryObjectStore,
    UploadCreate,
)
from app.site_intelligence.postgres_media import (
    PostgresUploadSessionRepository,
)
from app.site_intelligence.postgres_repository import (
    PostgresSiteIntelligenceRepository,
)
from app.site_intelligence.schemas import Actor


DATABASE_URL = os.environ.get("TRT_SITE_INTELLIGENCE_TEST_DATABASE_URL", "")
pytestmark = pytest.mark.skipif(
    not DATABASE_URL,
    reason="set TRT_SITE_INTELLIGENCE_TEST_DATABASE_URL for durable media checks",
)


def _guard() -> None:
    with psycopg.connect(DATABASE_URL) as connection:
        name = connection.execute("SELECT current_database()").fetchone()[0]
    if "test" not in str(name).lower():
        pytest.fail("refusing durable media test against a non-test database")


def test_upload_intent_and_accepted_evidence_survive_repository_reopen():
    _guard()
    project_id = f"MEDIA-{uuid4()}"
    actor = Actor(user="Media Contract Tester", role="admin")
    body = b"\x89PNG\r\n\x1a\ncontrolled-site-evidence"
    request = UploadCreate(
        evidence_id=uuid4(),
        client_operation_id=uuid4(),
        evidence_type="photo",
        original_name="photo_0047.png",
        mime_type="image/png",
        bytes=len(body),
        sha256=hashlib.sha256(body).hexdigest(),
        captured_at="2026-08-13T10:42:17-05:00",
    )
    spatial = PostgresSiteIntelligenceRepository(DATABASE_URL, min_pool_size=1, max_pool_size=3)
    sessions = PostgresUploadSessionRepository(pool=spatial.pool)
    store = MemoryObjectStore(test_mode=True)
    coordinator = MediaCoordinator(
        store=store,
        sessions=sessions,
        max_media_bytes=10_000,
        upload_ttl_seconds=900,
    )
    try:
        spatial.ensure_project_binding(
            project_id,
            {"project_id": project_id, "project_name": "Media test", "roofing_type": "commercial"},
            actor,
        )
        created = coordinator.create_upload(project_id, actor.user, request)
        replayed_intent = coordinator.create_upload(project_id, actor.user, request)
        assert replayed_intent["upload_id"] == created["upload_id"]
        assert replayed_intent["idempotency"] == "duplicate_same_payload"

        session = sessions.get(project_id, created["upload_id"])
        assert session is not None
        store.put_for_test(
            session["object_key"],
            body,
            declared_mime_type="image/png",
        )
        accepted = coordinator.complete_upload(project_id, created["upload_id"])
        assert accepted["evidence_id"] == str(request.evidence_id)
        assert accepted["sha256"] == request.sha256
        assert coordinator.complete_upload(project_id, created["upload_id"]) == accepted

        reopened_sessions = PostgresUploadSessionRepository(
            DATABASE_URL,
            min_pool_size=1,
            max_pool_size=2,
        )
        try:
            recovered = reopened_sessions.find_by_operation(project_id, request.client_operation_id)
            assert recovered is not None
            assert recovered["status"] == "verified"
            assert recovered["evidence"] == accepted
        finally:
            reopened_sessions.close()

        with pytest.raises(Exception):
            coordinator.complete_upload(f"OTHER-{project_id}", created["upload_id"])

        with psycopg.connect(DATABASE_URL) as connection:
            connection.execute("SET search_path TO trt_site_intelligence, public")
            assert connection.execute(
                "SELECT count(*) FROM si_evidence WHERE project_id=%s AND evidence_id=%s",
                (project_id, request.evidence_id),
            ).fetchone()[0] == 1
            with pytest.raises(psycopg.Error):
                connection.execute(
                    "UPDATE si_evidence SET original_name='mutated.png' WHERE evidence_id=%s",
                    (request.evidence_id,),
                )
    finally:
        sessions.close()
        spatial.close()


def test_failed_server_verification_is_durably_rejected():
    _guard()
    project_id = f"MEDIA-REJECT-{uuid4()}"
    actor = Actor(user="Media Contract Tester", role="admin")
    body = b"expected evidence"
    request = UploadCreate(
        evidence_id=uuid4(),
        client_operation_id=uuid4(),
        evidence_type="photo",
        original_name="photo.jpg",
        mime_type="image/jpeg",
        bytes=len(body),
        sha256=hashlib.sha256(body).hexdigest(),
        captured_at="2026-08-13T10:42:17-05:00",
    )
    spatial = PostgresSiteIntelligenceRepository(DATABASE_URL, min_pool_size=1, max_pool_size=2)
    sessions = PostgresUploadSessionRepository(pool=spatial.pool)
    store = MemoryObjectStore(test_mode=True)
    coordinator = MediaCoordinator(store=store, sessions=sessions, max_media_bytes=10_000)
    try:
        spatial.ensure_project_binding(
            project_id,
            {"project_id": project_id, "project_name": "Reject test", "roofing_type": "commercial"},
            actor,
        )
        created = coordinator.create_upload(project_id, actor.user, request)
        session = sessions.get(project_id, created["upload_id"])
        assert session is not None
        store.put_for_test(
            session["object_key"],
            b"different bytes",
            declared_mime_type="image/jpeg",
        )
        with pytest.raises(Exception):
            coordinator.complete_upload(project_id, created["upload_id"])
        rejected = sessions.get(project_id, created["upload_id"])
        assert rejected is not None
        assert rejected["status"] == "rejected"
        assert rejected["rejection_reason"] == "verification_mismatch"
        with psycopg.connect(DATABASE_URL) as connection:
            connection.execute("SET search_path TO trt_site_intelligence, public")
            assert connection.execute(
                "SELECT count(*) FROM si_evidence WHERE project_id=%s",
                (project_id,),
            ).fetchone()[0] == 0
    finally:
        sessions.close()
        spatial.close()
