"""FastAPI routes for the isolated TRT Site Intelligence contract."""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID, uuid4

from fastapi import APIRouter, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from starlette.concurrency import run_in_threadpool
from fastapi.routing import APIRoute
from pydantic import ValidationError

from .ai import AIJobCreate
from .errors import SiteIntelligenceError
from .lifecycle import (
    ObservationEventCreate,
    RepairCreate,
    RepairEvidenceCreate,
    VerificationCreate,
)
from .media import UploadCreate
from .media_bridge import CHUNK_BYTES
from .maps import (
    CalibrationCreate,
    ComponentCreate,
    MapLayerApprove,
    MapLayerCreate,
    RoofSectionCreate,
)
from .plans import render_plan_preview, resolve_project_plan_source
from .reports import ReportCreate
from .repository import OperationResult, payload_sha256
from .runtime import SiteIntelligenceRuntime
from .schemas import (
    ObservationCreate,
    ObservationEvidenceCreate,
    PinRevisionCreate,
    SyncOperation,
    SyncRequest,
    TrackPointBatch,
    WalkCreate,
    WalkEnd,
)


VIEW = "site_intelligence.view"
CAPTURE = "site_intelligence.capture"
CORRECT_PIN = "site_intelligence.correct_pin"
VERIFY = "site_intelligence.verify"
MANAGE_REPAIRS = "site_intelligence.manage_repairs"
PUBLISH_REPORT = "site_intelligence.publish_report"
MANAGE_LAYERS = "site_intelligence.manage_layers"


def _correlation_id(request: Request) -> str:
    supplied = str(request.headers.get("x-correlation-id") or "").strip()
    if supplied and len(supplied) <= 128 and supplied.replace("-", "").replace("_", "").isalnum():
        return supplied
    return str(uuid4())


def _error_response(request: Request, exc: SiteIntelligenceError) -> JSONResponse:
    correlation_id = getattr(request.state, "site_intelligence_correlation_id", _correlation_id(request))
    body: dict[str, Any] = {
        "error": {
            "code": exc.code,
            "message": exc.message,
            "retryable": exc.retryable,
            "correlation_id": correlation_id,
        }
    }
    if exc.context:
        body["error"]["context"] = exc.context
    return JSONResponse(
        body,
        status_code=exc.status_code,
        headers={"X-Correlation-ID": correlation_id},
    )


def _validation_fields(exc: RequestValidationError) -> list[dict[str, Any]]:
    """Return stable, JSON-safe details without echoing request values."""
    fields = []
    for error in exc.errors():
        fields.append({
            "field": ".".join(str(item) for item in error.get("loc") or []),
            "code": str(error.get("type") or "invalid"),
            "message": str(error.get("msg") or "Invalid value"),
        })
    return fields


class SiteIntelligenceRoute(APIRoute):
    """Give every route the same stable error envelope and correlation ID."""

    def get_route_handler(self):
        original = super().get_route_handler()

        async def handler(request: Request):
            request.state.site_intelligence_correlation_id = _correlation_id(request)
            try:
                response = await original(request)
            except SiteIntelligenceError as exc:
                return _error_response(request, exc)
            except RequestValidationError as exc:
                return _error_response(
                    request,
                    SiteIntelligenceError(
                        "invalid_request",
                        "One or more Site Intelligence fields are invalid",
                        status_code=422,
                        context={"fields": _validation_fields(exc)},
                    ),
                )
            response.headers["X-Correlation-ID"] = request.state.site_intelligence_correlation_id
            return response

        return handler


def _ok(request: Request, **values: Any) -> dict[str, Any]:
    return {
        "ok": True,
        "correlation_id": request.state.site_intelligence_correlation_id,
        **values,
    }


def _operation_payload(request: Request, name: str, result: OperationResult) -> dict[str, Any]:
    return _ok(
        request,
        **{name: result.value},
        idempotency="duplicate_same_payload" if result.duplicate else "applied",
    )


def _eligible_documents(payload: dict[str, Any]) -> list[dict[str, Any]]:
    documents = payload.get("documents") if isinstance(payload.get("documents"), dict) else payload
    supported = (".pdf", ".png", ".jpg", ".jpeg", ".webp")
    candidates: list[dict[str, Any]] = []
    for stage in documents.get("stages", []) if isinstance(documents, dict) else []:
        for group in stage.get("classes", []):
            if str(group.get("class") or "").startswith("site_intelligence_"):
                continue
            for file in group.get("files", []):
                if not str(file.get("name") or "").lower().endswith(supported):
                    continue
                candidates.append(
                    {
                        "name": file.get("name"),
                        "path": file.get("path"),
                        "relative_path": file.get("relative_path"),
                        "bytes": file.get("bytes"),
                        "modified_at": file.get("modified_at"),
                        "stage_code": stage.get("code"),
                        "stage_label": stage.get("label"),
                        "document_class": group.get("class"),
                        "document_class_label": group.get("label"),
                        "origin": group.get("origin"),
                    }
                )
    candidates.sort(
        key=lambda item: (
            0 if any(word in str(item.get("name") or "").lower() for word in ("roof", "site", "aerial", "plan", "eagle", "drone")) else 1,
            str(item.get("name") or "").lower(),
        )
    )
    return candidates


def _parse_operation(operation: SyncOperation, device_installation_id: UUID):
    payload = dict(operation.payload)
    payload["client_operation_id"] = str(operation.client_operation_id)
    if operation.type == "start_walk":
        payload.setdefault("device_installation_id", str(device_installation_id))
        return WalkCreate.model_validate(payload)
    if operation.type == "append_track_points":
        walk_id = payload.pop("walk_id")
        return UUID(str(walk_id)), TrackPointBatch.model_validate(payload)
    if operation.type == "end_walk":
        walk_id = payload.pop("walk_id")
        return UUID(str(walk_id)), WalkEnd.model_validate(payload)
    if operation.type == "create_observation":
        return ObservationCreate.model_validate(payload)
    if operation.type == "append_pin_revision":
        observation_id = payload.pop("observation_id")
        return UUID(str(observation_id)), PinRevisionCreate.model_validate(payload)
    if operation.type == "attach_observation_evidence":
        observation_id = payload.pop("observation_id")
        return UUID(str(observation_id)), ObservationEvidenceCreate.model_validate(payload)
    raise ValueError(f"unsupported operation type {operation.type}")


def create_router(runtime: SiteIntelligenceRuntime) -> APIRouter:
    router = APIRouter(
        prefix="/api/batcher/projects/{project_id}/site-intelligence",
        tags=["site-intelligence"],
        route_class=SiteIntelligenceRoute,
    )

    @router.get("/bootstrap")
    def bootstrap(project_id: str, request: Request) -> dict[str, Any]:
        project, actor = runtime.context(request, project_id, VIEW, allow_disabled=True)
        enabled = runtime.project_enabled(project_id)
        active = runtime.repository.active_walk(project_id, actor.user) if enabled else None
        map_context = {"sites": [], "map_layers": [], "roof_sections": [], "components": []}
        if enabled and runtime.map_coordinator is not None:
            raw_context = runtime.map_coordinator.repository.list_context(project_id)
            map_context = {
                **raw_context,
                "map_layers": [
                    runtime.map_coordinator.get_layer(project_id, layer["map_layer_id"])
                    for layer in raw_context.get("map_layers", [])
                ],
            }
        return _ok(
            request,
            enabled=enabled,
            project={
                "project_id": project_id,
                "project_name": project.get("project_name") or project_id,
                "address": project.get("address"),
                "roofing_type": "commercial",
            },
            actor=actor.model_dump(mode="json"),
            active_walk=active,
            **map_context,
            limits={
                "max_sync_operations": runtime.max_sync_operations,
                "max_track_points_per_batch": runtime.max_track_points_per_batch,
            },
            readiness=runtime.readiness,
            feature_flags={
                "server_sync": enabled,
                "media_upload": bool(enabled and runtime.media_coordinator is not None),
                "secure_local_vault": True,
                "plan_preview": True,
                "project_plan_discovery": bool(runtime.plan_discovery_lookup),
                "map_registration": bool(enabled and runtime.map_coordinator is not None),
                "ai": bool(enabled and runtime.ai_coordinator is not None),
                "reports": bool(enabled and runtime.report_coordinator is not None),
                "can_activate": bool(runtime.enabled and actor.role in {'admin','super_admin'}
                                     and callable(getattr(runtime.repository, 'activate_project', None))),
            },
        )

    @router.post('/activate')
    def activate_project(project_id: str, request: Request):
        project, actor = runtime.context(request, project_id, MANAGE_LAYERS, allow_disabled=True)
        if actor.role not in {'admin','super_admin'}:
            raise SiteIntelligenceError('administrator_required','An administrator must enable site walks for this project',403)
        if not runtime.enabled or not callable(getattr(runtime.repository,'activate_project',None)):
            raise SiteIntelligenceError('storage_not_ready','Site Intelligence storage is not ready',503)
        runtime.repository.ensure_project_binding(project_id, project, actor)
        activation = runtime.repository.activate_project(project_id, actor)
        runtime.audit(request,project_id,actor,'site_walks_enabled','project',project_id,after=activation)
        return _ok(request, activation=activation)

    @router.get("/health")
    def health(project_id: str, request: Request) -> dict[str, Any]:
        runtime.context(request, project_id, VIEW, allow_disabled=True)
        return _ok(request, health=runtime.health())

    @router.get("/project-documents")
    def project_documents(
        project_id: str,
        request: Request,
        eligible_map_sources: bool = Query(default=True),
    ) -> dict[str, Any]:
        runtime.context(request, project_id, VIEW, allow_disabled=True)
        payload = runtime.document_lookup(project_id)
        return _ok(
            request,
            eligible_map_sources=_eligible_documents(payload) if eligible_map_sources else [],
            documents=payload if not eligible_map_sources else None,
        )

    @router.get("/plan-discovery")
    def plan_discovery(project_id: str, request: Request) -> dict[str, Any]:
        """Recommend one exact Project Milestones document/page, read-only.

        A recommendation is never an approval.  The browser may preview the
        returned page, but capture stays locked until the normal named-human
        map-layer approval receipt exists.
        """

        runtime.context(request, project_id, VIEW, allow_disabled=True)
        if runtime.plan_discovery_lookup is None:
            return _ok(
                request,
                candidate=None,
                candidates=[],
                reason="project_plan_discovery_not_configured",
            )
        result = runtime.plan_discovery_lookup(project_id)
        return _ok(
            request,
            candidate=result.get("candidate"),
            candidates=result.get("candidates") or [],
            reason=str(result.get("reason") or ""),
        )

    @router.get("/plan-preview")
    def plan_preview(
        project_id: str,
        request: Request,
        path: str = Query(min_length=1, max_length=4096),
        page: int = Query(default=1, ge=1, le=10_000),
        dpi: int = Query(default=300, ge=300, le=300),
        max_dimension: int | None = Query(default=None, ge=640, le=4096),
    ) -> Response:
        runtime.context(request, project_id, VIEW, allow_disabled=True)
        documents = runtime.document_lookup(project_id)
        source = resolve_project_plan_source(documents, path)
        preview = render_plan_preview(
            source,
            page=page,
            max_dimension=max_dimension,
            dpi=None if max_dimension is not None else dpi,
        )
        resolution_key = f"d{max_dimension}" if max_dimension is not None else f"r{dpi}"
        etag = f'"{preview.source_sha256}-p{preview.page}-{resolution_key}"'
        filename_resolution = f"{preview.dpi}dpi" if preview.dpi is not None else f"{max_dimension}px"
        return Response(
            content=preview.content,
            media_type="image/png",
            headers={
                "Cache-Control": "private, no-store",
                "Content-Disposition": (
                    f'inline; filename="plan-preview-page-{preview.page}-{filename_resolution}.png"'
                ),
                "Cross-Origin-Resource-Policy": "same-origin",
                "ETag": etag,
                "X-Content-Type-Options": "nosniff",
                "X-TRT-Source-SHA256": preview.source_sha256,
                "X-TRT-Source-Bytes": str(preview.source_bytes),
                "X-TRT-Source-Page": str(preview.page),
                "X-TRT-Source-Page-Count": str(preview.page_count),
                "X-TRT-Preview-Width": str(preview.width),
                "X-TRT-Preview-Height": str(preview.height),
                "X-TRT-Preview-DPI": str(preview.dpi or ""),
            },
        )

    @router.post("/map-layers", status_code=202)
    def create_map_layer(
        project_id: str,
        body: MapLayerCreate,
        request: Request,
    ) -> dict[str, Any]:
        _project, actor = runtime.context(request, project_id, MANAGE_LAYERS)
        if runtime.map_coordinator is None:
            raise SiteIntelligenceError(
                "site_intelligence_maps_unavailable",
                "Private map derivative storage is not configured",
                status_code=503,
            )
        result = runtime.map_coordinator.enqueue(project_id, actor.user, body)
        return _ok(request, **result)

    @router.get("/map-layers/{layer_id}")
    def get_map_layer(
        project_id: str,
        layer_id: UUID,
        request: Request,
    ) -> dict[str, Any]:
        runtime.context(request, project_id, VIEW)
        if runtime.map_coordinator is None:
            raise SiteIntelligenceError(
                "site_intelligence_maps_unavailable",
                "Private map derivative storage is not configured",
                status_code=503,
            )
        return _ok(request, map_layer=runtime.map_coordinator.get_layer(project_id, layer_id))

    @router.post("/map-layers/{layer_id}/calibration", status_code=201)
    def calibrate_map_layer(
        project_id: str,
        layer_id: UUID,
        body: CalibrationCreate,
        request: Request,
    ) -> dict[str, Any]:
        _project, actor = runtime.context(request, project_id, MANAGE_LAYERS)
        if runtime.map_coordinator is None:
            raise SiteIntelligenceError(
                "site_intelligence_maps_unavailable",
                "Map registration is not configured",
                status_code=503,
            )
        result = runtime.map_coordinator.repository.save_calibration(
            project_id, layer_id, actor.user, body
        )
        return _ok(request, **result)

    @router.post("/map-layers/{layer_id}/approve")
    def approve_map_layer(
        project_id: str,
        layer_id: UUID,
        body: MapLayerApprove,
        request: Request,
    ) -> dict[str, Any]:
        _project, actor = runtime.context(request, project_id, MANAGE_LAYERS)
        if runtime.map_coordinator is None:
            raise SiteIntelligenceError(
                "site_intelligence_maps_unavailable",
                "Map registration is not configured",
                status_code=503,
            )
        result = runtime.map_coordinator.repository.approve_layer(
            project_id, layer_id, actor.user, body
        )
        runtime.audit(
            request, project_id, actor, "map_layer_approved", "map_layer", str(layer_id),
            after=result.get("map_layer"),
            context={"operation_id": str(body.client_operation_id)},
        )
        return _ok(request, **result)

    @router.post("/roof-sections", status_code=201)
    def create_roof_section(
        project_id: str,
        body: RoofSectionCreate,
        request: Request,
    ) -> dict[str, Any]:
        _project, actor = runtime.context(request, project_id, MANAGE_LAYERS)
        if runtime.map_coordinator is None:
            raise SiteIntelligenceError(
                "site_intelligence_maps_unavailable",
                "Map geometry storage is not configured",
                status_code=503,
            )
        result = runtime.map_coordinator.repository.create_roof_section(
            project_id, actor.user, body
        )
        return _ok(request, **result)

    @router.post("/components", status_code=201)
    def create_component(
        project_id: str,
        body: ComponentCreate,
        request: Request,
    ) -> dict[str, Any]:
        _project, actor = runtime.context(request, project_id, MANAGE_LAYERS)
        if runtime.map_coordinator is None:
            raise SiteIntelligenceError(
                "site_intelligence_maps_unavailable",
                "Map geometry storage is not configured",
                status_code=503,
            )
        result = runtime.map_coordinator.repository.create_component(
            project_id, actor.user, body
        )
        return _ok(request, **result)

    @router.post("/walks", status_code=201)
    def start_walk(project_id: str, body: WalkCreate, request: Request) -> dict[str, Any]:
        _project, actor = runtime.context(request, project_id, CAPTURE)
        result = runtime.repository.start_walk(project_id, actor, body)
        return _operation_payload(request, "walk", result)

    @router.get("/walks/{walk_id}")
    def get_walk(project_id: str, walk_id: UUID, request: Request) -> dict[str, Any]:
        runtime.context(request, project_id, VIEW)
        return _ok(request, walk=runtime.repository.get_walk(project_id, walk_id))

    @router.post("/walks/{walk_id}/track-points:batch")
    def append_track_points(
        project_id: str,
        walk_id: UUID,
        body: TrackPointBatch,
        request: Request,
    ) -> dict[str, Any]:
        if len(body.points) > runtime.max_track_points_per_batch:
            raise SiteIntelligenceError(
                "track_batch_too_large",
                f"Send at most {runtime.max_track_points_per_batch} GPS points per batch",
                status_code=413,
            )
        _project, actor = runtime.context(request, project_id, CAPTURE)
        result = runtime.repository.append_track_points(project_id, walk_id, actor, body)
        return _operation_payload(request, "track", result)

    @router.post("/walks/{walk_id}:end")
    def end_walk(
        project_id: str,
        walk_id: UUID,
        body: WalkEnd,
        request: Request,
    ) -> dict[str, Any]:
        _project, actor = runtime.context(request, project_id, CAPTURE)
        result = runtime.repository.end_walk(project_id, walk_id, actor, body)
        return _operation_payload(request, "walk", result)

    @router.post("/observations", status_code=201)
    def create_observation(
        project_id: str,
        body: ObservationCreate,
        request: Request,
    ) -> dict[str, Any]:
        _project, actor = runtime.context(request, project_id, CAPTURE)
        result = runtime.repository.create_observation(project_id, actor, body)
        runtime.audit(
            request, project_id, actor, "observation_created", "observation",
            str(result.value.get("observation_id") or body.observation_id),
            after=result.value,
            context={"duplicate": result.duplicate},
        )
        return _operation_payload(request, "observation", result)

    @router.get("/observations")
    def list_observations(
        project_id: str,
        request: Request,
        walk_id: UUID | None = None,
        roof_section_id: UUID | None = None,
        status: str | None = Query(default=None, max_length=80),
        category: str | None = Query(default=None, max_length=80),
        severity: str | None = Query(default=None, max_length=80),
        captured_after: datetime | None = None,
        captured_before: datetime | None = None,
        assignee: str | None = Query(default=None, max_length=240),
        near_component_id: UUID | None = None,
        radius_meters: float | None = Query(default=None, gt=0, le=50_000),
        radius_feet: float | None = Query(default=None, gt=0, le=164_042),
    ) -> dict[str, Any]:
        _project, actor = runtime.context(request, project_id, VIEW)
        if near_component_id and (radius_meters is None) == (radius_feet is None):
            raise SiteIntelligenceError(
                "spatial_radius_required",
                "Choose exactly one meter or foot radius for component proximity",
                status_code=422,
            )
        if not near_component_id and (radius_meters is not None or radius_feet is not None):
            raise SiteIntelligenceError(
                "spatial_component_required",
                "A physical radius must name a component anchor",
                status_code=422,
            )
        observations = runtime.repository.list_observations(
            project_id,
            walk_id=walk_id,
            roof_section_id=roof_section_id,
            status=status,
            category=category,
            severity=severity,
            captured_after=captured_after,
            captured_before=captured_before,
            assignee=assignee,
            near_component_id=near_component_id,
            radius_meters=(radius_meters if radius_meters is not None else (radius_feet * 0.3048 if radius_feet is not None else None)),
        )
        runtime.audit(
            request, project_id, actor, "observations_viewed", "observation_collection",
            str(walk_id or project_id),
            after={"count": len(observations)},
            context={
                "filtered": any(value is not None for value in (
                    walk_id, roof_section_id, status, category, severity,
                    captured_after, captured_before, assignee, near_component_id,
                    radius_meters, radius_feet,
                )),
            },
        )
        return _ok(request, observations=observations, count=len(observations))

    @router.get("/observations/{observation_id}")
    def get_observation(
        project_id: str,
        observation_id: UUID,
        request: Request,
    ) -> dict[str, Any]:
        _project, actor = runtime.context(request, project_id, VIEW)
        observation = runtime.repository.get_observation(project_id, observation_id)
        runtime.audit(
            request, project_id, actor, "observation_viewed", "observation",
            str(observation_id), after=observation,
        )
        return _ok(request, observation=observation)

    @router.post("/observations/{observation_id}/pin-revisions", status_code=201)
    def append_pin_revision(
        project_id: str,
        observation_id: UUID,
        body: PinRevisionCreate,
        request: Request,
    ) -> dict[str, Any]:
        _project, actor = runtime.context(request, project_id, CORRECT_PIN)
        result = runtime.repository.append_pin_revision(project_id, observation_id, actor, body)
        return _operation_payload(request, "observation", result)

    @router.post("/observations/{observation_id}/evidence", status_code=201)
    def attach_observation_evidence(
        project_id: str,
        observation_id: UUID,
        body: ObservationEvidenceCreate,
        request: Request,
    ) -> dict[str, Any]:
        _project, actor = runtime.context(request, project_id, CAPTURE)
        result = runtime.repository.attach_observation_evidence(
            project_id, observation_id, actor, body
        )
        return _operation_payload(request, "observation", result)

    @router.post("/observations/{observation_id}/verifications", status_code=201)
    def append_verification(
        project_id: str,
        observation_id: UUID,
        body: VerificationCreate,
        request: Request,
    ) -> dict[str, Any]:
        _project, actor = runtime.context(request, project_id, VERIFY)
        result = runtime.repository.append_verification(project_id, observation_id, actor, body)
        runtime.audit(
            request, project_id, actor, "ai_draft_reviewed", "observation",
            str(observation_id), after=result.value,
            context={
                "decision": body.decision,
                "ai_interpretation_id": str(body.ai_interpretation_id),
                "duplicate": result.duplicate,
            },
        )
        return _operation_payload(request, "observation", result)

    @router.post("/observations/{observation_id}/ai-jobs", status_code=202)
    def create_ai_job(
        project_id: str,
        observation_id: UUID,
        body: AIJobCreate,
        request: Request,
    ) -> dict[str, Any]:
        _project, actor = runtime.context(request, project_id, CAPTURE)
        if runtime.ai_coordinator is None:
            raise SiteIntelligenceError(
                "site_intelligence_ai_unavailable",
                "AI draft processing is not approved or configured",
                status_code=503,
            )
        job = runtime.ai_coordinator.enqueue(
            project_id,
            observation_id,
            actor.user,
            body,
        )
        runtime.audit(
            request, project_id, actor, "ai_draft_requested", "ai_job",
            str(job["job_id"]), after=job,
            context={"observation_id": str(observation_id), "evidence_count": len(body.evidence_ids)},
        )
        return _ok(request, ai_job=job)

    @router.get("/ai-jobs/{job_id}")
    def get_ai_job(
        project_id: str,
        job_id: UUID,
        request: Request,
    ) -> dict[str, Any]:
        runtime.context(request, project_id, VIEW)
        if runtime.ai_coordinator is None:
            raise SiteIntelligenceError(
                "site_intelligence_ai_unavailable",
                "AI draft processing is not approved or configured",
                status_code=503,
            )
        return _ok(request, ai_job=runtime.ai_coordinator.get(project_id, job_id))

    @router.post("/observations/{observation_id}/repairs", status_code=201)
    def create_repair(
        project_id: str,
        observation_id: UUID,
        body: RepairCreate,
        request: Request,
    ) -> dict[str, Any]:
        _project, actor = runtime.context(request, project_id, MANAGE_REPAIRS)
        result = runtime.repository.create_repair(project_id, observation_id, actor, body)
        runtime.audit(
            request, project_id, actor, "work_order_linked", "repair",
            str(body.repair_id), after=result.value,
            context={"observation_id": str(observation_id), "duplicate": result.duplicate},
        )
        return _operation_payload(request, "observation", result)

    @router.post("/repairs/{repair_id}/evidence", status_code=201)
    def append_repair_evidence(
        project_id: str,
        repair_id: UUID,
        body: RepairEvidenceCreate,
        request: Request,
    ) -> dict[str, Any]:
        _project, actor = runtime.context(request, project_id, MANAGE_REPAIRS)
        result = runtime.repository.append_repair_evidence(project_id, repair_id, actor, body)
        runtime.audit(
            request, project_id, actor, "repair_evidence_linked", "repair",
            str(repair_id), after=result.value,
            context={
                "phase": body.phase,
                "evidence_count": len(body.evidence_ids),
                "duplicate": result.duplicate,
            },
        )
        return _operation_payload(request, "repair_evidence", result)

    @router.post("/observations/{observation_id}/events", status_code=201)
    def append_observation_event(
        project_id: str,
        observation_id: UUID,
        body: ObservationEventCreate,
        request: Request,
    ) -> dict[str, Any]:
        capability = VERIFY if body.event_type in {"qa_passed", "qa_failed", "closed"} else MANAGE_REPAIRS
        _project, actor = runtime.context(request, project_id, capability)
        result = runtime.repository.append_observation_event(project_id, observation_id, actor, body)
        runtime.audit(
            request, project_id, actor, "observation_lifecycle_event", "observation",
            str(observation_id), after=result.value,
            context={"event_type": body.event_type, "duplicate": result.duplicate},
        )
        return _operation_payload(request, "observation", result)

    @router.post("/uploads", status_code=201)
    def create_upload(
        project_id: str,
        body: UploadCreate,
        request: Request,
    ) -> dict[str, Any]:
        _project, actor = runtime.context(request, project_id, CAPTURE)
        if runtime.media_coordinator is None:
            raise SiteIntelligenceError(
                "site_intelligence_media_unavailable",
                "Private Site Intelligence media storage is not configured",
                status_code=503,
            )
        session = runtime.media_coordinator.create_upload(project_id, actor.user, body)
        if runtime.media_bridge is not None and session['status'] != 'verified':
            session['upload'] = {
                'protocol': 'trt-chunks-v1', 'method': 'PUT', 'chunk_bytes': CHUNK_BYTES,
                'url': f'{request.url.path}/{session["upload_id"]}/chunks',
            }
        return _ok(request, upload_session=session)

    @router.get('/uploads/{upload_id}/chunks')
    def upload_chunks_status(project_id: str, upload_id: UUID, request: Request):
        _project, actor = runtime.context(request, project_id, CAPTURE)
        if runtime.media_bridge is None:
            raise SiteIntelligenceError('transport_unavailable', 'Resumable upload is unavailable', 503)
        return _ok(request, **runtime.media_bridge.status(project_id, upload_id, actor.user))

    @router.put('/uploads/{upload_id}/chunks/{index}')
    async def upload_chunk(project_id: str, upload_id: UUID, index: int, request: Request):
        _project, actor = runtime.context(request, project_id, CAPTURE)
        if runtime.media_bridge is None:
            raise SiteIntelligenceError('transport_unavailable', 'Resumable upload is unavailable', 503)
        await run_in_threadpool(runtime.media_bridge.session, project_id, upload_id, actor.user)
        body = bytearray()
        async for chunk in request.stream():
            body.extend(chunk)
            if len(body) > CHUNK_BYTES:
                raise SiteIntelligenceError('chunk_too_large', 'Send at most 8 MiB per chunk', 413)
        receipt = await run_in_threadpool(runtime.media_bridge.put_chunk, project_id, upload_id, actor.user, index, bytes(body))
        return _ok(request, chunk=receipt)

    @router.get('/observations/{observation_id}/evidence')
    def observation_evidence(project_id: str, observation_id: UUID, request: Request):
        runtime.context(request, project_id, VIEW)
        observation = runtime.repository.get_observation(project_id, observation_id)
        if runtime.media_coordinator is None:
            raise SiteIntelligenceError('media_unavailable', 'Evidence storage is unavailable', 503)
        evidence = []
        for evidence_id in observation.get('evidence_ids', []):
            item = runtime.media_coordinator.sessions.get_evidence(project_id, evidence_id)
            item.pop('object_key', None)
            evidence.append(item)
        return _ok(request, evidence=evidence)

    @router.get('/evidence/{evidence_id}/content')
    def evidence_content(project_id: str, evidence_id: UUID, request: Request):
        _project, actor = runtime.context(request, project_id, VIEW)
        if runtime.media_coordinator is None:
            raise SiteIntelligenceError('media_unavailable', 'Evidence storage is unavailable', 503)
        item = runtime.media_coordinator.sessions.get_evidence(project_id, evidence_id)
        source = runtime.media_coordinator.store.open_evidence(item['object_key'], request.headers.get('range'))
        stream = source['Body']
        def chunks():
            try:
                while data := stream.read(1024 * 1024):
                    yield data
            finally:
                stream.close()
        headers = {'Cache-Control': 'private, no-store', 'X-Content-Type-Options': 'nosniff',
                   'Accept-Ranges': 'bytes', 'Content-Length': str(source['ContentLength'])}
        if source.get('ContentRange'):
            headers['Content-Range'] = source['ContentRange']
        runtime.audit(request, project_id, actor, 'evidence_accessed', 'evidence', str(evidence_id))
        return StreamingResponse(chunks(), media_type=item['mime_type'],
                                 status_code=206 if source.get('ContentRange') else 200, headers=headers)

    @router.post("/uploads/{upload_id}:complete")
    def complete_upload(
        project_id: str,
        upload_id: UUID,
        request: Request,
    ) -> dict[str, Any]:
        _project, actor = runtime.context(request, project_id, CAPTURE)
        if runtime.media_coordinator is None:
            raise SiteIntelligenceError(
                "site_intelligence_media_unavailable",
                "Private Site Intelligence media storage is not configured",
                status_code=503,
            )
        evidence = (runtime.media_bridge.complete(project_id, upload_id, actor.user)
                    if runtime.media_bridge is not None
                    else runtime.media_coordinator.complete_upload(project_id, upload_id))
        runtime.audit(
            request, project_id, actor, "evidence_upload_verified", "evidence",
            str(evidence.get("evidence_id") or upload_id), after=evidence,
            context={"upload_id": str(upload_id)},
        )
        return _ok(request, evidence=evidence)

    @router.post("/reports", status_code=202)
    def create_report(
        project_id: str,
        body: ReportCreate,
        request: Request,
    ) -> dict[str, Any]:
        project, actor = runtime.context(request, project_id, PUBLISH_REPORT)
        if runtime.report_coordinator is None:
            raise SiteIntelligenceError(
                "site_intelligence_reports_unavailable",
                "Site Intelligence report publishing is not configured",
                status_code=503,
            )
        job = runtime.report_coordinator.enqueue(project_id, project, actor, body)
        runtime.audit(
            request, project_id, actor, "report_publish_requested", "report",
            str(body.report_id), after=job,
            context={
                "report_type": body.report_type,
                "walk_id": str(body.walk_id),
                "observation_count": len(body.observation_ids),
            },
        )
        return _ok(request, report=job)

    @router.get("/reports/{report_id}")
    def get_report(
        project_id: str,
        report_id: UUID,
        request: Request,
    ) -> dict[str, Any]:
        _project, actor = runtime.context(request, project_id, VIEW)
        if runtime.report_coordinator is None:
            raise SiteIntelligenceError(
                "site_intelligence_reports_unavailable",
                "Site Intelligence report publishing is not configured",
                status_code=503,
            )
        return _ok(request, report=runtime.report_coordinator.get(project_id, report_id))

    @router.get("/reports/{report_id}/document")
    def get_report_document(
        project_id: str,
        report_id: UUID,
        request: Request,
    ) -> FileResponse:
        _project, actor = runtime.context(request, project_id, VIEW)
        if runtime.report_coordinator is None:
            raise SiteIntelligenceError(
                "site_intelligence_reports_unavailable",
                "Site Intelligence report publishing is not configured",
                status_code=503,
            )
        path = runtime.report_coordinator.document(project_id, report_id)
        runtime.audit(
            request, project_id, actor, "report_document_accessed", "report",
            str(report_id), context={"media_type": "application/pdf"},
        )
        return FileResponse(
            path=str(path),
            filename=path.name,
            media_type="application/pdf",
            headers={
                "Cache-Control": "private, no-store",
                "X-Content-Type-Options": "nosniff",
            },
        )

    @router.post("/sync", status_code=207)
    def sync(
        project_id: str,
        body: SyncRequest,
        request: Request,
        response: Response,
    ) -> dict[str, Any]:
        if len(body.operations) > runtime.max_sync_operations:
            raise SiteIntelligenceError(
                "sync_batch_too_large",
                f"Send at most {runtime.max_sync_operations} operations per sync",
                status_code=413,
            )
        _project, actor = runtime.context(request, project_id, CAPTURE)
        receipts: list[dict[str, Any]] = []
        states: dict[str, str] = {}
        conflict = False
        for operation in body.operations:
            operation_id = str(operation.client_operation_id)
            missing = []
            for dependency in operation.depends_on:
                dependency_id = str(dependency)
                batch_state = states.get(dependency_id)
                if batch_state in {"applied", "duplicate_same_payload"}:
                    continue
                # Mobile clients stop resending acknowledged ancestors. A
                # dependency omitted from this batch is satisfied only when
                # the persistent idempotency ledger says it already applied.
                if batch_state is None and runtime.repository.operation_applied(
                    project_id, dependency_id
                ):
                    continue
                missing.append(dependency_id)
            if missing:
                state = "blocked_dependency"
                receipt = {
                    "client_operation_id": operation_id,
                    "state": state,
                    "blocked_by": missing,
                }
                receipts.append(receipt)
                states[operation_id] = state
                continue
            if payload_sha256(operation.payload) != operation.payload_sha256:
                state = "permanent_error"
                receipt = {
                    "client_operation_id": operation_id,
                    "state": state,
                    "error": {"code": "payload_hash_mismatch", "retryable": False},
                }
                receipts.append(receipt)
                states[operation_id] = state
                continue
            try:
                parsed = _parse_operation(operation, body.device_installation_id)
                if operation.type == "start_walk":
                    result = runtime.repository.start_walk(project_id, actor, parsed)
                elif operation.type == "append_track_points":
                    walk_id, parsed_body = parsed
                    result = runtime.repository.append_track_points(project_id, walk_id, actor, parsed_body)
                elif operation.type == "end_walk":
                    walk_id, parsed_body = parsed
                    result = runtime.repository.end_walk(project_id, walk_id, actor, parsed_body)
                elif operation.type == "create_observation":
                    result = runtime.repository.create_observation(project_id, actor, parsed)
                elif operation.type == "attach_observation_evidence":
                    observation_id, parsed_body = parsed
                    result = runtime.repository.attach_observation_evidence(
                        project_id, observation_id, actor, parsed_body
                    )
                else:
                    observation_id, parsed_body = parsed
                    result = runtime.repository.append_pin_revision(project_id, observation_id, actor, parsed_body)
                state = "duplicate_same_payload" if result.duplicate else "applied"
                receipt = {
                    "client_operation_id": operation_id,
                    "state": state,
                    "resource": result.value,
                }
            except (ValidationError, ValueError, KeyError) as exc:
                state = "permanent_error"
                receipt = {
                    "client_operation_id": operation_id,
                    "state": state,
                    "error": {"code": "invalid_operation_payload", "retryable": False},
                }
            except SiteIntelligenceError as exc:
                state = "retryable_error" if exc.retryable else "permanent_error"
                conflict = conflict or exc.code == "idempotency_conflict"
                receipt = {
                    "client_operation_id": operation_id,
                    "state": state,
                    "error": {
                        "code": exc.code,
                        "message": exc.message,
                        "retryable": exc.retryable,
                    },
                }
            receipts.append(receipt)
            states[operation_id] = state
        if conflict:
            response.status_code = 409
        runtime.audit(
            request, project_id, actor, "field_sync_batch_processed", "device_installation",
            str(body.device_installation_id), after={"receipts": receipts},
            context={
                "operation_count": len(body.operations),
                "states": {
                    selected: sum(1 for value in states.values() if value == selected)
                    for selected in sorted(set(states.values()))
                },
            },
        )
        return _ok(request, receipts=receipts)

    return router
