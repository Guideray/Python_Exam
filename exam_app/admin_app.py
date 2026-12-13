"""PyExam Admin: double-click to start the test server and open the admin portal in its own window.

While this window is open, candidates on this PC and on lab PCs can take tests.
"""

from __future__ import annotations

import sys
import threading

ADMIN_TITLE = "PyExam Admin"

LOADING = """<!DOCTYPE html><html><head><meta charset="utf-8"><style>
html,body{margin:0;height:100%;background:#1e1e1e;color:#d4d4d4;font:16px 'Segoe UI',sans-serif}
body{display:flex;align-items:center;justify-content:center;text-align:center}
.spin{width:38px;height:38px;margin:0 auto 18px;border-radius:50%;border:3px solid #37373d;border-top-color:#3794ff;
animation:s 1s linear infinite}@keyframes s{to{transform:rotate(360deg)}}
h1{color:#fff;font-weight:600;font-size:24px;margin:0 0 8px}.logo{font-family:Consolas,monospace;color:#4ec9b0}
p{color:#9d9d9d}</style></head><body><div><div class="spin"></div>
<h1><span class="logo">&gt;_</span> PyExam Admin</h1><p id="t">Starting…</p></div></body></html>"""

FAILED = """<!DOCTYPE html><html><head><meta charset="utf-8"><style>
html,body{margin:0;height:100%;background:#1e1e1e;color:#d4d4d4;font:16px 'Segoe UI',sans-serif}
body{display:flex;align-items:center;justify-content:center;text-align:center}h1{color:#fff;font-size:22px}
p{color:#9d9d9d;max-width:520px}</style></head><body><div><h1>PyExam Admin could not start</h1>
<p>Please close any other PyExam windows, then open PyExam Admin again. If it still does not start, restart the computer.</p>
</div></body></html>"""


def main(argv=None) -> None:
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) >= 2 and argv[0] == "--exec-student":  # used internally to run candidate code
        from .sandbox import run
        run(argv[1])
        return

    from .single import acquire_or_focus

    if not acquire_or_focus("PyExamAdminWindow", ADMIN_TITLE):
        return

    import webview

    window = webview.create_window(ADMIN_TITLE, html=LOADING, width=1440, height=920, min_size=(1000, 650),
                                   background_color="#1e1e1e", maximized=True)

    window.events.closed += lambda: __import__("os")._exit(0)  # end at once so reopening works right away

    def start():
        from .config import SERVER_BIND_HOST
        from .server import find_running, start_in_background
        try:
            url = find_running()
            if not url:
                url = f"http://127.0.0.1:{start_in_background(SERVER_BIND_HOST, quiet=True)}"
            window.load_url(url + "/admin/")
        except Exception:
            window.load_html(FAILED)

    webview.start(lambda: threading.Thread(target=start, daemon=True).start(), private_mode=False,
                  storage_path=None, debug=False, gui="edgechromium" if sys.platform == "win32" else None)
    import os
    os._exit(0)  # window closed: stop the server and exit immediately, so reopening works right away


if __name__ == "__main__":
    from ._bootstrap import ensure_env
    ensure_env("exam_app.admin_app", console=False)
    main()
