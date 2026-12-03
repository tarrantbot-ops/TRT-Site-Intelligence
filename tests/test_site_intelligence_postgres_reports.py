"""Durable report jobs publish and read back through Project Milestones."""

from __future__ import annotations

import hashlib
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

import fitz
import psycopg
import pytest

from app.site_intelligence.errors import SiteIntelligenceError
from app.site_intelligence.lifecycle import VerificationCreate
from app.site_intelligence.plans import resolve_project_plan_record
from app.site_intelligence.postgres_reports import PostgresReportRepository
from app.site_intelligence.postgres_repository import PostgresSiteIntelligenceRepository
from app.site_intelligence.reports import (
    ReportCoordinator,
    ReportCreate,
    SourcePlanReference,
)
from app.site_intelligence.schemas import Actor, ObservationCreate, WalkCreate


DATABASE_URL = os.environ.get("TRT_SITE_INTELLIGENCE_TEST_DATABASE_URL", "")
pytestmark = pytest.mark.skipif(
    not DATABASE_URL,
    reason="set TRT_SITE_INTELLIGENCE_TEST_DATABASE_URL for durable report jobs",
)


def _guard() -> None:
    with psycopg.connect(DATABASE_URL) as connection:
        database_name = connection.execute("SELECT current_database()").fetchone()[0]
    if "test" not in str(database_name).lower():
        pytest.fail("refusing report job checks against a non-test database")


def _write_plan(path: Path) -> bytes:
    document = fitz.open()
    page = document.new_page(width=1000, height=650)
    page.draw_rect(fitz.Rect(50, 50, 950, 600), color=(0.1, 0.4, 0.5), fill=(0.92, 0.95, 0.92))
    page.insert_text((100, 135), "ROOF A / CONTROLLED REPORT", fontsize=32)
    document.save(path)
    document.close()
    return path.read_bytes()


def _seed(repository: PostgresSiteIntelligenceRepository, project: dict, source_sha: str):
    actor = Actor(user="Report Contract Tester", role="admin")
    project_id = project["project_id"]
    repository.ensure_project_binding(project_id, project, actor)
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
            ) VALUES(%s,%s,%s,'approved','Plans/Roof A.pdf','Roof A.pdf',%s,10,%s,clock_timestamp(),%s)
            """,
            (layer_id, project_id, site_id, source_sha, actor.user, actor.user),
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
                "gps_accuracy_meters": 2.8,
                "heading_degrees": 271,
            },
            site_position={
                "map_layer_id": str(layer_id),
                "normalized_x": 0.643,
                "normalized_y": 0.287,
                "placement_method": "manual",
            },
            title="Possible open seam",
            spoken_note="The seam may be open and moisture could be getting underneath.",
            category="repair",
            severity="high",
        ),
    )
    provider_payload = {
        "schema_version": 1,
        "provider": "fixture-provider",
        "model": "fixture-model",
        "pipeline_version": "fixture-pipeline",
        "evidence_ids": [],
        "evidence_set_sha256": hashlib.sha256(b"[]").hexdigest(),
        "transcript": "The seam may be open and moisture could be getting underneath.",
        "title": {"value": "Possible open seam", "confidence": 0.9},
        "category": {"value": "repair", "confidence": 0.9},
        "severity": {"value": "high", "confidence": 0.9},
        "location_label": {"value": "Roof A", "confidence": 0.8},
        "condition": {"value": "Seam may be open", "confidence": 0.8},
        "measurement": {"value": None, "unit": None, "source": "unknown", "confidence": 0.2},
        "risk": {"value": "Moisture could be getting underneath", "confidence": 0.7},
        "recommended_action": {"value": "Probe and repair if confirmed", "confidence": 0.8},
        "description": {"value": "Possible seam opening", "confidence": 0.8},
        "uncertainties": ["The condition and moisture are not confirmed."],
        "processing_started_at": now.isoformat(),
        "processing_completed_at": now.isoformat(),
        "created_at": now.isoformat(),
    }
    draft = repository.record_ai_interpretation(project_id, observation_id, provider_payload)
    repository.append_verification(
        project_id,
        observation_id,
        actor,
        VerificationCreate(
            client_operation_id=uuid4(),
            ai_interpretation_id=draft["ai_interpretation_id"],
            decision="accepted",
            reason="Matched the controlled field fixture",
        ),
    )
    return actor, walk_id, observation_id


def _wait(repository: PostgresReportRepository, project_id: str, report_id: str) -> dict:
    deadline = time.monotonic() + 12
    while time.monotonic() < deadline:
        report = repository.get_report(project_id, report_id)
        if report["state"] in {"published", "failed"}:
            return report
        time.sleep(0.05)
    raise AssertionError("report job did not reach a terminal state")


def test_report_job_publishes_once_and_output_cannot_reenter_plan_intake(project_registry):
    _guard()
    project_id = f"REPORT-{uuid4()}"
    project = project_registry.create("Durable Report Pilot", "Synthetic test location", "tester", project_id=project_id)
    root = project_registry.project_root(project)
    plans = root / "Plans"
    plans.mkdir()
    source_path = plans / "Roof A.pdf"
    source_bytes = _write_plan(source_path)
    source_sha = hashlib.sha256(source_bytes).hexdigest()
    project_registry.register_plan(project_id, "Plans/Roof A.pdf", label="Synthetic roof", page=1, role="roof_plan", user="tester")

    domain = PostgresSiteIntelligenceRepository(DATABASE_URL, min_pool_size=1, max_pool_size=4)
    actor, walk_id, observation_id = _seed(domain, project, source_sha)
    report_repository = PostgresReportRepository(pool=domain.pool)
    coordinator = ReportCoordinator(
        repository=report_repository,
        domain_repository=domain,
        project_lookup=lambda value: project if value == project_id else None,
        document_lookup=project_registry.documents,
        project_root_lookup=project_registry.project_root,
        invalidate_documents=lambda _: None,
        max_workers=1,
    )
    report_id = uuid4()
    try:
        requested = ReportCreate(
            report_id=report_id,
            client_operation_id=uuid4(),
            report_type="site_inspection",
            walk_id=walk_id,
            observation_ids=[observation_id],
            source_plan=SourcePlanReference(
                name=source_path.name,
                relative_path="Plans/Roof A.pdf",
                page=1,
                source_sha256=source_sha,
            ),
        )
        queued = coordinator.enqueue(project_id, project, actor, requested)
        published = _wait(report_repository, project_id, str(report_id))
        replay = coordinator.enqueue(project_id, project, actor, requested)
        target = coordinator.document(project_id, report_id)
        assert queued["state"] in {"frozen", "rendering"}
        assert published["state"] == "published", published["job"]
        assert replay["report_id"] == str(report_id)
        assert target.is_file()
        assert target.parent.name == "C8 Installation"
        assert hashlib.sha256(target.read_bytes()).hexdigest() == published["pdf_sha256"]
        listing = project_registry.documents(project_id)
        output_group = next(
            group
            for stage in listing["stages"]
            for group in stage["classes"]
            if group["class"] == "site_intelligence_c8"
        )
        output_record = next(file for file in output_group["files"] if file["path"] == str(target))
        with pytest.raises(SiteIntelligenceError) as raised:
            resolve_project_plan_record(listing, output_record["relative_path"])
        assert raised.value.code == "not_found"
    finally:
        coordinator.close()
        domain.close()
