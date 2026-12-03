from datetime import datetime, timezone
import hashlib
from types import SimpleNamespace
from uuid import uuid4
import pytest

from app.site_intelligence.errors import SiteIntelligenceError
from app.site_intelligence.media import MediaCoordinator, MemoryObjectStore, MemoryUploadSessionRepository, UploadCreate
from app.site_intelligence.media_bridge import MediaBridge, CHUNK_BYTES


def setup_upload(tmp_path, body=b'recording-content'):
    sessions = MemoryUploadSessionRepository(test_mode=True)
    store = MemoryObjectStore(test_mode=True)
    media = MediaCoordinator(store=store,sessions=sessions,max_media_bytes=3*CHUNK_BYTES)
    request = UploadCreate(evidence_id=uuid4(),client_operation_id=uuid4(),evidence_type='audio',
        original_name='voice.webm',mime_type='audio/webm',bytes=len(body),sha256=hashlib.sha256(body).hexdigest(),captured_at=datetime.now(timezone.utc))
    session = media.create_upload('project-a','Shane',request)
    return MediaBridge(media,tmp_path),session['upload_id'],body


def test_durable_chunk_receipt_survives_bridge_restart(tmp_path):
    bridge,upload_id,body=setup_upload(tmp_path)
    receipt=bridge.put_chunk('project-a',upload_id,'Shane',0,body)
    reopened=MediaBridge(bridge.coordinator,tmp_path)
    assert reopened.status('project-a',upload_id,'Shane')['chunks']==[{'index':0,'bytes':len(body),'sha256':receipt['sha256']}]
    assert reopened.put_chunk('project-a',upload_id,'Shane',0,body)['duplicate'] is True


def test_chunk_replay_cannot_replace_acknowledged_bytes(tmp_path):
    bridge,upload_id,body=setup_upload(tmp_path)
    bridge.put_chunk('project-a',upload_id,'Shane',0,body)
    with pytest.raises(SiteIntelligenceError,match='already saved'):
        bridge.put_chunk('project-a',upload_id,'Shane',0,b'x'*len(body))


@pytest.mark.parametrize('project,actor',[('project-b','Shane'),('project-a','Bill')])
def test_upload_is_scoped_to_project_and_uploader(tmp_path,project,actor):
    bridge,upload_id,body=setup_upload(tmp_path)
    with pytest.raises(SiteIntelligenceError) as raised:
        bridge.put_chunk(project,upload_id,actor,0,body)
    assert raised.value.status_code==404


def test_missing_chunk_never_completes_or_deletes_saved_parts(tmp_path):
    bridge,upload_id,body=setup_upload(tmp_path,b'a'*(CHUNK_BYTES+100))
    bridge.put_chunk('project-a',upload_id,'Shane',0,body[:CHUNK_BYTES])
    with pytest.raises(SiteIntelligenceError) as raised:
        bridge.complete('project-a',upload_id,'Shane')
    assert raised.value.code=='upload_incomplete'
    assert len(bridge.status('project-a',upload_id,'Shane')['chunks'])==1


def test_whole_recording_hash_is_checked_before_object_creation(tmp_path):
    bridge,upload_id,body=setup_upload(tmp_path)
    bridge.put_chunk('project-a',upload_id,'Shane',0,b'x'*len(body))
    with pytest.raises(SiteIntelligenceError) as raised:
        bridge.complete('project-a',upload_id,'Shane')
    assert raised.value.code=='media_hash_mismatch'
    assert len(bridge.status('project-a',upload_id,'Shane')['chunks'])==1
