"""Standalone isolation and source-authority acceptance checks."""
from __future__ import annotations

import hashlib
import importlib
import json
from pathlib import Path

import fitz
from fastapi.testclient import TestClient
import pytest

from app.auth import SESSION_COOKIE, Store
from app.projects import Projects
from app.site_intelligence.errors import SiteIntelligenceError
from app.site_intelligence.plans import resolve_project_plan_source


@pytest.fixture
def make_app(tmp_path, monkeypatch):
    monkeypatch.setenv("SITE_PORTAL_DATA_ROOT", str(tmp_path / "initial"))
    monkeypatch.setenv("TRT_SITE_INTELLIGENCE_ENABLED", "0")
    monkeypatch.delenv("SITE_PORTAL_IMPORT_USERS_JSON", raising=False)
    monkeypatch.delenv("SITE_PORTAL_IMPORT_PROJECTS_JSON", raising=False)
    module = importlib.import_module("app.main")

    def create(root=None, **extra):
        env = {"SITE_PORTAL_DATA_ROOT": str(root or tmp_path / "data"), "TRT_SITE_INTELLIGENCE_ENABLED": "0"}
        env.update(extra.pop("environment", {}))
        return module.create_app(environment=env, **extra)
    return create


def account(app, username="Jason", role="super_admin"):
    app.state.store.create_user(username, "test secure password 8890", role, functions=["project_manager"])


def signed_in(app, username="Jason"):
    client = TestClient(app)
    response = client.post("/api/auth/login", json={"username": username, "password": "test secure password 8890"})
    assert response.status_code == 200
    return client


def new_project(client, name="Test Roof"):
    response = client.post("/api/projects", json={"name": name, "address": "Test-only site"})
    assert response.status_code == 201, response.text
    return response.json()["project"]


def pdf_bytes(pages=2):
    document = fitz.open()
    for index in range(pages):
        page = document.new_page()
        page.insert_text((72, 72), f"Synthetic plan page {index + 1}")
    content = document.tobytes()
    document.close()
    return content


def upload(client, project_id, *, page=2, filename="plan.pdf"):
    return client.post(f"/api/projects/{project_id}/plans",
                       files={"file": (filename, pdf_bytes(), "application/pdf")},
                       data={"label": "Manually selected roof plan", "page": str(page), "role": "roof_plan"})


def test_independent_cookie_and_session_persistence(make_app, tmp_path):
    app = make_app()
    account(app)
    unauthenticated = TestClient(app)
    unauthenticated.cookies.set("trt_session_8771", "old-trt-token")
    assert unauthenticated.get("/api/projects").status_code == 401
    client = signed_in(app)
    assert SESSION_COOKIE in client.cookies
    assert "trt_session_8771" not in client.cookies
    token = client.cookies[SESSION_COOKIE]
    restarted = make_app()
    second = TestClient(restarted)
    second.cookies.set(SESSION_COOKIE, token)
    assert second.get("/api/auth/me").json()["user"] == "Jason"
    assert second.post("/api/auth/logout").status_code == 200
    assert client.get("/api/projects").status_code == 401
    with app.state.store.connection() as db:
        assert not db.execute("SELECT 1 FROM sessions").fetchone()


def test_import_legacy_hashes_without_legacy_sessions(make_app, tmp_path):
    salt = bytes(range(16))
    password = "old compatible password"
    payload = {"jason": {"username": "Jason", "salt": salt.hex(), "hash": hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 200000).hex(),
                         "iterations": 200000, "role": "super_admin", "functions": ["project_manager"]}}
    source = tmp_path / "copied-users.json"
    source.write_text(json.dumps(payload))
    source.chmod(0o600)
    original = source.read_bytes()
    app = make_app(environment={"SITE_PORTAL_IMPORT_USERS_JSON": str(source)})
    client = TestClient(app)
    assert client.post("/api/auth/login", json={"username": "JASON", "password": password}).status_code == 200
    assert client.get("/api/auth/me").json()["role"] == "super_admin"
    assert source.read_bytes() == original
    assert app.state.store.import_users(source) == 0
    with app.state.store.connection() as db:
        token_hash = db.execute("SELECT token_hash FROM sessions").fetchone()[0]
    assert client.cookies[SESSION_COOKIE] not in token_hash


def test_project_boundaries_cover_both_api_namespaces(make_app):
    app = make_app()
    account(app, "Alice", "commercial")
    account(app, "Bob", "commercial")
    account(app)
    alice, bob = signed_in(app, "Alice"), signed_in(app, "Bob")
    project = new_project(alice)
    pid = project["project_id"]
    assert len(alice.get("/api/projects").json()["projects"]) == 1
    assert bob.get("/api/projects").json()["projects"] == []
    for path in (f"/api/projects/{pid}/plans", f"/api/batcher/projects/{pid}/documents",
                 f"/api/batcher/projects/{pid}/commercial",
                 f"/api/batcher/projects/{pid}/site-intelligence/bootstrap"):
        assert bob.get(path).status_code == 404
    assert len(signed_in(app).get("/api/projects").json()["projects"]) == 1
    assert alice.get(f"/api/batcher/projects/{pid}/commercial").json()["commercial"] == {}


def test_disabled_runtime_is_not_reported_healthy(make_app):
    app = make_app()
    client = TestClient(app)
    response = client.get("/healthz")
    assert response.status_code == 503
    assert response.json()["ok"] is False
    assert response.json()["ready"] is False
    assert client.get("/api/status").status_code == 401
    account(app)
    response = signed_in(app).get("/api/status")
    assert response.status_code == 200
    assert response.json()["ready"] is False
    assert response.json()["provider"] == {"reasoning_configured": False, "transcription_configured": False}


def test_selected_page_is_durable_source_authority_without_approval(make_app):
    app = make_app()
    account(app)
    client = signed_in(app)
    project = new_project(client)
    response = upload(client, project["project_id"], filename="../../plan.pdf")
    assert response.status_code == 201, response.text
    plan = response.json()["plan"]
    assert plan["page"] == 2 and plan["page_count"] == 2
    assert plan["original_name"] == "plan.pdf"
    candidate = response.json()["candidate"]
    assert candidate["authority"] == "manual_user_selection"
    assert candidate["requires_human_approval"] is True
    assert candidate["expected_source_sha256"] == plan["sha256"]
    restarted = make_app()
    assert restarted.state.projects.discovery(project["project_id"])["candidate"]["page"] == 2
    assert restarted.state.projects.lookup(project["project_id"])["project_name"] == "Test Roof"


def test_invalid_page_cleans_unregistered_upload(make_app):
    app = make_app()
    account(app)
    client = signed_in(app)
    project = new_project(client)
    response = upload(client, project["project_id"], page=99)
    assert response.status_code == 422
    assert "between 1 and 2" in response.json()["detail"]
    assert app.state.projects.plans(project["project_id"]) == []
    assert list((app.state.projects.project_root(project) / "Inputs").iterdir()) == []


def test_source_manifest_cannot_expand_to_another_project(make_app):
    app = make_app()
    account(app)
    client = signed_in(app)
    first, second = new_project(client, "First"), new_project(client, "Second")
    first_plan = upload(client, first["project_id"]).json()["plan"]
    second_plan = upload(client, second["project_id"]).json()["plan"]
    documents = app.state.projects.documents(first["project_id"])
    assert resolve_project_plan_source(documents, first_plan["path"]) == Path(first_plan["path"])
    with pytest.raises(SiteIntelligenceError):
        resolve_project_plan_source(documents, second_plan["path"])
    with pytest.raises(ValueError):
        app.state.projects.contained_file(first["project_id"], "../" + second["project_id"] + "/" + second_plan["relative_path"])


def test_symlink_upload_directory_cannot_escape_project(make_app, tmp_path):
    app = make_app()
    account(app)
    client = signed_in(app)
    project = new_project(client)
    outside = tmp_path / "outside"
    outside.mkdir()
    (app.state.projects.project_root(project) / "Inputs").symlink_to(outside, target_is_directory=True)
    response = upload(client, project["project_id"])
    assert response.status_code == 422
    assert list(outside.iterdir()) == []


def test_collector_supports_report_publication_and_excludes_reports_as_maps(make_app):
    app = make_app()
    account(app)
    client = signed_in(app)
    project = new_project(client)
    upload(client, project["project_id"])
    root = app.state.projects.project_root(project)
    for code, folder in (("C2", "C2 Documents & Scope"), ("C8", "C8 Installation"), ("C9", "C9 Closeout")):
        output = root / "Site Intelligence" / folder / "report.pdf"
        output.parent.mkdir(parents=True)
        output.write_bytes(pdf_bytes(1))
        payload = app.state.projects.documents(project["project_id"])
        matches = [item for stage in payload["stages"] if stage["code"] == code
                   for group in stage["classes"] for item in group["files"] if item["path"] == str(output)]
        assert len(matches) == 1
        with pytest.raises(SiteIntelligenceError):
            resolve_project_plan_source(payload, str(output))


def test_cross_origin_mutations_are_rejected(make_app):
    app = make_app()
    account(app)
    client = signed_in(app)
    assert client.post("/api/projects", json={"name": "Blocked"}, headers={"Origin": "https://unrelated.example"}).status_code == 403
    assert client.get("/api/projects").json()["projects"] == []


def test_imported_catalog_preserves_original_map_source_path(tmp_path):
    store = Store(tmp_path / "data")
    projects = Projects(store)
    project_id = "TRT_Site_Intelligence_-_Shane_Test_20260929"
    source = projects.project_root(project_id) / "Drawings" / "exact-original.pdf"
    source.parent.mkdir(parents=True)
    source.write_bytes(pdf_bytes())
    catalog = tmp_path / "catalog.json"
    catalog.write_text(json.dumps({"projects": [{"project_id": project_id, "project_name": "Archived synthetic project",
                     "owner_username": "Jason", "plans": [{"relative_path": "Drawings/exact-original.pdf", "page": 2,
                     "role": "roof_plan", "label": "Existing selected source", "selected_by": "Historical import"}]}]}))
    assert projects.import_catalog(catalog) == 1
    assert projects.import_catalog(catalog) == 0
    assert projects.discovery(project_id)["candidate"]["relative_path"] == "Drawings/exact-original.pdf"


def test_stopped_supervisor_is_reported_unready():
    from app.site_intelligence.runtime import SiteIntelligenceJobSupervisor, SiteIntelligenceRuntime

    supervisor = SiteIntelligenceJobSupervisor((), interval_seconds=60)
    runtime = SiteIntelligenceRuntime(repository=object(), project_lookup=lambda _: None,
                                      actor_lookup=lambda _: None, authorize_project=lambda *_: False,
                                      document_lookup=lambda _: {}, job_supervisor=supervisor, enabled=True)
    try:
        assert supervisor.assert_ready() == {"running": True}
        assert runtime.health()["checks"]["job_supervisor"] == {
            "configured": True, "ready": True, "details": {"running": True}}
        supervisor.close()
        with pytest.raises(RuntimeError, match="not running"):
            supervisor.assert_ready()
        assert runtime.health()["checks"]["job_supervisor"] == {"configured": True, "ready": False}
    finally:
        supervisor.close()
