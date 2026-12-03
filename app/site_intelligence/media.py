"""Object-store-neutral immutable media upload contract.

No provider is selected here. Production supplies a private S3-compatible
adapter and persistent upload-session repository; tests use explicit fakes.
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Protocol
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field

from .errors import SiteIntelligenceError, not_found


ALLOWED_MIME_BY_TYPE = {
    "photo": {"image/jpeg", "image/png", "image/webp", "image/heic", "image/heif"},
    "video": {"video/mp4", "video/quicktime", "video/webm"},
    "audio": {"audio/webm", "audio/mp4", "audio/mpeg", "audio/wav", "audio/ogg"},
    "document": {"application/pdf"},
}
ALLOWED_SUFFIXES = {
    ".jpg", ".jpeg", ".png", ".webp", ".heic", ".heif",
    ".mp4", ".mov", ".webm", ".mp3", ".m4a", ".wav", ".ogg", ".pdf",
}
ALLOWED_MIME_BY_SUFFIX = {
    ".jpg": {"image/jpeg"},
    ".jpeg": {"image/jpeg"},
    ".png": {"image/png"},
    ".webp": {"image/webp"},
    ".heic": {"image/heic", "image/heif"},
    ".heif": {"image/heif", "image/heic"},
    ".mp4": {"video/mp4"},
    ".mov": {"video/quicktime"},
    ".webm": {"video/webm", "audio/webm"},
    ".mp3": {"audio/mpeg"},
    ".m4a": {"audio/mp4"},
    ".wav": {"audio/wav"},
    ".ogg": {"audio/ogg"},
    ".pdf": {"application/pdf"},
}


class UploadCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    evidence_id: UUID
    client_operation_id: UUID
    evidence_type: str = Field(pattern=r"^(photo|video|audio|document)$")
    original_name: str = Field(min_length=1, max_length=240)
    mime_type: str = Field(min_length=3, max_length=160)
    bytes: int = Field(gt=0)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    captured_at: datetime


@dataclass(frozen=True, slots=True)
class ObjectMetadata:
    key: str
    bytes: int
    declared_mime_type: str
    detected_mime_type: str
    sha256: str
    scan_state: str = "clean"


class ObjectStore(Protocol):
    def create_upload_url(
        self,
        *,
        key: str,
        mime_type: str,
        bytes: int,
        sha256: str,
        expires_at: datetime,
    ) -> dict[str, Any]: ...

    def metadata(self, key: str) -> ObjectMetadata | None: ...


class UploadSessionRepository(Protocol):
    def create(self, session: dict[str, Any]) -> dict[str, Any]: ...
    def get(self, project_id: str, upload_id: UUID | str) -> dict[str, Any] | None: ...
    def find_by_operation(
        self, project_id: str, client_operation_id: UUID | str
    ) -> dict[str, Any] | None: ...
    def mark_verified(self, project_id: str, upload_id: UUID | str, evidence: dict[str, Any]) -> dict[str, Any]: ...
    def mark_rejected(self, project_id: str, upload_id: UUID | str, reason: str) -> None: ...
    def renew(self, project_id: str, upload_id: UUID | str, expires_at: datetime) -> dict[str, Any]: ...


class MemoryUploadSessionRepository:
    def __init__(self, *, test_mode: bool = False):
        if not test_mode:
            raise RuntimeError("MemoryUploadSessionRepository is test-only")
        self._lock = threading.RLock()
        self._sessions: dict[str, dict[str, Any]] = {}

    def create(self, session: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            key = str(session["upload_id"])
            if key in self._sessions:
                raise SiteIntelligenceError("resource_id_conflict", "upload ID already exists", 409)
            self._sessions[key] = copy.deepcopy(session)
            return copy.deepcopy(session)

    def get(self, project_id: str, upload_id: UUID | str) -> dict[str, Any] | None:
        with self._lock:
            session = self._sessions.get(str(upload_id))
            if not session or session["project_id"] != project_id:
                return None
            return copy.deepcopy(session)

    def find_by_operation(
        self, project_id: str, client_operation_id: UUID | str
    ) -> dict[str, Any] | None:
        with self._lock:
            for session in self._sessions.values():
                if (
                    session["project_id"] == project_id
                    and session["client_operation_id"] == str(client_operation_id)
                ):
                    return copy.deepcopy(session)
        return None

    def renew(self, project_id, upload_id, expires_at):
        with self._lock:
            session = self._sessions.get(str(upload_id))
            if not session or session['project_id'] != project_id:
                raise not_found('Upload')
            if session['status'] == 'rejected' and session.get('rejection_reason') != 'expired':
                raise SiteIntelligenceError('upload_rejected', 'This upload was rejected', 409)
            if session['status'] != 'verified':
                session.update(status='created', expires_at=expires_at.isoformat(), rejection_reason=None)
            return copy.deepcopy(session)

    def mark_verified(self, project_id: str, upload_id: UUID | str, evidence: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            session = self._sessions.get(str(upload_id))
            if not session or session["project_id"] != project_id:
                raise not_found("Upload")
            session["status"] = "verified"
            session["evidence"] = copy.deepcopy(evidence)
            session["updated_at"] = _now().isoformat()
            return copy.deepcopy(session)

    def mark_rejected(self, project_id: str, upload_id: UUID | str, reason: str) -> None:
        with self._lock:
            session = self._sessions.get(str(upload_id))
            if not session or session["project_id"] != project_id:
                raise not_found("Upload")
            session["status"] = "rejected"
            session["rejection_reason"] = reason
            session["updated_at"] = _now().isoformat()


class MemoryObjectStore:
    """Signed-URL/object metadata fake; bytes are injected only by tests."""

    def __init__(self, *, test_mode: bool = False):
        if not test_mode:
            raise RuntimeError("MemoryObjectStore is test-only")
        self._objects: dict[str, ObjectMetadata] = {}

    def create_upload_url(
        self,
        *,
        key: str,
        mime_type: str,
        bytes: int,
        sha256: str,
        expires_at: datetime,
    ) -> dict[str, Any]:
        return {
            "method": "PUT",
            "url": f"https://object-store.invalid/upload/{key}",
            "headers": {
                "Content-Type": mime_type,
                "X-TRT-Content-SHA256": sha256,
            },
            "expires_at": expires_at.isoformat(),
        }

    def metadata(self, key: str) -> ObjectMetadata | None:
        return self._objects.get(key)

    def put_for_test(
        self,
        key: str,
        body: bytes,
        *,
        declared_mime_type: str,
        detected_mime_type: str | None = None,
        scan_state: str = "clean",
    ) -> None:
        self._objects[key] = ObjectMetadata(
            key=key,
            bytes=len(body),
            declared_mime_type=declared_mime_type,
            detected_mime_type=detected_mime_type or declared_mime_type,
            sha256=hashlib.sha256(body).hexdigest(),
            scan_state=scan_state,
        )


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _safe_name(name: str) -> str:
    base = Path(str(name or "capture")).name
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", base).strip("._")[:120]
    return cleaned or "capture"


def _object_key(project_id: str, evidence_id: UUID, original_name: str) -> str:
    project_slug = re.sub(r"[^A-Za-z0-9_-]+", "_", project_id).strip("_")[:64] or "project"
    project_hash = hashlib.sha256(project_id.encode("utf-8")).hexdigest()[:12]
    return (
        f"projects/{project_hash}-{project_slug}/site-intelligence/evidence/"
        f"{evidence_id}/{_safe_name(original_name)}"
    )


def _request_sha256(request: UploadCreate) -> str:
    value = request.model_dump(mode="json", exclude={"client_operation_id"})
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


class MediaCoordinator:
    def __init__(
        self,
        *,
        store: ObjectStore,
        sessions: UploadSessionRepository,
        max_media_bytes: int,
        upload_ttl_seconds: int = 900,
    ):
        self.store = store
        self.sessions = sessions
        self.max_media_bytes = max(1, int(max_media_bytes))
        self.upload_ttl_seconds = max(60, min(int(upload_ttl_seconds), 3600))

    def create_upload(self, project_id: str, actor: str, request: UploadCreate) -> dict[str, Any]:
        allowed = ALLOWED_MIME_BY_TYPE.get(request.evidence_type, set())
        mime_type = request.mime_type.lower().split(";", 1)[0].strip()
        suffix = Path(request.original_name).suffix.lower()
        suffix_mimes = ALLOWED_MIME_BY_SUFFIX.get(suffix, set())
        if (
            mime_type not in allowed
            or suffix not in ALLOWED_SUFFIXES
            or mime_type not in suffix_mimes
        ):
            raise SiteIntelligenceError(
                "unsupported_media_type",
                "This file type is not approved for Site Intelligence evidence",
                status_code=415,
            )
        if request.bytes > self.max_media_bytes:
            raise SiteIntelligenceError(
                "media_too_large",
                f"Evidence exceeds the {self.max_media_bytes}-byte upload limit",
                status_code=413,
            )
        request_sha256 = _request_sha256(request)
        prior = self.sessions.find_by_operation(project_id, request.client_operation_id)
        if prior:
            if prior["request_sha256"] != request_sha256 or prior["created_by"] != actor:
                raise SiteIntelligenceError(
                    "idempotency_conflict",
                    "This media operation ID was already used with different data",
                    status_code=409,
                )
            if prior['status'] == 'rejected' and prior.get('rejection_reason') != 'expired':
                raise SiteIntelligenceError('upload_rejected', 'This upload was rejected', 409)
            if prior['status'] != 'verified' and datetime.fromisoformat(prior['expires_at']) < _now():
                # A fresh authenticated request over identical bytes renews the
                # same identity and preserves acknowledged resumable chunks.
                prior = self.sessions.renew(project_id, prior['upload_id'], _now() + timedelta(seconds=self.upload_ttl_seconds))
            if prior["status"] == "verified":
                return {
                    "upload_id": prior["upload_id"],
                    "evidence_id": prior["evidence_id"],
                    "status": "verified",
                    "evidence": copy.deepcopy(prior["evidence"]),
                    "idempotency": "duplicate_same_payload",
                }
            expires_at = datetime.fromisoformat(prior["expires_at"])
            signed = self.store.create_upload_url(
                key=prior["object_key"],
                mime_type=prior["mime_type"],
                bytes=prior["bytes"],
                sha256=prior["sha256"],
                expires_at=expires_at,
            )
            return {
                "upload_id": prior["upload_id"],
                "evidence_id": prior["evidence_id"],
                "status": prior["status"],
                "upload": signed,
                "expires_at": prior["expires_at"],
                "idempotency": "duplicate_same_payload",
            }
        upload_id = uuid4()
        key = _object_key(project_id, request.evidence_id, request.original_name)
        expires_at = _now() + timedelta(seconds=self.upload_ttl_seconds)
        session = {
            "upload_id": str(upload_id),
            "project_id": project_id,
            "evidence_id": str(request.evidence_id),
            "client_operation_id": str(request.client_operation_id),
            "request_sha256": request_sha256,
            "evidence_type": request.evidence_type,
            "original_name": _safe_name(request.original_name),
            "mime_type": mime_type,
            "bytes": request.bytes,
            "sha256": request.sha256,
            "object_key": key,
            "captured_at": request.captured_at.isoformat(),
            "created_by": actor,
            "status": "created",
            "expires_at": expires_at.isoformat(),
            "created_at": _now().isoformat(),
        }
        self.sessions.create(session)
        signed = self.store.create_upload_url(
            key=key,
            mime_type=mime_type,
            bytes=request.bytes,
            sha256=request.sha256,
            expires_at=expires_at,
        )
        return {
            "upload_id": str(upload_id),
            "evidence_id": str(request.evidence_id),
            "status": "created",
            "upload": signed,
            "expires_at": expires_at.isoformat(),
            "idempotency": "applied",
        }

    def complete_upload(self, project_id: str, upload_id: UUID | str) -> dict[str, Any]:
        session = self.sessions.get(project_id, upload_id)
        if not session:
            raise not_found("Upload")
        if session["status"] == "verified":
            return copy.deepcopy(session["evidence"])
        if session["status"] == "rejected":
            raise SiteIntelligenceError("upload_rejected", "This upload was rejected", 409)
        if datetime.fromisoformat(session["expires_at"]) < _now():
            self.sessions.mark_rejected(project_id, upload_id, "expired")
            raise SiteIntelligenceError("upload_expired", "The upload session expired; request a new one", 410)
        metadata = self.store.metadata(session["object_key"])
        if not metadata:
            raise SiteIntelligenceError(
                "upload_not_found",
                "The object store has not received this evidence yet",
                status_code=409,
                retryable=True,
            )
        if metadata.scan_state == 'scan_error':
            raise SiteIntelligenceError('media_scan_unavailable',
                'Evidence is waiting for its safety scan; the saved recording is preserved',503,retryable=True)
        mismatch = (
            metadata.bytes != session["bytes"]
            or metadata.sha256 != session["sha256"]
            or metadata.declared_mime_type != session["mime_type"]
            or metadata.detected_mime_type != session["mime_type"]
            or metadata.scan_state != "clean"
        )
        if mismatch:
            self.sessions.mark_rejected(project_id, upload_id, "verification_mismatch")
            raise SiteIntelligenceError(
                "media_verification_failed",
                "Uploaded evidence did not match its declared size, hash, type, or safety scan",
                status_code=422,
            )
        evidence = {
            "evidence_id": session["evidence_id"],
            "project_id": project_id,
            "evidence_type": session["evidence_type"],
            "original_name": session["original_name"],
            "mime_type": session["mime_type"],
            "bytes": session["bytes"],
            "sha256": session["sha256"],
            "object_key": session["object_key"],
            "captured_at": session["captured_at"],
            "captured_by": session["created_by"],
            "accepted_at": _now().isoformat(),
        }
        self.sessions.mark_verified(project_id, upload_id, evidence)
        return copy.deepcopy(evidence)
