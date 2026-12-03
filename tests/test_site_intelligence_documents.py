"""Standalone report discovery and explicit source-plan authority."""
from pathlib import Path

import fitz
import pytest

from app.projects import REPORT_STAGES
from app.site_intelligence.errors import SiteIntelligenceError
from app.site_intelligence.plans import resolve_project_plan_record


def _pdf(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with fitz.open() as document:
        document.new_page()
        document.save(path)
    return path


def test_report_destinations_remain_c2_c8_c9():
    assert REPORT_STAGES == (("C2", "C2 Documents & Scope"), ("C8", "C8 Installation"), ("C9", "C9 Closeout"))


def test_reports_are_listed_once_in_c2_c8_and_c9(project_registry):
    project = project_registry.create("Synthetic project", "", "tester")
    root = project_registry.project_root(project)
    expected = {code: _pdf(root / "Site Intelligence" / folder / f"{code}.pdf") for code, folder in REPORT_STAGES}
    _pdf(root / "Site Intelligence" / "orphan.pdf")
    payload = project_registry.documents(project["project_id"])
    all_files = [file for stage in payload["stages"] for group in stage["classes"] for file in group["files"]]
    assert len(all_files) == 3
    for stage in payload["stages"]:
        files = [file for group in stage["classes"] for file in group["files"]]
        assert [file["path"] for file in files] == [str(expected[stage["code"]])]
    for file in all_files:
        with pytest.raises(SiteIntelligenceError) as error:
            resolve_project_plan_record(payload, file["relative_path"])
        assert error.value.code == "not_found"


def test_only_explicitly_registered_plans_are_source_authority(project_registry):
    project = project_registry.create("Synthetic project", "", "tester")
    pid = project["project_id"]
    root = project_registry.project_root(project)
    _pdf(root / "Plans" / "selected.pdf")
    _pdf(root / "Plans" / "unselected.pdf")
    _pdf(root / "Site Intelligence" / "C8 Installation" / "inspection.pdf")
    project_registry.register_plan(pid, "Plans/selected.pdf", label="Selected roof", page=1, role="roof_plan", user="tester")
    payload = project_registry.documents(pid)
    assert resolve_project_plan_record(payload, "Plans/selected.pdf").name == "selected.pdf"
    for relative in ("Plans/unselected.pdf", "Site Intelligence/C8 Installation/inspection.pdf"):
        with pytest.raises(SiteIntelligenceError):
            resolve_project_plan_record(payload, relative)
