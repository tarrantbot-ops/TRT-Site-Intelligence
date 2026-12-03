"""Static contracts for the TRT Site Intelligence field shell.

The field shell stays safe when server sync is unavailable and carries an
encrypted, user-isolated IndexedDB outbox plus hash-verified media upload state
for the isolated Site Intelligence API.
"""

from __future__ import annotations

import json
import re
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
HOME = ROOT / "frontend" / "portal.js"
MODULE = ROOT / "frontend" / "site_intelligence"


class SiteIntelligenceShellContracts(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.home = HOME.read_text(encoding="utf-8")
        cls.html = (MODULE / "index.html").read_text(encoding="utf-8")
        cls.js = (MODULE / "app.js").read_text(encoding="utf-8")
        cls.vault = (MODULE / "vault.js").read_text(encoding="utf-8")
        cls.css = (MODULE / "styles.css").read_text(encoding="utf-8")
        cls.sw = (MODULE / "sw.js").read_text(encoding="utf-8")
        cls.manifest = json.loads(
            (MODULE / "manifest.webmanifest").read_text(encoding="utf-8")
        )

    def test_home_opens_same_origin_module_for_exact_project(self) -> None:
        self.assertIn("/app/site_intelligence/?project_id=", self.home)
        self.assertIn("encodeURIComponent", self.home)
        self.assertIn("/api/projects", self.home)

    def test_mobile_pwa_contract(self) -> None:
        self.assertIn("viewport-fit=cover", self.html)
        self.assertIn('apple-mobile-web-app-capable" content="yes"', self.html)
        self.assertIn("data-testid=\"site-intelligence-app\"", self.html)
        self.assertIn("data-testid=\"smartphone-view\"", self.html)
        self.assertIn("data-testid=\"desktop-view\"", self.html)
        self.assertIn("tarrant-roof-survey-view-mode", self.js)
        self.assertIn("site-view-phone", self.css)
        self.assertEqual(self.manifest["start_url"], "/app/site_intelligence/")
        self.assertEqual(self.manifest["scope"], "/app/site_intelligence/")
        self.assertEqual(self.manifest["display"], "standalone")
        self.assertIn("env(safe-area-inset-bottom", self.css)
        self.assertRegex(self.css, r"\.start-walk\s*\{[^}]*min-height:\s*64px")

    def test_plan_navigation_matches_tracer_zoom_and_pan_contract(self) -> None:
        for control in ('id="zoomOut"', 'id="zoomLevel"', 'id="zoomIn"', 'id="fitMap"'):
            self.assertIn(control, self.html)
        for behavior in (
            "function zoomMapAt(",
            "function mapPointerMove(",
            "function mapWheel(",
            "function mapKeyDown(",
            "mapNormalizedPoint(event.clientX, event.clientY)",
            'planSurface.addEventListener("pointerdown"',
        ):
            self.assertIn(behavior, self.js)
        self.assertIn("touch-action:none", self.css)
        self.assertIn("min-width:48px", self.css)
        self.assertIn("content.style.width = `${state.mapView.width * nextScale}px`", self.js)
        self.assertIn("content.style.height = `${state.mapView.height * nextScale}px`", self.js)
        self.assertNotIn("scale(${nextScale})", self.js)

    def test_existing_commercial_project_and_document_authority(self) -> None:
        self.assertIn('api("/api/batcher/projects")', self.js)
        self.assertIn("roofing_type", self.js)
        self.assertIn("=== \"commercial\"", self.js)
        self.assertIn("/documents`", self.js)
        self.assertIn("/commercial`", self.js)
        self.assertIn("site-intelligence/plan-preview?path=", self.js)
        self.assertIn("const PLAN_PREVIEW_DPI = 300", self.js)
        self.assertIn("const PLAN_CACHE_VERSION = 3", self.js)
        self.assertIn("plan-cache:v${PLAN_CACHE_VERSION}:${planPreviewMode(plan)}", self.js)
        self.assertIn("Number(cachedPlanValue.preview_dpi) === PLAN_PREVIEW_DPI", self.js)
        self.assertIn("`dpi=${PLAN_PREVIEW_DPI}`", self.js)
        self.assertIn("`max_dimension=${IMAGE_PREVIEW_MAX_DIMENSION}`", self.js)
        self.assertIn("function architecturalPlanChoices()", self.js)
        self.assertIn('if (!ALLOWED_PLAN_EXTENSIONS.has(extension(sourceFile.name))) continue;', self.js)
        self.assertIn("Review its drawing and page before approving field placement", self.html)
        self.assertNotIn('id="planPage"', self.html)
        self.assertIn("/plan-discovery`", self.js)
        self.assertIn('selection_authority: "approved_server_layer"', self.js)
        self.assertIn('selection_authority: candidate.authority', self.js)
        self.assertIn('candidate.authority === "manual_user_selection" ? "User-selected plan"', self.js)
        self.assertNotIn("AI Discovery — verify", self.js)
        self.assertIn("prepareOrApproveSelectedPlan", self.js)
        self.assertIn("requires_human_approval", self.js)
        self.assertNotIn('id="planPdf"', self.html)
        self.assertIn("preview_only", self.js)

    def test_field_capture_and_dual_location_have_a_receipted_outbox(self) -> None:
        for token in (
            "navigator.geolocation.watchPosition",
            "MediaRecorder",
            'capture=\"environment\"',
            "raw_position",
            "site_position",
            "normalized_x",
            "normalized_y",
            "raw_gps_unchanged",
            'sync_state: "local_only"',
            "indexedDB.open",
            'db.createObjectStore("operations"',
            'method: "POST"',
            '/sync`',
            'state.serverSyncEnabled',
            '"duplicate_same_payload"',
            '"waiting_for_media_upload"',
            "allMediaAttached",
            "sha256Blob",
            '/uploads/${encodeURIComponent(media.upload_id)}:complete',
            "mediaUploadEnabled",
            'data-attach-kind="photo"',
            "SECURE_LOCAL_VAULT_IMPLEMENTED = true",
            "state.vault?.ready",
            "initializePersistentStorage",
            "No project evidence is written to plaintext browser storage",
            "Field capture is locked until secure offline storage is provisioned",
        ):
            source = self.html if "capture=" in token or "data-attach-kind" in token else self.js
            self.assertIn(token, source)
        self.assertIn("/reports", self.js)
        self.assertIn("/ai-jobs", self.js)
        self.assertIn('id="findingAuthority"', self.html)
        self.assertIn("AI DRAFT — NOT VERIFIED", self.html)
        self.assertIn("HUMAN-VERIFIED FINDING", self.html)
        self.assertIn('id="publishReport"', self.html)
        self.assertIn('id="lifecyclePanel"', self.html)
        self.assertIn('data-lifecycle-event="repair_started"', self.html)
        self.assertIn('data-lifecycle-event="qa_passed"', self.html)
        self.assertIn('data-lifecycle-event="reopened"', self.html)
        self.assertIn('value="repair_closeout"', self.html)
        self.assertIn("canVerifyFindings()", self.js)
        self.assertIn("canPublishReports()", self.js)
        self.assertIn("canManageRepairs()", self.js)

    def test_user_isolated_encrypted_vault_contract(self) -> None:
        self.assertRegex(self.html, r'<script src="\./vault\.js(?:\?v=[^"]+)?" defer></script>')
        self.assertIn('name: "AES-GCM", length: 256', self.vault)
        self.assertIn('name: "HMAC", hash: "SHA-256"', self.vault)
        self.assertIn("false,\n          [\"encrypt\", \"decrypt\"]", self.vault)
        self.assertIn("crypto.subtle.exportKey", self.vault)
        self.assertIn("encrypted_blobs", self.vault)
        self.assertIn("BLOB_CHUNK_BYTES", self.vault)
        self.assertIn("project_scope", self.vault)
        self.assertIn("VAULT_SESSION_PRINCIPAL_KEY", self.js)
        self.assertIn("sessionStorage.removeItem(VAULT_SESSION_PRINCIPAL_KEY)", self.js)
        self.assertNotIn("localStorage.setItem(VAULT_SESSION_PRINCIPAL_KEY", self.js)

    def test_service_worker_caches_only_the_module_shell(self) -> None:
        for asset in ("./index.html", "./vault.js", "./manifest.webmanifest", "./icon.svg"):
            self.assertIn(asset, self.sw)
        for asset in re.findall(r'(?:href|src)="(\./(?:styles\.css|app\.js)\?v=[^"]+)"', self.html):
            self.assertIn(asset, self.sw)
        self.assertIn("new URL(self.registration.scope).pathname", self.sw)
        self.assertIn("url.pathname.startsWith(SCOPE_PATH)", self.sw)
        self.assertNotIn('"/api/', self.sw)
        self.assertIn('tarrant-roof-survey-shell-v', self.sw)

    def test_security_copy_does_not_overclaim_current_slice(self) -> None:
        self.assertIn("script-src 'self'", self.html)
        self.assertNotIn("script-src 'self' 'unsafe-inline'", self.html)
        self.assertIn("Checking project recording access", self.html)
        self.assertIn("not an AI finding or verified report", self.html)
        self.assertIn("no position invented", self.js)
        self.assertNotIn("Captures stay encrypted", self.html)


if __name__ == "__main__":
    unittest.main()
