"""Project Milestones authority for automatic Site Intelligence plan previews."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from app.site_intelligence.plan_discovery import discover_project_plan


def _documents(plan: Path, relative_path: str = "Plans/Drawings.pdf") -> dict:
    return {
        "located": True,
        "stages": [
            {
                "code": "C1",
                "label": "Bid Intake",
                "classes": [
                    {
                        "class": "provided",
                        "label": "Provided documentation",
                        "files": [
                            {
                                "name": plan.name,
                                "path": str(plan),
                                "relative_path": relative_path,
                            }
                        ],
                    }
                ],
            }
        ],
    }


def _write_prompt00(
    project_root: Path,
    *,
    run: str,
    workspace: str,
    canonical_page: int,
    source_page: int,
    source_relative_path: str,
    sheet: str = "A-111",
    valid_hash: bool = True,
    reference_prefix: str = "SRC-P",
) -> None:
    output = (
        project_root
        / "TRT Work Files"
        / "Runs"
        / run
        / "codex_workspaces"
        / workspace
        / "OUTPUT"
    )
    output.mkdir(parents=True)
    handoff = {
        "schema_version": "COMMERCIAL-V4-STAGE00-SUBSET-1.0",
        "stage": "00",
        "run_id": workspace,
        "views": {"overall_roof": f"{reference_prefix}{canonical_page:04d}/{sheet}"},
    }
    handoff_bytes = json.dumps(handoff, sort_keys=True).encode()
    (output / "P00_handoff.json").write_bytes(handoff_bytes)
    status = {
        "stage": "00",
        "status": "PASS_WITH_VERIFY",
        "ready_for_prompt_01": True,
        "run_id": workspace,
        "handoff_file": "P00_handoff.json",
        "handoff_sha256": (
            hashlib.sha256(handoff_bytes).hexdigest() if valid_hash else "0" * 64
        ),
        "created_at": "2026-08-13T16:45:00-05:00",
    }
    (output / "P00_status.json").write_text(json.dumps(status), encoding="utf-8")
    page_map = {
        "pages": [
            {
                "canonical_page_number": canonical_page,
                "source_page_number": source_page,
                "source_relative_path": source_relative_path,
            }
        ]
    }
    (output.parent / "source_pdf_page_map.json").write_text(
        json.dumps(page_map), encoding="utf-8"
    )


def _write_legacy_prompt00(
    workspace: Path,
    *,
    source_name: str,
    source_page: int,
    sheet: str,
    view_id: str = "VIEW-0013",
) -> None:
    output = workspace / "OUTPUT"
    output.mkdir(parents=True)
    handoff = {
        # Fleet-era handoffs did not repeat stage=00; the signed status is the
        # stage authority.
        "run_id": workspace.name,
        "views": [
            {
                "view_id": view_id,
                "view_type": "FULL_OVERALL_ROOF_PLAN",
                "source_file": source_name,
                "page_index": source_page - 1,
                "sheet_number": sheet,
                "sheet_title": "ROOF PLAN",
                "coverage_status": "COMPLETE",
            }
        ],
        "coverage_packages": [
            {
                "Coverage Package ID": "PKG-ROOF-MAIN",
                "Coverage Status": "COMPLETE",
                "Primary Overall View(s)": f"{view_id} {sheet}",
            }
        ],
    }
    handoff_bytes = json.dumps(handoff, sort_keys=True).encode()
    (output / "P00_handoff.json").write_bytes(handoff_bytes)
    (output / "P00_status.json").write_text(
        json.dumps(
            {
                "stage": "00",
                "status": "PASS_WITH_VERIFY",
                "ready_for_prompt_01": True,
                "run_id": workspace.name,
                "handoff_file": "P00_handoff.json",
                "handoff_sha256": hashlib.sha256(handoff_bytes).hexdigest(),
            }
        ),
        encoding="utf-8",
    )
    (workspace / "source_pdf_page_map.json").write_text(
        json.dumps(
            {
                "pages": [
                    {
                        "canonical_page_index": source_page - 1,
                        "canonical_page_number": source_page,
                        "source_page_index": source_page - 1,
                        "source_page_number": source_page,
                        "source_relative_path": source_name,
                    }
                ]
            }
        ),
        encoding="utf-8",
    )


def test_prompt00_exact_page_is_selected_from_authorized_project_milestones(tmp_path: Path):
    project_root = tmp_path / "Parker Hannifin"
    plan = project_root / "Plans" / "Drawings.pdf"
    plan.parent.mkdir(parents=True)
    plan.write_bytes(b"customer plan bytes stay unchanged")
    before = (plan.read_bytes(), plan.stat().st_mtime_ns)
    _write_prompt00(
        project_root,
        run="TRT_BATCH_20260813_160347",
        workspace="Parker_20260813_210351",
        canonical_page=9,
        source_page=9,
        source_relative_path="Plans/Drawings.pdf",
    )

    result = discover_project_plan(
        project_root=project_root,
        documents=_documents(plan),
        commercial={"plan_sets": []},
    )

    assert result["reason"] == ""
    assert result["candidate"] == {
        "path": str(plan),
        "name": "Drawings.pdf",
        "relative_path": "Plans/Drawings.pdf",
        "stage_code": "C1",
        "stage_label": "Bid Intake",
        "document_class": "provided",
        "document_label": "Provided documentation",
        "page": 9,
        "sheet_label": "A-111",
        "authority": "project_milestones_ai_discovery",
        "authority_label": "Project Milestones · AI Discovery",
        "confidence": "exact_prompt00_page",
        "run_id": "Parker_20260813_210351",
        "requires_human_approval": True,
        "discovered_at": "2026-08-13T16:45:00-05:00",
    }
    assert (plan.read_bytes(), plan.stat().st_mtime_ns) == before


def test_hash_manifested_prompt00_frame_is_preferred_for_bounded_field_preview(tmp_path: Path):
    project_root = tmp_path / "Large Commercial Project"
    plan = project_root / "Drawings.pdf"
    plan.parent.mkdir(parents=True)
    plan.write_bytes(b"large source represented by small fixture bytes")
    run = "TRT_BATCH_20260813_160347"
    workspace_name = "Large_Project_20260813_210351"
    _write_prompt00(
        project_root,
        run=run,
        workspace=workspace_name,
        canonical_page=9,
        source_page=9,
        source_relative_path="Drawings.pdf",
    )
    workspace = (
        project_root / "TRT Work Files" / "Runs" / run / "codex_workspaces" / workspace_name
    )
    frame_dir = workspace / "canonical_frames"
    frame_dir.mkdir()
    frame = frame_dir / "page_0009_150dpi.png"
    frame_bytes = b"verified canonical frame"
    frame.write_bytes(frame_bytes)
    (frame_dir / "manifest.json").write_text(
        json.dumps(
            {
                "frames": [
                    {
                        "file": frame.name,
                        "page_number": 9,
                        "source_page_number": 9,
                        "source_relative_path": "Drawings.pdf",
                        "sha256": hashlib.sha256(frame_bytes).hexdigest(),
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    documents = _documents(plan, "Drawings.pdf")
    documents["stages"].append(
        {
            "code": "C3",
            "label": "Takeoff & Pricing",
            "classes": [
                {
                    "class": "takeoff",
                    "label": "Takeoff measurements & quantities",
                    "files": [
                        {
                            "name": frame.name,
                            "path": str(frame),
                            "relative_path": frame.relative_to(project_root).as_posix(),
                        }
                    ],
                }
            ],
        }
    )

    result = discover_project_plan(
        project_root=project_root,
        documents=documents,
        commercial={},
    )
    candidate = result["candidate"]
    assert candidate["path"] == str(frame)
    assert candidate["page"] == 1
    assert candidate["display_name"] == "Drawings.pdf"
    assert candidate["confidence"] == "verified_prompt00_canonical_frame"
    assert candidate["expected_source_sha256"] == hashlib.sha256(frame_bytes).hexdigest()
    assert candidate["source_document_relative_path"] == "Drawings.pdf"
    assert candidate["source_document_page"] == 9


def test_current_prompt00_src_plan_reference_maps_to_the_exact_source_page(
    tmp_path: Path,
):
    project_root = tmp_path / "Mustang"
    plan = project_root / "Build Plans.pdf"
    plan.parent.mkdir(parents=True)
    plan.write_bytes(b"plans")
    _write_prompt00(
        project_root,
        run="TRT_BATCH_MUSTANG",
        workspace="MUSTANG_OK_20260817",
        canonical_page=19,
        source_page=19,
        source_relative_path=plan.name,
        sheet="A4",
        reference_prefix="SRC-PLAN-P",
    )

    result = discover_project_plan(
        project_root=project_root,
        documents=_documents(plan, plan.name),
        commercial={},
    )

    assert result["candidate"]["page"] == 19
    assert result["candidate"]["sheet_label"] == "A4"
    assert result["candidate"]["authority"] == "project_milestones_ai_discovery"


def test_legacy_prompt00_workspace_recovers_exact_project_milestone_page(
    tmp_path: Path,
):
    project_root = tmp_path / "DNB" / "Crunch Fitness"
    plan = project_root / "01 Crunch Building Plans.pdf"
    plan.parent.mkdir(parents=True)
    plan.write_bytes(b"current project milestone plan")
    legacy_workspace = tmp_path / "Legacy Runs" / "Crunch_20260814"
    _write_legacy_prompt00(
        legacy_workspace,
        source_name=plan.name,
        source_page=13,
        sheet="A-2.0",
    )

    result = discover_project_plan(
        project_root=project_root,
        documents=_documents(plan, plan.name),
        commercial={},
        evidence_roots=[legacy_workspace],
    )

    candidate = result["candidate"]
    assert candidate["authority"] == "project_milestones_ai_discovery"
    assert candidate["confidence"] == "verified_prompt00_view_page"
    assert candidate["path"] == str(plan)
    assert candidate["page"] == 13
    assert candidate["sheet_label"] == "A-2.0"
    assert candidate["requires_human_approval"] is True


def test_legacy_prompt00_view_must_match_the_exact_page_map(tmp_path: Path):
    project_root = tmp_path / "DNB" / "Crunch Fitness"
    plan = project_root / "01 Crunch Building Plans.pdf"
    plan.parent.mkdir(parents=True)
    plan.write_bytes(b"plan")
    legacy_workspace = tmp_path / "Legacy Runs" / "Crunch_20260814"
    _write_legacy_prompt00(
        legacy_workspace,
        source_name=plan.name,
        source_page=13,
        sheet="A-2.0",
    )
    page_map = json.loads((legacy_workspace / "source_pdf_page_map.json").read_text())
    page_map["pages"][0]["source_page_number"] = 14
    (legacy_workspace / "source_pdf_page_map.json").write_text(json.dumps(page_map))

    result = discover_project_plan(
        project_root=project_root,
        documents=_documents(plan, plan.name),
        commercial={},
        evidence_roots=[legacy_workspace],
    )

    assert result["candidate"] is None
    assert result["reason"] == "no_exact_roof_or_site_plan_page_discovered"


def test_non_object_prompt00_handoff_is_rejected_without_crashing(tmp_path: Path):
    project_root = tmp_path / "Commercial Project"
    plan = project_root / "Drawings.pdf"
    workspace = project_root / "TRT Work Files" / "Runs" / "RUN" / "codex_workspaces" / "WS"
    output = workspace / "OUTPUT"
    output.mkdir(parents=True)
    plan.write_bytes(b"plan")
    handoff_bytes = json.dumps(["not", "an", "object"]).encode()
    (output / "P00_handoff.json").write_bytes(handoff_bytes)
    (output / "P00_status.json").write_text(
        json.dumps(
            {
                "stage": "00",
                "status": "PASS_WITH_VERIFY",
                "ready_for_prompt_01": True,
                "handoff_file": "P00_handoff.json",
                "handoff_sha256": hashlib.sha256(handoff_bytes).hexdigest(),
            }
        ),
        encoding="utf-8",
    )
    (workspace / "source_pdf_page_map.json").write_text(
        json.dumps({"pages": []}), encoding="utf-8"
    )

    result = discover_project_plan(
        project_root=project_root,
        documents=_documents(plan, plan.name),
        commercial={},
    )

    assert result["candidate"] is None
    assert result["reason"] == "no_exact_roof_or_site_plan_page_discovered"


def test_unsigned_prompt00_handoff_is_not_plan_authority(tmp_path: Path):
    project_root = tmp_path / "Unsigned Project"
    plan = project_root / "Drawings.pdf"
    plan.parent.mkdir(parents=True)
    plan.write_bytes(b"plan")
    _write_prompt00(
        project_root,
        run="RUN",
        workspace="WS",
        canonical_page=4,
        source_page=4,
        source_relative_path=plan.name,
    )
    status_path = (
        project_root / "TRT Work Files" / "Runs" / "RUN"
        / "codex_workspaces" / "WS" / "OUTPUT" / "P00_status.json"
    )
    status = json.loads(status_path.read_text())
    status.pop("handoff_sha256")
    status_path.write_text(json.dumps(status), encoding="utf-8")

    result = discover_project_plan(
        project_root=project_root,
        documents=_documents(plan, plan.name),
        commercial={},
    )

    assert result["candidate"] is None
    assert result["reason"] == "no_exact_roof_or_site_plan_page_discovered"


def test_current_list_view_rejects_a_page_map_that_disagrees_with_signed_page(
    tmp_path: Path,
):
    project_root = tmp_path / "Current Project"
    plan = project_root / "Plans.pdf"
    plan.parent.mkdir(parents=True)
    plan.write_bytes(b"plan")
    _write_prompt00(
        project_root,
        run="RUN",
        workspace="WS",
        canonical_page=19,
        source_page=20,
        source_relative_path=plan.name,
        sheet="A4",
        reference_prefix="SRC-PLAN-P",
    )
    workspace = (
        project_root / "TRT Work Files" / "Runs" / "RUN" / "codex_workspaces" / "WS"
    )
    handoff_path = workspace / "OUTPUT" / "P00_handoff.json"
    handoff = json.loads(handoff_path.read_text())
    handoff["views"] = [
        {
            "view_id": "SRC-PLAN-P0019",
            "page_index": 18,
            "sheet": "A4",
            "title": "ROOF PLAN",
            "view_type": "FULL_OVERALL_ROOF_PLAN",
        }
    ]
    handoff["coverage_packages"] = [
        {
            "Coverage Status": "COMPLETE",
            "Primary Overall View(s)": "SRC-PLAN-P0019/A4",
        }
    ]
    handoff_bytes = json.dumps(handoff, sort_keys=True).encode()
    handoff_path.write_bytes(handoff_bytes)
    status_path = workspace / "OUTPUT" / "P00_status.json"
    status = json.loads(status_path.read_text())
    status["handoff_sha256"] = hashlib.sha256(handoff_bytes).hexdigest()
    status_path.write_text(json.dumps(status), encoding="utf-8")
    page_map_path = workspace / "source_pdf_page_map.json"
    page_map = json.loads(page_map_path.read_text())
    page_map["pages"][0]["source_page_index"] = 19
    page_map_path.write_text(json.dumps(page_map), encoding="utf-8")

    result = discover_project_plan(
        project_root=project_root,
        documents=_documents(plan, plan.name),
        commercial={},
    )

    assert result["candidate"] is None
    assert result["reason"] == "no_exact_roof_or_site_plan_page_discovered"


def test_unverified_prompt00_artifact_is_rejected_then_register_is_used(tmp_path: Path):
    project_root = tmp_path / "Commercial Project"
    plan = project_root / "Drawings.pdf"
    project_root.mkdir()
    plan.write_bytes(b"plan")
    _write_prompt00(
        project_root,
        run="BAD-RUN",
        workspace="BAD-WORKSPACE",
        canonical_page=4,
        source_page=4,
        source_relative_path="Drawings.pdf",
        valid_hash=False,
    )
    result = discover_project_plan(
        project_root=project_root,
        documents=_documents(plan, "Drawings.pdf"),
        commercial={
            "plan_sets": [
                {
                    "sheet_no": "A2.01",
                    "title": "OVERALL ROOF PLAN",
                    "source_path": str(plan),
                    "source_name": plan.name,
                    "source_page": 7,
                }
            ]
        },
    )
    candidate = result["candidate"]
    assert candidate["authority"] == "project_milestones_register"
    assert candidate["page"] == 7
    assert candidate["sheet_label"] == "A2.01"
    assert candidate["requires_human_approval"] is True


def test_fresh_folder_discovery_is_last_fallback_and_requires_an_exact_page(tmp_path: Path):
    project_root = tmp_path / "Commercial Project"
    plan = project_root / "Bid Set.pdf"
    project_root.mkdir()
    plan.write_bytes(b"plan")
    calls = []

    def classifier(payload: dict) -> dict:
        calls.append(payload)
        return {
            "plan_sets": [
                {
                    "sheet_no": "A1.10",
                    "title": "ROOF PLAN",
                    "source_path": str(plan),
                    "source_name": plan.name,
                    "source_page": 12,
                },
                {
                    "sheet_no": "A1.11",
                    "title": "ROOF DETAILS",
                    "source_path": str(plan),
                    "source_name": plan.name,
                },
            ]
        }

    result = discover_project_plan(
        project_root=project_root,
        documents=_documents(plan, "Bid Set.pdf"),
        commercial={},
        fallback_classifier=classifier,
    )
    assert len(calls) == 1
    candidate = result["candidate"]
    assert candidate["authority"] == "project_folder_discovery"
    assert candidate["page"] == 12
    assert candidate["confidence"] == "content_classified_sheet_page"


def test_no_arbitrary_page_or_ambiguous_filename_is_selected(tmp_path: Path):
    left = tmp_path / "Left" / "Plans.pdf"
    right = tmp_path / "Right" / "Plans.pdf"
    left.parent.mkdir()
    right.parent.mkdir()
    left.write_bytes(b"left")
    right.write_bytes(b"right")
    documents = _documents(left, "Left/Plans.pdf")
    documents["stages"][0]["classes"][0]["files"].append(
        {"name": right.name, "path": str(right), "relative_path": "Right/Plans.pdf"}
    )
    result = discover_project_plan(
        project_root=tmp_path,
        documents=documents,
        commercial={
            "plan_sets": [
                {
                    "sheet_no": "A1.10",
                    "title": "ROOF PLAN",
                    "source_name": "Plans.pdf",
                    "source_page": 3,
                },
                {
                    "sheet_no": "A1.11",
                    "title": "SITE PLAN",
                    "source_path": str(left),
                    # An exact document without an exact page is still unsafe.
                },
            ]
        },
    )
    assert result["candidate"] is None
    assert result["reason"] == "no_exact_roof_or_site_plan_page_discovered"
