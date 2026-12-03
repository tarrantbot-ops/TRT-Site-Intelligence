"""Private S3-compatible storage with server-side byte inspection.

Signed PUT metadata is treated only as upload intent. Completion downloads the
object through the server, recomputes size/SHA-256, identifies the byte type,
and runs the configured malware scanner before ``MediaCoordinator`` can accept
an immutable evidence row.
"""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Protocol, Sequence

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

from .media import ObjectMetadata


class MediaInspector(Protocol):
    def inspect(self, path: Path) -> tuple[str, str]: ...
    def assert_ready(self) -> dict[str, Any]: ...


MIME_ALIASES = {
    "audio/x-wav": "audio/wav",
    "audio/x-m4a": "audio/mp4",
    "image/jpg": "image/jpeg",
}


@dataclass(slots=True)
class FileCommandMediaInspector:
    """Use libmagic plus a non-shell malware command.

    ``test_mode`` is explicit and cannot be enabled accidentally by omitting a
    scanner. Runtime construction must provide a scanner command such as a
    protected ``clamdscan`` deployment.
    """

    scanner_command: tuple[str, ...] = ()
    file_command: str = "file"
    timeout_seconds: int = 120
    test_mode: bool = False

    def __init__(
        self,
        *,
        scanner_command: Sequence[str] | None = None,
        file_command: str = "file",
        timeout_seconds: int = 120,
        test_mode: bool = False,
    ) -> None:
        self.scanner_command = tuple(str(item) for item in (scanner_command or ()) if str(item))
        self.file_command = str(file_command or "file")
        self.timeout_seconds = max(5, min(int(timeout_seconds), 900))
        self.test_mode = bool(test_mode)
        if not self.scanner_command and not self.test_mode:
            raise RuntimeError("a malware scanner command is required for Site Intelligence media")
        self.assert_ready()

    def assert_ready(self) -> dict[str, Any]:
        file_binary = shutil.which(self.file_command)
        if not file_binary:
            raise RuntimeError("the file-type inspection command is unavailable")
        scanner_binary = None
        if self.scanner_command:
            scanner_binary = shutil.which(self.scanner_command[0])
            if not scanner_binary:
                raise RuntimeError("the configured Site Intelligence malware scanner is unavailable")
        return {
            "type_detector": str(file_binary),
            "malware_scanner": str(scanner_binary) if scanner_binary else "explicit-test-only",
            "test_mode": self.test_mode,
        }

    def inspect(self, path: Path) -> tuple[str, str]:
        identified = subprocess.run(
            [self.file_command, "--brief", "--mime-type", "--", str(path)],
            check=False,
            capture_output=True,
            text=True,
            timeout=self.timeout_seconds,
        )
        if identified.returncode != 0:
            return "application/octet-stream", "scan_error"
        detected = MIME_ALIASES.get(identified.stdout.strip().lower(), identified.stdout.strip().lower())
        if not detected:
            detected = "application/octet-stream"
        if detected in {'video/webm','audio/webm','video/mp4','audio/mp4','application/ogg','audio/ogg'}:
            # libmagic identifies containers, while the recorder declares their
            # actual streams. Verify them so audio-only WebM/MP4 is accepted.
            probed = subprocess.run(['ffprobe','-v','error','-show_entries','stream=codec_type',
                                     '-of','json',str(path)],capture_output=True,text=True,timeout=30)
            if probed.returncode == 0:
                streams = {item.get('codec_type') for item in json.loads(probed.stdout).get('streams',[])}
                if 'audio' in streams and 'video' not in streams:
                    detected = 'audio/webm' if 'webm' in detected else 'audio/ogg' if 'ogg' in detected else 'audio/mp4'
        if self.test_mode:
            return detected, "clean"
        scanned = subprocess.run(
            [*self.scanner_command, str(path)],
            check=False,
            capture_output=True,
            text=True,
            timeout=self.timeout_seconds,
        )
        if scanned.returncode == 0:
            scan_state = "clean"
        elif scanned.returncode == 1:
            scan_state = "quarantined"
        else:
            scan_state = "scan_error"
        return detected, scan_state


class S3ObjectStore:
    """S3-compatible object adapter with bounded server-side verification."""

    def __init__(
        self,
        *,
        endpoint_url: str,
        bucket: str,
        region: str,
        access_key_id: str,
        secret_access_key: str,
        inspector: MediaInspector | None,
        max_media_bytes: int,
        addressing_style: str = "path",
        verify_tls: bool | str = True,
        connect_timeout_seconds: int = 5,
        read_timeout_seconds: int = 120,
        client: Any | None = None,
        temporary_directory: str | None = None,
    ) -> None:
        if not str(endpoint_url or "").strip() or not str(bucket or "").strip():
            raise ValueError("Site Intelligence object endpoint and bucket are required")
        if not str(access_key_id or "") or not str(secret_access_key or ""):
            raise ValueError("Site Intelligence object-store credentials are required")
        self.endpoint_url = str(endpoint_url).rstrip("/")
        self.bucket = str(bucket)
        self.region = str(region or "us-east-1")
        self.inspector = inspector
        self.temporary_directory = temporary_directory
        self.max_media_bytes = max(1, int(max_media_bytes))
        self.client = client or boto3.client(
            "s3",
            endpoint_url=self.endpoint_url,
            region_name=self.region,
            aws_access_key_id=access_key_id,
            aws_secret_access_key=secret_access_key,
            verify=verify_tls,
            config=Config(
                signature_version="s3v4",
                connect_timeout=max(1, int(connect_timeout_seconds)),
                read_timeout=max(5, int(read_timeout_seconds)),
                retries={"max_attempts": 3, "mode": "standard"},
                s3={"addressing_style": addressing_style},
            ),
        )

    def assert_ready(self) -> dict[str, Any]:
        inspector = self.inspector.assert_ready() if self.inspector is not None else None
        self.client.head_bucket(Bucket=self.bucket)
        versioning = self.client.get_bucket_versioning(Bucket=self.bucket)
        if versioning.get("Status") != "Enabled":
            raise RuntimeError("Site Intelligence object storage versioning is not enabled")
        return {
            "endpoint": self.endpoint_url,
            "bucket": self.bucket,
            "region": self.region,
            "reachable": True,
            "byte_verification": True,
            "malware_scan": bool(inspector),
            "versioning": True,
        }

    def create_upload_url(
        self,
        *,
        key: str,
        mime_type: str,
        bytes: int,
        sha256: str,
        expires_at: datetime,
    ) -> dict[str, Any]:
        seconds = max(
            1,
            min(
                3600,
                int((expires_at.astimezone(timezone.utc) - datetime.now(timezone.utc)).total_seconds()),
            ),
        )
        metadata = {"trt-sha256": sha256, "trt-bytes": str(int(bytes))}
        url = self.client.generate_presigned_url(
            "put_object",
            Params={
                "Bucket": self.bucket,
                "Key": key,
                "ContentType": mime_type,
                "Metadata": metadata,
            },
            ExpiresIn=seconds,
            HttpMethod="PUT",
        )
        return {
            "method": "PUT",
            "url": url,
            "headers": {
                "Content-Type": mime_type,
                "X-Amz-Meta-Trt-Sha256": sha256,
                "X-Amz-Meta-Trt-Bytes": str(int(bytes)),
            },
            "expires_at": expires_at.astimezone(timezone.utc).isoformat(),
        }

    def metadata(self, key: str) -> ObjectMetadata | None:
        if self.inspector is None:
            raise RuntimeError("Site Intelligence media inspection is not configured")
        try:
            head = self.client.head_object(Bucket=self.bucket, Key=key)
        except ClientError as exc:
            code = str(exc.response.get("Error", {}).get("Code") or "")
            if code in {"404", "NoSuchKey", "NotFound"}:
                return None
            raise
        declared_mime = str(head.get("ContentType") or "application/octet-stream").split(";", 1)[0].lower()
        declared_bytes = int(head.get("ContentLength") or 0)
        if declared_bytes <= 0 or declared_bytes > self.max_media_bytes:
            return ObjectMetadata(
                key=key,
                bytes=declared_bytes,
                declared_mime_type=declared_mime,
                detected_mime_type="application/octet-stream",
                sha256="",
                scan_state="size_rejected",
            )
        response = self.client.get_object(Bucket=self.bucket, Key=key)
        body = response["Body"]
        digest = hashlib.sha256()
        written = 0
        try:
            with tempfile.NamedTemporaryFile(prefix="trt-si-media-", suffix=".bin", dir=self.temporary_directory) as temporary:
                while True:
                    chunk = body.read(1024 * 1024)
                    if not chunk:
                        break
                    written += len(chunk)
                    if written > self.max_media_bytes:
                        return ObjectMetadata(
                            key=key,
                            bytes=written,
                            declared_mime_type=declared_mime,
                            detected_mime_type="application/octet-stream",
                            sha256="",
                            scan_state="size_rejected",
                        )
                    digest.update(chunk)
                    temporary.write(chunk)
                temporary.flush()
                detected_mime, scan_state = self.inspector.inspect(Path(temporary.name))
        finally:
            body.close()
        return ObjectMetadata(
            key=key,
            bytes=written,
            declared_mime_type=declared_mime,
            detected_mime_type=detected_mime,
            sha256=digest.hexdigest(),
            scan_state=scan_state,
        )

    def put_evidence_file(self, session: dict[str, Any], path: Path) -> None:
        """Create once; a replay may only reference exactly the same object."""
        try:
            with path.open('rb') as source:
                self.client.put_object(
                    Bucket=self.bucket, Key=session['object_key'], Body=source,
                    ContentLength=session['bytes'], ContentType=session['mime_type'],
                    Metadata={'trt-sha256': session['sha256'], 'trt-bytes': str(session['bytes'])},
                    IfNoneMatch='*',
                )
        except ClientError as exc:
            if str(exc.response.get('Error', {}).get('Code')) not in {'PreconditionFailed', '412'}:
                raise
            head = self.client.head_object(Bucket=self.bucket, Key=session['object_key'])
            if head.get('Metadata', {}).get('trt-sha256') != session['sha256'] or head.get('ContentLength') != session['bytes']:
                raise ValueError('Immutable evidence key already contains different bytes') from exc

    def open_evidence(self, key: str, byte_range: str | None = None):
        import re
        params = {'Bucket': self.bucket, 'Key': key}
        if byte_range:
            if not re.fullmatch(r'bytes=(\d+-\d*|-\d+)', byte_range):
                from .errors import SiteIntelligenceError
                raise SiteIntelligenceError('invalid_range', 'Choose one valid byte range', 416)
            params['Range'] = byte_range
        try:
            return self.client.get_object(**params)
        except ClientError as exc:
            if str(exc.response.get('Error', {}).get('Code')) in {'InvalidRange', '416'}:
                from .errors import SiteIntelligenceError
                raise SiteIntelligenceError('invalid_range', 'The requested media range is unavailable', 416) from exc
            raise

    def put_private(
        self,
        key: str,
        body: bytes,
        *,
        mime_type: str,
        sha256: str | None = None,
    ) -> dict[str, Any]:
        content = bytes(body)
        digest = hashlib.sha256(content).hexdigest()
        if sha256 and digest != sha256:
            raise ValueError("private object bytes do not match the supplied SHA-256")
        self.client.put_object(
            Bucket=self.bucket,
            Key=key,
            Body=content,
            ContentType=mime_type,
            Metadata={"trt-sha256": digest, "trt-bytes": str(len(content))},
        )
        return {"object_key": key, "sha256": digest, "bytes": len(content), "mime_type": mime_type}

    def create_download_url(self, key: str, *, ttl_seconds: int = 300) -> dict[str, Any]:
        seconds = max(30, min(int(ttl_seconds), 3600))
        url = self.client.generate_presigned_url(
            "get_object",
            Params={"Bucket": self.bucket, "Key": key},
            ExpiresIn=seconds,
            HttpMethod="GET",
        )
        return {
            "url": url,
            "expires_at": datetime.fromtimestamp(
                datetime.now(timezone.utc).timestamp() + seconds,
                tz=timezone.utc,
            ).isoformat(),
        }

    def read_bytes(self, key: str, *, max_bytes: int | None = None) -> bytes:
        limit = max(1, int(max_bytes or self.max_media_bytes))
        response = self.client.get_object(Bucket=self.bucket, Key=key)
        body = response["Body"]
        chunks: list[bytes] = []
        total = 0
        try:
            while True:
                chunk = body.read(1024 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > limit:
                    raise ValueError("private object exceeds the configured read limit")
                chunks.append(chunk)
        finally:
            body.close()
        return b"".join(chunks)


__all__ = ["FileCommandMediaInspector", "MediaInspector", "S3ObjectStore"]
