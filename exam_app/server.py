"""FastAPI server: exam API for candidates, admin portal API, and both web UIs.

    python -m exam_app.server                      http://127.0.0.1:8000
    python -m exam_app.server --host 0.0.0.0       reachable from the lab PCs

Admin portal:  http://<server>:8000/admin/
Exam page:     http://<server>:8000/exam/   (opened by the locked desktop app)
"""

from __future__ import annotations

import argparse
import asyncio
import json
import time
from collections import defaultdict, deque
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Body, Depends, FastAPI, Header, HTTPException, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from . import __version__, excel, runner
from .admin_service import AdminService
from .config import (
    DB_PATH,
    DEFAULT_PORT,
    SERVER_BIND_HOST,
    WEB_DIR,
    client_server_url_from_request,
    config_summary,
    installer_search_paths,
    resolve_installer_file,
)
from .installer_asset import ensure_installer_available, startup_installer_report
from .db import Database
from .exams import ExamStore, ValidationError
from .service import CandidateService, ExamError

ADMIN_COOKIE = "pyexam_admin"
def _download_page_html(exe_url: str, json_url: str) -> str:
    return f"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<title>Download PyExam</title><meta name="viewport" content="width=device-width,initial-scale=1">
<style>body{{font-family:system-ui,sans-serif;max-width:520px;margin:3rem auto;padding:0 1rem}}
a.dl{{display:inline-block;margin-top:1rem;padding:12px 22px;background:#2563eb;color:#fff;
text-decoration:none;border-radius:8px;font-weight:600}}a.dl:hover{{background:#1d4ed8}}</style></head>
<body><h1>PyExam for Windows</h1>
<p>Download and run <b>PyExam-Setup.exe</b> on each lab computer. The installer already points at this server.</p>
<p><a class="dl" href="{exe_url}" download="PyExam-Setup.exe">Download PyExam-Setup.exe</a></p>
<p><a href="{json_url}" download="pyexam.json">Optional: lab setup file</a> (only if you need a custom address).</p>
</body></html>"""


DEFAULT_INSTRUCTIONS = [
    "The test opens full screen and cannot be closed or switched away from until you finish.",
    "For coding questions read input with input() and print the answer with print(). Output must match exactly.",
    "Run executes your code with your own input. Run samples checks the visible examples.",
    "Submit answer saves that version of your code. You can submit many times; your best submitted answer counts.",
    "Every answer is checked against all tests, including hidden ones. In the PyExam app this happens when you finish; on the web, when you submit.",
    "Multiple-choice answers are saved as soon as you pick them.",
    "Your work is saved automatically. When time runs out the test is submitted for you.",
    "Leaving the test window, or trying to (Task View, touchpad swipes, the Windows key, Alt+Tab), counts as a warning. Pasting from outside is blocked.",
]


def create_app(db_path: Path | None = None) -> FastAPI:
    global LISTEN_HOST
    LISTEN_HOST = SERVER_BIND_HOST
    db = Database(db_path or DB_PATH)
    store = ExamStore(db)
    cand = CandidateService(db, store)
    admin = AdminService(db, store, cand)
    admin.ensure_default_admin()
    store.seed_sample()

    installer_startup = startup_installer_report()

    @asynccontextmanager
    async def lifespan(_app):
        async def sweeper():
            while True:
                try:
                    await run_in_threadpool(cand.finalize_expired)
                except Exception:  # keep sweeping no matter what
                    pass
                await asyncio.sleep(5)
        task = asyncio.create_task(sweeper())
        inst = "installer=ok" if installer_startup.get("ok") else "installer=missing"
        db.log_event(None, "server_start", f"version={__version__} {inst} db={DB_PATH}")
        yield
        task.cancel()

    app = FastAPI(title="PyExam", version=__version__, lifespan=lifespan, docs_url=None, redoc_url=None)
    app.state.db, app.state.store, app.state.cand, app.state.admin = db, store, cand, admin
    # The desktop app shows the exam screen from its own files (http://127.0.0.1:<port>) and calls the candidate
    # API here. Only this PC's own origin is allowed, and no cookies: the admin portal stays same-site only.
    from fastapi.middleware.cors import CORSMiddleware
    app.add_middleware(CORSMiddleware, allow_origin_regex=r"^http://127\.0\.0\.1:\d+$", allow_credentials=False,
                       allow_methods=["GET", "POST"], allow_headers=["Content-Type", "X-Session-Token"], max_age=3600)

    @app.exception_handler(ExamError)
    async def _exam_error(_req, exc: ExamError):
        return JSONResponse({"detail": str(exc)}, status_code=exc.status)

    @app.exception_handler(ValidationError)
    async def _validation_error(_req, exc: ValidationError):
        return JSONResponse({"detail": str(exc)}, status_code=400)

    @app.middleware("http")
    async def _no_cache(request: Request, call_next):
        resp = await call_next(request)
        if request.url.path.startswith(("/api/", "/admin/api/")):
            resp.headers["Cache-Control"] = "no-store"
        elif not request.url.path.startswith("/vendor/"):
            resp.headers["Cache-Control"] = "no-cache"  # always check for the latest screens after an update
        resp.headers["X-Content-Type-Options"] = "nosniff"
        return resp

    # ================================================================ candidate
    def token_of(x_session_token: str = Header(default="")) -> str:
        return x_session_token

    def client_ip(request: Request) -> str:
        return request.client.host if request.client else ""

    @app.get("/api/ping")
    def ping():
        return {"ok": True, "app": "pyexam", "version": __version__}

    def _installer_file():
        return resolve_installer_file()

    def _installer_download_url(request: Request) -> str | None:
        if not _installer_file():
            return None
        return client_server_url_from_request(request) + "/api/download/pyexam-setup.exe"

    def _serve_installer():
        path = _installer_file() or ensure_installer_available()
        if not path:
            tried = ", ".join(str(p) for p in installer_search_paths())
            raise HTTPException(
                404,
                f"PyExam-Setup.exe not found. Run: APP_ENV=server .venv/bin/python -m exam_app.publish_installer "
                f"(needs exam_app/bundled/PyExam-Setup.exe from git). Checked: {tried}",
            )
        return FileResponse(
            path,
            media_type="application/octet-stream",
            filename="PyExam-Setup.exe",
            headers={"Content-Disposition": 'attachment; filename="PyExam-Setup.exe"'},
        )

    @app.get("/api/download/status")
    def download_status(request: Request):
        path = _installer_file() or ensure_installer_available()
        url = _installer_download_url(request) if path else None
        if path and not url:
            url = client_server_url_from_request(request) + "/api/download/pyexam-setup.exe"
        return {
            "available": bool(url),
            "url": url,
            "version": __version__,
            "file": str(path) if path else None,
            "checked_paths": [str(p) for p in installer_search_paths()],
        }

    @app.get("/api/download/pyexam-setup.exe", include_in_schema=False)
    def download_installer_api():
        return _serve_installer()

    @app.get("/api/download/", include_in_schema=False)
    @app.get("/api/download", include_in_schema=False)
    def download_page_api(request: Request):
        url = _installer_download_url(request)
        if not url:
            return HTMLResponse(
                "<!DOCTYPE html><html><body style='font-family:sans-serif;padding:2rem'>"
                "<h1>PyExam download</h1><p>Installer not uploaded yet. Set <code>[installer] path</code> in "
                "<code>config.server.ini</code> and copy <b>PyExam-Setup.exe</b> there.</p></body></html>",
                status_code=404,
            )
        pub = client_server_url_from_request(request)
        return HTMLResponse(_download_page_html(url, f"{pub}/api/download/pyexam.json"))

    @app.get("/api/exams")
    def exams_available():
        return {"exams": cand.active_exams()}

    @app.post("/api/login")
    def login(request: Request, data: dict = Body(...)):
        return cand.login(data.get("exam_id"), data.get("name"), data.get("candidate_id"),
                          data.get("access_code", ""), str(data.get("machine", ""))[:80], client_ip(request))

    @app.post("/api/register")
    def register(request: Request, data: dict = Body(...)):
        return cand.register(data.get("name", ""), data.get("email", ""), str(data.get("machine", ""))[:80],
                             client_ip(request))

    @app.post("/api/my-tests")
    def my_tests(data: dict = Body(...)):
        return cand.my_tests(data.get("email", ""))

    @app.post("/api/my-result")
    def my_result(data: dict = Body(...)):
        return cand.my_result(data.get("email", ""), data.get("attempt_id"))

    @app.post("/api/start")
    def start(request: Request, data: dict = Body(...)):
        return cand.login_profile(data.get("exam_id"), data.get("email", ""), data.get("access_code", ""),
                                  str(data.get("machine", ""))[:80], client_ip(request), bool(data.get("offline")))

    @app.post("/api/heartbeat")
    def heartbeat(data: dict = Body(default={}), token: str = Depends(token_of)):
        return cand.heartbeat(token, data)

    @app.post("/api/upload")
    def upload(data: dict = Body(...), token: str = Depends(token_of)):
        return cand.upload(token, data)

    @app.get("/api/state")
    def state(token: str = Depends(token_of)):
        return cand.state(token)

    @app.post("/api/save_code")
    def save_code(data: dict = Body(...), token: str = Depends(token_of)):
        return cand.save_code(token, data.get("qid"), data.get("code", ""))

    @app.post("/api/answer_mcq")
    def answer_mcq(data: dict = Body(...), token: str = Depends(token_of)):
        return cand.answer_mcq(token, data.get("qid"), data.get("choices", []))

    @app.post("/api/run")
    def run(data: dict = Body(...), token: str = Depends(token_of)):
        return cand.run(token, data.get("qid"), data.get("code", ""), data.get("stdin", ""))

    @app.post("/api/run_samples")
    def run_samples(data: dict = Body(...), token: str = Depends(token_of)):
        return cand.grade(token, data.get("qid"), data.get("code", ""), "samples")

    @app.post("/api/submit")
    def submit(data: dict = Body(...), token: str = Depends(token_of)):
        return cand.grade(token, data.get("qid"), data.get("code", ""), "submit")

    @app.post("/api/event")
    def event(data: dict = Body(...), token: str = Depends(token_of)):
        return cand.log_event(token, data.get("type", ""), data.get("detail", ""))

    @app.post("/api/finish")
    def finish(data: dict = Body(default={}), token: str = Depends(token_of)):
        return cand.finish(token, data.get("reason", "submitted"))

    @app.get("/api/session_status")
    def session_status(token: str = Depends(token_of)):
        s = cand.session(token)
        return {"status": s["status"]}

    exit_attempts: dict[str, deque] = defaultdict(deque)

    def throttle(key: str, limit: int = 10, window: int = 600):
        q = exit_attempts[key]
        now = time.time()
        while q and now - q[0] > window:
            q.popleft()
        if len(q) >= limit:
            raise HTTPException(429, "Too many attempts. Wait a few minutes.")
        q.append(now)

    @app.post("/api/kiosk/verify_exit")
    def verify_exit(request: Request, data: dict = Body(...)):
        throttle("exit:" + client_ip(request))
        ok = admin.check_exit_password(data.get("password", ""))
        db.log_event(None, "kiosk_exit_ok" if ok else "kiosk_exit_failed", f"ip={client_ip(request)}")
        return {"ok": ok}

    # ==================================================================== admin
    def current_admin(request: Request) -> dict:
        a = admin.admin_for(request.cookies.get(ADMIN_COOKIE))
        if not a:
            raise HTTPException(401, "Please sign in.")
        return a

    A = Depends(current_admin)
    base = "/admin/api"

    @app.post(f"{base}/login")
    def admin_login(request: Request, response: Response, data: dict = Body(...)):
        throttle("admin:" + client_ip(request))
        token = admin.login(data.get("username"), data.get("password"))
        if not token:
            raise HTTPException(401, "Wrong username or password.")
        response.set_cookie(ADMIN_COOKIE, token, httponly=True, samesite="strict", max_age=12 * 3600, path="/")
        return {"ok": True}

    @app.post(f"{base}/logout")
    def admin_logout(request: Request, response: Response):
        admin.logout(request.cookies.get(ADMIN_COOKIE, ""))
        response.delete_cookie(ADMIN_COOKIE, path="/")
        return {"ok": True}

    @app.get(f"{base}/me")
    def me(a: dict = A):
        return {**a, "exit_password_default": admin.exit_password_info()["is_default"]}

    @app.post(f"{base}/password")
    def change_pw(data: dict = Body(...), a: dict = A):
        admin.change_password(a["id"], data.get("current", ""), data.get("new", ""))
        return {"ok": True}

    @app.get(f"{base}/dashboard")
    def dashboard(a: dict = A):
        return admin.dashboard()

    # ---- exams
    @app.get(f"{base}/exams")
    def list_exams(a: dict = A):
        return {"exams": store.list_exams()}

    @app.post(f"{base}/exams")
    def create_exam(data: dict = Body(...), a: dict = A):
        data = {**data, "is_active": 0}
        return {"id": store.create_exam(data)}

    def exam_or_404(exam_id: int) -> dict:
        e = store.get_exam(exam_id)
        if not e:
            raise HTTPException(404, "Exam not found.")
        return e

    @app.get(f"{base}/exams/{{exam_id}}")
    def get_exam(exam_id: int, a: dict = A):
        return exam_or_404(exam_id)

    @app.put(f"{base}/exams/{{exam_id}}")
    def update_exam(exam_id: int, data: dict = Body(...), a: dict = A):
        e = exam_or_404(exam_id)
        data = {**data, "is_active": e["is_active"]}
        for k in ("audience", "starts_at", "ends_at"):  # not sent = keep as it is
            data.setdefault(k, e.get(k, ""))
        store.update_exam(exam_id, data)
        return {"ok": True}

    @app.post(f"{base}/exams/{{exam_id}}/active")
    def set_active(exam_id: int, data: dict = Body(...), a: dict = A):
        exam_or_404(exam_id)
        store.set_active(exam_id, bool(data.get("active")))
        return {"ok": True}

    @app.delete(f"{base}/exams/{{exam_id}}")
    def delete_exam(exam_id: int, a: dict = A):
        store.delete_exam(exam_id)
        return {"ok": True}

    @app.post(f"{base}/exams/{{exam_id}}/duplicate")
    def duplicate_exam(exam_id: int, a: dict = A):
        exam_or_404(exam_id)
        return {"id": store.duplicate(exam_id)}

    @app.get(f"{base}/exams/{{exam_id}}/export")
    def export_exam(exam_id: int, a: dict = A):
        e = exam_or_404(exam_id)
        name = "".join(c if c.isalnum() else "_" for c in e["title"])[:60] or "exam"
        return Response(json.dumps(store.export_exam(exam_id), indent=2), media_type="application/json",
                        headers={"Content-Disposition": f'attachment; filename="{name}.json"'})

    @app.post(f"{base}/exams/import")
    def import_exam(data: dict = Body(...), a: dict = A):
        return {"id": store.import_exam(data)}

    # ---- questions
    @app.post(f"{base}/exams/{{exam_id}}/questions")
    def add_question(exam_id: int, data: dict = Body(...), a: dict = A):
        exam_or_404(exam_id)
        return {"id": store.save_question(exam_id, data)}

    @app.put(f"{base}/exams/{{exam_id}}/questions/{{qid}}")
    def update_question(exam_id: int, qid: int, data: dict = Body(...), a: dict = A):
        q = store.get_question(qid)
        if not q or q["exam_id"] != exam_id:
            raise HTTPException(404, "Question not found.")
        store.save_question(exam_id, {**data, "type": q["type"]}, qid)
        return {"id": qid}

    @app.delete(f"{base}/exams/{{exam_id}}/questions/{{qid}}")
    def delete_question(exam_id: int, qid: int, a: dict = A):
        store.delete_question(exam_id, qid)
        return {"ok": True}

    @app.post(f"{base}/exams/{{exam_id}}/reorder")
    def reorder(exam_id: int, data: dict = Body(...), a: dict = A):
        store.reorder(exam_id, data.get("ids", []))
        return {"ok": True}

    # ---- tools for writing questions
    @app.post(f"{base}/tools/run")
    def tool_run(data: dict = Body(...), a: dict = A):
        return runner.run_code(data.get("code", ""), data.get("stdin", ""), float(data.get("timeout", 5)))

    @app.post(f"{base}/tools/outputs")
    def tool_outputs(data: dict = Body(...), a: dict = A):
        """Run the reference solution on every test input to fill 'expected'."""
        code, timeout = data.get("code", ""), float(data.get("timeout", 5))
        return {"results": [runner.run_code(code, inp, timeout) for inp in data.get("inputs", [])]}

    @app.post(f"{base}/tools/grade")
    def tool_grade(data: dict = Body(...), a: dict = A):
        return runner.grade(data.get("code", ""), data.get("tests", []), float(data.get("timeout", 5)), reveal_hidden=True)

    # ---- Excel
    XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

    def xlsx(data: bytes, filename: str) -> Response:
        return Response(data, media_type=XLSX, headers={"Content-Disposition": f'attachment; filename="{filename}"'})

    def safe_name(title: str) -> str:
        return "".join(c if c.isalnum() or c in " -_" else "_" for c in title).strip()[:60] or "test"

    def uploaded(data: dict) -> bytes:
        """Decode an uploaded workbook from the request body (in memory only — not written to disk)."""
        import base64
        raw = str(data.get("file", ""))
        if "," in raw[:100]:
            raw = raw.split(",", 1)[1]  # data URL
        try:
            content = base64.b64decode(raw, validate=False)
        except Exception:
            raise ValidationError("The file could not be read.")
        if not content:
            raise ValidationError("Please choose an Excel file.")
        if len(content) > 15 * 1024 * 1024:
            raise ValidationError("The file is too large (max 15 MB).")
        return content

    @app.get(f"{base}/excel/template")
    def excel_template(a: dict = A):
        return xlsx(excel.template_bytes(), "PyExam question template.xlsx")

    @app.post(f"{base}/excel/preview")
    def excel_preview(data: dict = Body(...), a: dict = A):
        res = excel.finalize(excel.parse_workbook(uploaded(data)))
        return {"questions": [excel.summary(q) for q in res["questions"]], "errors": res["errors"],
                "settings": res["settings"]}

    @app.post(f"{base}/exams/{{exam_id}}/excel/import")
    def excel_import(exam_id: int, data: dict = Body(...), a: dict = A):
        exam_or_404(exam_id)
        res = excel.finalize(excel.parse_workbook(uploaded(data)))
        for q in res["questions"]:
            store.save_question(exam_id, excel.strip_private(q))
        return {"added": len(res["questions"]), "errors": res["errors"]}

    @app.post(f"{base}/excel/new-test")
    def excel_new_test(data: dict = Body(...), a: dict = A):
        res = excel.finalize(excel.parse_workbook(uploaded(data)))
        if not res["questions"]:
            raise ValidationError("No valid questions were found in the file.")
        st = res["settings"]
        title = (str(data.get("title") or "").strip() or st.get("title") or "Imported test")
        exam_id = store.create_exam({
            "title": title, "description": st.get("description", ""),
            "duration_minutes": st.get("duration_minutes", 60), "access_code": st.get("access_code", ""),
            "instructions": st.get("instructions") or DEFAULT_INSTRUCTIONS})
        for q in res["questions"]:
            store.save_question(exam_id, excel.strip_private(q))
        return {"id": exam_id, "added": len(res["questions"]), "errors": res["errors"]}

    @app.get(f"{base}/exams/{{exam_id}}/export.xlsx")
    def export_xlsx(exam_id: int, a: dict = A):
        e = exam_or_404(exam_id)
        return xlsx(excel.exam_bytes(e), f"{safe_name(e['title'])}.xlsx")

    @app.get(f"{base}/exams/{{exam_id}}/results.xlsx")
    def results_xlsx(exam_id: int, a: dict = A):
        e = exam_or_404(exam_id)
        return xlsx(excel.results_bytes(e, admin.results(exam_id), admin.per_question_scores(exam_id)),
                    f"{safe_name(e['title'])} - results.xlsx")

    # ---- results & monitoring
    @app.get(f"{base}/exams/{{exam_id}}/results")
    def results(exam_id: int, a: dict = A):
        e = exam_or_404(exam_id)
        return {"exam": {"id": e["id"], "title": e["title"], "total_points": e["total_points"],
                         "is_active": e["is_active"], "question_count": len(e["questions"])},
                "rows": admin.results(exam_id)}

    @app.get(f"{base}/exams/{{exam_id}}/results.csv")
    def results_csv(exam_id: int, a: dict = A):
        e = exam_or_404(exam_id)
        name = "".join(c if c.isalnum() else "_" for c in e["title"])[:60] or "results"
        return PlainTextResponse("﻿" + admin.results_csv(exam_id), media_type="text/csv",
                                 headers={"Content-Disposition": f'attachment; filename="{name}_results.csv"'})

    @app.get(f"{base}/sessions/{{sid}}")
    def session_detail(sid: int, a: dict = A):
        return admin.session_detail(sid)

    @app.get(f"{base}/sessions/{{sid}}/snapshots/{{qid}}")
    def snapshots(sid: int, qid: int, a: dict = A):
        return {"snapshots": admin.snapshots(sid, qid)}

    @app.get(f"{base}/runs/{{rid}}")
    def run_detail(rid: int, a: dict = A):
        return admin.run_detail(rid)

    @app.post(f"{base}/sessions/{{sid}}/end")
    def end_session(sid: int, a: dict = A):
        admin.end_session(sid, a["username"])
        return {"ok": True}

    @app.post(f"{base}/sessions/{{sid}}/extend")
    def extend_session(sid: int, data: dict = Body(...), a: dict = A):
        admin.extend_session(sid, int(data.get("minutes", 0)), a["username"])
        return {"ok": True}

    @app.post(f"{base}/sessions/{{sid}}/reset")
    def reset_session(sid: int, a: dict = A):
        admin.reset_session(sid, a["username"])
        return {"ok": True}

    # ---- candidates
    @app.get(f"{base}/candidates")
    def candidates(a: dict = A):
        return {"candidates": admin.candidates()}

    @app.get(f"{base}/candidates/{{cid}}")
    def candidate(cid: int, a: dict = A):
        return admin.candidate_attempts(cid)

    @app.put(f"{base}/candidates/{{cid}}")
    def rename_candidate(cid: int, data: dict = Body(...), a: dict = A):
        admin.rename_candidate(cid, data.get("name", ""))
        return {"ok": True}

    @app.post(f"{base}/candidates")
    def add_candidate(data: dict = Body(...), a: dict = A):
        return admin.add_candidate(data.get("name", ""), data.get("email", ""))

    @app.delete(f"{base}/candidates/{{cid}}")
    def delete_candidate(cid: int, a: dict = A):
        admin.delete_candidate(cid)
        return {"ok": True}

    # ---- admins & settings
    @app.get(f"{base}/admins")
    def admins(a: dict = A):
        return {"admins": admin.list_admins()}

    @app.post(f"{base}/admins")
    def add_admin(data: dict = Body(...), a: dict = A):
        admin.add_admin(data.get("username"), data.get("password"))
        return {"ok": True}

    @app.delete(f"{base}/admins/{{admin_id}}")
    def delete_admin(admin_id: int, a: dict = A):
        admin.delete_admin(a["id"], admin_id)
        return {"ok": True}

    @app.post(f"{base}/settings/exit-password")
    def set_exit_password(data: dict = Body(...), a: dict = A):
        admin.set_exit_password(data.get("password", ""))
        return {"ok": True}

    @app.get("/api/download/pyexam.json", include_in_schema=False)
    def download_client_config(request: Request):
        url = client_server_url_from_request(request)
        if not url:
            raise HTTPException(404, "No public client URL configured.")
        body = json.dumps({"server_url": url}, indent=2)
        return Response(
            body,
            media_type="application/json",
            headers={"Content-Disposition": 'attachment; filename="pyexam.json"'},
        )

    @app.get(f"{base}/lab")
    def lab_info(request: Request, a: dict = A):
        setup = _installer_download_url(request)
        return {
            "shared": LISTEN_HOST == "0.0.0.0",
            "address": client_server_url_from_request(request),
            "setup_download": setup,
            "setup_available": bool(setup),
        }

    @app.get(f"{base}/installer")
    def installer_meta(request: Request, a: dict = A):
        setup = _installer_download_url(request)
        return {"available": bool(setup), "url": setup}

    @app.get(f"{base}/lab/setup-file")
    def lab_setup_file(request: Request, a: dict = A):
        url = client_server_url_from_request(request)
        if not url:
            raise HTTPException(
                404,
                "Set [client] public_url in config.server.ini so lab PCs get the correct address.",
            )
        cfg = json.dumps({"server_url": url}, indent=2)
        return Response(cfg, media_type="application/json",
                        headers={"Content-Disposition": 'attachment; filename="pyexam.json"'})

    @app.get(f"{base}/first-run")
    def first_run():
        """Only tells the sign-in page whether the default admin password is still in use."""
        return {"default_password": bool(db.scalar("SELECT COUNT(*) FROM admins WHERE must_change=1 AND username='admin'"))}

    @app.get("/download/pyexam-setup.exe", include_in_schema=False)
    def download_installer_legacy():
        return _serve_installer()

    @app.get("/download/", include_in_schema=False)
    @app.get("/download", include_in_schema=False)
    def download_page_legacy(request: Request):
        return download_page_api(request)

    # ============================================================= web pages
    @app.get("/", include_in_schema=False)
    def root():
        return RedirectResponse("/admin/")

    @app.get("/exam", include_in_schema=False)
    def exam_slash():
        return RedirectResponse("/exam/")

    @app.get("/admin", include_in_schema=False)
    def admin_slash():
        return RedirectResponse("/admin/")

    # The two app pages are served with a version tag on their files, so an updated app never shows old screens.
    stamp = f"{__version__}-{int(time.time())}"

    def page(folder: str):
        html = (WEB_DIR / folder / "index.html").read_text(encoding="utf-8").replace("__V__", stamp)
        return HTMLResponse(html, headers={"Cache-Control": "no-store"})

    @app.get("/exam/", include_in_schema=False)
    def exam_page():
        return page("exam")

    @app.get("/admin/", include_in_schema=False)
    def admin_page():
        return page("admin")

    app.mount("/vendor", StaticFiles(directory=WEB_DIR / "vendor"), name="vendor")
    app.mount("/shared", StaticFiles(directory=WEB_DIR / "shared"), name="shared")
    app.mount("/exam", StaticFiles(directory=WEB_DIR / "exam", html=True), name="exam")
    app.mount("/admin", StaticFiles(directory=WEB_DIR / "admin", html=True), name="admin")
    return app


def serve(host: str = "127.0.0.1", port: int = DEFAULT_PORT, log_level: str = "warning") -> None:
    import uvicorn
    uvicorn.run(create_app(), host=host, port=port, log_level=log_level)


PORTS = range(DEFAULT_PORT, DEFAULT_PORT + 11)
LISTEN_HOST = "127.0.0.1"  # where the running server accepts connections (set by the launchers)


def port_free(host: str, port: int) -> bool:
    """True if nothing at all is using this port (on any address of this PC)."""
    import socket
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):  # Windows: otherwise two servers could share one port
            s.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        try:
            s.bind(("0.0.0.0", port))
            return True
        except OSError:
            return False


def start_in_background(host: str = "127.0.0.1", quiet: bool = True) -> int:
    """Start the server in a background thread on the first free port; return the port.
    Raises RuntimeError with a plain-language message if it cannot start."""
    import sys
    import threading
    import time as _t

    import uvicorn

    global LISTEN_HOST
    LISTEN_HOST = host
    app = create_app()
    for port in PORTS:
        if not port_free(host, port):
            continue
        cfg = uvicorn.Config(app, host=host, port=port, log_level="warning",
                             log_config=None if (quiet or sys.stderr is None) else uvicorn.config.LOGGING_CONFIG)
        srv = uvicorn.Server(cfg)
        th = threading.Thread(target=srv.run, name="pyexam-server", daemon=True)
        th.start()
        for _ in range(200):
            if srv.started:
                return port
            if not th.is_alive():
                break
            _t.sleep(0.05)
    raise RuntimeError("The test server could not be started on this computer.")


def find_running(host: str = "127.0.0.1") -> str | None:
    """Return the address of a PyExam server already running on this PC, if any."""
    import json as _json
    import urllib.request

    for port in PORTS:
        if port_free("127.0.0.1", port):
            continue  # nothing listening there (checking this is instant; connecting would take ~2 s on Windows)
        url = f"http://{host}:{port}"
        try:
            with urllib.request.urlopen(url + "/api/ping", timeout=0.6) as r:
                if _json.loads(r.read()).get("app") == "pyexam":
                    return url
        except Exception:
            continue
    return None


def lan_address() -> str:
    """This PC's address on the local network (no data is sent anywhere)."""
    import socket
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("10.255.255.255", 1))
            return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"


def main(argv=None) -> None:
    """PyExam Admin: start the server for this PC and the lab, then open the admin portal."""
    import sys
    import time as _t
    import webbrowser

    argv = sys.argv[1:] if argv is None else argv
    if len(argv) >= 2 and argv[0] == "--exec-student":  # used internally to run candidate code
        from .sandbox import run
        run(argv[1])
        return
    p = argparse.ArgumentParser(prog="PyExam Admin")
    p.add_argument("--host", default=SERVER_BIND_HOST,
                   help="Listen address (set in config.server.ini / config.dev.ini, or override here)")
    p.add_argument("--no-browser", action="store_true")
    a, _ = p.parse_known_args(argv)

    from .single import acquire
    running = find_running()
    if not acquire("PyExamAdmin") or running:
        url = running or f"http://127.0.0.1:{DEFAULT_PORT}"
        if not a.no_browser:
            webbrowser.open(url + "/admin/")
        print("PyExam Admin is already running. The admin portal has been opened in your browser.")
        _t.sleep(3)
        return

    print("Starting PyExam Admin...")
    try:
        port = start_in_background(a.host, quiet=False)
    except Exception as exc:  # noqa: BLE001
        print(f"\n{exc}\nPlease close other PyExam windows and try again.")
        input("Press Enter to close.")
        return
    local = f"http://127.0.0.1:{port}/admin/"
    lab = f"http://{lan_address()}:{port}"
    cfg = config_summary()
    print()
    print("  PyExam Admin is running.")
    print(f"  Profile      : {cfg['profile']}")
    print(f"  Admin portal : {local}")
    if a.host == "0.0.0.0":
        print(f"  Lab address  : {lab}")
    print(f"  Database     : {cfg['database']}")
    print()
    print("  Keep this window open while tests are running. Close it to stop.")
    if not a.no_browser:
        webbrowser.open(local)
    try:
        while True:
            _t.sleep(3600)
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    from ._bootstrap import ensure_env
    ensure_env("exam_app.server", console=True)
    main()
