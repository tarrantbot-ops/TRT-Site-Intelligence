"""S3-compatible signed upload and server-side verification smoke."""

from __future__ import annotations

import base64
import hashlib
import os
import ssl
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse
from urllib.request import Request, urlopen
from uuid import uuid4

import pytest

from app.site_intelligence.s3_storage import (
    FileCommandMediaInspector,
    S3ObjectStore,
)


ENDPOINT = os.environ.get("TRT_SITE_INTELLIGENCE_TEST_OBJECT_ENDPOINT", "")
BUCKET = os.environ.get("TRT_SITE_INTELLIGENCE_TEST_OBJECT_BUCKET", "")
ACCESS_KEY = os.environ.get("TRT_SITE_INTELLIGENCE_TEST_OBJECT_ACCESS_KEY", "")
SECRET_KEY = os.environ.get("TRT_SITE_INTELLIGENCE_TEST_OBJECT_SECRET_KEY", "")
pytestmark = pytest.mark.skipif(
    not all((ENDPOINT, BUCKET, ACCESS_KEY, SECRET_KEY)),
    reason="set the isolated Site Intelligence test object-store variables",
)


PIXEL_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)


def _store() -> S3ObjectStore:
    parsed = urlparse(ENDPOINT)
    if parsed.hostname not in {"127.0.0.1", "localhost", "::1"} or "test" not in BUCKET:
        pytest.fail("refusing S3 integration smoke outside the loopback test object store")
    return S3ObjectStore(
        endpoint_url=ENDPOINT,
        verify_tls=os.environ.get("TRT_SITE_INTELLIGENCE_TEST_CA") or True,
        bucket=BUCKET,
        region="us-east-1",
        access_key_id=ACCESS_KEY,
        secret_access_key=SECRET_KEY,
        inspector=FileCommandMediaInspector(test_mode=True),
        max_media_bytes=1024 * 1024,
    )


def _put_signed(destination: dict, body: bytes) -> int:
    request = Request(
        destination["url"],
        data=body,
        method=destination["method"],
        headers=destination["headers"],
    )
    with urlopen(request, timeout=10, context=ssl.create_default_context(cafile=os.environ.get("TRT_SITE_INTELLIGENCE_TEST_CA"))) as response:
        return response.status


def test_signed_put_is_recomputed_and_byte_type_is_server_detected():
    store = _store()
    readiness = store.assert_ready()
    assert readiness["reachable"] is True
    key = f"projects/test/site-intelligence/evidence/{uuid4()}/photo.png"
    digest = hashlib.sha256(PIXEL_PNG).hexdigest()
    destination = store.create_upload_url(
        key=key,
        mime_type="image/png",
        bytes=len(PIXEL_PNG),
        sha256=digest,
        expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
    )
    assert _put_signed(destination, PIXEL_PNG) == 200
    metadata = store.metadata(key)
    assert metadata is not None
    assert metadata.bytes == len(PIXEL_PNG)
    assert metadata.sha256 == digest
    assert metadata.declared_mime_type == "image/png"
    assert metadata.detected_mime_type == "image/png"
    assert metadata.scan_state == "clean"

    mislabeled_key = f"projects/test/site-intelligence/evidence/{uuid4()}/photo.jpg"
    mislabeled = store.create_upload_url(
        key=mislabeled_key,
        mime_type="image/jpeg",
        bytes=len(PIXEL_PNG),
        sha256=digest,
        expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
    )
    assert _put_signed(mislabeled, PIXEL_PNG) == 200
    mismatch = store.metadata(mislabeled_key)
    assert mismatch is not None
    assert mismatch.declared_mime_type == "image/jpeg"
    assert mismatch.detected_mime_type == "image/png"


def test_private_derivative_put_read_and_short_lived_download_url():
    store = _store()
    key = f"projects/test/site-intelligence/maps/{uuid4()}/preview.png"
    receipt = store.put_private(key, PIXEL_PNG, mime_type="image/png")
    assert receipt["sha256"] == hashlib.sha256(PIXEL_PNG).hexdigest()
    assert store.read_bytes(key, max_bytes=1024) == PIXEL_PNG
    access = store.create_download_url(key, ttl_seconds=90)
    assert access["url"].startswith(ENDPOINT)
    with urlopen(access["url"], timeout=10, context=ssl.create_default_context(cafile=os.environ.get("TRT_SITE_INTELLIGENCE_TEST_CA"))) as response:
        assert response.read() == PIXEL_PNG
