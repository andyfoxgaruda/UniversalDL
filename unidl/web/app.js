"use strict";

const by = id => document.getElementById(id);
const node = (tag, value, cls) => {
  const el = document.createElement(tag);
  if (value != null) el.textContent = value;
  if (cls) el.className = cls;
  return el;
};

const pages = {
  dashboard: ["Dashboard", "Discover, download, and save videos to your media library."],
  queue: ["Download queue", "Track discovery, progress, and pending downloads."],
  history: ["Download history", "Find completed downloads and review past jobs."],
  settings: ["Settings", "Set download defaults and manage server resources."],
  diagnostics: ["Diagnostics", "Check storage, workers, and extraction engines."],
};
const outcomes = new Set(["completed", "failed", "cancelled", "analyzed"]);
const engineNames = {direct: "Direct detection", static: "Static discovery", "yt-dlp": "yt-dlp", streamlink: "Streamlink", browser: "Chromium"};
let csrf = "", live = null, openJob = null, lastDiagnostics = null, lastEvents = [], noticeTimer;
let queuePage = 0, historyPage = 0, settingsReady = false, refreshTimer = null;
const selected = new Set();

function status(value) {
  return String(value || "").replaceAll("_", " ").replace(/^./, char => char.toUpperCase());
}
function date(value) {
  return value ? new Date(value * 1000).toLocaleString([], {dateStyle: "medium", timeStyle: "short"}) : "";
}
function bytes(value) {
  if (!Number.isFinite(value)) return "";
  const units = ["B", "KiB", "MiB", "GiB", "TiB"];
  const index = value > 0 ? Math.min(units.length - 1, Math.floor(Math.log(value) / Math.log(1024))) : 0;
  return (value / 1024 ** index).toLocaleString(undefined, {maximumFractionDigits: index ? 1 : 0}) + " " + units[index];
}
function duration(value) {
  if (!Number.isFinite(value)) return "";
  return value >= 60 ? Math.floor(value / 60) + "m " + Math.floor(value % 60) + "s" : Math.round(value) + "s";
}
function button(label, handler, cls = "quiet") {
  const el = node("button", label, cls);
  el.type = "button";
  el.addEventListener("click", () => Promise.resolve().then(handler).catch(error => notify(error.message, true)));
  return el;
}
function notify(text, error = false) {
  clearTimeout(noticeTimer);
  by("notice").textContent = text;
  by("notice").classList.toggle("error", error);
  by("notice").hidden = !text;
  if (by("job-dialog").open && error) by("dialog-meta").textContent = text;
  noticeTimer = setTimeout(() => { by("notice").hidden = true; }, error ? 18000 : 6500);
}
async function api(path, {method = "GET", data} = {}) {
  const headers = {};
  if (data !== undefined) headers["Content-Type"] = "application/json";
  if (csrf) headers["X-CSRF-Token"] = csrf;
  if (path === "/api/login" || path === "/api/setup") headers["X-UDL-Client"] = "web";
  const response = await fetch(path, {method, headers, body: data === undefined ? undefined : JSON.stringify(data)});
  if (response.status === 401 && path !== "/api/login") showLogin();
  if (!response.ok) {
    const info = await response.json().catch(() => ({}));
    const message = Array.isArray(info.detail) ? info.detail.map(entry => entry.msg).join(". ") : info.detail;
    throw new Error(message || "Request returned HTTP " + response.status);
  }
  return response.status === 204 ? null : response.json();
}
function showLogin() {
  csrf = "";
  if (live) live.close();
  live = null;
  if (by("job-dialog").open) by("job-dialog").close();
  by("workspace").hidden = true;
  by("setup").hidden = true;
  by("sign-in").hidden = false;
}
function empty(parent, headline, text) {
  const message = node("div", null, "empty");
  message.append(node("strong", headline), node("span", text));
  parent.replaceChildren(message);
}
function page() {
  const raw = location.hash.slice(1);
  return Object.hasOwn(pages, raw) ? raw : "dashboard";
}
function renderPage() {
  const view = page();
  document.querySelectorAll(".view").forEach(el => { el.hidden = el.id !== view; });
  document.querySelectorAll("[data-page]").forEach(el => {
    if (el.dataset.page === view) el.setAttribute("aria-current", "page");
    else el.removeAttribute("aria-current");
  });
  [by("page-title").textContent, by("page-intro").textContent] = pages[view];
  refresh().catch(error => notify(error.message, true));
}
function jobsInto(parent, items, type) {
  parent.replaceChildren();
  if (!items.length) {
    const text = {activity: ["No active downloads", "New jobs appear here."], recent: ["No saved videos yet", "Completed downloads appear here."],
      queue: ["Queue is empty", "Add a URL from the dashboard."], history: ["No matching jobs", "Search by title or website, or change the filter."]}[type];
    empty(parent, ...text);
    return;
  }
  for (const job of items) {
    const row = node("article", null, "job");
    if (type === "queue") {
      const check = node("input");
      check.type = "checkbox";
      check.checked = selected.has(job.id);
      check.setAttribute("aria-label", "Select " + (job.title || job.source));
      check.addEventListener("change", () => check.checked ? selected.add(job.id) : selected.delete(job.id));
      row.append(check);
    } else if (job.final_path) {
      const thumbnail = node("img");
      thumbnail.src = "/api/jobs/" + job.id + "/thumbnail";
      thumbnail.alt = "";
      thumbnail.loading = "lazy";
      thumbnail.addEventListener("error", () => { thumbnail.replaceWith(node("span", "▤", "status")); });
      row.append(thumbnail);
    } else {
      row.append(node("span", "▤", "status"));
    }
    const body = node("div");
    const title = node("h3");
    title.append(button(job.title || job.source, () => showDetails(job.id)));
    body.append(title);
    const line = [job.source, job.engine && engineNames[job.engine], bytes(job.size), job.speed && bytes(job.speed) + "/s",
      job.eta > 0 && duration(job.eta) + " left", job.attempt > 1 && "Attempt " + job.attempt].filter(Boolean);
    body.append(node("small", line.join(" · ")));
    if (type === "history" && job.final_path) body.append(node("small", job.final_path + " · " + date(job.updated)));
    if (job.error) body.append(node("small", job.error, "error"));
    if (job.state === "downloading") {
      const progress = node("progress");
      progress.max = 1;
      if (job.progress != null) progress.value = job.progress;
      progress.setAttribute("aria-label", "Download progress");
      body.append(progress);
    }
    row.append(body, node("span", status(job.state), "status " + job.state));
    parent.append(row);
  }
}
async function readStorage() {
  const storage = await api("/api/storage");
  by("storage-dot").className = "dot " + (storage.available && !storage.below_threshold ? "ok" : "bad");
  by("storage-path").textContent = storage.available ? "/downloads" : "Volume unavailable";
  by("storage-meter").value = storage.available && storage.total ? 100 * storage.used / storage.total : 0;
  by("storage-summary").textContent = storage.available
    ? bytes(storage.free) + " free of " + bytes(storage.total) + (storage.below_threshold ? " · Low space" : "") : storage.error;
  const value = by("folder").value;
  by("folder").replaceChildren(new Option("Default folder", ""), new Option("Downloads root", "."));
  for (const folder of storage.folders || []) by("folder").add(new Option(folder, folder));
  by("folder").value = Array.from(by("folder").options).some(option => option.value === value) ? value : "";
}
function pageControls(view, current, more) {
  by(view + "-prev").disabled = current === 0;
  by(view + "-next").disabled = !more;
  by(view + "-page").textContent = "Page " + (current + 1);
}
async function refresh() {
  if (!csrf) return;
  const active = page();
  if (active === "dashboard" || active === "queue") {
    const payload = await api("/api/jobs?page=" + (active === "queue" ? queuePage : 0));
    const pending = payload.jobs.filter(job => !outcomes.has(job.state));
    by("queue-count").textContent = pending.length || "";
    if (active === "queue") {
      jobsInto(by("queue-jobs"), payload.jobs, "queue");
      pageControls("queue", queuePage, payload.more);
    } else {
      jobsInto(by("activity"), pending.slice(0, 6), "activity");
      jobsInto(by("recent"), payload.jobs.filter(job => job.state === "completed").slice(0, 6), "recent");
    }
  } else if (active === "history") {
    const args = new URLSearchParams(new FormData(by("history-filter")));
    args.set("page", historyPage);
    const payload = await api("/api/history?" + args);
    jobsInto(by("history-jobs"), payload.jobs, "history");
    pageControls("history", historyPage, payload.more);
  } else if (active === "settings" && !settingsReady) {
    await settings();
  } else if (active === "diagnostics") {
    await diagnostics();
  }
  if (openJob && by("job-dialog").open) await showDetails(openJob, true);
}
function link(label, href, cls = "secondary button") {
  const el = node("a", label, cls);
  el.href = href;
  return el;
}
async function action(job, name, extra = {}) {
  await api("/api/jobs/" + job + "/action", {method: "POST", data: {action: name, ...extra}});
  if (name === "delete" && by("job-dialog").open) by("job-dialog").close();
  await refresh();
}
function renderLog(target, rows) {
  target.replaceChildren();
  if (!rows.length) {
    empty(target, "No log entries", "Messages appear as the worker processes the job.");
    return;
  }
  for (const row of rows) {
    const line = node("div", null, "log-row");
    line.append(node("small", status(row.stage)), node("span", row.message));
    target.append(line);
  }
}
async function showDetails(id, silent = false) {
  const base = "/api/jobs/" + id;
  const [job, choices, events] = await Promise.all([api(base), api(base + "/candidates"), api(base + "/events")]);
  openJob = id;
  lastEvents = events.events;
  by("dialog-title").textContent = job.title || job.source;
  by("dialog-meta").textContent = status(job.state) + " · " + date(job.created);
  const summary = by("job-summary");
  summary.replaceChildren();
  const source = link("Original webpage", job.url, "");
  source.target = "_blank";
  source.rel = "noopener noreferrer";
  summary.append(source);
  if (job.final_path) summary.append(node("p", job.final_path));
  const meta = job.metadata;
  if (meta.height) summary.append(node("p", [meta.width + " × " + meta.height, meta.codec, duration(meta.duration), bytes(job.size)].filter(Boolean).join(" · ")));
  if (job.error) summary.append(node("p", job.error, "error"));
  const ops = by("job-operations");
  ops.replaceChildren();
  if (!outcomes.has(job.state)) {
    if (job.state === "paused") ops.append(button("Resume", () => action(id, "resume")));
    else ops.append(button("Pause", () => action(id, "pause")));
    ops.append(button("Cancel", () => action(id, "cancel")));
    ops.append(button("Raise priority", () => action(id, "priority", {priority: Math.min(100, job.priority + 10)})));
    ops.append(button("Lower priority", () => action(id, "priority", {priority: Math.max(-100, job.priority - 10)})));
  }
  if (["failed", "cancelled", "analyzed"].includes(job.state)) ops.append(button("Retry", () => action(id, "retry")));
  if (job.final_path) {
    ops.append(link("Save a copy", base + "/file?download=true"));
    ops.append(button("Delete file", () => {
      if (confirm("Permanently delete this video from media storage?")) return action(id, "delete_file", {confirm: true});
    }, "quiet danger"));
  }
  if (outcomes.has(job.state) || job.state === "paused") ops.append(button("Remove entry", () => action(id, "delete")));
  const preview = by("job-preview");
  if (job.final_path && !preview.querySelector("video[data-job='" + id + "']")) {
    const video = node("video");
    video.src = base + "/file";
    video.dataset.job = id;
    video.controls = true;
    video.preload = "none";
    preview.replaceChildren(video);
  } else if (!job.final_path) preview.replaceChildren();
  const list = by("candidate-list");
  list.replaceChildren();
  if (!choices.candidates.length) empty(list, "No candidates yet", "Available media sources appear after validation.");
  for (const item of choices.candidates) {
    const card = node("div", null, "job");
    const content = node("div");
    content.append(node("h3", item.title || item.host), node("small",
      [item.kind && item.kind.toUpperCase(), item.height && (item.width ? item.width + " × " + item.height : item.height + "p"),
        item.bitrate && Math.round(item.bitrate) + " kbps", bytes(item.size), duration(item.duration),
        item.audio === true || item.separate_audio ? "Audio available" : item.audio === false ? "Video only" : "Audio unverified",
        engineNames[item.engine], Math.round(item.confidence * 100) + "% confidence", item.reason].filter(Boolean).join(" · ")));
    card.append(node("span", status(item.status), "status " + item.status), content);
    if (item.status === "validated" && outcomes.has(job.state)) card.append(button("Download", () => action(id, "select", {candidate: item.id}), "secondary"));
    list.append(card);
  }
  renderLog(by("job-log"), lastEvents);
  if (!silent && !by("job-dialog").open) by("job-dialog").showModal();
}
async function diagnostics() {
  const data = await api("/api/diagnostics");
  lastDiagnostics = data;
  const statusEl = by("worker-health");
  statusEl.replaceChildren(node("i", null, "dot " + (data.worker_alive ? "ok" : "bad")),
                            document.createTextNode(data.worker_alive ? "Worker online" : "Worker unavailable"));
  if (page() !== "diagnostics") return;
  const cards = [["Database", data.database === "ok" ? "Healthy · SQLite WAL" : data.database],
    ["Download volume", data.storage.available ? bytes(data.storage.free) + " available" : data.storage.error],
    ["Workers", data.worker_alive ? data.worker.active + " active · " + data.worker.browser + " browser scans" : "Heartbeat missing"],
    ["Chromium", data.browser ? "Last successful launch " + date(data.browser.time) : "Run a Chromium analysis to verify launch"],
    ...Object.entries(data.versions)];
  by("checks").replaceChildren(...cards.map(([title, value]) => {
    const el = node("section", null, "panel");
    el.append(node("h2", title), node("p", value));
    return el;
  }));
  renderLog(by("diagnostic-events"), data.errors);
}

const settingGroups = {
  "Download defaults": [["quality", "Quality cap (p, 0 is best)", "number", 0, 4320], ["container", "Output container", ["source", "mp4", "mkv"]],
    ["folder", "Download subfolder", "text"], ["template", "Filename template", "text"], ["live_seconds", "Live recording limit (seconds)", "number", 5, 86400],
    ["min_free_mib", "Minimum free space (MiB)", "number", 0, 1048576], ["thumbnails", "Show thumbnails in UniversalDL", "checkbox"]],
  "Workers and timeouts": [["workers", "Download workers", "number", 1, 8], ["browser_sessions", "Browser sessions", "number", 1, 4],
    ["browser_timeout", "Browser timeout (seconds)", "number", 3, 120], ["engine_timeout", "Extractor timeout (seconds)", "number", 5, 120],
    ["download_timeout", "Download timeout (seconds)", "number", 15, 86400], ["job_timeout", "Job timeout (seconds)", "number", 20, 172800],
    ["retries", "Automatic retries", "number", 0, 5], ["mode", "Resource mode", ["low", "normal"]]],
  "Extraction and logging": [["engines", "Enabled engines, in priority order", "text"], ["log_level", "Log verbosity", ["info", "debug"]],
    ["notifications", "Send configured Telegram notifications", "checkbox"]]
};
async function settings() {
  const values = await api("/api/settings");
  if (settingsReady) return;
  const parent = by("settings-fields");
  parent.replaceChildren();
  for (const [title, fields] of Object.entries(settingGroups)) {
    const group = node("fieldset");
    group.append(node("legend", title));
    for (const [key, label, type, min, max] of fields) {
      const wrapper = node("label", label, type === "checkbox" ? "check" : "");
      const input = node(Array.isArray(type) ? "select" : "input");
      input.name = key;
      if (Array.isArray(type)) type.forEach(value => input.add(new Option(status(value), value)));
      else input.type = type;
      if (type === "number") { input.min = min; input.max = max; input.required = true; }
      if (type === "checkbox") input.checked = values[key];
      else input.value = key === "engines" ? values[key].join(", ") : values[key];
      wrapper.append(input);
      group.append(wrapper);
    }
    parent.append(group);
  }
  settingsReady = true;
  await loadExtensionTokens();
}

async function loadExtensionTokens() {
  const {tokens} = await api("/api/extension/tokens");
  by("extension-token-list").replaceChildren(...tokens.map(token => {
    const row = node("div", null, "spread");
    row.append(node("span", token.name), button("Revoke", async () => {
      await api("/api/extension/tokens/" + token.id, {method: "DELETE"});
      by("new-token-label").hidden = true;
      by("new-extension-token").value = "";
      await loadExtensionTokens();
    }));
    return row;
  }));
}

by("extension-token-form").onsubmit = async event => {
  event.preventDefault();
  const name = new FormData(event.currentTarget).get("name");
  try {
    const {token} = await api("/api/extension/tokens", {method: "POST", data: {name}});
    by("new-token-label").hidden = false;
    by("new-extension-token").value = token;
    by("new-extension-token").select();
    await loadExtensionTokens();
  } catch (error) { notify(error.message, true); }
};
async function enable(data) {
  csrf = data.csrf;
  by("sign-in").hidden = true;
  by("setup").hidden = true;
  by("workspace").hidden = false;
  const shared = sessionStorage.getItem("udl-shared");
  if (shared) {
    by("urls").value = shared;
    sessionStorage.removeItem("udl-shared");
  }
  const defaults = await api("/api/settings");
  by("engine").replaceChildren(new Option("Automatic fallbacks", "auto"),
    ...defaults.engines.map(key => new Option(engineNames[key], key)));
  if (live) live.close();
  live = new EventSource("/api/stream");
  live.addEventListener("change", () => {
    clearTimeout(refreshTimer);
    refreshTimer = setTimeout(() => refresh().catch(() => {}), 150);
  });
  renderPage();
  await Promise.all([readStorage(), diagnostics()]);
}

if (location.pathname === "/share") {
  const params = new URLSearchParams(location.search);
  const text = [params.get("url"), params.get("text")].filter(Boolean).join(" ");
  const match = text.match(/https?:\/\/[^\s<>"]+/i);
  if (match) sessionStorage.setItem("udl-shared", match[0]);
  history.replaceState(null, "", "/#dashboard");
}
function theme() {
  const light = localStorage.getItem("udl-theme") === "light";
  document.documentElement.classList.toggle("light", light);
  by("theme").textContent = light ? "Dark mode" : "Light mode";
}
theme();
by("theme").onclick = () => {
  localStorage.setItem("udl-theme", document.documentElement.classList.contains("light") ? "dark" : "light");
  theme();
};
by("login-form").onsubmit = async event => {
  event.preventDefault();
  by("login-error").textContent = "";
  try {
    const data = await api("/api/login", {method: "POST", data: {password: by("password").value}});
    by("password").value = "";
    await enable(data);
  } catch (error) { by("login-error").textContent = error.message; }
};
by("setup-form").onsubmit = async event => {
  event.preventDefault();
  const form = event.currentTarget;
  by("setup-submit").disabled = true;
  try {
    const data = await api("/api/setup", {method: "POST", data: {password: form.elements.password.value}});
    form.reset();
    await enable(data);
  } catch (error) {
    by("setup-error").textContent = error.message;
  } finally {
    by("setup-submit").disabled = false;
  }
};
by("change-password-form").onsubmit = async event => {
  event.preventDefault();
  const form = event.currentTarget;
  try {
    const data = await api("/api/account/password", {method: "POST", data: Object.fromEntries(new FormData(form))});
    form.reset();
    await enable(data);
    notify("Password changed");
  } catch (error) { notify(error.message, true); }
};
by("logout").onclick = () => api("/api/logout", {method: "POST"}).then(showLogin).catch(error => notify(error.message, true));
by("batch").onclick = () => {
  const on = by("batch").getAttribute("aria-pressed") !== "true";
  by("batch").setAttribute("aria-pressed", on);
  by("urls").rows = on ? 5 : 1;
  by("urls").placeholder = on ? "Paste one URL per line" : "https://example.com/video";
};
by("paste").onclick = async () => {
  try { by("urls").value = await navigator.clipboard.readText(); }
  catch { notify("Use your device’s paste command in the URL field."); }
  by("urls").focus();
};
by("download-form").onsubmit = async event => {
  event.preventDefault();
  const controls = Object.fromEntries(new FormData(event.currentTarget));
  const data = {urls: by("urls").value.split(/\s+/).filter(Boolean), mode: event.submitter?.value === "analyze" ? "analyze" : controls.mode,
    engine: controls.engine, filename: controls.filename, deep: Boolean(controls.deep)};
  for (const key of ["quality", "live_seconds"]) if (controls[key]) data[key] = Number(controls[key]);
  if (controls.container) data.container = controls.container;
  if (controls.folder) data.folder = controls.folder === "." ? "" : controls.folder;
  const submit = event.submitter;
  if (submit) submit.disabled = true;
  try {
    const result = await api("/api/jobs", {method: "POST", data});
    by("urls").value = "";
    const created = result.jobs.filter(item => !item.duplicate).length;
    notify(created ? created + (created === 1 ? " job queued" : " jobs queued") : "This download is already in the queue or history.");
    if (data.mode !== "auto" && result.jobs.length === 1) await showDetails(result.jobs[0].id);
    await refresh();
  } catch (error) { notify(error.message, true); }
  finally { if (submit) submit.disabled = false; }
};
by("history-filter").onsubmit = event => { event.preventDefault(); historyPage = 0; renderPage(); };
for (const name of ["queue", "history"]) {
  for (const [key, step] of [["prev", -1], ["next", 1]]) {
    by(name + "-" + key).onclick = () => {
      if (name === "queue") queuePage += step;
      else historyPage += step;
      renderPage();
    };
  }
}
by("select-all").onchange = event => {
  by("queue-jobs").querySelectorAll("input[type=checkbox]").forEach(check => {
    check.checked = event.currentTarget.checked;
    check.dispatchEvent(new Event("change"));
  });
};
for (const name of ["pause", "resume", "cancel", "retry", "delete"]) {
  by("queue").querySelector(".table-tools").append(button(status(name) + " selected", async () => {
    if (!selected.size) return notify("Select one or more jobs first.");
    const result = await api("/api/bulk", {method: "POST", data: {ids: [...selected], action: name}});
    const successful = result.results.filter(row => row.ok).length;
    notify(successful + " of " + result.results.length + " jobs updated");
    selected.clear();
    by("select-all").checked = false;
    await refresh();
  }));
}
by("settings-form").onsubmit = async event => {
  event.preventDefault();
  const data = {};
  for (const input of event.currentTarget.elements) {
    if (!input.name) continue;
    data[input.name] = input.type === "checkbox" ? input.checked : input.type === "number" ? Number(input.value)
      : input.name === "engines" ? input.value.split(",").map(part => part.trim()).filter(Boolean) : input.value;
  }
  try {
    const result = await api("/api/settings", {method: "PUT", data});
    by("engine").replaceChildren(new Option("Automatic fallbacks", "auto"),
      ...result.engines.map(key => new Option(engineNames[key], key)));
    notify("Settings saved");
    await readStorage();
  } catch (error) { notify(error.message, true); }
};
by("test-form").onsubmit = async event => {
  event.preventDefault();
  try {
    const source = new FormData(event.currentTarget).get("url");
    const result = await api("/api/jobs", {method: "POST", data: {urls: [source], mode: "analyze", deep: true}});
    await showDetails(result.jobs[0].id);
  } catch (error) { notify(error.message, true); }
};
by("close-dialog").onclick = () => by("job-dialog").close();
by("job-dialog").addEventListener("close", () => { openJob = null; by("job-preview").replaceChildren(); });
by("copy-log").onclick = () => navigator.clipboard.writeText(lastEvents.map(row =>
  [date(row.time), row.stage, row.message].join(" · ")).join("\n")).catch(() => notify("Clipboard is unavailable", true));
by("copy-diagnostics").onclick = () => navigator.clipboard.writeText(JSON.stringify(lastDiagnostics, null, 2))
  .then(() => notify("Report copied")).catch(() => notify("Clipboard is unavailable", true));
window.addEventListener("hashchange", renderPage);
setInterval(() => {
  if (csrf) Promise.all([readStorage(), diagnostics()]).catch(() => {});
}, 16000);
async function openDashboard() {
  try {
    const state = await api("/api/setup");
    if (state.needed) {
      by("setup").hidden = false;
      by("setup-local-only").hidden = state.allowed;
      by("setup-password-label").hidden = !state.allowed;
      by("setup-submit").hidden = !state.allowed;
      by("setup-storage").textContent = state.storage?.available ? "Download storage is ready." : state.storage?.error || "";
      by("setup-storage-help").hidden = !state.allowed || state.storage?.available;
      return;
    }
    await enable(await api("/api/session"));
  } catch { showLogin(); }
}
openDashboard();
if ("serviceWorker" in navigator) navigator.serviceWorker.register("/sw.js").catch(() => {});
