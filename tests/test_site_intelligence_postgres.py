"""Live contract checks for the PostgreSQL/PostGIS Site Intelligence adapter.

These tests are opt-in because they intentionally require an isolated database
with migration 007 already applied.  They never run against an unlabelled
database: the database name must contain ``test`` and the caller must provide
``TRT_SITE_INTELLIGENCE_TEST_DATABASE_URL`` explicitly.
"""

from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import psycopg
import pytest

from app.site_intelligence.errors import SiteIntelligenceError
from app.site_intelligence.lifecycle import (
    ObservationEventCreate,
    RepairCreate,
    RepairEvidenceCreate,
    VerificationCreate,
)
from app.site_intelligence.postgres_repository import (
    PostgresSiteIntelligenceRepository,
)
from app.site_intelligence.repository import payload_sha256
from app.site_intelligence.schemas import (
    Actor,
    ObservationCreate,
    ObservationEvidenceCreate,
    PinRevisionCreate,
    TrackPointBatch,
    WalkCreate,
    WalkEnd,
)


DATABASE_URL = os.environ.get("TRT_SITE_INTELLIGENCE_TEST_DATABASE_URL", "")
pytestmark = pytest.mark.skipif(
    not DATABASE_URL,
    reason="set TRT_SITE_INTELLIGENCE_TEST_DATABASE_URL for the disposable PostGIS contract test",
)


def _guard_test_database() -> None:
    with psycopg.connect(DATABASE_URL) as connection:
        database_name = connection.execute("SELECT current_database()").fetchone()[0]
    if "test" not in str(database_name).lower():
        pytest.fail("refusing Site Intelligence integration test against a non-test database")


def _seed_approved_layer(
    repository: PostgresSiteIntelligenceRepository,
    *,
    project_id: str,
    actor: Actor,
) -> tuple[object, object]:
    site_id = uuid4()
    map_layer_id = uuid4()
    repository.ensure_project_binding(
        project_id,
        {
            "project_id": project_id,
            "project_name": "PostGIS contract test",
            "roofing_type": "commercial",
        },
        actor,
    )
    with psycopg.connect(DATABASE_URL) as connection:
        connection.execute("SET search_path TO trt_site_intelligence, public")
        connection.execute(
            """
            INSERT INTO si_sites(site_id, project_id, name, created_by)
            VALUES (%s, %s, 'Main test site', %s)
            """,
            (site_id, project_id, actor.user),
        )
        connection.execute(
            """
            INSERT INTO si_map_layers(
              map_layer_id, project_id, site_id, state,
              source_relative_path, source_name, source_sha256, source_bytes,
              approved_by, approved_at, created_by
            ) VALUES (
              %s, %s, %s, 'approved',
              'Plans/test-roof-plan.pdf', 'test-roof-plan.pdf', %s, 1024,
              %s, clock_timestamp(), %s
            )
            """,
            (map_layer_id, project_id, site_id, "a" * 64, actor.user, actor.user),
        )
    return site_id, map_layer_id


def test_append_only_audit_receipt_hashes_state_without_storing_raw_payload() -> None:
    _guard_test_database()
    repository = PostgresSiteIntelligenceRepository(DATABASE_URL)
    project_id = f"AUDIT-{uuid4()}"
    actor = Actor(user="Audit Contract Tester", role="admin")
    try:
        repository.ensure_project_binding(
            project_id,
            {
                "project_id": project_id,
                "project_name": "Audit contract test",
                "roofing_type": "commercial",
            },
            actor,
        )
        repository.record_audit(
            project_id,
            actor=actor.user,
            action="observation_viewed",
            resource_type="observation",
            resource_id="fixture-observation",
            correlation_id="fixture-correlation",
            before={"private_note": "before value"},
            after={"private_note": "after value"},
            context={"filtered": False},
        )
        with psycopg.connect(DATABASE_URL) as connection:
            connection.execute("SET search_path TO trt_site_intelligence, public")
            row = connection.execute(
                """
                SELECT actor,action,resource_type,resource_id,correlation_id,
                       before_sha256,after_sha256,context
                FROM si_audit_log WHERE project_id=%s
                """,
                (project_id,),
            ).fetchone()
        assert row[:5] == (
            actor.user,
            "observation_viewed",
            "observation",
            "fixture-observation",
            "fixture-correlation",
        )
        assert row[5] == payload_sha256({"private_note": "before value"})
        assert row[6] == payload_sha256({"private_note": "after value"})
        assert row[7] == {"filtered": False}
    finally:
        repository.close()


def _ai_payload(now: datetime) -> dict:
    return {
        "schema_version": 1,
        "provider": "fixture-provider",
        "model": "fixture-model-v1",
        "pipeline_version": "site-intelligence-fixture-v1",
        "evidence_ids": [],
        "evidence_set_sha256": "d" * 64,
        "transcript": "The seam may be open and water could be entering.",
        "title": {"value": "Open seam", "confidence": 0.96},
        "category": {"value": "repair", "confidence": 0.94},
        "severity": {"value": "high", "confidence": 0.95},
        "location_label": {"value": "Roof A", "confidence": 0.91},
        "condition": {"value": "Seam may be open", "confidence": 0.90},
        "measurement": {
            "value": None,
            "unit": None,
            "source": "unknown",
            "confidence": 0.20,
        },
        "risk": {"value": "Water could enter", "confidence": 0.72},
        "recommended_action": {"value": "Probe and repair the seam", "confidence": 0.86},
        "description": {"value": "Possible open TPO seam", "confidence": 0.93},
        "uncertainties": ["The opening and water entry are not yet confirmed."],
        "processing_started_at": now.isoformat(),
        "processing_completed_at": now.isoformat(),
        "created_at": now.isoformat(),
    }


def test_postgres_adapter_persists_idempotent_walk_observation_and_full_lifecycle():
    _guard_test_database()
    repository = PostgresSiteIntelligenceRepository(
        DATABASE_URL,
        min_pool_size=1,
        max_pool_size=3,
    )
    actor = Actor(user="PostGIS Contract Tester", role="admin")
    project_id = f"PG-CONTRACT-{uuid4()}"
    now = datetime.now(timezone.utc)
    site_id, map_layer_id = _seed_approved_layer(
        repository,
        project_id=project_id,
        actor=actor,
    )
    walk_id = uuid4()
    device_id = uuid4()

    try:
        start = WalkCreate(
            walk_id=walk_id,
            client_operation_id=uuid4(),
            site_id=str(site_id),
            map_layer_id=str(map_layer_id),
            device_started_at=now,
            location_consent=True,
            device_installation_id=device_id,
        )
        first_start = repository.start_walk(project_id, actor, start)
        replayed_start = repository.start_walk(project_id, actor, start)
        assert first_start.duplicate is False
        assert replayed_start.duplicate is True
        assert replayed_start.value == first_start.value
        assert repository.operation_applied(project_id, start.client_operation_id)

        changed_start = start.model_copy(
            update={"map_layer_id": str(uuid4())},
        )
        with pytest.raises(SiteIntelligenceError, match="operation ID") as conflict:
            repository.start_walk(project_id, actor, changed_start)
        assert conflict.value.code == "idempotency_conflict"

        point_id = uuid4()
        track = TrackPointBatch.model_validate(
            {
                "client_operation_id": str(uuid4()),
                "points": [
                    {
                        "client_point_id": str(point_id),
                        "sequence": 0,
                        "captured_at": now.isoformat(),
                        "position": {
                            "latitude": 32.75511,
                            "longitude": -97.33082,
                            "altitude_meters": 201.2,
                            "gps_accuracy_meters": 2.8,
                            "heading_degrees": 271,
                            "pitch_degrees": 1.5,
                            "roll_degrees": -0.5,
                        },
                    }
                ],
            }
        )
        assert repository.append_track_points(project_id, walk_id, actor, track).value[
            "track_point_count"
        ] == 1
        assert repository.append_track_points(project_id, walk_id, actor, track).duplicate

        observation_id = uuid4()
        create = ObservationCreate.model_validate(
            {
                "observation_id": str(observation_id),
                "client_operation_id": str(uuid4()),
                "walk_id": str(walk_id),
                "captured_at": now.isoformat(),
                "raw_position": {
                    "latitude": 32.75511,
                    "longitude": -97.33082,
                    "altitude_meters": 201.2,
                    "gps_accuracy_meters": 2.8,
                    "heading_degrees": 271,
                    "pitch_degrees": 1.5,
                    "roll_degrees": -0.5,
                },
                "site_position": {
                    "map_layer_id": str(map_layer_id),
                    "normalized_x": 0.643,
                    "normalized_y": 0.287,
                    "placement_method": "camera_proposal",
                    "placement_accuracy_meters": 2.8,
                },
                "title": "Open seam - high priority",
                "spoken_note": "The seam may be open and water could be entering.",
                "category": "repair",
                "severity": "high",
            }
        )
        created = repository.create_observation(project_id, actor, create)
        assert created.value["display_code"] == "OBS-0001"
        assert created.value["raw_position"]["latitude"] == pytest.approx(32.75511)
        assert created.value["current_site_position"]["normalized_x"] == pytest.approx(0.643)

        correction = PinRevisionCreate.model_validate(
            {
                "client_operation_id": str(uuid4()),
                "site_position": {
                    "map_layer_id": str(map_layer_id),
                    "normalized_x": 0.655,
                    "normalized_y": 0.291,
                    "placement_method": "manual",
                    "placement_accuracy_meters": 1.0,
                },
                "reason": "Aligned with the visible seam",
            }
        )
        corrected = repository.append_pin_revision(
            project_id, observation_id, actor, correction
        ).value
        assert corrected["raw_position"] == created.value["raw_position"]
        assert corrected["initial_site_position"] == created.value["initial_site_position"]
        assert corrected["current_site_position"]["normalized_x"] == pytest.approx(0.655)
        assert len(corrected["pin_revisions"]) == 2

        draft = repository.record_ai_interpretation(
            project_id, observation_id, _ai_payload(now)
        )
        replayed_draft = repository.record_ai_interpretation(
            project_id, observation_id, _ai_payload(now)
        )
        assert replayed_draft["ai_interpretation_id"] == draft["ai_interpretation_id"]
        assert draft["authority_state"] == "ai_draft_unverified"

        verification = VerificationCreate(
            client_operation_id=uuid4(),
            ai_interpretation_id=draft["ai_interpretation_id"],
            decision="accepted",
            reason="Confirmed against the field evidence",
        )
        verified = repository.append_verification(
            project_id, observation_id, actor, verification
        ).value
        assert verified["status"] == "verified"
        assert verified["verified_finding"]["verified_by"] == actor.user

        upload_id = uuid4()
        evidence_id = uuid4()
        media_operation_id = uuid4()
        object_key = f"test/{project_id}/{upload_id}.jpg"
        with psycopg.connect(DATABASE_URL) as connection:
            connection.execute("SET search_path TO trt_site_intelligence, public")
            connection.execute(
                """
                INSERT INTO si_uploads(
                  upload_id, project_id, evidence_id, client_operation_id,
                  request_sha256, evidence_type, original_name, captured_at,
                  created_by, object_key,
                  expected_mime_type, expected_bytes, expected_sha256,
                  status, expires_at, completed_at
                ) VALUES (
                  %s,%s,%s,%s,%s,'photo','before.jpg',%s,%s,%s,
                  'image/jpeg',1,%s,'verified',clock_timestamp()+interval '1 hour',clock_timestamp()
                )
                """,
                (
                    upload_id, project_id, evidence_id, media_operation_id,
                    "f" * 64, now, actor.user, object_key, "e" * 64,
                ),
            )
            connection.execute(
                """
                INSERT INTO si_evidence(
                  evidence_id, project_id, upload_id, evidence_type,
                  original_name, mime_type, bytes, sha256, object_key,
                  captured_at, captured_by
                ) VALUES (%s,%s,%s,'photo','before.jpg','image/jpeg',1,%s,%s,%s,%s)
                """,
                (evidence_id, project_id, upload_id, "e" * 64, object_key, now, actor.user),
            )

        evidence_link = ObservationEvidenceCreate(
            client_operation_id=uuid4(),
            evidence_ids=[evidence_id],
            relationship="supporting",
        )
        linked = repository.attach_observation_evidence(
            project_id, observation_id, actor, evidence_link
        )
        assert linked.value["evidence_ids"] == [str(evidence_id)]
        assert repository.attach_observation_evidence(
            project_id, observation_id, actor, evidence_link
        ).duplicate

        repair_id = uuid4()
        repair = RepairCreate(
            repair_id=repair_id,
            client_operation_id=uuid4(),
            work_order_reference="WO-PG-1",
            assigned_to="TRT Service Crew",
            note="Repair the original observation",
        )
        assert repository.create_repair(project_id, observation_id, actor, repair).value[
            "status"
        ] == "work_ordered"

        roof_section_id = uuid4()
        component_id = uuid4()
        with psycopg.connect(DATABASE_URL) as connection:
            connection.execute("SET search_path TO trt_site_intelligence, public")
            connection.execute(
                """
                INSERT INTO si_roof_sections(
                  roof_section_id,project_id,map_layer_id,client_operation_id,
                  request_sha256,name,normalized_boundary,created_by
                ) VALUES(
                  %s,%s,%s,%s,%s,'Roof A',
                  ST_GeomFromText('POLYGON((0 0,1 0,1 1,0 1,0 0))',0),%s
                )
                """,
                (roof_section_id, project_id, map_layer_id, uuid4(), "a" * 64, actor.user),
            )
            connection.execute(
                """
                INSERT INTO si_layer_registrations(
                  registration_id,project_id,map_layer_id,client_operation_id,
                  request_sha256,version,method,control_points,transform,
                  residual_meters,local_scale_meters_per_unit,
                  accepted,accepted_by,accepted_at,created_by
                ) VALUES(
                  %s,%s,%s,%s,%s,1,'control_points','[]'::jsonb,'{}'::jsonb,
                  0.5,100,true,%s,clock_timestamp(),%s
                )
                """,
                (uuid4(), project_id, map_layer_id, uuid4(), "b" * 64, actor.user, actor.user),
            )
            connection.execute(
                """
                INSERT INTO si_components(
                  component_id,project_id,roof_section_id,client_operation_id,
                  request_sha256,name,component_type,normalized_geometry,created_by
                ) VALUES(
                  %s,%s,%s,%s,%s,'RTU-4','rtu',ST_SetSRID(ST_MakePoint(0.653,0.287),0),%s
                )
                """,
                (component_id, project_id, roof_section_id, uuid4(), "c" * 64, actor.user),
            )
        repository.append_pin_revision(
            project_id,
            observation_id,
            actor,
            PinRevisionCreate(
                client_operation_id=uuid4(),
                site_position={
                    "map_layer_id": str(map_layer_id),
                    "roof_section_id": str(roof_section_id),
                    "normalized_x": 0.643,
                    "normalized_y": 0.287,
                    "placement_method": "manual",
                },
                reason="Associate the controlled roof section",
            ),
        )
        assert len(repository.list_observations(project_id, status="work_ordered")) == 1
        assert len(repository.list_observations(project_id, severity="high")) == 1
        assert len(repository.list_observations(project_id, assignee="TRT Service Crew")) == 1
        assert len(repository.list_observations(project_id, roof_section_id=roof_section_id)) == 1
        assert len(repository.list_observations(
            project_id,
            near_component_id=component_id,
            radius_meters=1.1,
        )) == 1
        assert repository.list_observations(
            project_id,
            near_component_id=component_id,
            radius_meters=0.9,
        ) == []

        repair_evidence = RepairEvidenceCreate(
            client_operation_id=uuid4(),
            phase="before",
            evidence_ids=[evidence_id],
            note="Before repair",
        )
        repair_link = repository.append_repair_evidence(
            project_id, repair_id, actor, repair_evidence
        )
        assert repair_link.value["repair"]["evidence"][0]["phase"] == "before"

        transitions = (
            ("repair_started", repair_id),
            ("repair_completed", repair_id),
            ("qa_passed", None),
            ("closed", None),
        )
        final = None
        for offset, (event_type, selected_repair_id) in enumerate(transitions, start=1):
            event = ObservationEventCreate(
                client_operation_id=uuid4(),
                event_type=event_type,
                repair_id=selected_repair_id,
                occurred_at=now + timedelta(seconds=offset),
                reason="Contract test",
            )
            final = repository.append_observation_event(
                project_id, observation_id, actor, event
            ).value
        assert final is not None and final["status"] == "closed"
        assert final["observation_id"] == str(observation_id)
        assert final["display_code"] == "OBS-0001"
        assert len(final["events"]) == 6

        end = WalkEnd(
            client_operation_id=uuid4(),
            device_ended_at=now + timedelta(minutes=5),
        )
        assert repository.end_walk(project_id, walk_id, actor, end).value["status"] == "ended"
        assert repository.end_walk(project_id, walk_id, actor, end).duplicate
        assert len(repository.list_observations(project_id)) == 1

        with pytest.raises(SiteIntelligenceError) as hidden:
            repository.get_observation(f"OTHER-{project_id}", observation_id)
        assert hidden.value.code == "not_found"

        with psycopg.connect(DATABASE_URL) as connection:
            connection.execute("SET search_path TO trt_site_intelligence, public")
            with pytest.raises(psycopg.Error):
                connection.execute(
                    "UPDATE si_observations SET raw_gps_accuracy_meters=99 WHERE observation_id=%s",
                    (observation_id,),
                )
    finally:
        repository.close()


def test_postgres_observation_preserves_an_unavailable_gps_fix():
    _guard_test_database()
    repository = PostgresSiteIntelligenceRepository(
        DATABASE_URL,
        min_pool_size=1,
        max_pool_size=2,
    )
    actor = Actor(user="PostGIS Contract Tester", role="admin")
    project_id = f"PG-NO-GPS-{uuid4()}"
    now = datetime.now(timezone.utc)
    site_id, map_layer_id = _seed_approved_layer(
        repository,
        project_id=project_id,
        actor=actor,
    )
    walk_id = uuid4()
    try:
        repository.start_walk(
            project_id,
            actor,
            WalkCreate(
                walk_id=walk_id,
                client_operation_id=uuid4(),
                site_id=str(site_id),
                map_layer_id=str(map_layer_id),
                device_started_at=now,
                location_consent=True,
                device_installation_id=uuid4(),
            ),
        )
        created = repository.create_observation(
            project_id,
            actor,
            ObservationCreate(
                observation_id=uuid4(),
                client_operation_id=uuid4(),
                walk_id=walk_id,
                captured_at=now,
                raw_position=None,
                site_position={
                    "map_layer_id": str(map_layer_id),
                    "normalized_x": 0.25,
                    "normalized_y": 0.75,
                    "placement_method": "manual",
                },
                title="Captured while GPS was unavailable",
            ),
        ).value

        assert created["display_code"] == "OBS-0001"
        assert created["raw_position"] is None
        assert created["current_site_position"]["normalized_x"] == pytest.approx(0.25)
        assert repository.get_observation(project_id, created["observation_id"])[
            "raw_position"
        ] is None
    finally:
        repository.close()
