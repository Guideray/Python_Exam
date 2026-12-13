"""PyExam locked test app (the window candidates use).

Connects to the central test server (URL in pyexam.json or baked into the installer).
Exam data, answers, and results are stored only on that server. Only one copy can be open.
Options: --server http://address:port   --dev (unlocked window; optional local server for developers)
"""

from __future__ import annotations

import argparse
import base64
import json
import platform
import sys
import threading
import urllib.error
import urllib.request


def _http(url: str, data: dict | None = None, token: str = "", timeout: float = 5.0) -> dict:
    req = urllib.request.Request(url, method="POST" if data is not None else "GET",
                                 data=json.dumps(data).encode() if data is not None else None,
                                 headers={"Content-Type": "application/json", "X-Session-Token": token})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read() or b"{}")


def server_alive(url: str) -> bool:
    try:
        return _http(url + "/api/ping", timeout=4).get("app") == "pyexam"
    except Exception:
        return False


def server_url_candidates(configured: str) -> list[str]:
    """URLs to try in order (wrong IP / https certs are common on lab installs)."""
    from .client_defaults import bundled_server_url, canonical_client_server_url

    seen: set[str] = set()
    out: list[str] = []

    def add(raw: str) -> None:
        u = canonical_client_server_url(raw)
        if not u or u in seen:
            return
        seen.add(u)
        out.append(u)

    add(configured)
    baked = bundled_server_url()
    add(baked)
    base = (configured or "").strip().rstrip("/")
    if base.startswith("https://"):
        add("http://" + base[len("https://") :])
    return out


def resolve_server_url(configured: str) -> tuple[str | None, str]:
    reason = "Ask the invigilator to check the network."
    for url in server_url_candidates(configured):
        if server_alive(url):
            return url, ""
    return None, reason


_PAGE_STYLE = """<style>
html,body{margin:0;height:100%;background:#1e1e1e;color:#d4d4d4;font:16px 'Segoe UI',sans-serif;user-select:none}
body{display:flex;align-items:center;justify-content:center}.box{text-align:center;max-width:560px;padding:20px}
h1{color:#fff;font-weight:600;font-size:26px;margin:0 0 10px}.logo{font-family:Consolas,monospace;color:#4ec9b0;font-weight:700}
.spin{width:38px;height:38px;margin:0 auto 18px;border-radius:50%;border:3px solid #37373d;border-top-color:#3794ff;animation:s 1s linear infinite}
@keyframes s{to{transform:rotate(360deg)}}button{margin-top:18px;background:#0e639c;color:#fff;border:0;padding:10px 24px;
border-radius:4px;font-size:15px;cursor:pointer}button:hover{background:#1177bb}#pw{display:none;margin-top:22px}
input{padding:9px;background:#252526;border:1px solid #3c3c3c;color:#fff;border-radius:4px;font-size:14px}p{color:#9d9d9d}
.err{color:#f48771;min-height:20px}</style>"""

_PAGE_SCRIPT = """<script>
addEventListener('keydown',e=>{if(e.ctrlKey&&e.shiftKey&&e.key==='F12'){const p=document.getElementById('pw');if(p){p.style.display='block';
document.getElementById('p').focus()}} if(['F5','F12','F11'].includes(e.key)||(e.ctrlKey&&'rwpnt'.includes((e.key||'').toLowerCase())))e.preventDefault()},true);
addEventListener('contextmenu',e=>e.preventDefault());
async function ex(){const r=await window.pywebview.api.admin_exit(document.getElementById('p').value);
 if(!r.ok)document.getElementById('msg').textContent=r.error;}
function retry(){document.getElementById('msg').textContent='Trying again…';window.pywebview.api.retry()}
</script>"""

LOADING_PAGE = f"""<!DOCTYPE html><html><head><meta charset="utf-8">{_PAGE_STYLE}</head><body>
<div class="box"><div class="spin"></div><h1><span class="logo">&gt;_</span> PyExam</h1><p>Getting ready…</p></div>
{_PAGE_SCRIPT}</body></html>"""

OFFLINE_PAGE = f"""<!DOCTYPE html><html><head><meta charset="utf-8">{_PAGE_STYLE}</head><body>
<div class="box"><h1>The test is not available right now</h1>
<p>__REASON__ This screen keeps trying automatically. If it does not go away, please tell the invigilator.</p>
<button onclick="retry()">Try again</button><p class="err" id="msg"></p>
<div id="pw"><input type="password" id="p" placeholder="Invigilator password"> <button onclick="ex()">Close</button></div></div>
{_PAGE_SCRIPT}<script>setInterval(()=>window.pywebview&&window.pywebview.api.retry(),8000)</script></body></html>"""


def _legacy_exam_bootstrap_js(boot: dict) -> str:
    """Works with older exam app.js on the server (no hash / __PYEXAM_BOOT__ support)."""
    payload = json.dumps(boot)
    return (
        "(function(){var b="
        + payload
        + ";window.__PYEXAM_BOOT__=b;if(!b.profile||!b.profile.email)return;"
        "if(typeof shell!=='undefined'&&shell.call){var _c=shell.call.bind(shell);"
        "shell.call=function(){var n=arguments[0],a=[].slice.call(arguments,1);"
        "if(n==='profile')return Promise.resolve(b.profile);"
        "if(n==='machine_name')return Promise.resolve(b.machine||'');"
        "return _c.apply(shell,[n].concat(a));};}"
        "if(typeof S!=='undefined')S.profile=b.profile;"
        "function go(n){var f=document.getElementById('profile-form');if(f)f.hidden=true;"
        "if(typeof showLogin==='function'){showLogin();return;}"
        "if(n<12)setTimeout(function(){go(n+1);},250);}"
        "go(0);})();"
    )


_job_handle = None


def _install_error_log() -> None:
    """Write any unexpected error (or hard crash) to data/pyexam-errors.log so problems can be diagnosed."""
    import faulthandler
    import threading as _th
    import traceback
    from datetime import datetime

    from .config import shell_error_log_path
    try:
        f = open(shell_error_log_path(), "a", encoding="utf-8", buffering=1)
    except OSError:
        return

    def write(kind, exc_type, exc, tb):
        f.write(f"\n[{datetime.now():%Y-%m-%d %H:%M:%S}] {kind}\n" + "".join(traceback.format_exception(exc_type, exc, tb)))

    sys.excepthook = lambda t, e, tb: write("error", t, e, tb)
    _th.excepthook = lambda a: write(f"error in {a.thread.name if a.thread else 'thread'}", a.exc_type, a.exc_value,
                                     a.exc_traceback)
    try:
        faulthandler.enable(file=f, all_threads=True)
    except Exception:
        pass
    _install_error_log.file = f  # keep the file open for the life of the app


def _tie_to_this_process(proc) -> None:
    """Windows job object: the child process is closed automatically when this app closes, even on a crash."""
    global _job_handle
    if sys.platform != "win32":
        return
    import ctypes
    from ctypes import wintypes as wt

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)

    class BASIC(ctypes.Structure):
        _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", wt.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wt.DWORD),
                    ("Affinity", ctypes.c_size_t), ("PriorityClass", wt.DWORD), ("SchedulingClass", wt.DWORD)]

    class IO(ctypes.Structure):
        _fields_ = [(n, ctypes.c_uint64) for n in ("r", "w", "o", "rb", "wb", "ob")]

    class EXTENDED(ctypes.Structure):
        _fields_ = [("Basic", BASIC), ("Io", IO), ("ProcessMemoryLimit", ctypes.c_size_t),
                    ("JobMemoryLimit", ctypes.c_size_t), ("PeakProcessMemoryUsed", ctypes.c_size_t),
                    ("PeakJobMemoryUsed", ctypes.c_size_t)]

    k32.CreateJobObjectW.restype = wt.HANDLE
    k32.OpenProcess.restype = wt.HANDLE
    if _job_handle is None:
        _job_handle = k32.CreateJobObjectW(None, None)
        info = EXTENDED()
        info.Basic.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        k32.SetInformationJobObject(wt.HANDLE(_job_handle), 9, ctypes.byref(info), ctypes.sizeof(info))
    h = k32.OpenProcess(0x0001 | 0x0100, False, proc.pid)  # PROCESS_TERMINATE | PROCESS_SET_QUOTA
    if h:
        k32.AssignProcessToJobObject(wt.HANDLE(_job_handle), wt.HANDLE(h))
        k32.CloseHandle(wt.HANDLE(h))


def _serve_local(port: int) -> None:
    """Background test server for this PC only (started by the test app, closes with it)."""
    import uvicorn

    from .server import create_app
    uvicorn.run(create_app(), host="127.0.0.1", port=port, log_level="warning", log_config=None, access_log=False)


class Shell:
    """Methods exposed to the page as window.pywebview.api.* (attributes stay private)."""

    def __init__(self, configured: str, kiosk: bool, local_cfg: dict, *, dev_local_server: bool = False):
        self._configured = configured  # remote test server base URL
        self._dev_local = dev_local_server
        self._server = ""
        self._kiosk = kiosk
        self._cfg = local_cfg
        self._token = ""
        self._locked = False          # True only while a test is in progress on screen
        self._lock_mutex = threading.Lock()
        self._window = None
        self._on_exit = None
        self._on_lock = None
        self._on_unlock = None
        self._connect_lock = threading.Lock()
        self._server_proc = None
        self._run_on_ui = None
        self._nav_timer = None

    # ---- called from JS
    def bind_session(self, token):
        self._token = str(token or "")
        return True

    def machine_name(self):
        return platform.node()

    def lock(self):
        """The test screen is showing: lock the computer to this window."""
        with self._lock_mutex:
            if self._locked:
                return True
            self._locked = True
        if self._kiosk and self._on_lock:
            threading.Thread(target=self._on_lock, name="lock", daemon=True).start()
        return True

    def unlock(self):
        """Sign-in or result screen: the candidate may use the computer normally."""
        with self._lock_mutex:
            if not self._locked:
                return True
            self._locked = False
        if self._kiosk and self._on_unlock:
            threading.Thread(target=self._on_unlock, name="unlock", daemon=True).start()
        return True

    def retry(self):
        self._schedule_connect()
        return True

    def exit_app(self):
        if self._kiosk and self._locked:
            if not self._token:
                return {"ok": False, "error": "Please ask the invigilator to close this window."}
            try:
                status = _http(self._server + "/api/session_status", token=self._token).get("status")
            except Exception:
                return {"ok": False, "error": "Could not confirm that your test is finished. Please try again."}
            if status != "completed":
                return {"ok": False, "error": "Please finish the test first."}
        self._close()
        return {"ok": True}

    def admin_exit(self, password):
        ok, error = self._check_password(password)
        if not ok:
            return {"ok": False, "error": error}
        self._close()
        return {"ok": True}

    def _desktop_bootstrap(self) -> dict:
        """Profile and machine name for the exam page (pywebview API is unreliable on remote URLs)."""
        from .config import load_shell_config

        cfg = load_shell_config()
        prof = cfg.get("profile") or self._cfg.get("profile") or {}
        if not prof.get("email"):
            prof = self._cfg.get("profile") or {}
        return {
            "profile": {"name": prof.get("name", ""), "email": prof.get("email", "")} if prof.get("email") else {},
            "machine": platform.node(),
        }

    def _exam_page_url(self, base: str) -> str:
        from . import __version__

        boot = self._desktop_bootstrap()
        prefix = f"{base.rstrip('/')}/exam/?v={__version__}"
        if boot.get("profile", {}).get("email"):
            raw = base64.urlsafe_b64encode(json.dumps(boot, separators=(",", ":")).encode()).decode().rstrip("=")
            return f"{prefix}#pyexam={raw}"
        return prefix

    def profile(self):
        """Install-time profile from pyexam.json, else last person registered on this PC on the server."""
        import os
        import urllib.parse

        boot = self._desktop_bootstrap()
        p = boot.get("profile") or {}
        if p.get("email"):
            self._cfg["profile"] = dict(p)
            return dict(p)
        p = self._cfg.get("profile") or {}
        if p.get("email"):
            return {"name": p.get("name", ""), "email": p.get("email", "")}
        if self._server:
            for machine in (platform.node(), os.environ.get("COMPUTERNAME", "")):
                machine = str(machine or "").strip()
                if not machine:
                    continue
                try:
                    q = urllib.parse.urlencode({"machine": machine})
                    body = _http(self._server + "/api/client-identity?" + q, timeout=4)
                    if body.get("email"):
                        self._cfg["profile"] = {"name": body.get("name", ""), "email": body["email"]}
                        return dict(self._cfg["profile"])
                except Exception:
                    continue
        return None

    def save_profile(self, name, email, password=""):
        """Register on the server and persist profile in pyexam.json."""
        from .exams import clean_email, valid_email
        name, email = " ".join(str(name or "").split()), clean_email(email)
        if not 2 <= len(name) <= 80:
            return {"ok": False, "error": "Please enter your full name."}
        if not valid_email(email):
            return {"ok": False, "error": "Please enter a valid email address."}
        if self.profile():
            ok, error = self._check_password(password)
            if not ok:
                return {"ok": False, "error": error}
        if not self._server:
            return {"ok": False, "error": "Cannot reach the test server. Ask the invigilator."}
        try:
            _http(self._server + "/api/register",
                  {"name": name, "email": email, "machine": platform.node()})
        except urllib.error.HTTPError as exc:
            try:
                detail = json.loads(exc.read().decode()).get("detail", "")
            except Exception:
                detail = ""
            return {"ok": False, "error": detail or "Could not save your details on the server."}
        except Exception:
            return {"ok": False, "error": "Could not reach the test server. Ask the invigilator."}
        prof = {"name": name, "email": email}
        self._cfg["profile"] = prof
        self._cfg.pop("_legacy_profile", None)
        from .config import write_pyexam_json
        write_pyexam_json(self._configured or self._server or "", prof)
        return {"ok": True, "profile": prof}

    def _check_password(self, password):
        ok = None
        if self._server:
            try:
                ok = bool(_http(self._server + "/api/kiosk/verify_exit", {"password": password or ""}).get("ok"))
            except urllib.error.HTTPError as exc:
                if exc.code == 429:
                    return False, "Too many attempts. Please wait a few minutes."
            except Exception:
                ok = None
        if ok is None and self._dev_local:
            from .config import DEFAULT_ADMIN_PASSWORD, verify_password
            from .config import hash_password as hp
            digest, salt = hp(DEFAULT_ADMIN_PASSWORD)
            ok = verify_password(password or "", digest, salt)
        if ok is None:
            return False, "Cannot verify password while offline."
        return (True, "") if ok else (False, "Wrong password.")

    # ---- internal
    def _close(self):
        self._locked = False
        if self._on_exit:
            self._on_exit()

    def _start_local_server(self) -> str | None:
        """Run the test server as its own background process. Keeping it out of this process means
        grading and saving never compete with the keyboard lock or the window, so nothing stutters.
        The process is tied to this app and closes with it."""
        import subprocess
        import time

        from .server import PORTS, port_free

        port = next((p for p in PORTS if port_free("127.0.0.1", p)), None)
        if port is None:
            return None
        if getattr(sys, "frozen", False):
            cmd = [sys.executable, "--serve-local", str(port)]
        else:
            cmd = [sys.executable, "-m", "exam_app.main", "--serve-local", str(port)]
        try:
            self._server_proc = subprocess.Popen(
                cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except OSError:
            return None
        _tie_to_this_process(self._server_proc)
        url = f"http://127.0.0.1:{port}"
        deadline = time.monotonic() + 40
        while time.monotonic() < deadline:
            if self._server_proc.poll() is not None:
                return None
            if server_alive(url):
                return url
            time.sleep(0.15)
        return None

    def _schedule_connect(self, *, on_gui: bool = False) -> None:
        if on_gui:
            self._connect()
        else:
            threading.Thread(target=self._connect, name="pyexam-connect", daemon=True).start()

    def _cancel_nav_timer(self) -> None:
        t = self._nav_timer
        self._nav_timer = None
        if t is not None:
            t.cancel()

    def _ui_show_status(self, message: str) -> None:
        if not self._run_on_ui or not self._window:
            return
        js = "document.querySelector('.box p')&&(document.querySelector('.box p').textContent=" + json.dumps(message) + ")"
        self._run_on_ui(lambda: self._window.evaluate_js(js))

    def _ui_open(self, url: str | None, reason: str) -> None:
        if not self._run_on_ui or not self._window:
            return

        def apply() -> None:
            self._cancel_nav_timer()
            if url:
                self._server = url
                self._window.load_url(self._exam_page_url(url))
                nav_deadline = threading.Timer(35.0, self._on_nav_timeout)
                self._nav_timer = nav_deadline
                nav_deadline.start()
            else:
                self._window.load_html(OFFLINE_PAGE.replace("__REASON__", reason or "No server is available."))

        self._run_on_ui(apply)

    def _on_nav_timeout(self) -> None:
        self._nav_timer = None
        self._ui_open(
            None,
            "The test page took too long to open. Check network or ask the invigilator.",
        )

    def _connect(self):
        """Find the server (background), then open the exam page on the UI thread."""
        if not self._connect_lock.acquire(blocking=False):
            return
        try:
            self._ui_show_status("Connecting…")
            reason = ""
            url = None
            if self._configured:
                url, reason = resolve_server_url(self._configured)
            elif self._dev_local:
                from .server import find_running
                url = self._server if self._server and server_alive(self._server) else find_running()
                if not url:
                    url = self._start_local_server()
                    if not url:
                        reason = "The test could not be started on this computer."
            else:
                from .config import is_frozen
                reason = (
                    "This copy of PyExam is not set up to use a test server. Re-run PyExam Setup or ask the invigilator."
                    if is_frozen()
                    else "Start the server (or pass --server) before opening PyExam."
                )
            if url and url != self._configured:
                self._configured = url
                from .config import save_shell_config
                save_shell_config({"server_url": url})
            self._ui_open(url, reason)
        finally:
            self._connect_lock.release()


def main(argv=None) -> None:
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) >= 2 and argv[0] == "--exec-student":  # used internally to run candidate code
        from .sandbox import run
        run(argv[1])
        return
    if argv and argv[0] == "--uninstall":  # Windows Settings > Apps > PyExam > Uninstall
        from .install import uninstall
        uninstall(argv)
        return
    if len(argv) >= 2 and argv[0] == "--serve-local":  # the background server started by the test app
        _serve_local(int(argv[1]))
        return

    from .config import APP_TITLE, load_shell_config, save_shell_config
    from .single import acquire_or_focus

    _install_error_log()
    from .config import load_shell_config as _migrate_config

    _migrate_config()  # rewrite legacy pyexam.json before the window opens

    if not acquire_or_focus("PyExamSecureTest", APP_TITLE):
        return  # already open: it was brought to the front

    p = argparse.ArgumentParser(prog="PyExam")
    p.add_argument("--server", help="test server address, e.g. http://192.168.1.10:8000")
    p.add_argument("--dev", action="store_true", help="normal window without lockdown")
    a, _ = p.parse_known_args(argv)

    from .client_defaults import bundled_server_url, canonical_client_server_url

    cfg = load_shell_config()
    baked = bundled_server_url()
    configured = canonical_client_server_url(a.server or cfg.get("server_url") or baked or "")
    cfg["server_url"] = configured
    if configured:
        save_shell_config(cfg)
    if configured and not configured.startswith(("http://", "https://")):
        configured = "http://" + configured

    import webview

    from .lockdown import ForegroundGuard, KeyboardBlocker

    kiosk = not a.dev
    shell = Shell(configured, kiosk, cfg, dev_local_server=a.dev and not configured)
    # Before sign-in the app is an ordinary window. It locks only when the test starts (see Shell.lock).
    window = webview.create_window(
        APP_TITLE, html=LOADING_PAGE, js_api=shell, maximized=True, resizable=True, easy_drag=False,
        width=1400, height=900, min_size=(1000, 680), background_color="#1e1e1e", text_select=True,
    )
    shell._window = window
    state = {"blocker": None, "hwnd": None, "mutex": threading.Lock()}

    def report_blocked(name: str):
        try:
            window.evaluate_js(f"window.reportBlocked && window.reportBlocked({json.dumps(name)})")
        except Exception:
            pass

    def on_window_thread(fn):
        """Run a window change on the window's own thread, queued (never waits). Changing the window from
        any other thread can deadlock the app, which is what froze it when a test started."""

        def safe():
            try:
                fn()
            except Exception:  # an error here must never take the app down
                pass

        form = getattr(window, "native", None)
        if form is None:
            # Edge WebView2 backend — no WinForms handle; run here (pywebview serializes navigation).
            safe()
            return
        try:
            from System import Action  # pythonnet, available with the WinForms backend
            form.BeginInvoke(Action(safe))
        except Exception:
            safe()

    shell._run_on_ui = on_window_thread

    def native_hwnd():
        return state.get("hwnd")  # read on the window thread; never touch the window from the guard thread

    guard = ForegroundGuard(APP_TITLE, should_run=lambda: shell._locked, get_hwnd=native_hwnd)

    def sync_lock():
        """Make the computer match the wanted state (shell._locked). Every lock/unlock request runs this,
        so even many quick requests in any order always end in the right state."""
        with state["mutex"]:
            want = shell._locked
            if want and state["blocker"] is None:
                state["blocker"] = KeyboardBlocker(on_blocked=report_blocked)
                state["blocker"].start()
            elif not want and state["blocker"] is not None:
                state["blocker"].stop()
                state["blocker"] = None

        def apply():  # runs on the window thread; reads the wanted state at that moment
            form = window.native
            want_now = shell._locked
            if want_now:
                if not getattr(form, "is_fullscreen", False):
                    form.toggle_fullscreen()
                form.TopMost = True
                form.Activate()
            else:
                form.TopMost = False
                if getattr(form, "is_fullscreen", False):
                    form.toggle_fullscreen()
                    from System.Windows.Forms import FormWindowState
                    form.WindowState = FormWindowState.Maximized
            state["hwnd"] = int(form.Handle.ToInt64())
        on_window_thread(apply)

    do_lock = do_unlock = sync_lock

    def do_exit():
        do_unlock()
        guard.stop()
        threading.Timer(0.1, window.destroy).start()

    shell._on_lock = do_lock
    shell._on_unlock = do_unlock
    shell._on_exit = do_exit
    window.events.closing += lambda: not shell._locked  # returning False cancels the close (test in progress)

    def hard_exit():
        if shell._server_proc is not None:
            try:
                shell._server_proc.terminate()
            except Exception:
                pass
        import os
        os._exit(0)

    window.events.closed += hard_exit  # end at once: reopening the app right away must always work

    def on_loaded():
        shell._cancel_nav_timer()
        boot = shell._desktop_bootstrap()
        if boot.get("profile", {}).get("email"):
            try:
                window.evaluate_js(_legacy_exam_bootstrap_js(boot))
            except Exception:
                pass

    window.events.loaded += on_loaded

    def on_started():
        if kiosk:
            guard.start()  # idle until the test starts
        shell._schedule_connect(on_gui=True)

    webview.start(on_started, private_mode=True, debug=False, gui="edgechromium" if sys.platform == "win32" else None)
    # The window is gone: end at once (and take the background server with us) so that opening the
    # app again right away always works, instead of waiting for slow library clean-up.
    if shell._server_proc is not None:
        try:
            shell._server_proc.terminate()
        except Exception:
            pass
    import os
    os._exit(0)


if __name__ == "__main__":
    from ._bootstrap import ensure_env
    ensure_env("exam_app.main", console=False)
    main()
