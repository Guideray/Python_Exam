"""End-to-end checks for the runner, the candidate API and the admin API.

    .venv\\Scripts\\python -m pytest tests -q
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi.testclient import TestClient  # noqa: E402

from exam_app import runner  # noqa: E402
from exam_app.config import SAMPLE_EXAM_PATH  # noqa: E402
from exam_app.server import create_app  # noqa: E402


# ------------------------------------------------------------------ runner
def test_sample_exam_reference_solutions_pass():
    exam = json.loads(SAMPLE_EXAM_PATH.read_text(encoding="utf-8"))
    for q in exam["questions"]:
        if q["type"] == "code":
            g = runner.grade(q["reference_solution"], q["tests"])
            assert g["passed"] == g["total"], (q["title"], g)


@pytest.mark.parametrize("code,stdin,expect_in_err", [
    ('# a\n print("madhu")', "", "IndentationError"),            # the bug report: must NOT time out
    ("a = int(input())\nprint(a)", "", "Hint: your program called input()"),
    ("print(1/0)", "", "ZeroDivisionError"),
    ("open(r'C:/Windows/win.ini').read()", "", "not allowed"),
    ("import os; os.system('echo hi')", "", "not allowed"),
    ("import socket; socket.create_connection(('example.com', 80))", "", "not allowed"),
])
def test_errors_return_fast_with_message(code, stdin, expect_in_err):
    r = runner.run_code(code, stdin, timeout=5)
    assert not r["timed_out"], r
    assert r["duration_ms"] < 4000
    assert expect_in_err in r["stderr"]


def test_ok_and_timeout_and_files_in_own_folder():
    assert runner.run_code('print("madhu")')["stdout"] == "madhu\n"
    assert runner.run_code("open('f.txt','w').write('x'); print(open('f.txt').read())")["stdout"] == "x\n"
    assert runner.run_code("while True: pass", timeout=1)["timed_out"]


# --------------------------------------------------------------------- api
@pytest.fixture()
def client(tmp_path):
    return TestClient(create_app(tmp_path / "t.db"))


def admin_login(c):
    assert c.post("/admin/api/login", json={"username": "admin", "password": "admin123"}).status_code == 200


def test_admin_builds_exam_and_candidate_takes_it(client):
    c = client
    assert c.get("/admin/api/exams").status_code == 401
    admin_login(c)
    exam_id = c.post("/admin/api/exams", json={"title": "Quiz", "duration_minutes": 10}).json()["id"]
    # activating an empty exam is refused
    assert c.post(f"/admin/api/exams/{exam_id}/active", json={"active": True}).status_code == 400
    code_q = c.post(f"/admin/api/exams/{exam_id}/questions", json={
        "type": "code", "title": "Double", "points": 10, "starter_code": "n = int(input())\n",
        "tests": [{"input": "2", "expected": "4"}, {"input": "5", "expected": "10", "hidden": True}]}).json()["id"]
    mcq_q = c.post(f"/admin/api/exams/{exam_id}/questions", json={
        "type": "mcq", "title": "2+2", "points": 4, "options": ["3", "4", "5"], "correct": [1], "negative_points": 1}).json()["id"]
    bad = c.post(f"/admin/api/exams/{exam_id}/questions", json={"type": "mcq", "title": "x", "options": ["a", "b"], "correct": []})
    assert bad.status_code == 400
    assert c.post(f"/admin/api/exams/{exam_id}/active", json={"active": True}).status_code == 200
    fill = c.post("/admin/api/tools/outputs", json={"code": "print(int(input())*2)", "inputs": ["3"]}).json()
    assert fill["results"][0]["stdout"].strip() == "6"

    exams = c.get("/api/exams").json()["exams"]
    assert any(e["id"] == exam_id for e in exams)
    st = c.post("/api/login", json={"exam_id": exam_id, "name": "Asha Rao", "candidate_id": "e-1"}).json()
    h = {"X-Session-Token": st["token"]}
    assert '"correct"' not in json.dumps(st["questions"])          # answers never reach the browser
    assert all("tests" not in q for q in st["questions"])            # hidden tests never reach the browser

    wrong = c.post("/api/answer_mcq", headers=h, json={"qid": mcq_q, "choices": [0]})
    assert wrong.status_code == 200
    sub = c.post("/api/submit", headers=h, json={"qid": code_q, "code": "n = int(input())\nprint(n * 2)"}).json()
    assert sub["passed"] == 2 and sub["best_score"] == 10
    hidden = [r for r in sub["results"] if r["hidden"]][0]
    assert "input" not in hidden and "expected" not in hidden
    c.post("/api/event", headers=h, json={"type": "focus_lost", "detail": "test"})

    # resume on another machine rotates the token
    st2 = c.post("/api/login", json={"exam_id": exam_id, "name": "asha rao", "candidate_id": "E-1"}).json()
    assert c.get("/api/state", headers=h).status_code == 401
    h = {"X-Session-Token": st2["token"]}

    res = c.post("/api/finish", headers=h, json={}).json()
    assert res["screen"] == "result" and res["result"]["score"] == 9   # 10 - 1 (wrong MCQ)
    assert c.post("/api/save_code", headers=h, json={"qid": code_q, "code": "x"}).status_code == 409
    again = c.post("/api/login", json={"exam_id": exam_id, "name": "Asha Rao", "candidate_id": "E-1"})
    assert again.status_code == 400

    rows = c.get(f"/admin/api/exams/{exam_id}/results").json()["rows"]
    assert rows[0]["warnings"] == 1 and rows[0]["score"] == 9
    detail = c.get(f"/admin/api/sessions/{rows[0]['id']}").json()
    assert any(e["type"] == "resumed" for e in detail["events"])
    assert "E-1" in c.get(f"/admin/api/exams/{exam_id}/results.csv").text

    # allow a retake
    assert c.post(f"/admin/api/sessions/{rows[0]['id']}/reset").status_code == 200
    assert c.post("/api/login", json={"exam_id": exam_id, "name": "Asha Rao", "candidate_id": "E-1"}).status_code == 200


def test_unsubmitted_code_is_graded_at_finish(client):
    c = client
    exam_id = c.get("/api/exams").json()["exams"][0]["id"]
    st = c.post("/api/login", json={"exam_id": exam_id, "name": "Bo Lee", "candidate_id": "B1"}).json()
    h = {"X-Session-Token": st["token"]}
    q = next(q for q in st["questions"] if q["title"] == "Sum of Two Numbers")
    c.post("/api/save_code", headers=h, json={"qid": q["id"], "code": "print(int(input()) + int(input()))"})
    assert c.post("/api/finish", headers=h, json={}).json()["result"]["score"] == 10


def test_access_code_and_export_import(client):
    c = client
    admin_login(c)
    exam_id = c.get("/admin/api/exams").json()["exams"][0]["id"]
    exported = c.get(f"/admin/api/exams/{exam_id}/export").json()
    new_id = c.post("/admin/api/exams/import", json={**exported, "access_code": "XY12"}).json()["id"]
    c.post(f"/admin/api/exams/{new_id}/active", json={"active": True})
    r = c.post("/api/login", json={"exam_id": new_id, "name": "Cy Do", "candidate_id": "C1", "access_code": "nope"})
    assert r.status_code == 400
    r = c.post("/api/login", json={"exam_id": new_id, "name": "Cy Do", "candidate_id": "C1", "access_code": "XY12"})
    assert r.status_code == 200
    assert c.post("/api/kiosk/verify_exit", json={"password": "admin123"}).json()["ok"] is True


def test_question_data_stored_in_sqlite_only(client, tmp_path):
    """Excel upload is parsed in memory; only the SQLite file should appear on disk."""
    import base64

    c = client
    admin_login(c)
    tpl = c.get("/admin/api/excel/template").content
    c.post("/admin/api/excel/new-test", json={"file": base64.b64encode(tpl).decode(), "title": "SQLite only"})
    assert {p.name for p in tmp_path.iterdir()} == {"t.db"}
    with sqlite3.connect(tmp_path / "t.db") as con:
        n = con.execute(
            "SELECT COUNT(*) FROM questions q JOIN exams e ON e.id = q.exam_id WHERE e.title = ?",
            ("SQLite only",),
        ).fetchone()[0]
    assert n >= 1


def test_excel_template_import_and_export(client):
    import base64
    c = client
    assert c.post("/admin/api/login", json={"username": "admin", "password": "admin123"}).status_code == 200
    tpl = c.get("/admin/api/excel/template")
    assert tpl.status_code == 200 and tpl.content[:2] == b"PK"
    b64 = base64.b64encode(tpl.content).decode()
    pv = c.post("/admin/api/excel/preview", json={"file": b64}).json()
    assert pv["errors"] == [] and [q["type"] for q in pv["questions"]] == ["mcq", "mcq", "code", "code"]  # multiple choice first
    new = c.post("/admin/api/excel/new-test", json={"file": b64, "title": "From Excel"}).json()
    exam = c.get(f"/admin/api/exams/{new['id']}").json()
    assert exam["title"] == "From Excel" and len(exam["questions"]) == 4
    rev = next(q for q in exam["questions"] if q["title"] == "Reverse a word")
    assert [t["expected"] for t in rev["tests"]] == ["olleh", "nohtyp", "a"]  # filled from the reference solution
    mut = next(q for q in exam["questions"] if q["title"] == "Mutable types")
    assert mut["correct"] == [0, 2] and mut["multiple"] and mut["negative_points"] == 0.5
    # export -> import gives the same questions back
    x = c.get(f"/admin/api/exams/{new['id']}/export.xlsx").content
    again = c.post(f"/admin/api/exams/{new['id']}/excel/import", json={"file": base64.b64encode(x).decode()}).json()
    assert again == {"added": 4, "errors": []}
    assert c.get(f"/admin/api/exams/{new['id']}/results.xlsx").status_code == 200
    bad = c.post("/admin/api/excel/preview", json={"file": base64.b64encode(b"nope").decode()})
    assert bad.status_code == 400 and "Excel" in bad.json()["detail"]
    # rows with problems are reported, the good ones still import
    from openpyxl import load_workbook
    import io
    wb = load_workbook(io.BytesIO(tpl.content))
    wb["MCQ questions"]["J2"] = "Z"
    wb["Coding questions"]["G2"] = "999"  # wrong expected output: the reference solution disagrees
    buf = io.BytesIO(); wb.save(buf)
    pv = c.post("/admin/api/excel/preview", json={"file": base64.b64encode(buf.getvalue()).decode()}).json()
    assert len(pv["questions"]) == 2 and len(pv["errors"]) == 2
    assert any("row 2" in e and "MCQ" in e for e in pv["errors"])


def test_only_really_leaving_counts_as_a_warning(client):
    c = client
    c.post("/admin/api/login", json={"username": "admin", "password": "admin123"})
    exam_id = c.get("/api/exams").json()["exams"][0]["id"]
    e = c.get(f"/admin/api/exams/{exam_id}").json()
    e["max_violations"] = 2
    assert c.put(f"/admin/api/exams/{exam_id}", json=e).status_code == 200
    assert c.get(f"/admin/api/exams/{exam_id}").json()["max_violations"] == 2
    tok = c.post("/api/login", json={"exam_id": exam_id, "name": "Asha Rao", "candidate_id": "W-1"}).json()["token"]
    h = {"X-Session-Token": tok}
    # blocked keys and blocked pastes changed nothing: recorded, never counted
    for t in ["blocked_shortcut", "external_paste_blocked", "blocked_shortcut", "paste"]:
        r = c.post("/api/event", headers=h, json={"type": t, "detail": "x"}).json()
        assert r["violations"] == 0 and not r.get("finished")
    # one real absence counts once, even if the window flickers several times right after
    for _ in range(4):
        r = c.post("/api/event", headers=h, json={"type": "focus_lost", "detail": "left"}).json()
    assert r["violations"] == 1 and not r.get("finished")
    assert c.get("/api/state", headers=h).json()["screen"] == "exam"
    # a second real absence (after the flicker window) reaches the limit of 2 and ends the test, as configured
    import exam_app.service as svc
    svc.FOCUS_DEBOUNCE_SECONDS = 0
    r = c.post("/api/event", headers=h, json={"type": "focus_lost", "detail": "left again"}).json()
    svc.FOCUS_DEBOUNCE_SECONDS = 5
    assert r["violations"] == 2 and r["finished"]


def test_people_assigned_tests_and_schedule(client):
    from datetime import datetime, timedelta, timezone
    c = client
    admin_login(c)
    now = datetime.now(timezone.utc).replace(microsecond=0)
    iso = lambda d: d.isoformat().replace("+00:00", "Z")

    # the person registers from the app (details given at install) and is saved in the database
    assert c.post("/api/register", json={"name": "Ravi", "email": "bad"}).status_code == 400
    me = c.post("/api/register", json={"name": "Ravi Kumar", "email": "Ravi@Example.com", "machine": "LAB-1"}).json()
    assert me["email"] == "ravi@example.com"
    people = c.get("/admin/api/candidates").json()["candidates"]
    assert [(p["name"], p["email"], p["machine"]) for p in people] == [("Ravi Kumar", "ravi@example.com", "LAB-1")]
    # registering again (same email) updates, never duplicates
    c.post("/api/register", json={"name": "Ravi K", "email": "ravi@example.com"})
    assert len(c.get("/admin/api/candidates").json()["candidates"]) == 1
    # admin adds someone who has not installed the app yet
    assert c.post("/admin/api/candidates", json={"name": "Meena", "email": "meena@example.com"}).status_code == 200
    assert c.post("/admin/api/candidates", json={"name": "Meena", "email": "MEENA@example.com"}).status_code == 400

    sample = c.get("/api/exams").json()["exams"][0]["id"]  # open to everyone, any time

    def make(title, **extra):
        eid = c.post("/admin/api/exams", json={"title": title, "duration_minutes": 60, **extra}).json()["id"]
        c.post(f"/admin/api/exams/{eid}/questions", json={"type": "mcq", "title": "q", "options": ["a", "b"], "correct": [0]})
        assert c.post(f"/admin/api/exams/{eid}/active", json={"active": True}).status_code == 200
        return eid

    only_meena = make("Only Meena", audience="invited", invites="meena@example.com")
    later = make("Tomorrow", audience="invited", invites=["ravi@example.com"],
                 starts_at=iso(now + timedelta(days=1)), ends_at=iso(now + timedelta(days=1, hours=2)))
    closing = make("Closing soon", starts_at=iso(now - timedelta(hours=1)), ends_at=iso(now + timedelta(minutes=20)))
    over = make("Yesterday", starts_at=iso(now - timedelta(days=1)), ends_at=iso(now - timedelta(hours=20)))
    assert c.post("/admin/api/exams", json={"title": "x", "starts_at": iso(now), "ends_at": iso(now)}).status_code == 400
    assert c.post("/admin/api/exams", json={"title": "x", "audience": "invited", "invites": "not-an-email"}).status_code == 400

    mine = {t["id"]: t for t in c.post("/api/my-tests", json={"email": "ravi@example.com"}).json()["tests"]}
    assert only_meena not in mine                       # assigned to someone else: not shown
    assert mine[later]["state"] == "upcoming" and mine[closing]["state"] == "open"
    assert mine[over]["state"] == "closed" and mine[sample]["state"] == "open"
    assert only_meena in {t["id"] for t in c.post("/api/my-tests", json={"email": "meena@example.com"}).json()["tests"]}

    start = lambda eid, email="ravi@example.com": c.post("/api/start", json={"exam_id": eid, "email": email})
    assert start(only_meena).status_code == 403            # not assigned
    assert "not opened" in start(later).json()["detail"]   # too early
    assert "closed" in start(over).json()["detail"]        # too late
    assert start(sample, "nobody@example.com").status_code == 401  # must register first
    st = start(closing).json()
    assert st["screen"] == "exam" and st["remaining_seconds"] <= 20 * 60  # ends at the closing time, not after 60 min
    again = start(closing).json()                          # continuing works
    assert again["screen"] == "exam"
    c.post("/api/finish", headers={"X-Session-Token": again["token"]}, json={})
    mine = {t["id"]: t for t in c.post("/api/my-tests", json={"email": "ravi@example.com"}).json()["tests"]}
    assert mine[closing]["state"] == "completed" and "score" in mine[closing]["attempt"]
    assert "already completed" in start(closing).json()["detail"]

    # admin sees the assignment and schedule; a person with attempts cannot be removed
    e = c.get(f"/admin/api/exams/{later}").json()
    assert e["invites"] == ["ravi@example.com"] and e["starts_at"].startswith(str((now + timedelta(days=1)).date()))
    ravi = next(p for p in c.get("/admin/api/candidates").json()["candidates"] if p["email"] == "ravi@example.com")
    assert c.delete(f"/admin/api/candidates/{ravi['id']}").status_code == 400


def test_write_pyexam_json_at_path(tmp_path):
    from exam_app.client_defaults import write_bundled_from_ini
    from exam_app.config import write_pyexam_json
    from pathlib import Path
    import json

    write_bundled_from_ini(Path("config.server.ini"))
    bad = tmp_path / "pyexam.json"
    bad.write_text(
        json.dumps(
            {
                "server_url": "http://93.127.206.171:80",
                "exit_password_hash": "x",
                "exit_password_salt": "y",
            }
        ),
        encoding="utf-8",
    )
    write_pyexam_json("http://93.127.206.171:80", None, path=bad)
    data = json.loads(bad.read_text(encoding="utf-8"))
    assert data == {"server_url": "http://py-exam.guideray.in"}
    assert "exit_password_hash" not in data


def test_canonical_client_server_url_rejects_ip():
    from exam_app.client_defaults import canonical_client_server_url, write_bundled_from_ini
    from pathlib import Path

    write_bundled_from_ini(Path("config.server.ini"))
    assert canonical_client_server_url("http://93.127.206.171:80") == "http://py-exam.guideray.in"
    assert canonical_client_server_url("http://py-exam.guideray.in") == "http://py-exam.guideray.in"


def test_register_updates_person_and_no_identity_lookup(client):
    c = client
    c.post("/api/register", json={"name": "Lab PC One", "email": "lab1@example.com", "machine": "DESK-07"})
    r = c.post("/api/register", json={"name": "Updated Name", "email": "lab1@example.com", "machine": "DESK-07"}).json()
    assert r["name"] == "Updated Name" and r["email"] == "lab1@example.com"
    assert c.post("/api/my-tests", json={"email": "lab1@example.com"}).status_code == 200
    # nobody can look up a person's name and email from a computer name
    assert c.get("/api/client-identity", params={"machine": "DESK-07"}).status_code == 404


def test_desktop_app_passes_installed_person_to_exam_page(tmp_path, monkeypatch):
    import base64
    import json

    from exam_app import config, main
    cfg_file = tmp_path / "pyexam.json"
    config.write_pyexam_json("http://py-exam.guideray.in", {"name": "Priya Sharma", "email": "priya@example.com"},
                             path=cfg_file)
    monkeypatch.setattr(config, "SHELL_CONFIG_PATH", cfg_file)
    shell = main.Shell("http://py-exam.guideray.in", kiosk=False, local_cfg={})
    assert shell.profile() == {"name": "Priya Sharma", "email": "priya@example.com"}
    url = shell._exam_page_url("http://py-exam.guideray.in")
    raw = url.split("#pyexam=", 1)[1]
    boot = json.loads(base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)))
    assert boot["profile"]["email"] == "priya@example.com"
    # saving the same person again needs no invigilator password
    shell._server = ""
    assert shell.save_profile("Priya Sharma", "priya@example.com")["error"].startswith("Cannot reach")


def test_stale_published_installer_is_replaced(tmp_path, monkeypatch):
    from exam_app import installer_asset
    res = tmp_path / "res"
    (res / "bundled").mkdir(parents=True)
    (res / "bundled" / "PyExam-Setup.exe").write_bytes(b"new" * 50_000)
    dst = tmp_path / "pub" / "PyExam-Setup.exe"
    dst.parent.mkdir()
    dst.write_bytes(b"old" * 50_000)
    monkeypatch.setattr(installer_asset, "resource_dir", lambda: res)
    monkeypatch.setattr(installer_asset, "app_root", lambda: tmp_path)
    monkeypatch.setattr(installer_asset, "publish_destination", lambda: dst)
    assert installer_asset.ensure_installer_available() == dst
    assert dst.read_bytes().startswith(b"new")



@pytest.mark.skipif(os.name != "nt", reason="Windows only")
def test_task_manager_lock_is_always_put_back(monkeypatch):
    import winreg

    from exam_app.lockdown import SystemLock
    base = r"Software\PyExamTest\Lock"
    monkeypatch.setattr(SystemLock, "POLICY_KEY", base + r"\Policy")
    monkeypatch.setattr(SystemLock, "STATE_KEY", base + r"\State")
    monkeypatch.setattr(SystemLock, "TOUCHPAD_KEY", base + r"\Touchpad")
    monkeypatch.setattr(SystemLock, "_apply", staticmethod(lambda: None))

    def pad(name):
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, SystemLock.TOUCHPAD_KEY) as k:
                return winreg.QueryValueEx(k, name)[0]
        except FileNotFoundError:
            return None

    def value():
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, SystemLock.POLICY_KEY) as k:
                return winreg.QueryValueEx(k, "DisableTaskMgr")[0]
        except FileNotFoundError:
            return None
    try:
        assert value() is None
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, SystemLock.TOUCHPAD_KEY) as k:
            winreg.SetValueEx(k, "EnableEdgy", 0, winreg.REG_DWORD, 1)
        assert SystemLock.enable() and value() == 1
        assert pad("ThreeFingerSlideEnabled") == 0 and pad("FourFingerSlideEnabled") == 0 and pad("EnableEdgy") == 0
        SystemLock.enable()                      # locking twice keeps the original "not set"
        SystemLock.restore_leftovers()           # e.g. next start after a crash
        assert value() is None
        assert pad("ThreeFingerSlideEnabled") is None and pad("EnableEdgy") == 1  # gestures back as they were
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, SystemLock.POLICY_KEY) as k:
            winreg.SetValueEx(k, "DisableTaskMgr", 0, winreg.REG_DWORD, 0)
        SystemLock.enable(); SystemLock.disable()
        assert value() == 0                      # an existing setting is put back as it was
    finally:
        for sub in (r"\Policy", r"\State", r"\Touchpad", ""):
            try:
                winreg.DeleteKey(winreg.HKEY_CURRENT_USER, base + sub)
            except OSError:
                pass
        try:
            winreg.DeleteKey(winreg.HKEY_CURRENT_USER, r"Software\PyExamTest")
        except OSError:
            pass


def test_completed_result_and_retake_attempts_list(client):
    c = client
    admin_login(c)
    c.post("/api/register", json={"name": "Asha Rao", "email": "asha@example.com", "machine": "LAB-2"})
    c.post("/api/register", json={"name": "Other One", "email": "other@example.com", "machine": "LAB-3"})
    eid = c.post("/admin/api/exams", json={"title": "Retake me", "duration_minutes": 30}).json()["id"]
    c.post(f"/admin/api/exams/{eid}/questions", json={"type": "mcq", "title": "q", "options": ["a", "b"], "correct": [0]})
    c.post(f"/admin/api/exams/{eid}/active", json={"active": True})
    mine = lambda email="asha@example.com": {t["id"]: t for t in
                                            c.post("/api/my-tests", json={"email": email}).json()["tests"]}[eid]
    start = lambda: c.post("/api/start", json={"exam_id": eid, "email": "asha@example.com"}).json()
    finish = lambda tok: c.post("/api/finish", headers={"X-Session-Token": tok}, json={})

    assert mine()["attempts"] == [] and mine()["retake"] is False
    first = start()
    finish(first["token"])
    t = mine()
    assert t["state"] == "completed" and [a["no"] for a in t["attempts"]] == [1] and not t["retake"]
    first_id = t["attempts"][0]["id"]
    # the finished attempt's result can be opened again from the test list
    r = c.post("/api/my-result", json={"email": "asha@example.com", "attempt_id": first_id}).json()
    assert r["screen"] == "result" and r["attempt_no"] == 1 and r["result"]["max_score"] == t["attempts"][0]["max_score"]
    # nobody else can open it
    assert c.post("/api/my-result", json={"email": "other@example.com", "attempt_id": first_id}).status_code == 404

    # the admin allows a retake: the test opens again, tagged as a retake, and attempt 1 stays listed
    assert c.post(f"/admin/api/sessions/{first_id}/reset").status_code == 200
    t = mine()
    assert t["state"] == "open" and t["retake"] is True and t["attempt"] is None
    assert [(a["no"], a["status"], a["archived"]) for a in t["attempts"]] == [(1, "completed", True)]
    second = start()
    assert second["screen"] == "exam"
    t = mine()
    assert t["state"] == "in_progress" and not t["retake"] and t["attempt"]["no"] == 2
    finish(second["token"])
    t = mine()
    assert t["state"] == "completed" and [(a["no"], a["status"]) for a in t["attempts"]] == [(1, "completed"), (2, "completed")]
    r2 = c.post("/api/my-result", json={"email": "asha@example.com", "attempt_id": t["attempts"][1]["id"]}).json()
    assert r2["attempt_no"] == 2
    # both attempts are still there for the admin too
    cid = next(p["id"] for p in c.get("/admin/api/candidates").json()["candidates"] if p["email"] == "asha@example.com")
    assert len(c.get(f"/admin/api/candidates/{cid}").json()["attempts"]) == 2


def _offline_setup(client, tmp_path, name="off"):
    from exam_app.offline import OfflineStore, TransportError
    c = client
    state = {"down": False}

    def transport(server, path, data, token):
        if state["down"]:
            raise TransportError("not reachable", 0)
        r = c.post("/api/" + path, json=data, headers={"X-Session-Token": token})
        if r.status_code >= 400:
            raise TransportError(r.json().get("detail", ""), r.status_code)
        return r.json()

    store = OfflineStore(tmp_path / f"{name}.db", transport)
    return store, state


def test_offline_attempt_is_written_on_the_pc_and_graded_on_upload(client, tmp_path):
    c = client
    admin_login(c)
    store, net = _offline_setup(c, tmp_path)
    c.post("/api/register", json={"name": "Off Line", "email": "off@example.com", "machine": "PC-9"})
    exam = c.app.state.store.get_exam(1)
    st = c.post("/api/start", json={"exam_id": 1, "email": "off@example.com", "offline": True}).json()
    assert st["offline"]["run_timeout"] and st["screen"] == "exam"
    raw = json.dumps(st)
    assert '"tests"' not in raw and '"correct"' not in raw and "reference_solution" not in raw  # never on the PC
    tok = st["token"]
    sid = st["offline"]["session_id"]
    assert store.begin("http://server", st)["ok"] and store.current()["token"] == tok
    code_q = next(q for q in exam["questions"] if q["type"] == "code")
    mcq_q = next(q for q in exam["questions"] if q["type"] == "mcq")
    db = c.app.state.db

    # writing: everything stays on the PC, the server sees nothing
    store.call(tok, "save_code", {"qid": code_q["id"], "code": "print('draft')"})
    run = store.call(tok, "run", {"qid": code_q["id"], "code": "print(6*7)", "stdin": ""})
    assert run["stdout"].strip() == "42"
    sub = store.call(tok, "submit", {"qid": code_q["id"], "code": code_q["reference_solution"]})
    assert sub["local"] and sub["score"] is None and sub["passed"] == sub["total"]  # visible examples only
    store.call(tok, "answer_mcq", {"qid": mcq_q["id"], "choices": mcq_q["correct"]})
    assert store.call(tok, "event", {"type": "focus_lost", "detail": "x"})["violations"] == 1
    # (the server only has the starter code it filled in at the start)
    assert db.scalar("SELECT COUNT(*) FROM answers WHERE session_id=? AND (choices IS NOT NULL OR code != '' AND code NOT IN "
                     "(SELECT starter_code FROM questions))", (sid,)) == 0
    assert db.scalar("SELECT COUNT(*) FROM code_snapshots WHERE session_id=?", (sid,)) == 0
    assert db.scalar("SELECT COUNT(*) FROM runs WHERE session_id=?", (sid,)) == 0
    state = store.call(tok, "state")
    assert state["screen"] == "exam" and state["answers"][code_q["id"]]["submit_count"] == 1
    # opened again on this PC (new token from the server): the work written here is kept
    st2 = c.post("/api/start", json={"exam_id": 1, "email": "off@example.com", "offline": True}).json()
    assert st2["token"] != tok and store.begin("http://server", st2)["resumed"]
    tok = st2["token"]
    assert store.call(tok, "state")["answers"][code_q["id"]]["submit_count"] == 1

    # the minute signal: only new warnings travel, and added time comes back
    c.post(f"/admin/api/sessions/{sid}/extend", json={"minutes": 10})
    before = store.call(tok, "state")["remaining_seconds"]
    assert store.heartbeat(tok)["status"] == "in_progress"
    assert store.call(tok, "state")["remaining_seconds"] >= before + 9 * 60
    assert db.scalar("SELECT COUNT(*) FROM events WHERE session_id=? AND type='focus_lost'", (sid,)) == 1
    store.heartbeat(tok)  # sent once only
    assert db.scalar("SELECT COUNT(*) FROM events WHERE session_id=? AND type='focus_lost'", (sid,)) == 1
    # saved with the time it happened on the PC, and the text as written (no raw "(at …)" added)
    pc_at = store._one("SELECT at FROM events WHERE token=? AND type='focus_lost'", (tok,))["at"]
    ev = db.one("SELECT detail, created_at FROM events WHERE session_id=? AND type='focus_lost'", (sid,))
    assert ev["detail"] == "x" and datetime.fromisoformat(ev["created_at"]) == datetime.fromisoformat(pc_at)

    # finish with no network: kept on the PC, sent later
    net["down"] = True
    done = store.call(tok, "finish", {"reason": "submitted"})
    assert done["screen"] == "result" and done["pending_upload"]
    assert store.upload(tok) is False and store.pending() == [tok]
    net["down"] = False
    assert store.upload(tok) is True and store.pending() == []
    res = store.call(tok, "state")
    assert res["screen"] == "result" and not res.get("pending_upload")
    s = db.one("SELECT * FROM sessions WHERE id=?", (sid,))
    expected = code_q["points"] + mcq_q["points"]
    assert s["status"] == "completed" and s["uploaded_at"] and s["mode"] == "offline"
    assert abs(s["score"] - expected) < 0.01  # hidden tests graded on the server
    assert db.scalar("SELECT COUNT(*) FROM code_snapshots WHERE session_id=?", (sid,)) >= 2
    assert db.scalar("SELECT COUNT(*) FROM runs WHERE session_id=? AND kind='run'", (sid,)) == 1
    # the upload resends every event: a warning the heartbeat already sent is not counted twice
    assert db.scalar("SELECT COUNT(*) FROM events WHERE session_id=? AND type='focus_lost'", (sid,)) == 1
    # sending again changes nothing
    again = c.post("/api/upload", json=store.bundle(tok), headers={"X-Session-Token": tok}).json()
    assert again["result"]["score"] == s["score"]
    assert db.scalar("SELECT COUNT(*) FROM runs WHERE session_id=? AND kind='run'", (sid,)) == 1


def test_offline_attempt_reset_for_retake_while_writing(client, tmp_path):
    c = client
    admin_login(c)
    store, _ = _offline_setup(c, tmp_path, "reset")
    c.post("/api/register", json={"name": "Re Take", "email": "re@example.com"})
    st = c.post("/api/start", json={"exam_id": 1, "email": "re@example.com", "offline": True}).json()
    store.begin("http://server", st)
    c.post(f"/admin/api/sessions/{st['offline']['session_id']}/reset")
    assert store.heartbeat(st["token"])["status"] == "reset"
    assert store.current() is None  # dropped here; the person can start the retake
    mine = {t["id"]: t for t in c.post("/api/my-tests", json={"email": "re@example.com"}).json()["tests"]}
    assert mine[1]["retake"] is True


def test_offline_attempt_closed_by_server_still_takes_late_upload(client, tmp_path):
    from exam_app.service import OFFLINE_GRACE_SECONDS
    c = client
    store, net = _offline_setup(c, tmp_path, "late")
    c.post("/api/register", json={"name": "Late One", "email": "late@example.com"})
    st = c.post("/api/start", json={"exam_id": 1, "email": "late@example.com", "offline": True}).json()
    store.begin("http://server", st)
    sid = st["offline"]["session_id"]
    exam = c.app.state.store.get_exam(1)
    mcq = next(q for q in exam["questions"] if q["type"] == "mcq")
    store.call(st["token"], "answer_mcq", {"qid": mcq["id"], "choices": mcq["correct"]})
    db = c.app.state.db
    # deadline long gone and the PC never uploaded: the server closes it after the grace time
    db.execute("UPDATE sessions SET deadline=? WHERE id=?",
               ("2000-01-01T00:00:00+00:00", sid))
    assert c.app.state.cand.finalize_expired() == 1
    assert db.one("SELECT score FROM sessions WHERE id=?", (sid,))["score"] == 0
    # the PC comes back online and sends it: the score is worked out again
    store._exec("UPDATE attempts SET deadline=? WHERE token=?", ("2000-01-01T00:00:00+00:00", st["token"]))
    store.call(st["token"], "state")  # time is up here too -> finished
    assert store.upload(st["token"])
    assert db.one("SELECT score FROM sessions WHERE id=?", (sid,))["score"] == mcq["points"]
    assert OFFLINE_GRACE_SECONDS >= 600


def test_trying_to_leave_counts_as_one_warning(client, tmp_path):
    c = client
    c.post("/api/register", json={"name": "Esc Ape", "email": "esc@example.com"})
    st = c.post("/api/start", json={"exam_id": 1, "email": "esc@example.com"}).json()
    h = {"X-Session-Token": st["token"]}
    db = c.app.state.db
    sid = db.scalar("SELECT id FROM sessions WHERE token=?", (st["token"],))
    r = c.post("/api/event", json={"type": "escape_attempt", "detail": "Task View"}, headers=h).json()
    assert r["violations"] == 1                                   # counted and shown in the top bar
    # the same swipe also takes the window away for a moment, and is tried again: still one warning
    assert c.post("/api/event", json={"type": "focus_lost", "detail": "x"}, headers=h).json()["violations"] == 1
    assert c.post("/api/event", json={"type": "escape_attempt", "detail": "Task View"}, headers=h).json()["violations"] == 1
    assert db.scalar("SELECT COUNT(*) FROM events WHERE session_id=? AND type='blocked_shortcut'", (sid,)) == 1  # kept for the admin
    # in-page keys are recorded, never counted
    c.post("/api/event", json={"type": "blocked_shortcut", "detail": "F5"}, headers=h)
    admin_login(c)
    d = c.get(f"/admin/api/sessions/{sid}").json()
    assert d["warnings"] == 1 and [e["type"] for e in d["events"]].count("escape_attempt") == 1

    # the offline store on the PC follows the same rule
    from exam_app.offline import OfflineStore
    store = OfflineStore(tmp_path / "esc.db", lambda *a: {})
    c.post("/api/register", json={"name": "Off Esc", "email": "offesc@example.com"})
    st2 = c.post("/api/start", json={"exam_id": 1, "email": "offesc@example.com", "offline": True}).json()
    store.begin("http://server", st2)
    t = st2["token"]
    assert store.call(t, "event", {"type": "escape_attempt", "detail": "Alt+Tab"})["violations"] == 1
    assert store.call(t, "event", {"type": "focus_lost", "detail": "x"})["violations"] == 1
    assert store.call(t, "event", {"type": "escape_attempt", "detail": "Alt+Tab"})["violations"] == 1
    assert [e["type"] for e in store.bundle(t)["events"]] == ["escape_attempt", "blocked_shortcut"]


def test_excel_upload_puts_mcq_first_and_shuffle_keeps_them_first(client):
    import base64
    import io as _io

    from openpyxl import load_workbook

    from exam_app import excel
    c = client
    admin_login(c)
    wb = load_workbook(_io.BytesIO(excel.template_bytes()))  # template: coding sheet before the MCQ sheet
    b64 = base64.b64encode((lambda b: (wb.save(b), b.getvalue())[1])(_io.BytesIO())).decode()
    new = c.post("/admin/api/excel/new-test", json={"file": b64, "title": "Order"}).json()
    exam = c.app.state.store.get_exam(new["id"])
    kinds = [q["type"] for q in exam["questions"]]
    assert kinds == sorted(kinds, key=lambda k: 0 if k == "mcq" else 1) and kinds[0] == "mcq"

    # shuffle mixes only within each kind: multiple-choice questions stay first for everybody
    store = c.app.state.store
    e = store.get_exam(new["id"])
    store.update_exam(new["id"], {**{k: e[k] for k in ("title", "description", "instructions", "duration_minutes")},
                                  "shuffle_questions": 1, "is_active": 1})
    for i in range(6):
        email = f"shuf{i}@example.com"
        c.post("/api/register", json={"name": f"Shuf {i}", "email": email})
        c.post("/api/start", json={"exam_id": new["id"], "email": email})
    by_id = {q["id"]: q["type"] for q in store.get_exam(new["id"])["questions"]}
    for row in c.app.state.db.all("SELECT question_order FROM sessions WHERE exam_id=?", (new["id"],)):
        order = json.loads(row["question_order"])
        assert [by_id[q] for q in order] == kinds and sorted(order) == sorted(by_id)
