"""Bounded, project-authorized plan raster preview contracts."""

from __future__ import annotations

import hashlib
from io import BytesIO
from pathlib import Path

import fitz
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image

from app.site_intelligence import (
    Actor,
    MemorySiteIntelligenceRepository,
    SiteIntelligenceRuntime,
    create_router,
)


PROJECT_ID = "Tarrant-260813-182"
CAPABILITIES = frozenset({"site_intelligence.view"})


def _base(project_id: str = PROJECT_ID) -> str:
    return f"/api/batcher/projects/{project_id}/site-intelligence"


@pytest.fixture
def plan_harness(tmp_path: Path):
    project_root = tmp_path / "Commercial" / "Tarrant Site Walk Pilot"
    plans = project_root / "Plans"
    plans.mkdir(parents=True)

    pdf_path = plans / "Roof A Site Plan.pdf"
    document = fitz.open()
    first = document.new_page(width=1200, height=800)
    first.draw_rect(fitz.Rect(80, 80, 1120, 720), color=(0.1, 0.2, 0.3), width=6)
    first.insert_text((140, 160), "ROOF A / RTU-4", fontsize=38)
    second = document.new_page(width=800, height=1200)
    second.insert_text((100, 180), "ROOF B", fontsize=42)
    document.save(pdf_path)
    document.close()

    image_path = plans / "Drone Orthomosaic.png"
    Image.new("RGB", (1800, 900), (180, 190, 185)).save(image_path)

    outside_path = tmp_path / "outside.pdf"
    outside = fitz.open()
    outside.new_page(width=600, height=600)
    outside.save(outside_path)
    outside.close()

    projects = {
        PROJECT_ID: {
            "project_id": PROJECT_ID,
            "project_name": "Tarrant Site Walk Pilot",
            "roofing_type": "commercial",
        },
        "OTHER-COMMERCIAL": {
            "project_id": "OTHER-COMMERCIAL",
            "project_name": "Other Commercial",
            "roofing_type": "commercial",
        },
    }
    actor = Actor(user="Shane", role="super_admin", capabilities=CAPABILITIES)
    documents = {
        PROJECT_ID: {
            "project_id": PROJECT_ID,
            "stages": [{
                "code": "C1",
                "label": "Bid Intake",
                "classes": [{
                    "class": "provided",
                    "label": "Provided documentation",
                    "files": [
                        {"name": pdf_path.name, "path": str(pdf_path), "relative_path": f"Plans/{pdf_path.name}"},
                        {"name": image_path.name, "path": str(image_path), "relative_path": f"Plans/{image_path.name}"},
                    ],
                }],
            }],
        },
        "OTHER-COMMERCIAL": {
            "project_id": "OTHER-COMMERCIAL",
            "stages": [{
                "code": "C1",
                "classes": [{
                    "class": "provided",
                    "files": [{"name": outside_path.name, "path": str(outside_path), "relative_path": outside_path.name}],
                }],
            }],
        },
    }
    runtime = SiteIntelligenceRuntime(
        repository=MemorySiteIntelligenceRepository(test_mode=True),
        project_lookup=projects.get,
        actor_lookup=lambda _request: actor,
        authorize_project=lambda _project, _actor, _capability: True,
        document_lookup=lambda project_id: documents[project_id],
        plan_discovery_lookup=lambda project_id: {
            "candidate": {
                "path": documents[project_id]["stages"][0]["classes"][0]["files"][0]["path"],
                "relative_path": documents[project_id]["stages"][0]["classes"][0]["files"][0]["relative_path"],
                "name": documents[project_id]["stages"][0]["classes"][0]["files"][0]["name"],
                "page": 2,
                "authority": "project_milestones_ai_discovery",
                "requires_human_approval": True,
            },
            "candidates": [],
            "reason": "",
        },
        enabled=False,
    )
    app = FastAPI()
    app.include_router(create_router(runtime))
    return TestClient(app), pdf_path, image_path, outside_path


def test_disabled_runtime_still_allows_read_only_project_document_preview(plan_harness):
    client, pdf_path, _image_path, _outside_path = plan_harness
    response = client.get(
        f"{_base()}/plan-preview",
        params={"path": str(pdf_path), "page": 1, "max_dimension": 1600},
    )
    assert response.status_code == 200
    assert response.headers["content-type"] == "image/png"
    assert response.content.startswith(b"\x89PNG\r\n\x1a\n")
    assert response.headers["cache-control"] == "private, no-store"
    assert response.headers["x-trt-source-page"] == "1"
    assert response.headers["x-trt-source-page-count"] == "2"
    assert response.headers["x-trt-source-sha256"] == hashlib.sha256(pdf_path.read_bytes()).hexdigest()
    width = int(response.headers["x-trt-preview-width"])
    height = int(response.headers["x-trt-preview-height"])
    assert max(width, height) == 1600
    assert width == 1600 and height == 1067


def test_default_pdf_preview_is_a_true_300_dpi_raster(plan_harness):
    client, pdf_path, _image_path, _outside_path = plan_harness
    response = client.get(
        f"{_base()}/plan-preview",
        params={"path": str(pdf_path), "page": 1},
    )
    assert response.status_code == 200
    assert response.headers["x-trt-preview-dpi"] == "300"
    assert int(response.headers["x-trt-preview-width"]) == 5000
    assert int(response.headers["x-trt-preview-height"]) == 3334
    assert "300dpi" in response.headers["content-disposition"]
    with Image.open(BytesIO(response.content)) as rendered:
        assert rendered.size == (5000, 3334)
        density = rendered.info.get("dpi")
        assert density is not None
        assert density[0] == pytest.approx(300, abs=1)
        assert density[1] == pytest.approx(300, abs=1)


def test_disabled_runtime_still_allows_read_only_project_plan_discovery(plan_harness):
    client, pdf_path, _image_path, _outside_path = plan_harness
    response = client.get(f"{_base()}/plan-discovery")
    assert response.status_code == 200
    payload = response.json()
    assert payload["candidate"]["path"] == str(pdf_path)
    assert payload["candidate"]["page"] == 2
    assert payload["candidate"]["authority"] == "project_milestones_ai_discovery"
    assert payload["candidate"]["requires_human_approval"] is True


def test_requested_pdf_page_and_image_preview_are_bounded(plan_harness):
    client, pdf_path, image_path, _outside_path = plan_harness
    second = client.get(
        f"{_base()}/plan-preview",
        params={"path": str(pdf_path), "page": 2, "max_dimension": 1200},
    )
    assert second.status_code == 200
    assert second.headers["x-trt-source-page"] == "2"
    assert int(second.headers["x-trt-preview-height"]) == 1200

    image = client.get(
        f"{_base()}/plan-preview",
        params={"path": str(image_path), "page": 1, "max_dimension": 900},
    )
    assert image.status_code == 200
    assert int(image.headers["x-trt-preview-width"]) == 900
    assert int(image.headers["x-trt-preview-height"]) == 450


def test_300_dpi_mode_refuses_an_unverified_low_density_image(plan_harness):
    client, _pdf_path, image_path, _outside_path = plan_harness
    response = client.get(
        f"{_base()}/plan-preview",
        params={"path": str(image_path), "page": 1, "dpi": 300},
    )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "plan_image_dpi_unverified"


def test_preview_refuses_outside_cross_project_unlisted_and_bad_pages(plan_harness, tmp_path):
    client, pdf_path, _image_path, outside_path = plan_harness
    for path in (outside_path, tmp_path / "missing.pdf", Path("../../etc/passwd")):
        response = client.get(f"{_base()}/plan-preview", params={"path": str(path), "page": 1})
        assert response.status_code == 404
        assert response.json()["error"]["code"] == "not_found"

    cross_project = client.get(
        f"{_base('OTHER-COMMERCIAL')}/plan-preview",
        params={"path": str(pdf_path), "page": 1},
    )
    assert cross_project.status_code == 404

    out_of_range = client.get(
        f"{_base()}/plan-preview",
        params={"path": str(pdf_path), "page": 3},
    )
    assert out_of_range.status_code == 422
    assert out_of_range.json()["error"]["code"] == "plan_page_out_of_range"
    assert out_of_range.json()["error"]["context"] == {"requested_page": 3, "page_count": 2}


def test_source_bytes_and_metadata_are_unchanged_by_preview(plan_harness):
    client, pdf_path, _image_path, _outside_path = plan_harness
    before = (pdf_path.read_bytes(), pdf_path.stat().st_mtime_ns)
    assert client.get(
        f"{_base()}/plan-preview",
        params={"path": str(pdf_path), "page": 1},
    ).status_code == 200
    after = (pdf_path.read_bytes(), pdf_path.stat().st_mtime_ns)
    assert after == before
