"""Fail-closed runtime configuration against disposable DEV dependencies."""

from __future__ import annotations

import os
import ssl
from pathlib import Path

import psycopg
import pytest

from app.site_intelligence.factory import build_site_intelligence_runtime
from app.site_intelligence.schemas import Actor


DATABASE_URL = os.environ.get("TRT_SITE_INTELLIGENCE_TEST_DATABASE_URL", "")
OBJECT_ENDPOINT = os.environ.get("TRT_SITE_INTELLIGENCE_TEST_OBJECT_ENDPOINT", "")
OBJECT_BUCKET = os.environ.get("TRT_SITE_INTELLIGENCE_TEST_OBJECT_BUCKET", "")
OBJECT_ACCESS = os.environ.get("TRT_SITE_INTELLIGENCE_TEST_OBJECT_ACCESS_KEY", "")
OBJECT_SECRET = os.environ.get("TRT_SITE_INTELLIGENCE_TEST_OBJECT_SECRET_KEY", "")


class _FixtureProvider:
    def process(self, _job_input):  # pragma: no cover - no job is queued in this construction test
        raise AssertionError("factory readiness must not invoke the AI provider")


def _runtime(environment, *, root: Path):
    project = {
        "project_id": "SI-FACTORY-PILOT",
        "project_name": "Factory Pilot",
        "roofing_type": "commercial",
        "project_parent_dir": str(root),
    }
    return build_site_intelligence_runtime(
        project_lookup=lambda value: project if value == project["project_id"] else None,
        actor_lookup=lambda _request: Actor(user="Factory Tester", role="admin"),
        authorize_project=lambda _project, _actor, _capability: True,
        document_lookup=lambda _project_id: {"project_id": project["project_id"], "stages": []},
        project_root_lookup=lambda _project: root,
        invalidate_documents=lambda _project_id: None,
        plan_discovery_lookup=lambda _project_id: {
            "candidate": None,
            "candidates": [],
            "reason": "fixture",
        },
        ai_provider=_FixtureProvider(),
        environment=environment,
    )


def test_disabled_and_incomplete_configuration_never_connects_or_writes(tmp_path: Path):
    disabled = _runtime({}, root=tmp_path)
    assert disabled.enabled is False
    assert disabled.readiness["requested"] is False
    assert disabled.plan_discovery_lookup is not None

    incomplete = _runtime(
        {
            "TRT_SITE_INTELLIGENCE_ENABLED": "1",
            "TRT_SITE_INTELLIGENCE_PILOT_PROJECT_IDS": "SI-FACTORY-PILOT",
        },
        root=tmp_path,
    )
    assert incomplete.enabled is False
    assert incomplete.readiness["failure"]["code"] == "configuration_incomplete"
    assert "database" in incomplete.readiness["failure"]["missing"]


@pytest.mark.skipif(
    not all((DATABASE_URL, OBJECT_ENDPOINT, OBJECT_BUCKET, OBJECT_ACCESS, OBJECT_SECRET)),
    reason="set isolated PostGIS and S3 test variables for runtime construction",
)
def test_complete_explicit_test_configuration_builds_all_durable_workers(tmp_path: Path):
    with psycopg.connect(DATABASE_URL) as connection:
        database_name = connection.execute("SELECT current_database()").fetchone()[0]
    if "test" not in str(database_name).lower() or not OBJECT_ENDPOINT.startswith(
        ("http://127.0.0.1:", "http://localhost:", "https://127.0.0.1:", "https://localhost:")
    ):
        pytest.fail("refusing runtime factory smoke outside disposable loopback services")
    environment = {
        "TRT_SITE_INTELLIGENCE_ENABLED": "1",
        "TRT_SITE_INTELLIGENCE_TEST_MODE": "1",
        "TRT_SITE_INTELLIGENCE_PILOT_PROJECT_IDS": "SI-FACTORY-PILOT",
        "TRT_SITE_INTELLIGENCE_DATABASE_URL": DATABASE_URL,
        "TRT_SITE_INTELLIGENCE_S3_ENDPOINT": OBJECT_ENDPOINT,
        "TRT_SITE_INTELLIGENCE_S3_BUCKET": OBJECT_BUCKET,
        "TRT_SITE_INTELLIGENCE_S3_ACCESS_KEY_ID": OBJECT_ACCESS,
        "TRT_SITE_INTELLIGENCE_S3_SECRET_ACCESS_KEY": OBJECT_SECRET,
        "TRT_SITE_INTELLIGENCE_S3_VERIFY_TLS": os.environ.get("TRT_SITE_INTELLIGENCE_TEST_CA", "false"),
        "TRT_SITE_INTELLIGENCE_OBJECT_POLICY_ID": "TEST-OBJECT-POLICY",
        "TRT_SITE_INTELLIGENCE_RETENTION_POLICY_ID": "TEST-RETENTION-POLICY",
        "TRT_SITE_INTELLIGENCE_AI_POLICY_ID": "TEST-AI-POLICY",
        "TRT_SITE_INTELLIGENCE_FIELD_POLICY_ID": "TEST-FIELD-POLICY",
        "TRT_SITE_INTELLIGENCE_NOTIFICATION_POLICY_ID": "TEST-NOTIFICATION-POLICY",
        "TRT_SITE_INTELLIGENCE_MEDIA_ENABLED": "1",
        "TRT_SITE_INTELLIGENCE_AI_ENABLED": "1",
        "TRT_SITE_INTELLIGENCE_REPORTS_ENABLED": "1",
    }
    runtime = _runtime(environment, root=tmp_path)
    try:
        assert runtime.enabled is True, runtime.readiness
        assert runtime.pilot_project_ids == frozenset({"SI-FACTORY-PILOT"})
        health = runtime.health()
        assert health["enabled"] is True
        assert all(
            health["checks"][name]["ready"]
            for name in (
                "postgres_postgis", "object_storage", "map_worker", "ai_worker",
                "report_worker", "job_supervisor",
            )
        )
    finally:
        runtime.close()
