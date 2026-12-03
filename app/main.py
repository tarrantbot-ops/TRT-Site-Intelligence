"""Standalone roof survey portal; no TRT application or writable-state imports."""
from __future__ import annotations

from contextlib import asynccontextmanager
import os
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

from fastapi import FastAPI, File, Form, HTTPException, Request, Response, UploadFile
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field

from .auth import ADMIN_ROLES, SESSION_COOKIE, SESSION_TTL, Store
from .projects import PLAN_SUFFIXES, Projects
from .site_intelligence.factory import build_site_intelligence_runtime
from .site_intelligence.router import create_router
from .site_intelligence.schemas import Actor

CAPABILITIES = frozenset("site_intelligence." + value for value in
                        ("view", "capture", "correct_pin", "verify", "manage_layers", "manage_repairs", "publish_report"))
FUNCTION_CAPABILITIES = {
    "executive": {"view", "publish_report"},
    "precon_manager": {"view", "manage_layers", "publish_report"},
    "estimator": {"view", "manage_layers"}, "purchasing": {"view"},
    "project_manager": {value.split(".")[1] for value in CAPABILITIES},
    "project_engineer": {"view", "manage_layers"}, "finance": {"view"},
    "superintendent": {"view", "capture", "correct_pin", "verify", "manage_repairs", "publish_report"},
    "foreman": {"view", "capture", "correct_pin", "manage_repairs"},
    "safety_quality": {"view", "capture", "correct_pin", "verify", "manage_repairs", "publish_report"},
}


class Login(BaseModel):
    username: str = Field(min_length=1, max_length=200)
    password: str = Field(min_length=1, max_length=1024)


class ProjectCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=240)
    address: str = Field(default="", max_length=1000)


def create_app(*, environment=None, runtime_factory=build_site_intelligence_runtime) -> FastAPI:
    env = dict(os.environ if environment is None else environment)
    default_data_root = Path(__file__).resolve().parents[1] / ".local-data"
    data_root = Path(env.get("SITE_PORTAL_DATA_ROOT", str(default_data_root))).expanduser()
    store = Store(data_root)
    projects = Projects(store)
    if env.get("SITE_PORTAL_IMPORT_USERS_JSON"):
        store.import_users(Path(env["SITE_PORTAL_IMPORT_USERS_JSON"]))
    if env.get("SITE_PORTAL_IMPORT_PROJECTS_JSON"):
        projects.import_catalog(Path(env["SITE_PORTAL_IMPORT_PROJECTS_JSON"]))
    frontend = Path(env.get("SITE_PORTAL_FRONTEND_ROOT", str(Path(__file__).resolve().parents[1] / "frontend"))).resolve()

    def session(request):
        return store.session(request.cookies.get(SESSION_COOKIE, ""))

    def actor(request):
        user = session(request)
        if not user:
            return None
        capabilities = set(CAPABILITIES) if user["role"] in ADMIN_ROLES else set()
        if user["role"] == "commercial":
            capabilities.add("site_intelligence.view")
            for function in user["functions"]:
                capabilities.update("site_intelligence." + code for code in FUNCTION_CAPABILITIES.get(function, ()))
        return Actor(user=user["user"], role=user["role"], capabilities=frozenset(capabilities))

    provider_options = {}
    if env.get("TRT_SITE_INTELLIGENCE_ENABLED", "").lower() in {"1", "true", "yes", "on"}:
        from .provider import provider
        provider_options["ai_provider"] = provider
    runtime = runtime_factory(project_lookup=projects.lookup, actor_lookup=actor,
                              authorize_project=projects.authorized, document_lookup=projects.documents,
                              project_root_lookup=projects.project_root, invalidate_documents=lambda _: None,
                              plan_discovery_lookup=projects.discovery, environment=env, **provider_options)

    @asynccontextmanager
    async def lifespan(_app):
        try:
            yield
        finally:
            runtime.close()

    app = FastAPI(title="Roof Survey Portal", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.store, app.state.projects, app.state.site_runtime = store, projects, runtime

    @app.middleware("http")
    async def protect(request: Request, call_next):
        if request.url.path.startswith("/api/") and request.method not in {"GET", "HEAD", "OPTIONS"}:
            origin = request.headers.get("origin")
            if origin:
                parsed = urlsplit(origin)
                if parsed.scheme not in {"http", "https"} or parsed.netloc.lower() != request.headers.get("host", "").lower():
                    return JSONResponse({"detail": "Cross-origin changes are not allowed."}, status_code=403)
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "same-origin"
        response.headers["X-Frame-Options"] = "DENY"
        if request.url.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        return response

    def require_user(request):
        user = session(request)
        if not user:
            raise HTTPException(401, "Sign in to use the roof survey portal.")
        if user["role"] not in ADMIN_ROLES | {"commercial"}:
            raise HTTPException(403, "Your account does not have roof survey access.")
        return user

    def require_project(request, project_id):
        user = require_user(request)
        project = projects.lookup(project_id)
        if not project or not projects.authorized(project, user):
            raise HTTPException(404, "Project not found.")
        return project, user

    @app.get("/healthz")
    def health():
        details = runtime.health()
        ready = bool(runtime.enabled and details.get("checks")
                     and all(check.get("ready") for check in details["checks"].values()))
        return JSONResponse({"ok": ready, "ready": ready, "service": "site-intelligence-8890",
                             "site_intelligence_enabled": runtime.enabled}, status_code=200 if ready else 503)

    @app.get("/api/status")
    def status(request: Request):
        require_user(request)
        details = runtime.health()
        ready = bool(runtime.enabled and details.get("checks")
                     and all(check.get("ready") for check in details["checks"].values()))
        provider_status = {"reasoning_configured": False, "transcription_configured": False}
        configured_provider = provider_options.get("ai_provider")
        if configured_provider is not None:
            try:
                reported = configured_provider.status()
                provider_status = {key: bool(reported.get(key)) for key in provider_status}
            except Exception:
                pass
        return {"ok": True, "ready": ready, "health": details, "provider": provider_status,
                "provider_status_basis": "Saved connection configuration; no provider request performed."}

    @app.get("/api/auth/me")
    def me(request: Request):
        user = session(request)
        return {"ok": True, "authenticated": bool(user), "auth_required": True,
                "any_users": store.has_users(), **(user or {})}

    @app.post("/api/auth/login")
    def login(payload: Login, request: Request, response: Response):
        try:
            result = store.login(payload.username, payload.password, request.client.host if request.client else "")
        except PermissionError as exc:
            raise HTTPException(429, str(exc)) from None
        if not result:
            raise HTTPException(401, "Invalid username or password.")
        token, user = result
        secure = env.get("SITE_PORTAL_SECURE_COOKIE", "").lower() in {"1", "true"} or request.url.scheme == "https"
        response.set_cookie(SESSION_COOKIE, token, httponly=True, secure=secure, samesite="lax", max_age=SESSION_TTL, path="/")
        return {"ok": True, "authenticated": True, **user}

    @app.post("/api/auth/logout")
    def logout(request: Request, response: Response):
        store.logout(request.cookies.get(SESSION_COOKIE, ""))
        response.delete_cookie(SESSION_COOKIE, path="/")
        return {"ok": True}

    @app.get("/api/projects")
    @app.get("/api/batcher/projects")
    def list_projects(request: Request):
        return {"ok": True, "projects": projects.list(require_user(request))}

    @app.post("/api/projects", status_code=201)
    def create_project(payload: ProjectCreate, request: Request):
        user = require_user(request)
        try:
            project = projects.create(payload.name, payload.address, user["user"])
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        if runtime.enabled and user["role"] in ADMIN_ROLES:
            current_actor = actor(request)
            runtime.repository.ensure_project_binding(project["project_id"], project, current_actor)
            runtime.repository.activate_project(project["project_id"], current_actor)
        return {"ok": True, "project": project}

    @app.get("/api/batcher/projects/{project_id}/documents")
    def documents(project_id: str, request: Request):
        require_project(request, project_id)
        return {"ok": True, "documents": projects.documents(project_id)}

    @app.get("/api/batcher/projects/{project_id}/commercial")
    def commercial(project_id: str, request: Request):
        require_project(request, project_id)
        return {"ok": True, "commercial": {}}

    @app.get("/api/projects/{project_id}/plans")
    def list_plans(project_id: str, request: Request):
        require_project(request, project_id)
        return {"ok": True, "plans": projects.plans(project_id)}

    @app.post("/api/projects/{project_id}/plans", status_code=201)
    async def upload_plan(project_id: str, request: Request, file: UploadFile = File(...),
                          label: str = Form("", max_length=240), page: int = Form(1, ge=1, le=10000),
                          role: str = Form("roof_plan")):
        project, user = require_project(request, project_id)
        current_actor = actor(request)
        if "site_intelligence.manage_layers" not in current_actor.capabilities:
            raise HTTPException(403, "Your account cannot add plan sources.")
        suffix = Path(file.filename or "").suffix.lower()
        if suffix not in PLAN_SUFFIXES:
            raise HTTPException(422, "Upload a PDF, PNG, JPEG or WebP plan.")
        directory = projects.project_root(project) / "Inputs"
        directory.mkdir(mode=0o700, exist_ok=True)
        if not directory.resolve().is_relative_to(projects.project_root(project).resolve()):
            raise HTTPException(422, "The upload directory must remain inside this project.")
        target = directory / (uuid4().hex + suffix)
        limit = min(250 * 1024 * 1024, int(env.get("SITE_PORTAL_MAX_PLAN_BYTES", 100 * 1024 * 1024)))
        try:
            count = 0
            with target.open("xb") as output:
                os.chmod(target, 0o600)
                while chunk := await file.read(1024 * 1024):
                    count += len(chunk)
                    if count > limit:
                        raise HTTPException(413, "This plan exceeds the upload size limit.")
                    output.write(chunk)
            plan = projects.register_plan(project_id, str(target.relative_to(projects.project_root(project))),
                                          label=label, page=page, role=role, user=user["user"],
                                          original_name=Path(file.filename or target.name).name)
        except ValueError as exc:
            target.unlink(missing_ok=True)
            raise HTTPException(422, str(exc)) from None
        except Exception:
            target.unlink(missing_ok=True)
            raise
        finally:
            await file.close()
        return {"ok": True, "plan": plan, "candidate": projects.discovery(project_id)["candidate"]}

    app.include_router(create_router(runtime))

    @app.get("/")
    def home(request: Request):
        if not session(request):
            return RedirectResponse("/login/", status_code=303)
        return FileResponse(frontend / "index.html")

    @app.get("/login/")
    def login_page():
        return FileResponse(frontend / "login.html")

    @app.get("/portal.css")
    def css():
        return FileResponse(frontend / "portal.css", media_type="text/css")

    @app.get("/portal.js")
    def javascript():
        return FileResponse(frontend / "portal.js", media_type="text/javascript")

    app.mount("/app/site_intelligence", StaticFiles(directory=frontend / "site_intelligence", html=True), name="site_intelligence")
    return app


app = create_app()
