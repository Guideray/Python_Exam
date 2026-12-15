"""Candidate-side exam logic. Every action is checked against the server clock and recorded."""

from __future__ import annotations

import json
import random
import re
import secrets
import threading
from datetime import datetime, timedelta, timezone

from . import runner
from .db import Database, now_iso, parse_iso
from .exams import ExamStore, clean_email, valid_email

# Warnings: leaving the test window, and trying to leave it (Task View, touchpad swipes, Win key, Alt+Tab ...;
# the desktop app stops these and reports them as escape_attempt). One warning at most per 5 seconds for both
# together, so a single swipe never counts twice; a second try inside that time is still recorded (not counted).
# Keys that only work inside the page (F5, Ctrl+P ...) and blocked pastes are recorded but never counted.
VIOLATION_TYPES = ("focus_lost", "escape_attempt")
FOCUS_DEBOUNCE_SECONDS = 5
CLIENT_EVENTS = {"focus_lost", "escape_attempt", "focus_regained", "external_paste_blocked", "paste", "blocked_shortcut",
                 "reload_blocked", "client_error", "question_opened"}


def event_time(value) -> str:
    """A time sent by the PC, as UTC ISO text like the server's own; the server's clock when it is missing or bad."""
    try:
        t = parse_iso(str(value))
        return (t if t.tzinfo else t.replace(tzinfo=timezone.utc)).astimezone(timezone.utc).isoformat(timespec="seconds")
    except (TypeError, ValueError):
        return now_iso()


ID_RE = re.compile(r"^[A-Za-z0-9._/@-]{1,40}$")
# An offline attempt is uploaded at the end. The server waits this long after the deadline before it closes the
# attempt itself (the PC may be finishing its upload); an upload that arrives later still replaces the result.
OFFLINE_GRACE_SECONDS = 30 * 60
MAX_GRADED_VERSIONS = 5  # submitted versions graded per question at upload (best one counts)


class ExamError(Exception):
    def __init__(self, msg: str, status: int = 400):
        super().__init__(msg)
        self.status = status


class CandidateService:
    def __init__(self, db: Database, store: ExamStore):
        self.db = db
        self.store = store
        self._locks: dict[int, threading.RLock] = {}
        self._locks_guard = threading.Lock()

    def _lock(self, sid: int) -> threading.RLock:
        with self._locks_guard:
            return self._locks.setdefault(sid, threading.RLock())

    # ================================================================ helpers
    @staticmethod
    def remaining(s: dict) -> int:
        return max(0, int((parse_iso(s["deadline"]) - datetime.now(timezone.utc)).total_seconds()))

    def session(self, token: str) -> dict:
        if not token:
            raise ExamError("Not signed in.", 401)
        s = self.db.one("""SELECT s.*, c.name, c.external_id FROM sessions s
                           JOIN candidates c ON c.id = s.candidate_id WHERE s.token=? AND s.archived=0""", (token,))
        if not s:
            raise ExamError("Your session ended or was opened on another computer. Please sign in again.", 401)
        return s

    def _active(self, token: str) -> dict:
        s = self.session(token)
        if s["status"] != "in_progress":
            raise ExamError("This exam is already finished.", 409)
        if self.remaining(s) <= 0:
            self.finish_session(s["id"], "timed_out")
            raise ExamError("Time is up. Your exam has been submitted.", 409)
        self.db.execute("UPDATE sessions SET last_seen_at=? WHERE id=?", (now_iso(), s["id"]))
        return s

    def _question(self, s: dict, qid) -> dict:
        q = self.store.get_question(int(qid))
        if not q or q["exam_id"] != s["exam_id"]:
            raise ExamError("Unknown question.", 404)
        return q

    def _violations(self, sid: int) -> int:
        return self.db.scalar(
            f"SELECT COUNT(*) FROM events WHERE session_id=? AND type IN ({','.join('?' * len(VIOLATION_TYPES))})",
            (sid, *VIOLATION_TYPES)) or 0

    @staticmethod
    def public_question(q: dict) -> dict:
        out = {"id": q["id"], "type": q["type"], "title": q["title"], "body": q["body"], "points": q["points"]}
        if q["type"] == "code":
            out.update(starter_code=q["starter_code"],
                       samples=[{"input": t["input"], "expected": t["expected"]} for t in q["tests"] if not t["hidden"]],
                       test_count=len(q["tests"]))
        else:
            out.update(options=q["options"], multiple=q["multiple"], negative_points=q["negative_points"])
        return out

    @staticmethod
    def _exam_public(e: dict) -> dict:
        return {
            "id": e["id"], "title": e["title"], "description": e["description"], "instructions": e["instructions"],
            "duration_minutes": e["duration_minutes"], "question_count": len(e["questions"]),
            "total_points": e["total_points"], "needs_access_code": bool(e["access_code"]),
            "block_paste": e["block_paste"], "max_violations": e["max_violations"],
            "coding_count": sum(1 for q in e["questions"] if q["type"] == "code"),
            "mcq_count": sum(1 for q in e["questions"] if q["type"] == "mcq"),
            "starts_at": e.get("starts_at") or "", "ends_at": e.get("ends_at") or "",
        }

    # ============================================================ schedule
    @staticmethod
    def window(e: dict, now: datetime | None = None) -> str:
        """upcoming | open | closed, by the server clock."""
        now = now or datetime.now(timezone.utc)
        if e.get("starts_at") and now < parse_iso(e["starts_at"]):
            return "upcoming"
        if e.get("ends_at") and now >= parse_iso(e["ends_at"]):
            return "closed"
        return "open"

    def allowed(self, e: dict, email: str) -> bool:
        if e.get("audience") != "invited":
            return True
        return bool(email) and bool(self.db.scalar(
            "SELECT 1 FROM exam_invites WHERE exam_id=? AND email=? COLLATE NOCASE", (e["id"], email)))

    def _check_can_start(self, exam: dict, email: str) -> None:
        if not self.allowed(exam, email):
            raise ExamError("This test is not assigned to you. Ask the invigilator.", 403)
        w = self.window(exam)
        if w == "upcoming":
            raise ExamError("This test has not opened yet. It will open at the scheduled time.", 403)
        if w == "closed":
            raise ExamError("This test is closed. The scheduled time is over.", 403)

    # ============================================================ people
    def register(self, name: str, email: str, machine: str = "", ip: str = "") -> dict:
        """The person using this computer (entered when the app was installed). Saved in the database."""
        name = " ".join(str(name or "").split())
        email = clean_email(email)
        if not (2 <= len(name) <= 80):
            raise ExamError("Please enter your full name.")
        if not valid_email(email):
            raise ExamError("Please enter a valid email address.")
        ts = now_iso()
        c = self.db.one("SELECT * FROM candidates WHERE email=? COLLATE NOCASE", (email,))
        if c is None:
            c = self.db.one("SELECT * FROM candidates WHERE external_id=? COLLATE NOCASE", (email,))
        if c is None:
            cid = self.db.execute(
                "INSERT INTO candidates (external_id, name, email, machine, registered_at, last_seen_at, created_at)"
                " VALUES (?,?,?,?,?,?,?)", (email, name, email, machine[:80], ts, ts, ts))
            self.db.log_event(None, "registered", f"email={email} machine={machine} ip={ip}")
        else:
            cid = c["id"]
            if c["name"] != name:
                self.db.log_event(None, "name_changed", f"email={email} from={c['name']!r} to={name!r}")
            self.db.execute("UPDATE candidates SET name=?, email=?, machine=?, last_seen_at=?,"
                            " registered_at=COALESCE(registered_at, ?) WHERE id=?",
                            (name, email, machine[:80], ts, ts, cid))
        return {"id": cid, "name": name, "email": email}

    def _candidate_by_email(self, email: str) -> dict:
        c = self.db.one("SELECT * FROM candidates WHERE email=? COLLATE NOCASE", (clean_email(email),))
        if not c:
            raise ExamError("Your details are not registered yet. Please restart PyExam.", 401)
        return c

    def my_tests(self, email: str) -> dict:
        """Tests this person may see, with their schedule and the person's own progress."""
        email = clean_email(email)
        c = self.db.one("SELECT * FROM candidates WHERE email=? COLLATE NOCASE", (email,)) if email else None
        now = datetime.now(timezone.utc)
        order = {"in_progress": 0, "open": 1, "upcoming": 2, "completed": 3, "closed": 4}
        out = []
        for row in self.db.all("SELECT id FROM exams WHERE is_active=1"):
            e = self.store.get_exam(row["id"])
            if not e or not e["questions"] or not self.allowed(e, email):
                continue
            item = self._exam_public(e)
            item["window"] = self.window(e, now)
            item["attempt"] = None
            item["attempts"] = self._attempts(c["id"], e) if c else []
            current = next((a for a in item["attempts"] if not a["archived"]), None)
            if current:
                item["attempt"] = {k: current[k] for k in ("id", "no", "status", "score", "max_score")}
            # the admin allowed a retake: earlier attempts are kept, and a new one may be started
            item["retake"] = current is None and bool(item["attempts"])
            state = item["attempt"]["status"] if item["attempt"] else item["window"]
            item["state"] = state
            out.append(item)
        out.sort(key=lambda x: (order.get(x["state"], 9), x["starts_at"] or "", x["title"].lower()))
        return {"server_now": now.isoformat(), "tests": out}

    def _attempts(self, cid: int, exam: dict) -> list[dict]:
        """Every attempt of this person at this test, oldest first (attempts before a retake are kept)."""
        out = []
        rows = self.db.all("SELECT * FROM sessions WHERE candidate_id=? AND exam_id=? ORDER BY id", (cid, exam["id"]))
        for n, s in enumerate(rows, 1):
            if not s["archived"] and s["status"] == "in_progress" and self.remaining(s) <= 0:
                self.finish_session(s["id"], "timed_out")
                s = self.db.one("SELECT * FROM sessions WHERE id=?", (s["id"],))
            status = s["status"]
            if s["archived"] and status != "completed":
                status = "stopped"  # the admin allowed a retake before this attempt was finished
            show = status == "completed" and exam["show_score"]
            out.append({"id": s["id"], "no": n, "status": status, "archived": bool(s["archived"]),
                        "end_reason": s["end_reason"], "started_at": s["started_at"], "ended_at": s["ended_at"],
                        "score": s["score"] if show else None, "max_score": s["max_score"] if show else None})
        return out

    def my_result(self, email: str, attempt_id) -> dict:
        """The result of one finished attempt of this person (as shown at the end of the test)."""
        c = self._candidate_by_email(email)
        try:
            s = self.db.one("SELECT * FROM sessions WHERE id=? AND candidate_id=?", (int(attempt_id), c["id"]))
        except (TypeError, ValueError):
            s = None
        if not s or s["status"] != "completed":
            raise ExamError("This attempt has no result yet.", 404)
        exam = self.store.get_exam(s["exam_id"])
        if not exam:
            raise ExamError("This test no longer exists.", 404)
        no = self.db.scalar("SELECT COUNT(*) FROM sessions WHERE candidate_id=? AND exam_id=? AND id<=?",
                            (c["id"], s["exam_id"], s["id"]))
        return {"screen": "result", "candidate": {"name": c["name"], "id": c["email"]},
                "exam": {"title": exam["title"]}, "attempt_no": no, "result": self.result(s, exam)}

    def login_profile(self, exam_id, email: str, access_code: str, machine: str, ip: str,
                      offline: bool = False) -> dict:
        """Start (or continue) a test as the registered person on this computer.
        offline: the desktop app writes the test on the PC and uploads it once at the end (see upload)."""
        c = self._candidate_by_email(email)
        try:
            exam = self.store.get_exam(int(exam_id))
        except (TypeError, ValueError):
            exam = None
        if not exam or not exam["is_active"] or not exam["questions"]:
            raise ExamError("This test is not available.")
        sess = self.db.one("SELECT * FROM sessions WHERE candidate_id=? AND exam_id=? AND archived=0",
                           (c["id"], exam["id"]))
        if sess and sess["status"] != "in_progress":
            raise ExamError("You have already completed this test.")
        if not sess:  # continuing a started test is always allowed until its own deadline
            self._check_can_start(exam, c["email"])
            if exam["access_code"] and str(access_code or "").strip() != exam["access_code"]:
                self.db.log_event(None, "login_bad_code", f"email={c['email']} exam={exam['id']}")
                raise ExamError("Wrong access code. Ask the invigilator.")
        out = self._open_session(c["id"], exam, machine, ip)
        if offline:
            sid = self.session(out["token"])["id"]
            self.db.execute("UPDATE sessions SET mode='offline' WHERE id=?", (sid,))
            out["offline"] = self._offline_package(exam, sid)
        return out

    @staticmethod
    def _offline_package(exam: dict, sid: int) -> dict:
        """What the desktop app needs to run the test on the PC. Hidden tests and correct MCQ answers are never
        included: the visible examples are already in the questions, and the full grading happens on upload."""
        return {"session_id": sid, "run_timeout": exam["run_timeout"], "max_violations": exam["max_violations"],
                "block_paste": exam["block_paste"], "show_score": exam["show_score"],
                "server_now": datetime.now(timezone.utc).isoformat()}

    # ============================================================ offline
    def heartbeat(self, token: str, data: dict) -> dict:
        """The once-a-minute signal of an offline attempt: keeps the admin's live view current (last seen,
        warnings) and tells the PC about added time or an attempt the admin ended."""
        s = self.db.one("SELECT * FROM sessions WHERE token=?", (token,)) if token else None
        if not s:
            raise ExamError("Not signed in.", 401)
        if s["archived"]:
            return {"status": "reset"}
        self.db.execute("UPDATE sessions SET last_seen_at=? WHERE id=?", (now_iso(), s["id"]))
        for ev in (data.get("events") or [])[:100]:
            if isinstance(ev, dict) and ev.get("type") in CLIENT_EVENTS and s["status"] == "in_progress":
                # saved at the moment it happened on the PC, not when the heartbeat reached the server
                self.db.log_event(s["id"], ev["type"], str(ev.get("detail") or "")[:400], event_time(ev.get("at")))
        return {"status": s["status"], "remaining_seconds": self.remaining(s), "end_reason": s["end_reason"]}

    def upload(self, token: str, data: dict) -> dict:
        """The finished offline attempt, sent once by the desktop app. Stores everything it recorded and grades it
        against all tests (hidden ones too). Sending it again changes nothing."""
        s = self.db.one("SELECT * FROM sessions WHERE token=?", (token,)) if token else None
        if not s:
            raise ExamError("Not signed in.", 401)
        if s["archived"]:
            raise ExamError("The admin allowed a retake, so this attempt was closed.", 410)
        with self._lock(s["id"]):
            s = self.db.one("SELECT * FROM sessions WHERE id=?", (s["id"],))
            if s["uploaded_at"]:
                return self.state(token)
            exam = self.store.get_exam(s["exam_id"])
            by_id = {q["id"]: q for q in exam["questions"]}
            sid = s["id"]
            with self.db.connect() as con:  # replace whatever the server had (normally nothing) in one go
                con.execute("DELETE FROM answers WHERE session_id=?", (sid,))
                for qid_raw, a in (data.get("answers") or {}).items():
                    try:
                        q = by_id.get(int(qid_raw))
                    except (TypeError, ValueError):
                        q = None
                    if not q or not isinstance(a, dict):
                        continue
                    if q["type"] == "code":
                        con.execute("INSERT INTO answers (session_id, question_id, code, updated_at, submit_count,"
                                    " last_submitted_at) VALUES (?,?,?,?,?,?)",
                                    (sid, q["id"], str(a.get("code") or "")[:100_000], a.get("updated_at") or now_iso(),
                                     int(a.get("submit_count") or 0), a.get("last_submitted_at")))
                    else:
                        try:
                            chosen = sorted({int(x) for x in (a.get("choices") or [])
                                             if 0 <= int(x) < len(q["options"])})
                        except (TypeError, ValueError):
                            chosen = []
                        if len(chosen) > 1 and not q["multiple"]:
                            chosen = chosen[:1]
                        score = self.mcq_score(q, chosen)
                        con.execute("INSERT INTO answers (session_id, question_id, choices, updated_at, score, total,"
                                    " passed, submit_count) VALUES (?,?,?,?,?,1,?,?)",
                                    (sid, q["id"], json.dumps(chosen), a.get("updated_at") or now_iso(), score,
                                     int(score > 0), int(a.get("submit_count") or 1)))
                for snap in (data.get("snapshots") or [])[:20_000]:
                    if int(snap.get("qid", 0) or 0) in by_id:
                        con.execute("INSERT INTO code_snapshots (session_id, question_id, code, saved_at) "
                                    "VALUES (?,?,?,?)", (sid, int(snap["qid"]), str(snap.get("code") or "")[:100_000],
                                                         str(snap.get("at") or now_iso())))
                for r in (data.get("runs") or [])[:5_000]:
                    if int(r.get("qid", 0) or 0) in by_id:
                        con.execute(
                            "INSERT INTO runs (session_id, question_id, kind, code, stdin, stdout, stderr, exit_code,"
                            " timed_out, passed, total, duration_ms, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                            (sid, int(r["qid"]), str(r.get("kind") or "run")[:10], str(r.get("code") or "")[:100_000],
                             r.get("stdin"), r.get("stdout"), r.get("stderr"), r.get("exit_code"), r.get("timed_out"),
                             r.get("passed"), r.get("total"), r.get("duration_ms"), str(r.get("at") or now_iso())))
                # the upload carries every event of the attempt: drop the copies the heartbeats already sent
                kinds = sorted(CLIENT_EVENTS | {"mcq_answer"})
                con.execute(f"DELETE FROM events WHERE session_id=? AND type IN ({','.join('?' * len(kinds))})",
                            (sid, *kinds))
                for ev in (data.get("events") or [])[:5_000]:
                    if isinstance(ev, dict) and ev.get("type") in CLIENT_EVENTS | {"mcq_answer"}:
                        con.execute("INSERT INTO events (session_id, type, detail, created_at) VALUES (?,?,?,?)",
                                    (sid, ev["type"], str(ev.get("detail") or "")[:500], event_time(ev.get("at"))))
            # grade on the server, against every test: each submitted version (the best counts) and the last code
            for q in exam["questions"]:
                if q["type"] != "code":
                    continue
                a = (data.get("answers") or {}).get(str(q["id"])) or {}
                versions = []
                for code in [*(a.get("submitted") or [])[-MAX_GRADED_VERSIONS:], a.get("code")]:
                    code = str(code or "")
                    if code.strip() and code != q["starter_code"] and code not in versions:
                        versions.append(code)
                submitted = set(a.get("submitted") or [])
                for code in versions:  # "graded": a submission from the PC; "final": last code, never submitted
                    self._record_grade(sid, q, code, "graded" if code in submitted else "final",
                                       runner.grade(code, q["tests"], exam["run_timeout"]))
            late = (datetime.now(timezone.utc) - parse_iso(s["deadline"])).total_seconds()
            self.db.execute("UPDATE sessions SET uploaded_at=? WHERE id=?", (now_iso(), sid))
            self.db.log_event(sid, "uploaded", f"from the PC{f', {int(late // 60)} min after the deadline' if late > 60 else ''}")
            reason = data.get("reason") if data.get("reason") in ("submitted", "timed_out", "violations") else "submitted"
            if s["status"] == "in_progress":
                self.finish_session(sid, reason)
            else:  # the server already closed it (admin, or no upload by the deadline): score it again
                self._rescore(sid, exam)
        return self.state(token)

    def _rescore(self, sid: int, exam: dict) -> None:
        qids = [q["id"] for q in exam["questions"]]
        total = self.db.scalar(f"SELECT COALESCE(SUM(score),0) FROM answers WHERE session_id=? AND question_id IN "
                               f"({','.join('?' * len(qids))})", (sid, *qids)) if qids else 0.0
        self.db.execute("UPDATE sessions SET score=?, max_score=? WHERE id=?",
                        (round(max(0.0, total or 0.0), 2), exam["total_points"], sid))

    # ============================================================== exams
    def active_exams(self) -> list[dict]:
        out = []
        for row in self.db.all("SELECT id FROM exams WHERE is_active=1 ORDER BY title"):
            e = self.store.get_exam(row["id"])
            if e and e["questions"] and e.get("audience") != "invited" and self.window(e) == "open":
                out.append(self._exam_public(e))
        return out

    # ============================================================== login
    def login(self, exam_id, name: str, external_id: str, access_code: str, machine: str, ip: str) -> dict:
        name = " ".join(str(name or "").split())
        external_id = str(external_id or "").strip().upper()
        if not (2 <= len(name) <= 80):
            raise ExamError("Please enter your full name.")
        if not ID_RE.match(external_id):
            raise ExamError("ID may contain only letters, digits and . _ / @ -")
        try:
            exam = self.store.get_exam(int(exam_id))
        except (TypeError, ValueError):
            exam = None
        if not exam or not exam["is_active"]:
            raise ExamError("Please choose an available test.")
        if exam["access_code"] and str(access_code or "").strip() != exam["access_code"]:
            self.db.log_event(None, "login_bad_code", f"id={external_id} exam={exam['id']}")
            raise ExamError("Wrong access code. Ask the invigilator.")
        if exam.get("audience") == "invited" and not self.allowed(exam, external_id.lower()):
            raise ExamError("This test is not assigned to you. Ask the invigilator.", 403)

        cand = self.db.one("SELECT * FROM candidates WHERE external_id=?", (external_id,))
        if cand is None:
            cid = self.db.execute("INSERT INTO candidates (external_id, name, created_at) VALUES (?,?,?)",
                                  (external_id, name, now_iso()))
        else:
            cid = cand["id"]
            if cand["name"].lower() != name.lower():
                self.db.log_event(None, "login_name_mismatch",
                                  f"id={external_id} entered={name!r} stored={cand['name']!r}")
                raise ExamError("This ID is registered under a different name. Ask the invigilator.")

        sess = self.db.one("SELECT * FROM sessions WHERE candidate_id=? AND exam_id=? AND archived=0",
                           (cid, exam["id"]))
        if sess and sess["status"] != "in_progress":
            self.db.log_event(sess["id"], "login_rejected", "already completed")
            raise ExamError("You have already completed this test.")
        if not sess:
            w = self.window(exam)
            if w != "open":
                raise ExamError("This test has not opened yet." if w == "upcoming" else "This test is closed.", 403)
        return self._open_session(cid, exam, machine, ip)

    def _open_session(self, cid: int, exam: dict, machine: str, ip: str) -> dict:
        token = secrets.token_urlsafe(32)
        sess = self.db.one("SELECT * FROM sessions WHERE candidate_id=? AND exam_id=? AND archived=0",
                           (cid, exam["id"]))
        if sess:
            # Resume: rotate the token so any other open copy is signed out.
            self.db.execute("UPDATE sessions SET token=?, machine=?, ip=?, last_seen_at=? WHERE id=?",
                            (token, machine, ip, now_iso(), sess["id"]))
            self.db.log_event(sess["id"], "resumed", f"remaining={self.remaining(sess)}s machine={machine} ip={ip}")
        else:
            start = datetime.now(timezone.utc).replace(microsecond=0)
            deadline = start + timedelta(minutes=exam["duration_minutes"])
            if exam.get("ends_at"):  # a scheduled test ends for everyone at its closing time
                deadline = min(deadline, parse_iso(exam["ends_at"]))
            order = [q["id"] for q in exam["questions"]]
            sid = self.db.execute(
                "INSERT INTO sessions (candidate_id, exam_id, token, question_order, started_at, deadline, max_score,"
                " machine, ip, last_seen_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (cid, exam["id"], token, "[]", start.isoformat(), deadline.isoformat(), exam["total_points"],
                 machine, ip, now_iso()))
            if exam["shuffle_questions"]:
                # mix the order within each kind only, so multiple-choice questions stay where they were put
                # (normally first) and coding questions stay after them
                rng = random.Random(sid)
                kinds = [q["type"] for q in exam["questions"]]
                pools = {}
                for qid, kind in zip(order, kinds):
                    pools.setdefault(kind, []).append(qid)
                for pool in pools.values():
                    rng.shuffle(pool)
                order = [pools[kind].pop(0) for kind in kinds]
            self.db.execute("UPDATE sessions SET question_order=? WHERE id=?", (json.dumps(order), sid))
            for q in exam["questions"]:
                self.db.execute("INSERT INTO answers (session_id, question_id, code, updated_at) VALUES (?,?,?,?)",
                                (sid, q["id"], q["starter_code"] if q["type"] == "code" else "", now_iso()))
            self.db.log_event(sid, "started", f"machine={machine} ip={ip}")
        return {"token": token, **self.state(token)}

    # ============================================================== state
    def state(self, token: str) -> dict:
        s = self.session(token)
        if s["status"] == "in_progress" and self.remaining(s) <= 0:
            self.finish_session(s["id"], "timed_out")
            s = self.session(token)
        exam = self.store.get_exam(s["exam_id"])
        candidate = {"name": s["name"], "id": s["external_id"]}
        if s["status"] != "in_progress":
            return {"screen": "result", "candidate": candidate, "exam": {"title": exam["title"]},
                    "result": self.result(s, exam)}
        by_id = {q["id"]: q for q in exam["questions"]}
        order = [qid for qid in json.loads(s["question_order"] or "[]") if qid in by_id]
        order += [qid for qid in by_id if qid not in order]  # questions added after start
        answers = {a["question_id"]: a for a in self.db.all("SELECT * FROM answers WHERE session_id=?", (s["id"],))}
        ans_out = {}
        for qid in order:
            a = answers.get(qid)
            q = by_id[qid]
            if q["type"] == "code":
                ans_out[qid] = {"code": a["code"] if a else q["starter_code"], "score": a["score"] if a else 0,
                                "passed": a["passed"] if a else 0, "total": a["total"] if a else 0,
                                "submit_count": a["submit_count"] if a else 0}
            else:
                ans_out[qid] = {"choices": json.loads(a["choices"]) if a and a["choices"] else []}
        return {
            "screen": "exam",
            "candidate": candidate,
            "exam": {k: v for k, v in self._exam_public(exam).items()},
            "remaining_seconds": self.remaining(s),
            "violations": self._violations(s["id"]),
            "questions": [self.public_question(by_id[qid]) for qid in order],
            "answers": ans_out,
        }

    # ============================================================ answers
    def save_code(self, token: str, qid, code: str) -> dict:
        s = self._active(token)
        q = self._question(s, qid)
        if q["type"] != "code":
            raise ExamError("Not a coding question.")
        return self._save_code(s["id"], q["id"], code)

    def _save_code(self, sid: int, qid: int, code: str) -> dict:
        code = (code or "")[:100_000]
        row = self.db.one("SELECT code FROM answers WHERE session_id=? AND question_id=?", (sid, qid))
        if row and row["code"] == code:
            return {"saved": False}
        ts = now_iso()
        if row:
            self.db.execute("UPDATE answers SET code=?, updated_at=? WHERE session_id=? AND question_id=?",
                            (code, ts, sid, qid))
        else:
            self.db.execute("INSERT INTO answers (session_id, question_id, code, updated_at) VALUES (?,?,?,?)",
                            (sid, qid, code, ts))
        self.db.execute("INSERT INTO code_snapshots (session_id, question_id, code, saved_at) VALUES (?,?,?,?)",
                        (sid, qid, code, ts))
        return {"saved": True, "saved_at": ts}

    @staticmethod
    def mcq_score(q: dict, choices: list[int]) -> float:
        if not choices:
            return 0.0
        return float(q["points"]) if sorted(choices) == sorted(q["correct"]) else -float(q["negative_points"])

    def answer_mcq(self, token: str, qid, choices) -> dict:
        s = self._active(token)
        q = self._question(s, qid)
        if q["type"] != "mcq":
            raise ExamError("Not a multiple-choice question.")
        try:
            chosen = sorted({int(c) for c in (choices or [])})
        except (TypeError, ValueError):
            raise ExamError("Invalid answer.")
        if any(c < 0 or c >= len(q["options"]) for c in chosen):
            raise ExamError("Invalid answer.")
        if len(chosen) > 1 and not q["multiple"]:
            raise ExamError("Only one answer is allowed for this question.")
        score = self.mcq_score(q, chosen)
        ts = now_iso()
        with self.db.connect() as con:
            con.execute("INSERT INTO answers (session_id, question_id, choices, updated_at, score, total, passed,"
                        " submit_count) VALUES (?,?,?,?,?,1,?,1) ON CONFLICT(session_id, question_id) DO UPDATE SET"
                        " choices=excluded.choices, updated_at=excluded.updated_at, score=excluded.score,"
                        " passed=excluded.passed, total=1, submit_count=answers.submit_count+1",
                        (s["id"], q["id"], json.dumps(chosen), ts, score, int(score > 0)))
        self.db.log_event(s["id"], "mcq_answer", f"q={q['id']} choices={chosen}")
        return {"saved": True, "choices": chosen}

    # ============================================================ running
    def run(self, token: str, qid, code: str, stdin: str) -> dict:
        s = self._active(token)
        q = self._question(s, qid)
        self._save_code(s["id"], q["id"], code)
        exam = self.db.one("SELECT run_timeout FROM exams WHERE id=?", (s["exam_id"],))
        res = runner.run_code(code, stdin or "", exam["run_timeout"])
        self.db.execute(
            "INSERT INTO runs (session_id, question_id, kind, code, stdin, stdout, stderr, exit_code, timed_out,"
            " duration_ms, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (s["id"], q["id"], "run", code, stdin, res["stdout"], res["stderr"], res["exit_code"],
             int(res["timed_out"]), res["duration_ms"], now_iso()))
        return res

    def grade(self, token: str, qid, code: str, kind: str) -> dict:
        s = self._active(token)
        q = self._question(s, qid)
        if q["type"] != "code":
            raise ExamError("Not a coding question.")
        self._save_code(s["id"], q["id"], code)
        timeout = self.db.scalar("SELECT run_timeout FROM exams WHERE id=?", (s["exam_id"],))
        tests = q["tests"] if kind == "submit" else [t for t in q["tests"] if not t["hidden"]]
        g = runner.grade(code, tests, timeout)
        with self._lock(s["id"]):
            self._record_grade(s["id"], q, code, kind, g)
        out = {"passed": g["passed"], "total": g["total"], "results": g["results"], "stderr": g["stderr"]}
        if kind == "submit":
            a = self.db.one("SELECT score, submit_count FROM answers WHERE session_id=? AND question_id=?",
                            (s["id"], q["id"]))
            out.update(score=round(q["points"] * g["passed"] / max(1, g["total"]), 2), best_score=a["score"],
                       points=q["points"], submit_count=a["submit_count"])
        return out

    def _record_grade(self, sid: int, q: dict, code: str, kind: str, g: dict) -> None:
        ts = now_iso()
        self.db.execute(
            "INSERT INTO runs (session_id, question_id, kind, code, stderr, passed, total, duration_ms, created_at)"
            " VALUES (?,?,?,?,?,?,?,?,?)",
            (sid, q["id"], kind, code, g["stderr"], g["passed"], g["total"], g["duration_ms"], ts))
        if kind not in ("submit", "final", "graded"):
            return
        score = round(q["points"] * g["passed"] / max(1, g["total"]), 2)
        with self.db.connect() as con:
            a = con.execute("SELECT score, best_code FROM answers WHERE session_id=? AND question_id=?",
                            (sid, q["id"])).fetchone()
            if a is None:
                con.execute("INSERT INTO answers (session_id, question_id, code, updated_at) VALUES (?,?,?,?)",
                            (sid, q["id"], code, ts))
                a = {"score": 0, "best_code": None}
            if kind == "submit":  # ("graded" = an offline submission graded on upload: already counted on the PC)
                con.execute("UPDATE answers SET submit_count=submit_count+1, last_submitted_at=? "
                            "WHERE session_id=? AND question_id=?", (ts, sid, q["id"]))
            if a["best_code"] is None or score >= a["score"]:  # keep the best attempt
                con.execute("UPDATE answers SET best_code=?, passed=?, total=?, score=? "
                            "WHERE session_id=? AND question_id=?", (code, g["passed"], g["total"], score, sid, q["id"]))

    # ============================================================= events
    def log_event(self, token: str, type_: str, detail: str = "") -> dict:
        if type_ not in CLIENT_EVENTS:
            raise ExamError("Unknown event.")
        s = self.session(token)
        if s["status"] != "in_progress":
            return {"violations": 0}
        if type_ in VIOLATION_TYPES:
            recent = self.db.scalar(
                f"SELECT COUNT(*) FROM events WHERE session_id=? AND type IN ({','.join('?' * len(VIOLATION_TYPES))})"
                " AND created_at > ?",
                (s["id"], *VIOLATION_TYPES,
                 (datetime.now(timezone.utc) - timedelta(seconds=FOCUS_DEBOUNCE_SECONDS)).isoformat()))
            if recent:
                if type_ == "escape_attempt":  # still recorded for the admin, not counted again
                    self.db.log_event(s["id"], "blocked_shortcut", str(detail)[:500])
                return {"violations": self._violations(s["id"])}
        self.db.log_event(s["id"], type_, str(detail)[:500])
        n = self._violations(s["id"])
        limit = self.db.scalar("SELECT max_violations FROM exams WHERE id=?", (s["exam_id"],)) or 0
        if limit and n >= limit:
            self.finish_session(s["id"], "violations")
            return {"violations": n, "finished": True}
        return {"violations": n}

    # ============================================================= finish
    def finish(self, token: str, reason: str) -> dict:
        s = self.session(token)
        if reason not in ("submitted", "timed_out"):
            reason = "submitted"
        if reason == "timed_out" and self.remaining(s) > 5:
            reason = "submitted"  # the client clock is not trusted
        self.finish_session(s["id"], reason)
        return self.state(token)

    def finish_session(self, sid: int, reason: str) -> None:
        with self._lock(sid):
            s = self.db.one("SELECT * FROM sessions WHERE id=?", (sid,))
            if not s or s["status"] != "in_progress":
                return
            exam = self.store.get_exam(s["exam_id"])
            # Grade the latest code of every coding question if it was never graded, so nothing is lost.
            for q in exam["questions"]:
                if q["type"] != "code":
                    continue
                a = self.db.one("SELECT code, best_code FROM answers WHERE session_id=? AND question_id=?",
                                (sid, q["id"]))
                code = a["code"] if a else ""
                if code.strip() and code != q["starter_code"] and code != (a or {}).get("best_code"):
                    self._record_grade(sid, q, code, "final", runner.grade(code, q["tests"], exam["run_timeout"]))
            qids = [q["id"] for q in exam["questions"]]
            total = 0.0
            if qids:
                total = self.db.scalar(
                    f"SELECT COALESCE(SUM(score),0) FROM answers WHERE session_id=? AND question_id IN "
                    f"({','.join('?' * len(qids))})", (sid, *qids)) or 0.0
            total = round(max(0.0, total), 2)
            self.db.execute("UPDATE sessions SET status='completed', end_reason=?, ended_at=?, score=?, max_score=? "
                            "WHERE id=?", (reason, now_iso(), total, exam["total_points"], sid))
            self.db.log_event(sid, "finished", f"reason={reason} score={total}")

    def finalize_expired(self) -> int:
        """Background job: submit sessions whose time ran out even if the client is gone."""
        n = 0
        for s in self.db.all("SELECT id, deadline, mode FROM sessions WHERE status='in_progress' AND archived=0"):
            grace = OFFLINE_GRACE_SECONDS if s["mode"] == "offline" else 0
            if parse_iso(s["deadline"]) + timedelta(seconds=grace) <= datetime.now(timezone.utc):
                self.finish_session(s["id"], "timed_out")
                n += 1
        return n

    def result(self, s: dict, exam: dict) -> dict:
        show = exam["show_score"]
        rows = {a["question_id"]: a for a in self.db.all("SELECT * FROM answers WHERE session_id=?", (s["id"],))}
        per_q = []
        for q in exam["questions"]:
            a = rows.get(q["id"], {})
            per_q.append({"title": q["title"], "type": q["type"], "points": q["points"],
                          "score": a.get("score", 0) if show else None,
                          "passed": a.get("passed", 0) if show else None,
                          "total": (a.get("total") or len(q["tests"])) if q["type"] == "code" else 1,
                          "answered": bool(a.get("choices") and json.loads(a["choices"])) if q["type"] == "mcq"
                          else bool(a.get("best_code"))})
        return {"show_score": show, "score": s["score"] if show else None, "max_score": s["max_score"],
                "end_reason": s["end_reason"], "started_at": s["started_at"], "ended_at": s["ended_at"],
                "questions": per_q}
