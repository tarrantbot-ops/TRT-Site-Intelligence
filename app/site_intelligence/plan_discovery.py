"""Read-only Commercial plan selection from Project Milestones evidence.

Site Intelligence must not ask a field user to rediscover a construction plan
that the project already owns.  This module reconciles three existing sources,
in authority order:

1. Prompt 00's exact overall-roof source page from a completed project run;
2. the Commercial ``plan_sets`` register already shown in Project Milestones;
3. a fresh, read-only project-document classifier supplied by Mission Control.

Every returned candidate is joined back to an exact Project Documents record.
The result is only a preview recommendation: it never writes a register,
registers a Site Intelligence layer, or claims human approval.
"""

from __future__ import annotations

from datetime import datetime
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
from typing import Any, Callable, Iterable


PLAN_SUFFIXES = frozenset({".pdf", ".png", ".jpg", ".jpeg", ".webp"})
_PLAN_TITLE = re.compile(r"\b(overall\s+roof|roof\s+plan|site\s+plan|roof|site|aerial|layout)\b", re.I)
_SOURCE_VIEW = re.compile(
    r"\bSRC(?:-PLAN)?-P(\d{1,6})\b(?:\s*/\s*([A-Z0-9_.-]+))?", re.I
)
_USABLE_P00 = frozenset({"PASS", "PASS_WITH_VERIFY", "COMPLETE", "COMPLETE_WITH_ISSUES", "READY"})


def _documents_payload(documents: dict[str, Any]) -> dict[str, Any]:
    nested = documents.get("documents")
    return nested if isinstance(nested, dict) else documents


def project_plan_records(documents: dict[str, Any]) -> list[dict[str, Any]]:
    """Flatten authorized Project Milestones plan/image records with context."""

    payload = _documents_payload(documents)
    rows: list[dict[str, Any]] = []
    if not isinstance(payload, dict):
        return rows
    for stage in payload.get("stages", []):
        if not isinstance(stage, dict):
            continue
        for group in stage.get("classes", []):
            if not isinstance(group, dict):
                continue
            document_class = str(group.get("class") or "")
            if document_class.startswith("site_intelligence_"):
                continue
            for record in group.get("files", []):
                if not isinstance(record, dict):
                    continue
                path_text = str(record.get("path") or "").strip()
                relative_text = str(record.get("relative_path") or "").strip()
                relative = PurePosixPath(relative_text)
                if (
                    not path_text
                    or not relative_text
                    or relative.is_absolute()
                    or ".." in relative.parts
                    or Path(path_text).suffix.lower() not in PLAN_SUFFIXES
                ):
                    continue
                rows.append(
                    {
                        **record,
                        "path": path_text,
                        "relative_path": relative.as_posix(),
                        "stage_code": stage.get("code"),
                        "stage_label": stage.get("label"),
                        "document_class": document_class,
                        "document_label": group.get("label"),
                    }
                )
    return rows


def _normalized_relative(value: Any) -> str:
    text = str(value or "").strip().replace("\\", "/")
    path = PurePosixPath(text)
    if not text or path.is_absolute() or ".." in path.parts:
        return ""
    return path.as_posix().casefold()


def _record_for_source(
    records: list[dict[str, Any]],
    *,
    relative_path: Any = None,
    source_path: Any = None,
    source_name: Any = None,
) -> dict[str, Any] | None:
    """Return one unambiguous authorized record; never choose by convenience."""

    wanted_relative = _normalized_relative(relative_path)
    if wanted_relative:
        exact = [
            row for row in records
            if _normalized_relative(row.get("relative_path")) == wanted_relative
        ]
        if len(exact) == 1:
            return exact[0]
        if len(exact) > 1:
            exact_paths = {str(row.get("path") or "") for row in exact}
            if len(exact_paths) == 1:
                return exact[0]
            return None

        # Older source packages sometimes preserve only the path below a
        # supplied folder.  A suffix match is safe only when it is unique.
        suffix = [
            row for row in records
            if _normalized_relative(row.get("relative_path")).endswith(f"/{wanted_relative}")
        ]
        if len(suffix) == 1:
            return suffix[0]

    wanted_path = str(source_path or "").strip()
    if wanted_path:
        exact_path = [row for row in records if str(row.get("path") or "") == wanted_path]
        if len(exact_path) == 1:
            return exact_path[0]

    wanted_name = str(source_name or "").strip().casefold()
    if wanted_name:
        named = [row for row in records if str(row.get("name") or "").casefold() == wanted_name]
        if len(named) == 1:
            return named[0]
    return None


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def _contained(path: Path, root: Path) -> bool:
    try:
        return path.resolve(strict=True).is_relative_to(root.resolve(strict=True))
    except (OSError, RuntimeError, ValueError):
        return False


def _status_timestamp(status: dict[str, Any], path: Path) -> float:
    for key in ("created_at", "updated_at"):
        text = str(status.get(key) or "").strip()
        if not text:
            continue
        try:
            return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
        except ValueError:
            pass
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def _p00_status_paths(project_root: Path) -> Iterable[Path]:
    direct = project_root / "OUTPUT" / "P00_status.json"
    if direct.is_file():
        yield direct
    roots = [project_root / "TRT Work Files" / "Runs"]
    if project_root.name == "TRT Work Files":
        roots.insert(0, project_root / "Runs")
    seen: set[str] = set()
    for runs_root in roots:
        try:
            statuses = runs_root.glob("*/codex_workspaces/*/OUTPUT/P00_status.json")
            for status in statuses:
                identity = str(status)
                if identity in seen:
                    continue
                seen.add(identity)
                yield status
        except (OSError, PermissionError):
            continue


def _overall_view_refs(handoff: dict[str, Any]) -> list[str]:
    refs: list[str] = []
    views = handoff.get("views")
    if isinstance(views, dict) and views.get("overall_roof"):
        refs.append(str(views["overall_roof"]))
    packages = handoff.get("coverage_packages")
    if isinstance(packages, list):
        for package in packages:
            if not isinstance(package, dict):
                continue
            coverage_status = str(
                package.get("Coverage Status") or package.get("coverage_status") or ""
            ).upper()
            if "EXCLUDED" in coverage_status or "BLOCK" in coverage_status:
                continue
            value = package.get("Primary Overall View(s)") or package.get("primary_overall_views")
            if value:
                refs.append(str(value))
    return list(dict.fromkeys(refs))


def _legacy_overall_views(handoff: dict[str, Any]) -> list[dict[str, Any]]:
    """Return old Prompt 00 view rows in coverage-package authority order.

    The fleet-era Prompt 00 schema represented views as rows such as
    ``VIEW-0013`` plus a zero-based source page.  Its coverage packages then
    named those view IDs.  Newer Prompt 00 emits ``SRC-P####`` references.
    Both are exact discovery evidence; neither licenses choosing a convenient
    PDF page.
    """

    raw_views = handoff.get("views")
    if not isinstance(raw_views, list):
        return []
    views = [row for row in raw_views if isinstance(row, dict)]
    by_id: dict[str, dict[str, Any]] = {}
    for row in views:
        view_id = str(row.get("view_id") or row.get("Source ID") or "").strip()
        if view_id:
            by_id[view_id] = row

    ordered_ids: list[str] = []
    packages = handoff.get("coverage_packages")
    if isinstance(packages, list):
        for package in packages:
            values: list[str] = []
            if isinstance(package, dict):
                status = str(
                    package.get("Coverage Status") or package.get("coverage_status") or ""
                ).upper()
                if any(word in status for word in ("EXCLUDED", "BLOCK", "NOT_APPLICABLE")):
                    continue
                primary = package.get("Primary Overall View(s)") or package.get(
                    "primary_overall_views"
                )
                if primary:
                    values.append(str(primary))
            elif isinstance(package, list):
                joined = " ".join(str(value) for value in package if value is not None)
                upper = joined.upper()
                if "COMPLETE" not in upper or any(
                    word in upper for word in ("EXCLUDED", "BLOCKED", "NOT_APPLICABLE")
                ):
                    continue
                values.append(joined)
            for value in values:
                tokens = set(re.findall(r"[A-Za-z0-9_-]+", value))
                for view_id in by_id:
                    if view_id in tokens and view_id not in ordered_ids:
                        ordered_ids.append(view_id)

    def rank(row: dict[str, Any]) -> tuple[int, int, str]:
        view_type = str(row.get("view_type") or row.get("View Type") or "").upper()
        title = str(row.get("sheet_title") or row.get("Title") or "")
        status = str(row.get("coverage_status") or row.get("Status") or "").upper()
        if "FULL_OVERALL_ROOF_PLAN" in view_type:
            kind = 0
        elif "OVERALL_ROOF" in view_type:
            kind = 1
        elif "ARCHITECTURAL_ROOF_PLAN" in view_type:
            kind = 2
        elif "ROOF_PLAN" in view_type and _PLAN_TITLE.search(title):
            kind = 3
        elif "SITE_PLAN" in view_type and _PLAN_TITLE.search(title):
            kind = 4
        elif "STRUCTURAL_ROOF_PLAN" in view_type:
            kind = 5
        else:
            kind = 9
        status_rank = 0 if status in {"COMPLETE", "PASS", "READY"} else 1
        return kind, status_rank, str(row.get("view_id") or row.get("Source ID") or "")

    eligible = [row for row in views if rank(row)[0] < 9]
    eligible.sort(key=rank)
    ordered = [by_id[view_id] for view_id in ordered_ids if view_id in by_id]
    ordered.extend(row for row in eligible if row not in ordered)
    return ordered


def _mapped_legacy_view(
    view: dict[str, Any], pages: list[dict[str, Any]]
) -> tuple[dict[str, Any], str] | None:
    source_name = str(view.get("source_file") or view.get("File") or "").strip()
    if not source_name:
        return None
    try:
        page_index = int(view.get("page_index") if "page_index" in view else view.get("Page Index"))
    except (TypeError, ValueError):
        return None
    if page_index < 0:
        return None
    wanted = _normalized_relative(source_name)
    matches = []
    for row in pages:
        if not isinstance(row, dict):
            continue
        relative = _normalized_relative(
            row.get("source_relative_path") or row.get("source_file") or row.get("source_name")
        )
        try:
            mapped_index = int(row.get("source_page_index"))
            mapped_number = int(row.get("source_page_number"))
        except (TypeError, ValueError):
            continue
        if relative == wanted and mapped_index == page_index and mapped_number == page_index + 1:
            matches.append(row)
    if len(matches) != 1:
        return None
    sheet = str(view.get("sheet_number") or view.get("Sheet") or "").strip()
    return matches[0], sheet


def _signed_source_view_matches(
    handoff: dict[str, Any], reference: str, mapped: dict[str, Any]
) -> bool:
    """Cross-check current list-form view evidence against the page map.

    The coverage package and view row are inside the hash-sealed handoff.  When
    that schema is present, it must independently agree with the unsigned
    canonical-page map on the exact zero/one-based source page pair.
    """

    raw_views = handoff.get("views")
    if not isinstance(raw_views, list):
        return True
    match = _SOURCE_VIEW.search(reference)
    if not match:
        return False
    reference_id = match.group(0).split("/", 1)[0].strip().casefold()
    rows = [
        row for row in raw_views
        if isinstance(row, dict)
        and str(row.get("view_id") or row.get("Source ID") or "").strip().casefold()
        == reference_id
    ]
    if len(rows) != 1:
        return False
    row = rows[0]
    try:
        signed_index = int(
            row.get("page_index") if "page_index" in row else row.get("Page Index")
        )
        mapped_index = int(mapped.get("source_page_index"))
        mapped_number = int(mapped.get("source_page_number"))
    except (TypeError, ValueError):
        return False
    if signed_index < 0 or signed_index != mapped_index or mapped_number != signed_index + 1:
        return False
    signed_sheet = str(
        row.get("sheet") or row.get("sheet_number") or row.get("Sheet") or ""
    ).strip().casefold()
    referenced_sheet = str(match.group(2) or "").strip().casefold()
    return not (signed_sheet and referenced_sheet and signed_sheet != referenced_sheet)


def _candidate_from_record(
    record: dict[str, Any],
    *,
    page: int,
    sheet_label: str,
    authority: str,
    authority_label: str,
    confidence: str,
    run_id: str = "",
) -> dict[str, Any]:
    return {
        "path": record.get("path"),
        "name": record.get("name") or Path(str(record.get("path") or "plan")).name,
        "relative_path": record.get("relative_path"),
        "stage_code": record.get("stage_code"),
        "stage_label": record.get("stage_label"),
        "document_class": record.get("document_class"),
        "document_label": record.get("document_label"),
        "page": max(1, int(page)),
        "sheet_label": str(sheet_label or "").strip(),
        "authority": authority,
        "authority_label": authority_label,
        "confidence": confidence,
        "run_id": str(run_id or ""),
        "requires_human_approval": True,
    }


def _verified_canonical_frame(
    workspace: Path,
    *,
    canonical_page: int,
    mapped: dict[str, Any],
    records: list[dict[str, Any]],
    project_root: Path,
) -> tuple[dict[str, Any], dict[str, Any]] | None:
    """Return an authorized Prompt 00 raster only when its manifest hash proves it."""

    manifest_path = workspace / "canonical_frames" / "manifest.json"
    if not _contained(manifest_path, project_root):
        return None
    manifest = _read_json(manifest_path)
    frames = manifest.get("frames") if isinstance(manifest, dict) else None
    if not isinstance(frames, list):
        return None
    for frame in frames:
        if not isinstance(frame, dict) or frame.get("page_number") != canonical_page:
            continue
        file_name = str(frame.get("file") or "").strip()
        if not file_name or Path(file_name).name != file_name:
            continue
        try:
            frame_source_page = int(frame.get("source_page_number") or 0)
            mapped_source_page = int(mapped.get("source_page_number") or 0)
        except (TypeError, ValueError):
            continue
        if frame_source_page != mapped_source_page:
            continue
        if _normalized_relative(frame.get("source_relative_path")) != _normalized_relative(
            mapped.get("source_relative_path")
        ):
            continue
        mapped_source_hash = str(mapped.get("source_sha256") or "").lower()
        frame_source_hash = str(frame.get("source_document_sha256") or "").lower()
        if mapped_source_hash and frame_source_hash != mapped_source_hash:
            continue
        expected_hash = str(frame.get("sha256") or "").lower()
        if not re.fullmatch(r"[0-9a-f]{64}", expected_hash):
            continue
        frame_path = manifest_path.parent / file_name
        if not _contained(frame_path, project_root):
            continue
        try:
            actual_hash = hashlib.sha256(frame_path.read_bytes()).hexdigest()
        except OSError:
            continue
        if actual_hash != expected_hash:
            continue
        record = _record_for_source(records, source_path=str(frame_path))
        if record is not None:
            return record, frame
    return None


def _prompt00_candidates(
    project_root: Path | None,
    records: list[dict[str, Any]],
    *,
    evidence_roots: Iterable[Path] | None = None,
) -> list[dict[str, Any]]:
    roots: list[Path] = []
    for raw_root in ([project_root] if project_root is not None else []):
        if raw_root.is_dir():
            roots.append(raw_root)
    for raw_root in evidence_roots or []:
        root = Path(raw_root)
        if root.is_dir() and root not in roots:
            roots.append(root)
    if not roots:
        return []
    candidates: list[dict[str, Any]] = []
    seen_statuses: set[str] = set()
    for evidence_root in roots:
        for status_path in _p00_status_paths(evidence_root):
            try:
                status_identity = str(status_path.resolve(strict=True))
            except OSError:
                continue
            if status_identity in seen_statuses or not _contained(status_path, evidence_root):
                continue
            seen_statuses.add(status_identity)
            status = _read_json(status_path)
            if status is None or str(status.get("stage") or "") != "00":
                continue
            status_value = str(status.get("stage_status") or status.get("status") or "").upper()
            if status_value not in _USABLE_P00 or status.get("ready_for_prompt_01") is False:
                continue
            handoff_name = str(status.get("handoff_file") or "P00_handoff.json").strip()
            if Path(handoff_name).name != handoff_name:
                continue
            handoff_path = status_path.parent / handoff_name
            if not _contained(handoff_path, evidence_root):
                continue
            try:
                handoff_bytes = handoff_path.read_bytes()
            except OSError:
                continue
            expected_handoff_hash = str(status.get("handoff_sha256") or "").lower()
            if (
                not re.fullmatch(r"[0-9a-f]{64}", expected_handoff_hash)
                or hashlib.sha256(handoff_bytes).hexdigest() != expected_handoff_hash
            ):
                continue
            try:
                handoff = json.loads(handoff_bytes)
            except (UnicodeError, ValueError):
                continue
            if not isinstance(handoff, dict):
                continue
            handoff_stage = str(handoff.get("stage") or "")
            if handoff_stage and handoff_stage != "00":
                continue
            page_map_path = status_path.parent.parent / "source_pdf_page_map.json"
            if not _contained(page_map_path, evidence_root):
                continue
            page_map = _read_json(page_map_path)
            pages = page_map.get("pages") if isinstance(page_map, dict) else None
            if not isinstance(pages, list):
                continue
            by_canonical = {
                int(row["canonical_page_number"]): row
                for row in pages
                if isinstance(row, dict)
                and isinstance(row.get("canonical_page_number"), int)
                and row.get("canonical_page_number", 0) > 0
            }
            for reference in _overall_view_refs(handoff):
                match = _SOURCE_VIEW.search(reference)
                if not match:
                    continue
                mapped = by_canonical.get(int(match.group(1)))
                if not isinstance(mapped, dict):
                    continue
                if not _signed_source_view_matches(handoff, reference, mapped):
                    continue
                source_page = mapped.get("source_page_number")
                if not isinstance(source_page, int) or source_page < 1:
                    continue
                source_record = _record_for_source(
                    records,
                    relative_path=mapped.get("source_relative_path"),
                )
                if source_record is None:
                    continue
                workspace = status_path.parent.parent
                canonical_frame = _verified_canonical_frame(
                    workspace,
                    canonical_page=int(match.group(1)),
                    mapped=mapped,
                    records=records,
                    project_root=evidence_root,
                )
                selected_record = canonical_frame[0] if canonical_frame else source_record
                selected_page = 1 if canonical_frame else source_page
                candidate = _candidate_from_record(
                    selected_record,
                    page=selected_page,
                    sheet_label=match.group(2) or "",
                    authority="project_milestones_ai_discovery",
                    authority_label="Project Milestones · AI Discovery",
                    confidence=(
                        "verified_prompt00_canonical_frame"
                        if canonical_frame else "exact_prompt00_page"
                    ),
                    run_id=str(handoff.get("run_id") or status.get("run_id") or ""),
                )
                if canonical_frame:
                    frame = canonical_frame[1]
                    candidate.update(
                        {
                            "display_name": source_record.get("name") or "Construction plan",
                            "expected_source_sha256": frame.get("sha256"),
                            "canonical_page_number": int(match.group(1)),
                            "source_document_name": source_record.get("name"),
                            "source_document_relative_path": source_record.get("relative_path"),
                            "source_document_page": source_page,
                        }
                    )
                candidate["discovered_at"] = status.get("created_at") or status.get("updated_at")
                candidate["_sort_timestamp"] = _status_timestamp(status, status_path)
                candidates.append(candidate)
                break
            else:
                for view in _legacy_overall_views(handoff):
                    legacy = _mapped_legacy_view(view, pages)
                    if legacy is None:
                        continue
                    mapped, sheet = legacy
                    source_record = _record_for_source(
                        records,
                        relative_path=mapped.get("source_relative_path"),
                        source_name=view.get("source_file") or view.get("File"),
                    )
                    if source_record is None:
                        continue
                    source_page = int(mapped["source_page_number"])
                    canonical_page = int(mapped.get("canonical_page_number") or 0)
                    canonical_frame = (
                        _verified_canonical_frame(
                            status_path.parent.parent,
                            canonical_page=canonical_page,
                            mapped=mapped,
                            records=records,
                            project_root=evidence_root,
                        )
                        if canonical_page > 0 else None
                    )
                    selected_record = canonical_frame[0] if canonical_frame else source_record
                    candidate = _candidate_from_record(
                        selected_record,
                        page=1 if canonical_frame else source_page,
                        sheet_label=sheet,
                        authority="project_milestones_ai_discovery",
                        authority_label="Project Milestones · AI Discovery",
                        confidence=(
                            "verified_prompt00_canonical_frame"
                            if canonical_frame else "verified_prompt00_view_page"
                        ),
                        run_id=str(handoff.get("run_id") or status.get("run_id") or ""),
                    )
                    if canonical_frame:
                        frame = canonical_frame[1]
                        candidate.update(
                            {
                                "display_name": source_record.get("name") or "Construction plan",
                                "expected_source_sha256": frame.get("sha256"),
                                "canonical_page_number": canonical_page,
                                "source_document_name": source_record.get("name"),
                                "source_document_relative_path": source_record.get("relative_path"),
                                "source_document_page": source_page,
                            }
                        )
                    candidate["discovered_at"] = status.get("created_at") or status.get("updated_at")
                    candidate["_sort_timestamp"] = _status_timestamp(status, status_path)
                    candidates.append(candidate)
    candidates.sort(key=lambda item: float(item.get("_sort_timestamp") or 0), reverse=True)
    for candidate in candidates:
        candidate.pop("_sort_timestamp", None)
    return candidates


def _plan_row_score(row: dict[str, Any]) -> tuple[int, str]:
    title = str(row.get("title") or row.get("name") or "")
    lowered = title.casefold()
    if "overall roof" in lowered or "roof plan" in lowered:
        score = 0
    elif "site plan" in lowered:
        score = 1
    elif "roof" in lowered:
        score = 2
    elif "site" in lowered or "layout" in lowered or "aerial" in lowered:
        score = 3
    else:
        score = 9
    return score, str(row.get("sheet_no") or row.get("name") or "")


def _register_candidates(
    rows: Any,
    records: list[dict[str, Any]],
    *,
    authority: str,
    authority_label: str,
    confidence: str,
) -> list[dict[str, Any]]:
    if not isinstance(rows, list):
        return []
    candidates: list[dict[str, Any]] = []
    for row in sorted((item for item in rows if isinstance(item, dict)), key=_plan_row_score):
        title = str(row.get("title") or row.get("name") or "")
        if not _PLAN_TITLE.search(title):
            continue
        try:
            page = int(row.get("source_page") or 0)
        except (TypeError, ValueError):
            continue
        if page < 1:
            continue
        record = _record_for_source(
            records,
            source_path=row.get("source_path"),
            source_name=row.get("source_name"),
        )
        if record is None:
            continue
        candidates.append(
            _candidate_from_record(
                record,
                page=page,
                sheet_label=str(row.get("sheet_no") or ""),
                authority=authority,
                authority_label=authority_label,
                confidence=confidence,
            )
        )
    return candidates


def discover_project_plan(
    *,
    project_root: Path | None,
    documents: dict[str, Any],
    commercial: dict[str, Any] | None,
    fallback_classifier: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    evidence_roots: Iterable[Path] | None = None,
) -> dict[str, Any]:
    """Return the best exact plan preview already supported by project evidence."""

    records = project_plan_records(documents)
    if not records:
        return {
            "candidate": None,
            "candidates": [],
            "reason": "no_eligible_project_milestone_plan_documents",
        }

    prompt00 = _prompt00_candidates(
        project_root, records, evidence_roots=evidence_roots
    )
    if prompt00:
        return {"candidate": prompt00[0], "candidates": prompt00, "reason": ""}

    registered = _register_candidates(
        (commercial or {}).get("plan_sets"),
        records,
        authority="project_milestones_register",
        authority_label="Project Milestones · plan register",
        confidence="exact_registered_sheet_page",
    )
    if registered:
        return {"candidate": registered[0], "candidates": registered, "reason": ""}

    if callable(fallback_classifier):
        try:
            discovered = fallback_classifier(_documents_payload(documents))
        except Exception as exc:
            return {
                "candidate": None,
                "candidates": [],
                "reason": f"project_folder_discovery_unavailable:{type(exc).__name__}",
            }
        classified = _register_candidates(
            discovered.get("plan_sets") if isinstance(discovered, dict) else None,
            records,
            authority="project_folder_discovery",
            authority_label="Project Milestones · fresh document discovery",
            confidence="content_classified_sheet_page",
        )
        if classified:
            return {"candidate": classified[0], "candidates": classified, "reason": ""}
        if isinstance(discovered, dict) and discovered.get("truncated"):
            return {
                "candidate": None,
                "candidates": [],
                "reason": "project_folder_discovery_incomplete",
            }

    return {
        "candidate": None,
        "candidates": [],
        "reason": "no_exact_roof_or_site_plan_page_discovered",
    }


__all__ = ["discover_project_plan", "project_plan_records"]
