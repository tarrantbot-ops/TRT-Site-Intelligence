"use strict";

const byId = id => document.getElementById(id);
const portalState = { projects: [], selectedId: null, plansRequest: 0, toastTimer: null };
const escapeText = value => String(value ?? "").replace(/[&<>"']/g, character => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#039;" }[character]));
const buildingIcon = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M3 10 12 3l9 7v10H3ZM9 20v-7h6v7"/></svg>';

function safeNext() {
  const requested = new URLSearchParams(location.search).get("next") || "/";
  try {
    const target = new URL(requested, location.origin);
    if (target.origin === location.origin && !target.pathname.startsWith("/login")) return `${target.pathname}${target.search}${target.hash}`;
  } catch (_) { /* malformed destinations return home */ }
  return "/";
}

async function request(path, options = {}) {
  const response = await fetch(path, { credentials: "same-origin", ...options });
  const body = await response.json().catch(() => ({}));
  if (!response.ok) {
    let message = body.error?.message || body.detail || `Request failed (${response.status})`;
    if (Array.isArray(message)) message = message.map(item => item.msg || "Check the supplied fields").join(". ");
    const error = new Error(typeof message === "string" ? message : "The request could not be completed");
    error.status = response.status;
    throw error;
  }
  return body;
}

function post(path, body) { return request(path, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) }); }
function showError(id, message) { const element = byId(id); element.textContent = message || ""; element.hidden = !message; }
function notify(message) { clearTimeout(portalState.toastTimer); byId("toast").textContent = message; byId("toast").hidden = false; portalState.toastTimer = setTimeout(() => { byId("toast").hidden = true; }, 5000); }
function signInRedirect() { location.replace(`/login/?next=${encodeURIComponent(location.pathname + location.search)}`); }

async function loginBoot() {
  try { const identity = await request("/api/auth/me"); if (identity.authenticated) { location.replace(safeNext()); return; } } catch (_) { /* the sign-in form remains available */ }
  byId("loginForm").addEventListener("submit", async event => {
    event.preventDefault();
    const button = byId("signIn");
    const form = new FormData(event.currentTarget);
    showError("loginError", "");
    button.disabled = true; button.textContent = "Signing in…";
    try {
      const identity = await post("/api/auth/login", { username: String(form.get("username") || "").trim(), password: String(form.get("password") || "") });
      if (!identity.authenticated) throw new Error("Sign-in was not completed. Please try again.");
      location.replace(safeNext());
    } catch (error) {
      showError("loginError", error.message);
      button.disabled = false; button.textContent = "Sign in →";
    }
  });
}

function filteredProjects() {
  const query = byId("projectSearch").value.trim().toLowerCase();
  return portalState.projects.filter(project => !query || [project.project_name, project.name, project.address, project.project_id].some(value => String(value || "").toLowerCase().includes(query)));
}

function renderProjects() {
  const projects = filteredProjects();
  byId("projectCount").textContent = String(portalState.projects.length);
  if (!projects.length) {
    byId("projectList").innerHTML = portalState.projects.length
      ? '<div class="empty-state"><h3>No matching projects</h3><p>Try a different name or address.</p></div>'
      : '<div class="empty-state"><h3>Your first survey starts here</h3><p>Create a project and add its roof or site plan.</p><button class="button primary" id="emptyCreate" type="button">Create a project</button></div>';
    byId("emptyCreate")?.addEventListener("click", openNewProject);
    return;
  }
  byId("projectList").innerHTML = projects.map(project => `<button class="project-card${project.project_id === portalState.selectedId ? " selected" : ""}" type="button" data-project="${escapeText(project.project_id)}" aria-pressed="${project.project_id === portalState.selectedId}"><span class="project-card-icon">${buildingIcon}</span><span class="project-card-copy"><b>${escapeText(project.project_name || project.name || project.project_id)}</b><small>${escapeText(project.address || "Roof survey project")}</small></span><span class="project-chevron" aria-hidden="true">›</span></button>`).join("");
  byId("projectList").querySelectorAll("[data-project]").forEach(button => button.addEventListener("click", () => selectProject(button.dataset.project)));
}

async function loadProjects({ select = null } = {}) {
  showError("pageError", "");
  byId("refreshProjects").disabled = true;
  try {
    const data = await request("/api/projects");
    portalState.projects = (Array.isArray(data) ? data : data.projects || []).sort((a, b) => String(a.project_name || a.name || a.project_id).localeCompare(String(b.project_name || b.name || b.project_id)));
    renderProjects();
    const desired = select || portalState.selectedId || new URLSearchParams(location.search).get("project_id");
    if (desired && portalState.projects.some(project => project.project_id === desired)) await selectProject(desired);
    else if (!portalState.selectedId && portalState.projects.length === 1) await selectProject(portalState.projects[0].project_id);
  } catch (error) {
    if (error.status === 401) { signInRedirect(); return; }
    showError("pageError", error.message);
    byId("projectList").innerHTML = '<div class="empty-state"><h3>Projects could not load</h3><p>Use Refresh to try again.</p></div>';
  } finally { byId("refreshProjects").disabled = false; }
}

async function selectProject(projectId) {
  const project = portalState.projects.find(item => item.project_id === projectId);
  if (!project) return;
  portalState.selectedId = projectId;
  const sequence = ++portalState.plansRequest;
  renderProjects();
  history.replaceState(null, "", `/?project_id=${encodeURIComponent(projectId)}`);
  const fieldUrl = `/app/site_intelligence/?project_id=${encodeURIComponent(projectId)}`;
  byId("projectDetail").innerHTML = `<div class="detail-heading"><p class="eyebrow">SELECTED PROJECT</p><h2>${escapeText(project.project_name || project.name || projectId)}</h2><p class="muted">${escapeText(project.address || "Add a plan to prepare this site's survey.")}</p><a class="button primary" href="${fieldUrl}">Open field workspace <span aria-hidden="true">↗</span></a></div><div class="plans-area"><h3>Roof &amp; site plans</h3><div id="planList" class="plan-list" aria-live="polite"><p class="plan-empty">Loading plans…</p></div><details id="uploadDetails"><summary class="upload-summary">＋ Add a plan</summary><form id="uploadForm"><label class="field">Plan file<input type="file" name="file" accept="application/pdf,image/png,image/jpeg,image/webp" required><span class="field-help">PDF, PNG, JPG, or WebP</span></label><label class="field">Plan name <span class="optional">Optional</span><input name="label" maxlength="160" placeholder="e.g. Main building roof plan"></label><div class="field-pair"><label class="field">Drawing type<select name="role"><option value="roof_plan">Roof plan</option><option value="site_plan">Site plan</option></select></label><label class="field">PDF page<input name="page" type="number" value="1" min="1" step="1" required></label></div><p class="upload-note">Choose the page showing the roof or site. Review and approve its placement in the field workspace before starting a walk.</p><div id="uploadError" class="notice error" role="alert" hidden></div><div id="uploadProgress" class="upload-progress" hidden><span>Uploading plan…</span><progress aria-label="Plan upload progress"></progress></div><button id="uploadPlan" class="button secondary full-width" type="submit">Upload plan</button></form></details></div>`;
  byId("uploadForm").addEventListener("submit", event => uploadPlan(event, projectId));
  try {
    const data = await request(`/api/projects/${encodeURIComponent(projectId)}/plans`);
    if (portalState.plansRequest !== sequence) return;
    renderPlans(data.plans || []);
  } catch (error) {
    if (portalState.plansRequest !== sequence) return;
    if (error.status === 401) { signInRedirect(); return; }
    byId("planList").innerHTML = `<p class="plan-empty">${escapeText(error.message)}</p>`;
  }
}

function renderPlans(plans) {
  if (!plans.length) {
    byId("planList").innerHTML = '<p class="plan-empty">No plans added yet. Upload a roof or site plan to get started.</p>';
    byId("uploadDetails").open = true;
    return;
  }
  byId("planList").innerHTML = plans.map(plan => {
    const name = plan.label || plan.display_name || plan.original_name || plan.name || plan.relative_path || "Project plan";
    const extension = String(plan.name || plan.original_name || plan.relative_path || "").split(".").pop().toUpperCase();
    const role = plan.role === "site_plan" ? "Site plan" : plan.role === "roof_plan" ? "Roof plan" : "Project plan";
    const page = Number(plan.page || plan.source_page || 1);
    return `<div class="plan-row"><span class="plan-file-icon">${escapeText(["PDF", "PNG", "JPG", "JPEG", "WEBP"].includes(extension) ? extension : "PLAN")}</span><div><b>${escapeText(name)}</b><small>${escapeText(role)} · Page ${escapeText(page)}</small></div></div>`;
  }).join("");
}

async function uploadPlan(event, projectId) {
  event.preventDefault();
  const form = event.currentTarget;
  const file = form.elements.file.files[0];
  if (!file) return;
  const button = byId("uploadPlan");
  const progress = byId("uploadProgress");
  showError("uploadError", "");
  button.disabled = true; button.textContent = "Uploading…"; progress.hidden = false;
  try {
    await request(`/api/projects/${encodeURIComponent(projectId)}/plans`, { method: "POST", body: new FormData(form) });
    notify("Plan uploaded. Open the field workspace to review it.");
    if (portalState.selectedId === projectId) await selectProject(projectId);
  } catch (error) {
    if (error.status === 401) { signInRedirect(); return; }
    if (portalState.selectedId === projectId) showError("uploadError", error.message);
  } finally { if (button.isConnected) { button.disabled = false; button.textContent = "Upload plan"; progress.hidden = true; } }
}

function openNewProject() { byId("projectForm").reset(); showError("projectFormError", ""); byId("projectDialog").showModal(); }

async function homeBoot() {
  try {
    const identity = await request("/api/auth/me");
    if (!identity.authenticated) { signInRedirect(); return; }
    byId("accountName").textContent = identity.user || "Signed in";
    byId("accountName").title = identity.user || "Signed in";
  } catch (error) {
    if (error.status === 401) { signInRedirect(); return; }
    showError("pageError", `Sign-in could not be checked. ${error.message}`); return;
  }
  byId("logout").addEventListener("click", async () => {
    byId("logout").disabled = true;
    try { await post("/api/auth/logout", {}); sessionStorage.removeItem("tarrant-roof-survey-active-principal"); location.replace("/login/"); }
    catch (error) { showError("pageError", error.message); byId("logout").disabled = false; }
  });
  byId("newProject").addEventListener("click", openNewProject);
  byId("closeProjectDialog").addEventListener("click", () => byId("projectDialog").close());
  byId("cancelProject").addEventListener("click", () => byId("projectDialog").close());
  byId("projectSearch").addEventListener("input", renderProjects);
  byId("refreshProjects").addEventListener("click", () => loadProjects());
  byId("projectForm").addEventListener("submit", async event => {
    event.preventDefault();
    const form = new FormData(event.currentTarget);
    const button = byId("createProject");
    showError("projectFormError", ""); button.disabled = true; button.textContent = "Creating…";
    try {
      const result = await post("/api/projects", { name: String(form.get("name") || "").trim(), address: String(form.get("address") || "").trim() });
      if (!result.project?.project_id) throw new Error("The project was not returned. Refresh the list before trying again.");
      byId("projectDialog").close();
      await loadProjects({ select: result.project.project_id });
      notify("Project created. Add its roof or site plan.");
    } catch (error) { showError("projectFormError", error.message); }
    finally { button.disabled = false; button.textContent = "Create project"; }
  });
  await loadProjects();
}

(document.body.dataset.page === "login" ? loginBoot() : homeBoot()).catch(error => {
  showError(document.body.dataset.page === "login" ? "loginError" : "pageError", error.message);
});
