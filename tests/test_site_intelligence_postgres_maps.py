"""Project-authorized map registration and calibration on disposable services."""

from __future__ import annotations

import os
import ssl
import time
from pathlib import Path
from urllib.request import urlopen
from uuid import uuid4

import fitz
import psycopg
import pytest

from app.site_intelligence.maps import (
    CalibrationCreate,
    CalibrationPoint,
    ComponentCreate,
    MapCoordinator,
    MapLayerApprove,
    MapLayerCreate,
    RoofSectionCreate,
    derive_affine_calibration,
    world_to_normalized,
)
from app.site_intelligence.postgres_maps import PostgresMapRepository
from app.site_intelligence.postgres_repository import (
    PostgresSiteIntelligenceRepository,
)
from app.site_intelligence.s3_storage import (
    FileCommandMediaInspector,
    S3ObjectStore,
)
from app.site_intelligence.schemas import Actor


DATABASE_URL = os.environ.get("TRT_SITE_INTELLIGENCE_TEST_DATABASE_URL", "")
OBJECT_ENDPOINT = os.environ.get("TRT_SITE_INTELLIGENCE_TEST_OBJECT_ENDPOINT", "")
OBJECT_BUCKET = os.environ.get("TRT_SITE_INTELLIGENCE_TEST_OBJECT_BUCKET", "")
OBJECT_ACCESS = os.environ.get("TRT_SITE_INTELLIGENCE_TEST_OBJECT_ACCESS_KEY", "")
OBJECT_SECRET = os.environ.get("TRT_SITE_INTELLIGENCE_TEST_OBJECT_SECRET_KEY", "")
pytestmark = pytest.mark.skipif(
    not all((DATABASE_URL, OBJECT_ENDPOINT, OBJECT_BUCKET, OBJECT_ACCESS, OBJECT_SECRET)),
    reason="set isolated PostGIS and S3 test variables for map registration",
)


def _guard() -> None:
    with psycopg.connect(DATABASE_URL) as connection:
        database_name = connection.execute("SELECT current_database()").fetchone()[0]
    if "test" not in str(database_name).lower():
        pytest.fail("refusing map integration checks against a non-test database")
    if not OBJECT_ENDPOINT.startswith(("http://127.0.0.1:", "http://localhost:", "https://127.0.0.1:", "https://localhost:")):
        pytest.fail("refusing map integration checks against a non-loopback object store")


def _write_plan(path: Path, label: str) -> None:
    document = fitz.open()
    page = document.new_page(width=1200, height=800)
    page.draw_rect(fitz.Rect(60, 60, 1140, 740), color=(0.08, 0.35, 0.42), width=7)
    page.insert_text((130, 150), label, fontsize=38)
    document.save(path)
    document.close()


def _wait_for_job(repository: PostgresMapRepository, project_id: str, job_id: str) -> dict:
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline:
        job = repository.get_job(project_id, job_id)
        if job["state"] in {"complete", "failed"}:
            return job
        time.sleep(0.05)
    raise AssertionError("map derivative job did not finish")


def test_affine_calibration_round_trip_reports_residual_and_scale():
    points = [
        CalibrationPoint(normalized_x=0, normalized_y=0, latitude=32.750, longitude=-97.340),
        CalibrationPoint(normalized_x=1, normalized_y=0, latitude=32.750, longitude=-97.330),
        CalibrationPoint(normalized_x=0, normalized_y=1, latitude=32.760, longitude=-97.340),
        CalibrationPoint(normalized_x=1, normalized_y=1, latitude=32.760, longitude=-97.330),
    ]
    transform = derive_affine_calibration(points)
    assert transform["residual_meters_rms"] < 0.001
    assert transform["local_scale_meters_per_unit"] > 900
    x, y = world_to_normalized(transform, latitude=32.755, longitude=-97.335)
    assert x == pytest.approx(0.5, abs=1e-8)
    assert y == pytest.approx(0.5, abs=1e-8)


def test_registered_project_plan_derivative_approval_geometry_and_drift(tmp_path: Path):
    _guard()
    project_id = f"MAP-{uuid4()}"
    actor = Actor(user="Map Contract Tester", role="admin")
    plans = tmp_path / "Plans"
    plans.mkdir()
    plan_path = plans / "Roof A Site Plan.pdf"
    _write_plan(plan_path, "ROOF A / RTU-4")
    documents = {
        "project_id": project_id,
        "stages": [
            {
                "code": "C1",
                "classes": [
                    {
                        "class": "provided",
                        "files": [
                            {
                                "name": plan_path.name,
                                "path": str(plan_path),
                                "relative_path": f"Plans/{plan_path.name}",
                                "bytes": plan_path.stat().st_size,
                            }
                        ],
                    }
                ],
            }
        ],
    }
    spatial = PostgresSiteIntelligenceRepository(DATABASE_URL, min_pool_size=1, max_pool_size=4)
    maps = PostgresMapRepository(pool=spatial.pool)
    store = S3ObjectStore(
        endpoint_url=OBJECT_ENDPOINT,
        verify_tls=os.environ.get("TRT_SITE_INTELLIGENCE_TEST_CA") or True,
        bucket=OBJECT_BUCKET,
        region="us-east-1",
        access_key_id=OBJECT_ACCESS,
        secret_access_key=OBJECT_SECRET,
        inspector=FileCommandMediaInspector(test_mode=True),
        max_media_bytes=5 * 1024 * 1024,
    )
    coordinator = MapCoordinator(
        repository=maps,
        document_lookup=lambda selected: documents if selected == project_id else {"stages": []},
        object_store=store,
        max_preview_dimension=1200,
        max_workers=1,
    )
    try:
        spatial.ensure_project_binding(
            project_id,
            {"project_id": project_id, "project_name": "Map contract", "roofing_type": "commercial"},
            actor,
        )
        request = MapLayerCreate(
            client_operation_id=uuid4(),
            source_relative_path=f"Plans/{plan_path.name}",
            source_page=1,
            site_name="Main roof",
        )
        queued = coordinator.enqueue(project_id, actor.user, request)
        replay = coordinator.enqueue(project_id, actor.user, request)
        assert replay["map_layer"]["map_layer_id"] == queued["map_layer"]["map_layer_id"]
        assert replay["idempotency"] == "duplicate_same_payload"
        job = _wait_for_job(maps, project_id, queued["job"]["job_id"])
        assert job["state"] == "complete", job
        preview = coordinator.get_layer(project_id, queued["map_layer"]["map_layer_id"])
        assert preview["state"] == "preview"
        assert preview["source_relative_path"] == f"Plans/{plan_path.name}"
        assert preview["source_sha256"]
        assert preview["raster_sha256"]
        assert preview["pixel_width"] == 1200
        with urlopen(preview["raster_access"]["url"], timeout=10, context=ssl.create_default_context(cafile=os.environ.get("TRT_SITE_INTELLIGENCE_TEST_CA"))) as response:
            assert response.read(8) == b"\x89PNG\r\n\x1a\n"

        calibration = CalibrationCreate(
            client_operation_id=uuid4(),
            method="normalized_only",
        )
        calibrated = maps.save_calibration(
            project_id,
            preview["map_layer_id"],
            actor.user,
            calibration,
        )
        assert calibrated["map_layer"]["registration"]["method"] == "normalized_only"
        assert maps.save_calibration(
            project_id,
            preview["map_layer_id"],
            actor.user,
            calibration,
        )["idempotency"] == "duplicate_same_payload"

        approval = MapLayerApprove(client_operation_id=uuid4(), note="Verified against source plan")
        approved = maps.approve_layer(project_id, preview["map_layer_id"], actor.user, approval)
        assert approved["map_layer"]["state"] == "approved"
        assert approved["map_layer"]["registration"]["accepted"] is True
        assert maps.approve_layer(
            project_id,
            preview["map_layer_id"],
            actor.user,
            approval,
        )["idempotency"] == "duplicate_same_payload"

        roof = maps.create_roof_section(
            project_id,
            actor.user,
            RoofSectionCreate(
                roof_section_id=uuid4(),
                client_operation_id=uuid4(),
                map_layer_id=preview["map_layer_id"],
                name="Roof A",
                normalized_boundary=[
                    {"x": 0.1, "y": 0.1},
                    {"x": 0.9, "y": 0.1},
                    {"x": 0.9, "y": 0.9},
                    {"x": 0.1, "y": 0.9},
                ],
            ),
        )["roof_section"]
        assert roof["normalized_boundary"]["type"] == "Polygon"

        component_request = ComponentCreate(
            component_id=uuid4(),
            client_operation_id=uuid4(),
            roof_section_id=roof["roof_section_id"],
            name="RTU-4",
            component_type="rtu",
            normalized_geometry={"type": "Point", "coordinates": [0.72, 0.31]},
        )
        component = maps.create_component(project_id, actor.user, component_request)
        assert component["component"]["name"] == "RTU-4"
        assert maps.create_component(
            project_id, actor.user, component_request
        )["idempotency"] == "duplicate_same_payload"

        context = maps.list_context(project_id)
        assert len(context["sites"]) == 1
        assert len(context["map_layers"]) == 1
        assert len(context["roof_sections"]) == 1
        assert len(context["components"]) == 1

        _write_plan(plan_path, "ROOF A / RTU-4 — REVISED")
        second = coordinator.enqueue(
            project_id,
            actor.user,
            request.model_copy(update={"client_operation_id": uuid4()}),
        )
        second_job = _wait_for_job(maps, project_id, second["job"]["job_id"])
        assert second_job["state"] == "complete", second_job
        assert second["map_layer"]["version"] == 2
        assert maps.get_layer(project_id, preview["map_layer_id"])["state"] == "changed"

        with pytest.raises(Exception):
            maps.get_layer(f"OTHER-{project_id}", preview["map_layer_id"])
    finally:
        coordinator.close()
        maps.close()
        spatial.close()
