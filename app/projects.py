"""Project and source-plan registry confined to the standalone data directory."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import time
from uuid import uuid4

import fitz
from PIL import Image

from .auth import ADMIN_ROLES, Store, normalize_user

PROJECT_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,199}$")
PLAN_SUFFIXES = {".pdf", ".png", ".jpg", ".jpeg", ".webp"}
REPORT_STAGES = (("C2", "C2 Documents & Scope"), ("C8", "C8 Installation"), ("C9", "C9 Closeout"))


class Projects:
    def __init__(self, store: Store):
        self.store = store
        self.root = store.root / "projects"
        self.root.mkdir(mode=0o700, exist_ok=True)
        with store.connection() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS projects (
                  project_id TEXT PRIMARY KEY, project_name TEXT NOT NULL,
                  address TEXT NOT NULL DEFAULT '', customer TEXT NOT NULL DEFAULT '',
                  owner_username TEXT NOT NULL, created_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS plans (
                  plan_id TEXT PRIMARY KEY, project_id TEXT NOT NULL,
                  relative_path TEXT NOT NULL, original_name TEXT NOT NULL,
                  label TEXT NOT NULL, role TEXT NOT NULL, page INTEGER NOT NULL,
                  page_count INTEGER NOT NULL, sha256 TEXT NOT NULL, bytes INTEGER NOT NULL,
                  selected_by TEXT NOT NULL, created_at REAL NOT NULL,
                  UNIQUE(project_id,relative_path),
                  FOREIGN KEY(project_id) REFERENCES projects(project_id)
                );
            """)

    def project_root(self, project: dict | str) -> Path:
        project_id = project if isinstance(project, str) else str(project.get("project_id") or "")
        if not PROJECT_ID.fullmatch(project_id):
            raise ValueError("Invalid project identifier.")
        target = (self.root / project_id).resolve()
        if target.parent != self.root.resolve():
            raise ValueError("Project folder must remain inside this portal.")
        return target

    def lookup(self, project_id: str):
        if not PROJECT_ID.fullmatch(project_id):
            return None
        with self.store.connection() as db:
            row = db.execute("SELECT * FROM projects WHERE project_id=?", (project_id,)).fetchone()
        return {**dict(row), "roofing_type": "commercial"} if row else None

    @staticmethod
    def authorized(project: dict, actor, _capability="") -> bool:
        user = actor.user if hasattr(actor, "user") else actor.get("user", "")
        role = actor.role if hasattr(actor, "role") else actor.get("role", "")
        return role in ADMIN_ROLES or normalize_user(user) == normalize_user(project.get("owner_username", ""))

    def list(self, user: dict):
        with self.store.connection() as db:
            rows = db.execute("SELECT * FROM projects ORDER BY created_at DESC, project_id").fetchall()
        return [{**dict(row), "roofing_type": "commercial"} for row in rows if self.authorized(dict(row), user)]

    def create(self, name: str, address: str, user: str, *, project_id=None, customer=""):
        name, address = name.strip(), address.strip()
        if not name or len(name) > 240 or len(address) > 1000:
            raise ValueError("Provide a project name (up to 240 characters) and a valid address.")
        project_id = project_id or "SI_" + uuid4().hex
        target = self.project_root(project_id)
        target.mkdir(mode=0o700, parents=True, exist_ok=True)
        with self.store.connection() as db:
            db.execute("INSERT INTO projects VALUES (?,?,?,?,?,?)",
                       (project_id, name, address, customer, normalize_user(user), time.time()))
        return self.lookup(project_id)

    def contained_file(self, project_id: str, relative_path: str) -> Path:
        relative = Path(relative_path)
        if relative.is_absolute() or ".." in relative.parts or "\0" in relative_path:
            raise ValueError("The plan must be a file in this project.")
        root = self.project_root(project_id).resolve()
        target = (root / relative).resolve(strict=True)
        if not target.is_relative_to(root) or not target.is_file():
            raise ValueError("The plan must be a file in this project.")
        return target

    def register_plan(self, project_id, relative_path, *, label, page, role, user, original_name=None):
        if not self.lookup(project_id):
            raise ValueError("Project not found.")
        if role not in {"roof_plan", "site_plan"}:
            raise ValueError("Select Roof plan or Site plan.")
        source = self.contained_file(project_id, relative_path)
        if source.suffix.lower() not in PLAN_SUFFIXES:
            raise ValueError("Upload a PDF, PNG, JPEG or WebP plan.")
        try:
            if source.suffix.lower() == ".pdf":
                with fitz.open(source) as document:
                    if document.needs_pass:
                        raise ValueError("Unlock the PDF before uploading it.")
                    pages = document.page_count
            else:
                with Image.open(source) as image:
                    image.verify()
                pages = 1
        except ValueError:
            raise
        except Exception as exc:
            raise ValueError("This file could not be read as a supported plan.") from exc
        page = int(page)
        if page < 1 or page > pages:
            raise ValueError(f"Selected page must be between 1 and {pages}.")
        digest = hashlib.sha256()
        with source.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
        plan_id, now = str(uuid4()), time.time()
        with self.store.connection() as db:
            db.execute("INSERT INTO plans VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                       (plan_id, project_id, Path(relative_path).as_posix(), original_name or source.name,
                        str(label or source.stem).strip()[:240], role, page, pages,
                        digest.hexdigest(), source.stat().st_size, user, now))
        return next(item for item in self.plans(project_id) if item["plan_id"] == plan_id)

    def plans(self, project_id):
        with self.store.connection() as db:
            rows = db.execute("SELECT * FROM plans WHERE project_id=? ORDER BY created_at DESC,plan_id", (project_id,)).fetchall()
        output = []
        for row in rows:
            item = dict(row)
            try:
                item["path"] = str(self.contained_file(project_id, item["relative_path"]))
            except (OSError, ValueError):
                continue
            item.update(name=item["original_name"], modified_at=item["created_at"], requires_human_approval=True)
            output.append(item)
        return output

    def documents(self, project_id):
        stages = [{"code": "C2", "label": "Documents & Scope", "classes": []}]
        for role in ("roof_plan", "site_plan"):
            files = [item for item in self.plans(project_id) if item["role"] == role]
            if files:
                stages[0]["classes"].append({"class": role, "label": role.replace("_", " ").title(), "files": files})
        root = self.project_root(project_id)
        for code, folder in REPORT_STAGES:
            directory = root / "Site Intelligence" / folder
            files = []
            if directory.is_dir():
                for path in sorted(directory.glob("*.pdf")):
                    try:
                        source = self.contained_file(project_id, str(path.relative_to(root)))
                    except (OSError, ValueError):
                        continue
                    info = source.stat()
                    files.append({"name": path.name, "path": str(source), "relative_path": str(path.relative_to(root)),
                                  "bytes": info.st_size, "modified_at": info.st_mtime})
            if files:
                stage = next((item for item in stages if item["code"] == code), None)
                if stage is None:
                    stage = {"code": code, "label": folder, "classes": []}
                    stages.append(stage)
                stage["classes"].append({"class": "site_intelligence_" + code.lower(), "label": "Site reports", "files": files})
        return {"project_id": project_id, "stages": stages}

    def discovery(self, project_id):
        candidates = [{**plan, "stage_code": "C2", "stage_label": "Documents & Scope",
                       "document_class": plan["role"], "document_label": plan["label"],
                       "sheet_label": plan["label"], "authority": "manual_user_selection",
                       "authority_label": "Page selected by " + plan["selected_by"],
                       "confidence": "MANUAL_SELECTION", "requires_human_approval": True,
                       "expected_source_sha256": plan["sha256"], "display_name": plan["name"],
                       "source_document_name": plan["name"], "source_document_relative_path": plan["relative_path"],
                       "source_document_page": plan["page"]} for plan in self.plans(project_id)]
        return {"candidate": candidates[0] if candidates else None, "candidates": candidates,
                "reason": "" if candidates else "upload_and_select_a_roof_or_site_plan"}

    def import_catalog(self, path: Path):
        """Import copied project metadata; files must already be in our projects root."""
        data = json.loads(Path(path).read_text())
        entries = data.get("projects", []) if isinstance(data, dict) else data
        if not isinstance(entries, list):
            raise ValueError("Project import must be a list or projects object.")
        count = 0
        for item in entries:
            project_id = str(item["project_id"])
            if self.lookup(project_id):
                continue
            self.create(str(item.get("project_name") or project_id), str(item.get("address") or ""),
                        str(item.get("owner_username") or ""), project_id=project_id,
                        customer=str(item.get("customer") or item.get("builder") or ""))
            for plan in item.get("plans") or []:
                self.register_plan(project_id, plan["relative_path"], label=plan.get("label", ""),
                                   page=plan.get("page", 1), role=plan.get("role", "roof_plan"),
                                   user=plan.get("selected_by", "Imported source selection"),
                                   original_name=plan.get("name"))
            count += 1
        return count
