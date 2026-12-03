"""Immutable media upload verification without choosing an object-store vendor."""

from __future__ import annotations

import hashlib
from uuid import uuid4

import pytest

from app.site_intelligence.errors import SiteIntelligenceError
from app.site_intelligence.media import (
    MediaCoordinator,
    MemoryObjectStore,
    MemoryUploadSessionRepository,
    UploadCreate,
)


def _coordinator(max_bytes=10_000):
    store = MemoryObjectStore(test_mode=True)
    sessions = MemoryUploadSessionRepository(test_mode=True)
    return MediaCoordinator(
        store=store,
        sessions=sessions,
        max_media_bytes=max_bytes,
        upload_ttl_seconds=900,
    ), store, sessions


def _request(body: bytes, *, name="photo_0047.jpg", mime="image/jpeg", evidence_type="photo"):
    return UploadCreate(
        evidence_id=uuid4(),
        client_operation_id=uuid4(),
        evidence_type=evidence_type,
        original_name=name,
        mime_type=mime,
        bytes=len(body),
        sha256=hashlib.sha256(body).hexdigest(),
        captured_at="2026-08-13T10:42:17-05:00",
    )


def test_server_creates_private_key_and_accepts_exact_verified_object():
    body = b"controlled jpeg evidence"
    coordinator, store, sessions = _coordinator()
    request = _request(body)
    created = coordinator.create_upload("Tarrant-260813-182", "Shane", request)
    replayed_create = coordinator.create_upload("Tarrant-260813-182", "Shane", request)
    session = sessions.get("Tarrant-260813-182", created["upload_id"])

    assert session["object_key"].startswith("projects/")
    assert "/site-intelligence/evidence/" in session["object_key"]
    assert session["object_key"].endswith("/photo_0047.jpg")
    assert created["upload"]["method"] == "PUT"
    assert "object-store.invalid" in created["upload"]["url"]
    assert replayed_create["upload_id"] == created["upload_id"]
    assert replayed_create["idempotency"] == "duplicate_same_payload"

    store.put_for_test(session["object_key"], body, declared_mime_type="image/jpeg")
    evidence = coordinator.complete_upload("Tarrant-260813-182", created["upload_id"])
    replay = coordinator.complete_upload("Tarrant-260813-182", created["upload_id"])
    assert evidence == replay
    assert evidence["sha256"] == hashlib.sha256(body).hexdigest()
    assert evidence["captured_by"] == "Shane"


def test_cross_project_upload_id_does_not_disclose():
    coordinator, _store, _sessions = _coordinator()
    created = coordinator.create_upload("PROJECT-A", "Shane", _request(b"evidence"))
    with pytest.raises(SiteIntelligenceError) as raised:
        coordinator.complete_upload("PROJECT-B", created["upload_id"])
    assert raised.value.status_code == 404


def test_expired_upload_renews_same_evidence_and_upload_identity(monkeypatch):
    from datetime import timedelta
    from app.site_intelligence import media
    now = media._now()
    coordinator, store, sessions = _coordinator()
    request = _request(b'renewable evidence')
    first = coordinator.create_upload('PILOT', 'Shane', request)
    monkeypatch.setattr(media, '_now', lambda: now + timedelta(hours=2))
    renewed = coordinator.create_upload('PILOT', 'Shane', request)
    assert renewed['upload_id'] == first['upload_id']
    assert renewed['evidence_id'] == first['evidence_id']
    assert renewed['expires_at'] > first['expires_at']
    assert len(sessions._sessions) == 1


def test_scanner_outage_preserves_upload_and_can_recover():
    coordinator, store, sessions = _coordinator()
    body = b'preserved original'
    created = coordinator.create_upload('PILOT', 'Shane', _request(body))
    session = sessions.get('PILOT', created['upload_id'])
    store.put_for_test(session['object_key'], body, declared_mime_type='image/jpeg', scan_state='scan_error')
    with pytest.raises(SiteIntelligenceError) as raised:
        coordinator.complete_upload('PILOT', created['upload_id'])
    assert raised.value.retryable
    assert sessions.get('PILOT', created['upload_id'])['status'] == 'created'
    store.put_for_test(session['object_key'], body, declared_mime_type='image/jpeg', scan_state='clean')
    assert coordinator.complete_upload('PILOT', created['upload_id'])['sha256'] == hashlib.sha256(body).hexdigest()


@pytest.mark.parametrize(
    ("name", "mime", "evidence_type"),
    [
        ("payload.exe", "image/jpeg", "photo"),
        ("photo.jpg", "application/x-msdownload", "photo"),
        ("photo.jpg", "image/png", "photo"),
        ("voice.mp3", "audio/mpeg", "photo"),
    ],
)
def test_extension_mime_and_evidence_family_must_all_agree(name, mime, evidence_type):
    coordinator, _store, _sessions = _coordinator()
    with pytest.raises(SiteIntelligenceError) as raised:
        coordinator.create_upload(
            "Tarrant-260813-182",
            "Shane",
            _request(b"payload", name=name, mime=mime, evidence_type=evidence_type),
        )
    assert raised.value.status_code == 415


def test_size_hash_detected_type_and_scan_are_authoritative():
    body = b"expected evidence"
    cases = [
        (b"wrong bytes", "image/jpeg", "clean"),
        (body, "application/x-msdownload", "clean"),
        (body, "image/jpeg", "quarantined"),
    ]
    for actual, detected, scan in cases:
        coordinator, store, sessions = _coordinator()
        created = coordinator.create_upload("Tarrant-260813-182", "Shane", _request(body))
        session = sessions.get("Tarrant-260813-182", created["upload_id"])
        store.put_for_test(
            session["object_key"],
            actual,
            declared_mime_type="image/jpeg",
            detected_mime_type=detected,
            scan_state=scan,
        )
        with pytest.raises(SiteIntelligenceError) as raised:
            coordinator.complete_upload("Tarrant-260813-182", created["upload_id"])
        assert raised.value.code == "media_verification_failed"


def test_oversized_media_is_rejected_before_signing():
    coordinator, _store, _sessions = _coordinator(max_bytes=5)
    with pytest.raises(SiteIntelligenceError) as raised:
        coordinator.create_upload("Tarrant-260813-182", "Shane", _request(b"too large"))
    assert raised.value.status_code == 413


def test_upload_operation_replay_with_changed_metadata_conflicts():
    coordinator, _store, _sessions = _coordinator()
    first = _request(b"evidence")
    coordinator.create_upload("Tarrant-260813-182", "Shane", first)
    changed = first.model_copy(update={"bytes": first.bytes + 1})
    with pytest.raises(SiteIntelligenceError) as raised:
        coordinator.create_upload("Tarrant-260813-182", "Shane", changed)
    assert raised.value.code == "idempotency_conflict"
