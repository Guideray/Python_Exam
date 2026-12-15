/* PyExam admin portal (single page, hash routing).
   Tests and questions are loaded from the server API only (SQLite). Excel uploads stay in
   memory until import; nothing is cached in localStorage or sessionStorage. */
"use strict";

const $ = (id) => document.getElementById(id);
const esc = MD.esc;
const page = () => $("page");
let ME = null;
let refreshTimer = null;

// ---------------------------------------------------------------- helpers
async function api(path, opts = {}) {
  const init = { method: opts.method || "GET", headers: {}, credentials: "same-origin" };
  if (opts.body !== undefined) { init.headers["Content-Type"] = "application/json"; init.body = JSON.stringify(opts.body); }
  const r = await fetch("/admin/api" + path, init);
  if (r.status === 401 && path !== "/login") { showLogin(); throw new Error("Please sign in."); }
  const data = r.headers.get("content-type")?.includes("json") ? await r.json() : await r.text();
  if (!r.ok) throw new Error((data && data.detail) || `Request failed (${r.status})`);
  return data;
}
const GET = (p) => api(p);
const POST = (p, body = {}) => api(p, { method: "POST", body });
const PUT = (p, body = {}) => api(p, { method: "PUT", body });
const DEL = (p) => api(p, { method: "DELETE" });

let toastT;
function toast(msg, kind = "") {
  const t = $("toast"); t.textContent = msg; t.className = "toast " + kind; t.hidden = false;
  clearTimeout(toastT); toastT = setTimeout(() => (t.hidden = true), 3500);
}
const fail = (e) => toast(e.message || String(e), "bad");

function fmtTime(iso) {
  if (!iso) return "";
  const d = new Date(iso);
  return d.toLocaleString(undefined, { day: "2-digit", month: "short", hour: "2-digit", minute: "2-digit", second: "2-digit" });
}
function fmtLeft(sec) {
  const h = Math.floor(sec / 3600), m = Math.floor((sec % 3600) / 60), s = sec % 60;
  return (h ? h + ":" : "") + String(m).padStart(2, "0") + ":" + String(s).padStart(2, "0");
}
const num = (v) => (v === null || v === undefined ? "–" : (+v).toFixed(2).replace(/\.?0+$/, ""));
function scorePill(score, max) {
  if (score === null || score === undefined) return '<span class="pill">–</span>';
  const p = max ? score / max : 0;
  return `<span class="pill ${p >= 0.75 ? "good" : p >= 0.4 ? "part" : "bad"}">${num(score)} / ${num(max)}</span>`;
}
function statusPill(r) {
  if (r.status === "in_progress") return `<span class="pill good"><span class="live-dot"></span>Live · ${fmtLeft(r.remaining_seconds || 0)} left</span>`;
  const map = { submitted: ["Submitted", "blue"], timed_out: ["Time up", "part"], violations: ["Ended: warnings", "bad"], admin: ["Ended by admin", "purple"] };
  const [t, c] = map[r.end_reason] || ["Completed", "blue"];
  return `<span class="pill ${c}">${t}</span>`;
}

function modal(html, wide = false) {
  $("modal-box").className = "modal" + (wide ? " wide" : "");
  $("modal-box").innerHTML = html;
  $("modal").hidden = false;
  return $("modal-box");
}
function closeModal() { $("modal").hidden = true; $("modal-box").innerHTML = ""; }
$("modal").addEventListener("mousedown", (e) => { if (e.target === $("modal")) closeModal(); });
document.addEventListener("keydown", (e) => { if (e.key === "Escape" && !$("modal").hidden) closeModal(); });

function confirmBox(title, text, okLabel = "Confirm", danger = true) {
  return new Promise((resolve) => {
    const box = modal(`<h2>${esc(title)}</h2><p class="muted">${text}</p>
      <div class="modal-actions"><button class="btn ghost" data-x="no">Cancel</button>
      <button class="btn ${danger ? "danger" : "primary"}" data-x="yes">${esc(okLabel)}</button></div>`);
    box.querySelector('[data-x="no"]').onclick = () => { closeModal(); resolve(false); };
    box.querySelector('[data-x="yes"]').onclick = () => { closeModal(); resolve(true); };
  });
}

// Monaco (loaded lazily for code editors and syntax colouring)
let monacoP = null;
function loadMonaco() {
  if (monacoP) return monacoP;
  monacoP = new Promise((resolve) => {
    require.config({ paths: { vs: "/vendor/monaco/vs" } });
    require(["vs/editor/editor.main"], () => {
      monaco.editor.defineTheme("pyexam-dark", { base: "vs-dark", inherit: true, rules: [], colors: { "editor.background": "#1e1e1e" } });
      resolve(window.monaco);
    });
  });
  return monacoP;
}
async function makeEditor(el, value, opts = {}) {
  await loadMonaco();
  return monaco.editor.create(el, {
    value, language: "python", theme: "pyexam-dark", automaticLayout: true, minimap: { enabled: false },
    fontSize: 13.5, fontFamily: "'Cascadia Code', Consolas, monospace", tabSize: 4, insertSpaces: true,
    scrollBeyondLastLine: false, padding: { top: 8 }, ...opts,
  });
}
async function colorizeIn(root) { await loadMonaco(); MD.colorize(root); }
function codeBlock(code) { return `<pre class="code-view md-code" data-lang="python"><code>${esc(code || "")}</code></pre>`; }

// ------------------------------------------------------------------ auth
function showLogin() {
  $("app-view").hidden = true; $("login-view").hidden = false;
  fetch("/admin/api/first-run").then((r) => r.json()).then((d) => ($("first-hint").hidden = !d.default_password)).catch(() => {});
  setTimeout(() => $("lg-user").focus(), 30);
}
$("login-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  $("lg-error").textContent = "";
  try {
    await POST("/login", { username: $("lg-user").value, password: $("lg-pass").value });
    $("lg-pass").value = "";
    await boot();
  } catch (err) { $("lg-error").textContent = err.message; }
});
$("btn-logout").onclick = async () => { await POST("/logout"); showLogin(); };

async function boot() {
  try { ME = await GET("/me"); } catch { return; }
  $("login-view").hidden = true; $("app-view").hidden = false;
  $("me-name").textContent = ME.username;
  $("pw-banner").hidden = !(ME.must_change || ME.exit_password_default);
  route();
}

// ------------------------------------------------------- tables on phones
// Every table scrolls sideways inside its card instead of being cut off, and on a phone (admin.css) each row
// becomes a card whose cells show their column name, taken from the header row into data-label.
function fitTables(root = document) {
  root.querySelectorAll("table.tbl").forEach((t) => {
    if (!t.parentElement.classList.contains("tbl-wrap")) {
      const w = document.createElement("div");
      w.className = "tbl-wrap";
      t.replaceWith(w);
      w.appendChild(t);
    }
    const head = [...t.rows].find((r) => r.querySelector("th"));
    if (head) head.classList.add("tbl-head");
    const labels = [];
    if (head) for (const c of head.cells) for (let i = 0; i < (c.colSpan || 1); i++) labels.push(c.textContent.trim());
    for (const r of t.rows) {
      if (r === head) continue;
      let col = 0;
      for (const c of r.cells) {
        const label = labels[col] || "";
        if (c.dataset.label !== label) c.dataset.label = label;
        col += c.colSpan || 1;
      }
    }
  });
}
let fitQueued = false;
new MutationObserver(() => {
  if (fitQueued) return;
  fitQueued = true;
  requestAnimationFrame(() => { fitQueued = false; fitTables(); });
}).observe(document.body, { childList: true, subtree: true });

// ---------------------------------------------------------------- router
const routes = [
  [/^#?\/?$/, "dashboard", pageDashboard],
  [/^#\/exams$/, "exams", pageExams],
  [/^#\/exams\/(\d+)$/, "exams", pageExam],
  [/^#\/exams\/(\d+)\/questions\/(new-code|new-mcq|\d+)$/, "exams", pageQuestion],
  [/^#\/results$/, "results", pageResultsIndex],
  [/^#\/exams\/(\d+)\/results$/, "results", pageResults],
  [/^#\/attempts\/(\d+)$/, "results", pageAttempt],
  [/^#\/candidates$/, "candidates", pageCandidates],
  [/^#\/candidates\/(\d+)$/, "candidates", pageCandidate],
  [/^#\/settings$/, "settings", pageSettings],
];
let dirty = false;
window.addEventListener("beforeunload", (e) => { if (dirty) { e.preventDefault(); e.returnValue = ""; } });
let lastHash = location.hash;
window.addEventListener("hashchange", async () => {
  if (dirty && !(await confirmBox("Leave without saving?", "Your changes to this question are not saved.", "Leave"))) {
    history.replaceState(null, "", lastHash);
    return;
  }
  dirty = false;
  route();
});
async function route() {
  clearInterval(refreshTimer);
  if (window.monaco) monaco.editor.getEditors().forEach((ed) => ed.dispose()); // free editors of the previous page
  lastHash = location.hash;
  const h = location.hash || "#/";
  for (const [re, nav, fn] of routes) {
    const m = h.match(re);
    if (m) {
      document.querySelectorAll(".sidebar nav a").forEach((a) => a.classList.toggle("active", a.dataset.nav === nav));
      page().innerHTML = '<p class="muted">Loading…</p>';
      try { await fn(...m.slice(1)); } catch (e) { page().innerHTML = `<div class="card"><p class="error">${esc(e.message)}</p></div>`; }
      $("page").parentElement.scrollTop = 0;
      return;
    }
  }
  page().innerHTML = '<div class="card">Page not found. <a href="#/">Go to dashboard</a></div>';
}

// ============================================================= dashboard
async function pageDashboard() {
  const [d, ex] = await Promise.all([GET("/dashboard"), GET("/exams")]);
  const active = ex.exams.filter((e) => e.is_active);
  page().innerHTML = `
    <div class="page-head"><h1>Dashboard</h1><div class="spacer"></div>
      <a class="btn primary" href="#/exams">+ Create a test</a></div>
    <div class="grid4" style="margin-bottom:18px">
      <div class="stat"><b>${d.active_exams}</b><span>Active tests (of ${d.exams})</span></div>
      <div class="stat"><b>${d.live}</b><span><span class="live-dot"></span>Taking a test now</span></div>
      <div class="stat"><b>${d.completed}</b><span>Completed attempts</span></div>
      <div class="stat"><b>${d.candidates}</b><span>Candidates</span></div>
    </div>
    <div class="grid2">
      <div class="card flush"><div class="card-head"><h2>Active tests</h2><div class="spacer"></div><a href="#/exams" class="small">All tests ${ICON("arrow-right")}</a></div>
        ${active.length ? `<table class="tbl">${active.map((e) => `<tr class="click" data-go="#/exams/${e.id}/results">
          <td><b>${esc(e.title)}</b><div class="muted small">${e.question_count} questions · ${num(e.total_points)} points · ${e.duration_minutes} min</div></td>
          <td class="num">${e.live ? `<span class="pill good"><span class="live-dot"></span>${e.live} live</span>` : ""} <span class="pill">${e.attempts} attempts</span></td></tr>`).join("")}</table>`
          : '<div class="empty">No active test. Open a test and switch on <b>Active</b> so candidates can take it.</div>'}
      </div>
      <div class="card flush"><div class="card-head"><h2>Recent attempts</h2></div>
        ${d.recent.length ? `<table class="tbl">${d.recent.map((r) => `<tr class="click" data-go="#/attempts/${r.id}">
          <td><b>${esc(r.name)}</b> <span class="muted small">${esc(r.external_id)}</span><div class="muted small">${esc(r.exam_title)}</div></td>
          <td class="num">${r.status === "in_progress" ? '<span class="pill good"><span class="live-dot"></span>Live</span>' : scorePill(r.score, r.max_score)}</td></tr>`).join("")}</table>`
          : '<div class="empty">No attempts yet.</div>'}
      </div>
    </div>
    <div class="card"><h2>How to run a test</h2>
      <ol class="muted" style="margin:0;padding-left:18px;line-height:1.9">
        <li>Create a test in <a href="#/exams">Tests &amp; questions</a>. Add questions one by one, or fill in the Excel template and import it.</li>
        <li>Switch the test to <b>Active</b> so candidates can see it.</li>
        <li>Candidates open the <b>PyExam</b> app. For other computers in the lab, see <a href="#/settings">Settings › Lab computers</a>.</li>
        <li>Follow progress live in <a href="#/results">Results &amp; live</a> and download the results as Excel when done.</li>
      </ol></div>`;
  bindGo();
}
function bindGo() {
  page().querySelectorAll("[data-go]").forEach((el) => el.addEventListener("click", (e) => {
    if (e.target.closest("button, a, input, label")) return;
    location.hash = el.dataset.go;
  }));
}

// ================================================================= exams
async function pageExams() {
  const { exams } = await GET("/exams");
  page().innerHTML = `
    <div class="page-head"><h1>Tests &amp; questions</h1><div class="spacer"></div>
      <a class="btn ghost" href="/admin/api/excel/template">${ICON("download")}Excel template</a>
      <button class="btn" id="new-from-excel">${ICON("upload")}New test from Excel</button>
      <button class="btn primary" id="new-exam">+ New test</button></div>
    <div class="card flush">
      ${exams.length ? `<table class="tbl"><tr><th>Test</th><th>Status</th><th>When · who</th><th class="num">Questions</th><th class="num">Points</th>
        <th class="num">Duration</th><th class="num">Attempts</th><th></th></tr>
        ${exams.map((e) => `<tr class="click" data-go="#/exams/${e.id}">
          <td><b>${esc(e.title)}</b>${e.access_code ? ' <span class="pill" title="Needs access code">' + ICON("lock") + 'code</span>' : ""}
            <div class="muted small">Updated ${fmtTime(e.updated_at)}</div></td>
          <td><label class="row" style="margin:0"><span class="switch"><input type="checkbox" data-active="${e.id}" ${e.is_active ? "checked" : ""}><span></span></span>
            <span class="small">${e.is_active ? "Active" : "Draft"}</span></label></td>
          <td class="small">${windowPill(e)} ${esc(fmtWindow(e))}<div class="muted">${e.audience === "invited" ? `${e.invite_count} chosen ${e.invite_count === 1 ? "person" : "people"}` : "Everyone"}</div></td>
          <td class="num">${e.question_count}</td><td class="num">${num(e.total_points)}</td>
          <td class="num">${e.duration_minutes} min</td>
          <td class="num">${e.live ? `<span class="pill good">${e.live} live</span> ` : ""}${e.attempts}</td>
          <td class="right nowrap"><a class="btn small" href="#/exams/${e.id}">Edit</a> <a class="btn small" href="#/exams/${e.id}/results">Results</a>
            <button class="icon-btn" data-more="${e.id}" title="More">${ICON("more")}</button></td></tr>`).join("")}</table>`
        : '<div class="empty">No tests yet. Click <b>+ New test</b> to create one.</div>'}
    </div>`;
  bindGo();
  $("new-exam").onclick = newExamDialog;
  $("new-from-excel").onclick = () => excelDialog(null);
  page().querySelectorAll("[data-active]").forEach((cb) => cb.addEventListener("change", async () => {
    try { await POST(`/exams/${cb.dataset.active}/active`, { active: cb.checked }); toast(cb.checked ? "Test is active: candidates can take it" : "Test set to draft", "good"); pageExams(); }
    catch (e) { cb.checked = !cb.checked; fail(e); }
  }));
  page().querySelectorAll("[data-more]").forEach((b) => b.addEventListener("click", () => examMenu(+b.dataset.more, exams.find((x) => x.id === +b.dataset.more))));
}

function examMenu(id, e) {
  const box = modal(`<h2>${esc(e.title)}</h2>
    <div class="row wrap" style="margin-top:12px">
      <button class="btn" data-x="dup">Duplicate</button>
      <a class="btn" href="/admin/api/exams/${id}/export.xlsx">${ICON("download")}Download as Excel</a>
      <button class="btn danger" data-x="del">Delete</button></div>
    <p class="muted small">Tests that already have attempts can't be deleted. Set them to draft instead.</p>
    <div class="modal-actions"><button class="btn ghost" data-x="close">Close</button></div>`);
  box.querySelector('[data-x="close"]').onclick = closeModal;
  box.querySelector('[data-x="dup"]').onclick = async () => {
    try { const r = await POST(`/exams/${id}/duplicate`); closeModal(); toast("Copy created", "good"); location.hash = `#/exams/${r.id}`; } catch (err) { fail(err); }
  };
  box.querySelector('[data-x="del"]').onclick = async () => {
    closeModal();
    if (!(await confirmBox("Delete this test?", `“${esc(e.title)}” and all its questions will be deleted.`, "Delete"))) return;
    try { await DEL(`/exams/${id}`); toast("Deleted", "good"); pageExams(); } catch (err) { fail(err); }
  };
}

function newExamDialog() {
  const box = modal(`<h2>New test</h2>
    <label>Title<input id="ne-title" placeholder="e.g. Python Basics – Batch A"></label>
    <div class="grid2"><label>Duration (minutes)<input id="ne-dur" type="number" value="60" min="1"></label>
    <label>Access code (optional)<input id="ne-code" placeholder="leave empty for none"></label></div>
    <div class="error" id="ne-err"></div>
    <div class="modal-actions"><button class="btn ghost" data-x="no">Cancel</button><button class="btn primary" data-x="ok">Create</button></div>`);
  setTimeout(() => $("ne-title").focus(), 20);
  box.querySelector('[data-x="no"]').onclick = closeModal;
  box.querySelector('[data-x="ok"]').onclick = async () => {
    try {
      const r = await POST("/exams", { title: $("ne-title").value, duration_minutes: +$("ne-dur").value, access_code: $("ne-code").value,
        instructions: DEFAULT_INSTRUCTIONS });
      closeModal(); location.hash = `#/exams/${r.id}`;
    } catch (e) { $("ne-err").textContent = e.message; }
  };
}
const DEFAULT_INSTRUCTIONS = [
  "The test opens full screen and cannot be closed or switched away from until you finish.",
  "For coding questions read input with input() and print the answer with print(). Output must match exactly.",
  "Run executes your code with your own input. Run samples checks the visible examples.",
  "Submit answer saves that version of your code. You can submit many times; your best submitted answer counts.",
  "Every answer is checked against all tests, including hidden ones. In the PyExam app this happens when you finish; on the web, when you submit.",
  "Multiple-choice answers are saved as soon as you pick them.",
  "Your work is saved automatically. When time runs out the test is submitted for you.",
  "Leaving the test window, or trying to (Task View, touchpad swipes, the Windows key, Alt+Tab), counts as a warning. Pasting from outside is blocked.",
];

// ------------------------------------------------------- Excel import
function excelDialog(examId) {
  const forNew = examId === null;
  let fileB64 = null;
  const box = modal(`<h2>${forNew ? "New test from Excel" : "Import questions from Excel"}</h2>
    <ol class="muted" style="padding-left:18px;line-height:1.9;margin:6px 0 14px">
      <li><a href="/admin/api/excel/template">Download the Excel template</a> (it has examples and instructions).</li>
      <li>Fill in your coding questions and MCQs, one per row, and save the file.</li>
      <li>Choose the file below, check the preview, then import.</li></ol>
    ${forNew ? '<label>Test title <span class="muted">(optional, otherwise taken from the file)</span><input id="xl-title"></label>' : ""}
    <label class="btn" style="margin:0 0 12px">${ICON("file-sheet")}Choose Excel file…<input type="file" id="xl-file" accept=".xlsx" hidden></label>
    <span class="muted small" id="xl-name"></span>
    <div id="xl-preview"></div>
    <div class="modal-actions"><button class="btn ghost" data-x="no">Cancel</button>
      <button class="btn primary" data-x="ok" disabled>Import</button></div>`, true);
  const okBtn = box.querySelector('[data-x="ok"]');
  box.querySelector('[data-x="no"]').onclick = closeModal;
  $("xl-file").onchange = async (ev) => {
    const f = ev.target.files[0]; if (!f) return;
    $("xl-name").textContent = f.name;
    okBtn.disabled = true;
    $("xl-preview").innerHTML = '<p class="muted">Reading the file and checking every question…</p>';
    fileB64 = await new Promise((res) => { const r = new FileReader(); r.onload = () => res(r.result); r.readAsDataURL(f); });
    try {
      const pv = await POST("/excel/preview", { file: fileB64 });
      const n = pv.questions.length;
      $("xl-preview").innerHTML = `
        ${pv.errors.length ? `<div class="banner warn" style="border-radius:6px;margin-bottom:10px"><b>${pv.errors.length} row(s) need fixing and will be skipped:</b>
          <ul style="margin:6px 0 0;padding-left:18px">${pv.errors.map((e) => `<li>${esc(e)}</li>`).join("")}</ul></div>` : ""}
        ${n ? `<div class="card flush" style="margin:0"><table class="tbl"><tr><th>#</th><th>Question</th><th>Type</th><th>Details</th><th class="num">Points</th></tr>
          ${pv.questions.map((q, i) => `<tr><td class="muted">${i + 1}</td><td><b>${esc(q.title)}</b></td>
            <td><span class="pill ${q.type === "code" ? "blue" : "purple"}">${q.type === "code" ? "Coding" : "MCQ"}</span></td>
            <td class="muted small">${q.type === "code"
              ? `${q.tests} tests (${q.hidden} hidden)${q.filled ? ` · ${q.filled} output(s) filled from your solution` : ""}${q.has_reference ? " · solution checked" : ""}`
              : `${q.options} options · correct: ${esc(q.correct)}${q.negative_points ? ` · −${num(q.negative_points)} if wrong` : ""}`}</td>
            <td class="num">${num(q.points)}</td></tr>`).join("")}</table></div>`
          : '<p class="error">No questions could be read from this file.</p>'}`;
      if (forNew && pv.settings.title && !$("xl-title").value) $("xl-title").placeholder = pv.settings.title;
      okBtn.textContent = `Import ${n} question${n === 1 ? "" : "s"}`;
      okBtn.disabled = !n;
    } catch (e) { $("xl-preview").innerHTML = `<p class="error">${esc(e.message)}</p>`; }
  };
  okBtn.onclick = async () => {
    okBtn.disabled = true; okBtn.textContent = "Importing…";
    try {
      const r = forNew
        ? await POST("/excel/new-test", { file: fileB64, title: $("xl-title").value })
        : await POST(`/exams/${examId}/excel/import`, { file: fileB64 });
      closeModal();
      fileB64 = null;
      toast(`${r.added} question(s) imported${r.errors.length ? `, ${r.errors.length} skipped` : ""}`, "good");
      if (forNew) location.hash = `#/exams/${r.id}`; else pageExam(examId);
    } catch (e) { okBtn.disabled = false; okBtn.textContent = "Import"; fail(e); }
  };
}

// ------------------------------------------------------------- one exam
// date/time inputs show this computer's local time; the server keeps UTC
function toLocalInput(iso) {
  if (!iso) return "";
  const d = new Date(iso), p = (n) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}T${p(d.getHours())}:${p(d.getMinutes())}`;
}
const fromLocalInput = (v) => (v ? new Date(v).toISOString() : "");
function fmtWindow(e) {
  const f = (iso) => new Date(iso).toLocaleString([], { weekday: "short", day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" });
  if (e.starts_at && e.ends_at) {
    const a = new Date(e.starts_at), b = new Date(e.ends_at);
    return a.toDateString() === b.toDateString()
      ? `${f(e.starts_at)} – ${b.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })}` : `${f(e.starts_at)} – ${f(e.ends_at)}`;
  }
  if (e.starts_at) return `From ${f(e.starts_at)}`;
  if (e.ends_at) return `Until ${f(e.ends_at)}`;
  return "Any time";
}
function windowPill(e) {
  const now = Date.now();
  if ("is_active" in e && !e.is_active && (e.starts_at || e.ends_at)) {
    return '<span class="pill" title="Candidates do not see a draft. Switch it to Active and they see it in their list with its schedule.">Draft · not shown</span>';
  }
  if (e.starts_at && now < Date.parse(e.starts_at)) return '<span class="pill part">Scheduled</span>';
  if (e.ends_at && now >= Date.parse(e.ends_at)) return '<span class="pill">Closed</span>';
  return e.starts_at || e.ends_at ? '<span class="pill good">Open now</span>' : "";
}

async function pageExam(id) {
  const [e, { candidates: people }] = await Promise.all([GET(`/exams/${id}`), GET("/candidates")]);
  const invited = new Set(e.invites);
  const registered = new Set(people.map((p) => (p.email || "").toLowerCase()));
  const qCount = e.questions.length;
  page().innerHTML = `
    <div class="crumbs"><a href="#/exams">Tests</a> › ${esc(e.title)}</div>
    <div class="page-head"><h1>${esc(e.title)}</h1>
      <label class="row" style="margin:0 0 0 8px"><span class="switch"><input type="checkbox" id="ex-active" ${e.is_active ? "checked" : ""}><span></span></span>
        <span>${e.is_active ? '<span class="pill good">Active: candidates can take it</span>' : '<span class="pill">Draft: hidden from candidates</span>'}</span></label>
      <div class="spacer"></div>
      <a class="btn" href="#/exams/${id}/results">Results (${e.attempts})</a>
      <a class="btn" href="/admin/api/exams/${id}/export.xlsx">${ICON("download")}Download as Excel</a></div>
    ${e.attempts ? `<div class="banner warn" style="margin:-6px 0 16px;border-radius:6px">${e.attempts} candidate(s) have already started this test. Changes to questions apply to them immediately.</div>` : ""}

    <div class="card flush">
      <div class="card-head"><h2>Questions</h2><span class="muted small">${qCount} questions · ${num(e.total_points)} points</span><div class="spacer"></div>
        <button class="btn small" id="xl-import">${ICON("upload")}Import from Excel</button>
        <a class="btn primary small" href="#/exams/${id}/questions/new-code">+ Coding question</a>
        <a class="btn primary small" href="#/exams/${id}/questions/new-mcq">+ Multiple choice</a></div>
      ${qCount ? e.questions.map((q, i) => `
        <div class="qrow">
          <div class="order-btns"><button class="icon-btn" data-up="${i}" ${i === 0 ? "disabled" : ""} title="Move up">${ICON("chevron-up")}</button><button class="icon-btn" data-down="${i}" ${i === qCount - 1 ? "disabled" : ""} title="Move down">${ICON("chevron-down")}</button></div>
          <div class="qn">${i + 1}</div>
          <div class="qt"><b>${esc(q.title)}</b>
            <div class="muted">${q.type === "code"
              ? `${q.tests.length} tests (${q.tests.filter((t) => t.hidden).length} hidden)${q.reference_solution.trim() ? " · reference solution added" : ""}`
              : `${q.options.length} options · ${q.multiple ? "multiple answers" : "single answer"}${q.negative_points ? ` · −${num(q.negative_points)} if wrong` : ""}`}</div></div>
          <span class="pill ${q.type === "code" ? "blue" : "purple"}">${q.type === "code" ? "Coding" : "MCQ"}</span>
          <span class="pill">${num(q.points)} pts</span>
          <a class="btn small" href="#/exams/${id}/questions/${q.id}">Edit</a>
          <button class="icon-btn" data-delq="${q.id}" title="Delete">${ICON("trash")}</button>
        </div>`).join("") : '<div class="empty">No questions yet. Add a coding question or a multiple-choice question.</div>'}
    </div>

    <div class="card"><h2>Schedule and who can take it</h2>
      <div class="grid3">
        <label>Opens at <span class="muted">(optional)</span><input id="s-start" type="datetime-local" value="${toLocalInput(e.starts_at)}"></label>
        <label>Closes at <span class="muted">(optional)</span><input id="s-end" type="datetime-local" value="${toLocalInput(e.ends_at)}"></label>
        <p class="muted small" style="margin:-4px 0 10px">Once the test is <b>Active</b>, candidates see it in their list right away, with its date and time and a countdown; the Start button turns on at the opening time.</p>
        <div class="muted small" style="align-self:center">Candidates see the test in advance and can start it only between these times.
          A test still running at closing time is submitted then. Leave both empty for any time.</div>
      </div>
      <div class="row wrap" style="gap:26px;margin:4px 0 12px">
        <label class="check"><input type="radio" name="aud" value="everyone" ${e.audience !== "invited" ? "checked" : ""}> Everyone</label>
        <label class="check"><input type="radio" name="aud" value="invited" ${e.audience === "invited" ? "checked" : ""}> Only chosen people</label>
      </div>
      <div id="aud-box" ${e.audience === "invited" ? "" : "hidden"}>
        <div class="row" style="margin-bottom:8px"><input id="aud-filter" placeholder="Search people…" style="max-width:280px;margin:0">
          <span class="muted small" id="aud-count"></span><div class="spacer"></div>
          <button class="btn small ghost" id="aud-all">Select all</button><button class="btn small ghost" id="aud-none">Clear</button></div>
        <div class="people-pick" id="aud-list">${people.filter((p) => p.email).map((p) => `
          <label class="check person" data-q="${esc((p.name + " " + p.email).toLowerCase())}"><input type="checkbox" value="${esc(p.email)}" ${invited.has(p.email.toLowerCase()) ? "checked" : ""}>
            <span><b>${esc(p.name)}</b><small>${esc(p.email)}</small></span></label>`).join("")
          || '<div class="muted small" style="padding:10px">Nobody has registered yet. Add emails below, or add people on the Candidates page.</div>'}</div>
        <label style="margin-top:10px">Other emails <span class="muted">(people who have not installed PyExam yet; comma or new line between them)</span>
          <textarea id="aud-extra" rows="2">${esc(e.invites.filter((m) => !registered.has(m)).join("\n"))}</textarea></label>
      </div>
      <div class="row"><div class="error" id="w-err"></div><div class="spacer"></div><button class="btn primary" id="w-save">Save schedule</button></div>
    </div>

    <div class="card"><h2>Test settings</h2>
      <div class="grid2">
        <label>Title<input id="s-title" value="${esc(e.title)}"></label>
        <label>Access code <span class="muted">(optional, candidates must type it)</span><input id="s-code" value="${esc(e.access_code)}"></label>
      </div>
      <label>Description <span class="muted">(shown on the sign-in page)</span><input id="s-desc" value="${esc(e.description)}"></label>
      <div class="grid4">
        <label>Duration (minutes)<input id="s-dur" type="number" min="1" value="${e.duration_minutes}"></label>
        <label>Run time limit (seconds)<input id="s-to" type="number" min="1" max="60" step="0.5" value="${e.run_timeout}"></label>
        <label>End test after N warnings <span class="muted">(0 = never)</span><input id="s-maxv" type="number" min="0" value="${e.max_violations}"></label>
        <div></div>
      </div>
      <div class="row wrap" style="gap:26px;margin-bottom:14px">
        <label class="check"><input type="checkbox" id="s-show" ${e.show_score ? "checked" : ""}> Show score to candidate at the end</label>
        <label class="check"><input type="checkbox" id="s-paste" ${e.block_paste ? "checked" : ""}> Block pasting text from outside</label>
        <label class="check"><input type="checkbox" id="s-shuffle" ${e.shuffle_questions ? "checked" : ""}> Shuffle question order per candidate</label>
      </div>
      <label>Instructions <span class="muted">(one per line, shown before the test starts)</span>
        <textarea id="s-instr" rows="7">${esc(e.instructions.join("\n"))}</textarea></label>
      <div class="row"><div class="error" id="s-err"></div><div class="spacer"></div><button class="btn primary" id="s-save">Save settings</button></div>
    </div>`;

  $("xl-import").onclick = () => excelDialog(+id);
  $("ex-active").onchange = async (ev) => {
    try { await POST(`/exams/${id}/active`, { active: ev.target.checked }); toast(ev.target.checked ? "Test is active" : "Test set to draft", "good"); pageExam(id); }
    catch (err) { ev.target.checked = !ev.target.checked; fail(err); }
  };
  const audience = () => page().querySelector('input[name="aud"]:checked').value;
  const pickCount = () => {
    const n = page().querySelectorAll("#aud-list input:checked").length;
    const extra = $("aud-extra").value.split(/[\s,;]+/).filter(Boolean).length;
    $("aud-count").textContent = `${n + extra} chosen`;
  };
  page().querySelectorAll('input[name="aud"]').forEach((r) => (r.onchange = () => ($("aud-box").hidden = audience() !== "invited")));
  $("aud-filter").oninput = () => {
    const f = $("aud-filter").value.toLowerCase();
    page().querySelectorAll("#aud-list .person").forEach((l) => (l.hidden = !!f && !l.dataset.q.includes(f)));
  };
  $("aud-all").onclick = () => { page().querySelectorAll("#aud-list .person:not([hidden]) input").forEach((c) => (c.checked = true)); pickCount(); };
  $("aud-none").onclick = () => { page().querySelectorAll("#aud-list input").forEach((c) => (c.checked = false)); pickCount(); };
  $("aud-list").onchange = pickCount; $("aud-extra").oninput = pickCount; pickCount();

  const saveAll = async (errEl, what) => {
    errEl.textContent = "";
    const invites = [...page().querySelectorAll("#aud-list input:checked")].map((c) => c.value)
      .concat($("aud-extra").value.split(/[\s,;]+/).filter(Boolean));
    if (audience() === "invited" && !invites.length) return (errEl.textContent = "Choose at least one person, or select Everyone.");
    try {
      await PUT(`/exams/${id}`, {
        title: $("s-title").value, access_code: $("s-code").value, description: $("s-desc").value,
        duration_minutes: +$("s-dur").value, run_timeout: +$("s-to").value, max_violations: +$("s-maxv").value,
        show_score: $("s-show").checked, block_paste: $("s-paste").checked, shuffle_questions: $("s-shuffle").checked,
        instructions: $("s-instr").value, is_active: e.is_active,
        starts_at: fromLocalInput($("s-start").value), ends_at: fromLocalInput($("s-end").value),
        audience: audience(), invites,
      });
      toast(what + " saved", "good"); pageExam(id);
    } catch (err) { errEl.textContent = err.message; }
  };
  $("s-save").onclick = () => saveAll($("s-err"), "Settings");
  $("w-save").onclick = () => saveAll($("w-err"), "Schedule");
  const ids = e.questions.map((q) => q.id);
  const move = async (i, d) => {
    [ids[i], ids[i + d]] = [ids[i + d], ids[i]];
    try { await POST(`/exams/${id}/reorder`, { ids }); pageExam(id); } catch (err) { fail(err); }
  };
  page().querySelectorAll("[data-up]").forEach((b) => (b.onclick = () => move(+b.dataset.up, -1)));
  page().querySelectorAll("[data-down]").forEach((b) => (b.onclick = () => move(+b.dataset.down, 1)));
  page().querySelectorAll("[data-delq]").forEach((b) => (b.onclick = async () => {
    const q = e.questions.find((x) => x.id === +b.dataset.delq);
    if (!(await confirmBox("Delete question?", `“${esc(q.title)}” will be removed from this test.`, "Delete"))) return;
    try { await DEL(`/exams/${id}/questions/${q.id}`); toast("Question deleted", "good"); pageExam(id); } catch (err) { fail(err); }
  }));
}

// ------------------------------------------------------- question editor
async function pageQuestion(examId, which) {
  const exam = await GET(`/exams/${examId}`);
  const isNew = which.startsWith("new-");
  let q = isNew
    ? (which === "new-code"
      ? { type: "code", title: "", body: "", points: 10, starter_code: "", reference_solution: "", tests: [{ input: "", expected: "", hidden: false }] }
      : { type: "mcq", title: "", body: "", points: 5, options: ["", "", "", ""], correct: [], multiple: false, negative_points: 0 })
    : exam.questions.find((x) => x.id === +which);
  if (!q) throw new Error("Question not found.");
  q = JSON.parse(JSON.stringify(q));
  const code = q.type === "code";

  page().innerHTML = `
    <div class="crumbs"><a href="#/exams">Tests</a> › <a href="#/exams/${examId}">${esc(exam.title)}</a> › ${isNew ? "New question" : esc(q.title)}</div>
    <div class="page-head"><h1>${isNew ? "New" : "Edit"} ${code ? "coding question" : "multiple-choice question"}</h1></div>
    <div class="card">
      <div class="grid4">
        <label style="grid-column:span 3">Title<input id="q-title" value="${esc(q.title)}" placeholder="${code ? "e.g. Sum of two numbers" : "e.g. Output of a list slice"}"></label>
        <label>Points<input id="q-points" type="number" min="0.5" step="0.5" value="${q.points}"></label>
      </div>
      <div class="md-split">
        <label>Question text <span class="muted">(Markdown: **bold**, \`code\`, \`\`\`code blocks\`\`\`, - lists)</span>
          <textarea id="q-body" placeholder="Describe the task. For coding questions explain the input and output format.">${esc(q.body)}</textarea></label>
        <label>Preview<div class="md-preview md" id="q-preview"></div></label>
      </div>
    </div>
    ${code ? codeEditorHtml() : mcqEditorHtml()}
    <div class="sticky-actions"><div class="error" id="q-err" style="margin-right:auto;align-self:center"></div>
      <a class="btn ghost" href="#/exams/${examId}">Cancel</a>
      <button class="btn primary" id="q-save">${isNew ? "Add question" : "Save question"}</button></div>`;

  const preview = () => { $("q-preview").innerHTML = MD.render($("q-body").value) || '<p class="muted">Nothing to preview.</p>'; colorizeIn($("q-preview")); };
  $("q-body").addEventListener("input", () => { preview(); dirty = true; });
  ["q-title", "q-points"].forEach((i) => $(i).addEventListener("input", () => (dirty = true)));
  preview();

  let getExtra;
  if (code) getExtra = await setupCodeEditor(q, exam);
  else getExtra = setupMcqEditor(q);

  $("q-save").onclick = async () => {
    $("q-err").textContent = "";
    const body = { type: q.type, title: $("q-title").value, points: +$("q-points").value, body: $("q-body").value, ...getExtra() };
    const blank = (body.tests || []).filter((t) => t.input.trim() && !t.expected.trim()).length;
    if (blank && !(await confirmBox("Empty expected output", `${blank} test(s) have an input but no expected output, so they only pass if the program prints nothing. Use <b>Fill expected from reference</b> to fill them in. Save anyway?`, "Save anyway", false))) return;
    try {
      if (isNew) await POST(`/exams/${examId}/questions`, body);
      else await PUT(`/exams/${examId}/questions/${q.id}`, body);
      dirty = false;
      toast("Question saved", "good");
      location.hash = `#/exams/${examId}`;
    } catch (e) { $("q-err").textContent = e.message; }
  };
}

function codeEditorHtml() {
  return `
    <div class="grid2">
      <div class="card"><h2>Starter code</h2><p class="muted small" style="margin:-8px 0 6px">What the candidate sees in the editor at the start.</p>
        <div class="editor-box" id="ed-starter"></div></div>
      <div class="card"><h2>Reference solution <span class="muted small">(private, never shown to candidates)</span></h2>
        <p class="muted small" style="margin:-8px 0 6px">Used to fill in expected outputs and to check your test cases.</p>
        <div class="editor-box" id="ed-ref"></div>
        <div class="row" style="margin-top:8px"><textarea id="ref-stdin" class="code" rows="2" placeholder="Input for a quick run (one value per line)" style="margin:0;min-height:38px;resize:vertical"></textarea>
          <button class="btn small" id="ref-run">${ICON("play")}Run</button></div>
        <div class="run-out" id="ref-out" hidden></div></div>
    </div>
    <div class="card flush">
      <div class="card-head"><h2 style="white-space:nowrap">Test cases</h2><span class="muted small">Output is compared line by line, ignoring trailing spaces. Hidden tests are only used on submit.</span>
        <div class="spacer"></div>
        <button class="btn small" id="t-fill" title="Run the reference solution on every input and fill Expected output">${ICON("refresh")}Fill expected from reference</button>
        <button class="btn small" id="t-check">${ICON("check-circle")}Check reference</button>
        <button class="btn small primary" id="t-add">+ Add test</button></div>
      <table class="tbl tests-tbl"><thead><tr><th>#</th><th>Input</th><th>Expected output</th><th>Hidden</th><th></th><th></th></tr></thead>
        <tbody id="t-body"></tbody></table>
    </div>`;
}

async function setupCodeEditor(q, exam) {
  const timeout = exam.run_timeout || 5;
  const starter = await makeEditor($("ed-starter"), q.starter_code);
  const ref = await makeEditor($("ed-ref"), q.reference_solution);
  starter.onDidChangeModelContent(() => (dirty = true));
  ref.onDidChangeModelContent(() => (dirty = true));
  let tests = q.tests.map((t) => ({ ...t, mark: "" }));

  const draw = () => {
    $("t-body").innerHTML = tests.map((t, i) => `<tr>
      <td class="muted">${i + 1}</td>
      <td><textarea data-i="${i}" data-k="input" rows="2">${esc(t.input)}</textarea></td>
      <td><textarea data-i="${i}" data-k="expected" rows="2">${esc(t.expected)}</textarea></td>
      <td><label class="check" style="margin:8px 0 0"><input type="checkbox" data-i="${i}" data-k="hidden" ${t.hidden ? "checked" : ""}></label></td>
      <td class="mark">${t.mark === "ok" ? '<span class="ok" title="Reference passes">' + ICON("check-circle") + '</span>' : t.mark ? `<span class="no" title="${esc(t.mark)}">${ICON("x-circle")}</span>` : ""}</td>
      <td><button class="icon-btn" data-del="${i}" title="Remove">${ICON("x")}</button></td></tr>`).join("")
      || '<tr><td colspan="6" class="empty">No tests. Add at least one.</td></tr>';
    $("t-body").querySelectorAll("textarea").forEach((ta) => ta.addEventListener("input", () => { tests[+ta.dataset.i][ta.dataset.k] = ta.value; dirty = true; }));
    $("t-body").querySelectorAll("input[type=checkbox]").forEach((cb) => cb.addEventListener("change", () => { tests[+cb.dataset.i].hidden = cb.checked; dirty = true; }));
    $("t-body").querySelectorAll("[data-del]").forEach((b) => (b.onclick = () => { tests.splice(+b.dataset.del, 1); dirty = true; draw(); }));
  };
  draw();

  $("t-add").onclick = () => { tests.push({ input: "", expected: "", hidden: tests.length >= 2, mark: "" }); dirty = true; draw(); };
  $("ref-run").onclick = async () => {
    const out = $("ref-out"); out.hidden = false; out.textContent = "Running…";
    try {
      const r = await POST("/tools/run", { code: ref.getValue(), stdin: $("ref-stdin").value, timeout });
      out.innerHTML = esc(r.stdout) + (r.stderr ? `<span class="out-err">${esc(r.stderr)}</span>` : "") +
        `\n<span class="muted">${r.timed_out ? "Stopped: took too long" : r.exit_code === 0 ? "Finished" : "Ended with an error"} · ${r.duration_ms} ms</span>`;
    } catch (e) { out.textContent = e.message; }
  };
  $("t-fill").onclick = async () => {
    if (!ref.getValue().trim()) return toast("Write the reference solution first.", "bad");
    if (!tests.length) return toast("Add test inputs first.", "bad");
    const filled = tests.filter((t) => t.expected.trim()).length;
    if (filled && !(await confirmBox("Overwrite expected outputs?", `${filled} test(s) already have an expected output. They will be replaced by the reference solution's output.`, "Overwrite", false))) return;
    try {
      const { results } = await POST("/tools/outputs", { code: ref.getValue(), inputs: tests.map((t) => t.input), timeout });
      let errors = 0;
      results.forEach((r, i) => {
        if (r.exit_code === 0) { tests[i].expected = r.stdout.replace(/\s+$/, ""); tests[i].mark = "ok"; }
        else { errors++; tests[i].mark = r.timed_out ? "timed out" : (r.stderr.trim().split("\n").pop() || "error"); }
      });
      dirty = true; draw();
      toast(errors ? `${errors} input(s) made the reference solution fail. Check the rows marked in red.` : "Expected outputs filled in", errors ? "bad" : "good");
    } catch (e) { fail(e); }
  };
  $("t-check").onclick = async () => {
    if (!ref.getValue().trim()) return toast("Write the reference solution first.", "bad");
    try {
      const g = await POST("/tools/grade", { code: ref.getValue(), tests, timeout });
      g.results.forEach((r, i) => (tests[i].mark = r.passed ? "ok" : (r.timed_out ? "timed out" : `got: ${(r.actual || r.stderr || "").slice(0, 200)}`)));
      draw();
      toast(`Reference solution passes ${g.passed} / ${g.total} tests`, g.passed === g.total ? "good" : "bad");
    } catch (e) { fail(e); }
  };
  return () => ({ starter_code: starter.getValue(), reference_solution: ref.getValue(),
    tests: tests.map(({ input, expected, hidden }) => ({ input, expected, hidden })) });
}

function mcqEditorHtml() {
  return `<div class="card"><div class="row" style="margin-bottom:12px"><h2 style="margin:0">Options</h2><div class="spacer"></div>
      <label class="check" style="margin:0"><input type="checkbox" id="m-multi"> More than one answer is correct (checkboxes)</label></div>
    <p class="muted small" style="margin-top:-4px">Click the circle or box to mark the correct answer${""}.</p>
    <div id="m-opts"></div>
    <div class="row"><button class="btn small" id="m-add">+ Add option</button><div class="spacer"></div>
      <label style="margin:0;width:260px">Points deducted for a wrong answer<input id="m-neg" type="number" min="0" step="0.5"></label></div>
    <p class="muted small">Scoring: full points only if the chosen answers exactly match the correct ones. No answer = 0 points.</p></div>`;
}

function setupMcqEditor(q) {
  let opts = q.options.slice();
  let correct = new Set(q.correct);
  $("m-multi").checked = q.multiple;
  $("m-neg").value = q.negative_points || 0;
  const L = "ABCDEFGH";
  const draw = () => {
    const multi = $("m-multi").checked;
    $("m-opts").innerHTML = opts.map((o, i) => `<div class="opt-row ${correct.has(i) ? "correct" : ""}">
      <input type="${multi ? "checkbox" : "radio"}" name="mc" data-c="${i}" ${correct.has(i) ? "checked" : ""} title="Correct answer">
      <span class="letter">${L[i]}</span>
      <input type="text" data-o="${i}" value="${esc(o)}" placeholder="Option ${L[i]}">
      <button class="icon-btn" data-rm="${i}" ${opts.length <= 2 ? "disabled" : ""} title="Remove">${ICON("x")}</button></div>`).join("");
    $("m-opts").querySelectorAll("[data-o]").forEach((inp) => inp.addEventListener("input", () => { opts[+inp.dataset.o] = inp.value; dirty = true; }));
    $("m-opts").querySelectorAll("[data-c]").forEach((c) => c.addEventListener("change", () => {
      const i = +c.dataset.c;
      if (!multi) correct = new Set([i]); else c.checked ? correct.add(i) : correct.delete(i);
      dirty = true; draw();
    }));
    $("m-opts").querySelectorAll("[data-rm]").forEach((b) => (b.onclick = () => {
      const i = +b.dataset.rm;
      opts.splice(i, 1);
      correct = new Set([...correct].filter((c) => c !== i).map((c) => (c > i ? c - 1 : c)));
      dirty = true; draw();
    }));
    $("m-add").disabled = opts.length >= 8;
  };
  $("m-multi").onchange = () => { if (!$("m-multi").checked && correct.size > 1) correct = new Set([Math.min(...correct)]); dirty = true; draw(); };
  $("m-add").onclick = () => { opts.push(""); dirty = true; draw(); };
  $("m-neg").addEventListener("input", () => (dirty = true));
  draw();
  return () => ({ options: opts, correct: [...correct], multiple: $("m-multi").checked, negative_points: +$("m-neg").value || 0 });
}

// =============================================================== results
async function pageResultsIndex() {
  const { exams } = await GET("/exams");
  page().innerHTML = `<div class="page-head"><h1>Results &amp; live monitoring</h1></div>
    <div class="card flush">${exams.length ? `<table class="tbl"><tr><th>Test</th><th>Status</th><th class="num">Live now</th><th class="num">Attempts</th><th></th></tr>
      ${exams.map((e) => `<tr class="click" data-go="#/exams/${e.id}/results"><td><b>${esc(e.title)}</b></td>
        <td>${e.is_active ? '<span class="pill good">Active</span>' : '<span class="pill">Draft</span>'}</td>
        <td class="num">${e.live ? `<span class="pill good"><span class="live-dot"></span>${e.live}</span>` : "0"}</td>
        <td class="num">${e.attempts}</td><td class="right"><a class="btn small" href="#/exams/${e.id}/results">Open</a></td></tr>`).join("")}</table>`
      : '<div class="empty">No tests yet.</div>'}</div>`;
  bindGo();
}

async function pageResults(examId) {
  let sortKey = "external_id", sortDir = 1, filter = "";
  const draw = async () => {
    const { exam, rows } = await GET(`/exams/${examId}/results`);
    const done = rows.filter((r) => r.status === "completed");
    const scores = done.map((r) => r.score);
    const avg = scores.length ? scores.reduce((a, b) => a + b, 0) / scores.length : null;
    const live = rows.filter((r) => r.status === "in_progress").length;
    const shown = rows
      .filter((r) => !filter || (r.name + " " + r.external_id + " " + (r.machine || "")).toLowerCase().includes(filter))
      .sort((a, b) => ((a[sortKey] ?? -1) > (b[sortKey] ?? -1) ? 1 : (a[sortKey] ?? -1) < (b[sortKey] ?? -1) ? -1 : 0) * sortDir);
    const th = (k, label, cls = "") => `<th class="${cls}" data-sort="${k}" style="cursor:pointer">${label}${sortKey === k ? (sortDir > 0 ? ICON("chevron-up", "sort") : ICON("chevron-down", "sort")) : ""}</th>`;
    page().innerHTML = `
      <div class="crumbs"><a href="#/results">Results</a> › ${esc(exam.title)}</div>
      <div class="page-head"><h1>${esc(exam.title)}</h1>
        ${exam.is_active ? '<span class="pill good">Active</span>' : '<span class="pill">Draft</span>'}
        <div class="spacer"></div><span class="muted small">Refreshes every 5 s</span>
        <a class="btn" href="#/exams/${examId}">Edit test</a>
        <a class="btn primary" href="/admin/api/exams/${examId}/results.xlsx">${ICON("download")}Download results (Excel)</a></div>
      <div class="grid4" style="margin-bottom:18px">
        <div class="stat"><b>${live}</b><span><span class="live-dot"></span>Taking it now</span></div>
        <div class="stat"><b>${done.length}</b><span>Completed</span></div>
        <div class="stat"><b>${avg === null ? "–" : num(avg)}</b><span>Average score (of ${num(exam.total_points)})</span></div>
        <div class="stat"><b>${scores.length ? num(Math.max(...scores)) : "–"}</b><span>Highest score</span></div>
      </div>
      <div class="card flush">
        <div class="card-head"><input id="r-filter" placeholder="Search name, ID or machine…" value="${esc(filter)}" style="max-width:320px;margin:0"></div>
        ${shown.length ? `<table class="tbl"><tr>${th("external_id", "ID")}${th("name", "Name")}<th>Status</th>${th("score", "Score", "num")}${th("percent", "%", "num")}
          ${th("warnings", "Warnings", "num")}${th("runs", "Runs", "num")}${th("started_at", "Started")}${th("machine", "Machine")}<th></th></tr>
          ${shown.map((r) => `<tr class="click" data-go="#/attempts/${r.id}">
            <td class="mono">${esc(r.external_id)}</td><td><b>${esc(r.name)}</b></td><td>${statusPill(r)}</td>
            <td class="num">${r.status === "completed" ? scorePill(r.score, r.max_score) : "–"}</td>
            <td class="num">${r.percent ?? "–"}</td>
            <td class="num">${r.warnings ? `<span class="pill bad">${r.warnings}</span>` : "0"}</td>
            <td class="num">${r.runs}</td><td class="nowrap">${fmtTime(r.started_at)}</td>
            <td class="muted small">${esc(r.machine || "")}<br>${esc(r.ip || "")}</td>
            <td class="right"><a class="btn small" href="#/attempts/${r.id}">View</a></td></tr>`).join("")}</table>`
          : `<div class="empty">${rows.length ? "No match." : "Nobody has started this test yet."}</div>`}
      </div>`;
    bindGo();
    const f = $("r-filter");
    f.oninput = () => { filter = f.value.toLowerCase(); clearTimeout(f._t); f._t = setTimeout(() => draw().then(() => { $("r-filter").focus(); const v = $("r-filter"); v.setSelectionRange(v.value.length, v.value.length); }), 250); };
    page().querySelectorAll("[data-sort]").forEach((h) => (h.onclick = () => { const k = h.dataset.sort; sortDir = sortKey === k ? -sortDir : 1; sortKey = k; draw(); }));
  };
  await draw();
  refreshTimer = setInterval(() => { if ($("modal").hidden && document.activeElement?.id !== "r-filter") draw().catch(() => {}); }, 5000);
}

// --------------------------------------------------------- attempt detail
async function pageAttempt(sid) {
  const d = await GET(`/sessions/${sid}`);
  // Older records sent from the PC kept the real time inside the text, "… (at 2026-…+00:00)": show it as the time.
  for (const e of d.events) {
    const m = /\s*\(at ([^)]*)\)\s*$/.exec(e.detail || "");
    if (m) { e.detail = e.detail.slice(0, m.index); if (!isNaN(new Date(m[1]))) e.created_at = m[1]; }
  }
  d.events.sort((a, b) => new Date(a.created_at) - new Date(b.created_at));
  const s = d.session;
  const live = s.status === "in_progress";
  const warnTypes = new Set(["focus_lost", "escape_attempt"]);
  const warnings = d.events.filter((e) => warnTypes.has(e.type));
  const WARN_LABEL = { focus_lost: "Left the test window", escape_attempt: "Tried to leave the test" };
  const kinds = {};
  for (const w of warnings) kinds[WARN_LABEL[w.type]] = (kinds[WARN_LABEL[w.type]] || 0) + 1;
  const attempts = d.events.filter((e) => e.type === "blocked_shortcut").length;
  const L = "ABCDEFGH";
  page().innerHTML = `
    <div class="crumbs"><a href="#/results">Results</a> › <a href="#/exams/${s.exam_id}/results">${esc(s.exam_title)}</a> › ${esc(s.name)}</div>
    <div class="page-head"><h1>${esc(s.name)} <span class="muted mono" style="font-size:15px">${esc(s.external_id)}</span></h1>
      ${statusPill(s)}${s.archived ? ' <span class="pill">Reset (archived)</span>' : ""}<div class="spacer"></div>
      ${live ? '<button class="btn" id="a-extend">+ Add time</button><button class="btn danger" id="a-end">End now</button>' : ""}
      ${!s.archived ? '<button class="btn danger" id="a-reset">Allow retake</button>' : ""}</div>
    <div class="grid4" style="margin-bottom:18px">
      <div class="stat"><b>${s.score === null ? "–" : num(s.score)}</b><span>Score of ${num(s.max_score)}</span></div>
      <div class="stat"><b style="${d.warnings ? "color:var(--red)" : ""}">${d.warnings}</b><span>Warnings${
        Object.keys(kinds).length ? " · " + Object.entries(kinds).map(([k, n]) => `${esc(k.toLowerCase())} ${n}`).join(" · ") : ""}</span></div>
      <div class="stat"><b>${d.runs.length}</b><span>Runs &amp; submissions</span></div>
      <div class="stat stat-times"><b style="font-size:15px;line-height:1.9">${fmtTime(s.started_at)}<br>${s.ended_at ? fmtTime(s.ended_at) : (live ? fmtLeft(s.remaining_seconds) + " left" : "")}</b><span>Started / ended · ${esc(s.machine || "")} ${esc(s.ip || "")}</span></div>
    </div>
    <div class="card flush"><div class="card-head"><h2>Warnings</h2>
      <span class="muted small">Counted at most once per 5 seconds.${attempts ? ` ${attempts} more blocked key or gesture attempt${attempts === 1 ? "" : "s"} recorded in the activity log.` : ""}</span></div>
      ${warnings.length ? `<table class="tbl"><tr><th style="width:44px">#</th><th>Time</th><th>Warning</th><th>What happened</th></tr>
        ${warnings.map((w, i) => `<tr><td><span class="pill bad">${i + 1}</span></td><td class="nowrap small">${fmtTime(w.created_at)}</td>
          <td><b>${esc(WARN_LABEL[w.type])}</b></td><td class="muted">${esc(w.detail || "")}</td></tr>`).join("")}</table>`
        : '<div class="empty">No warnings.</div>'}
    </div>
    <div class="card flush"><div class="card-head"><h2>Answers</h2><span class="muted small">Click a question to see the code or the chosen options.</span></div>
      ${d.questions.map((q, i) => `<details class="qa"><summary>
        <div class="qn" style="width:26px;height:26px;border-radius:50%;background:var(--bg-4);display:grid;place-items:center;font-size:12px;font-weight:700">${i + 1}</div>
        <b style="flex:1">${esc(q.title)}</b>
        <span class="pill ${q.type === "code" ? "blue" : "purple"}">${q.type === "code" ? "Coding" : "MCQ"}</span>
        ${q.type === "code" ? `<span class="muted small">${q.passed}/${q.total} tests · ${q.submit_count} submits</span>` : `<span class="muted small">${q.choices.length ? "answered" : "not answered"}</span>`}
        ${scorePill(q.score, q.points)}</summary>
        <div class="qa-body">${q.type === "code" ? `
          <div class="grid2"><div><h3>Best graded code</h3>${q.best_code !== null ? codeBlock(q.best_code) : '<p class="muted">Never graded.</p>'}</div>
            <div><h3>Latest code in the editor</h3>${codeBlock(q.code)}</div></div>
          ${q.snapshots ? `<p><button class="btn small" data-replay="${q.id}">${ICON("play")}Replay typing history (${q.snapshots} saves)</button></p>` : ""}`
          : `${q.options.map((o, k) => `<div class="mcq-opt ${q.correct.includes(k) ? "correct" : ""} ${q.choices.includes(k) ? "chosen" : ""} ${q.choices.includes(k) && !q.correct.includes(k) ? "wrong" : ""}">
              <b>${L[k]}</b><span style="flex:1">${esc(o)}</span>${q.choices.includes(k) ? '<span class="pill blue">chosen</span>' : ""}${q.correct.includes(k) ? '<span class="pill good">correct</span>' : ""}</div>`).join("")}`}
        </div></details>`).join("")}
    </div>
    <div class="grid2">
      <div class="card flush"><div class="card-head"><h2>Runs &amp; submissions</h2></div>
        <div class="timeline">${d.runs.length ? `<table class="tbl"><tr><th>Time</th><th>Question</th><th>Kind</th><th>Result</th><th></th></tr>
          ${d.runs.map((r) => {
            const qi = d.questions.findIndex((q) => q.id === r.question_id);
            const res = r.kind === "run" ? (r.timed_out ? '<span class="pill bad">timeout</span>' : r.exit_code === 0 ? '<span class="pill good">ok</span>' : `<span class="pill bad">error ${r.exit_code}</span>`)
              : `<span class="pill ${r.passed === r.total ? "good" : r.passed ? "part" : "bad"}">${r.passed}/${r.total}</span>`;
            return `<tr><td class="nowrap small">${fmtTime(r.created_at)}</td><td>Q${qi + 1}</td><td>${r.kind}</td><td>${res}</td>
              <td><button class="icon-btn" data-run="${r.id}">view</button></td></tr>`;
          }).join("")}</table>` : '<div class="empty">No runs.</div>'}</div></div>
      <div class="card flush"><div class="card-head"><h2>Activity log</h2></div>
        <div class="timeline">${d.events.map((e) => `<div class="ev ${warnTypes.has(e.type) ? "warn" : ""}"><time>${fmtTime(e.created_at)}</time>
          <div><b>${esc(e.type.replace(/_/g, " "))}</b> <span class="muted">${esc(e.detail || "")}</span></div></div>`).join("") || '<div class="empty">No events.</div>'}</div></div>
    </div>`;
  colorizeIn(page());

  if (live) {
    $("a-end").onclick = async () => {
      if (!(await confirmBox("End this attempt now?", "The candidate's work is graded and the test closes for them.", "End now"))) return;
      try { await POST(`/sessions/${sid}/end`); toast("Attempt ended", "good"); pageAttempt(sid); } catch (e) { fail(e); }
    };
    $("a-extend").onclick = () => {
      const box = modal(`<h2>Add time</h2><label>Extra minutes<input id="x-min" type="number" min="1" value="10"></label>
        <div class="modal-actions"><button class="btn ghost" data-x="no">Cancel</button><button class="btn primary" data-x="ok">Add time</button></div>`);
      box.querySelector('[data-x="no"]').onclick = closeModal;
      box.querySelector('[data-x="ok"]').onclick = async () => {
        try { await POST(`/sessions/${sid}/extend`, { minutes: +$("x-min").value }); closeModal(); toast("Time added", "good"); pageAttempt(sid); } catch (e) { fail(e); }
      };
    };
  }
  if (!s.archived) $("a-reset").onclick = async () => {
    if (!(await confirmBox("Allow a retake?", "This attempt is kept in the records (marked as reset) and the candidate can sign in and start the test again from the beginning.", "Allow retake"))) return;
    try { await POST(`/sessions/${sid}/reset`); toast("The candidate can take the test again", "good"); pageAttempt(sid); } catch (e) { fail(e); }
  };
  page().querySelectorAll("[data-run]").forEach((b) => (b.onclick = async () => {
    const r = await GET(`/runs/${b.dataset.run}`);
    modal(`<h2>${esc(r.kind)} · ${fmtTime(r.created_at)}</h2>
      <h3>Code</h3>${codeBlock(r.code)}
      ${r.stdin ? `<h3 style="margin-top:12px">Input</h3><pre class="run-out">${esc(r.stdin)}</pre>` : ""}
      ${r.stdout ? `<h3 style="margin-top:12px">Output</h3><pre class="run-out">${esc(r.stdout)}</pre>` : ""}
      ${r.stderr ? `<h3 style="margin-top:12px">Errors</h3><pre class="run-out out-err">${esc(r.stderr)}</pre>` : ""}
      <div class="modal-actions"><button class="btn" onclick="closeModal()">Close</button></div>`, true);
    colorizeIn($("modal-box"));
  }));
  page().querySelectorAll("[data-replay]").forEach((b) => (b.onclick = async () => {
    const { snapshots } = await GET(`/sessions/${sid}/snapshots/${b.dataset.replay}`);
    const box = modal(`<h2>Typing history</h2>
      <div class="row"><input type="range" id="rp" min="0" max="${snapshots.length - 1}" value="${snapshots.length - 1}"><span class="nowrap mono small" id="rp-t"></span></div>
      <div class="editor-box" id="rp-ed" style="height:420px"></div>
      <div class="modal-actions"><button class="btn" id="rp-play">${ICON("play")}Play</button><button class="btn" id="rp-close">Close</button></div>`, true);
    const ed = await makeEditor($("rp-ed"), "", { readOnly: true });
    const show = (i) => { ed.setValue(snapshots[i].code); $("rp-t").textContent = `${i + 1}/${snapshots.length} · ${fmtTime(snapshots[i].saved_at)}`; };
    show(snapshots.length - 1);
    $("rp").oninput = () => show(+$("rp").value);
    let timer;
    $("rp-play").onclick = () => {
      clearInterval(timer); let i = 0;
      timer = setInterval(() => { if (i >= snapshots.length || $("modal").hidden) return clearInterval(timer); $("rp").value = i; show(i++); }, 350);
    };
    $("rp-close").onclick = () => { clearInterval(timer); ed.dispose(); closeModal(); };
  }));
  if (live) refreshTimer = setInterval(() => { if ($("modal").hidden && !page().querySelector("details[open]")) pageAttempt(sid).catch(() => {}); }, 10000);
}

// ============================================================ candidates
async function pageCandidates() {
  const { candidates } = await GET("/candidates");
  const draw = (f = "") => {
    const rows = candidates.filter((c) => !f || (c.name + " " + (c.email || c.external_id)).toLowerCase().includes(f));
    $("c-list").innerHTML = rows.length ? `<table class="tbl"><tr><th>Name</th><th>Email / ID</th><th>Computer</th><th class="num">Tests taken</th><th>Last seen</th><th></th></tr>
      ${rows.map((c) => `<tr class="click" data-go="#/candidates/${c.id}"><td><b>${esc(c.name)}</b>
          ${c.registered_at ? "" : '<div class="muted small">Added by admin · has not opened PyExam yet</div>'}</td>
        <td class="mono small">${esc(c.email || c.external_id)}</td><td class="small">${esc(c.machine || "")}</td>
        <td class="num">${c.completed || 0}${c.attempts > (c.completed || 0) ? ` <span class="pill good">${c.attempts - (c.completed || 0)} live</span>` : ""}</td>
        <td>${fmtTime(c.last_seen_at || c.created_at)}</td>
        <td class="right">${c.attempts ? "" : `<button class="icon-btn" data-del="${c.id}" title="Remove">${ICON("trash")}</button>`}</td></tr>`).join("")}</table>`
      : '<div class="empty">Nobody yet. People appear here when they open PyExam on their computer (they enter their name and email when installing). You can also add people yourself, then choose them for a test.</div>';
    bindGo();
    $("c-list").querySelectorAll("[data-del]").forEach((b) => (b.onclick = async (ev) => {
      ev.stopPropagation();
      const c = candidates.find((x) => x.id === +b.dataset.del);
      if (!(await confirmBox("Remove person?", `${c.name} (${c.email || c.external_id}) will be removed.`, "Remove"))) return;
      try { await DEL(`/candidates/${c.id}`); toast("Removed", "good"); pageCandidates(); } catch (e) { fail(e); }
    }));
  };
  page().innerHTML = `<div class="page-head"><h1>Candidates</h1><span class="muted">${candidates.length} people</span><div class="spacer"></div>
      <input id="c-filter" placeholder="Search name or email…" style="max-width:300px;margin:0">
      <button class="btn primary" id="c-add">+ Add person</button></div>
    <div class="card flush" id="c-list"></div>`;
  $("c-filter").oninput = () => draw($("c-filter").value.toLowerCase());
  $("c-add").onclick = () => {
    const box = modal(`<h2>Add a person</h2><p class="muted">Add someone before they install PyExam, so you can choose them for a test now.
      They must use the same email when installing.</p>
      <label>Full name<input id="ap-name"></label><label>Email<input id="ap-email" type="email"></label><div class="error" id="ap-e"></div>
      <div class="modal-actions"><button class="btn ghost" data-x="no">Cancel</button><button class="btn primary" data-x="ok">Add</button></div>`);
    box.querySelector('[data-x="no"]').onclick = closeModal;
    box.querySelector('[data-x="ok"]').onclick = async () => {
      try { await POST("/candidates", { name: $("ap-name").value, email: $("ap-email").value }); closeModal(); toast("Added", "good"); pageCandidates(); }
      catch (e) { $("ap-e").textContent = e.message; }
    };
    setTimeout(() => $("ap-name").focus(), 30);
  };
  draw();
}

async function pageCandidate(cid) {
  const c = await GET(`/candidates/${cid}`);
  page().innerHTML = `<div class="crumbs"><a href="#/candidates">Candidates</a> › ${esc(c.name)}</div>
    <div class="page-head"><h1>${esc(c.name)} <span class="muted mono" style="font-size:15px">${esc(c.external_id)}</span></h1>
      <div class="spacer"></div><button class="btn" id="c-rename">Rename</button></div>
    <div class="card flush">${c.attempts.length ? `<table class="tbl"><tr><th>Test</th><th>Status</th><th class="num">Score</th><th>Started</th><th>Ended</th><th></th></tr>
      ${c.attempts.map((a) => `<tr class="click" data-go="#/attempts/${a.id}"><td><b>${esc(a.exam_title)}</b></td>
        <td>${a.archived ? '<span class="pill">Reset</span>' : statusPill(a)}</td><td class="num">${scorePill(a.score, a.max_score)}</td>
        <td>${fmtTime(a.started_at)}</td><td>${fmtTime(a.ended_at)}</td><td class="right"><a class="btn small" href="#/attempts/${a.id}">View</a></td></tr>`).join("")}</table>`
      : '<div class="empty">No attempts.</div>'}</div>`;
  bindGo();
  $("c-rename").onclick = () => {
    const box = modal(`<h2>Rename candidate</h2><label>Full name<input id="rn" value="${esc(c.name)}"></label><div class="error" id="rn-e"></div>
      <div class="modal-actions"><button class="btn ghost" data-x="no">Cancel</button><button class="btn primary" data-x="ok">Save</button></div>`);
    box.querySelector('[data-x="no"]').onclick = closeModal;
    box.querySelector('[data-x="ok"]').onclick = async () => {
      try { await PUT(`/candidates/${cid}`, { name: $("rn").value }); closeModal(); pageCandidate(cid); } catch (e) { $("rn-e").textContent = e.message; }
    };
  };
}

// ============================================================== settings
async function pageSettings() {
  const [{ admins }, me, lab] = await Promise.all([GET("/admins"), GET("/me"), GET("/lab")]);
  ME = me;
  $("pw-banner").hidden = !(ME.must_change || ME.exit_password_default);
  page().innerHTML = `<div class="page-head"><h1>Settings</h1></div>
    <div class="grid2">
      <div class="card"><h2>My password ${ME.must_change ? '<span class="pill bad">default, change it</span>' : ""}</h2>
        <label>Current password<input type="password" id="p-cur"></label>
        <label>New password (8+ characters)<input type="password" id="p-new"></label>
        <label>Repeat new password<input type="password" id="p-new2"></label>
        <div class="row"><div class="error" id="p-err"></div><div class="spacer"></div><button class="btn primary" id="p-save">Change password</button></div></div>
      <div class="card"><h2>Invigilator exit password ${ME.exit_password_default ? '<span class="pill bad">default, change it</span>' : '<span class="pill good">set</span>'}</h2>
        <p class="muted small">Lets an invigilator close the locked test window on a candidate's computer (press <kbd>Ctrl</kbd>+<kbd>Shift</kbd>+<kbd>F12</kbd> there). The candidate's work stays saved and continues at the next sign-in.</p>
        <label>New exit password (6+ characters)<input type="password" id="x-new"></label>
        <div class="row"><div class="error" id="x-err"></div><div class="spacer"></div><button class="btn primary" id="x-save">Set exit password</button></div></div>
    </div>
    <div class="card flush"><div class="card-head"><h2>Admin users</h2><div class="spacer"></div><button class="btn small primary" id="u-add">+ Add admin</button></div>
      <table class="tbl"><tr><th>Username</th><th>Created</th><th></th></tr>
      ${admins.map((a) => `<tr><td><b>${esc(a.username)}</b>${a.id === ME.id ? ' <span class="pill blue">you</span>' : ""}</td><td>${fmtTime(a.created_at)}</td>
        <td class="right">${a.id !== ME.id ? `<button class="btn small danger" data-deladmin="${a.id}">Remove</button>` : ""}</td></tr>`).join("")}</table></div>
    <div class="card"><h2>Lab computers</h2>
      ${lab.shared ? `
        <p>Other computers on this network can take tests from this computer.</p>
        ${lab.setup_available ? `<p class="muted small">Share this link — clicking it downloads the installer:<br>
          <input type="text" readonly style="width:100%;margin-top:6px" id="setup-url" value="${esc(lab.setup_download)}"></p>
          <div class="row wrap"><a class="btn primary" href="${esc(lab.setup_download)}" download="PyExam-Setup.exe">${ICON("download")}Download PyExam-Setup.exe</a>
          <a class="btn" href="/api/download/" target="_blank" rel="noopener">Open download page</a></div>` : `<p class="pill bad">Upload <b>PyExam-Setup.exe</b> to <code>config.server.ini</code> → <code>[installer] path</code>.</p>`}
        <ol class="muted" style="line-height:1.9;padding-left:18px;margin:12px 0">
          <li>Install PyExam on each Windows lab PC (link above).</li>
          <li>Download <b>pyexam.json</b> below and use it during setup so PCs connect to this server.</li>
          <li>Candidates open <b>PyExam</b> from the desktop.</li>
        </ol>
        <div class="row"><a class="btn primary" href="/admin/api/lab/setup-file">${ICON("download")}Download lab setup file (pyexam.json)</a>
          <span class="muted small">Server: <b>${esc(lab.address)}</b></span></div>
        <p class="muted small">Keep the test server running while exams are in progress.</p>`
      : `<p class="muted">This server is not reachable from other PCs yet. Run it with <code>host=0.0.0.0</code> in config, or use the hosted admin at your public URL.</p>`}</div>`;

  $("p-save").onclick = async () => {
    $("p-err").textContent = "";
    if ($("p-new").value !== $("p-new2").value) return ($("p-err").textContent = "The new passwords don't match.");
    try { await POST("/password", { current: $("p-cur").value, new: $("p-new").value }); toast("Password changed", "good"); pageSettings(); }
    catch (e) { $("p-err").textContent = e.message; }
  };
  $("x-save").onclick = async () => {
    $("x-err").textContent = "";
    try { await POST("/settings/exit-password", { password: $("x-new").value }); toast("Exit password set", "good"); pageSettings(); }
    catch (e) { $("x-err").textContent = e.message; }
  };
  $("u-add").onclick = () => {
    const box = modal(`<h2>Add admin</h2><label>Username<input id="nu-u"></label><label>Password (8+ characters)<input id="nu-p" type="password"></label>
      <div class="error" id="nu-e"></div><div class="modal-actions"><button class="btn ghost" data-x="no">Cancel</button><button class="btn primary" data-x="ok">Add</button></div>`);
    box.querySelector('[data-x="no"]').onclick = closeModal;
    box.querySelector('[data-x="ok"]').onclick = async () => {
      try { await POST("/admins", { username: $("nu-u").value, password: $("nu-p").value }); closeModal(); toast("Admin added", "good"); pageSettings(); }
      catch (e) { $("nu-e").textContent = e.message; }
    };
  };
  page().querySelectorAll("[data-deladmin]").forEach((b) => (b.onclick = async () => {
    if (!(await confirmBox("Remove admin?", "They will no longer be able to sign in.", "Remove"))) return;
    try { await DEL(`/admins/${b.dataset.deladmin}`); pageSettings(); } catch (e) { fail(e); }
  }));
}

window.closeModal = closeModal;
boot().then(() => { if ($("app-view").hidden) showLogin(); });
