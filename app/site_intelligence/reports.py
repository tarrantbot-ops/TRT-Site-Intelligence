"""Frozen Site Intelligence PDF rendering and atomic milestone publication."""

from __future__ import annotations

import copy
import hashlib
import io
import json
import logging
import os
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Literal, Protocol
from uuid import UUID
from xml.sax.saxutils import escape

import fitz
from pydantic import BaseModel, ConfigDict, Field, field_validator
from reportlab.graphics.shapes import Circle, Drawing, Rect, String
from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER
from reportlab.lib.pagesizes import letter
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import inch
from reportlab.lib.utils import ImageReader
from reportlab.platypus import (
    Flowable,
    KeepTogether,
    PageBreak,
    Paragraph,
    SimpleDocTemplate,
    Spacer,
    Table,
    TableStyle,
)

from .errors import SiteIntelligenceError
from .plans import plan_source_facts, resolve_project_plan_record


LOGGER = logging.getLogger(__name__)


ReportType = Literal["site_assessment", "site_inspection", "repair_closeout"]
TEMPLATE_VERSION = "trt-site-intelligence-report-v2"
REPORT_DESTINATIONS: dict[str, tuple[str, str, str]] = {
    "site_assessment": ("C2 Documents & Scope", "C2", "Assessment"),
    "site_inspection": ("C8 Installation", "C8", "Inspection"),
    "repair_closeout": ("C9 Closeout", "C9", "Repair_Closeout"),
}


class SourcePlanReference(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=240)
    relative_path: str = Field(min_length=1, max_length=1000)
    page: int = Field(default=1, ge=1, le=10_000)
    source_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")

    @field_validator("relative_path")
    @classmethod
    def project_relative_only(cls, value: str) -> str:
        path = Path(value)
        if path.is_absolute() or ".." in path.parts:
            raise ValueError("source plan must be a project-relative path")
        return path.as_posix()


class ReportCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    report_id: UUID
    client_operation_id: UUID
    report_type: ReportType
    walk_id: UUID
    observation_ids: list[UUID] = Field(min_length=1, max_length=500)
    source_plan: SourcePlanReference


class ReportValidationError(ValueError):
    pass


class ReportRepository(Protocol):
    def enqueue_report(
        self,
        project_id: str,
        actor: str,
        request: ReportCreate,
        snapshot: dict[str, Any],
    ) -> dict[str, Any]: ...
    def claim_report_job(self, project_id: str, report_id: UUID | str) -> dict[str, Any] | None: ...
    def complete_report(
        self,
        project_id: str,
        report_id: UUID | str,
        receipt: dict[str, Any],
    ) -> dict[str, Any]: ...
    def fail_report(
        self,
        project_id: str,
        report_id: UUID | str,
        *,
        code: str,
        message: str,
        retryable: bool,
    ) -> None: ...
    def get_report(self, project_id: str, report_id: UUID | str) -> dict[str, Any]: ...
    def ready_reports(self, *, limit: int = 100) -> list[dict[str, Any]]: ...


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _canonical_bytes(value: Any) -> bytes:
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")


def _sha256_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _safe_id(value: str, fallback: str = "project") -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_-]+", "_", str(value or "")).strip("_")
    return cleaned[:80] or fallback


def freeze_snapshot(
    *,
    report_id: str,
    report_type: ReportType,
    project: dict[str, Any],
    walk: dict[str, Any],
    observations: list[dict[str, Any]],
    requested_by: str,
    source_plan: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if report_type not in REPORT_DESTINATIONS:
        raise ReportValidationError(f"unsupported Site Intelligence report type {report_type!r}")
    project_id = str(project.get("project_id") or "").strip()
    if not project_id:
        raise ReportValidationError("project_id is required")
    if not str(report_id or "").strip():
        raise ReportValidationError("report_id is required")
    verified = []
    for observation in observations:
        finding = observation.get("verified_finding")
        if not isinstance(finding, dict) or not str(finding.get("verified_by") or "").strip():
            continue
        if not observation.get("raw_position") or not (
            observation.get("current_site_position") or observation.get("site_position")
        ):
            raise ReportValidationError(
                f"{observation.get('display_code') or 'observation'} lacks its dual location"
            )
        record = copy.deepcopy(observation)
        record["current_site_position"] = copy.deepcopy(
            observation.get("current_site_position") or observation.get("site_position")
        )
        verified.append(record)
    if not verified:
        raise ReportValidationError("a standard report requires at least one human-verified observation")
    if report_type == "repair_closeout" and any(
        str(observation.get("status") or "").lower() not in {"closed", "qa_passed"}
        for observation in verified
    ):
        raise ReportValidationError("repair closeout requires every included observation to be QA passed or closed")

    plan = copy.deepcopy(source_plan or {})
    # Never freeze an absolute server path or signed/object-store URL into a PDF
    # snapshot. The relative identity and source hash are the durable authority.
    plan.pop("path", None)
    plan.pop("storage_key", None)
    plan.pop("signed_url", None)
    snapshot = {
        "schema_version": 1,
        "template_version": TEMPLATE_VERSION,
        "report_id": str(report_id),
        "report_type": report_type,
        "frozen_at": _now(),
        "requested_by": str(requested_by or "unknown"),
        "project": {
            "project_id": project_id,
            "project_name": project.get("project_name") or project_id,
            "customer": project.get("customer") or project.get("client"),
            "address": project.get("address"),
            "job_number": project.get("job_number") or project.get("job_nimbus_number"),
        },
        "source_plan": plan,
        "walk": {
            "walk_id": walk.get("walk_id") or walk.get("id"),
            "inspector": walk.get("inspector") or requested_by,
            "started_at": walk.get("device_started_at") or walk.get("started_at"),
            "ended_at": walk.get("device_ended_at") or walk.get("ended_at"),
            "track_point_count": walk.get("track_point_count") or len(walk.get("track_points") or []),
            "gaps": copy.deepcopy(walk.get("gaps") or []),
        },
        "observations": verified,
    }
    snapshot["snapshot_sha256"] = _sha256_bytes(_canonical_bytes(snapshot))
    return snapshot


def _styles():
    styles = getSampleStyleSheet()
    styles.add(ParagraphStyle(
        name="TRTTitle", parent=styles["Title"], fontName="Helvetica-Bold",
        fontSize=25, leading=28, textColor=colors.HexColor("#0B2437"), spaceAfter=14,
    ))
    styles.add(ParagraphStyle(
        name="TRTAccent", parent=styles["Heading2"], fontName="Helvetica-Bold",
        fontSize=14, leading=18, textColor=colors.HexColor("#117C7E"), spaceBefore=8, spaceAfter=7,
    ))
    styles.add(ParagraphStyle(
        name="TRTSmall", parent=styles["BodyText"], fontSize=8.5, leading=11,
        textColor=colors.HexColor("#415466"),
    ))
    styles.add(ParagraphStyle(
        name="TRTCover", parent=styles["BodyText"], fontSize=12, leading=17,
        alignment=TA_CENTER, textColor=colors.HexColor("#263D50"),
    ))
    return styles


def _p(value: Any, style) -> Paragraph:
    return Paragraph(escape(str(value if value not in (None, "") else "Not recorded")), style)


def _label_value(rows: list[tuple[str, Any]], styles) -> Table:
    data = [[_p(label, styles["TRTSmall"]), _p(value, styles["BodyText"])] for label, value in rows]
    table = Table(data, colWidths=[1.55 * inch, 4.85 * inch], hAlign="LEFT")
    table.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("BACKGROUND", (0, 0), (0, -1), colors.HexColor("#EAF2F3")),
        ("TEXTCOLOR", (0, 0), (0, -1), colors.HexColor("#315266")),
        ("GRID", (0, 0), (-1, -1), 0.35, colors.HexColor("#C4D1D8")),
        ("LEFTPADDING", (0, 0), (-1, -1), 7),
        ("RIGHTPADDING", (0, 0), (-1, -1), 7),
        ("TOPPADDING", (0, 0), (-1, -1), 6),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
    ]))
    return table


class _PlanMap(Flowable):
    def __init__(self, observations: list[dict[str, Any]], image_bytes: bytes | None):
        super().__init__()
        self.width = 470
        self.height = 285
        self.observations = observations
        self.image_bytes = image_bytes

    def draw(self) -> None:
        canvas = self.canv
        inset = 18
        inner_width = self.width - inset * 2
        inner_height = self.height - inset * 2
        canvas.saveState()
        canvas.setFillColor(colors.HexColor("#EEF3F4"))
        canvas.setStrokeColor(colors.HexColor("#486472"))
        canvas.setLineWidth(1.3)
        canvas.roundRect(inset, inset, inner_width, inner_height, 6, fill=1, stroke=1)
        left, bottom, draw_width, draw_height = inset, inset, inner_width, inner_height
        if self.image_bytes:
            reader = ImageReader(io.BytesIO(self.image_bytes))
            image_width, image_height = reader.getSize()
            scale = min(inner_width / image_width, inner_height / image_height)
            draw_width = image_width * scale
            draw_height = image_height * scale
            left = inset + (inner_width - draw_width) / 2
            bottom = inset + (inner_height - draw_height) / 2
            canvas.drawImage(
                reader, left, bottom, width=draw_width, height=draw_height,
                preserveAspectRatio=True, anchor="c", mask="auto",
            )
        for index, observation in enumerate(self.observations, start=1):
            site = observation.get("current_site_position") or observation.get("site_position") or {}
            if site.get("normalized_x") is None or site.get("normalized_y") is None:
                continue
            x = left + max(0, min(1, float(site["normalized_x"]))) * draw_width
            y = bottom + (1 - max(0, min(1, float(site["normalized_y"])))) * draw_height
            severity = str(observation.get("severity") or "info").lower()
            color = {
                "critical": "#D74444", "high": "#E57C2B", "medium": "#D5A525",
                "low": "#409D8E", "info": "#3A7EC1",
            }.get(severity, "#3A7EC1")
            canvas.setFillColor(colors.HexColor(color))
            canvas.setStrokeColor(colors.white)
            canvas.setLineWidth(1.2)
            canvas.circle(x, y, 10, fill=1, stroke=1)
            canvas.setFillColor(colors.white)
            canvas.setFont("Helvetica-Bold", 8)
            canvas.drawCentredString(x, y - 3, str(index))
        canvas.restoreState()


def rasterize_source_plan(source_bytes: bytes, filename: str, page_number: int = 1) -> bytes:
    if not source_bytes or len(source_bytes) > 100 * 1024 * 1024:
        raise ReportValidationError("source plan is empty or exceeds the report raster limit")
    suffix = Path(str(filename or "plan.pdf")).suffix.lower().lstrip(".") or "pdf"
    try:
        document = fitz.open(stream=source_bytes, filetype=suffix)
    except Exception as exc:
        raise ReportValidationError(f"source plan cannot be opened ({type(exc).__name__})") from exc
    try:
        index = max(0, int(page_number or 1) - 1)
        if index >= document.page_count:
            raise ReportValidationError("selected source-plan page does not exist")
        pixmap = document[index].get_pixmap(matrix=fitz.Matrix(2, 2), alpha=False)
        return pixmap.tobytes("png")
    finally:
        document.close()


def render_report(snapshot: dict[str, Any], *, plan_image_bytes: bytes | None = None) -> bytes:
    if snapshot.get("template_version") != TEMPLATE_VERSION:
        raise ReportValidationError("snapshot template version is not supported")
    styles = _styles()
    output = io.BytesIO()
    document = SimpleDocTemplate(
        output,
        pagesize=letter,
        rightMargin=0.65 * inch,
        leftMargin=0.65 * inch,
        topMargin=0.6 * inch,
        bottomMargin=0.6 * inch,
        title=f"TRT Site Intelligence {snapshot['report_id']}",
        author="Tarrant Roofing TRT Mission Control",
    )
    project = snapshot["project"]
    report_type = REPORT_DESTINATIONS[snapshot["report_type"]][2].replace("_", " ")
    story: list[Any] = [
        Spacer(1, 0.45 * inch),
        _p("TRT MISSION CONTROL", styles["TRTAccent"]),
        _p("Site Intelligence", styles["TRTTitle"]),
        _p(f"{report_type} Report", styles["TRTCover"]),
        Spacer(1, 0.25 * inch),
        _label_value([
            ("Project", project.get("project_name")),
            ("Project ID", project.get("project_id")),
            ("Customer", project.get("customer")),
            ("Address", project.get("address")),
            ("Report ID", snapshot.get("report_id")),
            ("Inspector", snapshot.get("walk", {}).get("inspector")),
            ("Generated", snapshot.get("frozen_at")),
        ], styles),
        Spacer(1, 0.25 * inch),
        _p(
            "Location pins are field documentation aids. GPS accuracy and manual pin corrections are shown; "
            "roof-plan coordinates are normalized to the selected project document and are not survey control.",
            styles["TRTSmall"],
        ),
        PageBreak(),
        _p("Roof / Site Observation Map", styles["TRTAccent"]),
        _p(
            f"Source plan: {snapshot.get('source_plan', {}).get('name') or snapshot.get('source_plan', {}).get('relative_path') or 'Project document not named'}",
            styles["TRTSmall"],
        ),
        Spacer(1, 0.12 * inch),
        _PlanMap(snapshot["observations"], plan_image_bytes),
        Spacer(1, 0.18 * inch),
        _label_value([
            (str(index), f"{observation.get('display_code')} — {observation.get('verified_finding', {}).get('title') or observation.get('title')}")
            for index, observation in enumerate(snapshot["observations"], start=1)
        ], styles),
    ]

    for observation in snapshot["observations"]:
        raw = observation.get("raw_position") or {}
        site = observation.get("current_site_position") or {}
        finding = observation.get("verified_finding") or {}
        story.extend([
            PageBreak(),
            _p(f"{observation.get('display_code')} — {finding.get('title') or observation.get('title')}", styles["TRTTitle"]),
            _label_value([
                ("Verified by", finding.get("verified_by")),
                ("Verified at", finding.get("verified_at")),
                ("Category / severity", f"{observation.get('category', 'information')} / {observation.get('severity', 'info')}"),
                ("Condition", finding.get("condition")),
                ("Risk", finding.get("risk")),
                ("Recommended action", finding.get("recommended_action")),
                ("Captured", observation.get("captured_at") or observation.get("created_at")),
                ("Inspector", observation.get("inspector") or snapshot.get("walk", {}).get("inspector")),
                ("World coordinate", f"{raw['latitude']}, {raw['longitude']}" if raw.get('latitude') is not None and raw.get('longitude') is not None else "Unavailable"),
                ("GPS accuracy", f"{raw['gps_accuracy_meters']} m" if raw.get('gps_accuracy_meters') is not None else "Unavailable"),
                ("Heading", f"{raw['heading_degrees']} degrees" if raw.get('heading_degrees') is not None else "Unavailable"),
                ("Roof coordinate", f"X {float(site['normalized_x']) * 100:.1f}% / Y {float(site['normalized_y']) * 100:.1f}%" if site.get('normalized_x') is not None and site.get('normalized_y') is not None else "Unplaced"),
                ("Pin revisions", len(observation.get("pin_revisions") or [])),
                ("Evidence items", len(observation.get("evidence") or observation.get("evidence_ids") or [])),
            ], styles),
            Spacer(1, 0.15 * inch),
            _p("Verified finding", styles["TRTAccent"]),
            _p(finding.get("description") or observation.get("spoken_note") or "No narrative recorded", styles["BodyText"]),
        ])
        events = observation.get("events") or observation.get("lifecycle") or []
        if events:
            story.append(_p("Lifecycle", styles["TRTAccent"]))
            event_rows = []
            for event in events:
                event_rows.append((
                    str(event.get("at") or event.get("occurred_at") or event.get("created_at") or ""),
                    f"{event.get('type') or event.get('event_type')}: {event.get('note') or event.get('reason') or event.get('status') or event.get('actor') or ''}",
                ))
            story.append(_label_value(event_rows, styles))

    story.extend([
        PageBreak(),
        _p("Provenance", styles["TRTAccent"]),
        _label_value([
            ("Template", snapshot.get("template_version")),
            ("Frozen snapshot", snapshot.get("snapshot_sha256")),
            ("Report ID", snapshot.get("report_id")),
            ("Included observations", len(snapshot.get("observations") or [])),
            ("Generated by", snapshot.get("requested_by")),
            ("Generated at", snapshot.get("frozen_at")),
        ], styles),
        Spacer(1, 0.15 * inch),
        _p(
            "The final artifact SHA-256 is recorded in the Mission Control publish receipt. "
            "Original evidence remains separate from this human-verified report snapshot.",
            styles["TRTSmall"],
        ),
    ])
    document.build(story)
    return output.getvalue()


def validate_report(pdf_bytes: bytes, snapshot: dict[str, Any]) -> dict[str, Any]:
    if not pdf_bytes.startswith(b"%PDF"):
        raise ReportValidationError("render did not produce a PDF")
    try:
        document = fitz.open(stream=pdf_bytes, filetype="pdf")
    except Exception as exc:
        raise ReportValidationError(f"PDF cannot be opened ({type(exc).__name__})") from exc
    try:
        if document.page_count < 3:
            raise ReportValidationError("report is missing required pages")
        text = "\n".join(page.get_text("text") for page in document)
        required = [
            str(snapshot.get("report_id")),
            str(snapshot.get("project", {}).get("project_id")),
            *[str(item.get("display_code")) for item in snapshot.get("observations") or []],
        ]
        missing = [value for value in required if value and value not in text]
        if missing:
            raise ReportValidationError(f"required report text is missing: {', '.join(missing)}")
        for page in document:
            pixmap = page.get_pixmap(matrix=fitz.Matrix(1, 1), alpha=False)
            if pixmap.width < 100 or pixmap.height < 100:
                raise ReportValidationError("a report page did not render at usable size")
        return {
            "page_count": document.page_count,
            "sha256": _sha256_bytes(pdf_bytes),
            "bytes": len(pdf_bytes),
        }
    finally:
        document.close()


def _filename(snapshot: dict[str, Any]) -> str:
    label = REPORT_DESTINATIONS[snapshot["report_type"]][2]
    project_id = _safe_id(snapshot["project"]["project_id"])
    report_id = _safe_id(snapshot["report_id"], "report")[:12]
    date_text = str(snapshot.get("frozen_at") or "")[:10].replace("-", "") or datetime.now().strftime("%Y%m%d")
    return f"TRT_Site_{label}_{project_id}_{date_text}_{report_id}.pdf"


def publish_report(
    *,
    snapshot: dict[str, Any],
    project_root: Path,
    invalidate_documents: Callable[[str], None],
    read_documents: Callable[[str], dict[str, Any]],
    source_plan_bytes: bytes | None = None,
) -> dict[str, Any]:
    root = Path(project_root).resolve()
    if not root.is_dir():
        raise ReportValidationError("resolved Commercial project folder is missing")
    project_id = str(snapshot.get("project", {}).get("project_id") or "")
    report_id = _safe_id(str(snapshot.get("report_id") or ""), "report")
    subfolder, stage_code, _label = REPORT_DESTINATIONS[snapshot["report_type"]]
    work = root / "TRT Work Files" / "Site Intelligence" / "Reports" / report_id
    destination = root / "Site Intelligence" / subfolder
    work.mkdir(parents=True, exist_ok=True)
    destination.mkdir(parents=True, exist_ok=True)
    target = destination / _filename(snapshot)
    if target.exists():
        raise ReportValidationError("a report with this immutable version already exists")

    frozen_path = work / "frozen_snapshot.json"
    frozen_bytes = json.dumps(snapshot, indent=2, ensure_ascii=False, sort_keys=True).encode("utf-8")
    frozen_path.write_bytes(frozen_bytes)
    plan_preview = None
    if source_plan_bytes is not None:
        expected_source_sha = str(snapshot.get("source_plan", {}).get("source_sha256") or "")
        actual_source_sha = _sha256_bytes(source_plan_bytes)
        if expected_source_sha and actual_source_sha != expected_source_sha:
            raise ReportValidationError("selected source plan changed after the report snapshot froze")
        plan_preview = rasterize_source_plan(
            source_plan_bytes,
            str(snapshot.get("source_plan", {}).get("name") or "plan.pdf"),
            int(snapshot.get("source_plan", {}).get("page") or 1),
        )
    rendered = render_report(snapshot, plan_image_bytes=plan_preview)
    validation = validate_report(rendered, snapshot)
    staged = work / "validated_report.pdf"
    staged.write_bytes(rendered)
    os.replace(staged, target)

    invalidate_documents(project_id)
    listing = read_documents(project_id)
    documents = listing.get("documents") if isinstance(listing.get("documents"), dict) else listing
    matches = [
        file
        for stage in documents.get("stages", [])
        if stage.get("code") == stage_code
        for group in stage.get("classes", [])
        for file in group.get("files", [])
        if Path(str(file.get("path") or "")).resolve() == target.resolve()
    ]
    if len(matches) != 1:
        # The file is valid but the normal document authority did not surface it.
        # Keep it for recovery and refuse to claim publication.
        raise ReportValidationError(
            f"published PDF was not visible exactly once in Project Milestone {stage_code}"
        )
    stat = target.stat()
    if stat.st_size != validation["bytes"] or _sha256_bytes(target.read_bytes()) != validation["sha256"]:
        raise ReportValidationError("published PDF no longer matches its validation receipt")
    return {
        "report_id": snapshot["report_id"],
        "report_type": snapshot["report_type"],
        "project_id": project_id,
        "milestone": stage_code,
        "relative_path": str(target.relative_to(root)),
        "filename": target.name,
        "sha256": validation["sha256"],
        "bytes": validation["bytes"],
        "page_count": validation["page_count"],
        "snapshot_sha256": snapshot["snapshot_sha256"],
        "plan_preview_sha256": _sha256_bytes(plan_preview) if plan_preview else None,
        "published_at": _now(),
    }


class ReportCoordinator:
    """Freeze now, render later, and claim success only after milestone read-back."""

    def __init__(
        self,
        *,
        repository: ReportRepository,
        domain_repository: Any,
        project_lookup: Callable[[str], dict[str, Any] | None],
        document_lookup: Callable[[str], dict[str, Any]],
        project_root_lookup: Callable[[dict[str, Any]], Path | None],
        invalidate_documents: Callable[[str], None],
        max_workers: int = 1,
    ) -> None:
        self.repository = repository
        self.domain_repository = domain_repository
        self.project_lookup = project_lookup
        self.document_lookup = document_lookup
        self.project_root_lookup = project_root_lookup
        self.invalidate_documents = invalidate_documents
        self.executor = ThreadPoolExecutor(
            max_workers=max(1, min(int(max_workers), 2)),
            thread_name_prefix="trt-si-report",
        )

    def close(self) -> None:
        self.executor.shutdown(wait=False, cancel_futures=False)

    def enqueue(
        self,
        project_id: str,
        project: dict[str, Any],
        actor: Any,
        request: ReportCreate,
    ) -> dict[str, Any]:
        if len(set(request.observation_ids)) != len(request.observation_ids):
            raise SiteIntelligenceError(
                "duplicate_report_observation",
                "A report cannot include the same observation twice",
                status_code=422,
            )
        walk = self.domain_repository.get_walk(project_id, request.walk_id)
        observations = [
            self.domain_repository.get_observation(project_id, observation_id)
            for observation_id in request.observation_ids
        ]
        if any(str(item.get("walk_id")) != str(request.walk_id) for item in observations):
            raise SiteIntelligenceError(
                "report_walk_mismatch",
                "Every report observation must belong to the selected site walk",
                status_code=409,
            )
        source = resolve_project_plan_record(
            self.document_lookup(project_id),
            request.source_plan.relative_path,
        )
        facts = plan_source_facts(source.path)
        if facts.sha256 != request.source_plan.source_sha256:
            raise SiteIntelligenceError(
                "plan_source_changed",
                "The selected source plan changed before the report snapshot froze",
                status_code=409,
            )
        snapshot = freeze_snapshot(
            report_id=str(request.report_id),
            report_type=request.report_type,
            project=project,
            walk=walk,
            observations=observations,
            requested_by=str(actor.user),
            source_plan={
                "name": source.name,
                "relative_path": source.relative_path,
                "page": request.source_plan.page,
                "source_sha256": facts.sha256,
                "source_bytes": facts.bytes,
            },
        )
        report = self.repository.enqueue_report(
            project_id,
            str(actor.user),
            request,
            snapshot,
        )
        if report["job"]["state"] in {"queued", "retry_wait"}:
            self.executor.submit(self.process_report, project_id, report["report_id"])
        return report

    def process_report(self, project_id: str, report_id: UUID | str) -> None:
        claimed = self.repository.claim_report_job(project_id, report_id)
        if not claimed:
            return
        try:
            snapshot = claimed["snapshot"]
            current_project = self.project_lookup(project_id)
            if not current_project:
                raise SiteIntelligenceError(
                    "project_unavailable",
                    "The Commercial project is no longer available for report publication",
                    status_code=409,
                )
            project_root = self.project_root_lookup(current_project)
            if project_root is None:
                raise SiteIntelligenceError(
                    "project_folder_unavailable",
                    "The Commercial project folder is unavailable for report publication",
                    status_code=503,
                    retryable=True,
                )
            source = resolve_project_plan_record(
                self.document_lookup(project_id),
                str(snapshot["source_plan"]["relative_path"]),
            )
            source_bytes = source.path.read_bytes()
            receipt = publish_report(
                snapshot=snapshot,
                project_root=project_root,
                invalidate_documents=self.invalidate_documents,
                read_documents=self.document_lookup,
                source_plan_bytes=source_bytes,
            )
            completed = self.repository.complete_report(project_id, report_id, receipt)
            audit = getattr(self.domain_repository, "record_audit", None)
            if callable(audit):
                try:
                    audit(
                        project_id,
                        actor=str(snapshot.get("requested_by") or "site-intelligence-worker"),
                        action="report_published",
                        resource_type="report",
                        resource_id=str(report_id),
                        correlation_id=f"worker:{claimed.get('job', {}).get('job_id') or report_id}",
                        after=completed,
                        context={
                            "report_type": str(snapshot.get("report_type") or "unknown"),
                            "page_count": receipt.get("page_count"),
                        },
                    )
                except Exception:
                    LOGGER.exception("Site Intelligence report publication audit failed")
        except Exception as exc:
            self.repository.fail_report(
                project_id,
                report_id,
                code=str(getattr(exc, "code", "report_publish_failed")),
                message=str(
                    getattr(
                        exc,
                        "message",
                        "Report validation or Project Milestone publication failed",
                    )
                ),
                retryable=bool(getattr(exc, "retryable", False)),
            )

    def get(self, project_id: str, report_id: UUID | str) -> dict[str, Any]:
        return self.repository.get_report(project_id, report_id)

    def document(self, project_id: str, report_id: UUID | str) -> Path:
        report = self.repository.get_report(project_id, report_id)
        if report["state"] != "published" or not report.get("published_relative_path"):
            raise SiteIntelligenceError(
                "report_not_published",
                "The validated report is not yet published in Project Milestones",
                status_code=409,
                retryable=report.get("state") in {"frozen", "rendering"},
            )
        project = self.project_lookup(project_id)
        root = self.project_root_lookup(project or {}) if project else None
        if root is None:
            raise SiteIntelligenceError(
                "project_folder_unavailable",
                "The Commercial project folder is unavailable",
                status_code=503,
                retryable=True,
            )
        root = Path(root).resolve()
        target = (root / str(report["published_relative_path"])).resolve()
        if root not in target.parents or not target.is_file():
            raise SiteIntelligenceError(
                "report_document_missing",
                "The published report is no longer available at its recorded milestone path",
                status_code=409,
            )
        content = target.read_bytes()
        if hashlib.sha256(content).hexdigest() != report.get("pdf_sha256"):
            raise SiteIntelligenceError(
                "report_document_changed",
                "The milestone report no longer matches its immutable publication receipt",
                status_code=409,
            )
        return target

    def resume_pending(self, *, limit: int = 100) -> int:
        reports = self.repository.ready_reports(limit=limit)
        for report in reports:
            self.executor.submit(
                self.process_report,
                report["project_id"],
                report["report_id"],
            )
        return len(reports)
