/* PyExam candidate page. Talks to the FastAPI server; inside the locked desktop
   app it also talks to the shell through window.pywebview.api (exit, lockdown). */
"use strict";

const $ = (id) => document.getElementById(id);
const esc = MD.esc;

// ------------------------------------------------------------------ shell
// The desktop app opens this page with the installed person in the URL fragment (#pyexam=...), so the
// page knows who it is for at once, without waiting for the desktop bridge. The fragment never reaches
// the server and is removed from the address straight away.
function readDesktopBootstrap() {
  const m = /#pyexam=([^&]+)/.exec(location.hash || "");
  if (!m) return null;
  history.replaceState(null, "", location.pathname + location.search);
  try {
    let s = m[1].replace(/-/g, "+").replace(/_/g, "/");
    while (s.length % 4) s += "=";
    return JSON.parse(new TextDecoder().decode(Uint8Array.from(atob(s), (c) => c.charCodeAt(0))));
  } catch { return null; }
}
const DESKTOP_BOOT = readDesktopBootstrap();

const shell = {
  // Resolves true once the desktop bridge (window.pywebview.api) is there; false in a plain browser.
  ready: new Promise((resolve) => {
    if (window.pywebview && window.pywebview.api) return resolve(true);
    window.addEventListener("pywebviewready", () => resolve(true));
    setTimeout(() => resolve(!!(window.pywebview && window.pywebview.api)), DESKTOP_BOOT ? 8000 : 2500);
  }),
  async call(name, ...args) {
    if (!(await this.ready)) return null;
    try { return await window.pywebview.api[name](...args); } catch { return null; }
  },
  get present() { return !!(window.pywebview && window.pywebview.api); },
};

// ------------------------------------------------------------------- api
// Session token lives in memory (and the desktop shell) only — never in browser storage.
// In the desktop app this page comes from the app itself, so the server's address comes with the bootstrap.
const API_BASE = (DESKTOP_BOOT?.server || "").replace(/\/+$/, "");
// While a test is written offline (desktop app), these go to the app's own store on this PC instead of the
// server: nothing is sent during the test except a small signal once a minute; everything is uploaded at the end.
const LOCAL_PATHS = new Set(["state", "save_code", "answer_mcq", "run", "run_samples", "submit", "event", "finish"]);
let token = "";
function setToken(t) {
  token = t || "";
  shell.call("bind_session", token);
}

class ApiError extends Error { constructor(msg, status) { super(msg); this.status = status; } }
let offline = false;
function setOffline(on) { if (offline !== on) { offline = on; $("offline").hidden = !on; } }

async function localApi(path, body) {
  const r = await shell.call("exam_call", token, path, body || {});
  if (!r) throw new ApiError("The app did not answer. Please try again.", 0);
  if (!r.ok) {
    const e = new ApiError(r.error || "Something went wrong. Please try again.", r.status || 400);
    if (e.status === 401) { S.local = false; setToken(""); toast(e.message, "bad"); loadState(); }
    if (e.status === 409) loadState();
    throw e;
  }
  return r.data;
}

async function api(path, body, { retry = 0 } = {}) {
  if (S.local && token && LOCAL_PATHS.has(path)) return localApi(path, body);
  for (let attempt = 0; ; attempt++) {
    try {
      const r = await fetch(API_BASE + "/api/" + path, {
        method: body === undefined ? "GET" : "POST",
        headers: { "Content-Type": "application/json", "X-Session-Token": token },
        body: body === undefined ? undefined : JSON.stringify(body),
      });
      setOffline(false);
      const data = await r.json().catch(() => ({}));
      if (!r.ok) throw new ApiError(data.detail || "Something went wrong. Please try again.", r.status);
      return data;
    } catch (e) {
      if (e instanceof ApiError) {
        if (e.status === 401 && token) { setToken(""); toast(e.message, "bad"); loadState(); }
        if (e.status === 409) loadState();
        throw e;
      }
      setOffline(true);
      if (attempt >= retry) throw new ApiError("Connection lost. Please wait…", 0);
      await new Promise((res) => setTimeout(res, 2000));
    }
  }
}

// ------------------------------------------------------------------- state
const S = {
  screen: null, exams: [], examId: null, state: null, profile: null, clockOffset: 0, homeTick: 0, homeRefresh: 0, questions: [], answers: {}, current: null,
  models: {}, editor: null, monacoReady: null, deadline: 0, busy: false, saveTimers: {}, unsaved: new Set(),
  internalClips: [], warned5: false, warned1: false, finishing: false,
};
const curQ = () => S.questions.find((q) => q.id === S.current);

function showScreen(name) {
  const prev = S.screen;
  S.screen = name;
  document.querySelectorAll(".screen").forEach((s) => s.classList.toggle("active", s.id === "screen-" + name));
  // The desktop window is locked only while the test is in progress: free before sign-in and after the end.
  if (name === "exam" && prev !== "exam") { S.examShownAt = Date.now(); shell.call("lock"); }
  if (name !== "exam" && prev === "exam") shell.call("unlock");
  if (name === "result") shell.call("unlock");
}
const initials = (name) => String(name || "").trim().split(/\s+/).filter(Boolean).map((w) => w[0]).slice(0, 2).join("").toUpperCase() || "?";
// Notices and warnings, stacked at the bottom right. The same message is not shown twice at once.
function toast(msg, kind = "") {
  const box = $("toasts");
  const text = String(msg ?? "");
  const same = [...box.children].find((el) => el.dataset.msg === text && !el.classList.contains("leaving"));
  if (same) same.remove();
  const el = document.createElement("div");
  el.className = "toast " + kind;
  el.dataset.msg = text;
  el.setAttribute("role", kind === "bad" ? "alert" : "status");
  el.innerHTML = ICON(kind === "bad" ? "alert" : kind === "good" ? "check-circle" : "shield") +
    `<span class="toast-msg">${esc(text)}</span><button type="button" class="toast-x" aria-label="Close">×</button>`;
  const close = () => {
    if (el.classList.contains("leaving")) return;
    el.classList.add("leaving");
    setTimeout(() => el.remove(), 200);
  };
  el.querySelector(".toast-x").onclick = close;
  box.appendChild(el);
  while (box.children.length > 4) box.firstElementChild.remove();
  setTimeout(close, kind === "bad" ? 6000 : 3800);
}

// ------------------------------------------------------------------ monaco
function loadMonaco() {
  if (S.monacoReady) return S.monacoReady;
  S.monacoReady = new Promise((resolve) => {
    require.config({ paths: { vs: "/vendor/monaco/vs" } });
    require(["vs/editor/editor.main"], () => {
      monaco.editor.defineTheme("pyexam-dark", {
        base: "vs-dark", inherit: true,
        rules: [{ token: "keyword", foreground: "C586C0" }, { token: "string", foreground: "CE9178" },
                { token: "number", foreground: "B5CEA8" }, { token: "comment", foreground: "6A9955", fontStyle: "italic" }],
        colors: { "editor.background": "#1e1e1e", "editorLineNumber.activeForeground": "#c6c6c6" },
      });
      registerCompletions();
      resolve();
    });
  });
  return S.monacoReady;
}
function createEditor() {
  S.editor = monaco.editor.create($("editor"), {
    theme: "pyexam-dark", language: "python", automaticLayout: true,
    fontFamily: "'Cascadia Code', Consolas, 'Courier New', monospace", fontSize: 15, fontLigatures: true,
    tabSize: 4, insertSpaces: true, minimap: { enabled: false }, scrollBeyondLastLine: false,
    renderWhitespace: "selection", bracketPairColorization: { enabled: true }, guides: { bracketPairs: true, indentation: true },
    smoothScrolling: true, cursorBlinking: "smooth", padding: { top: 10 },
    contextmenu: false, dragAndDrop: false, emptySelectionClipboard: false, // keep paste control reliable
  });
  S.editor.addCommand(monaco.KeyMod.CtrlCmd | monaco.KeyCode.Enter, runCode);
  S.editor.addCommand(monaco.KeyMod.CtrlCmd | monaco.KeyMod.Shift | monaco.KeyCode.Enter, submitAnswer);
  S.editor.addCommand(monaco.KeyMod.CtrlCmd | monaco.KeyCode.KeyS, () => saveNow(S.current));
}
const PY_KEYWORDS = "False None True and as assert async await break class continue def del elif else except finally for from global if import in is lambda nonlocal not or pass raise return try while with yield".split(" ");
const PY_BUILTINS = "abs all any bin bool chr dict dir divmod enumerate filter float format frozenset hex input int isinstance len list map max min next oct ord pow print range repr reversed round set sorted str sum tuple type zip".split(" ");
const PY_SNIPPETS = [
  ["for range", "for ${1:i} in range(${2:n}):\n\t${3:pass}"], ["for in", "for ${1:item} in ${2:items}:\n\t${3:pass}"],
  ["if", "if ${1:condition}:\n\t${2:pass}"], ["while", "while ${1:condition}:\n\t${2:pass}"],
  ["def", "def ${1:name}(${2:args}):\n\t${3:pass}"], ["read ints", "list(map(int, input().split()))"],
];
function registerCompletions() {
  monaco.languages.registerCompletionItemProvider("python", {
    provideCompletionItems(model, position) {
      const w = model.getWordUntilPosition(position);
      const range = { startLineNumber: position.lineNumber, endLineNumber: position.lineNumber, startColumn: w.startColumn, endColumn: w.endColumn };
      const K = monaco.languages.CompletionItemKind, seen = new Set(), items = [];
      const add = (label, kind, insertText, snippet) => {
        if (seen.has(label)) return; seen.add(label);
        items.push({ label, kind, insertText: insertText ?? label, range,
          insertTextRules: snippet ? monaco.languages.CompletionItemInsertTextRule.InsertAsSnippet : undefined });
      };
      PY_KEYWORDS.forEach((k) => add(k, K.Keyword));
      PY_BUILTINS.forEach((b) => add(b, K.Function));
      PY_SNIPPETS.forEach(([l, s]) => add(l, K.Snippet, s, true));
      for (const m of model.getValue().matchAll(/[A-Za-z_][A-Za-z0-9_]{2,}/g)) add(m[0], K.Variable);
      return { suggestions: items };
    },
  });
}

// --------------------------------------------------------------- loading
async function loadState() {
  if (!token) return showLogin();
  try {
    const st = await api("state", undefined, { retry: 3 });
    S.state = st;
    if (st.screen === "exam") await renderExam(st); else renderResult(st);
  } catch (e) {
    if (e.status === 401 || !token) return showLogin();
    $("loading-text").textContent = e.message + " Retrying…";
    setTimeout(loadState, 3000);
  }
}

// ------------------------------------------------------------------- home
// Who uses this computer is entered once (normally during installation) and kept by the app.
// The first page then lists that person's tests with their schedule; a test can start only while it is open.
async function getMachine() {
  if (DESKTOP_BOOT?.machine) return DESKTOP_BOOT.machine;
  return (await shell.call("machine_name")) || "";
}
async function getProfile() {
  if (S.profile) return S.profile;
  if (DESKTOP_BOOT?.profile?.email) return DESKTOP_BOOT.profile;
  // Wait for the desktop bridge: right after the page loads it is often not there yet, and asking too early
  // made the app show "Your details" again even though the person was saved during installation.
  if (await shell.ready) {
    const p = await shell.call("profile");
    if (p?.email) return p;
  }
  return null;
}
async function saveProfile(name, email, password = "") {
  let r;
  if (await shell.ready) {
    r = (await shell.call("save_profile", name, email, password)) || { ok: false, error: "Could not save. Please try again." };
  } else {
    const profile = { name: name.trim(), email: email.trim().toLowerCase() };
    if (!profile.name || !/^\S+@\S+\.\S+$/.test(profile.email)) return { ok: false, error: "Please enter your name and a valid email." };
    r = { ok: true, profile }; // plain browser: in memory only; the server's database holds the person
  }
  if (r.ok && r.profile?.email) S.profile = r.profile;
  return r;
}

const srvNow = () => Date.now() + (S.clockOffset || 0);
const fmtDay = (d) => d.toLocaleDateString([], { weekday: "short", day: "numeric", month: "short" });
const fmtClock = (d) => d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
function sameDay(a, b) { return a.toDateString() === b.toDateString(); }
function schedText(t) {
  const s = t.starts_at && new Date(t.starts_at), e = t.ends_at && new Date(t.ends_at);
  if (s && e) return sameDay(s, e) ? `${fmtDay(s)}, ${fmtClock(s)} – ${fmtClock(e)}` : `${fmtDay(s)} ${fmtClock(s)} – ${fmtDay(e)} ${fmtClock(e)}`;
  if (s) return `From ${fmtDay(s)}, ${fmtClock(s)}`;
  if (e) return `Until ${fmtDay(e)}, ${fmtClock(e)}`;
  return "Available any time";
}
function untilText(ms) {
  const m = Math.max(0, Math.ceil(ms / 1000)), d = Math.floor(m / 86400), h = Math.floor((m % 86400) / 3600),
    min = Math.floor((m % 3600) / 60), s = m % 60;
  if (d) return `${d}d ${h}h`;
  if (h) return `${h}h ${String(min).padStart(2, "0")}m`;
  return `${min}m ${String(s).padStart(2, "0")}s`;
}
// live state by the server's clock: in_progress | completed | open | upcoming | closed
function liveState(t) {
  if (t.attempt) return t.attempt.status;
  const now = srvNow();
  if (t.starts_at && now < Date.parse(t.starts_at)) return "upcoming";
  if (t.ends_at && now >= Date.parse(t.ends_at)) return "closed";
  return "open";
}
function statusPill(t) {
  const st = liveState(t);
  if (st === "open" && t.retake) return `<span class="st st-retake">${ICON("reset")}Retake allowed</span>`;
  if (st === "open") return '<span class="st st-open"><i></i>Open now</span>';
  if (st === "in_progress") return '<span class="st st-open"><i></i>In progress</span>';
  if (st === "upcoming") return `<span class="st st-soon">${ICON("clock")}Opens in ${untilText(Date.parse(t.starts_at) - srvNow())}</span>`;
  if (st === "completed") {
    const a = t.attempt;
    return `<span class="st st-done">${ICON("check-circle")}Completed${a.score != null ? ` · ${+a.score.toFixed(2)}/${+a.max_score.toFixed(2)}` : ""}</span>`;
  }
  return '<span class="st st-closed">Closed</span>';
}

async function showLogin() {
  const profile = await getProfile();
  if (!profile || !profile.email) return showProfileForm();
  S.profile = profile;
  try {
    const machine = await getMachine();
    await api("register", { name: profile.name, email: profile.email, machine }, { retry: 2 });
    await refreshTests();
  } catch (e) {
    if (e.status === 400) return showProfileForm(e.message);  // stored details are not valid any more
    showScreen("loading");
    $("loading-text").textContent = "Connecting… please wait.";
    setTimeout(showLogin, 3000);
    return;
  }
  $("profile-form").hidden = true;
  $("mytests").hidden = false;
  renderMe();
  renderHome();
  showScreen("login");
  startHomeTimers();
}

async function refreshTests() {
  const r = await api("my-tests", { email: S.profile.email }, { retry: 1 });
  S.clockOffset = Date.parse(r.server_now) - Date.now();
  S.exams = r.tests;
  const pickable = (t) => ["in_progress", "open"].includes(liveState(t));
  if (!S.exams.some((x) => x.id === S.examId)) {
    S.examId = (S.exams.find(pickable) || S.exams.find((t) => liveState(t) === "upcoming") || S.exams[0] || {}).id ?? null;
  }
}

// Refresh: look for new tests, retakes and results now (the list also refreshes by itself every 30 s).
$("btn-refresh").onclick = async () => {
  const b = $("btn-refresh");
  if (b.classList.contains("spinning") || !S.profile) return;
  b.classList.add("spinning");
  try { await refreshTests(); renderHome(); toast("Up to date", "good"); }
  catch (e) { toast(e.message, "bad"); }
  finally { setTimeout(() => b.classList.remove("spinning"), 300); }
};

function startHomeTimers() {
  clearInterval(S.homeTick); clearInterval(S.homeRefresh);
  let last = S.exams.map(liveState).join();
  S.homeTick = setInterval(() => {
    if (S.screen !== "login") return;
    const now = S.exams.map(liveState).join();
    if (now !== last) { last = now; renderHome(); } else renderLive();  // a test just opened or closed
  }, 1000);
  S.homeRefresh = setInterval(async () => {
    if (S.screen !== "login" || !S.profile) return;
    try { await refreshTests(); last = S.exams.map(liveState).join(); renderHome(); } catch { /* offline banner shows */ }
  }, 30000);
}

function renderMe() {
  const p = S.profile;
  $("me-name").textContent = p.name;
  $("me-email").textContent = p.email;
  $("me-initials").textContent = initials(p.name);
}

// The chosen test's schedule, in plain words, kept up to date every second.
function renderSchedule(t) {
  const el = $("login-sched");
  if (!t || (!t.starts_at && !t.ends_at)) { el.hidden = true; return; }
  const st = liveState(t), now = srvNow();
  const end = t.ends_at && new Date(t.ends_at);
  let kind = "", head = "", sub = "";
  if (st === "upcoming") {
    kind = "soon"; head = `Scheduled · ${schedText(t)}`;
    sub = `Opens in ${untilText(Date.parse(t.starts_at) - now)}. The Start button turns on by itself at that time.`;
  } else if (st === "open" || st === "in_progress") {
    kind = "open"; head = end ? `Open now · closes ${sameDay(end, new Date(now)) ? "today" : fmtDay(end)} at ${fmtClock(end)}` : "Open now";
    sub = end ? `Closes in ${untilText(Date.parse(t.ends_at) - now)}. Start in time: the test also ends when the window closes.` : "";
  } else if (st === "closed") {
    kind = "closed"; head = `Closed · it was scheduled ${schedText(t)}`;
    sub = "Ask the invigilator if you think this is a mistake.";
  } else {
    kind = "done"; head = `Scheduled · ${schedText(t)}`;
  }
  el.className = "sched-banner " + kind;
  el.innerHTML = `${ICON(kind === "soon" ? "clock" : kind === "open" ? "check-circle" : "lock")}<div><b>${esc(head)}</b>${sub ? `<span>${esc(sub)}</span>` : ""}</div>`;
  el.hidden = false;
}

function renderLive() {
  $("mt-clock").textContent = `${fmtDay(new Date(srvNow()))} · ${fmtClock(new Date(srvNow()))}`;
  document.querySelectorAll("#mt-list [data-exam]").forEach((el) => {
    const t = S.exams.find((x) => x.id === +el.dataset.exam);
    if (t && liveState(t) === "upcoming") el.querySelector(".st-slot").innerHTML = statusPill(t);
  });
  const t = S.exams.find((x) => x.id === S.examId);
  if (t && liveState(t) === "upcoming") $("btn-start").innerHTML = startLabel(t);
  if (t) renderSchedule(t);
}

function startLabel(t) {
  const st = liveState(t);
  if (st === "open" && t.retake) return `Retake test${ICON("arrow-right")}`;
  if (st === "open") return `Start test${ICON("arrow-right")}`;
  if (st === "in_progress") return `Continue test${ICON("arrow-right")}`;
  if (st === "upcoming") {
    const ms = Date.parse(t.starts_at) - srvNow();
    return ms < 3600e3 ? `${ICON("clock")}Opens in ${untilText(ms)}` : `${ICON("clock")}Opens ${fmtDay(new Date(t.starts_at))}, ${fmtClock(new Date(t.starts_at))}`;
  }
  if (st === "completed") return latestResult(t) ? `${ICON("list-checks")}View result` : `${ICON("check-circle")}Completed`;
  return "This test is closed";
}

function renderHome() {
  const tests = S.exams, e = tests.find((x) => x.id === S.examId);
  // list of tests
  const card = (t) => `
    <button type="button" class="mt-card ${t.id === S.examId ? "selected" : ""} is-${liveState(t)}${t.retake ? " is-retake" : ""}" data-exam="${t.id}">
      <span class="mt-title">${esc(t.title)}</span>
      <span class="mt-when">${ICON("clock")}${esc(schedText(t))}</span>
      <span class="mt-meta">${t.duration_minutes} min · ${t.question_count} questions${t.attempts.length > 1 || t.retake ? ` · ${t.attempts.length} attempt${t.attempts.length > 1 ? "s" : ""}` : ""}<span class="st-slot">${statusPill(t)}</span></span>
    </button>`;
  // grouped so a scheduled test is never lost below the others: open now, then scheduled (soonest first), then finished
  const GROUPS = [["Open now", ["in_progress", "open"]], ["Scheduled", ["upcoming"]], ["Finished", ["completed", "closed"]]];
  const grouped = GROUPS.map(([label, states]) => {
    const list = tests.filter((t) => states.includes(liveState(t)));
    if (states[0] === "upcoming") list.sort((a, b) => Date.parse(a.starts_at) - Date.parse(b.starts_at));
    return list.length ? `<div class="mt-group"><span>${label}</span><b>${list.length}</b></div>${list.map(card).join("")}` : "";
  }).join("");
  $("mt-list").innerHTML = tests.length ? grouped
    : `<div class="mt-empty">${ICON("clock")}<b>No tests for you yet</b><span>When a test is scheduled for you it appears here. This page updates by itself.</span></div>`;
  $("mt-list").querySelectorAll("[data-exam]").forEach((b) => (b.onclick = () => {
    S.examId = +b.dataset.exam; $("login-error").textContent = ""; renderHome();
  }));
  // details of the chosen test (left side)
  const rules = document.querySelector(".rules");
  if (!e) {
    $("login-title").textContent = `Hello, ${S.profile.name.split(/\s+/)[0]}`;
    $("login-desc").hidden = false;
    $("login-desc").textContent = "No test is scheduled for you right now. Your tests will appear on the right as soon as the admin assigns them.";
    $("login-facts").innerHTML = ""; $("login-instructions").innerHTML = ""; rules.hidden = true;
    $("login-attempts").hidden = true;
    $("login-sched").hidden = true;
    $("login-form").hidden = true;
    renderLive();
    return;
  }
  rules.hidden = !e.instructions.length;
  $("login-title").textContent = e.title;
  $("login-desc").hidden = !e.description;
  $("login-desc").textContent = e.description || "";
  const fact = (v, l) => `<div class="fact"><b>${esc(v)}</b><span>${esc(l)}</span></div>`;
  $("login-facts").innerHTML = fact(e.duration_minutes + " min", "Duration") +
    fact(e.question_count, e.mcq_count && e.coding_count ? `Questions (${e.coding_count} coding · ${e.mcq_count} MCQ)` : "Questions") +
    fact(+e.total_points.toFixed(2), "Total points") +
    fact("Python 3", "Language");
  $("login-instructions").innerHTML = shownInstructions(e.instructions).map((i) => `<li>${esc(i)}</li>`).join("");
  renderSchedule(e);
  renderAttempts(e);
  // start area
  const st = liveState(e), canGo = st === "open" || st === "in_progress";
  $("login-form").hidden = false;
  $("agree-wrap").hidden = !canGo;
  $("in-agree").required = canGo;
  $("code-wrap").hidden = !(st === "open" && e.needs_access_code);
  $("in-code").required = st === "open" && e.needs_access_code;
  $("lock-note").hidden = st === "completed";
  $("lock-note").textContent = canGo ? "Once started, this window stays full screen and locked until you finish."
    : st === "upcoming" ? "The Start button turns on by itself when the test opens."
    : "The time for this test is over. Ask the invigilator if you think this is a mistake.";
  $("btn-start").disabled = !canGo && !(st === "completed" && latestResult(e));
  $("btn-start").innerHTML = startLabel(e);
  renderLive();
}

// Every attempt at the chosen test. After the admin allows a retake the earlier attempts stay listed here.
// In the PyExam app a test is written on this computer and graded when it is finished, so older wording that
// says "Submit grades against all tests" (stored with tests made earlier) is put right here.
function shownInstructions(list) {
  if (!DESKTOP_BOOT) return list;
  const out = [];
  for (const line of list) {
    if (/hidden/i.test(line) && /submit|grade|checked/i.test(line)) {
      if (!out.some((l) => l.startsWith("Submit answer"))) {
        out.push("Submit answer checks your code against the visible examples and keeps that version. You can submit many times.");
      }
      out.push("When you finish, every answer is graded against all tests, including hidden ones. Your best submitted answer counts.");
    } else if (/^Submit answer saves/i.test(line)) {
      continue;  // covered by the line above
    } else out.push(line);
  }
  out.push("Your work is kept on this computer during the test and sent to the server once, when you finish. If the network drops, carry on: nothing is lost.");
  return out;
}

const ATTEMPT_STATUS = { completed: "Completed", in_progress: "In progress", stopped: "Stopped for a retake" };
function latestResult(t) {
  return [...(t.attempts || [])].reverse().find((a) => a.status === "completed") || null;
}
function renderAttempts(t) {
  const list = t.attempts || [];
  const box = $("login-attempts");
  box.hidden = !list.length;
  if (!list.length) return;
  const when = (iso) => { const d = new Date(iso); return `${fmtDay(d)}, ${fmtClock(d)}`; };
  box.innerHTML = `<h2>Your attempts</h2>` + [...list].reverse().map((a) => `
    <div class="att-row ${a.archived ? "" : "current"}">
      <span class="att-no">Attempt ${a.no}</span>
      <span class="att-when">${esc(when(a.started_at))}</span>
      ${a.status === "completed"
        ? `<span class="st st-done">${ICON("check-circle")}Completed${a.score != null ? ` · ${+a.score.toFixed(2)}/${+a.max_score.toFixed(2)}` : ""}</span>
           <button type="button" class="btn small" data-attempt="${a.id}">View result</button>`
        : `<span class="st ${a.status === "in_progress" ? "st-open" : "st-closed"}">${a.status === "in_progress" ? "<i></i>" : ""}${ATTEMPT_STATUS[a.status] || esc(a.status)}</span>`}
    </div>`).join("");
  box.querySelectorAll("[data-attempt]").forEach((b) => (b.onclick = () => showAttemptResult(+b.dataset.attempt)));
}
async function showAttemptResult(id) {
  try {
    const st = await api("my-result", { email: S.profile.email, attempt_id: id }, { retry: 1 });
    renderResult(st);
  } catch (e) { toast(e.message, "bad"); }
}

$("login-form").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  $("login-error").textContent = "";
  const chosen = S.exams.find((x) => x.id === S.examId);
  if (chosen && liveState(chosen) === "completed") {
    const last = latestResult(chosen);
    if (last) showAttemptResult(last.id);
    return;
  }
  $("btn-start").disabled = true;
  try {
    const machine = await getMachine();
    const offline = await shell.ready;  // desktop app: write the test on this PC, upload it at the end
    const st = await api("start", { exam_id: S.examId, email: S.profile.email, access_code: $("in-code").value, machine, offline });
    setToken(st.token);
    S.local = false;
    if (offline && st.offline) {
      const b = await shell.call("exam_begin", st);
      S.local = !!(b && b.ok);
      if (S.local) Object.assign(st, await api("state"));  // continue from what this PC already has
    }
    S.state = st;
    $("in-agree").checked = false; $("in-code").value = "";
    st.screen === "exam" ? await renderExam(st) : renderResult(st);
  } catch (e) {
    $("login-error").textContent = e.message;
    try { await refreshTests(); renderHome(); } catch { /* keep the message */ }
  } finally {
    if (S.screen === "login") $("btn-start").disabled = !["open", "in_progress"].includes(liveState(S.exams.find((x) => x.id === S.examId) || {}));
  }
});

// first start on this computer (if it was not entered during installation)
function showProfileForm(message = "") {
  $("mytests").hidden = true;
  $("profile-form").hidden = false;
  $("pf-error").textContent = message;
  $("login-title").textContent = "Welcome";
  $("login-desc").hidden = false;
  $("login-desc").textContent = "PyExam shows the tests scheduled for you, and lets you start each one when it opens.";
  $("login-facts").innerHTML = "";
  document.querySelector(".rules").hidden = true;
  showScreen("login");
  setTimeout(() => $("pf-name").focus(), 50);
}
$("profile-form").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  $("pf-error").textContent = "";
  const r = await saveProfile($("pf-name").value, $("pf-email").value);
  if (!r.ok) return ($("pf-error").textContent = r.error);
  showLogin();
});

// "Not you?": only the invigilator can change who uses this computer
$("btn-not-me").onclick = () => {
  $("np-name").value = ""; $("np-email").value = ""; $("np-pw").value = ""; $("np-error").textContent = "";
  $("modal-profile").hidden = false;
  setTimeout(() => $("np-name").focus(), 30);
};
$("np-cancel").onclick = () => ($("modal-profile").hidden = true);
$("np-form").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  const r = await saveProfile($("np-name").value, $("np-email").value, $("np-pw").value);
  if (!r.ok) return ($("np-error").textContent = r.error);
  $("modal-profile").hidden = true;
  S.examId = null;
  toast("Saved. Showing the tests for " + r.profile.name, "good");
  showLogin();
});

// -------------------------------------------------------------------- exam
async function renderExam(st) {
  const first = !S.editor;
  S.questions = st.questions;
  S.answers = st.answers;
  $("exam-title").textContent = st.exam.title;
  $("exam-title").title = st.exam.title;
  S.maxViolations = st.exam.max_violations || 0;
  const who = st.candidate || {};
  $("who-avatar").textContent = initials(who.name || "");
  $("who-name").textContent = who.name || "";
  $("who-email").textContent = who.id || "";
  $("who").title = [who.name, who.id].filter(Boolean).join(" · ");
  setDeadline(st.remaining_seconds);
  if (S.violationToken !== token) { S.violationToken = token; S.violationCount = undefined; }  // a new attempt
  setViolations(st.violations);
  showScreen("exam");
  shell.call("bind_session", token);
  await loadMonaco();
  if (first) createEditor();
  for (const q of S.questions) {
    if (q.type !== "code" || S.models[q.id]) continue;
    const model = monaco.editor.createModel(S.answers[q.id]?.code ?? q.starter_code, "python");
    model.onDidChangeContent(() => scheduleSave(q.id));
    S.models[q.id] = model;
  }
  if (!S.current || !S.questions.some((q) => q.id === S.current)) selectQuestion(S.questions[0].id);
  renderNav();
}

function navClass(q) {
  const a = S.answers[q.id] || {};
  if (q.type === "mcq") return a.choices && a.choices.length ? "answered" : "";
  if (a.total && a.passed === a.total) return "good";
  if (a.submit_count || a.passed) return "part";
  return "";
}
function navStatus(q) {
  return { answered: "answered", good: "all tests passed", part: "submitted, some tests failing", "": "not answered yet" }[navClass(q)];
}
function renderNav() {
  $("qnav").innerHTML = S.questions.map((q, i) =>
    `<button class="${navClass(q)} ${q.id === S.current ? "active" : ""}" data-q="${q.id}"
      title="Question ${i + 1}: ${esc(q.title)} (${q.type === "mcq" ? "multiple choice" : "coding"}) · ${navStatus(q)}">${i + 1}${q.type === "mcq" ? '<span class="qtype"></span>' : ""}</button>`).join("");
  const done = S.questions.filter((q) => navClass(q)).length;
  $("qprogress").innerHTML = `<b>${done}</b> of ${S.questions.length} answered`;
  $("qnav").querySelector("button.active")?.scrollIntoView({ block: "nearest", inline: "nearest" });
}
$("qnav").addEventListener("wheel", (e) => {  // many questions: the mouse wheel scrolls the number strip sideways
  const nav = $("qnav");
  if (nav.scrollWidth > nav.clientWidth && Math.abs(e.deltaY) > Math.abs(e.deltaX)) { nav.scrollLeft += e.deltaY; e.preventDefault(); }
}, { passive: false });
$("qnav").addEventListener("click", (e) => { const b = e.target.closest("button[data-q]"); if (b) selectQuestion(+b.dataset.q); });

function selectQuestion(qid) {
  const prev = curQ();
  if (prev && prev.type === "code" && prev.id !== qid) saveNow(prev.id);
  S.current = qid;
  const idx = S.questions.findIndex((q) => q.id === qid);
  const q = S.questions[idx];
  const isCode = q.type === "code";
  $("workspace").classList.toggle("mcq-mode", !isCode);
  $("q-number").textContent = `Question ${idx + 1} of ${S.questions.length}${isCode ? "" : " · Multiple choice"}`;
  $("q-points").textContent = `${+q.points} point${q.points === 1 ? "" : "s"}`;
  $("q-title").textContent = q.title;
  $("q-desc").innerHTML = MD.render(q.body);
  MD.colorize($("q-desc"));
  $("q-samples").hidden = !isCode;
  $("q-mcq").hidden = isCode;
  if (isCode) {
    $("q-samples").innerHTML = q.samples.map((s, i) => `
      <div class="sample"><div class="sample-head">Example ${i + 1}</div>
        <div class="sample-grid">
          <div><div class="sample-label">Input</div><pre>${esc(s.input) || '<span class="muted">(none)</span>'}</pre></div>
          <div><div class="sample-label">Output</div><pre>${esc(s.expected)}</pre></div>
        </div></div>`).join("") +
      (q.test_count > q.samples.length ? `<p class="muted small">${q.test_count - q.samples.length} hidden test(s) are also used when you submit.</p>` : "");
    S.editor.setModel(S.models[qid]);
    S.editor.focus();
    $("panel-tests").innerHTML = '<span class="muted">Run samples or submit to see test results.</span>';
    $("tests-badge").textContent = "";
  } else {
    renderMcq(q);
  }
  updateBest(q);
  renderNav();
  api("event", { type: "question_opened", detail: String(qid) }).catch(() => {});
}

function updateBest(q) {
  const a = S.answers[q.id] || {};
  const el = $("q-best");
  if (q.type === "mcq") {
    const n = (a.choices || []).length;
    el.textContent = n ? "Answered" : "Not answered";
    el.className = "pill " + (n ? "good" : "");
    return;
  }
  if (!a.submit_count && !a.total) { el.textContent = "Not submitted"; el.className = "pill"; return; }
  if (a.local) {  // offline: graded at the end
    el.textContent = `Answer saved · ${a.passed}/${a.total} examples`;
    el.className = "pill " + (a.total && a.passed === a.total ? "good" : "part");
    return;
  }
  el.textContent = `Best: ${+a.score} / ${+q.points}`;
  el.className = "pill " + (a.score >= q.points ? "good" : a.score > 0 ? "part" : "bad");
}

// ------------------------------------------------------------------- MCQ
const LETTERS = "ABCDEFGH";
function renderMcq(q) {
  const chosen = new Set(S.answers[q.id]?.choices || []);
  const idx = S.questions.findIndex((x) => x.id === q.id);
  $("q-mcq").innerHTML = `
    <p class="mcq-hint">${q.multiple ? "Select <b>all</b> correct answers." : "Select <b>one</b> answer."}
      ${q.negative_points ? ` A wrong answer deducts ${+q.negative_points} point(s); leaving it blank scores 0.` : ""}</p>
    ${q.options.map((o, i) => `<button type="button" class="mcq-option ${chosen.has(i) ? "chosen" : ""}" data-opt="${i}">
        <span class="letter ${q.multiple ? "square" : "round"}">${LETTERS[i]}</span><span class="text">${esc(o)}</span></button>`).join("")}
    <div class="mcq-nav">
      ${idx > 0 ? '<button class="btn" id="mcq-prev">' + ICON("arrow-left") + 'Previous</button>' : ""}
      ${chosen.size ? '<button class="btn ghost" id="mcq-clear">Clear answer</button>' : ""}
      ${idx < S.questions.length - 1 ? '<button class="btn primary" id="mcq-next">Next' + ICON("arrow-right") + '</button>' : ""}
      <span class="mcq-status ${chosen.size ? "ok" : ""}" id="mcq-status">${chosen.size ? ICON("check-circle") + "Answer saved" : "Not answered yet"}</span>
    </div>`;
  $("q-mcq").querySelectorAll("[data-opt]").forEach((b) => (b.onclick = () => {
    const i = +b.dataset.opt;
    let next;
    if (q.multiple) { next = new Set(chosen); next.has(i) ? next.delete(i) : next.add(i); }
    else next = new Set([i]);
    saveMcq(q, [...next]);
  }));
  if ($("mcq-prev")) $("mcq-prev").onclick = () => selectQuestion(S.questions[idx - 1].id);
  if ($("mcq-next")) $("mcq-next").onclick = () => selectQuestion(S.questions[idx + 1].id);
  if ($("mcq-clear")) $("mcq-clear").onclick = () => saveMcq(q, []);
}
async function saveMcq(q, choices) {
  const before = S.answers[q.id]?.choices || [];
  S.answers[q.id] = { ...(S.answers[q.id] || {}), choices: choices.sort((a, b) => a - b) };
  renderMcq(q); updateBest(q); renderNav();
  $("mcq-status").textContent = "Saving…"; $("mcq-status").className = "mcq-status";
  try {
    await api("answer_mcq", { qid: q.id, choices }, { retry: 5 });
    if (S.current === q.id) { $("mcq-status").innerHTML = choices.length ? ICON("check-circle") + "Answer saved" : "Answer cleared"; $("mcq-status").className = "mcq-status ok"; }
  } catch (e) {
    S.answers[q.id].choices = before;
    if (S.current === q.id) { renderMcq(q); updateBest(q); renderNav(); }
    toast("Answer not saved: " + e.message, "bad");
  }
}

// ------------------------------------------------------------------ saving
function setSaveState(text, kind = "") {
  const el = $("save-state");
  el.innerHTML = ICON(kind === "good" ? "cloud-check" : kind === "bad" ? "alert" : "cloud-up") + `<span>${esc(text)}</span>`;
  el.className = "pill save-state " + kind;
}
function scheduleSave(qid) {
  S.unsaved.add(qid);
  setSaveState("Unsaved…", "part");
  clearTimeout(S.saveTimers[qid]);
  S.saveTimers[qid] = setTimeout(() => saveNow(qid), 1200);
}
async function saveNow(qid) {
  const model = S.models[qid];
  if (!model) return true;
  clearTimeout(S.saveTimers[qid]);
  const code = model.getValue();
  try {
    await api("save_code", { qid, code });
    if (model.getValue() === code) S.unsaved.delete(qid);
    S.answers[qid] = { ...(S.answers[qid] || {}), code };
    setSaveState(S.unsaved.size ? "Unsaved…" : "Saved", S.unsaved.size ? "part" : "good");
    return true;
  } catch (e) {
    setSaveState("Not saved", "bad");
    return false;
  }
}
// keep retrying anything that could not be saved (e.g. network blip)
setInterval(() => { if (S.screen === "exam") S.unsaved.forEach((qid) => saveNow(qid)); }, 5000);

// ----------------------------------------------------------------- running
function setBusy(on, label = "") {
  S.busy = on;
  ["btn-run", "btn-samples", "btn-submit", "btn-reset"].forEach((id) => ($(id).disabled = on));
  $("run-status").textContent = label;
}
function switchTab(name) {
  document.querySelectorAll(".ctab").forEach((t) => t.classList.toggle("active", t.dataset.tab === name));
  document.querySelectorAll(".ctab-panel").forEach((p) => p.classList.toggle("active", p.id === "panel-" + name));
}
document.querySelectorAll(".ctab").forEach((t) => t.addEventListener("click", () => switchTab(t.dataset.tab)));

async function runCode() {
  const q = curQ();
  if (S.busy || !q || q.type !== "code") return;
  setBusy(true, "Running…");
  switchTab("output");
  $("panel-output").innerHTML = '<span class="out-info">Running…</span>';
  try {
    const code = S.models[q.id].getValue();
    const r = await api("run", { qid: q.id, code, stdin: $("stdin").value });
    S.unsaved.delete(q.id); setSaveState("Saved", "good");
    let html = esc(r.stdout);
    if (r.stderr) html += (html ? "\n" : "") + `<span class="out-err">${esc(r.stderr)}</span>`;
    const status = r.timed_out ? '<span class="out-err">Stopped: time limit exceeded</span>'
      : r.exit_code === 0 ? '<span class="out-ok">Finished</span>' : '<span class="out-err">Ended with an error</span>';
    html += `\n\n<span class="out-info">── ${status} in ${r.duration_ms} ms ──</span>`;
    $("panel-output").innerHTML = html;
  } catch (e) {
    $("panel-output").innerHTML = `<span class="out-err">${esc(e.message)}</span>`;
  } finally { setBusy(false); }
}
const runSamples = () => grade("samples");
const submitAnswer = () => grade("submit");

async function grade(kind) {
  const q = curQ();
  if (S.busy || !q || q.type !== "code") return;
  setBusy(true, kind === "submit" ? "Grading all tests…" : "Running samples…");
  switchTab("tests");
  $("panel-tests").innerHTML = '<span class="out-info">Running tests…</span>';
  try {
    const r = await api(kind === "submit" ? "submit" : "run_samples", { qid: q.id, code: S.models[q.id].getValue() });
    S.unsaved.delete(q.id); setSaveState("Saved", "good");
    renderTests(r, kind);
    const all = r.passed === r.total;
    $("tests-badge").innerHTML = `<span class="pill ${all ? "good" : r.passed ? "part" : "bad"}">${r.passed}/${r.total}</span>`;
    if (kind === "submit" && r.local) {
      S.answers[q.id] = { ...(S.answers[q.id] || {}), local: true, submit_count: r.submit_count, passed: r.passed, total: r.total };
      updateBest(q); renderNav();
      toast(`Answer saved · ${r.passed}/${r.total} visible examples passed. All tests are graded when you finish.`, all ? "good" : "");
    } else if (kind === "submit") {
      const a = S.answers[q.id] || {};
      const improved = r.score >= (a.score || 0);
      S.answers[q.id] = { ...a, score: r.best_score, submit_count: r.submit_count,
        passed: improved ? r.passed : a.passed, total: improved ? r.total : a.total };
      updateBest(q); renderNav();
      toast(`Submitted: ${r.passed}/${r.total} tests passed · ${r.score}/${+r.points} points`, all ? "good" : "");
    }
  } catch (e) {
    $("panel-tests").innerHTML = `<span class="out-err">${esc(e.message)}</span>`;
  } finally { setBusy(false); }
}

function renderTests(r, kind) {
  const title = kind === "submit" ? (r.local ? "Answer saved · visible examples" : "Submission") : "Sample tests";
  let html = `<div class="test-summary ${r.passed === r.total ? "out-ok" : "out-err"}">${title}: ${r.passed} / ${r.total} passed` +
    (kind === "submit" && !r.local ? ` · score ${r.score} / ${+r.points} (best ${r.best_score})` : "") + "</div>";
  if (kind === "submit" && r.local) html += '<p class="muted">Your answer is kept. The hidden tests are run and the score is worked out when you finish the test.</p>';
  if (!r.total) html += '<p class="muted">This question has no visible sample tests. Use Submit to grade it.</p>';
  for (const t of r.results) {
    const mark = ICON(t.passed ? "check-circle" : "x-circle");
    const why = t.timed_out ? " · time limit exceeded" : "";
    if (t.hidden) {
      html += `<div class="test ${t.passed ? "pass" : "fail"}"><div class="test-head"><span class="mark">${mark}</span>
        Hidden test ${t.index}${why}${t.error ? ` · <span class="out-err">${esc(t.error)}</span>` : ""}</div></div>`;
      continue;
    }
    html += `<div class="test ${t.passed ? "pass" : "fail"}">
      <div class="test-head"><span class="mark">${mark}</span> Test ${t.index}${why}<span class="spacer"></span><span class="muted small">${t.duration_ms} ms</span></div>
      <div class="test-grid">
        <div><div class="sample-label">Input</div><pre>${esc(t.input)}</pre></div>
        <div><div class="sample-label">Expected</div><pre>${esc(t.expected)}</pre></div>
        <div><div class="sample-label">Your output</div><pre>${esc(t.actual) || '<span class="muted">(nothing)</span>'}</pre></div>
      </div></div>`;
  }
  if (r.stderr) html += `<div class="stderr-box"><div class="sample-label">Error</div><pre>${esc(r.stderr)}</pre></div>`;
  $("panel-tests").innerHTML = html;
}

$("btn-run").onclick = runCode;
$("btn-samples").onclick = runSamples;
$("btn-submit").onclick = submitAnswer;
$("btn-reset").onclick = () => {
  const q = curQ(); if (!q || q.type !== "code") return;
  const model = S.models[q.id];
  model.pushEditOperations([], [{ range: model.getFullModelRange(), text: q.starter_code }], () => null);
  toast("Starter code restored (Ctrl+Z to undo)");
};

// ------------------------------------------------------------------- timer
function setDeadline(remaining) { S.deadline = Date.now() + remaining * 1000; tick(); }
function tick() {
  if (S.screen !== "exam") return;
  const left = Math.max(0, Math.round((S.deadline - Date.now()) / 1000));
  const h = Math.floor(left / 3600), m = Math.floor((left % 3600) / 60), s = left % 60;
  $("timer").textContent = (h ? h + ":" : "") + String(m).padStart(2, "0") + ":" + String(s).padStart(2, "0");
  $("timer-box").className = "timer" + (left <= 60 ? " critical" : left <= 300 ? " low" : "");
  if (left <= 300 && left > 60 && !S.warned5) { S.warned5 = true; toast("5 minutes left", "bad"); }
  if (left <= 60 && left > 0 && !S.warned1) { S.warned1 = true; toast("1 minute left! Submit your answers.", "bad"); }
  if (left === 0 && !S.finishing) doFinish("timed_out");
}
setInterval(tick, 500);
// Resync with the server clock (admins can add time) and notice when the test ends.
setInterval(async () => {
  if (S.screen !== "exam" || S.finishing) return;
  try {
    const st = await api("state");
    if (st.screen !== "exam") { S.state = st; renderResult(st); return; }
    setDeadline(st.remaining_seconds);
    setViolations(st.violations);
  } catch { /* offline banner handles it */ }
}, 10000);

function setViolations(n) {
  // a new warning: say so at the bottom right, with how many are left before the test ends
  if (S.violationCount !== undefined && n > S.violationCount && onExam()) {
    const left = S.maxViolations ? S.maxViolations - n : 0;
    toast(`Warning ${n}${S.maxViolations ? ` of ${S.maxViolations}` : ""}: ${S.warnWhat || "you left the test window"}. ` +
      (S.maxViolations ? (left > 0 ? `${left} more and the test ends.` : "The test ends now.") : "You can leave only by finishing the test."), "bad");
  } else if (S.warnWhat && onExam() && Date.now() - (S.lastBlockedToast || 0) > 4000) {
    toast(`${S.warnWhat}. You can leave only by finishing the test.`, "bad");  // a second try within 5 s
    S.lastBlockedToast = Date.now();
  }
  S.warnWhat = "";
  S.violationCount = n;
  const el = $("violations");
  $("violations-text").textContent = `${n} warning${n === 1 ? "" : "s"}`;
  el.className = "pill violations" + (n ? " bad" : "");
}

// ------------------------------------------------------------------ finish
// "Finish test" opens a full review page in place of the questions (the timer and lockdown keep running).
function reviewStatus(q) {
  const a = S.answers[q.id] || {};
  if (q.type === "mcq") {
    const ch = a.choices || [];
    return ch.length ? { cls: "good", text: "Answered", detail: ch.map((i) => `<b>${LETTERS[i]}.</b> ${esc(q.options[i])}`).join("<br>") }
      : { cls: "bad", text: "Not answered", detail: "" };
  }
  if (a.submit_count) return a.local
    ? { cls: "good", text: `Answer saved (${a.submit_count}×)`, detail: a.total ? `${a.passed}/${a.total} visible examples passed` : "" }
    : { cls: a.score >= q.points ? "good" : "part", text: `Submitted ${a.submit_count}×`, detail: `Best score ${+a.score} / ${+q.points}` };
  if (a.local && (a.code || "").trim() !== (q.starter_code || "").trim())
    return { cls: "part", text: "Written, not submitted", detail: "Your code will be graded at the end." };
  return { cls: "bad", text: "Not submitted", detail: "" };
}
function setReview(on) {
  $("review").hidden = !on;
  $("workspace").hidden = on;
  document.querySelector("#screen-exam .qbar").hidden = on;
  $("btn-finish").hidden = on;
  if (!on && S.editor) setTimeout(() => S.editor.layout(), 0);
}
$("btn-finish").onclick = async () => {
  await Promise.all([...S.unsaved].map((qid) => saveNow(qid)));
  const rows = S.questions.map((q) => ({ q, st: reviewStatus(q) }));
  const done = rows.filter((r) => r.st.cls === "good").length, open = rows.filter((r) => r.st.cls === "bad").length;
  $("review-stats").innerHTML =
    `<span class="pill">${rows.length} question${rows.length === 1 ? "" : "s"}</span>` +
    `<span class="pill good">${done} answered</span>` +
    (rows.length - done - open ? `<span class="pill part">${rows.length - done - open} not submitted</span>` : "") +
    (open ? `<span class="pill bad">${open} not answered</span>` : "");
  $("review-list").innerHTML = rows.map(({ q, st }, i) => `
    <div class="review-item ${st.cls}">
      <span class="review-no">${i + 1}</span>
      <div class="review-main">
        <div class="review-title">${esc(q.title)}</div>
        <div class="review-meta">${q.type === "mcq" ? "Multiple choice" : "Coding"} · ${+q.points} point${q.points === 1 ? "" : "s"}</div>
        ${st.detail ? `<div class="review-detail">${st.detail}</div>` : ""}
      </div>
      <span class="pill ${st.cls}">${st.text}</span>
      <button class="btn small" data-goto="${q.id}">${ICON("arrow-left")}Go to question</button>
    </div>`).join("");
  setReview(true);
  $("review-scroll").scrollTop = 0;
  $("review-scroll").focus({ preventScroll: true });  // arrow keys / Page Down / wheel scroll the list straight away
};
$("review-list").addEventListener("click", (e) => {
  const b = e.target.closest("[data-goto]");
  if (!b) return;
  setReview(false);
  selectQuestion(+b.dataset.goto);
});
$("btn-finish-cancel").onclick = () => setReview(false);
$("btn-finish-confirm").onclick = () => doFinish("submitted");

async function doFinish(reason) {
  if (S.finishing) return;
  S.finishing = true;
  $("btn-finish-confirm").disabled = true;
  try {
    await Promise.all([...S.unsaved].map((qid) => saveNow(qid)));
    setReview(false);
    showScreen("loading");
    $("loading-text").textContent = "Grading your answers…";
    let st = await api("finish", { reason }, { retry: 10 });
    if (st.pending_upload) {  // offline: the app is sending the test now; show the server's result if it comes soon
      $("loading-text").textContent = "Sending your test to the server…";
      for (let i = 0; i < 20 && st.pending_upload; i++) {
        await new Promise((res) => setTimeout(res, 1500));
        st = await api("state");
      }
    }
    S.state = st;
    renderResult(st);
  } catch (e) {
    toast(e.message, "bad");
    loadState();
  } finally {
    S.finishing = false;
    $("btn-finish-confirm").disabled = false;
  }
}

// ------------------------------------------------------------------ result
function renderResult(st) {
  const r = st.result;
  const reasons = { submitted: "You submitted the test.", timed_out: "Time ran out, so the test was submitted automatically.",
    violations: "The test was ended because of too many warnings.", admin: "The invigilator ended the test." };
  $("result-heading").textContent = st.attempt_no ? `${st.exam.title} · attempt ${st.attempt_no}` : "Test submitted";
  $("result-sub").textContent = `${st.candidate.name} · ${st.candidate.id}. ${reasons[r.end_reason] || ""}`;
  $("btn-result-refresh").hidden = !st.pending_upload;
  if (st.pending_upload) {
    $("result-heading").textContent = "Test finished";
    $("result-score").innerHTML = "<small>Your answers are saved on this computer. They are sent to the server automatically as soon as it can be reached; your score appears in My tests after that. You can close PyExam.</small>";
    $("result-table").innerHTML = "";
    $("result-list").hidden = true;
  } else if (r.show_score) {
    $("result-list").hidden = false;
    $("result-score").innerHTML = `${+r.score}<small> / ${+r.max_score}</small>`;
    $("result-table").innerHTML = "<tr><th>Question</th><th class='num'>Result</th><th class='num'>Score</th></tr>" +
      r.questions.map((q, i) => `<tr><td>${i + 1}. ${esc(q.title)}</td>
        <td class="num">${q.type === "mcq" ? (q.answered ? "answered" : "–") : `${q.passed}/${q.total} tests`}</td>
        <td class="num">${+q.score} / ${+q.points}</td></tr>`).join("");
  } else {
    $("result-score").innerHTML = "<small>Your answers were recorded.</small>";
    $("result-table").innerHTML = "";
    $("result-list").hidden = true;
  }
  $("btn-exit").hidden = !shell.present;
  showScreen("result");
  $("result-list").scrollTop = 0;
  setTimeout(() => (r.show_score ? $("result-list") : $("btn-exit")).focus({ preventScroll: true }), 50);
}
// Waiting to send an offline test: try again now and show the score if it went through.
$("btn-result-refresh").onclick = async () => {
  const b = $("btn-result-refresh");
  b.disabled = true;
  try {
    await shell.call("exam_retry_upload", token);
    const st = await api("state");
    renderResult(st);
    toast(st.pending_upload ? "The server cannot be reached yet. Your answers stay saved here." : "Sent. Your result is below.",
      st.pending_upload ? "bad" : "good");
  } catch (e) { toast(e.message, "bad"); }
  finally { b.disabled = false; }
};
$("btn-home").onclick = () => { setToken(""); S.local = false; S.state = null; showLogin(); };
$("btn-exit").onclick = async () => {
  const r = await shell.call("exit_app");
  if (r && !r.ok) toast(r.error, "bad");
};

// ------------------------------------------------------------- invigilator
function openAdmin() { $("admin-pw").value = ""; $("admin-error").textContent = ""; $("modal-admin").hidden = false; setTimeout(() => $("admin-pw").focus(), 30); }
$("btn-admin-cancel").onclick = () => ($("modal-admin").hidden = true);
async function adminOk() {
  const pw = $("admin-pw").value;
  if (!shell.present) {
    try {
      const r = await api("kiosk/verify_exit", { password: pw });
      $("admin-error").textContent = r.ok ? "Password OK (the locked app would close now)." : "Wrong password.";
    } catch (e) { $("admin-error").textContent = e.message; }
    return;
  }
  const r = await shell.call("admin_exit", pw);
  if (!r || !r.ok) $("admin-error").textContent = (r && r.error) || "Wrong password.";
}
$("btn-admin-ok").onclick = adminOk;
$("admin-pw").addEventListener("keydown", (e) => { if (e.key === "Enter") adminOk(); });

// ---------------------------------------------------------- lockdown (web)
const onExam = () => S.screen === "exam";
function logEvent(type, detail = "") {
  if (!token || !onExam()) return Promise.resolve(null);
  return api("event", { type, detail }).then(afterViolation).catch(() => null);
}
// Called by the desktop shell when it stopped an attempt to leave the test (Task View, a touchpad swipe, Start,
// the Win key, Alt+Tab ...). It counts as a warning (at most one per 5 s, shared with leaving the window).
window.reportBlocked = (name) => {
  if (!onExam()) return;
  S.warnWhat = `${name} is not allowed during the test`;
  logEvent("escape_attempt", name);
};

window.addEventListener("keydown", (e) => {
  const k = (e.key || "").toLowerCase();
  if (e.ctrlKey && e.shiftKey && e.key === "F12") { e.preventDefault(); openAdmin(); return; }
  const blocked =
    ["F5", "F12", "F11", "F3", "F7", "BrowserBack", "BrowserForward", "BrowserRefresh"].includes(e.key) ||
    (e.ctrlKey && ["r", "w", "p", "n", "t", "o", "u", "j", "h", "g", "f", "+", "=", "-", "0"].includes(k) && !(k === "f" && S.editor?.hasTextFocus())) ||
    (e.ctrlKey && e.shiftKey && ["i", "j", "c", "r", "n", "t", "delete"].includes(k)) ||
    (e.altKey && ["arrowleft", "arrowright", "home"].includes(k));
  if (blocked) {
    e.preventDefault(); e.stopPropagation();
    if (e.key === "F5" || (e.ctrlKey && k === "r")) logEvent("reload_blocked", e.key);
  }
}, true);
window.addEventListener("contextmenu", (e) => { if (!e.target.closest("input, textarea")) e.preventDefault(); });
// Ctrl+wheel would zoom the page; only that is stopped. Plain scrolling stays smooth everywhere.
window.addEventListener("wheel", (e) => { if (e.ctrlKey) e.preventDefault(); }, { passive: false, capture: false });
document.addEventListener("keydown", (e) => { if (e.ctrlKey && ["+", "-", "=", "0"].includes(e.key)) e.preventDefault(); });

// Copy/paste: text copied inside the test may be pasted; text from outside is blocked.
function rememberClip(text) {
  if (!text) return;
  S.internalClips.push(text.replace(/\r\n/g, "\n"));
  if (S.internalClips.length > 30) S.internalClips.shift();
}
["copy", "cut"].forEach((ev) => window.addEventListener(ev, () => {
  if (S.editor && S.editor.hasTextFocus()) rememberClip(S.editor.getModel().getValueInRange(S.editor.getSelection()));
  else {
    rememberClip(String(window.getSelection()));
    const el = document.activeElement;
    if (el && (el.tagName === "TEXTAREA" || el.tagName === "INPUT")) rememberClip(el.value.substring(el.selectionStart, el.selectionEnd));
  }
}, true));
window.addEventListener("paste", (e) => {
  if (!onExam()) return;
  const text = ((e.clipboardData && e.clipboardData.getData("text/plain")) || "").replace(/\r\n/g, "\n");
  if (!text) return;
  const internal = S.internalClips.includes(text);
  if (!internal && S.state?.exam?.block_paste) {
    e.preventDefault(); e.stopImmediatePropagation();
    toast("Pasting text from outside the test is not allowed.", "bad");
    logEvent("external_paste_blocked", `${text.length} chars`);
  } else if (text.length > 20) {
    logEvent("paste", `${text.length} chars${internal ? " (internal)" : ""}`);
  }
}, true);
["drop", "dragover"].forEach((ev) => window.addEventListener(ev, (e) => {
  if (onExam() || (e.dataTransfer && [...(e.dataTransfer.types || [])].includes("Files"))) { e.preventDefault(); e.stopPropagation(); }
}, true));

// Leaving the test: only a real absence counts. Brief focus flickers (system pop-ups, the window being
// brought back, notifications) are ignored; a warning is recorded only after 3 seconds away.
const AWAY_GRACE_MS = 3000;
let awayTimer = null, awaySince = 0, awayCounted = false;
function isAway() { return document.hidden || !document.hasFocus(); }
function leftWindow() {
  if (!onExam() || awayTimer || awayCounted) return;
  if (Date.now() - S.examShownAt < 4000) return;  // the window is still settling after the test opened
  awaySince = Date.now();
  awayTimer = setTimeout(() => {
    awayTimer = null;
    if (!onExam() || !isAway()) return;
    awayCounted = true;
    $("focus-warning").hidden = false;
    logEvent("focus_lost", "left the test window");
  }, AWAY_GRACE_MS);
}
function cameBack() {
  if (awayTimer) { clearTimeout(awayTimer); awayTimer = null; }
  if (!awayCounted) return;
  awayCounted = false;
  logEvent("focus_regained", `away about ${Math.round((Date.now() - awaySince) / 1000)} s`);
  setTimeout(() => ($("focus-warning").hidden = true), 2500);
}
window.addEventListener("blur", () => setTimeout(() => { if (isAway()) leftWindow(); }, 0));
window.addEventListener("focus", cameBack);
document.addEventListener("visibilitychange", () => (document.hidden ? leftWindow() : cameBack()));

function afterViolation(r) {
  if (!r) return r;
  if (typeof r.violations === "number") setViolations(r.violations);
  if (r.finished) { toast("Too many warnings: the test was ended.", "bad"); loadState(); }
  return r;
}
window.addEventListener("error", (e) => logEvent("client_error", String(e.message).slice(0, 300)));

// Resizable panes
function makeResizer(id, onMove) {
  const r = $(id);
  r.addEventListener("mousedown", (e) => {
    e.preventDefault(); r.classList.add("dragging");
    const move = (ev) => onMove(ev);
    const up = () => { r.classList.remove("dragging"); window.removeEventListener("mousemove", move); window.removeEventListener("mouseup", up); };
    window.addEventListener("mousemove", move); window.addEventListener("mouseup", up);
  });
}
makeResizer("resizer-v", (e) => document.documentElement.style.setProperty("--left-w", Math.min(Math.max(e.clientX, 280), window.innerWidth - 480) + "px"));
makeResizer("resizer-h", (e) => {
  const rect = document.querySelector(".code-pane").getBoundingClientRect();
  document.documentElement.style.setProperty("--console-h", Math.min(Math.max(rect.bottom - e.clientY, 90), rect.height - 160) + "px");
});

// ------------------------------------------------------------------- start
async function boot() {
  if (DESKTOP_BOOT && await shell.ready) {
    const cur = await shell.call("exam_current");
    if (cur && cur.token) { S.local = true; setToken(cur.token); }
  }
  loadState();
}
loadMonaco();
boot();
