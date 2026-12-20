/* =============================================================================
   FlashLine dashboard: browser-side logic (vanilla JS, no libraries).

   Data flow
     1. On load we GET /api/state, /api/robots and /api/logs once.
     2. Then a WebSocket (/ws) pushes every station event:
          {"type": "state",   "data": <snapshot>}   -> repaint status panel
          {"type": "log",     "data": {level,msg}}  -> append to the log
          {"type": "tracker", "data": {}}           -> re-fetch the robots table
     3. Buttons call small POST endpoints (/api/respond, /api/sim/*, /api/operator).

   Security note: robot data comes from a CSV that people hand-edit, so we NEVER
   put it into innerHTML. Everything goes through el() / textContent.
   ============================================================================= */
"use strict";

// ---------------------------------------------------------------------------
// Tiny helpers
// ---------------------------------------------------------------------------
const $ = (id) => document.getElementById(id);

/** el("div", {class: "x", onclick: fn}, "text", childNode, ...) -> HTMLElement */
function el(tag, attrs, ...children) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === null || v === undefined || v === false) continue;
    if (k === "class") node.className = v;
    else if (k.startsWith("on") && typeof v === "function") node.addEventListener(k.slice(2), v);
    else node.setAttribute(k, v === true ? "" : v);
  }
  for (const c of children.flat()) {
    if (c === null || c === undefined || c === false) continue;
    node.append(c instanceof Node ? c : document.createTextNode(String(c)));
  }
  return node;
}

function clear(node) { while (node.firstChild) node.removeChild(node.firstChild); }
function show(node, on) { node.classList.toggle("hidden", !on); }
const dash = (v) => (v === null || v === undefined || v === "" ? "—" : String(v));

/** fetch JSON; throws Error(detail) on HTTP errors so callers can show it. */
async function api(path, options) {
  const res = await fetch(path, options);
  let body = null;
  try { body = await res.json(); } catch (_) { /* empty body */ }
  if (!res.ok) {
    // Session ended (logged out elsewhere, idle timeout, station restarted): show the login screen.
    if (res.status === 401 && path !== "/api/auth/login") loadAuth();
    throw new Error((body && body.detail) || `HTTP ${res.status}`);
  }
  return body;
}
function post(path, payload) {
  return api(path, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload || {}),
  });
}

// ---------------------------------------------------------------------------
// App state (what we last received)
// ---------------------------------------------------------------------------
let snapshot = null;          // last station snapshot
let robotData = null;         // last /api/robots payload
let selectedRobot = null;     // robot_number whose drawer is open
let renderedPromptKey = null; // so we only rebuild prompt buttons when the prompt changes

// The 9 pipeline steps, shown even before the station reports any.
const DEFAULT_STEPS = ["Detect", "Identify", "Lookup", "Prepare", "Build", "Gates", "Flash", "Verify", "Record"];

// ---------------------------------------------------------------------------
// 1+2. Header and big status panel
// ---------------------------------------------------------------------------
function renderState(s) {
  snapshot = s || {};
  const color = ["idle", "busy", "green", "amber", "red"].includes(snapshot.color) ? snapshot.color : "idle";
  // The body class switches the --status CSS variable (grey/cyan/green/amber/red).
  document.body.className = "c-" + color;

  // header
  $("station-id").textContent = dash(snapshot.station_id);
  const mode = String(snapshot.mode || "").toLowerCase();
  const modeBadge = $("mode-badge");
  modeBadge.textContent = mode ? mode.toUpperCase() : "—";
  modeBadge.className = "badge " + (mode === "production" ? "production" : mode === "demo" ? "demo" : "");
  const simulated = snapshot.flasher === "simulated";
  const flasherBadge = $("flasher-badge");
  flasherBadge.textContent = snapshot.flasher ? (simulated ? "SIMULATED" : "USB") : "—";
  flasherBadge.className = "badge " + (snapshot.flasher ? (simulated ? "sim" : "usb") : "");
  renderShiftBox();
  const opInput = $("operator");
  if (document.activeElement !== opInput) opInput.value = snapshot.operator || "";   // don't fight the user's typing
  $("target-version").textContent = snapshot.target_version ? "v" + String(snapshot.target_version).replace(/^v/, "") : "—";

  // status text
  $("state-label").textContent = (snapshot.state || "IDLE").replace(/_/g, " ");
  $("headline").textContent = snapshot.headline || (snapshot.state === "IDLE" ? "Waiting for a board" : dash(snapshot.state));
  $("detail").textContent = snapshot.detail || "";

  const f = snapshot.failure;
  const failureBox = $("failure");
  show(failureBox, !!f);
  clear(failureBox);
  if (f) failureBox.append(el("code", {}, f.reason_code || "FAILED"), " · ", f.message || "");

  // robot panel
  const rn = $("robot-number");
  rn.textContent = snapshot.robot_number != null ? "#" + snapshot.robot_number : "—";
  rn.classList.toggle("empty", snapshot.robot_number == null);
  const versions = [];
  if (snapshot.from_version) versions.push("v" + snapshot.from_version);
  if (snapshot.from_version && snapshot.target_version) versions.push("→");
  if (snapshot.target_version && (snapshot.from_version || snapshot.robot_number != null))
    versions.push("v" + snapshot.target_version);
  $("robot-versions").textContent = versions.join(" ") + (snapshot.decision ? "  ·  " + snapshot.decision : "");

  const info = $("board-info");
  clear(info);
  const b = snapshot.board;
  if (b) {
    const rows = [["MAC", b.mac], ["Chip", b.chip], ["Flash", b.flash_size], ["Port", b.port + (b.simulated ? " (sim)" : "")]];
    for (const [k, v] of rows) if (v) info.append(el("dt", {}, k), el("dd", {}, v));
  }

  renderPipeline(snapshot.steps, snapshot.gates);
  renderPrompt(snapshot.prompt);
  renderAgent(snapshot.agent);
  show($("sim-panel"), simulated);
  updateSimControls();
  updateStopButton();
  if (snapshot.target_version && robotData && robotData.target_version !== snapshot.target_version) loadRobots();
}

// ---------------------------------------------------------------------------
// 3. Step pipeline + gates
// ---------------------------------------------------------------------------
const STEP_ICON = { done: "✓", failed: "✕", skipped: "–", running: "●" };

function renderPipeline(steps, gates) {
  const list = $("pipeline");
  clear(list);
  const items = steps && steps.length ? steps : DEFAULT_STEPS.map((name) => ({ name, status: "pending" }));
  items.forEach((st, i) => {
    const status = st.status || "pending";
    list.append(el("li", { class: "step " + status, title: st.detail || "" },
      el("div", { class: "step-icon" }, el("span", {}, STEP_ICON[status] || String(i + 1))),
      el("div", { class: "step-name" }, st.name),
      el("div", { class: "step-detail" }, st.detail || "")));
  });

  const box = $("gates");
  clear(box);
  show(box, !!(gates && gates.length));
  for (const g of gates || []) {
    const status = g.status || "skip";
    box.append(el("span", { class: "gate " + status, title: g.message || "" },
      el("span", { class: "gdot" }), g.name,
      g.reason_code ? el("small", {}, g.reason_code) : null,
      g.message && status !== "pass" ? el("small", {}, "· " + g.message) : null));
  }
}

// ---------------------------------------------------------------------------
// 4. Amber prompt (operator action)
// ---------------------------------------------------------------------------
/** Turn a unified diff into <span class="l add|del|hunk|meta"> lines. */
function renderDiff(container, text) {
  clear(container);
  for (const line of String(text).split("\n")) {
    let cls = "";
    if (line.startsWith("+++") || line.startsWith("---") || line.startsWith("diff ") || line.startsWith("index ")) cls = "meta";
    else if (line.startsWith("@@")) cls = "hunk";
    else if (line.startsWith("+")) cls = "add";
    else if (line.startsWith("-")) cls = "del";
    container.append(el("span", { class: "l " + cls }, line || " "));
  }
}

function renderPrompt(p) {
  const card = $("prompt-card");
  show(card, !!p);
  if (!p) { renderedPromptKey = null; return; }
  const key = p.id + "|" + p.title + "|" + (p.patch || "").length;
  if (key === renderedPromptKey) return;      // same prompt: keep buttons (and their disabled state)
  renderedPromptKey = key;

  $("prompt-title").textContent = p.title || "Action needed";
  $("prompt-message").textContent = p.message || "";
  const diag = $("prompt-diagnosis");
  clear(diag);
  show(diag, !!p.diagnosis);
  if (p.diagnosis) diag.append(el("b", {}, "Agent diagnosis: "), p.diagnosis);
  const patch = $("prompt-patch");
  show(patch, !!p.patch);
  if (p.patch) renderDiff(patch, p.patch);

  const buttons = $("prompt-buttons");
  clear(buttons);
  const choices = p.choices && p.choices.length ? p.choices : [{ id: "continue", label: "Continue" }];
  for (const c of choices) {
    // "abort/cancel/reject" look dangerous, the first non-negative choice is the amber call-to-action
    const negative = /^(abort|cancel|reject|deny|no)(_|$)/i.test(c.id);
    const btn = el("button", { class: "btn " + (negative ? "danger" : "amber"), onclick: async () => {
      buttons.querySelectorAll("button").forEach((b) => (b.disabled = true));   // no double clicks
      try { await post("/api/respond", { prompt_id: p.id, choice: c.id }); }
      catch (e) {
        buttons.querySelectorAll("button").forEach((b) => (b.disabled = false));
        appendLog({ level: "warn", msg: "Could not send answer: " + e.message });
      }
    } }, c.label || c.id);
    buttons.append(btn);
  }
}

// ---------------------------------------------------------------------------
// 5. Debugger agent panel
// ---------------------------------------------------------------------------
function renderAgent(a) {
  const panel = $("agent-panel");
  show(panel, !!a);
  if (!a) return;
  const body = $("agent-body");
  clear(body);
  const status = a.status || "thinking";
  body.append(
    el("div", { class: "agent-row" },
      el("span", { class: "pill " + status }, status.toUpperCase()),
      el("span", {}, `Attempt ${dash(a.attempt)} of ${dash(a.max)}`),
      a.confidence ? el("span", { class: "muted" }, "confidence: " + a.confidence) : null),
    a.diagnosis ? el("p", { class: "small" }, a.diagnosis) : null);
}

// ---------------------------------------------------------------------------
// 6. Simulator controls
// ---------------------------------------------------------------------------
function simLabel(r, target) {
  // Describe what the station will do with this robot, to show the different paths.
  const v = r.firmware_version || "?";
  let verdict = "upgrade";
  try {
    const c = cmpVersion(v, target);
    if (c === 0) verdict = "skip: up to date";
    else if (c > 0) verdict = "blocked: newer on board";
    else verdict = "upgrade";
  } catch (_) { verdict = "unknown version"; }
  if (r.status && !["active", ""].includes(String(r.status).toLowerCase())) verdict += ", " + r.status;
  const mac = String(r.mac || "");
  return `#${r.robot_number}  ${mac}  v${String(v).replace(/^v/, "")}  (${verdict})`;
}

function fillSimDropdown() {
  const sel = $("sim-existing");
  const previous = sel.value;
  while (sel.options.length > 1) sel.remove(1);
  if (!robotData) return;
  for (const r of robotData.robots) {
    if (!r.mac) continue;
    const opt = el("option", { value: r.mac }, simLabel(r, robotData.target_version));
    sel.append(opt);
  }
  sel.value = [...sel.options].some((o) => o.value === previous) ? previous : "";
}

function updateSimControls() {
  // Plugging is allowed whenever the station accepts a new board: IDLE, or a red
  // FAILED/BLOCKED screen whose board was already unplugged (the next board replaces it).
  const state = snapshot && snapshot.state;
  const canPlug = !state || (snapshot.accepting_board ?? state === "IDLE");
  $("btn-plug-new").disabled = !canPlug;
  $("btn-plug-existing").disabled = !canPlug;
  $("btn-unplug").disabled = canPlug;
}

function updateStopButton() {
  const btn = $("btn-stop");
  btn.disabled = !(snapshot && snapshot.can_stop);
}

async function emergencyStop() {
  const btn = $("btn-stop");
  btn.disabled = true;     // no double clicks; re-enabled by the next state if still running
  try {
    const res = await post("/api/stop");
    if (!res.stopped) appendLog({ level: "warn", msg: "STOP: nothing is running." });
  } catch (e) {
    appendLog({ level: "error", msg: "STOP failed: " + e.message });
    updateStopButton();
  }
}

async function simPlug(mac) {
  const msg = $("sim-msg");
  msg.textContent = "";
  try {
    await post("/api/sim/plug", { mac: mac || null, flaky: $("sim-flaky").checked });
  } catch (e) { msg.textContent = e.message; }
}

// Minimal semver compare for the dropdown labels only (the server does the real check).
function parseVer(t) {
  const m = /^v?(\d+)(?:\.(\d+))?(?:\.(\d+))?/.exec(String(t).trim());
  if (!m) throw new Error("bad version");
  return [+m[1], +(m[2] || 0), +(m[3] || 0)];
}
function cmpVersion(a, b) {
  const x = parseVer(a), y = parseVer(b);
  for (let i = 0; i < 3; i++) if (x[i] !== y[i]) return x[i] < y[i] ? -1 : 1;
  return 0;
}

// ---------------------------------------------------------------------------
// 7. Robots table
// ---------------------------------------------------------------------------
async function loadRobots() {
  try { robotData = await api("/api/robots"); } catch (e) { appendLog({ level: "warn", msg: "Could not load robots: " + e.message }); return; }
  fillFilterOptions();
  renderRobots();
  fillSimDropdown();
}

// ---------------------------------------------------------------------------
// 7a. Filters (firmware version, batch, status, date range)
// ---------------------------------------------------------------------------
const FILTER_SELECTS = [
  { id: "f-version", col: "firmware_version", all: "All versions", sort: "version" },
  { id: "f-batch",   col: "batch",            all: "All batches" },
  { id: "f-status",  col: "status",           all: "All statuses" },
];
const EMPTY_VALUE = "\u0000empty";   // option value meaning "cell is blank"

/** Rebuild the dropdown options from the current robots, keeping the user's choice. */
function fillFilterOptions() {
  for (const f of FILTER_SELECTS) {
    const sel = $(f.id);
    const previous = sel.value;
    const values = new Set();
    let hasEmpty = false;
    for (const r of robotData.robots) {
      const v = String(r[f.col] ?? "").trim();
      if (v) values.add(v); else hasEmpty = true;
    }
    let list = [...values];
    if (f.sort === "version") {
      list.sort((a, b) => { try { return cmpVersion(b, a); } catch (_) { return a.localeCompare(b); } });   // newest first
    } else {
      list.sort((a, b) => a.localeCompare(b, undefined, { numeric: true }));
    }
    while (sel.options.length > 1) sel.remove(1);
    for (const v of list) sel.append(el("option", { value: v }, f.sort === "version" ? "v" + v.replace(/^v/, "") : v));
    if (hasEmpty) sel.append(el("option", { value: EMPTY_VALUE }, "(none)"));
    // keep the previous choice if it still exists
    sel.value = [...sel.options].some((o) => o.value === previous) ? previous : "";
  }
}

/** Return true if robot r passes every active filter. */
function passesFilters(r) {
  for (const f of FILTER_SELECTS) {
    const want = $(f.id).value;
    if (!want) continue;
    const have = String(r[f.col] ?? "").trim();
    if (want === EMPTY_VALUE ? have !== "" : have !== want) return false;
  }
  const from = $("f-date-from").value;   // "YYYY-MM-DD" or ""
  const to = $("f-date-to").value;
  if (from || to) {
    // Timestamps are ISO-8601 (UTC); compare the date part only.
    const day = String(r[$("f-date-field").value] ?? "").slice(0, 10);
    if (!/^\d{4}-\d{2}-\d{2}$/.test(day)) return false;
    if (from && day < from) return false;
    if (to && day > to) return false;
  }
  return true;
}

function anyFilterActive() {
  return FILTER_SELECTS.some((f) => $(f.id).value) || !!$("f-date-from").value || !!$("f-date-to").value;
}

function markActiveFilters() {
  for (const f of FILTER_SELECTS) $(f.id).parentElement.classList.toggle("active", !!$(f.id).value);
  const dateOn = !!$("f-date-from").value || !!$("f-date-to").value;
  for (const id of ["f-date-field", "f-date-from", "f-date-to"]) $(id).parentElement.classList.toggle("active", dateOn);
}

function clearFilters() {
  for (const f of FILTER_SELECTS) $(f.id).value = "";
  $("f-date-from").value = "";
  $("f-date-to").value = "";
  renderRobots();
}

/** Which robot numbers / MACs does the integrity check say are broken? */
function issueKeys() {
  const nums = new Set(), macs = new Set();
  for (const i of robotData.integrity_issues || []) {
    if (i.mac) macs.add(String(i.mac).toUpperCase());
    if (i.robot_number != null) nums.add(String(i.robot_number));
    for (const n of i.robot_numbers || []) nums.add(String(n));
    for (const m of i.macs || []) macs.add(String(m).toUpperCase());
  }
  return { nums, macs };
}

function renderRobots() {
  if (!robotData) return;
  const cols = robotData.columns || [];
  const head = $("robots-head");
  clear(head);
  head.append(el("tr", {}, cols.map((c) => el("th", {}, c.replace(/_/g, " ")))));

  // integrity banner
  const issues = robotData.integrity_issues || [];
  const banner = $("integrity");
  show(banner, issues.length > 0);
  clear(banner);
  if (issues.length) banner.append(el("b", {}, `${issues.length} data problem${issues.length > 1 ? "s" : ""} in the tracker: `),
    ...issues.map((i) => el("div", {}, `${i.type || "ISSUE"}: ${i.message || ""}`)));

  const q = $("search").value.trim().toLowerCase();
  const keys = issueKeys();
  const rows = robotData.robots.filter((r) =>
    (!q || cols.some((c) => String(r[c] ?? "").toLowerCase().includes(q))) && passesFilters(r));
  const narrowed = q || anyFilterActive();
  markActiveFilters();
  $("robot-count").textContent = `(${rows.length}${narrowed ? " of " + robotData.robots.length : ""}) · target v${dash(robotData.target_version)}`;

  const body = $("robots-body");
  clear(body);
  if (!rows.length) body.append(el("tr", { class: "empty-row" }, el("td", { colspan: Math.max(cols.length, 1) }, "No robots match.")));

  for (const r of rows) {
    const bad = keys.nums.has(String(r.robot_number)) || keys.macs.has(String(r.mac || "").toUpperCase());
    const cls = [r.outdated ? "outdated" : "", bad ? "issue" : "", String(r.robot_number) === String(selectedRobot) ? "active-row" : ""].join(" ");
    const tr = el("tr", { class: cls, onclick: () => openDrawer(r) });
    for (const c of cols) tr.append(renderCell(c, r));
    body.append(tr);
  }
}

/** One table cell. Known column names get nicer rendering; unknown (user-added) columns are plain text. */
function renderCell(col, r) {
  const v = r[col];
  if (col === "status") {
    const s = String(v || "");
    return el("td", {}, el("span", { class: "chip " + s.toLowerCase().replace(/\W+/g, "_") }, s || "—"));
  }
  if (col === "firmware_version") {
    return el("td", { class: "mono fw" }, dash(v), r.outdated ? el("span", { class: "chip outdated" }, "outdated") : null);
  }
  if (["mac", "git_commit", "artifact_sha256", "robot_number"].includes(col)) {
    const text = col === "artifact_sha256" || col === "git_commit" ? String(v || "").slice(0, 10) : dash(v);
    return el("td", { class: "mono", title: String(v ?? "") }, text || "—");
  }
  return el("td", { title: String(v ?? "") }, dash(v));
}

// ---------------------------------------------------------------------------
// 7b. History drawer
// ---------------------------------------------------------------------------
function eventClass(ev) {
  const r = String(ev.result || "").toLowerCase();
  if (/fail|error|abort/.test(r)) return "bad";
  if (/skip|block/.test(r)) return "skip";
  if (/ok|success|done|pass/.test(r)) return "ok";
  return "";
}

async function openDrawer(robot) {
  selectedRobot = robot.robot_number;
  renderRobots();   // highlight the active row
  $("drawer-title").textContent = `Robot #${dash(robot.robot_number)}`;
  const body = $("drawer-body");
  clear(body);

  // all of this robot's columns
  const kv = el("dl", { class: "kv" });
  for (const c of robotData.columns) kv.append(el("dt", {}, c.replace(/_/g, " ")), el("dd", {}, dash(robot[c])));
  body.append(kv, robotActions(robot), el("h2", {}, "Flash history"));
  show($("drawer"), true);
  show($("drawer-backdrop"), true);

  const timeline = el("ul", { class: "timeline" }, el("li", {}, el("span", { class: "muted" }, "Loading…")));
  body.append(timeline);
  try {
    const qs = new URLSearchParams();
    if (robot.robot_number !== "" && robot.robot_number != null) qs.set("robot_number", robot.robot_number);
    else if (robot.mac) qs.set("mac", robot.mac);
    const events = await api("/api/events?" + qs);
    clear(timeline);
    if (!events.length) timeline.append(el("li", {}, el("span", { class: "muted" }, "No flash events recorded.")));
    for (const ev of [...events].reverse()) {   // newest first
      timeline.append(el("li", { class: eventClass(ev) },
        el("div", { class: "tl-title" }, `${dash(ev.result)}  ${dash(ev.from_version)} → ${dash(ev.to_version)}`),
        el("div", { class: "tl-sub" }, dash(ev.timestamp)),
        el("div", { class: "tl-sub" }, `run ${dash(ev.run_id)} · ${dash(ev.operator)} @ ${dash(ev.station_id)}`),
        ev.reason_code ? el("div", { class: "tl-sub" }, "reason: " + ev.reason_code) : null));
    }
  } catch (e) {
    clear(timeline);
    timeline.append(el("li", {}, el("span", { class: "muted" }, "Could not load history: " + e.message)));
  }
}

/** Retire / reactivate / delete buttons for the robot in the drawer. */
function robotActions(robot) {
  const ref = { robot_number: String(robot.robot_number ?? ""), mac: String(robot.mac ?? "") };
  const label = robot.robot_number ? `robot #${robot.robot_number}` : `robot ${robot.mac || "(no number)"}`;
  const isRetired = String(robot.status || "").toLowerCase() === "retired";
  const msg = el("div", { class: "login-error hidden", role: "alert" });

  async function run(path, payload, question) {
    if (question && !window.confirm(question)) return;
    try {
      await post(path, payload);
    } catch (e) {
      msg.textContent = e.message;
      show(msg, true);
      return;
    }
    closeDrawer();
    loadRobots();
  }

  const box = el("div", { class: "robot-actions" },
    el("button", { class: "btn small", type: "button",
      onclick: () => isRetired
        ? run("/api/robots/retire", { ...ref, retired: false }, `Bring ${label} back into service?`)
        : run("/api/robots/retire", { ...ref, retired: true },
              `Retire ${label}? It stays in the list but will never be flashed again.`) },
      isRetired ? "Reactivate" : "Mark retired"));
  // Deleting is supervisor-only when login is on (the server enforces this too).
  const canDelete = !authState || !authState.required || authState.role === "supervisor";
  if (canDelete) {
    box.append(el("button", { class: "btn small danger", type: "button",
      onclick: () => run("/api/robots/delete", ref,
        `Delete ${label} from the registry? Its flash history is kept, but the robot will be treated as a new unit if plugged in again. This cannot be undone.`) },
      "Delete"));
  }
  box.append(msg);
  return box;
}

function closeDrawer() {
  selectedRobot = null;
  show($("drawer"), false);
  show($("drawer-backdrop"), false);
  renderRobots();
}

// ---------------------------------------------------------------------------
// 8. Live log
// ---------------------------------------------------------------------------
const MAX_LOG_LINES = 600;

function appendLog(data, ts) {
  const box = $("log");
  // Only auto-scroll if the user is already at the bottom (so they can read old lines).
  const atBottom = box.scrollHeight - box.scrollTop - box.clientHeight < 40;
  const time = new Date((ts || Date.now() / 1000) * 1000).toLocaleTimeString([], { hour12: false });
  const level = ["info", "warn", "error"].includes(data.level) ? data.level : "info";
  box.append(el("div", { class: "log-line " + level }, el("span", { class: "ts" }, time), data.msg || ""));
  while (box.childNodes.length > MAX_LOG_LINES) box.removeChild(box.firstChild);
  if (atBottom) box.scrollTop = box.scrollHeight;
}

async function loadLogs() {
  try {
    const logs = await api("/api/logs");
    clear($("log"));
    for (const ev of logs) appendLog(ev.data || {}, ev.ts);
    $("log").scrollTop = $("log").scrollHeight;
  } catch (_) { /* the WebSocket will bring new lines anyway */ }
}

// ---------------------------------------------------------------------------
// WebSocket with auto-reconnect
// ---------------------------------------------------------------------------
let trackerTimer = null;

function onEvent(ev) {
  if (ev.type === "state") {
    renderState(ev.data);
    // Our session no longer matches who the station says is on shift (idle logout, other login).
    if (myOperator !== null && ev.data.auth && ev.data.auth.operator !== myOperator) loadAuth();
  }
  else if (ev.type === "log") appendLog(ev.data || {}, ev.ts);
  else if (ev.type === "tracker") {
    // several tracker events can arrive back-to-back: refresh once
    clearTimeout(trackerTimer);
    trackerTimer = setTimeout(loadRobots, 150);
  }
}

function connect() {
  const proto = location.protocol === "https:" ? "wss" : "ws";
  const ws = new WebSocket(`${proto}://${location.host}/ws`);
  ws.onopen = () => {
    $("ws-dot").classList.add("on");
    // Anything we missed while disconnected: reload the slow-changing parts.
    loadLogs();
    loadRobots();
  };
  ws.onmessage = (m) => { try { onEvent(JSON.parse(m.data)); } catch (e) { console.error("bad event", e); } };
  ws.onclose = () => {
    $("ws-dot").classList.remove("on");
    setTimeout(connect, 1500);      // station restarted or network blip: try again
  };
  ws.onerror = () => ws.close();
}

// ---------------------------------------------------------------------------
// 9. Operator login, shift box, shift report
// ---------------------------------------------------------------------------
let authState = null;      // last /api/auth/status
let myOperator = null;     // who THIS browser is logged in as (null = nobody)
let skew = 0;              // server clock minus browser clock, seconds

async function loadAuth() {
  try { authState = await api("/api/auth/status"); } catch (_) { return; }
  myOperator = authState.required && authState.logged_in ? authState.operator : null;
  renderLogin();
  renderShiftBox();
}

function renderLogin() {
  if (!authState) return;
  const needLogin = authState.required && !authState.logged_in;
  show($("login"), needLogin);
  if (!needLogin) return;
  const setup = authState.setup_needed;
  $("login-title").textContent = setup ? "Create the supervisor account" : "Sign in to start work";
  $("login-hint").textContent = setup
    ? "First start on this computer. This account can add operators and see everyone's shifts."
    : "Pick your name and enter your PIN. Your name and hours are recorded with every board you flash.";
  show($("login-pick"), !setup);
  show($("login-new"), setup);
  show($("login-confirm"), setup);
  $("login-submit").textContent = setup ? "Create account" : "Sign in";
  const sel = $("login-name");
  const prev = sel.value;
  clear(sel);
  for (const n of authState.operators || []) sel.append(el("option", { value: n }, n));
  if (prev && (authState.operators || []).includes(prev)) sel.value = prev;
  if (!(authState.operators || []).length && !setup)
    showLoginError("No operators yet. Ask a supervisor to add you.");
  $("login-pin").value = "";
  $("login-pin2").value = "";
  setTimeout(() => (setup ? $("login-newname") : $("login-pin")).focus(), 50);
}

function showLoginError(msg) {
  const box = $("login-error");
  box.textContent = msg || "";
  show(box, !!msg);
}

$("login-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  showLoginError("");
  const pin = $("login-pin").value.trim();
  try {
    if (authState && authState.setup_needed) {
      if (pin !== $("login-pin2").value.trim()) throw new Error("The two PINs do not match");
      await post("/api/auth/setup", { name: $("login-newname").value, pin });
    } else {
      await post("/api/auth/login", { name: $("login-name").value, pin });
    }
  } catch (err) {
    showLoginError(err.message);
    $("login-pin").value = "";
    $("login-pin").focus();
    return;
  }
  await loadAuth();
  api("/api/state").then(renderState).catch(() => {});
  loadRobots();
});

function fmtHMS(sec) {
  sec = Math.max(0, Math.floor(sec));
  const h = Math.floor(sec / 3600), m = Math.floor((sec % 3600) / 60), s = sec % 60;
  return `${h}:${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}`;
}

/** Header: login mode shows who is on shift; no-login mode shows the old editable name. */
function renderShiftBox() {
  const auth = snapshot && snapshot.auth;
  const required = auth ? auth.required : authState ? authState.required : null;
  show($("operator-plain"), required === false);
  const info = auth && auth.shift;
  const mine = required && myOperator !== null && info && info.operator === myOperator;
  show($("shift-box"), !!mine);
  if (!mine) return;
  skew = info.now - Date.now() / 1000;
  $("shift-name").textContent = info.operator;
  tickShift();
}

function tickShift() {
  const info = snapshot && snapshot.auth && snapshot.auth.shift;
  if (!info) return;
  const elapsed = Date.now() / 1000 + skew - info.started_at;
  $("shift-time").textContent = fmtHMS(elapsed);
  $("shift-ok").textContent = info.ok;
  $("shift-ok").title = `${info.ok} OK · ${info.failed} failed · ${info.skipped} already current`;
  // Same rule as the server: no rate in the first 5 minutes (it would just be noise).
  $("shift-rate").textContent = elapsed >= 300 ? (info.ok / (elapsed / 3600)).toFixed(1) : "—";
}
setInterval(tickShift, 1000);

$("btn-logout").addEventListener("click", async () => {
  try {
    await post("/api/auth/logout");
    await loadAuth();
    api("/api/state").then(renderState).catch(() => {});
  } catch (e) { alert(e.message); }
});

// Keep the shift alive while the operator is actually using the screen (idle timeout).
let lastPing = 0;
function activityPing() {
  const now = Date.now();
  if (myOperator === null || now - lastPing < 30000) return;
  lastPing = now;
  post("/api/auth/ping").catch(() => {});
}
for (const t of ["pointerdown", "keydown"]) document.addEventListener(t, activityPing, { passive: true });

// ---- shift report -----------------------------------------------------------
const ymd = (d) => `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
const fmtWhen = (iso) => (iso ? new Date(iso).toLocaleString([], { dateStyle: "short", timeStyle: "short" }) : "—");
const fmtRate = (v) => (v === null || v === undefined ? "—" : v.toFixed(1));
const fmtHours = (h) => { const m = Math.round(h * 60); return `${Math.floor(m / 60)}h ${String(m % 60).padStart(2, "0")}m`; };

function applyRange() {
  const kind = $("r-range").value;
  const today = new Date();
  const back = { today: 0, week: 6, month: 29 }[kind];
  if (back !== undefined) {
    const from = new Date(today);
    from.setDate(from.getDate() - back);
    $("r-from").value = ymd(from);
    $("r-to").value = ymd(today);
  }
}

function td(text, cls) { return el("td", { class: cls || "" }, text); }

async function loadReport() {
  const qs = new URLSearchParams({ date_from: $("r-from").value, date_to: $("r-to").value });
  $("r-csv").href = "/api/report.csv?" + qs;
  let rep;
  try { rep = await api("/api/report?" + qs); } catch (e) { return; }
  const sum = $("r-summary"), list = $("r-shifts");
  clear(sum); clear(list);
  if (!rep.operators.length) sum.append(el("tr", {}, el("td", { colspan: 7, class: "muted" }, "No shifts in this range.")));
  for (const o of rep.operators)
    sum.append(el("tr", {}, td(o.operator), td(o.shifts, "num"), td(fmtHours(o.hours), "num"), td(o.ok, "num"),
      td(o.failed, "num"), td(o.skipped, "num"), td(fmtRate(o.per_hour), "num")));
  for (const s of rep.shifts)
    list.append(el("tr", {}, td(s.operator), td(fmtWhen(s.started_at)),
      td(s.open ? "on shift now" : fmtWhen(s.ended_at) + (s.end_reason && s.end_reason !== "logout" ? ` (${s.end_reason})` : "")),
      td(fmtHours(s.hours), "num"), td(s.ok, "num"), td(s.failed, "num"), td(s.skipped, "num"), td(fmtRate(s.per_hour), "num")));
}

async function loadTeam() {
  const supervisor = authState && authState.role === "supervisor";
  show($("team"), supervisor);
  $("report-title").textContent = supervisor ? "Shifts & team" : "My shifts";
  $("r-sum-title").textContent = supervisor ? "Output by operator" : "My output";
  if (!supervisor) return;
  let data;
  try { data = await api("/api/operators"); } catch (e) { return; }
  const body = $("team-body");
  clear(body);
  for (const o of data.operators) {
    const self = o.name === myOperator;
    body.append(el("tr", {}, td(o.name + (self ? " (you)" : "")), td(o.role), td(o.active ? "active" : "disabled"),
      el("td", {},
        el("button", { class: "btn small", type: "button", onclick: async () => {
          const pin = prompt(`New PIN for ${o.name} (4 to 8 digits):`);
          if (!pin) return;
          try { await post(`/api/operators/${encodeURIComponent(o.name)}/pin`, { pin }); $("team-msg").textContent = `PIN changed for ${o.name}.`; }
          catch (e) { $("team-msg").textContent = e.message; }
        } }, "Reset PIN"), " ",
        self ? null : el("button", { class: "btn small", type: "button", onclick: async () => {
          try { await post(`/api/operators/${encodeURIComponent(o.name)}/active`, { active: !o.active }); }
          catch (e) { $("team-msg").textContent = e.message; }
          loadTeam(); loadAuth();
        } }, o.active ? "Disable" : "Enable"))));
  }
}

function openReport() {
  show($("report"), true);
  show($("report-backdrop"), true);
  applyRange();
  loadReport();
  loadTeam();
}
function closeReport() { show($("report"), false); show($("report-backdrop"), false); }

$("btn-report").addEventListener("click", openReport);
$("report-close").addEventListener("click", closeReport);
$("report-backdrop").addEventListener("click", closeReport);
$("r-range").addEventListener("change", () => { applyRange(); loadReport(); });
for (const id of ["r-from", "r-to"]) $(id).addEventListener("change", () => { $("r-range").value = "custom"; loadReport(); });
$("team-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  try {
    await post("/api/operators", { name: $("t-name").value, pin: $("t-pin").value, role: $("t-role").value });
    $("team-msg").textContent = `Added ${$("t-name").value.trim()}.`;
    $("t-name").value = ""; $("t-pin").value = "";
    loadTeam(); loadAuth();
  } catch (err) { $("team-msg").textContent = err.message; }
});

// ---------------------------------------------------------------------------
// Wire up buttons and start
// ---------------------------------------------------------------------------
$("btn-plug-new").addEventListener("click", () => simPlug(null));
$("btn-plug-existing").addEventListener("click", () => {
  const mac = $("sim-existing").value;
  if (!mac) { $("sim-msg").textContent = "Pick an existing robot from the list first."; return; }
  simPlug(mac);
});
$("btn-unplug").addEventListener("click", async () => {
  try { await post("/api/sim/unplug"); } catch (e) { $("sim-msg").textContent = e.message; }
});
$("btn-stop").addEventListener("click", emergencyStop);
$("search").addEventListener("input", renderRobots);
for (const id of ["f-version", "f-batch", "f-status", "f-date-field", "f-date-from", "f-date-to"])
  $(id).addEventListener("change", renderRobots);
$("f-clear").addEventListener("click", clearFilters);
$("drawer-close").addEventListener("click", closeDrawer);
$("drawer-backdrop").addEventListener("click", closeDrawer);
document.addEventListener("keydown", (e) => { if (e.key === "Escape") { closeDrawer(); closeReport(); } });

// Operator name: save on Enter or when the field loses focus.
async function saveOperator() {
  const name = $("operator").value.trim();
  if (!name || (snapshot && name === snapshot.operator)) return;
  try { await post("/api/operator", { name }); } catch (e) { appendLog({ level: "warn", msg: "Could not set operator: " + e.message }); }
}
$("operator").addEventListener("keydown", (e) => { if (e.key === "Enter") e.target.blur(); });
$("operator").addEventListener("blur", saveOperator);

renderState({});                                   // draw an empty idle screen immediately
api("/api/state").then(renderState).catch(() => {});
loadAuth();
connect();
