"""Authenticated, resumable same-origin transport for private evidence.

The staging directory must live on the encrypted SI volume. Acknowledged chunks
are fsynced before a receipt is returned. Neither S3 credentials nor signed write
URLs leave the server. Filesystem locks also serialize multiple app workers.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import hashlib
import math
import os
from pathlib import Path
import tempfile
from typing import Iterator
from uuid import UUID

from .errors import SiteIntelligenceError, not_found

CHUNK_BYTES = 8 * 1024 * 1024


class MediaBridge:
    def __init__(self, coordinator, staging_root: str | Path):
        self.coordinator = coordinator
        self.root = Path(staging_root).resolve()
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)

    def session(self, project_id: str, upload_id: UUID | str, actor: str):
        session = self.coordinator.sessions.get(project_id, upload_id)
        if not session or session['created_by'] != actor:
            raise not_found('Upload')
        if session['status'] in {'rejected', 'expired'}:
            raise SiteIntelligenceError('upload_rejected', 'This upload was rejected', 409)
        if session['status'] != 'verified' and datetime.fromisoformat(session['expires_at']) < datetime.now(timezone.utc):
            raise SiteIntelligenceError('upload_expired', 'Request a new upload session', 410)
        return session

    @contextmanager
    def locked(self, upload_id: UUID | str) -> Iterator[Path]:
        folder = self.root / str(UUID(str(upload_id)))
        folder.mkdir(mode=0o700, exist_ok=True)
        with (folder / '.lock').open('a+b') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield folder

    @staticmethod
    def _fsync_folder(folder: Path):
        descriptor = os.open(folder, os.O_DIRECTORY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)

    def status(self, project_id, upload_id, actor):
        session = self.session(project_id, upload_id, actor)
        with self.locked(upload_id) as folder:
            chunks = [{'index': int(p.stem), 'bytes': p.stat().st_size,
                       'sha256': hashlib.sha256(p.read_bytes()).hexdigest()}
                      for p in sorted(folder.glob('*.part'))]
        return {'chunk_bytes': CHUNK_BYTES, 'chunks': chunks, 'status': session['status']}

    def put_chunk(self, project_id, upload_id, actor, index: int, data: bytes):
        with self.locked(upload_id) as folder:
            session = self.session(project_id, upload_id, actor)
            count = math.ceil(session['bytes'] / CHUNK_BYTES)
            if index < 0 or index >= count:
                raise SiteIntelligenceError('invalid_chunk', 'Invalid media chunk index', 422)
            expected = min(CHUNK_BYTES, session['bytes'] - index * CHUNK_BYTES)
            if len(data) != expected:
                raise SiteIntelligenceError('invalid_chunk_size', 'Media chunk has an unexpected size', 422)
            digest = hashlib.sha256(data).hexdigest()
            target = folder / f'{index:06d}.part'
            if target.exists():
                if hashlib.sha256(target.read_bytes()).hexdigest() != digest:
                    raise SiteIntelligenceError('chunk_conflict', 'This media chunk was already saved with different bytes', 409)
                return {'index': index, 'bytes': expected, 'sha256': digest, 'duplicate': True}
            if session['status'] == 'verified':
                raise SiteIntelligenceError('evidence_immutable', 'Accepted evidence cannot be changed', 409)
            fd, name = tempfile.mkstemp(prefix='.pending-', dir=folder)
            try:
                with os.fdopen(fd, 'wb') as output:
                    output.write(data)
                    output.flush()
                    os.fsync(output.fileno())
                os.replace(name, target)
                self._fsync_folder(folder)
            finally:
                Path(name).unlink(missing_ok=True)
            return {'index': index, 'bytes': expected, 'sha256': digest, 'duplicate': False}

    def complete(self, project_id, upload_id, actor):
        with self.locked(upload_id) as folder:
            session = self.session(project_id, upload_id, actor)
            if session['status'] == 'verified':
                return session['evidence']
            count = math.ceil(session['bytes'] / CHUNK_BYTES)
            digest = hashlib.sha256()
            with tempfile.NamedTemporaryFile(prefix='.assemble-', dir=folder) as output:
                total = 0
                for index in range(count):
                    part = folder / f'{index:06d}.part'
                    if not part.is_file():
                        raise SiteIntelligenceError('upload_incomplete', 'Some recording chunks have not arrived', 409, retryable=True)
                    data = part.read_bytes()
                    digest.update(data)
                    total += len(data)
                    output.write(data)
                output.flush()
                if total != session['bytes'] or digest.hexdigest() != session['sha256']:
                    raise SiteIntelligenceError('media_hash_mismatch', 'Recording bytes did not match the original', 422)
                self.coordinator.store.put_evidence_file(session, Path(output.name))
            evidence = self.coordinator.complete_upload(project_id, upload_id)
            # Delete staging only after the immutable database receipt commits.
            for part in folder.glob('*.part'):
                part.unlink()
            self._fsync_folder(folder)
            return evidence
