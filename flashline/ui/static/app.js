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
  if (!res.ok) throw new Error((body && body.detail) || `HTTP ${res.status}`);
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
  // Plugging is only sensible while the station is idle; unplug when it says so.
  const state = snapshot && snapshot.state;
  const canPlug = !state || state === "IDLE";
  $("btn-plug-new").disabled = !canPlug;
  $("btn-plug-existing").disabled = !canPlug;
  $("btn-unplug").disabled = canPlug;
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
  renderRobots();
  fillSimDropdown();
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
  const rows = robotData.robots.filter((r) => !q || cols.some((c) => String(r[c] ?? "").toLowerCase().includes(q)));
  $("robot-count").textContent = `(${rows.length}${q ? " of " + robotData.robots.length : ""}) · target v${dash(robotData.target_version)}`;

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
  body.append(kv, el("h2", {}, "Flash history"));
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
  if (ev.type === "state") renderState(ev.data);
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
$("search").addEventListener("input", renderRobots);
$("drawer-close").addEventListener("click", closeDrawer);
$("drawer-backdrop").addEventListener("click", closeDrawer);
document.addEventListener("keydown", (e) => { if (e.key === "Escape") closeDrawer(); });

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
connect();
