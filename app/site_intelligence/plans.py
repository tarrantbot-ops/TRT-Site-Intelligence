"""Bounded, read-only raster previews for project-owned plan documents.

The source document remains in the Commercial project folder.  This module
accepts a path only after it has been matched to the exact project's existing
Project Documents payload, renders one page entirely in memory, and returns a
PNG with immutable source facts.  It never copies, edits, or classifies source
files.
"""

from __future__ import annotations

import hashlib
import io
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

from .errors import SiteIntelligenceError, not_found


SUPPORTED_PLAN_SUFFIXES = frozenset({".pdf", ".png", ".jpg", ".jpeg", ".webp"})
MAX_SOURCE_BYTES = 250 * 1024 * 1024
MAX_IMAGE_PIXELS = 80_000_000
MAX_PDF_PREVIEW_PIXELS = 160_000_000
MIN_PREVIEW_DIMENSION = 640
MAX_PREVIEW_DIMENSION = 4096
MIN_PREVIEW_DPI = 72
MAX_PREVIEW_DPI = 300


@dataclass(frozen=True, slots=True)
class PlanPreview:
    content: bytes
    source_sha256: str
    source_bytes: int
    page: int
    page_count: int
    width: int
    height: int
    dpi: int | None


@dataclass(frozen=True, slots=True)
class PlanSource:
    path: Path
    name: str
    relative_path: str


@dataclass(frozen=True, slots=True)
class PlanSourceFacts:
    sha256: str
    bytes: int
    modified_at_ns: int


def _candidate_records(documents: dict[str, Any]) -> Iterable[dict[str, Any]]:
    payload = documents.get("documents") if isinstance(documents.get("documents"), dict) else documents
    if not isinstance(payload, dict):
        return
    for stage in payload.get("stages", []):
        if not isinstance(stage, dict):
            continue
        for group in stage.get("classes", []):
            if not isinstance(group, dict):
                continue
            # Published Site Intelligence PDFs are deliverables, never plan
            # inputs. Keeping this enforcement in the resolver prevents a
            # crafted request from bypassing the browser's filtered picker.
            if str(group.get("class") or "").startswith("site_intelligence_"):
                continue
            for record in group.get("files", []):
                if isinstance(record, dict):
                    yield record


def resolve_project_plan_source(documents: dict[str, Any], requested_path: str) -> Path:
    """Return an exact project-owned plan path or a safe 404.

    Matching resolved paths prevents traversal and aliases from expanding the
    authorization boundary while still tolerating a mounted project root that
    exposes the same approved file through a symlink contained by its collector.
    """

    text = str(requested_path or "").strip()
    if not text or len(text) > 4096 or "\x00" in text:
        raise not_found("Project plan")
    try:
        requested = Path(text).expanduser().resolve(strict=True)
    except (OSError, RuntimeError, ValueError):
        raise not_found("Project plan") from None
    if requested.suffix.lower() not in SUPPORTED_PLAN_SUFFIXES or not requested.is_file():
        raise not_found("Project plan")

    for record in _candidate_records(documents):
        candidate_text = str(record.get("path") or "").strip()
        if not candidate_text:
            continue
        try:
            candidate = Path(candidate_text).expanduser().resolve(strict=True)
        except (OSError, RuntimeError, ValueError):
            continue
        if (
            candidate == requested
            and candidate.is_file()
            and candidate.suffix.lower() in SUPPORTED_PLAN_SUFFIXES
        ):
            return candidate
    raise not_found("Project plan")


def resolve_project_plan_record(documents: dict[str, Any], relative_path: str) -> PlanSource:
    """Resolve an exact project-document identity without trusting a browser path."""

    selected = Path(str(relative_path or ""))
    if (
        not str(relative_path or "").strip()
        or selected.is_absolute()
        or ".." in selected.parts
        or "\x00" in str(relative_path)
    ):
        raise not_found("Project plan")
    normalized = selected.as_posix()
    for record in _candidate_records(documents):
        candidate_relative = Path(str(record.get("relative_path") or ""))
        if candidate_relative.is_absolute() or ".." in candidate_relative.parts:
            continue
        if candidate_relative.as_posix() != normalized:
            continue
        path = resolve_project_plan_source(documents, str(record.get("path") or ""))
        return PlanSource(
            path=path,
            name=str(record.get("name") or path.name),
            relative_path=normalized,
        )
    raise not_found("Project plan")


def plan_source_facts(source: Path) -> PlanSourceFacts:
    """Hash a bounded source while rejecting a concurrent source-file change."""

    source_bytes, source_mtime_ns = _validate_source(source)
    source_sha256 = _source_sha256(source)
    try:
        after = source.stat()
    except OSError:
        raise SiteIntelligenceError(
            "plan_source_changed",
            "The project plan changed while its provenance was being recorded; try again",
            status_code=409,
            retryable=True,
        ) from None
    if after.st_size != source_bytes or after.st_mtime_ns != source_mtime_ns:
        raise SiteIntelligenceError(
            "plan_source_changed",
            "The project plan changed while its provenance was being recorded; try again",
            status_code=409,
            retryable=True,
        )
    return PlanSourceFacts(
        sha256=source_sha256,
        bytes=source_bytes,
        modified_at_ns=source_mtime_ns,
    )


def _source_sha256(source: Path) -> str:
    digest = hashlib.sha256()
    with source.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _validate_source(source: Path) -> tuple[int, int]:
    try:
        stat = source.stat()
    except OSError:
        raise not_found("Project plan") from None
    if stat.st_size <= 0:
        raise SiteIntelligenceError(
            "plan_source_empty",
            "The selected project plan is empty",
            status_code=422,
        )
    if stat.st_size > MAX_SOURCE_BYTES:
        raise SiteIntelligenceError(
            "plan_source_too_large",
            f"The selected project plan exceeds the {MAX_SOURCE_BYTES // (1024 * 1024)} MB preview limit",
            status_code=413,
        )
    return stat.st_size, stat.st_mtime_ns


def _render_pdf(
    source: Path,
    page: int,
    *,
    max_dimension: int | None,
    dpi: int | None,
) -> tuple[bytes, int, int, int]:
    try:
        import fitz
    except ImportError:
        raise SiteIntelligenceError(
            "plan_renderer_unavailable",
            "PDF plan preview is not installed on this Mission Control server",
            status_code=503,
        ) from None

    document = None
    try:
        document = fitz.open(str(source))
        if document.needs_pass:
            raise SiteIntelligenceError(
                "plan_password_required",
                "The selected PDF requires a password before it can be used as a site map",
                status_code=422,
            )
        page_count = int(document.page_count)
        if page > page_count:
            raise SiteIntelligenceError(
                "plan_page_out_of_range",
                f"The selected PDF has {page_count} page{'s' if page_count != 1 else ''}",
                status_code=422,
                context={"requested_page": page, "page_count": page_count},
            )
        pdf_page = document.load_page(page - 1)
        width_points = float(pdf_page.rect.width)
        height_points = float(pdf_page.rect.height)
        if (
            not math.isfinite(width_points)
            or not math.isfinite(height_points)
            or width_points <= 0
            or height_points <= 0
        ):
            raise SiteIntelligenceError(
                "plan_page_invalid",
                "The selected PDF page has invalid dimensions",
                status_code=422,
            )
        if dpi is not None:
            expected_width = math.ceil(width_points * dpi / 72.0)
            expected_height = math.ceil(height_points * dpi / 72.0)
            if expected_width * expected_height > MAX_PDF_PREVIEW_PIXELS:
                raise SiteIntelligenceError(
                    "plan_preview_too_large",
                    "This architectural sheet is too large for a safe 300 DPI field preview",
                    status_code=413,
                    context={
                        "dpi": dpi,
                        "expected_width": expected_width,
                        "expected_height": expected_height,
                        "max_pixels": MAX_PDF_PREVIEW_PIXELS,
                    },
                )
            # PyMuPDF's dpi= form records the requested density in the PNG's
            # pHYs metadata. A Matrix-only render can have the same pixel count
            # while still being labelled with the wrong physical resolution.
            pixmap = pdf_page.get_pixmap(
                dpi=dpi,
                colorspace=fitz.csRGB,
                alpha=False,
            )
        else:
            assert max_dimension is not None
            scale = min(max_dimension / max(width_points, height_points), 4.0)
            scale = max(scale, 0.05)
            pixmap = pdf_page.get_pixmap(
                matrix=fitz.Matrix(scale, scale),
                colorspace=fitz.csRGB,
                alpha=False,
            )
        return pixmap.tobytes("png"), page_count, int(pixmap.width), int(pixmap.height)
    except SiteIntelligenceError:
        raise
    except Exception:
        raise SiteIntelligenceError(
            "plan_render_failed",
            "The selected PDF page could not be rendered",
            status_code=422,
        ) from None
    finally:
        if document is not None:
            document.close()


def _render_image(
    source: Path,
    page: int,
    *,
    max_dimension: int | None,
    dpi: int | None,
) -> tuple[bytes, int, int, int]:
    if page != 1:
        raise SiteIntelligenceError(
            "plan_image_page_invalid",
            "Image plans have only page 1",
            status_code=422,
            context={"requested_page": page, "page_count": 1},
        )
    try:
        from PIL import Image, ImageOps, UnidentifiedImageError
    except ImportError:
        raise SiteIntelligenceError(
            "plan_renderer_unavailable",
            "Image plan preview is not installed on this Mission Control server",
            status_code=503,
        ) from None

    try:
        with Image.open(source) as opened:
            width, height = opened.size
            if width <= 0 or height <= 0 or width * height > MAX_IMAGE_PIXELS:
                raise SiteIntelligenceError(
                    "plan_image_dimensions_invalid",
                    "The selected image dimensions exceed the safe preview limit",
                    status_code=413,
                )
            if dpi is not None:
                raw_dpi = opened.info.get("dpi")
                try:
                    source_dpi = min(float(raw_dpi[0]), float(raw_dpi[1]))
                except (TypeError, ValueError, IndexError):
                    source_dpi = 0.0
                if source_dpi < dpi - 1:
                    raise SiteIntelligenceError(
                        "plan_image_dpi_unverified",
                        "A true 300 DPI preview requires the architectural source PDF or a verified 300 DPI image",
                        status_code=422,
                        context={"required_dpi": dpi},
                    )
            image = ImageOps.exif_transpose(opened)
            if max_dimension is not None:
                image.thumbnail((max_dimension, max_dimension), Image.Resampling.LANCZOS)
            image = image.convert("RGBA" if "A" in image.getbands() else "RGB")
            output = io.BytesIO()
            save_options: dict[str, Any] = {"format": "PNG", "compress_level": 6}
            if dpi is not None:
                save_options["dpi"] = (dpi, dpi)
            image.save(output, **save_options)
            return output.getvalue(), 1, int(image.width), int(image.height)
    except SiteIntelligenceError:
        raise
    except (UnidentifiedImageError, OSError, SyntaxError, ValueError):
        raise SiteIntelligenceError(
            "plan_render_failed",
            "The selected image could not be rendered",
            status_code=422,
        ) from None


def render_plan_preview(
    source: Path,
    *,
    page: int,
    max_dimension: int | None = None,
    dpi: int | None = None,
) -> PlanPreview:
    if page < 1:
        raise SiteIntelligenceError(
            "plan_page_out_of_range",
            "Plan pages start at 1",
            status_code=422,
        )
    if (max_dimension is None) == (dpi is None):
        raise SiteIntelligenceError(
            "plan_preview_resolution_invalid",
            "Choose exactly one plan preview resolution mode",
            status_code=422,
        )
    if max_dimension is not None and not MIN_PREVIEW_DIMENSION <= max_dimension <= MAX_PREVIEW_DIMENSION:
        raise SiteIntelligenceError(
            "plan_preview_dimension_invalid",
            f"Plan preview size must be {MIN_PREVIEW_DIMENSION} to {MAX_PREVIEW_DIMENSION} pixels",
            status_code=422,
        )
    if dpi is not None and not MIN_PREVIEW_DPI <= dpi <= MAX_PREVIEW_DPI:
        raise SiteIntelligenceError(
            "plan_preview_dpi_invalid",
            f"Plan preview density must be {MIN_PREVIEW_DPI} to {MAX_PREVIEW_DPI} DPI",
            status_code=422,
        )

    source_bytes, source_mtime_ns = _validate_source(source)
    if source.suffix.lower() == ".pdf":
        content, page_count, width, height = _render_pdf(
            source,
            page,
            max_dimension=max_dimension,
            dpi=dpi,
        )
    else:
        content, page_count, width, height = _render_image(
            source,
            page,
            max_dimension=max_dimension,
            dpi=dpi,
        )
    source_sha256 = _source_sha256(source)

    try:
        after = source.stat()
    except OSError:
        raise SiteIntelligenceError(
            "plan_source_changed",
            "The project plan changed while its preview was being prepared; try again",
            status_code=409,
            retryable=True,
        ) from None
    if after.st_size != source_bytes or after.st_mtime_ns != source_mtime_ns:
        raise SiteIntelligenceError(
            "plan_source_changed",
            "The project plan changed while its preview was being prepared; try again",
            status_code=409,
            retryable=True,
        )

    return PlanPreview(
        content=content,
        source_sha256=source_sha256,
        source_bytes=source_bytes,
        page=page,
        page_count=page_count,
        width=width,
        height=height,
        dpi=dpi,
    )
