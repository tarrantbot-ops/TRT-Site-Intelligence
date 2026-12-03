"""Validated Site Intelligence PDFs publish into one existing milestone."""

from __future__ import annotations

import hashlib
import io
from pathlib import Path
from unittest.mock import Mock
from PIL import Image

import fitz
import pytest

from app.site_intelligence.reports import (
    REPORT_DESTINATIONS,
    ReportValidationError,
    freeze_snapshot,
    publish_report,
    render_report,
    validate_report,
    _PlanMap,
)


def test_report_pin_uses_fitted_image_bounds_and_does_not_invent_north():
    image = io.BytesIO()
    Image.new('RGB', (100, 200), 'white').save(image, format='PNG')
    plan = _PlanMap([{'current_site_position': {'normalized_x': .25, 'normalized_y': .75}}], image.getvalue())
    plan.canv = Mock()
    plan.draw()
    # A portrait page is letterboxed inside the map; the pin must use the page.
    x, y, radius = plan.canv.circle.call_args.args
    assert x == pytest.approx(203.875)
    assert y == pytest.approx(80.25)
    assert radius == 10
    assert not plan.canv.drawString.called


def test_missing_plan_position_does_not_become_a_zero_coordinate():
    plan = _PlanMap([{'current_site_position': {}}], None)
    plan.canv = Mock()
    plan.draw()
    assert not plan.canv.circle.called


def _fixture(*, status: str = "observed") -> tuple[dict, dict, list[dict], dict]:
    project = {
        "project_id": "Tarrant-260813-182",
        "project_name": "Tarrant Site Walk Pilot",
        "customer": "TRT Controlled Pilot",
        "address": "Fort Worth, TX",
    }
    walk = {
        "walk_id": "walk_017",
        "inspector": "Shane",
        "device_started_at": "2026-08-13T10:42:17-05:00",
        "device_ended_at": "2026-08-13T11:03:17-05:00",
        "track_point_count": 47,
        "gaps": [],
    }
    observations = [{
        "observation_id": "obs_0047",
        "display_code": "OBS-0047",
        "inspector": "Shane",
        "captured_at": "2026-08-13T10:42:17-05:00",
        "title": "Open TPO Seam",
        "category": "repair",
        "severity": "high",
        "status": status,
        "spoken_note": (
            "There is an open TPO seam about eighteen inches long immediately west "
            "of RTU four. Membrane is pulling apart and moisture may be getting underneath."
        ),
        "raw_position": {
            "latitude": 32.75511,
            "longitude": -97.33082,
            "gps_accuracy_meters": 2.8,
            "heading_degrees": 271,
        },
        "current_site_position": {
            "map_layer_id": "roof_aerial_2026",
            "roof_section_id": "roof_a",
            "normalized_x": 0.643,
            "normalized_y": 0.287,
            "placement_method": "manual",
        },
        "pin_revisions": [
            {"revision_number": 1, "reason": "Initial placement"},
            {"revision_number": 2, "reason": "Dragged five feet west"},
        ],
        "evidence": [
            {"type": "photo", "name": "photo_0047.jpg", "sha256": "a" * 64},
            {"type": "video", "name": "video_0047.mp4", "sha256": "b" * 64},
        ],
        "verified_finding": {
            "title": "Open Seam — High Priority",
            "condition": '18" seam separation',
            "risk": "Water intrusion",
            "recommended_action": "Probe seam and repair/weld affected section.",
            "description": (
                "Open TPO seam immediately west of RTU-4. Moisture may be getting "
                "underneath; the uncertainty in the field statement is retained."
            ),
            "verified_by": "Shane",
            "verified_at": "2026-08-13T11:02:00-05:00",
        },
        "events": [
            {"type": "inspection_captured", "at": "2026-08-13T10:42:17-05:00"},
        ],
    }]
    plan = {
        "name": "Roof A Site Plan.pdf",
        "relative_path": "Plans/Roof A Site Plan.pdf",
        "page": 1,
        "source_sha256": "c" * 64,
        "path": "/must/not/appear/in/report.pdf",
        "signed_url": "https://must-not-appear.example/signed",
    }
    return project, walk, observations, plan


def _snapshot(report_type="site_inspection", status="observed") -> dict:
    project, walk, observations, plan = _fixture(status=status)
    return freeze_snapshot(
        report_id="report_0047",
        report_type=report_type,
        project=project,
        walk=walk,
        observations=observations,
        requested_by="Shane",
        source_plan=plan,
    )


def test_report_type_destinations_are_fixed():
    assert REPORT_DESTINATIONS == {
        "site_assessment": ("C2 Documents & Scope", "C2", "Assessment"),
        "site_inspection": ("C8 Installation", "C8", "Inspection"),
        "repair_closeout": ("C9 Closeout", "C9", "Repair_Closeout"),
    }


def test_rendered_pdf_contains_verified_finding_map_and_provenance():
    snapshot = _snapshot()
    assert "path" not in snapshot["source_plan"]
    assert "signed_url" not in snapshot["source_plan"]
    pdf = render_report(snapshot)
    receipt = validate_report(pdf, snapshot)
    assert receipt["page_count"] >= 4
    assert receipt["sha256"] == hashlib.sha256(pdf).hexdigest()

    document = fitz.open(stream=pdf, filetype="pdf")
    text = "\n".join(page.get_text() for page in document)
    document.close()
    for required in (
        "Tarrant-260813-182",
        "OBS-0047",
        "Open Seam",
        "Water intrusion",
        "Frozen snapshot",
    ):
        assert required in text
    assert "/must/not/appear" not in text
    assert "must-not-appear.example" not in text


def test_atomic_publish_reads_back_once_from_c8(project_registry):
    project, _walk, _observations, _plan = _fixture()
    record = project_registry.create(project["project_name"], project["address"], "tester", project_id=project["project_id"])
    root = project_registry.project_root(record)

    source_document = fitz.open()
    source_page = source_document.new_page(width=900, height=560)
    source_page.draw_rect(fitz.Rect(30, 30, 870, 530), color=(0.1, 0.4, 0.5), fill=(0.92, 0.94, 0.90))
    source_page.insert_text((80, 100), "ROOF A / RTU-4", fontsize=28)
    source_bytes = source_document.tobytes()
    source_document.close()
    project_data, walk, observations, plan = _fixture()
    plan["source_sha256"] = hashlib.sha256(source_bytes).hexdigest()
    snapshot = freeze_snapshot(
        report_id="report_0047",
        report_type="site_inspection",
        project=project_data,
        walk=walk,
        observations=observations,
        requested_by="Shane",
        source_plan=plan,
    )

    receipt = publish_report(
        snapshot=snapshot,
        project_root=root,
        invalidate_documents=lambda _: None,
        read_documents=project_registry.documents,
        source_plan_bytes=source_bytes,
    )

    target = root / receipt["relative_path"]
    assert target.is_file()
    assert receipt["milestone"] == "C8"
    assert target.parent.name == "C8 Installation"
    assert receipt["sha256"] == hashlib.sha256(target.read_bytes()).hexdigest()
    assert receipt["bytes"] == target.stat().st_size
    assert receipt["plan_preview_sha256"]
    assert not list((root / "Site Intelligence").rglob("*.partial"))
    assert not list((root / "Site Intelligence").rglob("validated_report.pdf"))

    listing = project_registry.documents(project["project_id"])
    matches = [
        file
        for stage in listing["stages"]
        if stage["code"] == "C8"
        for group in stage["classes"]
        for file in group["files"]
        if file["name"] == receipt["filename"]
    ]
    assert len(matches) == 1
    assert matches[0]["path"] == str(target)

    rendered = fitz.open(target)
    assert rendered[1].get_images(full=True), "map page must embed the selected project plan"
    rendered.close()


def test_source_plan_drift_fails_before_final_publish(project_registry):
    project, _walk, _observations, _plan = _fixture()
    record = project_registry.create(project["project_name"], project["address"], "tester", project_id=project["project_id"])
    root = project_registry.project_root(record)

    with pytest.raises(ReportValidationError, match="changed after"):
        publish_report(
            snapshot=_snapshot(),
            project_root=root,
            invalidate_documents=lambda _: None,
            read_documents=project_registry.documents,
            source_plan_bytes=b"not the frozen source",
        )
    assert not list((root / "Site Intelligence").rglob("*.pdf"))


def test_unverified_or_incomplete_closeout_never_publishes(tmp_path):
    project, walk, observations, plan = _fixture()
    observations[0].pop("verified_finding")
    with pytest.raises(ReportValidationError, match="human-verified"):
        freeze_snapshot(
            report_id="unverified",
            report_type="site_inspection",
            project=project,
            walk=walk,
            observations=observations,
            requested_by="Shane",
            source_plan=plan,
        )
    assert not (tmp_path / "Site Intelligence").exists()

    with pytest.raises(ReportValidationError, match="QA passed"):
        _snapshot(report_type="repair_closeout", status="repair_in_progress")

    assert _snapshot(report_type="repair_closeout", status="qa_passed")["observations"][0][
        "status"
    ] == "qa_passed"
