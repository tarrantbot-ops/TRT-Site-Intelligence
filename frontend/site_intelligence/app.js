"use strict";

const $ = selector => document.querySelector(selector);
const $$ = selector => Array.from(document.querySelectorAll(selector));

const DB_NAME = "tarrant-roof-survey-field-shell";
const DB_VERSION = 3;
const MAX_LOCAL_MEDIA_BYTES = 250 * 1024 * 1024;
const MAX_CACHED_PLAN_BYTES = 75 * 1024 * 1024;
const PLAN_PREVIEW_DPI = 300;
const IMAGE_PREVIEW_MAX_DIMENSION = 4096;
const PLAN_CACHE_VERSION = 3;
const VAULT_SESSION_PRINCIPAL_KEY = "tarrant-roof-survey-active-principal";
const VIEW_MODE_KEY = "tarrant-roof-survey-view-mode";
// The encrypted implementation is present, but capture still requires a
// Roof Survey Portal server-sync receipt. A localhost-only deterministic harness
// retains the legacy plaintext database strictly for repeatable browser tests.
const SECURE_LOCAL_VAULT_IMPLEMENTED = true;
const ALLOWED_PLAN_EXTENSIONS = new Set(["pdf", "png", "jpg", "jpeg", "webp"]);
const PLAN_HINT = /(roof|site|aerial|eagle|drone|plan|drawing|layout|overall|r\d\.?\d?)/i;
const PIN_COLORS = new Set(["good", "maintenance", "repair", "critical", "information"]);

const state = {
  db: null,
  vault: null,
  vaultPrincipal: null,
  vaultDiagnostics: null,
  vaultLockedReason: null,
  storageInitialization: null,
  storageInitializationError: null,
  signInRedirecting: false,
  memory: { settings: new Map(), walks: new Map(), observations: new Map(), operations: new Map(), recordings: new Map() },
  projects: [],
  project: null,
  documents: null,
  commercial: null,
  plans: [],
  planDiscovery: null,
  plan: null,
  planBlob: null,
  planObjectUrl: null,
  walks: [],
  walk: null,
  observations: [],
  operations: [],
  deviceInstallationId: null,
  serverSyncEnabled: false,
  mediaUploadEnabled: false,
  mapRegistrationEnabled: false,
  aiEnabled: false,
  reportsEnabled: false,
  currentReport: null,
  serverBootstrap: null,
  mapLayers: [],
  roofSections: [],
  components: [],
  actor: null,
  syncInFlight: false,
  mediaSyncPromises: new Map(),
  prepareSyncPromise: null,
  currentGeo: null,
  currentHeading: null,
  geoWatchId: null,
  wakeLock: null,
  placementTarget: null,
  selectedObservation: null,
  mediaAttachTargetId: null,
  recorder: null,
  recorderStream: null,
  recorderChunks: [],
  recordingStoppedPromise: null,
  recordingTimer: null,
  objectUrls: [],
  drag: null,
  suppressMapClick: false,
  mapView: { scale: 1, x: 0, y: 0, baseLeft: 0, baseTop: 0, width: 0, height: 0 },
  mapPointers: new Map(),
  mapGesture: null,
  toastTimer: null
};

function selectedViewMode() {
  const saved = localStorage.getItem(VIEW_MODE_KEY);
  if (saved === "phone" || saved === "desktop") return saved;
  return matchMedia("(max-width: 760px)").matches ? "phone" : "desktop";
}

function applyViewMode(mode = selectedViewMode()) {
  const normalized = mode === "desktop" ? "desktop" : "phone";
  localStorage.setItem(VIEW_MODE_KEY, normalized);
  localStorage.setItem("tarrant-roof-survey-force-mobile", normalized === "phone" ? "1" : "0");
  document.body.classList.toggle("site-view-phone", normalized === "phone");
  document.body.classList.toggle("site-view-desktop", normalized === "desktop");
  for (const button of $$("[data-view-mode]")) {
    const selected = button.dataset.viewMode === normalized;
    button.setAttribute("aria-pressed", String(selected));
    button.title = selected
      ? `${button.textContent.trim()} view is active`
      : `Switch to ${button.textContent.trim()} view`;
  }
  if (state.plan) requestAnimationFrame(layoutPlanContent);
}

function uuid() {
  if (globalThis.crypto && typeof globalThis.crypto.randomUUID === "function") return globalThis.crypto.randomUUID();
  return `local-${Date.now()}-${Math.random().toString(16).slice(2)}`;
}

function localCaptureHarness() {
  return ["127.0.0.1", "localhost"].includes(location.hostname)
    && globalThis.__TRT_SITE_INTELLIGENCE_TEST_CAPTURE__ === true;
}

function persistentStorageReady() {
  return localCaptureHarness() || Boolean(state.vault?.ready);
}

function captureReady() {
  if (localCaptureHarness() && !state.serverSyncEnabled) return true;
  return (
    (localCaptureHarness() || Boolean(state.vault?.ready))
    && (state.serverSyncEnabled || Boolean(state.offlineCaptureGrant))
    && (localCaptureHarness() || state.actor?.capabilities?.includes("site_intelligence.capture"))
    && Boolean(activePlanLayerId())
  );
}

function escapeHtml(value) {
  return String(value == null ? "" : value)
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#039;");
}

function safeFileName(value) {
  return String(value || "capture")
    .replace(/[^a-zA-Z0-9._-]+/g, "_")
    .replace(/^_+|_+$/g, "")
    .slice(0, 90) || "capture";
}

function extension(name) {
  const match = String(name || "").toLowerCase().match(/\.([a-z0-9]+)$/);
  return match ? match[1] : "";
}

function formatBytes(bytes) {
  let n = Number(bytes) || 0;
  const units = ["B", "KB", "MB", "GB"];
  let index = 0;
  while (n >= 1024 && index < units.length - 1) { n /= 1024; index += 1; }
  return `${index ? n.toFixed(n >= 10 ? 1 : 2) : Math.round(n)} ${units[index]}`;
}

function formatWhen(value) {
  const date = value ? new Date(value) : null;
  if (!date || Number.isNaN(date.getTime())) return "Time unavailable";
  return new Intl.DateTimeFormat(undefined, { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" }).format(date);
}

function formatCoordinate(value) {
  const number = Number(value);
  return Number.isFinite(number) ? number.toFixed(5) : "Unavailable";
}

function clamp(value, low = 0, high = 1) {
  return Math.min(high, Math.max(low, Number(value) || 0));
}

function mapViewReady() {
  return Boolean(state.plan && state.mapView.width > 0 && state.mapView.height > 0 && !$("#planContent").hidden);
}

function updateMapNavigation() {
  const navigation = $("#mapNavigation");
  if (!navigation) return;
  const ready = mapViewReady();
  navigation.hidden = !ready;
  $("#zoomLevel").textContent = `${Math.round(state.mapView.scale * 100)}%`;
  $("#zoomOut").disabled = !ready || state.mapView.scale <= 1.001;
  $("#zoomIn").disabled = !ready || state.mapView.scale >= 3.999;
  $("#fitMap").disabled = !ready;
}

function clampMapTranslation(scale, x, y) {
  const surface = $("#planSurface");
  const width = state.mapView.width * scale;
  const height = state.mapView.height * scale;
  const viewportWidth = surface.clientWidth;
  const viewportHeight = surface.clientHeight;
  const clampAxis = (value, extent, viewport, baseOffset) => {
    if (extent <= viewport + 0.5) return 0;
    const low = viewport - baseOffset - extent;
    const high = -baseOffset;
    return Math.min(high, Math.max(low, value));
  };
  return {
    x: clampAxis(x, width, viewportWidth, state.mapView.baseLeft),
    y: clampAxis(y, height, viewportHeight, state.mapView.baseTop)
  };
}

function applyMapView(scale, x, y) {
  if (!mapViewReady()) return;
  const nextScale = Math.min(4, Math.max(1, Number(scale) || 1));
  const next = clampMapTranslation(nextScale, Number(x) || 0, Number(y) || 0);
  state.mapView.scale = nextScale;
  state.mapView.x = next.x;
  state.mapView.y = next.y;
  const content = $("#planContent");
  // Give the image real layout pixels at the active zoom. Scaling the fitted
  // layer as a GPU texture made Chrome enlarge its low-resolution fit raster,
  // while the underlying plan retains its verified preview dimensions.
  content.style.width = `${state.mapView.width * nextScale}px`;
  content.style.height = `${state.mapView.height * nextScale}px`;
  content.style.transform = `translate3d(${next.x}px,${next.y}px,0)`;
  $("#planSurface").classList.toggle("zoomed", nextScale > 1.01);
  updateMapNavigation();
}

function resetMapView() {
  state.mapPointers.clear();
  state.mapGesture = null;
  applyMapView(1, 0, 0);
}

function layoutPlanContent() {
  const surface = $("#planSurface");
  const content = $("#planContent");
  const image = $("#planImage");
  if (!state.plan || !surface.clientWidth || !surface.clientHeight || image.hidden) {
    content.hidden = true;
    updateMapNavigation();
    return;
  }
  let width = surface.clientWidth;
  let height = surface.clientHeight;
  if (!image.hidden && image.naturalWidth && image.naturalHeight) {
    const imageAspect = image.naturalWidth / image.naturalHeight;
    const viewportAspect = surface.clientWidth / surface.clientHeight;
    width = viewportAspect > imageAspect ? surface.clientHeight * imageAspect : surface.clientWidth;
    height = viewportAspect > imageAspect ? surface.clientHeight : surface.clientWidth / imageAspect;
  }
  const baseLeft = (surface.clientWidth - width) / 2;
  const baseTop = (surface.clientHeight - height) / 2;
  Object.assign(state.mapView, { scale: 1, x: 0, y: 0, baseLeft, baseTop, width, height });
  content.style.left = `${baseLeft}px`;
  content.style.top = `${baseTop}px`;
  content.style.width = `${width}px`;
  content.style.height = `${height}px`;
  content.hidden = false;
  applyMapView(1, 0, 0);
}

function mapNormalizedPoint(clientX, clientY, { clampToPlan = false } = {}) {
  if (!mapViewReady()) return null;
  const rect = $("#planContent").getBoundingClientRect();
  if (!rect.width || !rect.height) return null;
  let x = (clientX - rect.left) / rect.width;
  let y = (clientY - rect.top) / rect.height;
  if (!clampToPlan && (x < 0 || x > 1 || y < 0 || y > 1)) return null;
  if (clampToPlan) {
    x = clamp(x);
    y = clamp(y);
  }
  return { x, y };
}

function zoomMapAt(nextScale, clientX, clientY) {
  if (!mapViewReady()) return;
  const surfaceRect = $("#planSurface").getBoundingClientRect();
  const anchorX = Number.isFinite(clientX) ? clientX : surfaceRect.left + surfaceRect.width / 2;
  const anchorY = Number.isFinite(clientY) ? clientY : surfaceRect.top + surfaceRect.height / 2;
  const contentX = (anchorX - surfaceRect.left - state.mapView.baseLeft - state.mapView.x) / state.mapView.scale;
  const contentY = (anchorY - surfaceRect.top - state.mapView.baseTop - state.mapView.y) / state.mapView.scale;
  const scale = Math.min(4, Math.max(1, nextScale));
  const x = anchorX - surfaceRect.left - state.mapView.baseLeft - contentX * scale;
  const y = anchorY - surfaceRect.top - state.mapView.baseTop - contentY * scale;
  applyMapView(scale, x, y);
}

function changeMapZoom(direction) {
  if (!mapViewReady()) {
    showToast("Choose a project plan before zooming");
    return;
  }
  const factor = direction > 0 ? 1.25 : 0.8;
  zoomMapAt(state.mapView.scale * factor);
}

function focusObservationOnMap(observation) {
  const site = observation?.site_position;
  if (!site || !mapViewReady()) return false;
  const surface = $("#planSurface");
  const scale = Math.max(2, state.mapView.scale);
  const x = surface.clientWidth / 2 - state.mapView.baseLeft - clamp(site.normalized_x) * state.mapView.width * scale;
  const y = surface.clientHeight / 2 - state.mapView.baseTop - clamp(site.normalized_y) * state.mapView.height * scale;
  applyMapView(scale, x, y);
  return true;
}

function pointerPair() {
  return Array.from(state.mapPointers.entries()).slice(0, 2);
}

function mapPointerDown(event) {
  if (!mapViewReady() || event.target.closest(".map-pin")) return;
  if (event.pointerType === "mouse" && event.button !== 0) return;
  const surface = $("#planSurface");
  // A suspended/cancelled touch sequence can strand a pointer ID in Safari.
  // A new primary pointer is a new deliberate gesture, so discard only that
  // stale gesture state before starting it. The second finger in a live pinch
  // is not primary and therefore keeps the active pair intact.
  if (event.isPrimary && !state.mapPointers.has(event.pointerId)) {
    state.mapPointers.clear();
    state.mapGesture = null;
    state.suppressMapClick = false;
  }
  state.mapPointers.set(event.pointerId, { x: event.clientX, y: event.clientY });
  surface.setPointerCapture?.(event.pointerId);
  if (state.mapPointers.size === 1) {
    state.mapGesture = {
      kind: "pan",
      pointerId: event.pointerId,
      startClientX: event.clientX,
      startClientY: event.clientY,
      startX: state.mapView.x,
      startY: state.mapView.y,
      moved: false
    };
    return;
  }
  const pair = pointerPair().map(([, point]) => point);
  const midpoint = { x: (pair[0].x + pair[1].x) / 2, y: (pair[0].y + pair[1].y) / 2 };
  const distance = Math.max(1, Math.hypot(pair[1].x - pair[0].x, pair[1].y - pair[0].y));
  const surfaceRect = surface.getBoundingClientRect();
  state.mapGesture = {
    kind: "pinch",
    startDistance: distance,
    startScale: state.mapView.scale,
    contentX: (midpoint.x - surfaceRect.left - state.mapView.baseLeft - state.mapView.x) / state.mapView.scale,
    contentY: (midpoint.y - surfaceRect.top - state.mapView.baseTop - state.mapView.y) / state.mapView.scale,
    moved: true
  };
  state.suppressMapClick = true;
  event.preventDefault();
}

function mapPointerMove(event) {
  if (!state.mapPointers.has(event.pointerId) || !mapViewReady()) return;
  state.mapPointers.set(event.pointerId, { x: event.clientX, y: event.clientY });
  const gesture = state.mapGesture;
  if (!gesture) return;
  if (gesture.kind === "pinch" && state.mapPointers.size >= 2) {
    const pair = pointerPair().map(([, point]) => point);
    const midpoint = { x: (pair[0].x + pair[1].x) / 2, y: (pair[0].y + pair[1].y) / 2 };
    const distance = Math.max(1, Math.hypot(pair[1].x - pair[0].x, pair[1].y - pair[0].y));
    const scale = Math.min(4, Math.max(1, gesture.startScale * distance / gesture.startDistance));
    const surfaceRect = $("#planSurface").getBoundingClientRect();
    const x = midpoint.x - surfaceRect.left - state.mapView.baseLeft - gesture.contentX * scale;
    const y = midpoint.y - surfaceRect.top - state.mapView.baseTop - gesture.contentY * scale;
    applyMapView(scale, x, y);
    event.preventDefault();
    return;
  }
  if (gesture.kind !== "pan" || gesture.pointerId !== event.pointerId || state.mapView.scale <= 1.01) return;
  const dx = event.clientX - gesture.startClientX;
  const dy = event.clientY - gesture.startClientY;
  if (Math.hypot(dx, dy) > 5) {
    gesture.moved = true;
    state.suppressMapClick = true;
  }
  applyMapView(state.mapView.scale, gesture.startX + dx, gesture.startY + dy);
  event.preventDefault();
}

function mapPointerEnd(event) {
  if (!state.mapPointers.has(event.pointerId)) return;
  state.mapPointers.delete(event.pointerId);
  const surface = $("#planSurface");
  try {
    if (!surface.hasPointerCapture || surface.hasPointerCapture(event.pointerId)) {
      surface.releasePointerCapture?.(event.pointerId);
    }
  } catch (_) {
    // Safari/Chromium can drop capture before pointercancel reaches the app.
    // The gesture state below still needs to settle deterministically.
  }
  if (state.mapPointers.size === 1 && state.mapGesture?.kind === "pinch") {
    const [pointerId, point] = state.mapPointers.entries().next().value;
    state.mapGesture = {
      kind: "pan",
      pointerId,
      startClientX: point.x,
      startClientY: point.y,
      startX: state.mapView.x,
      startY: state.mapView.y,
      moved: false
    };
  } else if (state.mapPointers.size === 0) {
    state.mapGesture = null;
    // Suppress only the compatibility click generated by this gesture. If the
    // browser emits no click after a moved touch, do not consume the employee's
    // next deliberate tap-to-place action.
    setTimeout(() => { state.suppressMapClick = false; }, 0);
  }
}

function mapWheel(event) {
  if (!mapViewReady()) return;
  event.preventDefault();
  const factor = event.deltaY < 0 ? 1.25 : 0.8;
  zoomMapAt(state.mapView.scale * factor, event.clientX, event.clientY);
}

function mapKeyDown(event) {
  if (!mapViewReady()) return;
  if (["+", "="].includes(event.key)) {
    event.preventDefault();
    zoomMapAt(state.mapView.scale * 1.5);
  } else if (event.key === "-") {
    event.preventDefault();
    zoomMapAt(state.mapView.scale / 1.5);
  } else if (["0", "Escape"].includes(event.key)) {
    event.preventDefault();
    resetMapView();
  }
}

function planFileByRelativePath(relativePath) {
  const identity = String(relativePath || "");
  if (!identity) return null;
  return state.plans.find(file => String(file.relative_path || "") === identity) || null;
}

function planPreviewTarget(file, page = 1, plan = state.plan) {
  const selectedPage = Math.max(1, Number(page) || 1);
  const sourceFile = planFileByRelativePath(plan?.source_document_relative_path);
  if (sourceFile && extension(sourceFile.name) === "pdf") {
    return {
      file: sourceFile,
      page: Math.max(1, Number(plan?.source_document_page) || selectedPage),
      uses_selected_record: String(sourceFile.path || "") === String(file?.path || "")
    };
  }
  return { file, page: selectedPage, uses_selected_record: true };
}

function planPreviewUrl(file, page = 1) {
  const target = planPreviewTarget(file, page);
  const projectId = encodeURIComponent(state.project.project_id);
  const path = encodeURIComponent(target.file.path);
  const resolution = extension(target.file.name) === "pdf"
    ? `dpi=${PLAN_PREVIEW_DPI}`
    : `max_dimension=${IMAGE_PREVIEW_MAX_DIMENSION}`;
  return `/api/batcher/projects/${projectId}/site-intelligence/plan-preview?path=${path}&page=${target.page}&${resolution}`;
}

function planPreviewMode(plan = state.plan) {
  const target = planPreviewTarget(plan, plan?.page || 1, plan);
  return extension(target.file?.name) === "pdf" ? "pdf-300dpi" : "image-pixels";
}

function planCacheKey(plan, projectId = state.project?.project_id) {
  const identity = String(
    plan?.source_document_relative_path || plan?.relative_path || plan?.name || "project-plan"
  ).slice(0, 500);
  const page = Math.max(1, Number(plan?.source_document_page || plan?.page) || 1);
  return `plan-cache:v${PLAN_CACHE_VERSION}:${planPreviewMode(plan)}:${projectId}:${identity}:page-${page}`;
}

async function cacheSelectedPlan(file) {
  if (!state.project || !state.plan || !navigator.onLine) return;
  const selectedProjectId = state.project.project_id;
  const selectedPath = state.plan.path;
  const selectedPage = state.plan.page;
  const previewTarget = planPreviewTarget(file, selectedPage);
  const previewMode = planPreviewMode();
  const selectedCacheKey = planCacheKey(state.plan, selectedProjectId);
  try {
    const response = await fetch(planPreviewUrl(file, selectedPage), { credentials: "same-origin" });
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    const contentLength = Number(response.headers.get("content-length")) || 0;
    if (contentLength > MAX_CACHED_PLAN_BYTES) throw new Error(`plan exceeds ${formatBytes(MAX_CACHED_PLAN_BYTES)}`);
    const blob = await response.blob();
    if (blob.size > MAX_CACHED_PLAN_BYTES) throw new Error(`plan exceeds ${formatBytes(MAX_CACHED_PLAN_BYTES)}`);
    const estimate = navigator.storage?.estimate ? await navigator.storage.estimate() : null;
    if (estimate?.quota && estimate?.usage && estimate.quota - estimate.usage < blob.size * 1.2) {
      throw new Error("browser storage is too low for offline plan caching");
    }
    const sourceSha256 = response.headers.get("x-trt-source-sha256");
    const sourceBytesHeader = response.headers.get("x-trt-source-bytes");
    const pageCountHeader = response.headers.get("x-trt-source-page-count");
    const previewWidthHeader = response.headers.get("x-trt-preview-width");
    const previewHeightHeader = response.headers.get("x-trt-preview-height");
    const previewDpiHeader = response.headers.get("x-trt-preview-dpi");
    const sourceBytes = Number(sourceBytesHeader);
    const pageCount = Number(pageCountHeader);
    const previewWidth = Number(previewWidthHeader);
    const previewHeight = Number(previewHeightHeader);
    const previewDpi = Number(previewDpiHeader);
    if ((previewMode === "pdf-300dpi" && previewDpi !== PLAN_PREVIEW_DPI) || previewWidth < 1 || previewHeight < 1) {
      throw new Error(previewMode === "pdf-300dpi"
        ? `server did not return a verified ${PLAN_PREVIEW_DPI} DPI plan sheet`
        : "server did not return verified image dimensions");
    }
    const stillSelected = (
      state.project?.project_id === selectedProjectId
      && state.plan?.path === selectedPath
      && Number(state.plan?.page || 1) === Number(selectedPage)
    );
    if (stillSelected) {
      state.planBlob = blob;
      if (previewTarget.uses_selected_record) {
        if (/^[0-9a-f]{64}$/.test(sourceSha256 || "")) state.plan.source_sha256 = sourceSha256;
        if (sourceBytesHeader !== null && Number.isFinite(sourceBytes) && sourceBytes >= 0) state.plan.source_bytes = sourceBytes;
      } else {
        if (/^[0-9a-f]{64}$/.test(sourceSha256 || "")) state.plan.preview_source_sha256 = sourceSha256;
        if (sourceBytesHeader !== null && Number.isFinite(sourceBytes) && sourceBytes >= 0) state.plan.preview_source_bytes = sourceBytes;
      }
      if (pageCountHeader !== null && Number.isFinite(pageCount) && pageCount >= 1) state.plan.preview_page_count = pageCount;
      if (previewWidthHeader !== null && Number.isFinite(previewWidth) && previewWidth >= 1) state.plan.preview_width = previewWidth;
      if (previewHeightHeader !== null && Number.isFinite(previewHeight) && previewHeight >= 1) state.plan.preview_height = previewHeight;
      if (previewDpiHeader !== null && Number.isFinite(previewDpi) && previewDpi >= 1) state.plan.preview_dpi = previewDpi;
      await dbPut("settings", { key: `plan:${selectedProjectId}`, value: state.plan });
    }
    await dbPut("settings", {
      key: selectedCacheKey,
      value: {
        blob,
        bytes: blob.size,
        mime_type: blob.type || response.headers.get("content-type") || "application/octet-stream",
        cache_version: PLAN_CACHE_VERSION,
        preview_mode: previewMode,
        preview_dpi: previewDpi,
        preview_width: previewWidth,
        preview_height: previewHeight,
        source_sha256: sourceSha256 || "",
        source_relative_path: previewTarget.file.relative_path || previewTarget.file.name || "",
        source_page: previewTarget.page,
        cached_at: new Date().toISOString()
      }
    });
  } catch (error) {
    showToast(`Plan selected, but offline copy was not saved: ${error.message}`, true);
  }
}

function showToast(message, error = false) {
  const toast = $("#toast");
  clearTimeout(state.toastTimer);
  const walkStatus = $("#walkScreen:not([hidden]) .walk-status");
  if (walkStatus) {
    const protectedTop = walkStatus.getBoundingClientRect().top;
    const bottom = Math.max(20, Math.ceil(globalThis.innerHeight - protectedTop + 10));
    toast.style.setProperty("--toast-bottom", `${bottom}px`);
    toast.classList.add("above-actions");
  } else {
    toast.style.removeProperty("--toast-bottom");
    toast.classList.remove("above-actions");
  }
  toast.textContent = String(message || "");
  toast.classList.toggle("error", Boolean(error));
  toast.classList.add("show");
  state.toastTimer = setTimeout(() => toast.classList.remove("show"), 3400);
}

function setLoading(loading, label = "Loading project…") {
  const overlay = $("#loading");
  overlay.hidden = !loading;
  const text = overlay.querySelector("b");
  if (text) text.textContent = label;
}

function showDialog(dialog) {
  if (typeof dialog.showModal === "function") {
    if (!dialog.open) dialog.showModal();
  } else {
    dialog.setAttribute("open", "");
  }
}

function signInUrl() {
  return `/login/?next=${encodeURIComponent(location.pathname + location.search)}`;
}

function redirectToSignIn() {
  if (state.signInRedirecting) return;
  state.signInRedirecting = true;
  $("#projectList").innerHTML = "";
  $("#projectCount").textContent = "Sign-in required";
  $("#authError").hidden = false;
  $("#authError a").href = signInUrl();
  setLoading(false);
  location.replace(signInUrl());
}

async function api(path) {
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), 20000);
  try {
    const response = await fetch(path, { credentials: "same-origin", headers: { Accept: "application/json" }, signal: controller.signal });
    let payload = {};
    try { payload = await response.json(); } catch (error) { if (controller.signal.aborted) throw error; }
    if (!response.ok) {
      const error = new Error(payload.detail || payload.error?.message || `HTTP ${response.status}`);
      error.status = response.status;
      throw error;
    }
    return payload;
  } catch (error) {
    if (controller.signal.aborted) throw new Error("The portal did not respond within 20 seconds. Check your connection and try again");
    throw error;
  } finally {
    clearTimeout(timeout);
  }
}

async function apiJson(path, body) {
  const response = await fetch(path, {
    method: "POST",
    credentials: "same-origin",
    headers: { Accept: "application/json", "Content-Type": "application/json" },
    body: JSON.stringify(body)
  });
  let payload = {};
  try { payload = await response.json(); } catch (_) { /* response may be empty */ }
  if (!response.ok && response.status !== 207) {
    const error = new Error(payload.detail || payload.error?.message || `HTTP ${response.status}`);
    error.status = response.status;
    error.code = payload.error?.code || "http_error";
    error.payload = payload;
    throw error;
  }
  return payload;
}

function canonicalValue(value) {
  if (Array.isArray(value)) return value.map(canonicalValue);
  if (value && typeof value === "object") {
    return Object.fromEntries(Object.keys(value).sort().map(key => [key, canonicalValue(value[key])]));
  }
  return value;
}

async function sha256Hex(value) {
  const bytes = new TextEncoder().encode(JSON.stringify(canonicalValue(value)));
  const digest = await crypto.subtle.digest("SHA-256", bytes);
  return Array.from(new Uint8Array(digest), byte => byte.toString(16).padStart(2, "0")).join("");
}

async function sha256Blob(blob) {
  const digest = await crypto.subtle.digest("SHA-256", await blob.arrayBuffer());
  return Array.from(new Uint8Array(digest), byte => byte.toString(16).padStart(2, "0")).join("");
}

function openDatabase() {
  return new Promise(resolve => {
    if (!("indexedDB" in globalThis)) { resolve(null); return; }
    const request = indexedDB.open(DB_NAME, DB_VERSION);
    request.onupgradeneeded = () => {
      const db = request.result;
      if (!db.objectStoreNames.contains("settings")) db.createObjectStore("settings", { keyPath: "key" });
      if (!db.objectStoreNames.contains("walks")) {
        const walks = db.createObjectStore("walks", { keyPath: "id" });
        walks.createIndex("project_id", "project_id", { unique: false });
      }
      if (!db.objectStoreNames.contains("observations")) {
        const observations = db.createObjectStore("observations", { keyPath: "id" });
        observations.createIndex("project_id", "project_id", { unique: false });
        observations.createIndex("walk_id", "walk_id", { unique: false });
      }
      if (!db.objectStoreNames.contains("recordings")) {
        const recordings = db.createObjectStore("recordings", { keyPath: "id" });
        recordings.createIndex("project_id", "project_id", { unique: false });
      }
      if (!db.objectStoreNames.contains("operations")) {
        const operations = db.createObjectStore("operations", { keyPath: "id" });
        operations.createIndex("project_id", "project_id", { unique: false });
        operations.createIndex("state", "state", { unique: false });
      }
    };
    request.onsuccess = () => resolve(request.result);
    request.onerror = () => resolve(null);
    request.onblocked = () => resolve(null);
  });
}

function idbRequest(request) {
  return new Promise((resolve, reject) => {
    request.onsuccess = () => resolve(request.result);
    request.onerror = () => reject(request.error || new Error("IndexedDB request failed"));
  });
}

async function dbPut(storeName, value) {
  if (state.vault?.ready) return await state.vault.put(storeName, value);
  if (!state.db) {
    const key = storeName === "settings" ? value.key : value.id;
    state.memory[storeName].set(key, structuredClone(value));
    return value;
  }
  const transaction = state.db.transaction(storeName, "readwrite");
  await idbRequest(transaction.objectStore(storeName).put(value));
  return value;
}

async function dbGet(storeName, key) {
  if (state.vault?.ready) return await state.vault.get(storeName, key);
  if (!state.db) return state.memory[storeName].get(key) || null;
  const transaction = state.db.transaction(storeName, "readonly");
  return (await idbRequest(transaction.objectStore(storeName).get(key))) || null;
}

async function dbDelete(storeName, key) {
  if (state.vault?.ready) {
    await state.vault.delete(storeName, key);
    return;
  }
  if (!state.db) {
    state.memory[storeName].delete(key);
    return;
  }
  const transaction = state.db.transaction(storeName, "readwrite");
  await idbRequest(transaction.objectStore(storeName).delete(key));
}

async function dbGetByProject(storeName, projectId) {
  if (state.vault?.ready) return await state.vault.getByProject(storeName, projectId);
  if (!state.db) {
    return Array.from(state.memory[storeName].values()).filter(item => item.project_id === projectId);
  }
  const transaction = state.db.transaction(storeName, "readonly");
  return await idbRequest(transaction.objectStore(storeName).index("project_id").getAll(projectId));
}

function normalizedPrincipal(value) {
  return String(value || "").trim().toLowerCase();
}

function closeEncryptedVault(reason = null) {
  stopGeolocation();
  state.recorderStream?.getTracks().forEach(track => track.stop());
  if (state.recorder?.state === "recording") state.recorder.stop();
  state.offlineCaptureGrant = null;
  state.vault?.close?.();
  state.vault = null;
  state.vaultPrincipal = null;
  state.vaultDiagnostics = null;
  state.vaultLockedReason = reason;
  state.memory = { settings: new Map(), walks: new Map(), observations: new Map(), operations: new Map(), recordings: new Map() };
}

async function openEncryptedVault(principal) {
  if (!SECURE_LOCAL_VAULT_IMPLEMENTED || !globalThis.TRTSiteIntelligenceVault?.EncryptedVault) {
    throw new Error("The encrypted field vault module is unavailable");
  }
  const normalized = normalizedPrincipal(principal);
  if (!normalized) throw new Error("Roof Survey Portal did not identify the signed-in employee");
  if (state.vault?.ready && state.vaultPrincipal === normalized) return state.vault;
  closeEncryptedVault();
  const vault = await globalThis.TRTSiteIntelligenceVault.EncryptedVault.open(normalized);
  const diagnostics = await vault.diagnostics();
  if (diagnostics.key_exportable) {
    vault.close();
    throw new Error("The browser created an exportable field-vault key");
  }
  state.vault = vault;
  state.vaultPrincipal = normalized;
  state.vaultDiagnostics = diagnostics;
  state.vaultLockedReason = null;
  sessionStorage.setItem(VAULT_SESSION_PRINCIPAL_KEY, normalized);
  return vault;
}

async function initializePersistentStorage() {
  if (localCaptureHarness()) {
    state.db = await openDatabase();
    return;
  }
  if (!globalThis.isSecureContext || !SECURE_LOCAL_VAULT_IMPLEMENTED) {
    state.vaultLockedReason = "A secure HTTPS connection is required for encrypted field storage";
    return;
  }
  try {
    const identity = await api("/api/auth/me");
    if (!identity.authenticated || !identity.user) {
      sessionStorage.removeItem(VAULT_SESSION_PRINCIPAL_KEY);
      state.vaultLockedReason = "Sign in to unlock this employee's encrypted field vault";
      redirectToSignIn();
      return;
    }
    await openEncryptedVault(identity.user);
  } catch (error) {
    const priorPrincipal = sessionStorage.getItem(VAULT_SESSION_PRINCIPAL_KEY);
    if (!priorPrincipal || navigator.onLine) {
      state.vaultLockedReason = error.message || "The encrypted field vault could not be unlocked";
      return;
    }
    // sessionStorage survives a same-tab offline reload but is removed when
    // the browsing session closes. This preserves an interrupted field walk
    // without silently unlocking a prior employee's vault on a new session.
    await openEncryptedVault(priorPrincipal);
  }
}

async function waitForStorageInitialization() {
  if (!state.storageInitialization) return;
  let timeout;
  try {
    await Promise.race([
      state.storageInitialization,
      new Promise((_, reject) => {
        timeout = setTimeout(() => reject(new Error("Browser storage is still opening. Try the project again in a moment")), 20000);
      })
    ]);
    if (state.storageInitializationError) throw new Error(state.storageInitializationError);
  } finally {
    clearTimeout(timeout);
  }
}

function siteIntelligenceApi(projectId = state.project?.project_id) {
  return `/api/batcher/projects/${encodeURIComponent(projectId)}/site-intelligence`;
}

async function ensureDeviceInstallationId() {
  if (state.deviceInstallationId) return state.deviceInstallationId;
  const saved = await dbGet("settings", "device-installation-id");
  state.deviceInstallationId = saved?.value || uuid();
  if (!saved?.value) await dbPut("settings", { key: "device-installation-id", value: state.deviceInstallationId });
  return state.deviceInstallationId;
}

function replaceOperation(operation) {
  const index = state.operations.findIndex(item => item.id === operation.id);
  if (index >= 0) state.operations[index] = operation;
  else state.operations.push(operation);
}

async function queueOperation(type, payload, dependsOn = []) {
  const operation = {
    id: uuid(),
    project_id: state.project.project_id,
    type,
    depends_on: [...new Set(dependsOn.filter(Boolean))],
    payload,
    payload_sha256: await sha256Hex(payload),
    state: "ready",
    attempt_count: 0,
    created_at: new Date().toISOString(),
    updated_at: new Date().toISOString(),
    receipt: null
  };
  await dbPut("operations", operation);
  replaceOperation(operation);
  return operation;
}

function activePlanLayerId(plan = state.plan) {
  if (!plan) return "";
  if (plan.map_layer_id && plan.registration_state === "approved") return String(plan.map_layer_id);
  if (state.serverSyncEnabled || !localCaptureHarness()) return "";
  const source = String(plan.relative_path || plan.name || "project-plan").replace(/\s+/g, " ").trim();
  return `project-document:${source}#page=${Math.max(1, Number(plan.page) || 1)}`.slice(0, 160);
}

function canManageLayers() {
  return Boolean(state.actor?.capabilities?.includes("site_intelligence.manage_layers"));
}

function canVerifyFindings() {
  return Boolean(state.actor?.capabilities?.includes("site_intelligence.verify"));
}

function canPublishReports() {
  return Boolean(state.actor?.capabilities?.includes("site_intelligence.publish_report"));
}

function canManageRepairs() {
  return Boolean(state.actor?.capabilities?.includes("site_intelligence.manage_repairs"));
}

function matchingServerLayer(plan = state.plan) {
  if (!plan) return null;
  const candidates = state.mapLayers.filter(layer => (
    String(layer.source_relative_path || "") === String(plan.relative_path || "")
    && Number(layer.source_page || 1) === Number(plan.page || 1)
    && (!plan.source_sha256 || String(layer.source_sha256 || "") === String(plan.source_sha256))
  ));
  return candidates.sort((left, right) => {
    const rank = value => value.state === "approved" ? 0 : value.state === "preview" ? 1 : 2;
    return rank(left) - rank(right) || Number(right.version || 0) - Number(left.version || 0);
  })[0] || null;
}

function planFileForLayer(layer) {
  if (!layer) return null;
  return state.plans.find(file => (
    String(file.relative_path || "") === String(layer.source_relative_path || "")
  )) || null;
}

function bestApprovedServerLayer() {
  return state.mapLayers
    .filter(layer => layer?.state === "approved" && planFileForLayer(layer))
    .sort((left, right) => (
      Number(right.version || 0) - Number(left.version || 0)
      || String(right.approved_at || right.created_at || "").localeCompare(String(left.approved_at || left.created_at || ""))
    ))[0] || null;
}

async function loadApprovedServerPlan() {
  const layer = bestApprovedServerLayer();
  if (!layer) return false;
  const file = planFileForLayer(layer);
  if (!file) return false;
  const activeWalkPlan = state.walk?.plan;
  if (activeWalkPlan && (
    String(activeWalkPlan.relative_path || "") !== String(layer.source_relative_path || "")
    || Number(activeWalkPlan.page || 1) !== Number(layer.source_page || 1)
  )) return false;

  const current = matchingServerLayer();
  if (current?.state === "approved") {
    await applyServerLayerToPlan(current);
    return false;
  }
  state.plan = {
    ...file,
    page: Math.max(1, Number(layer.source_page) || 1),
    selected_at: layer.approved_at || new Date().toISOString(),
    selection_authority: "approved_server_layer",
    selection_label: "Approved Project Plans map",
    registration_state: "preview_only"
  };
  await persistSelectedPlan();
  await cacheSelectedPlan(file);
  if (layer.source_sha256 && String(layer.source_sha256) !== String(state.plan.source_sha256 || "")) {
    state.plan.source_changed = true;
    state.plan.registration_state = "changed";
    await persistSelectedPlan();
    renderPlan();
    renderAll();
    showToast("The approved plan bytes changed in Project Plans · re-approval required", true);
    return true;
  }
  await applyServerLayerToPlan(layer);
  renderPlan();
  renderAll();
  showToast("Approved Project Plans site map loaded");
  return true;
}

async function loadMilestoneDiscoveredPlan() {
  if (!state.project || state.plan || !navigator.onLine) return false;
  let response;
  try {
    response = await api(`${siteIntelligenceApi()}/plan-discovery`);
  } catch (_) {
    return false;
  }
  state.planDiscovery = response;
  const candidate = response.candidate;
  if (!candidate?.path || !candidate?.relative_path || !candidate?.page) return false;
  const file = state.plans.find(item => (
    String(item.path || "") === String(candidate.path || "")
    && String(item.relative_path || "") === String(candidate.relative_path || "")
  ));
  if (!file) return false;
  state.plan = {
    ...file,
    // Keep the selected record's real extension for rendering/cache behavior.
    // A verified canonical PNG may represent a source PDF page; that PDF name
    // is display provenance, not the media type of the selected record.
    name: file.name,
    display_name: candidate.display_name || file.name,
    page: Math.max(1, Number(candidate.page) || 1),
    selected_at: new Date().toISOString(),
    registration_state: "preview_only",
    selection_authority: candidate.authority,
    selection_label: candidate.authority_label,
    selection_confidence: candidate.confidence,
    sheet_label: candidate.sheet_label || "",
    discovery_run_id: candidate.run_id || "",
    expected_source_sha256: candidate.expected_source_sha256 || "",
    canonical_page_number: candidate.canonical_page_number || null,
    source_document_name: candidate.source_document_name || file.name,
    source_document_relative_path: candidate.source_document_relative_path || file.relative_path,
    source_document_page: candidate.source_document_page || candidate.page,
    requires_human_approval: candidate.requires_human_approval !== false
  };
  await persistSelectedPlan();
  await cacheSelectedPlan(file);
  if (
    state.plan.expected_source_sha256
    && state.plan.source_sha256
    && String(state.plan.expected_source_sha256) !== String(state.plan.source_sha256 || "")
  ) {
    state.plan.source_changed = true;
    state.plan.registration_state = "changed";
    await persistSelectedPlan();
    renderPlan();
    renderAll();
    showToast("The selected plan bytes could not be verified · choose the current project plan", true);
    return true;
  }
  const existing = matchingServerLayer();
  if (existing) await applyServerLayerToPlan(existing);
  renderPlan();
  renderAll();
  const sheet = state.plan.sheet_label ? ` ${state.plan.sheet_label}` : "";
  const selectedBy = candidate.authority === "manual_user_selection" ? "User-selected plan" : "Project plan";
  showToast(`${selectedBy}${sheet} loaded · verify before field use`);
  return true;
}

async function persistSelectedPlan() {
  if (!state.project || !state.plan) return;
  await dbPut("settings", { key: `plan:${state.project.project_id}`, value: state.plan });
}

async function applyServerLayerToPlan(layer) {
  if (!state.plan) return;
  if (!layer) {
    delete state.plan.map_layer_id;
    delete state.plan.registration;
    delete state.plan.raster_access;
    state.plan.registration_state = "preview_only";
  } else {
    state.plan.map_layer_id = layer.map_layer_id;
    state.plan.registration_state = layer.state;
    state.plan.registration = layer.registration || null;
    state.plan.raster_access = layer.raster_access || null;
    state.plan.server_source_sha256 = layer.source_sha256 || null;
  }
  await persistSelectedPlan();
}

function replaceServerLayer(layer) {
  if (!layer?.map_layer_id) return;
  const index = state.mapLayers.findIndex(item => item.map_layer_id === layer.map_layer_id);
  if (index >= 0) state.mapLayers[index] = layer;
  else state.mapLayers.unshift(layer);
}

async function pollMapLayer(layerId) {
  for (let attempt = 0; attempt < 20; attempt += 1) {
    const response = await api(`${siteIntelligenceApi()}/map-layers/${encodeURIComponent(layerId)}`);
    const layer = response.map_layer;
    replaceServerLayer(layer);
    await applyServerLayerToPlan(layer);
    renderAll();
    if (!["queued", "processing"].includes(layer.state)) return layer;
    await new Promise(resolve => setTimeout(resolve, 250));
  }
  return matchingServerLayer();
}

async function registerSelectedPlan() {
  if (!state.plan || !state.mapRegistrationEnabled || !canManageLayers()) return null;
  state.plan.registration_operation_id ||= uuid();
  state.plan.registration_state = "registering";
  await persistSelectedPlan();
  renderAll();
  try {
    const response = await apiJson(`${siteIntelligenceApi()}/map-layers`, {
      client_operation_id: state.plan.registration_operation_id,
      source_relative_path: state.plan.relative_path,
      source_page: Math.max(1, Number(state.plan.page) || 1),
      site_name: "Main site"
    });
    let layer = response.map_layer;
    replaceServerLayer(layer);
    await applyServerLayerToPlan(layer);
    if (["queued", "processing"].includes(layer.state)) layer = await pollMapLayer(layer.map_layer_id);
    if (layer?.state === "preview") {
      showToast("Plan derivative ready · approve normalized field placement before capture");
    } else if (layer?.state === "approved") {
      showToast("Approved project plan is ready for field capture");
    } else if (layer?.state === "rejected" || layer?.state === "changed") {
      showToast("This plan version could not be approved; select the current project document", true);
    }
    return layer;
  } catch (error) {
    state.plan.registration_state = "registration_failed";
    await persistSelectedPlan();
    showToast(`Plan registration failed: ${error.message}`, true);
    return null;
  } finally {
    renderAll();
  }
}

async function approveSelectedPlan() {
  const layer = matchingServerLayer();
  if (!layer || layer.state !== "preview" || !canManageLayers()) return;
  const button = $("#approvePlan");
  button.disabled = true;
  try {
    state.plan.calibration_operation_id ||= uuid();
    state.plan.approval_operation_id ||= uuid();
    if (!layer.registration) {
      const calibrated = await apiJson(
        `${siteIntelligenceApi()}/map-layers/${encodeURIComponent(layer.map_layer_id)}/calibration`,
        {
          client_operation_id: state.plan.calibration_operation_id,
          method: "normalized_only",
          control_points: []
        }
      );
      replaceServerLayer(calibrated.map_layer);
    }
    const approved = await apiJson(
      `${siteIntelligenceApi()}/map-layers/${encodeURIComponent(layer.map_layer_id)}/approve`,
      {
        client_operation_id: state.plan.approval_operation_id,
        note: "Approved for normalized field placement; no survey or GPS-to-plan scale is asserted."
      }
    );
    replaceServerLayer(approved.map_layer);
    await applyServerLayerToPlan(approved.map_layer);
    showToast("Plan approved for normalized field placement · GPS remains separate evidence");
  } catch (error) {
    showToast(`Plan approval failed: ${error.message}`, true);
  } finally {
    button.disabled = false;
    renderAll();
  }
}

async function prepareOrApproveSelectedPlan() {
  const layer = matchingServerLayer();
  if (layer?.state === "preview") {
    await approveSelectedPlan();
    return;
  }
  if (!layer && state.plan && canManageLayers()) {
    await registerSelectedPlan();
  }
}

function serverWorldPosition(raw) {
  if (!raw) return null;
  return {
    latitude: Number(raw.latitude),
    longitude: Number(raw.longitude),
    altitude_meters: raw.altitude_meters != null && Number.isFinite(Number(raw.altitude_meters)) ? Number(raw.altitude_meters) : null,
    gps_accuracy_meters: Number(raw.gps_accuracy_meters),
    heading_degrees: raw.heading_degrees != null && Number.isFinite(Number(raw.heading_degrees)) ? Number(raw.heading_degrees) : null,
    pitch_degrees: raw.pitch_degrees != null && Number.isFinite(Number(raw.pitch_degrees)) ? Number(raw.pitch_degrees) : null,
    roll_degrees: raw.roll_degrees != null && Number.isFinite(Number(raw.roll_degrees)) ? Number(raw.roll_degrees) : null
  };
}

function serverSitePosition(site, method = "manual") {
  if (!site) return null;
  const layerId = site.capture_map_layer_id || activePlanLayerId();
  if (!layerId) return null;
  return {
    map_layer_id: layerId,
    roof_section_id: site.roof_section_id || null,
    normalized_x: Number(site.normalized_x),
    normalized_y: Number(site.normalized_y),
    placement_method: method === "manual_drag" ? "manual" : "capture_tap",
    placement_accuracy_meters: null
  };
}

async function ensureWalkStartQueued(walk = state.walk) {
  if (!walk || walk.resumed_from_server || walk.start_operation_id) return walk?.start_operation_id || null;
  const plan = walk.plan || state.plan;
  if (!plan) return null;
  const deviceInstallationId = await ensureDeviceInstallationId();
  const operation = await queueOperation("start_walk", {
    walk_id: walk.id,
    site_id: state.mapLayers.find(layer => layer.map_layer_id === activePlanLayerId(plan))?.site_id || null,
    map_layer_id: activePlanLayerId(plan),
    device_started_at: walk.started_at,
    location_consent: Boolean(walk.consented_at),
    device_installation_id: deviceInstallationId
  });
  walk.start_operation_id = operation.id;
  walk.sync_state = "queued";
  await dbPut("walks", walk);
  return operation.id;
}

async function queueTrackPoints(walk = state.walk) {
  const startOperationId = await ensureWalkStartQueued(walk);
  if (!walk || (!startOperationId && !walk.resumed_from_server)) return [];
  const unqueued = (walk.track_points || []).filter(point => !point.sync_operation_id);
  const queued = [];
  for (let offset = 0; offset < unqueued.length; offset += 100) {
    const points = unqueued.slice(offset, offset + 100);
    const operation = await queueOperation("append_track_points", {
      walk_id: walk.id,
      points: points.map(point => ({
        client_point_id: point.id,
        sequence: Number(point.sequence) || 0,
        captured_at: point.captured_at,
        position: serverWorldPosition(point)
      }))
    }, startOperationId ? [startOperationId] : []);
    points.forEach(point => { point.sync_operation_id = operation.id; });
    queued.push(operation.id);
  }
  if (queued.length) await dbPut("walks", walk);
  return queued;
}

async function queueObservationForSync(observation) {
  const walk = state.walks.find(item => item.id === observation.walk_id) || state.walk;
  const startOperationId = observation.server_only ? null : await ensureWalkStartQueued(walk);
  if ((!startOperationId && !walk?.resumed_from_server && !observation.server_only) || !observation.site_position) return [];
  if ((observation.media || []).length) {
    const ready = await syncObservationMedia(observation);
    if (!ready) return [];
  }
  const operations = [];
  const revisions = observation.pin_revisions || [];
  if (!observation.create_operation_id && !observation.server_only) {
    const initial = revisions[0]?.next || observation.site_position;
    const initialMedia = (observation.media || [])
      .filter(media => media.sync_state === "verified" && media.evidence_id);
    const operation = await queueOperation("create_observation", {
      observation_id: observation.id,
      walk_id: observation.walk_id,
      captured_at: observation.created_at,
      raw_position: serverWorldPosition(observation.raw_position),
      site_position: serverSitePosition(initial, revisions[0]?.method),
      title: observation.title || "Field observation",
      spoken_note: observation.note || "",
      category: PIN_COLORS.has(observation.category) ? observation.category : "information",
      severity: observation.severity || "info",
      evidence_ids: initialMedia.map(media => media.evidence_id)
    }, startOperationId ? [startOperationId] : []);
    initialMedia.forEach(media => { media.capture_operation_id = operation.id; });
    observation.create_operation_id = operation.id;
    observation.queued_revision_count = revisions.length ? 1 : 0;
    observation.sync_state = "queued";
    operations.push(operation.id);
  }
  let dependency = operations.at(-1) || observation.last_pin_operation_id || observation.create_operation_id;
  for (const revision of revisions.slice(Number(observation.queued_revision_count) || 0)) {
    const operation = await queueOperation("append_pin_revision", {
      observation_id: observation.id,
      site_position: serverSitePosition(revision.next || observation.site_position, revision.method),
      reason: revision.reason || "Field pin correction"
    }, dependency ? [dependency] : []);
    dependency = operation.id;
    observation.last_pin_operation_id = operation.id;
    observation.queued_revision_count = (Number(observation.queued_revision_count) || 0) + 1;
    operations.push(operation.id);
  }
  for (const media of (observation.media || []).filter(item => (
    item.sync_state === "verified"
    && item.evidence_id
    && !item.attached_to_observation
    && !item.capture_operation_id
    && !item.attachment_operation_id
  ))) {
    const operation = await queueOperation("attach_observation_evidence", {
      observation_id: observation.id,
      evidence_ids: [media.evidence_id],
      relationship: "supporting"
    }, dependency ? [dependency] : []);
    media.attachment_operation_id = operation.id;
    dependency = operation.id;
    observation.last_evidence_operation_id = operation.id;
    operations.push(operation.id);
  }
  await dbPut("observations", observation);
  return operations;
}

async function prepareWalkOperations(walk = state.walk, includeEnd = false) {
  if (!walk || walk.server_only) return [];
  const startOperationId = await ensureWalkStartQueued(walk);
  if (!startOperationId && !walk.resumed_from_server) return [];
  const dependencies = [...(startOperationId ? [startOperationId] : []), ...(await queueTrackPoints(walk))];
  for (const observation of state.observations.filter(item => item.walk_id === walk.id)) {
    dependencies.push(...await queueObservationForSync(observation));
    if (observation.create_operation_id) dependencies.push(observation.create_operation_id);
    if (observation.last_pin_operation_id) dependencies.push(observation.last_pin_operation_id);
    if (observation.last_evidence_operation_id) dependencies.push(observation.last_evidence_operation_id);
  }
  const mediaBlocked = state.observations.some(observation => (
    observation.walk_id === walk.id
    && !observation.server_only
    && (!observation.site_position || ((observation.media || []).length && !observation.create_operation_id))
  ));
  if (includeEnd && walk.end_queue_requested && !walk.end_operation_id && !mediaBlocked) {
    const operation = await queueOperation("end_walk", {
      walk_id: walk.id,
      device_ended_at: walk.ended_at || new Date().toISOString()
    }, [...new Set(dependencies)]);
    walk.end_operation_id = operation.id;
    await dbPut("walks", walk);
    dependencies.push(operation.id);
  }
  return [...new Set(dependencies)];
}

async function syncObservationMedia(observation) {
  const existing = state.mediaSyncPromises.get(observation.id);
  if (existing) return existing;
  const pending = syncObservationMediaOnce(observation).finally(() => {
    state.mediaSyncPromises.delete(observation.id);
  });
  state.mediaSyncPromises.set(observation.id, pending);
  return pending;
}

async function syncObservationMediaOnce(observation) {
  const mediaRows = observation.media || [];
  if (!mediaRows.length) return true;
  if (!state.mediaUploadEnabled || !navigator.onLine) {
    observation.sync_state = "waiting_for_media_upload";
    await dbPut("observations", observation);
    return false;
  }
  for (const media of mediaRows) {
    if (media.sync_state === "verified" && media.evidence_id) continue;
    if (!(media.blob instanceof Blob)) {
      media.sync_state = "needs_attention";
      media.last_error = { code: "local_media_missing", message: "The local evidence blob is unavailable" };
      observation.sync_state = "waiting_for_media_upload";
      await dbPut("observations", observation);
      return false;
    }
    try {
      media.evidence_id ||= media.id || uuid();
      media.upload_operation_id ||= uuid();
      media.sha256 ||= await sha256Blob(media.blob);
      media.sync_state = "requesting_upload";
      await dbPut("observations", observation);
      const created = await apiJson(`${siteIntelligenceApi()}/uploads`, {
        evidence_id: media.evidence_id,
        client_operation_id: media.upload_operation_id,
        evidence_type: media.type,
        original_name: media.name,
        mime_type: media.mime_type,
        bytes: media.size_bytes,
        sha256: media.sha256,
        captured_at: media.captured_at
      });
      const session = created.upload_session || {};
      media.upload_id = session.upload_id || media.upload_id;
      if (session.status !== "verified") {
        if (!session.upload?.url) throw new Error("Roof Survey Portal did not return an upload destination");
        media.sync_state = "uploading";
        await dbPut("observations", observation);
        if (session.upload.protocol === "trt-chunks-v1") {
          await uploadMediaChunks(session.upload, media.blob);
        } else if (localCaptureHarness()) {
          const uploaded = await fetch(session.upload.url, { method: session.upload.method || "PUT", headers: session.upload.headers || {}, body: media.blob, credentials: "omit" });
          if (!uploaded.ok) { const error = new Error(`Evidence upload failed with HTTP ${uploaded.status}`); error.status = uploaded.status; throw error; }
        } else {
          throw new Error("Secure recording transport is not available");
        }
      }
      const completed = session.status === "verified"
        ? { evidence: session.evidence }
        : await apiJson(`${siteIntelligenceApi()}/uploads/${encodeURIComponent(media.upload_id)}:complete`, {});
      const evidence = completed.evidence;
      if (!evidence || evidence.sha256 !== media.sha256) throw new Error("Roof Survey Portal evidence receipt did not match the local hash");
      media.evidence_id = evidence.evidence_id;
      media.server_evidence = evidence;
      media.sync_state = "verified";
      media.last_error = null;
      await dbPut("observations", observation);
    } catch (error) {
      if (error.status === 410 || error.code === "upload_expired") {
        media.upload_id = null;
      }
      media.sync_state = error.status === 401 || error.status === 403 ? "needs_attention" : "retry_wait";
      media.last_error = { code: error.code || "media_upload_failed", message: error.message };
      observation.sync_state = "waiting_for_media_upload";
      await dbPut("observations", observation);
      return false;
    }
  }
  // A later bootstrap/reconnect pass may revisit media that was already
  // verified and attached by the accepted observation receipt. Do not
  // downgrade that authoritative state or the next reload can repeat work.
  const allMediaAttached = mediaRows.every(media => (
    media.sync_state === "verified" && media.evidence_id && media.attached_to_observation
  ));
  observation.sync_state = observation.authority_state === "server_recorded" && allMediaAttached
    ? "synced"
    : "media_verified";
  await dbPut("observations", observation);
  return true;
}

async function applySyncReceipt(operation, receipt) {
  operation.state = receipt.state;
  operation.updated_at = new Date().toISOString();
  operation.receipt = receipt;
  if (receipt.state === "retryable_error" || receipt.state === "blocked_dependency") {
    operation.attempt_count = (Number(operation.attempt_count) || 0) + 1;
    operation.state = "retry_wait";
    operation.next_attempt_at = new Date(Date.now() + Math.min(60_000, 1000 * (2 ** operation.attempt_count))).toISOString();
  } else if (receipt.state === "permanent_error") {
    operation.state = "needs_attention";
  }
  await dbPut("operations", operation);
  replaceOperation(operation);

  const resource = receipt.resource;
  if (!resource) return;
  if (operation.type === "start_walk" || operation.type === "end_walk") {
    const walk = state.walks.find(item => item.id === resource.walk_id);
    if (walk) {
      walk.server_record = resource;
      walk.sync_state = operation.type === "end_walk" && resource.status === "ended" ? "synced" : "server_applied";
      await dbPut("walks", walk);
    }
  } else if (["create_observation", "append_pin_revision", "attach_observation_evidence"].includes(operation.type)) {
    const observation = state.observations.find(item => item.id === resource.observation_id);
    if (observation) {
      observation.server_record = resource;
      observation.display_code = resource.display_code || observation.display_code;
      observation.authority_state = "server_recorded";
      if (operation.type === "create_observation") {
        (observation.media || [])
          .filter(media => media.capture_operation_id === operation.id)
          .forEach(media => { media.attached_to_observation = true; });
      }
      if (operation.type === "attach_observation_evidence") {
        (observation.media || [])
          .filter(media => media.attachment_operation_id === operation.id)
          .forEach(media => { media.attached_to_observation = true; });
      }
      const pendingMedia = (observation.media || []).some(media => (
        media.sync_state !== "verified" || !media.attached_to_observation
      ));
      observation.sync_state = pendingMedia ? "waiting_for_media_upload" : "synced";
      await dbPut("observations", observation);
    }
  }
}

async function syncProjectOperations() {
  if (!state.project || !state.serverSyncEnabled || !navigator.onLine || state.syncInFlight) return;
  state.syncInFlight = true;
  try {
    state.operations = (await dbGetByProject("operations", state.project.project_id))
      .sort((a, b) => String(a.created_at).localeCompare(String(b.created_at)));
    const now = Date.now();
    const sendable = state.operations.filter(operation => {
      if (["applied", "duplicate_same_payload", "needs_attention"].includes(operation.state)) return false;
      if (operation.state !== "retry_wait") return true;
      return !operation.next_attempt_at || new Date(operation.next_attempt_at).getTime() <= now;
    }).slice(0, 100);
    if (!sendable.length) return;
    const deviceInstallationId = await ensureDeviceInstallationId();
    const payload = {
      device_installation_id: deviceInstallationId,
      operations: sendable.map(operation => ({
        client_operation_id: operation.id,
        type: operation.type,
        depends_on: operation.depends_on || [],
        payload_sha256: operation.payload_sha256,
        payload: operation.payload
      }))
    };
    sendable.forEach(operation => {
      operation.state = "uploading";
      operation.attempt_count = (Number(operation.attempt_count) || 0) + 1;
    });
    const response = await apiJson(`${siteIntelligenceApi()}/sync`, payload);
    const receiptById = new Map((response.receipts || []).map(receipt => [receipt.client_operation_id, receipt]));
    for (const operation of sendable) {
      const receipt = receiptById.get(operation.id) || {
        client_operation_id: operation.id,
        state: "retryable_error",
        error: { code: "missing_sync_receipt", retryable: true }
      };
      await applySyncReceipt(operation, receipt);
    }
  } catch (error) {
    for (const operation of state.operations.filter(item => item.state === "uploading")) {
      operation.state = error.status === 401 || error.status === 403 ? "needs_attention" : "retry_wait";
      operation.next_attempt_at = new Date(Date.now() + 5000).toISOString();
      operation.last_error = { code: error.code || "network_error", message: error.message };
      await dbPut("operations", operation);
    }
    if (error.status === 401) showToast("Sign in again to synchronize; local evidence is still here", true);
  } finally {
    state.syncInFlight = false;
    renderAll();
  }
}

async function prepareAndSyncProject() {
  if (!state.project || !state.serverSyncEnabled) return;
  if (state.prepareSyncPromise) return state.prepareSyncPromise;
  const pending = (async () => {
    for (const walk of state.walks) {
      await prepareWalkOperations(walk, walk.status === "ended");
    }
    for (const observation of state.observations.filter(item => item.server_only)) {
      await queueObservationForSync(observation);
    }
    await syncProjectOperations();
  })();
  state.prepareSyncPromise = pending;
  try {
    return await pending;
  } finally {
    if (state.prepareSyncPromise === pending) state.prepareSyncPromise = null;
  }
}

function updateSyncNotice() {
  const notice = $("#syncNotice");
  if (!notice) return;
  $("#activateProject").hidden = state.serverSyncEnabled || !state.serverBootstrap?.feature_flags?.can_activate;
  if (!captureReady()) {
    notice.textContent = state.vaultLockedReason
      ? `Preview only. ${state.vaultLockedReason}. No project evidence is written to plaintext browser storage.`
      : state.serverSyncEnabled && !activePlanLayerId()
        ? "Preview only. Select an approved project plan before field capture; GPS and normalized plan coordinates remain separate."
      : "Preview only. Encrypted local storage is ready; field capture unlocks when Roof Survey Portal synchronization is available.";
  } else if (state.serverSyncEnabled) {
    notice.textContent = "Roof Survey Portal sync is enabled; pending captures remain on this device until a server receipt arrives.";
  } else {
    notice.textContent = "Captures stay in this browser until Roof Survey Portal sync is enabled.";
  }
}

async function refreshServerBootstrap({ synchronize = true } = {}) {
  if (!state.project || !navigator.onLine) return;
  try {
    const response = await api(`${siteIntelligenceApi()}/bootstrap`);
    const serverPrincipal = normalizedPrincipal(response.actor?.user);
    if (!localCaptureHarness() && state.vault?.ready && serverPrincipal !== state.vaultPrincipal) {
      sessionStorage.removeItem(VAULT_SESSION_PRINCIPAL_KEY);
      closeEncryptedVault("Roof Survey Portal account changed; reload to unlock the correct employee vault");
      throw new Error(state.vaultLockedReason);
    }
    state.serverSyncEnabled = Boolean(response.enabled && response.feature_flags?.server_sync);
    state.mediaUploadEnabled = Boolean(state.serverSyncEnabled && response.feature_flags?.media_upload);
    state.mapRegistrationEnabled = Boolean(state.serverSyncEnabled && response.feature_flags?.map_registration);
    state.aiEnabled = Boolean(state.serverSyncEnabled && response.feature_flags?.ai);
    state.reportsEnabled = Boolean(state.serverSyncEnabled && response.feature_flags?.reports);
    state.serverBootstrap = response;
    state.offlineCaptureGrant = null;
    await dbPut("settings", { key: `capture-grant:${state.project.project_id}`, value: response,
      valid_until: Date.now() + 12 * 60 * 60 * 1000 });
    state.actor = response.actor || null;
    state.mapLayers = Array.isArray(response.map_layers) ? response.map_layers : [];
    state.roofSections = Array.isArray(response.roof_sections) ? response.roof_sections : [];
    state.components = Array.isArray(response.components) ? response.components : [];
    if (state.mapRegistrationEnabled) {
      const approvedLoaded = await loadApprovedServerPlan();
      if (!approvedLoaded && state.plan) {
        await applyServerLayerToPlan(matchingServerLayer());
      }
    }
    if (response.active_walk && (!state.walk || ["ended", "abandoned"].includes(state.walk.status))) {
      const remote = response.active_walk;
      const existing = state.walks.find(walk => walk.id === remote.walk_id);
      state.walk = existing || { id: remote.walk_id, project_id: state.project.project_id,
        project_name: state.project.project_name, started_at: remote.device_started_at,
        plan: { ...state.plan }, track_points: [], track_sequence_base: remote.last_track_sequence || remote.track_point_count || 0,
        gaps: [], resumed_from_server: true, server_record: remote, sync_state: "synced" };
      state.walk.status = "paused";
      if (!existing) state.walks.unshift(state.walk);
      await dbPut("walks", state.walk);
      showToast("An unfinished walk is available · tap Resume to continue or End Walk to finish it");
    }
    updateSyncNotice();
    if (state.serverSyncEnabled && synchronize) {
      await prepareAndSyncProject();
      await hydrateServerFindings();
    }
    renderAll();
  } catch (error) {
    if (error.status === 401 || error.status === 403) { await pauseWalk("authorization_changed"); }
    state.serverSyncEnabled = false;
    state.mediaUploadEnabled = false;
    state.mapRegistrationEnabled = false;
    state.aiEnabled = false;
    state.reportsEnabled = false;
    state.serverBootstrap = null;
    state.actor = null;
    state.mapLayers = [];
    state.roofSections = [];
    state.components = [];
    updateSyncNotice();
    if (error.status === 401) showToast("Sign in to Roof Survey Portal before synchronization", true);
  }
}

async function activateProject() {
  const button = $("#activateProject");
  button.disabled = true;
  try {
    await apiJson(`${siteIntelligenceApi()}/activate`, {});
    await refreshServerBootstrap();
    if (state.plan && canManageLayers() && !matchingServerLayer()) await registerSelectedPlan();
    showToast("Site walks enabled · approve the project plan to unlock Start Walk");
  } catch (error) {
    showToast(`Site walks could not be enabled: ${error.message}`, true);
  } finally { button.disabled = false; }
}

async function registerServiceWorker() {
  if (!("serviceWorker" in navigator) || !globalThis.isSecureContext) return;
  try { await navigator.serviceWorker.register("./sw.js", { scope: "./" }); } catch (_) { /* app remains online-capable */ }
}

function updateNetworkBadge() {
  const badge = $("#networkBadge");
  const online = navigator.onLine;
  badge.classList.toggle("online", online);
  badge.classList.toggle("offline", !online);
  badge.querySelector("b").textContent = online ? "Online" : "Offline";
}

async function loadProjects() {
  const list = $("#projectList");
  const refresh = $("#refreshProjects");
  refresh.disabled = true;
  list.setAttribute("aria-busy", "true");
  $("#projectCount").textContent = "Loading…";
  $("#authError").hidden = true;
  $("#projectEmpty").hidden = true;
  $("#projectEmpty h3").textContent = "No survey projects found";
  $("#projectEmpty p").textContent = "Try a different search or return to the portal home to create a project.";
  list.innerHTML = '<div class="empty-state compact"><h3>Loading survey projects…</h3></div>';
  try {
    const response = await api("/api/batcher/projects");
    state.projects = (Array.isArray(response) ? response : response.projects || [])
      .filter(project => String(project.roofing_type || "").toLowerCase() === "commercial")
      .sort((a, b) => String(a.project_name || a.project_id).localeCompare(String(b.project_name || b.project_id)));
    renderProjects();
    const requested = new URLSearchParams(location.search).get("project_id");
    if (requested) {
      const match = state.projects.find(project => String(project.project_id) === requested);
      if (match) await selectProject(match);
    }
  } catch (error) {
    list.innerHTML = "";
    $("#projectCount").textContent = "Unavailable";
    if (error.status === 401) {
      redirectToSignIn();
      return;
    }
    if (error.status === 403) {
      $("#authError").hidden = false;
      $("#authError h3").textContent = "Project access is unavailable";
      $("#authError p").textContent = "This account cannot open the project list. Return home or sign in with an authorized account.";
      $("#authError a").href = signInUrl();
    } else {
      const requested = new URLSearchParams(location.search).get("project_id");
      if (requested) {
        try {
          await waitForStorageInitialization();
          const saved = await dbGet("settings", `recent-project:${requested}`);
          if (saved?.value) {
            state.projects = [saved.value];
            renderProjects();
            await selectProject(saved.value, { offline: true });
            showToast("Cached project reopened · only cached plan and local evidence are available");
            return;
          }
        } catch (storageError) {
          error = storageError;
        }
      }
      $("#projectEmpty").hidden = false;
      $("#projectEmpty h3").textContent = "Projects could not be loaded";
      $("#projectEmpty p").textContent = `${error.message}. Use Refresh to try again. Existing local field records remain on this device.`;
    }
  } finally {
    refresh.disabled = false;
    list.setAttribute("aria-busy", "false");
  }
}

function renderProjects() {
  const query = $("#projectSearch").value.trim().toLowerCase();
  const filtered = state.projects.filter(project => {
    if (!query) return true;
    return [project.project_name, project.project_id, project.address, project.builder, project.subdivision, project.created_by]
      .filter(Boolean).join(" ").toLowerCase().includes(query);
  });
  $("#projectCount").textContent = `${filtered.length} of ${state.projects.length}`;
  $("#projectEmpty").hidden = filtered.length !== 0;
  const list = $("#projectList");
  list.innerHTML = filtered.map(project => {
    const name = project.project_name || project.project_id || "Survey project";
    const meta = [project.address, project.builder || project.subdivision, project.project_id].filter(Boolean).join(" · ");
    const stage = project.lifecycle_stage ? `Project stage ${project.lifecycle_stage}` : "Roof survey";
    return `<button class="project-card" type="button" data-project-id="${escapeHtml(project.project_id)}">
      <span class="project-icon"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M4 20h16M6 20V8l6-4 6 4v12M9 12h6M9 16h6"/></svg></span>
      <span class="project-copy"><b>${escapeHtml(name)}</b><span>${escapeHtml(meta || "Existing Survey project")}</span><small>${escapeHtml(stage)}</small></span>
      <svg viewBox="0 0 24 24" aria-hidden="true"><path d="m9 18 6-6-6-6"/></svg>
    </button>`;
  }).join("");
  list.querySelectorAll("[data-project-id]").forEach(button => {
    button.addEventListener("click", () => {
      const project = state.projects.find(item => String(item.project_id) === button.dataset.projectId);
      if (project) selectProject(project);
    });
  });
}

function flattenPlanDocuments(documents) {
  const rows = [];
  for (const stage of documents?.stages || []) {
    for (const group of stage.classes || []) {
      if (String(group.class || "").startsWith("site_intelligence_")) continue;
      for (const file of group.files || []) {
        const ext = extension(file.name);
        if (!ALLOWED_PLAN_EXTENSIONS.has(ext) || !file.path) continue;
        rows.push({
          ...file,
          ext,
          stage_code: stage.code,
          stage_label: stage.label,
          document_class: group.class,
          document_label: group.label,
          priority: PLAN_HINT.test(`${file.name} ${file.relative_path || ""}`) ? 0 : 1
        });
      }
    }
  }
  return rows.sort((a, b) => a.priority - b.priority || String(a.name).localeCompare(String(b.name)));
}

async function selectProject(project, { offline = false } = {}) {
  if (state.walk && state.walk.status === "active" && state.project?.project_id !== project.project_id) {
    showToast("End or pause the active walk before changing projects", true);
    return;
  }
  setLoading(true);
  try {
    await waitForStorageInitialization();
    if (state.signInRedirecting) return;
    state.project = project;
    state.selectedReportWalk = null;
    const encoded = encodeURIComponent(project.project_id);
    let documentResponse;
    let commercialResponse;
    if (offline) {
      const savedDocuments = await dbGet("settings", `project-documents:${project.project_id}`);
      const savedCommercial = await dbGet("settings", `project-commercial:${project.project_id}`);
      documentResponse = { documents: savedDocuments?.value || null };
      commercialResponse = { commercial: savedCommercial?.value || {} };
    } else {
      [documentResponse, commercialResponse] = await Promise.all([
        api(`/api/batcher/projects/${encoded}/documents`),
        api(`/api/batcher/projects/${encoded}/commercial`).catch(() => ({ commercial: {} }))
      ]);
      await Promise.all([
        dbPut("settings", { key: `recent-project:${project.project_id}`, value: project }),
        dbPut("settings", { key: `project-documents:${project.project_id}`, value: documentResponse.documents || null }),
        dbPut("settings", { key: `project-commercial:${project.project_id}`, value: commercialResponse.commercial || {} })
      ]);
    }
    state.documents = documentResponse.documents || null;
    state.commercial = commercialResponse.commercial || {};
    state.plans = flattenPlanDocuments(state.documents);
    state.planDiscovery = null;
    const savedPlan = await dbGet("settings", `plan:${project.project_id}`);
    state.plan = savedPlan?.value || null;
    if (state.plan && !state.plans.some(item => item.path === state.plan.path)) state.plan.source_changed = true;
    const cachedPlan = state.plan ? await dbGet("settings", planCacheKey(state.plan, project.project_id)) : null;
    const cachedPlanValue = cachedPlan?.value || null;
    state.planBlob = (
      cachedPlanValue?.blob
      && Number(cachedPlanValue.cache_version) === PLAN_CACHE_VERSION
      && cachedPlanValue.preview_mode === planPreviewMode()
      && (planPreviewMode() !== "pdf-300dpi" || Number(cachedPlanValue.preview_dpi) === PLAN_PREVIEW_DPI)
      && Number(cachedPlanValue.preview_width) > 0
      && Number(cachedPlanValue.preview_height) > 0
    ) ? cachedPlanValue.blob : null;
    if (!offline && state.plan && !state.planBlob && !state.plan.source_changed) {
      const selectedFile = state.plans.find(item => item.path === state.plan.path);
      if (selectedFile) {
        setLoading(true, "Refreshing the project plan…");
        await cacheSelectedPlan(selectedFile);
      }
    }
    state.walks = (await dbGetByProject("walks", project.project_id)).sort((a, b) => String(b.started_at).localeCompare(String(a.started_at)));
    for (const walk of state.walks.filter(item => item.status === "ended" && !item.end_operation_id)) {
      // Recover a browser close in the tiny window between recording the local
      // end and arming its causally ordered server operation.
      walk.end_queue_requested = true;
      await dbPut("walks", walk);
    }
    state.observations = (await dbGetByProject("observations", project.project_id)).sort((a, b) => String(a.created_at).localeCompare(String(b.created_at)));
    state.operations = (await dbGetByProject("operations", project.project_id)).sort((a, b) => String(a.created_at).localeCompare(String(b.created_at)));
    state.serverSyncEnabled = false;
    state.mediaUploadEnabled = false;
    state.mapRegistrationEnabled = false;
    state.aiEnabled = false;
    state.reportsEnabled = false;
    state.serverBootstrap = null;
    state.actor = null;
    state.mapLayers = [];
    state.roofSections = [];
    state.components = [];
    state.walk = state.walks.find(walk => !walk.server_only && (walk.status === "active" || walk.status === "paused")) || null;
    const latestEndedWalk = state.walks.find(walk => walk.status === "ended") || null;
    const savedReport = latestEndedWalk
      ? await dbGet("settings", `site-report:${project.project_id}:${latestEndedWalk.id}`)
      : null;
    state.currentReport = savedReport?.value || null;
    if (state.walk?.status === "active") {
      state.walk.status = "paused";
      state.walk.gaps = [...(state.walk.gaps || []), {
        started_at: new Date().toISOString(),
        reason: "browser_reloaded"
      }];
      await dbPut("walks", state.walk);
    }
    state.currentGeo = state.walk?.track_points?.at(-1) || null;
    state.placementTarget = null;
    state.selectedObservation = null;
    if (offline) {
      const grant = await dbGet("settings", `capture-grant:${project.project_id}`);
      if (grant?.value?.enabled && grant.valid_until > Date.now() && normalizedPrincipal(grant.value.actor?.user) === state.vaultPrincipal) {
        state.offlineCaptureGrant = grant;
        state.actor = grant.value.actor;
        state.mapLayers = grant.value.map_layers || [];
      }
    }
    await recoverRecordings();
    showWalkScreen();
    renderPlan();
    renderAll();
    history.replaceState(null, "", `${location.pathname}?project_id=${encodeURIComponent(project.project_id)}`);
    if (!offline) {
      await refreshServerBootstrap();
      if (!state.plan) {
        setLoading(true, "Finding the project site plan…");
        await loadMilestoneDiscoveredPlan();
      }
    }
  } catch (error) {
    showToast(`Project could not open: ${error.message}`, true);
  } finally {
    setLoading(false);
  }
}

function showWalkScreen() {
  globalThis.scrollTo(0, 0);
  $("#projectScreen").scrollTop = 0;
  $("#projectScreen").hidden = true;
  $("#walkScreen").hidden = false;
  $("#headerContext").textContent = state.project.project_name || state.project.project_id;
  $("#jobName").textContent = state.project.project_name || state.project.project_id;
  $("#jobMeta").textContent = state.plan ? `${state.plan.display_name || state.plan.name} · page ${state.plan.page || 1}` : "Choose a project plan";
}

async function showProjectScreen() {
  if (state.walk?.status === "active") {
    await pauseWalk("project_picker");
    showToast("Walk paused on this device; reopen the job to resume");
  }
  $("#walkScreen").hidden = true;
  $("#projectScreen").hidden = false;
  globalThis.scrollTo(0, 0);
  $("#projectScreen").scrollTop = 0;
  $("#headerContext").textContent = "Spatial site walk";
  state.project = null;
  state.planDiscovery = null;
  state.plan = null;
  state.currentReport = null;
  history.replaceState(null, "", location.pathname);
}

function candidateFile(candidate) {
  if (!candidate) return null;
  return state.plans.find(file => (
    String(file.path || "") === String(candidate.path || "")
    && String(file.relative_path || "") === String(candidate.relative_path || "")
  )) || planFileByRelativePath(candidate.relative_path);
}

function architecturalPlanChoices() {
  const discovered = Array.isArray(state.planDiscovery?.candidates) && state.planDiscovery.candidates.length
    ? state.planDiscovery.candidates
    : state.planDiscovery?.candidate ? [state.planDiscovery.candidate] : [];
  const choices = [];
  const seen = new Set();
  for (const candidate of discovered) {
    const file = candidateFile(candidate);
    if (!file) continue;
    const sourceFile = planFileByRelativePath(candidate.source_document_relative_path) || file;
    if (!ALLOWED_PLAN_EXTENSIONS.has(extension(sourceFile.name))) continue;
    const sourcePage = Math.max(1, Number(candidate.source_document_page || candidate.page) || 1);
    const key = `${sourceFile.relative_path || sourceFile.path}::${sourcePage}`;
    if (seen.has(key)) continue;
    seen.add(key);
    choices.push({
      file,
      candidate,
      sourceFile,
      sourcePage,
      displayName: candidate.source_document_name || candidate.display_name || sourceFile.name,
      sheetLabel: candidate.sheet_label || ""
    });
  }
  // An already-discovered sheet remains available offline. General project
  // documents and old arbitrary manual selections never enter this picker.
  if (!choices.length && state.plan?.source_document_relative_path) {
    const file = state.plans.find(item => String(item.path || "") === String(state.plan.path || ""));
    const sourceFile = planFileByRelativePath(state.plan.source_document_relative_path) || file;
    if (file && sourceFile && ALLOWED_PLAN_EXTENSIONS.has(extension(sourceFile.name))) {
      choices.push({
        file,
        candidate: { ...state.plan },
        sourceFile,
        sourcePage: Math.max(1, Number(state.plan.source_document_page || state.plan.page) || 1),
        displayName: state.plan.source_document_name || state.plan.display_name || sourceFile.name,
        sheetLabel: state.plan.sheet_label || ""
      });
    }
  }
  return choices;
}

function renderPlanList() {
  const list = $("#planList");
  const choices = architecturalPlanChoices();
  $("#planEmpty").hidden = choices.length !== 0;
  list.innerHTML = choices.map((choice, index) => {
    const active = (
      String(state.plan?.path || "") === String(choice.file.path || "")
      && Number(state.plan?.page || 1) === Number(choice.candidate.page || 1)
    );
    const sheet = choice.sheetLabel ? `${choice.sheetLabel} · ` : "";
    const source = extension(choice.sourceFile.name) === "pdf"
      ? `${sheet}selected drawing · page ${choice.sourcePage} · 300 DPI`
      : `${sheet}selected image · original pixel proportions`;
    return `<button class="plan-option${active ? " active" : ""}" type="button" data-plan-index="${index}">
      <span class="file-icon"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M14 3v5h5M5 3h9l5 5v13H5Z"/><path d="M8 13h8M8 17h5"/></svg></span>
      <span><b>${escapeHtml(choice.displayName)}</b><small>${escapeHtml(source)}</small></span>
      <svg viewBox="0 0 24 24" aria-hidden="true"><path d="m9 18 6-6-6-6"/></svg>
    </button>`;
  }).join("");
  list.querySelectorAll("[data-plan-index]").forEach(button => {
    button.addEventListener("click", () => choosePlanSource(choices[Number(button.dataset.planIndex)]));
  });
}

async function openPlanDialog() {
  if (!state.project) return;
  renderPlanList();
  showDialog($("#planDialog"));
  if (!navigator.onLine) return;
  try {
    state.planDiscovery = await api(`${siteIntelligenceApi()}/plan-discovery`);
    if ($("#planDialog").open) renderPlanList();
  } catch (_) {
    // Keep the already-verified offline/current choice. Never fall back to a
    // broad project-document list when architectural discovery is unavailable.
  }
}

async function choosePlanSource(choice) {
  if (!choice?.file || !choice?.candidate) return;
  const { file, candidate } = choice;
  const selectedPage = Math.max(1, Number(candidate.page) || 1);
  const walkPlan = state.walk?.plan;
  if (
    state.walk && ["active", "paused"].includes(state.walk.status) && walkPlan
    && (
      String(walkPlan.relative_path || walkPlan.path) !== String(file.relative_path || file.path)
      || Number(walkPlan.page || 1) !== selectedPage
    )
  ) {
    showToast("End this walk before changing its approved plan layer", true);
    return;
  }
  state.plan = {
    ...file,
    name: file.name,
    display_name: candidate.display_name || choice.displayName || file.name,
    page: selectedPage,
    selected_at: new Date().toISOString(),
    selection_authority: candidate.authority || "project_milestones_architectural_sheet",
    selection_label: candidate.authority_label || "Project Plans · architectural sheet",
    selection_confidence: candidate.confidence || "identified_architectural_sheet",
    sheet_label: candidate.sheet_label || "",
    discovery_run_id: candidate.run_id || "",
    expected_source_sha256: candidate.expected_source_sha256 || "",
    canonical_page_number: candidate.canonical_page_number || null,
    source_document_name: candidate.source_document_name || choice.sourceFile?.name || file.name,
    source_document_relative_path: candidate.source_document_relative_path || choice.sourceFile?.relative_path || file.relative_path,
    source_document_page: candidate.source_document_page || choice.sourcePage || candidate.page,
    requires_human_approval: candidate.requires_human_approval !== false,
    registration_state: "preview_only"
  };
  await dbPut("settings", { key: `plan:${state.project.project_id}`, value: state.plan });
  state.planBlob = null;
  $("#planDialog").close();
  setLoading(true, "Preparing the selected plan…");
  try {
    await cacheSelectedPlan(file);
    if (state.mapRegistrationEnabled) {
      const existing = matchingServerLayer();
      if (existing) await applyServerLayerToPlan(existing);
      else if (canManageLayers()) await registerSelectedPlan();
    }
    if (state.walk && ["active", "paused"].includes(state.walk.status) && !state.walk.plan) {
      state.walk.plan = { ...state.plan };
      await dbPut("walks", state.walk);
      await ensureWalkStartQueued(state.walk);
    }
    renderPlan();
    renderAll();
    if (activePlanLayerId()) {
      showToast("Approved project plan selected · pinch or tap 1× to inspect");
    } else if (state.mapRegistrationEnabled) {
      showToast(canManageLayers()
        ? "Project plan selected · approve normalized placement before capture"
        : "Project plan selected · an authorized plan manager must approve it before capture");
    } else {
      showToast("Project plan selected · pinch or tap 1× to inspect, then place the pin");
    }
  } finally {
    setLoading(false);
  }
}

function renderPlanMeta() {
  if (!state.plan) {
    $("#jobMeta").textContent = "Choose a project plan";
    return;
  }
  const registration = state.plan.registration;
  const planState = state.plan.registration_state === "approved"
    ? registration?.method === "normalized_only"
      ? "approved · normalized only"
      : "approved · GPS calibrated"
    : "preview only";
  const sheet = state.plan.sheet_label ? ` · ${state.plan.sheet_label}` : "";
  const verification = (
    state.plan.registration_state !== "approved" && state.plan.requires_human_approval
  ) ? " · selected plan — verify" : "";
  const pageLabel = state.plan.canonical_page_number && state.plan.source_document_page
    ? `source page ${state.plan.source_document_page}`
    : `page ${state.plan.page || 1}`;
  $("#jobMeta").textContent = `${state.plan.display_name || state.plan.name} · ${pageLabel}${sheet} · ${planState}${verification}`;
}

function renderPlan() {
  const surface = $("#planSurface");
  const placeholder = $("#planPlaceholder");
  const content = $("#planContent");
  const image = $("#planImage");
  content.hidden = true;
  image.hidden = true;
  image.removeAttribute("src");
  Object.assign(state.mapView, { scale: 1, x: 0, y: 0, baseLeft: 0, baseTop: 0, width: 0, height: 0 });
  state.mapPointers.clear();
  state.mapGesture = null;
  $("#mapNavigation").hidden = true;
  $("#zoomLevel").textContent = "100%";
  if (state.planObjectUrl) URL.revokeObjectURL(state.planObjectUrl);
  state.planObjectUrl = null;
  if (!state.plan) {
    surface.classList.add("no-plan");
    surface.classList.remove("has-plan", "zoomed");
    placeholder.hidden = false;
    return;
  }
  surface.classList.remove("no-plan");
  surface.classList.add("has-plan");
  placeholder.hidden = true;
  const file = state.plans.find(item => item.path === state.plan.path) || state.plan;
  let url = planPreviewUrl(file, state.plan.page);
  if (state.planBlob) {
    state.planObjectUrl = URL.createObjectURL(state.planBlob);
    url = state.planObjectUrl;
  }
  image.src = url;
  image.hidden = false;
  if (image.complete && image.naturalWidth) requestAnimationFrame(layoutPlanContent);
  renderPlanMeta();
}

function currentPointSnapshot() {
  if (!state.currentGeo) return null;
  return {
    latitude: Number(state.currentGeo.latitude),
    longitude: Number(state.currentGeo.longitude),
    altitude_meters: state.currentGeo.altitude_meters != null && Number.isFinite(Number(state.currentGeo.altitude_meters)) ? Number(state.currentGeo.altitude_meters) : null,
    gps_accuracy_meters: Number.isFinite(Number(state.currentGeo.gps_accuracy_meters)) ? Number(state.currentGeo.gps_accuracy_meters) : null,
    heading_degrees: state.currentHeading != null && state.currentHeading != null && Number.isFinite(Number(state.currentHeading)) ? Number(state.currentHeading) : null,
    captured_at: new Date().toISOString()
  };
}

function distanceMeters(a, b) {
  if (!a || !b) return Infinity;
  const rad = value => value * Math.PI / 180;
  const earth = 6371000;
  const dLat = rad(b.latitude - a.latitude);
  const dLon = rad(b.longitude - a.longitude);
  const lat1 = rad(a.latitude);
  const lat2 = rad(b.latitude);
  const h = Math.sin(dLat / 2) ** 2 + Math.cos(lat1) * Math.cos(lat2) * Math.sin(dLon / 2) ** 2;
  return 2 * earth * Math.asin(Math.min(1, Math.sqrt(h)));
}

async function requestOrientation() {
  try {
    if (typeof DeviceOrientationEvent !== "undefined" && typeof DeviceOrientationEvent.requestPermission === "function") {
      const result = await DeviceOrientationEvent.requestPermission();
      if (result !== "granted") return;
    }
    globalThis.addEventListener("deviceorientation", event => {
      if (state.walk?.status !== "active") return;
      const webkit = event.webkitCompassHeading == null ? NaN : Number(event.webkitCompassHeading);
      const alpha = event.alpha == null ? NaN : Number(event.alpha);
      if (Number.isFinite(webkit)) state.currentHeading = ((webkit % 360) + 360) % 360;
      else if (Number.isFinite(alpha)) state.currentHeading = ((360 - alpha) % 360 + 360) % 360;
      renderGps();
    }, { passive: true });
  } catch (_) { /* orientation is optional */ }
}

async function acquireWakeLock() {
  try {
    if (navigator.wakeLock && document.visibilityState === "visible") state.wakeLock = await navigator.wakeLock.request("screen");
  } catch (_) { state.wakeLock = null; }
}

function releaseWakeLock() {
  if (state.wakeLock) state.wakeLock.release().catch(() => {});
  state.wakeLock = null;
}

function startGeolocation() {
  if (!("geolocation" in navigator)) {
    $("#gpsState").textContent = "GPS unavailable";
    $("#gpsDetail").textContent = "Evidence can still be captured";
    return;
  }
  if (state.geoWatchId != null) navigator.geolocation.clearWatch(state.geoWatchId);
  state.geoWatchId = navigator.geolocation.watchPosition(position => {
    if (!state.walk || state.walk.status !== "active") return;
    const point = {
      id: uuid(),
      sequence: (state.walk.track_sequence_base || 0) + (state.walk.track_points?.length || 0) + 1,
      captured_at: new Date(position.timestamp || Date.now()).toISOString(),
      latitude: position.coords.latitude,
      longitude: position.coords.longitude,
      altitude_meters: position.coords.altitude,
      gps_accuracy_meters: position.coords.accuracy,
      altitude_accuracy_meters: position.coords.altitudeAccuracy,
      speed_mps: position.coords.speed,
      heading_degrees: position.coords.heading != null && Number.isFinite(Number(position.coords.heading)) ? Number(position.coords.heading) : state.currentHeading
    };
    const previous = state.walk.track_points?.at(-1);
    state.currentGeo = point;
    const elapsed = previous ? new Date(point.captured_at) - new Date(previous.captured_at) : Infinity;
    if (!previous || elapsed >= 5000 || distanceMeters(previous, point) >= 1) {
      state.walk.track_points = [...(state.walk.track_points || []), point];
      dbPut("walks", state.walk).then(() => {
        if (state.walk.track_points.length % 25 === 0) {
          prepareAndSyncProject().catch(() => {});
        }
      }).catch(() => showToast("GPS point could not be stored locally", true));
    }
    renderGps();
    renderStatus();
  }, error => {
    const labels = { 1: "Location permission denied", 2: "GPS position unavailable", 3: "GPS request timed out" };
    $("#gpsState").textContent = labels[error.code] || "GPS unavailable";
    $("#gpsDetail").textContent = "Capture remains available · no position invented";
    $("#gpsCard").classList.remove("active");
  }, { enableHighAccuracy: true, maximumAge: 5000, timeout: 15000 });
}

function stopGeolocation() {
  if (state.geoWatchId != null && "geolocation" in navigator) navigator.geolocation.clearWatch(state.geoWatchId);
  state.geoWatchId = null;
}

async function startWalk() {
  if (!state.project) return;
  if (!captureReady()) {
    showToast(
      state.serverSyncEnabled && !activePlanLayerId()
        ? "Select an approved project plan before starting field capture"
        : "Field capture is locked until encrypted storage and Roof Survey Portal sync are ready",
      true
    );
    return;
  }
  if (!state.walk || state.walk.status === "ended" || state.walk.status === "abandoned") {
    const now = new Date().toISOString();
    state.walk = {
      id: uuid(),
      walk_code: `LOCAL-WALK-${now.replace(/[-:TZ.]/g, "").slice(0, 14)}`,
      project_id: state.project.project_id,
      project_name: state.project.project_name || state.project.project_id,
      plan: state.plan ? { ...state.plan } : null,
      status: "active",
      started_at: now,
      ended_at: null,
      consented_at: now,
      track_points: [],
      gaps: [],
      local_only: true,
      sync_state: "captured_local",
      start_operation_id: null,
      end_operation_id: null,
      end_queue_requested: false
    };
    state.walks.unshift(state.walk);
  } else {
    state.walk.status = "active";
    state.walk.resumed_at = new Date().toISOString();
  }
  await dbPut("walks", state.walk);
  await ensureWalkStartQueued(state.walk);
  prepareAndSyncProject();
  requestOrientation();
  startGeolocation();
  acquireWakeLock();
  renderAll();
  if (!state.plan) showToast("Walk started · choose a project plan before placing pins");
  else showToast("Walk started · GPS evidence is recording while this screen stays active");
}

async function pauseWalk(reason = "screen_suspended") {
  await stopRecording();
  if (!state.walk || state.walk.status !== "active") return;
  stopGeolocation();
  releaseWakeLock();
  state.walk.status = "paused";
  state.walk.gaps = [...(state.walk.gaps || []), { started_at: new Date().toISOString(), reason }];
  await dbPut("walks", state.walk);
  await prepareAndSyncProject();
  renderAll();
}

async function endWalk() {
  await stopRecording();
  if (!state.walk || !["active", "paused"].includes(state.walk.status)) return;
  const walkObservations = state.observations.filter(item => item.walk_id === state.walk.id);
  const count = walkObservations.length;
  const pendingMedia = walkObservations.flatMap(observation => (
    observation.media || []
  )).filter(media => media.sync_state !== "verified" || !media.attached_to_observation);
  const pendingBytes = pendingMedia.reduce((total, media) => total + (Number(media.size_bytes) || 0), 0);
  const unverified = walkObservations.filter(observation => !observation.server_record?.verified_finding).length;
  const unplaced = walkObservations.filter(observation => !observation.site_position).length;
  const syncCopy = state.serverSyncEnabled
    ? state.mediaUploadEnabled
      ? "Roof Survey Portal will verify media hashes before accepting the queued observation."
      : "Roof Survey Portal will receive queued records; media stays pending until verified upload is enabled."
    : "All local evidence stays on this device until Roof Survey Portal sync is enabled.";
  const pendingCopy = pendingMedia.length
    ? `${pendingMedia.length} media item${pendingMedia.length === 1 ? "" : "s"} pending (${formatBytes(pendingBytes)}).`
    : "No media uploads pending.";
  const reviewCopy = `${unverified} unverified finding${unverified === 1 ? "" : "s"}`
    + (unplaced ? ` · ${unplaced} need${unplaced === 1 ? "s" : ""} plan placement.` : ".");
  if (!globalThis.confirm(
    `End this walk with ${count} local observation${count === 1 ? "" : "s"}?\n\n${pendingCopy}\n${reviewCopy}\n\n${syncCopy}`
  )) return;
  stopGeolocation();
  releaseWakeLock();
  state.walk.status = "ended";
  state.walk.ended_at = new Date().toISOString();
  state.walk.end_queue_requested = false;
  await dbPut("walks", state.walk);
  if (state.prepareSyncPromise) await state.prepareSyncPromise;
  state.walk.end_queue_requested = true;
  await dbPut("walks", state.walk);
  await prepareAndSyncProject();
  state.placementTarget = null;
  renderAll();
  showToast(`Walk ended · ${pendingMedia.length} media pending · ${unverified} unverified`);
}

function renderGps() {
  const card = $("#gpsCard");
  const active = state.walk?.status === "active" && state.geoWatchId != null;
  card.classList.toggle("active", active);
  if (state.currentGeo) {
    const accuracy = Number(state.currentGeo.gps_accuracy_meters);
    const heading = state.currentHeading != null && Number.isFinite(Number(state.currentHeading)) ? ` · ${Math.round(state.currentHeading)}°` : "";
    $("#gpsState").textContent = Number.isFinite(accuracy) ? `GPS ±${accuracy.toFixed(1)} m${heading}` : `GPS fix${heading}`;
    $("#gpsDetail").textContent = `${formatCoordinate(state.currentGeo.latitude)}, ${formatCoordinate(state.currentGeo.longitude)}`;
  } else if (state.walk?.status === "active") {
    $("#gpsState").textContent = "Acquiring GPS…";
    $("#gpsDetail").textContent = "High accuracy requested";
  } else {
    $("#gpsState").textContent = "GPS idle";
    $("#gpsDetail").textContent = state.walk?.status === "paused" ? "Walk paused · tap Resume" : "Start Walk to begin";
  }
}

function localSequence() {
  return state.observations.reduce((max, observation) => Math.max(max, Number(observation.local_sequence) || 0), 0) + 1;
}

function mediaRecord(kind, file, capturedAt = new Date().toISOString()) {
  return {
    id: uuid(),
    type: kind,
    name: safeFileName(file.name || `${kind}_${Date.now()}`),
    mime_type: file.type || "application/octet-stream",
    size_bytes: file.size,
    blob: file,
    captured_at: capturedAt,
    sync_state: "local_only",
    attached_to_observation: false
  };
}

async function createObservation(kind, file = null, recording = null) {
  if (!recording && !captureReady()) {
    showToast("Field capture is locked until secure offline storage is provisioned", true);
    return null;
  }
  if (!recording && (!state.walk || state.walk.status !== "active")) {
    showToast("Start or resume the walk before capturing evidence", true);
    return null;
  }
  if (file && file.size > MAX_LOCAL_MEDIA_BYTES) {
    showToast(`That ${formatBytes(file.size)} file exceeds the ${formatBytes(MAX_LOCAL_MEDIA_BYTES)} local pilot limit`, true);
    return null;
  }
  if (recording && (recording.project_id !== state.project?.project_id || !persistentStorageReady())) return null;
  const sequence = localSequence();
  const now = recording?.started_at || new Date().toISOString();
  const titleByKind = { photo: "Photo observation", video: "Video observation", audio: "Voice observation", finding: "Field finding" };
  const media = file ? [mediaRecord(kind, file, now)] : [];
  const observation = {
    id: recording?.observation_id || uuid(),
    project_id: state.project.project_id,
    walk_id: recording?.walk_id || state.walk.id,
    local_sequence: sequence,
    display_code: `DRAFT-${String(sequence).padStart(4, "0")}`,
    title: titleByKind[kind] || "Field observation",
    category: "information",
    severity: "info",
    note: recording?.interrupted ? "Recovered interrupted voice recording. Review the audio for completeness." : "",
    created_at: now,
    updated_at: now,
    raw_position: recording ? recording.raw_position : currentPointSnapshot(),
    site_position: null,
    pin_revisions: [],
    media,
    lifecycle: [{ type: "inspection_captured", at: now, authority: "local_field_shell" }],
    authority_state: "local_draft",
    sync_state: "local_only"
  };
  await dbPut("observations", observation);
  state.observations.push(observation);
  state.selectedObservation = observation;
  state.placementTarget = observation.id;
  renderAll();
  openObservation(observation.id);
  if (state.plan) showToast(`${observation.display_code} captured · tap PLACE / MOVE PIN`);
  else showToast(`${observation.display_code} captured · GPS preserved; choose a plan to place it`);
  return observation;
}

async function handleFileInput(input, kind) {
  const file = input.files?.[0];
  input.value = "";
  const attachTargetId = state.mediaAttachTargetId;
  state.mediaAttachTargetId = null;
  if (!file) return;
  if (attachTargetId) await attachMediaToObservation(attachTargetId, kind, file);
  else await createObservation(kind, file);
}

async function attachMediaToObservation(observationId, kind, file) {
  const observation = state.observations.find(item => item.id === observationId);
  if (!observation || !captureReady() || !state.walk || state.walk.status !== "active" || observation.project_id !== state.project.project_id) {
    showToast("Start or resume a walk on this project before adding field evidence", true);
    return;
  }
  if (file.size > MAX_LOCAL_MEDIA_BYTES) {
    showToast(`That ${formatBytes(file.size)} file exceeds the ${formatBytes(MAX_LOCAL_MEDIA_BYTES)} local pilot limit`, true);
    return;
  }
  observation.media = [...(observation.media || []), mediaRecord(kind, file)];
  observation.updated_at = new Date().toISOString();
  observation.sync_state = observation.create_operation_id ? "waiting_for_media_upload" : "local_only";
  await dbPut("observations", observation);
  state.selectedObservation = observation;
  openObservation(observation.id);
  renderAll();
  showToast(`${kind === "audio" ? "Voice" : kind} evidence added to ${observation.display_code}`);
  prepareAndSyncProject();
}

function openCaptureInput(kind, observationId = null) {
  state.mediaAttachTargetId = observationId;
  const input = kind === "photo" ? $("#photoInput") : kind === "video" ? $("#videoInput") : $("#audioInput");
  input.click();
}

function supportedAudioMime() {
  if (!("MediaRecorder" in globalThis)) return "";
  return ["audio/webm;codecs=opus", "audio/mp4", "audio/webm", "audio/ogg;codecs=opus"]
    .find(type => MediaRecorder.isTypeSupported(type)) || "";
}

async function uploadMediaChunks(upload, blob) {
  const address = new URL(upload.url, location.origin);
  if (address.origin !== location.origin) throw new Error("Unexpected recording upload origin");
  const saved = await api(upload.url);
  const existing = new Map((saved.chunks || []).map(chunk => [chunk.index, chunk]));
  const chunkBytes = Number(upload.chunk_bytes);
  if (!Number.isInteger(chunkBytes) || chunkBytes < 1024 || chunkBytes > 8 * 1024 * 1024) throw new Error("Invalid recording chunk size");
  for (let offset = 0, index = 0; offset < blob.size; offset += chunkBytes, index += 1) {
    const part = blob.slice(offset, Math.min(blob.size, offset + chunkBytes));
    const digest = await sha256Blob(part);
    if (existing.get(index)?.sha256 === digest && existing.get(index)?.bytes === part.size) continue;
    const response = await fetch(`${upload.url}/${index}`, {
      method: "PUT", credentials: "same-origin", headers: { "Content-Type": "application/octet-stream" }, body: part
    });
    const receipt = await response.json();
    if (!response.ok) {
      const error = new Error(receipt.error?.message || "Recording chunk could not save");
      error.status = response.status; error.code = receipt.error?.code; throw error;
    }
    if (receipt.chunk?.sha256 !== digest || receipt.chunk?.bytes !== part.size) throw new Error("Recording chunk receipt did not match");
  }
}

async function hydrateServerFindings() {
  if (!state.serverSyncEnabled) return;
  const response = await api(`${siteIntelligenceApi()}/observations`);
  for (const server of response.observations || []) {
    let observation = state.observations.find(item => item.id === server.observation_id);
    if (!observation) {
      const layer = state.mapLayers.find(item => item.map_layer_id === server.current_site_position?.map_layer_id);
      const planFile = layer ? planFileByRelativePath(layer.source_relative_path) : null;
      observation = {
        id: server.observation_id, project_id: server.project_id, walk_id: server.walk_id,
        local_sequence: localSequence(), display_code: server.display_code, title: server.title,
        category: server.category, severity: server.severity, note: server.spoken_note,
        created_at: server.captured_at, updated_at: server.updated_at, raw_position: server.raw_position,
        site_position: { ...server.current_site_position, capture_map_layer_id: server.current_site_position?.map_layer_id,
          capture_map_path: planFile?.path || "", capture_map_page: layer?.source_page || 1,
          capture_map_name: layer?.source_name || "Approved project plan" },
        pin_revisions: [], media: [], lifecycle: server.events || [], server_only: true,
        authority_state: "server_recorded", sync_state: "synced"
      };
      state.observations.push(observation);
    }
    observation.server_record = server;
    observation.display_code = server.display_code;
    await dbPut("observations", observation);
    if (!state.walks.some(walk => walk.id === server.walk_id)) {
      const result = await api(`${siteIntelligenceApi()}/walks/${server.walk_id}`);
      const walk = result.walk;
      const local = { id: walk.walk_id, project_id: walk.project_id, project_name: state.project.project_name,
        started_at: walk.device_started_at, ended_at: walk.device_ended_at, status: walk.status,
        server_record: walk, server_only: true, sync_state: "synced", track_points: [], gaps: [],
        plan: { ...state.plan, server_map_layer_id: walk.map_layer_id } };
      state.walks.push(local);
      await dbPut("walks", local);
    }
  }
  state.walks.sort((a, b) => String(b.started_at).localeCompare(String(a.started_at)));
  renderAll();
}

async function loadRemoteEvidence(observation) {
  const response = await api(`${siteIntelligenceApi()}/observations/${observation.id}/evidence`);
  for (const evidence of response.evidence || []) {
    if ((observation.media || []).some(media => media.evidence_id === evidence.evidence_id)) continue;
    observation.media ||= [];
    observation.media.push({ id: evidence.evidence_id, evidence_id: evidence.evidence_id,
      type: evidence.evidence_type, name: evidence.original_name, mime_type: evidence.mime_type,
      size_bytes: evidence.bytes, sha256: evidence.sha256, captured_at: evidence.captured_at,
      sync_state: "verified", attached_to_observation: true, server_evidence: evidence });
  }
}

async function finishRecording(recording, interrupted = false) {
  const existing = await dbGet("observations", recording.observation_id);
  if (!existing) {
    const chunks = [];
    for (let index = 0; index < recording.chunk_count; index += 1) {
      const row = await dbGet("recordings", `${recording.id}:${index}`);
      if (!row?.blob) throw new Error("A recording chunk is missing; saved chunks were preserved");
      chunks.push(row.blob);
    }
    if (!chunks.length) return null;
    const blob = new Blob(chunks, { type: recording.mime_type });
    const extension = recording.mime_type.includes("mp4") ? "m4a" : recording.mime_type.includes("ogg") ? "ogg" : "webm";
    const file = new File([blob], `voice_${recording.id}.${extension}`, { type: recording.mime_type });
    const result = await createObservation("audio", file, { ...recording, interrupted });
    if (!result) throw new Error("Recording remains saved for recovery");
  }
  // The complete observation is durable before we remove its recording journal.
  for (let index = 0; index < recording.chunk_count; index += 1) await dbDelete("recordings", `${recording.id}:${index}`);
  await dbDelete("recordings", recording.id);
  return existing || state.observations.find(item => item.id === recording.observation_id);
}

async function recoverRecordings() {
  if (!persistentStorageReady() || !state.project) return;
  const records = await dbGetByProject("recordings", state.project.project_id);
  let recovered = 0;
  for (const recording of records.filter(row => row.kind === "recording" && row.chunk_count > 0)) {
    if (await finishRecording(recording, true)) recovered += 1;
  }
  if (recovered) showToast(`${recovered} interrupted recording${recovered === 1 ? "" : "s"} recovered · review and place the pin`);
}

async function stopRecording() {
  if (state.recorder && state.recorder.state !== "inactive") state.recorder.stop();
  if (state.recordingStoppedPromise) await state.recordingStoppedPromise;
}

async function toggleTalk() {
  if (state.recorder) { await stopRecording(); return; }
  if (!captureReady() || state.walk?.status !== "active") {
    showToast("Start or resume the walk before recording", true); return;
  }
  if (!navigator.mediaDevices?.getUserMedia || !("MediaRecorder" in globalThis)) {
    $("#audioInput").click(); return;
  }
  let stream;
  try {
    stream = await navigator.mediaDevices.getUserMedia({ audio: { echoCancellation: true, noiseSuppression: true }, video: false });
    // Permissions can outlive the walk or a sign-out dialog.
    if (!captureReady() || state.walk?.status !== "active") { stream.getTracks().forEach(track => track.stop()); return; }
    const mimeType = supportedAudioMime();
    const recorder = mimeType ? new MediaRecorder(stream, { mimeType }) : new MediaRecorder(stream);
    const recording = { id: uuid(), kind: "recording", observation_id: uuid(), project_id: state.project.project_id,
      walk_id: state.walk.id, started_at: new Date().toISOString(), raw_position: currentPointSnapshot(),
      mime_type: recorder.mimeType || mimeType || "audio/webm", chunk_count: 0, saved_bytes: 0 };
    await dbPut("recordings", recording);
    let writes = Promise.resolve();
    let writeError = null;
    let resolveStopped;
    state.recordingStoppedPromise = new Promise(resolve => { resolveStopped = resolve; });
    state.recorder = recorder; state.recorderStream = stream;
    recorder.addEventListener("dataavailable", event => {
      if (!event.data?.size) return;
      writes = writes.then(async () => {
        if (!persistentStorageReady()) throw new Error("Encrypted recording storage locked");
        await dbPut("recordings", { id: `${recording.id}:${recording.chunk_count}`, kind: "chunk",
          project_id: recording.project_id, blob: event.data });
        recording.chunk_count += 1; recording.saved_bytes += event.data.size;
        await dbPut("recordings", recording);
        $("#talkAction small").textContent = `${formatBytes(recording.saved_bytes)} SAVED ON DEVICE`;
      }).catch(error => { writeError = error; if (recorder.state !== "inactive") recorder.stop(); });
    });
    recorder.addEventListener("stop", async () => {
      clearTimeout(state.recordingTimer);
      stream.getTracks().forEach(track => track.stop());
      try {
        await writes;
        if (writeError) throw writeError;
        await finishRecording(recording);
      } catch (error) {
        showToast(`Recording needs recovery: ${error.message}. Saved chunks remain on this device.`, true);
      } finally {
        state.recorder = null; state.recorderStream = null;
        renderCaptureControls(); resolveStopped(); state.recordingStoppedPromise = null;
      }
    });
    recorder.addEventListener("error", () => { if (recorder.state !== "inactive") recorder.stop(); });
    recorder.start(1000);
    state.recordingTimer = setTimeout(() => stopRecording(), 5 * 60 * 1000);
    renderCaptureControls();
    showToast("Recording · saved to encrypted storage each second · tap TALK to stop");
  } catch (error) {
    stream?.getTracks().forEach(track => track.stop());
    showToast(`Recording could not start: ${error.message}`, true);
  }
}


function revokeObjectUrls() {
  for (const url of state.objectUrls) URL.revokeObjectURL(url);
  state.objectUrls = [];
}

function mediaMarkup(observation) {
  revokeObjectUrls();
  return (observation.media || []).map(media => {
    if (!media.blob && !media.evidence_id) return "";
    const url = media.blob ? URL.createObjectURL(media.blob) : `${siteIntelligenceApi()}/evidence/${encodeURIComponent(media.evidence_id)}/content`;
    if (media.blob) state.objectUrls.push(url);
    if (media.type === "photo") return `<div class="media-card"><img src="${url}" alt="Captured photo"><small>${escapeHtml(media.name)}</small></div>`;
    if (media.type === "video") return `<div class="media-card"><video src="${url}" controls preload="metadata"></video><small>${escapeHtml(media.name)}</small></div>`;
    return `<div class="media-card audio"><audio src="${url}" controls></audio><svg viewBox="0 0 24 24" aria-hidden="true"><rect x="8" y="3" width="8" height="12" rx="4"/><path d="M5 11a7 7 0 0 0 14 0M12 18v3"/></svg><small>${escapeHtml(media.name)}</small></div>`;
  }).join("");
}

function observationFacts(observation) {
  const raw = observation.raw_position;
  const site = observation.site_position;
  const gps = raw ? `${formatCoordinate(raw.latitude)}, ${formatCoordinate(raw.longitude)}` : "No GPS fix at capture";
  const accuracy = raw?.gps_accuracy_meters != null ? `±${Number(raw.gps_accuracy_meters).toFixed(1)} m` : "Unavailable";
  const roof = site ? `X ${(site.normalized_x * 100).toFixed(1)}% · Y ${(site.normalized_y * 100).toFixed(1)}%` : "Needs placement";
  const heading = raw?.heading_degrees != null ? `${Math.round(raw.heading_degrees)}°` : "Unavailable";
  return [
    ["Captured", formatWhen(observation.created_at)],
    ["World coordinate", gps],
    ["GPS accuracy", accuracy],
    ["Roof coordinate", roof],
    ["Heading", heading],
    ["Evidence state", observation.authority_state === "server_recorded" ? "Saved to Roof Survey Portal" : "Saved on this device"]
  ];
}

function latestAIDraft(observation) {
  const drafts = observation?.server_record?.ai_interpretations || [];
  return drafts.length ? drafts[drafts.length - 1] : null;
}

function draftText(value) {
  if (value == null) return "";
  if (typeof value === "object" && "value" in value) return String(value.value ?? "");
  return String(value);
}

function renderObservationAuthority(observation) {
  const panel = $("#findingAuthority");
  if (!panel) return;
  panel.hidden = !state.serverSyncEnabled;
  if (panel.hidden) return;

  const server = observation?.server_record || null;
  const evidenceIds = server?.evidence_ids || [];
  const draft = latestAIDraft(observation);
  const verified = server?.verified_finding || null;
  const job = observation?.ai_job || null;
  const latestVerification = (server?.verifications || []).at(-1) || null;
  const busy = ["queued", "running"].includes(job?.state);

  $("#originalEvidenceSummary").textContent = evidenceIds.length
    ? `${evidenceIds.length} server-accepted evidence item${evidenceIds.length === 1 ? "" : "s"}`
    : server
      ? "No accepted server evidence yet"
      : "Waiting for the observation sync receipt";

  const draftCard = $("#aiDraftCard");
  draftCard.hidden = !draft;
  if (draft) {
    $("#aiDraftTitle").textContent = draftText(draft.title) || "Untitled AI draft";
    $("#aiDraftSummary").textContent = [
      draftText(draft.description),
      draftText(draft.condition),
      draftText(draft.risk) ? `Risk: ${draftText(draft.risk)}` : "",
      draftText(draft.recommended_action) ? `Suggested action: ${draftText(draft.recommended_action)}` : "",
      (draft.uncertainties || []).length ? `Uncertainty: ${draft.uncertainties.join("; ")}` : ""
    ].filter(Boolean).join("\n") || "The provider returned structured fields without a narrative summary.";
    $("#aiDraftMeta").textContent = `${draft.provider || "Approved provider"} · ${draft.model || "model not named"} · evidence ${(draft.evidence_ids || []).length}`;
  }

  const verifiedCard = $("#verifiedFindingCard");
  verifiedCard.hidden = !verified;
  if (verified) {
    $("#verifiedFindingTitle").textContent = verified.title || "Verified finding";
    $("#verifiedFindingSummary").textContent = [
      verified.description || verified.condition,
      verified.risk ? `Risk: ${verified.risk}` : "",
      verified.recommended_action ? `Action: ${verified.recommended_action}` : ""
    ].filter(Boolean).join("\n") || "Verified without an additional narrative.";
    $("#verifiedFindingMeta").textContent = `Verified by ${verified.verified_by || latestVerification?.actor || "named reviewer"} · ${formatWhen(verified.verified_at || latestVerification?.created_at)}`;
  }

  const queue = $("#queueAiDraft");
  queue.hidden = !state.aiEnabled || !server || !evidenceIds.length || Boolean(draft);
  queue.disabled = busy;
  queue.textContent = busy ? "AI DRAFT QUEUED" : job?.state === "failed" ? "RETRY AI DRAFT" : "CREATE AI DRAFT";

  const reviewable = Boolean(draft && canVerifyFindings());
  const currentDraftVerified = Boolean(
    verified
    && latestVerification?.ai_interpretation_id === draft?.ai_interpretation_id
    && latestVerification?.verified_finding
  );
  $("#verificationReasonField").hidden = !reviewable;
  $("#acceptAiDraft").hidden = !reviewable || currentDraftVerified;
  $("#correctAiDraft").hidden = !reviewable;
  $("#rejectAiDraft").hidden = !reviewable || currentDraftVerified;
  $("#aiActions").hidden = queue.hidden && !reviewable;

  const authorityState = $("#authorityState");
  if (verified) authorityState.textContent = "Named human verification is current";
  else if (draft) authorityState.textContent = "AI draft awaits a named human decision";
  else if (job?.state === "failed") authorityState.textContent = job.safe_error?.message || "AI processing failed; evidence is unchanged";
  else if (job?.state === "retry_wait") authorityState.textContent = "AI processing will retry; evidence is unchanged";
  else if (busy) authorityState.textContent = "AI draft processing is in progress";
  else if (!server) authorityState.textContent = "Waiting for a server sync receipt";
  else if (!evidenceIds.length) authorityState.textContent = "Attach and sync original evidence before analysis";
  else if (!state.aiEnabled) authorityState.textContent = "AI processing is not approved or configured";
  else authorityState.textContent = "Original evidence is ready for optional analysis";
}

function renderObservationLifecycle(observation) {
  const panel = $("#lifecyclePanel");
  if (!panel) return;
  const server = observation?.server_record || null;
  panel.hidden = !server || (!canManageRepairs() && !canVerifyFindings());
  if (panel.hidden) return;

  const status = String(server.status || "observed");
  const repairs = server.repairs || [];
  const repair = repairs.at(-1) || null;
  const events = server.events || [];
  $("#lifecycleState").textContent = `${status.replaceAll("_", " ")} · ${repairs.length} repair attempt${repairs.length === 1 ? "" : "s"}`;
  $("#lifecycleTimeline").innerHTML = events.length
    ? events.slice(-8).reverse().map(event => `<div class="lifecycle-event"><i></i><span><b>${escapeHtml(String(event.event_type || "event").replaceAll("_", " ").toUpperCase())}</b><small>${escapeHtml(event.actor || "Recorded actor")}${event.reason ? ` · ${escapeHtml(event.reason)}` : ""}</small></span><time>${escapeHtml(formatWhen(event.occurred_at || event.created_at))}</time></div>`).join("")
    : '<div class="authority-card original"><b>Original observation recorded</b><small>Lifecycle events append here without replacing this pin.</small></div>';

  $("#workOrderFields").hidden = !(canManageRepairs() && ["verified", "reopened"].includes(status));
  const evidenceReady = Boolean(repair && (server.evidence_ids || []).length && canManageRepairs());
  $("#repairEvidenceFields").hidden = !evidenceReady;
  const chosen = new Set($$("[data-repair-evidence]:checked").map(input => input.value));
  $("#repairEvidenceChoices").innerHTML = (observation.media || []).filter(media => media.evidence_id && media.sync_state === "verified").map(media =>
    `<label><input type="checkbox" data-repair-evidence value="${escapeHtml(media.evidence_id)}" ${chosen.has(media.evidence_id) ? "checked" : ""}><span>${escapeHtml(media.name)}<small>${escapeHtml(formatWhen(media.captured_at))}</small></span></label>`
  ).join("");
  $("#linkRepairEvidence").textContent = "LINK SELECTED EVIDENCE";

  const visibleEvents = new Set();
  if (canManageRepairs() && status === "work_ordered" && repair) visibleEvents.add("repair_started");
  if (canManageRepairs() && status === "repair_in_progress" && repair) visibleEvents.add("repair_completed");
  if (canVerifyFindings() && status === "repaired") {
    visibleEvents.add("qa_passed");
    visibleEvents.add("qa_failed");
  }
  if (canVerifyFindings() && status === "qa_passed") visibleEvents.add("closed");
  if (canVerifyFindings() && status === "verified" && ["information", "good"].includes(server.category)) visibleEvents.add("closed");
  if (canManageRepairs() && ["qa_failed", "qa_passed", "closed"].includes(status)) visibleEvents.add("reopened");
  for (const button of $$("[data-lifecycle-event]")) {
    button.hidden = !visibleEvents.has(button.dataset.lifecycleEvent);
  }
  $("#lifecycleActions").hidden = visibleEvents.size === 0;
  $("#lifecycleReasonField").hidden = visibleEvents.size === 0;
}

async function refreshObservationAuthority(observation = state.selectedObservation, { quiet = false } = {}) {
  if (!observation || !state.serverSyncEnabled || observation.authority_state !== "server_recorded") {
    if (observation) renderObservationAuthority(observation);
    return observation?.server_record || null;
  }
  try {
    const response = await api(`${siteIntelligenceApi()}/observations/${encodeURIComponent(observation.id)}`);
    observation.server_record = response.observation;
    await loadRemoteEvidence(observation);
    if (state.selectedObservation?.id === observation.id) $("#observationMedia").innerHTML = mediaMarkup(observation);
    observation.display_code = response.observation?.display_code || observation.display_code;
    await dbPut("observations", observation);
    if (state.selectedObservation?.id === observation.id) renderObservationAuthority(observation);
    if (state.selectedObservation?.id === observation.id) renderObservationLifecycle(observation);
    return response.observation;
  } catch (error) {
    if (!quiet) showToast(`Server finding could not refresh: ${error.message}`, true);
    renderObservationAuthority(observation);
    renderObservationLifecycle(observation);
    return null;
  }
}

async function pollAIJob(observation, jobId) {
  const projectId = state.project?.project_id;
  for (let attempt = 0; attempt < 180; attempt += 1) {
    if (state.project?.project_id !== projectId || !navigator.onLine) return;
    const response = await api(`${siteIntelligenceApi()}/ai-jobs/${encodeURIComponent(jobId)}`);
    observation.ai_job = response.ai_job;
    await dbPut("observations", observation);
    if (state.selectedObservation?.id === observation.id) renderObservationAuthority(observation);
    if (response.ai_job?.state === "complete") {
      await refreshObservationAuthority(observation);
      showToast("AI draft ready · named human verification is still required");
      return;
    }
    if (["failed", "retry_wait"].includes(response.ai_job?.state)) {
      showToast(response.ai_job.safe_error?.message || "AI draft did not complete; original evidence is unchanged", true);
      return;
    }
    await new Promise(resolve => setTimeout(resolve, 1500));
  }
  showToast("AI draft is still processing; use Refresh to check it later");
}

async function queueAIDraft() {
  const observation = state.selectedObservation;
  if (!observation || !state.aiEnabled) return;
  const button = $("#queueAiDraft");
  button.disabled = true;
  try {
    await prepareAndSyncProject();
    const server = await refreshObservationAuthority(observation, { quiet: true });
    const evidenceIds = server?.evidence_ids || [];
    if (!evidenceIds.length) throw new Error("Original evidence must finish server verification first");
    if (!observation.ai_operation_id || observation.ai_job?.state === "failed") observation.ai_operation_id = uuid();
    const mediaTypes = new Set((observation.media || []).map(item => item.type));
    const tasks = [];
    if (mediaTypes.has("audio")) tasks.push("transcription");
    if (mediaTypes.has("photo") || mediaTypes.has("video")) tasks.push("vision");
    tasks.push("extraction");
    const response = await apiJson(`${siteIntelligenceApi()}/observations/${encodeURIComponent(observation.id)}/ai-jobs`, {
      client_operation_id: observation.ai_operation_id,
      pipeline_version: "site-intelligence-field-v1",
      evidence_ids: evidenceIds,
      tasks
    });
    observation.ai_job = response.ai_job;
    await dbPut("observations", observation);
    renderObservationAuthority(observation);
    await pollAIJob(observation, response.ai_job.job_id);
  } catch (error) {
    showToast(`AI draft was not started: ${error.message}`, true);
  } finally {
    button.disabled = false;
    renderObservationAuthority(observation);
  }
}

function correctedFindingFromForm(observation) {
  const site = observation.site_position;
  const location = site
    ? `Plan X ${(site.normalized_x * 100).toFixed(1)}%, Y ${(site.normalized_y * 100).toFixed(1)}%`
    : observation.raw_position
      ? `GPS ${formatCoordinate(observation.raw_position.latitude)}, ${formatCoordinate(observation.raw_position.longitude)}`
      : null;
  const note = $("#findingNote").value.trim();
  return {
    title: $("#findingTitle").value.trim() || "Field observation",
    category: $("#findingCategory").value || null,
    severity: $("#findingSeverity").value || null,
    location,
    condition: note || null,
    measurement: null,
    risk: null,
    recommended_action: null,
    description: note || null,
    uncertainties: []
  };
}

async function verifyAIDraft(decision) {
  const observation = state.selectedObservation;
  const draft = latestAIDraft(observation);
  if (!observation || !draft || !canVerifyFindings()) return;
  const reason = $("#verificationReason").value.trim();
  if (decision === "rejected" && !reason) {
    showToast("Add a reason before rejecting the AI draft", true);
    $("#verificationReason").focus();
    return;
  }
  if (decision === "corrected" && !reason) {
    showToast("Describe the material correction before verifying edits", true);
    $("#verificationReason").focus();
    return;
  }
  const buttons = [$("#acceptAiDraft"), $("#correctAiDraft"), $("#rejectAiDraft")];
  buttons.forEach(button => { button.disabled = true; });
  try {
    const body = {
      client_operation_id: uuid(),
      ai_interpretation_id: draft.ai_interpretation_id,
      decision,
      reason
    };
    if (decision === "corrected") body.corrected_finding = correctedFindingFromForm(observation);
    const response = await apiJson(
      `${siteIntelligenceApi()}/observations/${encodeURIComponent(observation.id)}/verifications`,
      body
    );
    observation.server_record = response.observation;
    await dbPut("observations", observation);
    renderObservationAuthority(observation);
    renderObservationLifecycle(observation);
    renderObservationList();
    showToast(decision === "rejected"
      ? "AI draft rejected · original evidence remains authoritative"
      : `Finding verified by ${response.observation?.verified_finding?.verified_by || "the signed-in reviewer"}`);
  } catch (error) {
    showToast(`Verification was not recorded: ${error.message}`, true);
  } finally {
    buttons.forEach(button => { button.disabled = false; });
  }
}

async function linkWorkOrder() {
  const observation = state.selectedObservation;
  if (!observation?.server_record || !canManageRepairs()) return;
  const reference = $("#workOrderReference").value.trim();
  if (!reference) {
    showToast("Enter the work order reference", true);
    $("#workOrderReference").focus();
    return;
  }
  const button = $("#linkWorkOrder");
  button.disabled = true;
  try {
    const response = await apiJson(
      `${siteIntelligenceApi()}/observations/${encodeURIComponent(observation.id)}/repairs`,
      {
        repair_id: uuid(),
        client_operation_id: uuid(),
        work_order_reference: reference,
        assigned_to: $("#repairAssignee").value.trim() || null,
        note: $("#workOrderNote").value.trim()
      }
    );
    observation.server_record = response.observation;
    await dbPut("observations", observation);
    renderObservationLifecycle(observation);
    showToast(`Work order ${reference} linked to ${observation.display_code}`);
  } catch (error) {
    showToast(`Work order was not linked: ${error.message}`, true);
  } finally {
    button.disabled = false;
  }
}

async function linkRepairEvidence() {
  const observation = state.selectedObservation;
  const repair = observation?.server_record?.repairs?.at(-1);
  const evidenceIds = $$("[data-repair-evidence]:checked").map(input => input.value);
  if (!repair || !canManageRepairs()) return;
  if (!evidenceIds.length) { showToast("Choose the evidence for this repair phase", true); return; }
  const button = $("#linkRepairEvidence");
  button.disabled = true;
  try {
    await apiJson(`${siteIntelligenceApi()}/repairs/${encodeURIComponent(repair.repair_id)}/evidence`, {
      client_operation_id: uuid(),
      phase: $("#repairEvidencePhase").value,
      evidence_ids: evidenceIds,
      note: $("#repairEvidenceNote").value.trim()
    });
    await refreshObservationAuthority(observation);
    showToast(`${$("#repairEvidencePhase").value} evidence linked to the original pin`);
  } catch (error) {
    showToast(`Repair evidence was not linked: ${error.message}`, true);
  } finally {
    button.disabled = false;
  }
}

async function appendLifecycleEvent(eventType) {
  const observation = state.selectedObservation;
  if (!observation?.server_record) return;
  const repair = observation.server_record.repairs?.at(-1) || null;
  const reason = $("#lifecycleReason").value.trim();
  if (eventType === "reopened" && !reason) {
    showToast("A reopen reason is required", true);
    $("#lifecycleReason").focus();
    return;
  }
  if (eventType === "closed" && ["information", "good"].includes(observation.server_record.category) && !reason) {
    showToast("Record a disposition before closing without repair", true);
    $("#lifecycleReason").focus();
    return;
  }
  const buttons = $$("[data-lifecycle-event]");
  buttons.forEach(button => { button.disabled = true; });
  try {
    const response = await apiJson(
      `${siteIntelligenceApi()}/observations/${encodeURIComponent(observation.id)}/events`,
      {
        client_operation_id: uuid(),
        event_type: eventType,
        repair_id: ["repair_started", "repair_completed"].includes(eventType) ? repair?.repair_id || null : null,
        occurred_at: new Date().toISOString(),
        reason,
        disposition: eventType === "closed" ? reason || "QA passed" : null
      }
    );
    observation.server_record = response.observation;
    await dbPut("observations", observation);
    renderObservationLifecycle(observation);
    renderObservationList();
    showToast(`${eventType.replaceAll("_", " ")} recorded on ${observation.display_code}`);
  } catch (error) {
    showToast(`Lifecycle event was not recorded: ${error.message}`, true);
  } finally {
    buttons.forEach(button => { button.disabled = false; });
  }
}

function openObservation(id) {
  const observation = state.observations.find(item => item.id === id);
  if (!observation) return;
  state.selectedObservation = observation;
  $("#observationCode").textContent = observation.display_code;
  $("#observationHeading").textContent = observation.title || "Field observation";
  $("#findingTitle").value = observation.title || "";
  $("#findingCategory").value = PIN_COLORS.has(observation.category) ? observation.category : "information";
  $("#findingSeverity").value = observation.severity || "info";
  $("#findingNote").value = observation.note || "";
  $("#observationMedia").innerHTML = mediaMarkup(observation);
  $("#attachEvidenceActions").hidden = !(
    captureReady() && state.walk?.status === "active" && observation.project_id === state.project?.project_id
  );
  $("#evidenceFacts").innerHTML = observationFacts(observation).map(([label, value]) => `<div class="evidence-fact"><span>${escapeHtml(label)}</span><b>${escapeHtml(value)}</b></div>`).join("");
  $("#placeObservation").textContent = observation.site_position ? "MOVE PIN" : "PLACE PIN";
  $("#verificationReason").value = "";
  $("#lifecycleReason").value = "";
  renderObservationAuthority(observation);
  renderObservationLifecycle(observation);
  showDialog($("#observationDialog"));
  if (state.serverSyncEnabled && observation.authority_state === "server_recorded") {
    refreshObservationAuthority(observation, { quiet: true });
    if (observation.ai_job?.job_id && ["queued", "running"].includes(observation.ai_job.state)) {
      pollAIJob(observation, observation.ai_job.job_id).catch(() => {});
    }
  }
}

async function saveObservation(event) {
  event.preventDefault();
  const observation = state.selectedObservation;
  if (!observation) return;
  observation.title = $("#findingTitle").value.trim() || "Field observation";
  observation.category = $("#findingCategory").value;
  observation.severity = $("#findingSeverity").value;
  observation.note = $("#findingNote").value.trim();
  observation.updated_at = new Date().toISOString();
  await dbPut("observations", observation);
  $("#observationDialog").close();
  renderAll();
  showToast(`${observation.display_code} saved locally`);
  prepareAndSyncProject().catch(() => showToast("Saved on this device · sync will retry", true));
}

async function enterPlacementMode() {
  const observation = state.selectedObservation;
  if (!observation) return;
  observation.title = $("#findingTitle").value.trim() || "Field observation";
  observation.category = $("#findingCategory").value;
  observation.severity = $("#findingSeverity").value;
  observation.note = $("#findingNote").value.trim();
  observation.updated_at = new Date().toISOString();
  await dbPut("observations", observation);
  if (!state.plan) {
    $("#observationDialog").close();
    openPlanDialog();
    showToast("Select the project plan, then place the finding");
    return;
  }
  state.placementTarget = observation.id;
  $("#observationDialog").close();
  renderPlacementHint();
  renderPins();
}

async function placeAt(normalizedX, normalizedY, method = "manual_tap") {
  const observation = state.observations.find(item => item.id === state.placementTarget);
  if (!observation || !state.plan) return;
  const previous = observation.site_position ? { ...observation.site_position } : null;
  const now = new Date().toISOString();
  const next = {
    roof_section_id: null,
    roof_section_label: "Roof section unassigned",
    normalized_x: clamp(normalizedX),
    normalized_y: clamp(normalizedY),
    capture_map_name: state.plan.display_name || state.plan.name,
    capture_map_path: state.plan.path,
    capture_map_page: state.plan.page || 1,
    capture_map_layer_id: activePlanLayerId(),
    registration_state: state.plan.registration_state === "approved" ? "approved_manual" : "preview_only_manual",
    placed_at: now
  };
  observation.site_position = next;
  observation.pin_revisions = [...(observation.pin_revisions || []), {
    revision: (observation.pin_revisions?.length || 0) + 1,
    previous,
    next: { ...next },
    method,
    reason: previous ? "Field pin correction" : "Initial manual placement",
    at: now,
    raw_gps_unchanged: true
  }];
  observation.updated_at = now;
  await dbPut("observations", observation);
  prepareAndSyncProject().catch(() => showToast("Saved on this device · sync will retry", true));
  state.placementTarget = null;
  renderAll();
  showToast(`${observation.display_code} placed · original GPS unchanged`);
}

function onPlanClick(event) {
  if (state.suppressMapClick) { state.suppressMapClick = false; return; }
  if (!state.placementTarget || !state.plan) return;
  if (event.target.closest(".map-pin")) return;
  const point = mapNormalizedPoint(event.clientX, event.clientY);
  if (point) placeAt(point.x, point.y);
}

function pinPointerDown(event) {
  const button = event.currentTarget;
  const observation = state.observations.find(item => item.id === button.dataset.observationId);
  if (!observation?.site_position) return;
  event.preventDefault();
  event.stopPropagation();
  state.placementTarget = observation.id;
  state.selectedObservation = observation;
  state.drag = {
    observation,
    button,
    pointerId: event.pointerId,
    startX: event.clientX,
    startY: event.clientY,
    original: { ...observation.site_position },
    moved: false
  };
  button.setPointerCapture?.(event.pointerId);
}

function pinPointerMove(event) {
  if (!state.drag || event.pointerId !== state.drag.pointerId) return;
  const point = mapNormalizedPoint(event.clientX, event.clientY, { clampToPlan: true });
  if (!point) return;
  const { x, y } = point;
  if (Math.hypot(event.clientX - state.drag.startX, event.clientY - state.drag.startY) > 5) state.drag.moved = true;
  state.drag.observation.site_position.normalized_x = x;
  state.drag.observation.site_position.normalized_y = y;
  state.drag.button.style.left = `${x * 100}%`;
  state.drag.button.style.top = `${y * 100}%`;
}

async function pinPointerUp(event) {
  if (!state.drag || event.pointerId !== state.drag.pointerId) return;
  const drag = state.drag;
  state.drag = null;
  try {
    if (!drag.button.hasPointerCapture || drag.button.hasPointerCapture(event.pointerId)) {
      drag.button.releasePointerCapture?.(event.pointerId);
    }
  } catch (_) {
    // A lost capture must not strand the correction state or discard the pin.
  }
  if (!drag.moved) {
    state.placementTarget = null;
    openObservation(drag.observation.id);
    renderAll();
    return;
  }
  state.suppressMapClick = true;
  const now = new Date().toISOString();
  const current = { ...drag.observation.site_position, placed_at: now };
  drag.observation.site_position = current;
  drag.observation.pin_revisions = [...(drag.observation.pin_revisions || []), {
    revision: (drag.observation.pin_revisions?.length || 0) + 1,
    previous: drag.original,
    next: { ...current },
    method: "manual_drag",
    reason: "Field pin correction",
    at: now,
    raw_gps_unchanged: true
  }];
  drag.observation.updated_at = now;
  await dbPut("observations", drag.observation);
  prepareAndSyncProject().catch(() => showToast("Saved on this device · sync will retry", true));
  state.placementTarget = null;
  renderAll();
  showToast(`${drag.observation.display_code} moved · GPS evidence unchanged`);
}

function renderPins() {
  const layer = $("#pinsLayer");
  const placed = state.observations.filter(item => item.site_position && state.plan && item.site_position.capture_map_path === state.plan.path && Number(item.site_position.capture_map_page || 1) === Number(state.plan.page || 1));
  layer.innerHTML = placed.map(observation => {
    const site = observation.site_position;
    const value = observation.server_record?.verified_finding ? observation.server_record.category : observation.category;
    const category = PIN_COLORS.has(value) ? value : "information";
    const selected = observation.id === state.placementTarget ? " selected" : "";
    return `<button class="map-pin ${category}${selected}" type="button" data-observation-id="${escapeHtml(observation.id)}" style="left:${clamp(site.normalized_x) * 100}%;top:${clamp(site.normalized_y) * 100}%" aria-label="${escapeHtml(observation.display_code)} ${escapeHtml(observation.title)}">
      <svg viewBox="0 0 42 50" aria-hidden="true"><path d="M21 2C10.5 2 2 10.5 2 21c0 15.2 19 27 19 27s19-11.8 19-27C40 10.5 31.5 2 21 2Z"/><circle cx="21" cy="20" r="7"/></svg><b>${Number(observation.local_sequence) || ""}</b>
    </button>`;
  }).join("");
  layer.querySelectorAll(".map-pin").forEach(pin => {
    pin.addEventListener("pointerdown", pinPointerDown);
    pin.addEventListener("pointermove", pinPointerMove);
    pin.addEventListener("pointerup", pinPointerUp);
    pin.addEventListener("pointercancel", pinPointerUp);
  });
}

function renderUnplaced() {
  const unplaced = state.observations.filter(item => !item.site_position);
  const rail = $("#unplacedRail");
  rail.hidden = unplaced.length === 0;
  $("#unplacedCount").textContent = `${unplaced.length} unplaced`;
  $("#unplacedList").innerHTML = unplaced.map(observation => `<button type="button" class="unplaced-chip${state.placementTarget === observation.id ? " active" : ""}" data-observation-id="${escapeHtml(observation.id)}">${escapeHtml(observation.display_code)} · ${escapeHtml(observation.title)}</button>`).join("");
  $("#unplacedList").querySelectorAll("[data-observation-id]").forEach(button => {
    button.addEventListener("click", () => {
      const observation = state.observations.find(item => item.id === button.dataset.observationId);
      if (!observation) return;
      state.selectedObservation = observation;
      if (!state.plan) { openPlanDialog(); return; }
      state.placementTarget = observation.id;
      renderAll();
    });
  });
}

function renderPlacementHint() {
  const hint = $("#placementHint");
  const observation = state.observations.find(item => item.id === state.placementTarget);
  hint.hidden = !observation || !state.plan;
  if (observation) hint.querySelector("b").textContent = observation.display_code;
}

function renderObservationList() {
  const list = $("#observationList");
  if (!state.observations.length) {
    list.innerHTML = '<div class="empty-state compact"><h3>No observations yet</h3><p>Start a walk, then use Photo, Video, Talk, or Finding.</p></div>';
    return;
  }
  list.innerHTML = state.observations.slice().reverse().map(observation => {
    const value = observation.server_record?.verified_finding ? observation.server_record.category : observation.category;
    const category = PIN_COLORS.has(value) ? value : "information";
    const location = observation.site_position ? `Roof X ${(observation.site_position.normalized_x * 100).toFixed(1)}% · Y ${(observation.site_position.normalized_y * 100).toFixed(1)}%` : "Needs plan placement";
    const syncLabel = observation.sync_state === "synced" ? "SYNCED" : observation.sync_state === "waiting_for_media_upload" ? "MEDIA PENDING" : "LOCAL";
    return `<button class="observation-row ${category}" type="button" data-observation-id="${escapeHtml(observation.id)}"><span class="sev"></span><span><b>${escapeHtml(observation.display_code)} · ${escapeHtml(observation.title)}</b><span>${escapeHtml(location)} · ${escapeHtml(formatWhen(observation.created_at))}</span></span><small>${(observation.media || []).length} media<br>${syncLabel}</small></button>`;
  }).join("");
  list.querySelectorAll("[data-observation-id]").forEach(button => button.addEventListener("click", () => {
    $("#listDialog").close();
    openObservation(button.dataset.observationId);
  }));
}

function reportWalk() {
  const selected = state.walks.find(walk => walk.id === state.selectedReportWalk && walk.status === "ended");
  if (selected) return selected;
  if (state.walk?.status === "ended") return state.walk;
  return state.walks.find(walk => walk.status === "ended") || null;
}

function reportObservations(walk = reportWalk(), reportType = $("#reportType")?.value || "site_inspection") {
  if (!walk) return [];
  return state.observations.filter(observation => (
    observation.walk_id === walk.id
    && observation.server_record?.verified_finding
    && (
      reportType !== "repair_closeout"
      || ["qa_passed", "closed"].includes(observation.server_record?.status)
    )
  ));
}

function reportSourcePlan(walk = reportWalk()) {
  const plan = walk?.plan || state.plan;
  const sourceSha256 = plan?.server_source_sha256 || plan?.source_sha256;
  if (!plan?.relative_path || !/^[0-9a-f]{64}$/.test(sourceSha256 || "")) return null;
  return {
    name: plan.name || plan.relative_path.split("/").at(-1) || "Project plan",
    relative_path: plan.relative_path,
    page: Math.max(1, Number(plan.page) || 1),
    source_sha256: sourceSha256
  };
}

function renderReportPanel() {
  const panel = $("#reportPanel");
  if (!panel) return;
  const walk = reportWalk();
  const report = state.currentReport;
  panel.hidden = !state.reportsEnabled || !walk || (!canPublishReports() && !report);
  if (panel.hidden) return;

  $("#reportWalkChoice").innerHTML = state.walks.filter(item => item.status === "ended").map(item => {
    const count = state.observations.filter(observation => observation.walk_id === item.id).length;
    return `<option value="${escapeHtml(item.id)}" ${walk.id === item.id ? "selected" : ""}>${escapeHtml(formatWhen(item.started_at))} · ${count} finding${count === 1 ? "" : "s"}</option>`;
  }).join("");

  const reportTypeControl = $("#reportType");
  if (report?.report_type) reportTypeControl.value = report.report_type;
  reportTypeControl.disabled = Boolean(report);
  const selectedReportType = report?.report_type || reportTypeControl.value;
  const eligible = reportObservations(walk, selectedReportType);
  const source = reportSourcePlan(walk);
  const publish = $("#publishReport");
  const open = $("#openReport");
  const createNext = $("#newReport");
  const jobState = report?.job?.state;
  const published = report?.state === "published";
  publish.hidden = published || !canPublishReports();
  publish.disabled = !eligible.length || !source || ["queued", "running"].includes(jobState);
  publish.textContent = ["queued", "running"].includes(jobState)
    ? "PUBLISHING…"
    : jobState === "failed" || jobState === "retry_wait"
      ? "RETRY PDF"
      : "PUBLISH PDF";
  open.hidden = !published;
  createNext.hidden = !published || !canPublishReports();
  if (published) {
    open.href = `${siteIntelligenceApi()}/reports/${encodeURIComponent(report.report_id)}/document`;
    $("#reportState").textContent = `Published ${report.report_type.replaceAll("_", " ")} v${report.version}`;
    $("#reportDetail").textContent = `${report.page_count || "PDF"} page${Number(report.page_count) === 1 ? "" : "s"} · immutable snapshot ${String(report.snapshot_sha256 || "").slice(0, 12)}…`;
  } else if (jobState === "failed" || jobState === "retry_wait") {
    $("#reportState").textContent = "Report publishing needs attention";
    $("#reportDetail").textContent = report.job?.safe_error?.message || "The frozen snapshot remains available for retry.";
  } else if (["queued", "running"].includes(jobState)) {
    $("#reportState").textContent = "Frozen report is publishing";
    $("#reportDetail").textContent = `${eligible.length} named human-verified finding${eligible.length === 1 ? "" : "s"} included.`;
  } else if (!source) {
    $("#reportState").textContent = "Approved source plan required";
    $("#reportDetail").textContent = "The report will not publish without the immutable project-relative plan hash.";
  } else if (!eligible.length) {
    $("#reportState").textContent = selectedReportType === "repair_closeout"
      ? "Closed or QA-passed repair required"
      : "Human verification required";
    $("#reportDetail").textContent = selectedReportType === "repair_closeout"
      ? "A repair closeout includes only named human-verified findings that passed QA or closed."
      : "Review at least one AI draft as a named person before publishing.";
  } else {
    $("#reportState").textContent = `${eligible.length} verified finding${eligible.length === 1 ? "" : "s"} ready`;
    $("#reportDetail").textContent = "Publishing freezes the source plan, ended walk, and current verified findings.";
  }
}

async function refreshReportAuthority() {
  const walk = reportWalk();
  if (!walk || !state.serverSyncEnabled) {
    renderReportPanel();
    return;
  }
  const candidates = state.observations.filter(observation => (
    observation.walk_id === walk.id && observation.authority_state === "server_recorded"
  ));
  await Promise.all(candidates.map(observation => refreshObservationAuthority(observation, { quiet: true })));
  if (state.currentReport?.report_id) {
    try {
      const clientOperationId = state.currentReport.client_operation_id;
      const response = await api(`${siteIntelligenceApi()}/reports/${encodeURIComponent(state.currentReport.report_id)}`);
      state.currentReport = { ...response.report, client_operation_id: clientOperationId };
      await dbPut("settings", {
        key: `site-report:${state.project.project_id}:${walk.id}`,
        value: state.currentReport
      });
    } catch (_) { /* retain the last durable receipt for an offline display */ }
  }
  renderObservationList();
  renderReportPanel();
}

async function pollReport(reportId, walk) {
  for (let attempt = 0; attempt < 24; attempt += 1) {
    const clientOperationId = state.currentReport?.client_operation_id;
    const response = await api(`${siteIntelligenceApi()}/reports/${encodeURIComponent(reportId)}`);
    state.currentReport = { ...response.report, client_operation_id: clientOperationId };
    await dbPut("settings", {
      key: `site-report:${state.project.project_id}:${walk.id}`,
      value: state.currentReport
    });
    renderReportPanel();
    if (response.report?.state === "published") {
      showToast("Site Intelligence PDF published to the project reports");
      return;
    }
    if (["failed", "retry_wait"].includes(response.report?.job?.state)) {
      showToast(response.report.job.safe_error?.message || "Report publishing needs attention", true);
      return;
    }
    await new Promise(resolve => setTimeout(resolve, 500));
  }
  showToast("The frozen report is still publishing; reopen Observations to check it");
}

async function publishReport() {
  const walk = reportWalk();
  if (!walk || !state.reportsEnabled || !canPublishReports()) return;
  const button = $("#publishReport");
  button.disabled = true;
  try {
    await prepareAndSyncProject();
    await refreshReportAuthority();
    const reportType = $("#reportType").value;
    const observations = reportObservations(walk, reportType);
    const sourcePlan = reportSourcePlan(walk);
    if (!observations.length) throw new Error("At least one named human-verified finding is required");
    if (!sourcePlan) throw new Error("The approved plan source hash is unavailable");
    const prior = state.currentReport;
    const reportId = prior?.report_id || uuid();
    const operationId = prior?.client_operation_id || uuid();
    const response = await apiJson(`${siteIntelligenceApi()}/reports`, {
      report_id: reportId,
      client_operation_id: operationId,
      report_type: reportType,
      walk_id: walk.id,
      observation_ids: observations.map(observation => observation.id),
      source_plan: sourcePlan
    });
    state.currentReport = { ...response.report, client_operation_id: operationId };
    await dbPut("settings", {
      key: `site-report:${state.project.project_id}:${walk.id}`,
      value: state.currentReport
    });
    renderReportPanel();
    await pollReport(reportId, walk);
  } catch (error) {
    showToast(`Report was not published: ${error.message}`, true);
  } finally {
    button.disabled = false;
    renderReportPanel();
  }
}

async function startNewReport() {
  const walk = reportWalk();
  if (!walk || !canPublishReports()) return;
  state.currentReport = null;
  await dbDelete("settings", `site-report:${state.project.project_id}:${walk.id}`);
  $("#reportType").disabled = false;
  renderReportPanel();
  showToast("Choose a report type; the prior published PDF remains in Project Plans");
}

function renderCaptureControls() {
  const ready = captureReady();
  const active = ready && state.walk?.status === "active";
  const recorderActive = state.recorder?.state === "recording";
  $("#startWalk").hidden = active;
  $("#captureActions").hidden = !active;
  $("#endWalk").hidden = !ready || !["active", "paused"].includes(state.walk?.status);
  const startLabel = $("#startWalk b");
  const startSmall = $("#startWalk small");
  if (state.walk?.status === "paused") {
    startLabel.textContent = "RESUME WALK";
    startSmall.textContent = "GPS PAUSED ON THIS DEVICE";
  } else {
    startLabel.textContent = ready ? "START WALK" : "CAPTURE LOCKED";
    startSmall.textContent = ready
      ? "READY ON THIS JOB"
      : state.serverSyncEnabled && !activePlanLayerId()
        ? "APPROVED PLAN REQUIRED"
        : "SECURE STORAGE + SYNC REQUIRED";
  }
  $("#startWalk").disabled = !ready;
  const talk = $("#talkAction");
  talk.classList.toggle("recording", recorderActive);
  talk.querySelector("b").textContent = recorderActive ? "STOP" : "TALK";
}

function renderPlanAuthority() {
  const panel = $("#planAuthority");
  const button = $("#approvePlan");
  if (!state.plan || !state.mapRegistrationEnabled || activePlanLayerId()) {
    panel.hidden = true;
    button.hidden = true;
    return;
  }
  panel.hidden = false;
  const layer = matchingServerLayer();
  const layerState = layer?.state || state.plan.registration_state || "preview_only";
  const title = $("#planAuthorityTitle");
  const detail = $("#planAuthorityDetail");
  const discoveredPreview = Boolean(
    state.plan.requires_human_approval && state.plan.registration_state !== "approved"
  );
  button.hidden = true;
  if (["registering", "queued", "processing"].includes(layerState)) {
    title.textContent = "Preparing plan provenance";
    detail.textContent = "Roof Survey Portal is rendering the selected project document as an immutable field layer.";
  } else if (layerState === "preview") {
    title.textContent = "Plan approval required";
    detail.textContent = canManageLayers()
      ? "Approve normalized placement. This does not claim survey control or automatic GPS-to-plan accuracy."
      : "An authorized plan manager must approve this project document before field capture.";
    button.textContent = "APPROVE PLAN";
    button.hidden = !canManageLayers();
  } else if (["changed", "rejected", "registration_failed"].includes(layerState)) {
    title.textContent = "Plan version needs attention";
    detail.textContent = "Select the current project document and register a new immutable version.";
  } else {
    title.textContent = discoveredPreview ? "Selected plan preview — verify" : "Approved plan required";
    detail.textContent = canManageLayers()
      ? discoveredPreview
        ? `${state.plan.selection_label || "Selected project plan"} · ${state.plan.sheet_label || `page ${state.plan.page || 1}`}. Confirm it is the construction-site plan, then prepare its immutable field layer.`
        : "Prepare this project document as an immutable field layer, then approve its normalized placement."
      : "Ask a project engineer, estimator, preconstruction manager, or admin to verify and approve this layer.";
    button.textContent = "PREPARE PLAN";
    button.hidden = !canManageLayers();
  }
}

function renderStatus() {
  const active = state.walk?.status === "active";
  const paused = state.walk?.status === "paused";
  $("#walkStatusDot").classList.toggle("active", active);
  $("#walkStatus").textContent = active ? "Walk active" : paused ? "Walk paused" : state.walk?.status === "ended" ? "Walk ended" : "Ready";
  $("#trackCount").textContent = `${state.walk?.track_points?.length || 0} point${(state.walk?.track_points?.length || 0) === 1 ? "" : "s"}`;
  const pendingOperations = state.operations.filter(operation => !["applied", "duplicate_same_payload"].includes(operation.state)).length;
  const pendingMedia = state.observations.filter(observation => (observation.media || []).length && observation.sync_state !== "synced").length;
  const pending = pendingOperations + pendingMedia;
  $("#pendingCount").textContent = pending ? `${pending} pending` : state.serverSyncEnabled ? "Synced" : `${state.observations.length} local`;
  $("#observationCount").textContent = String(state.observations.length);
}

function renderAll() {
  renderPlanMeta();
  renderCaptureControls();
  renderGps();
  renderStatus();
  renderPins();
  renderUnplaced();
  renderPlacementHint();
  renderPlanAuthority();
  renderReportPanel();
  updateSyncNotice();
}

function wireEvents() {
  $("#activateProject").addEventListener("click", activateProject);
  for (const button of $$("[data-view-mode]")) {
    button.addEventListener("click", () => applyViewMode(button.dataset.viewMode));
  }
  $("#projectSearch").addEventListener("input", renderProjects);
  $("#refreshProjects").addEventListener("click", loadProjects);
  $("#openProjects").addEventListener("click", showProjectScreen);
  $("#jobChip").addEventListener("click", showProjectScreen);
  $("#choosePlan").addEventListener("click", openPlanDialog);
  $("#placeholderPlanButton").addEventListener("click", openPlanDialog);
  $("#zoomOut").addEventListener("click", () => changeMapZoom(-1));
  $("#zoomIn").addEventListener("click", () => changeMapZoom(1));
  $("#fitMap").addEventListener("click", resetMapView);
  $("#approvePlan").addEventListener("click", prepareOrApproveSelectedPlan);
  $("#startWalk").addEventListener("click", startWalk);
  $("#endWalk").addEventListener("click", endWalk);
  $("#photoAction").addEventListener("click", () => openCaptureInput("photo"));
  $("#videoAction").addEventListener("click", () => openCaptureInput("video"));
  $("#talkAction").addEventListener("click", () => { state.mediaAttachTargetId = null; toggleTalk(); });
  $("#findingAction").addEventListener("click", () => createObservation("finding"));
  $("#photoInput").addEventListener("change", () => handleFileInput($("#photoInput"), "photo"));
  $("#videoInput").addEventListener("change", () => handleFileInput($("#videoInput"), "video"));
  $("#audioInput").addEventListener("change", () => handleFileInput($("#audioInput"), "audio"));
  $("#attachEvidenceActions").addEventListener("click", event => {
    const button = event.target.closest("[data-attach-kind]");
    if (!button || !state.selectedObservation) return;
    openCaptureInput(button.dataset.attachKind, state.selectedObservation.id);
  });
  $("#observationForm").addEventListener("submit", saveObservation);
  $("#placeObservation").addEventListener("click", enterPlacementMode);
  $("#refreshAuthority").addEventListener("click", () => refreshObservationAuthority());
  $("#queueAiDraft").addEventListener("click", queueAIDraft);
  $("#acceptAiDraft").addEventListener("click", () => verifyAIDraft("accepted"));
  $("#correctAiDraft").addEventListener("click", () => verifyAIDraft("corrected"));
  $("#rejectAiDraft").addEventListener("click", () => verifyAIDraft("rejected"));
  $("#linkWorkOrder").addEventListener("click", linkWorkOrder);
  $("#linkRepairEvidence").addEventListener("click", linkRepairEvidence);
  $("#lifecycleActions").addEventListener("click", event => {
    const button = event.target.closest("[data-lifecycle-event]");
    if (button) appendLifecycleEvent(button.dataset.lifecycleEvent);
  });
  $("#reportType").addEventListener("change", renderReportPanel);
  $("#publishReport").addEventListener("click", publishReport);
  $("#newReport").addEventListener("click", startNewReport);
  $("#reportWalkChoice").addEventListener("change", async event => {
    state.selectedReportWalk = event.target.value;
    const saved = await dbGet("settings", `site-report:${state.project.project_id}:${state.selectedReportWalk}`);
    state.currentReport = saved?.value || null;
    await refreshReportAuthority();
  });
  const planSurface = $("#planSurface");
  planSurface.addEventListener("click", onPlanClick);
  planSurface.addEventListener("pointerdown", mapPointerDown);
  planSurface.addEventListener("pointermove", mapPointerMove);
  planSurface.addEventListener("pointerup", mapPointerEnd);
  planSurface.addEventListener("pointercancel", mapPointerEnd);
  planSurface.addEventListener("wheel", mapWheel, { passive: false });
  planSurface.addEventListener("keydown", mapKeyDown);
  $("#planImage").addEventListener("load", layoutPlanContent);
  $("#planImage").addEventListener("error", () => {
    $("#planContent").hidden = true;
    showToast("This project plan preview could not be displayed", true);
  });
  $("#observationStack").addEventListener("click", () => {
    renderObservationList();
    renderReportPanel();
    showDialog($("#listDialog"));
    refreshReportAuthority();
  });
  $("#centerMap").addEventListener("click", () => {
    const placed = state.observations.filter(item => item.site_position);
    const observation = state.selectedObservation?.site_position ? state.selectedObservation : placed.at(-1);
    if (!observation) {
      if (state.mapView.scale > 1.01) {
        resetMapView();
        showToast("Map returned to fit");
      } else {
        showToast("No placed observation yet");
      }
      return;
    }
    focusObservationOnMap(observation);
    state.placementTarget = observation.id;
    renderAll();
    setTimeout(() => { state.placementTarget = null; renderAll(); }, 2200);
  });
  globalThis.addEventListener("online", async () => {
    updateNetworkBadge();
    showToast("Connection restored · checking Roof Survey Portal sync");
    await refreshServerBootstrap();
  });
  globalThis.addEventListener("offline", () => { updateNetworkBadge(); showToast("Offline · field drafts continue on this device"); });
  globalThis.addEventListener("resize", () => {
    if (state.plan) requestAnimationFrame(layoutPlanContent);
  });
  globalThis.addEventListener("pagehide", () => { stopGeolocation(); pauseWalk("page_hidden").catch(() => {}); });
  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "hidden") { stopGeolocation(); pauseWalk("screen_suspended").catch(() => {}); }
    if (document.visibilityState === "visible" && state.walk?.status === "active") acquireWakeLock();
    if (document.visibilityState === "visible" && navigator.onLine && state.project) refreshServerBootstrap();
  });
}

async function boot() {
  applyViewMode();
  wireEvents();
  updateNetworkBadge();
  registerServiceWorker();
  // Listing projects does not need encrypted evidence storage. Opening a
  // project still waits for initialization before reading or writing records.
  state.storageInitialization = (async () => {
    try {
      await initializePersistentStorage();
      if (state.signInRedirecting) return;
      await ensureDeviceInstallationId();
      if (!persistentStorageReady() && state.vaultLockedReason) {
        showToast("Encrypted browser storage is unavailable; field capture remains locked", true);
      }
    } catch (error) {
      state.storageInitializationError = error.message || "Encrypted browser storage could not open";
      state.vaultLockedReason = state.storageInitializationError;
      showToast(`${state.storageInitializationError}. Reload to try again.`, true);
    } finally {
      updateSyncNotice();
    }
  })();
  await loadProjects();
  setInterval(() => {
    if (document.visibilityState === "visible" && navigator.onLine && state.project && state.serverSyncEnabled) {
      prepareAndSyncProject().catch(() => {});
    }
  }, 15000);
}

boot().catch(error => {
  showToast(`Site Intelligence could not start: ${error.message}`, true);
  setLoading(false);
});
