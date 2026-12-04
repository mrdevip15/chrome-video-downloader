"use strict";

const $ = (selector) => document.querySelector(selector);
const kindInputs = {video: "#fVideo", srt: "#fSrt", resources: "#fRes", pages: "#fPages"};
const kindLabels = {video: "Video", srt: "Subtitles", resources: "Resources", pages: "Article"};
const statusLabels = {RUNNING: "Ready", STOPPED: "Offline", UNKNOWN: "Unknown", IDLE: "Idle"};
const serviceLabels = {api: "Course API", cdm: "Media device", ffmpeg: "FFmpeg", mp4decrypt: "MP4 tool", output: "Storage"};
const params = new URLSearchParams(location.search);
let rows = [], selected = new Set(), currentCourse = null, coursesLoadedFor = "";
let pickerParent = "", pickerCwd = "", view = "lectures", fileExt = "";
let running = false, busy = false, queue = {}, activeSnapshot = "", fileRequest = 0, rowRequest = 0, fileSearchTimer;
let rowNodes = new Map();
const resolvedResources = new Map();
let lastChecks = "", lastRows = "", sessionUser = "", queueMessage = false;

function element(tag, text, className) {
  const el = document.createElement(tag);
  if (text != null) el.textContent = text;
  if (className) el.className = className;
  return el;
}

async function api(path, body) {
  const response = await fetch(path, body === undefined ? {} : {
    method: "POST",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify(body),
  });
  const result = await response.json();
  if (!response.ok) throw new Error(result.error || `Request failed (${response.status})`);
  return result;
}

function message(text, error = false, target = "#message") {
  if (target === "#message") queueMessage = false;
  const output = $(target);
  output.textContent = text;
  output.hidden = !text;
  output.classList.toggle("error", error);
}

async function action(fn, target = "#message") {
  try {
    await fn();
  } catch (error) {
    message(error.message, true, target);
  }
}

function renderServices(checks) {
  const snapshot = JSON.stringify(checks);
  if (snapshot === lastChecks) return;
  lastChecks = snapshot;
  const groups = Object.entries(serviceLabels).map(([key, label]) => {
    const check = checks[key] || {};
    const labelClass = {RUNNING: "p-run", STOPPED: "p-stop", UNKNOWN: "p-unk"}[check.state] || "";
    const group = element("div", null, "service-status");
    group.append(element("dt", label), element("dd", statusLabels[check.state] || "Idle", `pill ${labelClass}`));
    if (check.detail) group.append(element("dd", check.detail, "meta service-detail"));
    return group;
  });
  $("#checks").replaceChildren(...groups);
}

function allKinds() {
  return Object.keys(kindInputs).filter((key) => $(kindInputs[key]).checked);
}

function refreshButtons() {
  const locked = busy || queue.locked;
  $("#dlBtn").disabled = locked || !selected.size || !allKinds().length;
  $("#resumeBtn").disabled = locked || !rows.length || !allKinds().length || $("#fForce").checked;
  for (const id of ["loadCourseBtn", "pickerBtn", "myCourses", "courseUrl"]) {
    $("#" + id).disabled = locked;
  }
  $("#sessionBtn").disabled = busy || Boolean(queue.running);
  $("#queueActions").hidden = !(queue.locked || queue.failed);
  $("#pauseQueue").hidden = !queue.locked || queue.paused || queue.waiting_session || queue.stopping;
  $("#resumeQueue").hidden = !queue.paused || queue.stopping;
  $("#resumeQueue").disabled = busy || Boolean(queue.active?.length) || queue.waiting_session;
  $("#stopQueue").hidden = !queue.locked || queue.stopping;
  $("#retryQueue").hidden = queue.locked || !queue.failed;
  for (const id of ["pauseQueue", "stopQueue", "retryQueue"]) $("#" + id).disabled = busy;
  $("#selection").textContent = `${selected.size} selected`;
}

function renderState(state) {
  sessionUser = state.session.user || "";
  if (sessionUser && sessionUser !== coursesLoadedFor) {
    coursesLoadedFor = sessionUser;
    action(loadMyCourses);
  }
  if (!sessionUser && coursesLoadedFor) {
    coursesLoadedFor = "";
    $("#myCourses").replaceChildren(new Option("Choose a course", ""));
  }
  $("#user").textContent = sessionUser || "Not signed in";
  $("#sessPill").textContent = state.session.ok ? "Connected" : "Offline";
  $("#sessPill").className = state.session.ok ? "pill p-run" : "pill p-stop";
  $("#base").textContent = state.session.base || "—";
  if (!$("#cookiePath").value && document.activeElement !== $("#cookiePath")) $("#cookiePath").value = state.session.cookies || "";
  $("#outPath").textContent = state.output;
  $("#outPath").title = state.output;
  if (currentCourse?.id !== state.course?.id) {
    currentCourse = state.course;
    $("#courseName").textContent = currentCourse?.title || "Downloads";
  }
  renderServices(state.checks);

  const p = state.progress;
  if (running && !p.running && queueMessage) message("");
  running = p.running;
  queue = p;
  renderQueue(p);
  const logText = state.logs.join("\n");
  if ($("#logs").textContent !== logText) $("#logs").textContent = logText;
  refreshButtons();
}

function renderQueue(p) {
  const active = p.active || [];
  let label = "Ready";
  if (p.stopping) label = "Stopping queue…";
  else if (p.waiting_session) label = "Waiting for the original Udemy session";
  else if (p.paused) label = active.length ? "Pausing active downloads…" : "Queue paused";
  else if (p.running) label = p.stalled ? "Download stalled" : "Downloading";
  else if (p.total) label = p.cancelled ? "Queue stopped" : p.failed ? "Queue finished with errors" : "Queue complete";

  const progressLabel = $("#progressLabel");
  if (progressLabel.textContent !== label) progressLabel.textContent = label;
  progressLabel.classList.toggle("s-warning", Boolean(p.stalled || p.failed));
  const counts = [
    `${p.complete || 0} downloaded`,
    `${p.failed || 0} failed`,
    `${active.length} active`,
    `${p.queued || 0} queued`,
  ];
  if (p.skipped) counts.push(`${p.skipped} skipped`);
  if (p.cancelled) counts.push(`${p.cancelled} stopped`);
  $("#progressCount").textContent = p.total ? counts.join(" · ") : "";
  $("#progressBar").max = p.total || 1;
  $("#progressBar").value = p.done || 0;
  $("#progressBar").title = `${p.done || 0} of ${p.total || 0} items processed`;
  const notice = $("#stallNotice");
  const stallText = p.last_stall ? [p.last_stall.message, p.last_stall.title].filter(Boolean).join(" · ") : "";
  if (notice.textContent !== stallText) notice.textContent = stallText;
  notice.hidden = !stallText;

  const list = $("#activeDownloads");
  list.hidden = !active.length;
  const signature = JSON.stringify(active);
  if (signature === activeSnapshot) return;
  activeSnapshot = signature;
  list.replaceChildren(...active.map((item) => {
    const row = element("li");
    const title = element("span", item.title, "active-title");
    title.title = item.title;
    const phase = item.stalled ? "Stalled" : item.phase;
    const attempt = item.attempt > 1 ? ` · attempt ${item.attempt}` : "";
    row.append(title, element("span", phase + attempt, item.stalled ? "meta active-phase s-warning" : "meta active-phase"));
    return row;
  }));
}

function downloadSettings() {
  return {
    parallel: Number($("#parallelDownloads").value),
    auto_retry: $("#autoRetry").checked,
    auto_resume: $("#autoResume").checked,
  };
}

async function queueAction(command) {
  if (busy) return;
  busy = true;
  refreshButtons();
  try {
    const result = await api("/api/queue", {action: command});
    if (!result.ok) throw new Error(result.error);
    message("");
    renderState(await api("/api/state"));
  } finally {
    busy = false;
    refreshButtons();
  }
}

function emptyRow(text, cols) {
  const row = element("tr");
  const cell = element("td", text, "empty");
  cell.colSpan = cols;
  row.append(cell);
  return row;
}

function renderRowDetails(row, refs) {
  const statuses = {
    ok: ["Downloaded", "s-ok"], fail: ["Failed", "s-fail"], working: ["Active", ""],
    queued: [queue.paused ? "Paused" : "Queued", ""], skipped: ["Skipped", ""], cancelled: ["Stopped", ""],
  };
  const [status, css] = statuses[row.status] || ["Ready", ""];
  refs.status.textContent = status;
  refs.status.className = `meta ${css}`;
  refs.status.title = row.error || "";
  const summaries = [];
  const allNames = [];
  for (const kind of allKinds()) {
    const files = row.files?.[kind] || [];
    if (files.length) {
      summaries.push(`${kindLabels[kind]} ${files.length}`);
      allNames.push(...files);
    }
  }
  refs.summary.textContent = summaries.join(" · ") || "—";
  refs.summary.title = allNames.join("\n");
  refs.resources.hidden = !row.resources?.length;
  refs.resourceTitle.textContent = `Resources (${row.resources?.length || 0})`;
  const items = resolvedResources.get(row.id) || row.resources || [];
  const signature = JSON.stringify(items);
  if (refs.resourceSignature !== signature) {
    refs.resourceSignature = signature;
    refs.resourceList.replaceChildren(...items.map((item) => element("li", item.title)));
  }
}

function renderRows() {
  const fragment = document.createDocumentFragment();
  const nextNodes = new Map();
  for (const row of rows) {
    let refs = rowNodes.get(row.id);
    if (!refs) {
      const tr = element("tr");
      const cb = element("input");
      cb.type = "checkbox";
      cb.setAttribute("aria-label", `Select ${row.title}`);
      cb.addEventListener("change", () => {
        if (cb.checked) selected.add(row.id);
        else selected.delete(row.id);
        refreshButtons();
      });
      const check = element("td");
      check.append(cb);
      const tagCell = element("td");
      tagCell.append(element("span", row.kind === "article" ? "Article" : row.drm ? "DRM" : "Video",
        row.drm ? "badge b-drm" : "badge"));
      const status = element("td");
      const files = element("td");
      const summary = element("div", null, "meta");
      const resources = element("details");
      const resourceTitle = element("summary", null, "resbtn");
      const resourceList = element("ul", null, "resmenu");
      resources.append(resourceTitle, resourceList);
      resources.addEventListener("toggle", () => {
        if (!resources.open || resolvedResources.has(row.id) ||
            !row.resources?.some((item) => !item.title || /^Resource \d+$/.test(item.title))) return;
        action(async () => {
          const info = await api(`/api/lectureinfo?id=${encodeURIComponent(row.id)}`);
          if (!info.resources?.length || rowNodes.get(row.id) !== refs) return;
          resolvedResources.set(row.id, info.resources);
          renderRowDetails(row, refs);
        });
      });
      files.append(summary, resources);
      tr.append(check, element("td", row.label, "meta mono"), element("td", row.title, "lecture-title"), tagCell, status, files);
      refs = {tr, cb, status, summary, resources, resourceTitle, resourceList};
      fragment.append(tr);
    }
    nextNodes.set(row.id, refs);
    refs.cb.checked = selected.has(row.id);
    renderRowDetails(row, refs);
  }
  const table = $("#rows");
  for (const [id, refs] of rowNodes) {
    if (!nextNodes.has(id)) refs.tr.remove();
  }
  if (rows.length) {
    table.querySelector(".empty")?.parentElement.remove();
    table.append(fragment);
  } else {
    table.replaceChildren(emptyRow(currentCourse ? "This course has no lectures." : "Load a course to see its lectures.", 6));
  }
  rowNodes = nextNodes;
  $("#courseSummary").hidden = !rows.length;
  if (rows.length) {
    const articles = rows.filter((row) => row.kind === "article").length;
    const videos = rows.length - articles;
    const drm = rows.filter((row) => row.drm).length;
    $("#courseSummary").textContent = [
      videos ? `${videos} video${videos === 1 ? "" : "s"}` : "",
      articles ? `${articles} article${articles === 1 ? "" : "s"}` : "",
      drm ? `${drm} DRM` : "",
    ].filter(Boolean).join(" · ");
  }
  applyFilter();
  refreshButtons();
}

function applyFilter() {
  const query = $("#search").value.trim().toLowerCase();
  const kinds = allKinds();
  let count = 0;
  for (const row of rows) {
    const match = row.title.toLowerCase().includes(query) && kinds.some((kind) => {
      if (kind === "video") return row.kind === "video";
      if (kind === "pages") return row.kind === "article";
      if (kind === "resources") return row.resources?.length || row.files?.resources?.length;
      return row.files?.srt?.length || (row.caption_languages === null ? row.kind === "video" : row.caption_languages?.length);
    });
    rowNodes.get(row.id).tr.hidden = !match;
    if (match) count++;
  }
  $("#visibleCount").textContent = rows.length ? `${count} of ${rows.length} shown` : "";
}

async function loadRows(force = false) {
  const request = ++rowRequest;
  const result = await api("/api/rows");
  if (request !== rowRequest) return;
  const snapshot = JSON.stringify([result.rows || [], Boolean(queue.paused)]);
  if (!force && snapshot === lastRows) return;
  lastRows = snapshot;
  rows = result.rows || [];
  renderRows();
}

async function loadCourse() {
  const value = $("#courseUrl").value.trim();
  if (!value || busy || running) return;
  busy = true;
  refreshButtons();
  message("Loading course…");
  rowRequest++;
  try {
    const res = await api("/api/course", {url: value});
    if (!res.ok) throw new Error(res.error);
    selected.clear();
    resolvedResources.clear();
    rowNodes.clear();
    $("#rows").replaceChildren();
    await loadRows(true);
    renderState(await api("/api/state"));
    message("");
  } finally {
    busy = false;
    refreshButtons();
  }
}

async function loadMyCourses() {
  const res = await api("/api/mycourses");
  const select = $("#myCourses");
  const value = select.value;
  const courses = res.courses || [];
  select.replaceChildren(new Option(courses.length ? "Choose a course" : "No courses found", ""),
    ...courses.map((course) => new Option(course.title, course.id)));
  if (courses.some((course) => course.id === value)) select.value = value;
}

async function startDownload(resume) {
  if (busy || queue.locked) return;
  busy = true;
  refreshButtons();
  const options = {
    video: $("#fVideo").checked, captions: $("#fSrt").checked,
    resources: $("#fRes").checked, articles: $("#fPages").checked,
    ...downloadSettings(), force: $("#fForce").checked, resume,
  };
  try {
    const result = await api("/api/download", {ids: [...selected], options});
    if (!result.ok) {
      message(result.error, !resume || !result.error.startsWith("No missing"));
      return;
    }
    message(`${result.count} lecture${result.count === 1 ? "" : "s"} queued.`);
    queueMessage = true;
    renderState(await api("/api/state"));
  } finally {
    busy = false;
    refreshButtons();
  }
}

async function browse(path) {
  const result = await api("/api/browse?path=" + encodeURIComponent(path));
  pickerCwd = result.cwd;
  pickerParent = result.parent || result.cwd;
  $("#pickerPath").value = result.cwd;
  $("#pickerList").replaceChildren(...result.dirs.map((dir) => {
    const button = element("button", dir.name === ".." ? "↑ Parent folder" : dir.name, "dir");
    button.type = "button";
    button.addEventListener("click", () => action(() => browse(dir.path), "#pickerMessage"));
    return button;
  }));
  message("", false, "#pickerMessage");
}

function setView(next) {
  view = next;
  $("#lectureView").hidden = view !== "lectures";
  $("#filesView").hidden = view !== "files";
  $("#viewLectures").setAttribute("aria-pressed", view === "lectures");
  $("#viewFiles").setAttribute("aria-pressed", view === "files");
  if (view === "files") action(loadFiles);
}

function fmtSize(size) {
  const units = ["B", "KB", "MB", "GB"];
  let unit = 0;
  while (size >= 1024 && unit < units.length - 1) {
    size /= 1024;
    unit++;
  }
  return `${size.toFixed(unit ? 1 : 0)} ${units[unit]}`;
}

async function loadFiles() {
  const request = ++fileRequest;
  const query = new URLSearchParams({ext: fileExt, q: $("#fileSearch").value.trim()});
  const result = await api("/api/files?" + query);
  if (request !== fileRequest) return;
  const files = result.files || [];
  $("#fileCount").textContent = `${files.length} file${files.length === 1 ? "" : "s"}`;
  $("#fileRows").replaceChildren(...(files.length ? files.map((file) => {
    const row = element("tr");
    const name = element("td");
    const open = element("button", file.name, "quiet file-button");
    open.title = file.path;
    open.addEventListener("click", () => action(async () => {
      const result = await api("/api/open", {path: file.path});
      if (!result.ok) throw new Error(result.error);
    }));
    name.append(open);
    const dir = file.rel.replaceAll("\\", "/").split("/").slice(0, -1).join("/");
    if (dir) name.append(element("div", dir, "meta"));
    row.append(name, element("td", file.ext || "File", "meta"), element("td", fmtSize(file.size), "meta mono"),
      element("td", new Date(file.mtime * 1000).toLocaleString(), "meta mono"));
    return row;
  }) : [emptyRow("No matching files.", 4)]));
}

async function refreshLoop() {
  const wasRunning = running;
  try {
    const state = await api("/api/state");
    renderState(state);
    if (!busy && (view === "lectures" || wasRunning)) await loadRows();
    if (view === "files" && wasRunning && !running) await loadFiles();
  } catch {
    if (!busy) $("#progressLabel").textContent = "Waiting for the download service…";
  }
  setTimeout(refreshLoop, 1500);
}

$("#courseForm").addEventListener("submit", (event) => {
  event.preventDefault();
  action(loadCourse);
});
$("#sessionBtn").addEventListener("click", () => action(async () => {
  const path = $("#cookiePath").value.trim();
  if (!path) throw new Error("Enter the path to the cookie file.");
  const result = await api("/api/session", {path});
  if (!result.ok) throw new Error(result.error);
  renderState(await api("/api/state"));
  message("Session connected.");
}));
$("#myCoursesBtn").addEventListener("click", () => action(loadMyCourses));
$("#myCourses").addEventListener("change", (event) => {
  if (event.target.value) {
    $("#courseUrl").value = event.target.value;
    action(loadCourse);
  }
});
$("#search").addEventListener("input", applyFilter);
$("#selectAll").addEventListener("click", () => {
  for (const [id, refs] of rowNodes) if (!refs.tr.hidden) selected.add(id);
  renderRows();
});
$("#clearSelection").addEventListener("click", () => {
  selected.clear();
  renderRows();
});
for (const selector of Object.values(kindInputs)) $(selector).addEventListener("change", renderRows);
$("#fForce").addEventListener("change", refreshButtons);
$("#dlBtn").addEventListener("click", () => action(() => startDownload(false)));
$("#resumeBtn").addEventListener("click", () => action(() => startDownload(true)));
$("#pickerBtn").addEventListener("click", () => {
  $("#picker").showModal();
  action(() => browse($("#outPath").textContent), "#pickerMessage");
});
$("#pickerForm").addEventListener("submit", (event) => {
  event.preventDefault();
  action(() => browse($("#pickerPath").value), "#pickerMessage");
});
$("#parentFolder").addEventListener("click", () => action(() => browse(pickerParent), "#pickerMessage"));
$("#closePicker").addEventListener("click", () => $("#picker").close());
$("#useFolder").addEventListener("click", () => action(async () => {
  if (!pickerCwd) return;
  const result = await api("/api/output", {path: pickerCwd});
  if (!result.ok) throw new Error(result.error);
  $("#outPath").textContent = result.output;
  $("#picker").close();
  await loadRows(true);
}, "#pickerMessage"));
$("#viewLectures").addEventListener("click", () => setView("lectures"));
$("#viewFiles").addEventListener("click", () => setView("files"));
const fileFilters = [...document.querySelectorAll("[data-ext]")];
for (const button of fileFilters) {
  button.addEventListener("click", () => {
    fileExt = button.dataset.ext;
    for (const filter of fileFilters) {
      filter.classList.toggle("on", filter === button);
      filter.setAttribute("aria-pressed", filter === button);
    }
    action(loadFiles);
  });
}
$("#fileSearch").addEventListener("input", () => {
  clearTimeout(fileSearchTimer);
  fileSearchTimer = setTimeout(() => action(loadFiles), 150);
});
$("#refreshFiles").addEventListener("click", () => action(loadFiles));

if (params.has("only")) {
  const kinds = new Set(params.get("only").split(","));
  for (const [key, selector] of Object.entries(kindInputs)) $(selector).checked = kinds.has(key);
}
if (params.get("view") === "files") setView("files");
$("#autoRetry").checked = localStorage.getItem("course-auto-retry") !== "off";
$("#autoResume").checked = localStorage.getItem("course-auto-resume") !== "off";
$("#parallelDownloads").value = localStorage.getItem("course-parallel") || "3";
if (!$("#parallelDownloads").value) $("#parallelDownloads").value = "3";
for (const selector of ["#autoRetry", "#autoResume", "#parallelDownloads"]) {
  $(selector).addEventListener("change", () => action(async () => {
    const options = downloadSettings();
    localStorage.setItem("course-auto-retry", options.auto_retry ? "on" : "off");
    localStorage.setItem("course-auto-resume", options.auto_resume ? "on" : "off");
    localStorage.setItem("course-parallel", String(options.parallel));
    if (queue.total) {
      const result = await api("/api/queue", {action: "settings", options});
      if (!result.ok) throw new Error(result.error);
    }
  }));
}
for (const [selector, command] of Object.entries({
  "#pauseQueue": "pause", "#resumeQueue": "resume", "#retryQueue": "retry", "#stopQueue": "stop",
})) {
  $(selector).addEventListener("click", () => action(() => queueAction(command)));
}
action(async () => {
  await loadRows();
  const resourceRow = rowNodes.get(params.get("res"));
  if (resourceRow) resourceRow.resources.open = true;
});
refreshLoop();
