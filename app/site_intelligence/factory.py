"""Fail-closed runtime construction for TRT Site Intelligence.

Nothing in this module invents infrastructure or policy. The feature becomes
write-capable only when an explicit pilot allowlist, durable services, protected
credentials, and recorded operations/security decisions are all present.
"""

from __future__ import annotations

import os
import shlex
import stat
from pathlib import Path
from typing import Any, Callable, Mapping
from urllib.parse import urlparse

from .ai import AIJobCoordinator, AIProvider, CommandAIProvider
from .maps import MapCoordinator
from .media import MediaCoordinator
from .postgres_ai import PostgresAIJobRepository
from .postgres_maps import PostgresMapRepository
from .postgres_media import PostgresUploadSessionRepository
from .postgres_reports import PostgresReportRepository
from .postgres_repository import PostgresSiteIntelligenceRepository
from .reports import ReportCoordinator
from .repository import UnavailableSiteIntelligenceRepository
from .runtime import SiteIntelligenceJobSupervisor, SiteIntelligenceRuntime
from .s3_storage import FileCommandMediaInspector, S3ObjectStore


def _bool(value: str | None, default: bool = False) -> bool:
    if value is None:
        return default
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def _int(value: str | None, default: int, low: int, high: int) -> int:
    try:
        selected = int(str(value or default).strip())
    except ValueError:
        selected = default
    return max(low, min(selected, high))


def _secret(
    environment: Mapping[str, str],
    name: str,
    *,
    test_mode: bool,
) -> str:
    direct = str(environment.get(name) or "").strip()
    path_text = str(environment.get(f"{name}_FILE") or "").strip()
    if direct and path_text:
        raise RuntimeError(f"configure only one of {name} or {name}_FILE")
    if direct:
        return direct
    if not path_text:
        return ""
    path = Path(path_text).expanduser()
    if not path.is_absolute() or not path.is_file():
        raise RuntimeError(f"{name}_FILE must name an existing absolute file")
    mode = stat.S_IMODE(path.stat().st_mode)
    if not test_mode and mode & 0o077:
        raise RuntimeError(f"{name}_FILE must not be group/world accessible")
    return path.read_text(encoding="utf-8").strip()


def _loopback(endpoint: str) -> bool:
    host = (urlparse(endpoint).hostname or "").lower()
    return host in {"127.0.0.1", "localhost", "::1"}


def _disabled_runtime(
    *,
    project_lookup: Callable[[str], dict[str, Any] | None],
    actor_lookup: Callable[[Any], Any],
    authorize_project: Callable[[dict[str, Any], Any, str], bool],
    document_lookup: Callable[[str], dict[str, Any]],
    plan_discovery_lookup: Callable[[str], dict[str, Any]] | None,
    pilot_project_ids: frozenset[str],
    readiness: dict[str, Any],
) -> SiteIntelligenceRuntime:
    return SiteIntelligenceRuntime(
        repository=UnavailableSiteIntelligenceRepository(),
        project_lookup=project_lookup,
        actor_lookup=actor_lookup,
        authorize_project=authorize_project,
        document_lookup=document_lookup,
        plan_discovery_lookup=plan_discovery_lookup,
        enabled=False,
        pilot_project_ids=pilot_project_ids,
        readiness=readiness,
    )


def _recover_stale_jobs(repository: PostgresSiteIntelligenceRepository, stale_minutes: int) -> int:
    """Return abandoned worker claims to their durable queues after a timeout."""

    with repository._connection() as connection:
        rows = connection.execute(
            """
            UPDATE si_jobs SET state='retry_wait',next_attempt_at=clock_timestamp(),
              safe_error=jsonb_build_object(
                'code','worker_interrupted',
                'message','The prior worker stopped before recording completion; retry is queued',
                'retryable',true
              )
            WHERE state='running'
              AND started_at < clock_timestamp()-(%s * interval '1 minute')
            RETURNING job_type,resource_id
            """,
            (max(1, int(stale_minutes)),),
        ).fetchall()
        for row in rows:
            if row["job_type"] == "map_derivative":
                connection.execute(
                    "UPDATE si_map_layers SET state='queued' WHERE map_layer_id=%s AND state='processing'",
                    (row["resource_id"],),
                )
            elif row["job_type"] == "report_publish":
                connection.execute(
                    "UPDATE si_reports SET state='frozen' WHERE report_id=%s AND state='rendering'",
                    (row["resource_id"],),
                )
        return len(rows)


def build_site_intelligence_runtime(
    *,
    project_lookup: Callable[[str], dict[str, Any] | None],
    actor_lookup: Callable[[Any], Any],
    authorize_project: Callable[[dict[str, Any], Any, str], bool],
    document_lookup: Callable[[str], dict[str, Any]],
    project_root_lookup: Callable[[dict[str, Any]], Path | None],
    invalidate_documents: Callable[[str], None],
    plan_discovery_lookup: Callable[[str], dict[str, Any]] | None = None,
    ai_provider: AIProvider | None = None,
    environment: Mapping[str, str] | None = None,
) -> SiteIntelligenceRuntime:
    environment = environment or os.environ
    requested = _bool(environment.get("TRT_SITE_INTELLIGENCE_ENABLED"))
    test_mode = _bool(environment.get("TRT_SITE_INTELLIGENCE_TEST_MODE"))
    pilot_project_ids = frozenset(
        value.strip()
        for value in str(environment.get("TRT_SITE_INTELLIGENCE_PILOT_PROJECT_IDS") or "").split(",")
        if value.strip()
    )
    decisions = {
        "object_policy": bool(str(environment.get("TRT_SITE_INTELLIGENCE_OBJECT_POLICY_ID") or "").strip()),
        "retention_legal_hold_policy": bool(str(environment.get("TRT_SITE_INTELLIGENCE_RETENTION_POLICY_ID") or "").strip()),
        "ai_data_policy": bool(str(environment.get("TRT_SITE_INTELLIGENCE_AI_POLICY_ID") or "").strip()),
        "pilot_roles_devices": bool(str(environment.get("TRT_SITE_INTELLIGENCE_FIELD_POLICY_ID") or "").strip()),
        "notification_capacity_policy": bool(str(environment.get("TRT_SITE_INTELLIGENCE_NOTIFICATION_POLICY_ID") or "").strip()),
    }
    readiness: dict[str, Any] = {
        "requested": requested,
        "pilot_allowlist": bool(pilot_project_ids),
        "decisions": decisions,
        "database": False,
        "object_storage": False,
        "malware_scanner": False,
        "map_worker": False,
        "ai_worker": False,
        "report_worker": False,
        "failure": None,
    }
    if not requested:
        return _disabled_runtime(
            project_lookup=project_lookup,
            actor_lookup=actor_lookup,
            authorize_project=authorize_project,
            document_lookup=document_lookup,
            plan_discovery_lookup=plan_discovery_lookup,
            pilot_project_ids=pilot_project_ids,
            readiness=readiness,
        )

    try:
        database_url = _secret(environment, "TRT_SITE_INTELLIGENCE_DATABASE_URL", test_mode=test_mode)
        access_key = _secret(environment, "TRT_SITE_INTELLIGENCE_S3_ACCESS_KEY_ID", test_mode=test_mode)
        secret_key = _secret(environment, "TRT_SITE_INTELLIGENCE_S3_SECRET_ACCESS_KEY", test_mode=test_mode)
    except Exception as exc:
        readiness["failure"] = {
            "code": "protected_configuration_invalid",
            "component": type(exc).__name__,
        }
        return _disabled_runtime(
            project_lookup=project_lookup,
            actor_lookup=actor_lookup,
            authorize_project=authorize_project,
            document_lookup=document_lookup,
            plan_discovery_lookup=plan_discovery_lookup,
            pilot_project_ids=pilot_project_ids,
            readiness=readiness,
        )
    endpoint = str(environment.get("TRT_SITE_INTELLIGENCE_S3_ENDPOINT") or "").strip()
    bucket = str(environment.get("TRT_SITE_INTELLIGENCE_S3_BUCKET") or "").strip()
    ai_requested = _bool(environment.get("TRT_SITE_INTELLIGENCE_AI_ENABLED"), True)
    reports_requested = _bool(environment.get("TRT_SITE_INTELLIGENCE_REPORTS_ENABLED"), True)
    media_requested = _bool(environment.get("TRT_SITE_INTELLIGENCE_MEDIA_ENABLED"), True)
    provider_command = tuple(
        shlex.split(str(environment.get("TRT_SITE_INTELLIGENCE_AI_PROVIDER_COMMAND") or ""))
    )
    if ai_provider is None and provider_command:
        try:
            ai_provider = CommandAIProvider(
                provider_command,
                timeout_seconds=_int(
                    environment.get("TRT_SITE_INTELLIGENCE_AI_TIMEOUT_SECONDS"),
                    900,
                    10,
                    3600,
                ),
            )
        except Exception:
            ai_provider = None
    missing = []
    if ai_provider is None and environment.get('TRT_SITE_INTELLIGENCE_AI_PROVIDER') == 'trt_openai':
        try:
            from .openai_provider import TRTOpenAIProvider
            ai_provider = TRTOpenAIProvider(environment)
        except Exception:
            ai_provider = None
    if not pilot_project_ids:
        missing.append("pilot_allowlist")
    if not database_url:
        missing.append("database")
    if not all((endpoint, bucket, access_key, secret_key)):
        missing.append("private_object_storage")
    missing.extend(name for name, approved in decisions.items() if not approved)
    if not reports_requested:
        missing.append("report_worker")
    if not media_requested:
        missing.append("immutable_media")
    if not ai_requested or ai_provider is None:
        missing.append("approved_ai_provider")
    if missing:
        readiness["failure"] = {"code": "configuration_incomplete", "missing": sorted(set(missing))}
        return _disabled_runtime(
            project_lookup=project_lookup,
            actor_lookup=actor_lookup,
            authorize_project=authorize_project,
            document_lookup=document_lookup,
            plan_discovery_lookup=plan_discovery_lookup,
            pilot_project_ids=pilot_project_ids,
            readiness=readiness,
        )

    verify_raw = str(environment.get("TRT_SITE_INTELLIGENCE_S3_VERIFY_TLS") or "true").strip()
    verify_tls: bool | str
    if verify_raw.lower() in {"1", "true", "yes", "on"}:
        verify_tls = True
    elif verify_raw.lower() in {"0", "false", "no", "off"}:
        if not (test_mode and _loopback(endpoint)):
            readiness["failure"] = {"code": "tls_verification_required"}
            return _disabled_runtime(
                project_lookup=project_lookup,
                actor_lookup=actor_lookup,
                authorize_project=authorize_project,
                document_lookup=document_lookup,
                plan_discovery_lookup=plan_discovery_lookup,
                pilot_project_ids=pilot_project_ids,
                readiness=readiness,
            )
        verify_tls = False
    else:
        verify_tls = verify_raw
    if test_mode and not _loopback(endpoint):
        readiness["failure"] = {"code": "test_mode_requires_loopback_storage"}
        return _disabled_runtime(
            project_lookup=project_lookup,
            actor_lookup=actor_lookup,
            authorize_project=authorize_project,
            document_lookup=document_lookup,
            plan_discovery_lookup=plan_discovery_lookup,
            pilot_project_ids=pilot_project_ids,
            readiness=readiness,
        )

    repository: PostgresSiteIntelligenceRepository | None = None
    runtime: SiteIntelligenceRuntime | None = None
    try:
        repository = PostgresSiteIntelligenceRepository(
            database_url,
            max_pool_size=_int(environment.get("TRT_SITE_INTELLIGENCE_DB_POOL_SIZE"), 8, 2, 32),
        )
        readiness["database"] = True
        scanner_command = tuple(
            shlex.split(str(environment.get("TRT_SITE_INTELLIGENCE_MALWARE_SCANNER_COMMAND") or ""))
        )
        inspector = FileCommandMediaInspector(
            scanner_command=scanner_command,
            test_mode=test_mode,
        )
        readiness["malware_scanner"] = True
        max_media_bytes = _int(
            environment.get("TRT_SITE_INTELLIGENCE_MAX_MEDIA_BYTES"),
            250 * 1024 * 1024,
            1024,
            2 * 1024 * 1024 * 1024,
        )
        object_store = S3ObjectStore(
            endpoint_url=endpoint,
            bucket=bucket,
            region=str(environment.get("TRT_SITE_INTELLIGENCE_S3_REGION") or "us-east-1"),
            access_key_id=access_key,
            secret_access_key=secret_key,
            inspector=inspector,
            max_media_bytes=max_media_bytes,
            verify_tls=verify_tls,
            temporary_directory=str(environment.get('TRT_SITE_INTELLIGENCE_STAGING_ROOT') or '') or None,
        )
        object_store.assert_ready()
        readiness["object_storage"] = True
        map_repository = PostgresMapRepository(pool=repository.pool)
        map_coordinator = MapCoordinator(
            repository=map_repository,
            document_lookup=document_lookup,
            object_store=object_store,
            max_workers=_int(environment.get("TRT_SITE_INTELLIGENCE_MAP_WORKERS"), 2, 1, 4),
        )
        readiness["map_worker"] = True
        upload_repository = PostgresUploadSessionRepository(pool=repository.pool)
        media_coordinator = MediaCoordinator(
            store=object_store,
            sessions=upload_repository,
            max_media_bytes=max_media_bytes,
            upload_ttl_seconds=3600,
        )
        from .media_bridge import MediaBridge
        staging_root = str(environment.get('TRT_SITE_INTELLIGENCE_STAGING_ROOT') or '').strip()
        if not staging_root and not test_mode:
            raise RuntimeError('Encrypted media staging is required')
        media_bridge = MediaBridge(media_coordinator, staging_root) if staging_root else None
        report_repository = PostgresReportRepository(pool=repository.pool)
        report_coordinator = ReportCoordinator(
            repository=report_repository,
            domain_repository=repository,
            project_lookup=project_lookup,
            document_lookup=document_lookup,
            project_root_lookup=project_root_lookup,
            invalidate_documents=invalidate_documents,
            max_workers=_int(environment.get("TRT_SITE_INTELLIGENCE_REPORT_WORKERS"), 1, 1, 2),
        )
        readiness["report_worker"] = True
        ai_repository = PostgresAIJobRepository(
            domain_repository=repository,
            pool=repository.pool,
        )
        ai_coordinator = AIJobCoordinator(
            repository=ai_repository,
            provider=ai_provider,
            object_store=object_store,
            max_workers=_int(environment.get("TRT_SITE_INTELLIGENCE_AI_WORKERS"), 2, 1, 4),
        )
        readiness["ai_worker"] = True
        runtime = SiteIntelligenceRuntime(
            repository=repository,
            project_lookup=project_lookup,
            actor_lookup=actor_lookup,
            authorize_project=authorize_project,
            document_lookup=document_lookup,
            plan_discovery_lookup=plan_discovery_lookup,
            media_coordinator=media_coordinator,
            media_bridge=media_bridge,
            map_coordinator=map_coordinator,
            ai_coordinator=ai_coordinator,
            report_coordinator=report_coordinator,
            enabled=True,
            pilot_project_ids=pilot_project_ids,
            readiness=readiness,
        )
        runtime.job_supervisor = SiteIntelligenceJobSupervisor(
            (map_coordinator, ai_coordinator, report_coordinator),
            interval_seconds=_int(
                environment.get("TRT_SITE_INTELLIGENCE_JOB_POLL_SECONDS"), 5, 1, 60
            ),
        )
        readiness["job_supervisor"] = True
        recovered = _recover_stale_jobs(
            repository,
            _int(environment.get("TRT_SITE_INTELLIGENCE_STALE_JOB_MINUTES"), 15, 1, 1440),
        )
        readiness["recovered_stale_jobs"] = recovered
        map_coordinator.resume_pending()
        ai_coordinator.resume_pending()
        report_coordinator.resume_pending()
        return runtime
    except Exception as exc:
        readiness["failure"] = {
            "code": "dependency_not_ready",
            "component": type(exc).__name__,
        }
        if runtime is not None:
            runtime.close()
        elif repository is not None:
            repository.close()
        return _disabled_runtime(
            project_lookup=project_lookup,
            actor_lookup=actor_lookup,
            authorize_project=authorize_project,
            document_lookup=document_lookup,
            plan_discovery_lookup=plan_discovery_lookup,
            pilot_project_ids=pilot_project_ids,
            readiness=readiness,
        )


__all__ = ["build_site_intelligence_runtime"]
