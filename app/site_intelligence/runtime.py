"""Mission Control authority adapter for the isolated Site Intelligence router."""

from __future__ import annotations

from dataclasses import dataclass
import logging
from threading import Event, Thread
from typing import Any, Callable

from fastapi import Request

from .errors import SiteIntelligenceError, not_found
from .repository import SiteIntelligenceRepository
from .schemas import Actor


ProjectLookup = Callable[[str], dict[str, Any] | None]
ActorLookup = Callable[[Request], Actor | None]
ProjectAuthorization = Callable[[dict[str, Any], Actor, str], bool]
DocumentLookup = Callable[[str], dict[str, Any]]
PlanDiscoveryLookup = Callable[[str], dict[str, Any]]
LOGGER = logging.getLogger(__name__)


class SiteIntelligenceJobSupervisor:
    """Small durable-queue poller; correctness stays in repository claims."""

    def __init__(self, components: tuple[Any, ...], *, interval_seconds: int = 5) -> None:
        self.components = tuple(component for component in components if component is not None)
        self.interval_seconds = max(1, min(int(interval_seconds), 60))
        self._stop = Event()
        self._thread = Thread(target=self._run, name="trt-si-job-supervisor", daemon=True)
        self._thread.start()

    def _run(self) -> None:
        while not self._stop.wait(self.interval_seconds):
            for component in self.components:
                resume = getattr(component, "resume_pending", None)
                if not callable(resume):
                    continue
                try:
                    resume(limit=100)
                except Exception:
                    LOGGER.exception("Site Intelligence durable job poll failed")

    def assert_ready(self) -> dict[str, bool]:
        if self._stop.is_set() or not self._thread.is_alive():
            raise RuntimeError("Site Intelligence job supervisor is not running")
        return {"running": True}

    def close(self) -> None:
        self._stop.set()
        if self._thread.is_alive():
            self._thread.join(timeout=2)


@dataclass(slots=True)
class SiteIntelligenceRuntime:
    repository: SiteIntelligenceRepository
    project_lookup: ProjectLookup
    actor_lookup: ActorLookup
    authorize_project: ProjectAuthorization
    document_lookup: DocumentLookup
    plan_discovery_lookup: PlanDiscoveryLookup | None = None
    media_coordinator: Any | None = None
    media_bridge: Any | None = None
    map_coordinator: Any | None = None
    ai_coordinator: Any | None = None
    report_coordinator: Any | None = None
    job_supervisor: SiteIntelligenceJobSupervisor | None = None
    enabled: bool = False
    pilot_project_ids: frozenset[str] = frozenset()
    readiness: dict[str, Any] | None = None
    max_sync_operations: int = 100
    max_track_points_per_batch: int = 500

    def health(self) -> dict[str, Any]:
        configured = dict(self.readiness or {})
        checks: dict[str, Any] = {}
        components = {
            "postgres_postgis": self.repository,
            "object_storage": getattr(self.media_coordinator, "store", None)
                or getattr(self.map_coordinator, "object_store", None),
            "map_worker": getattr(self.map_coordinator, "repository", None),
            "ai_worker": getattr(self.ai_coordinator, "repository", None),
            "report_worker": getattr(self.report_coordinator, "repository", None),
            "job_supervisor": self.job_supervisor,
        }
        for name, component in components.items():
            if component is None:
                checks[name] = {"configured": False, "ready": False}
                continue
            probe = getattr(component, "assert_ready", None)
            if not callable(probe):
                checks[name] = {"configured": True, "ready": True}
                continue
            try:
                details = probe()
                # Readiness responses deliberately omit endpoints, paths, and
                # database names so the project API never becomes a config leak.
                checks[name] = {
                    "configured": True,
                    "ready": True,
                    "details": {
                        key: value
                        for key, value in dict(details or {}).items()
                        if isinstance(value, bool)
                    },
                }
            except Exception:
                checks[name] = {"configured": True, "ready": False}
        return {
            "enabled": self.enabled,
            "pilot_project_count": len(self.pilot_project_ids),
            "configuration": configured,
            "checks": checks,
        }

    def close(self) -> None:
        closed: set[int] = set()
        for component in (
            self.job_supervisor,
            self.ai_coordinator,
            self.report_coordinator,
            self.map_coordinator,
            self.media_coordinator,
            self.repository,
        ):
            close = getattr(component, "close", None)
            if component is None or id(component) in closed or not callable(close):
                continue
            closed.add(id(component))
            try:
                close()
            except Exception:
                pass

    def audit(
        self,
        request: Request,
        project_id: str,
        actor: Actor | str,
        action: str,
        resource_type: str,
        resource_id: str,
        *,
        before: Any | None = None,
        after: Any | None = None,
        context: dict[str, Any] | None = None,
    ) -> None:
        recorder = getattr(self.repository, "record_audit", None)
        if not callable(recorder):
            if self.enabled:
                raise RuntimeError("Site Intelligence audit logging is unavailable")
            return
        recorder(
            project_id,
            actor=actor.user if isinstance(actor, Actor) else str(actor),
            action=action,
            resource_type=resource_type,
            resource_id=str(resource_id),
            correlation_id=str(
                getattr(request.state, "site_intelligence_correlation_id", "unavailable")
            ),
            before=before,
            after=after,
            context=context,
        )

    def project_enabled(self, project_id: str) -> bool:
        if not self.enabled:
            return False
        if not self.pilot_project_ids or project_id in self.pilot_project_ids:
            return True
        lookup = getattr(self.repository, 'project_activation', None)
        return bool(callable(lookup) and lookup(project_id))

    def context(
        self,
        request: Request,
        project_id: str,
        capability: str,
        *,
        allow_disabled: bool = False,
    ) -> tuple[dict[str, Any], Actor]:
        actor = self.actor_lookup(request)
        if actor is None:
            raise SiteIntelligenceError(
                "authentication_required",
                "Sign in to use TRT Site Intelligence",
                status_code=401,
            )
        project = self.project_lookup(project_id)
        if not project or str(project.get("roofing_type") or "").strip().lower() != "commercial":
            raise not_found("Commercial project")
        if capability not in actor.capabilities:
            raise SiteIntelligenceError(
                "capability_required",
                "Your account is not allowed to perform this Site Intelligence action",
                status_code=403,
                context={"required_capability": capability},
            )
        if not self.authorize_project(project, actor, capability):
            raise not_found("Commercial project")
        project_enabled = self.project_enabled(project_id)
        if not project_enabled and not allow_disabled:
            raise SiteIntelligenceError(
                "site_intelligence_disabled",
                "Server synchronization is not enabled for this Commercial pilot project",
                status_code=503,
                retryable=False,
            )
        ensure_binding = getattr(self.repository, "ensure_project_binding", None)
        if project_enabled and callable(ensure_binding):
            ensure_binding(project_id, project, actor)
        return project, actor
