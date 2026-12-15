"""Admin accounts, results, monitoring and attempt management."""

from __future__ import annotations

import csv
import io
import json
import secrets
from datetime import datetime, timedelta, timezone

from .config import DEFAULT_ADMIN_PASSWORD, hash_password, verify_password
from .db import Database, now_iso, parse_iso
from .exams import ExamStore, ValidationError
from .service import VIOLATION_TYPES, CandidateService

SESSION_HOURS = 12
EXIT_PW_KEY = "kiosk_exit_password"


class AdminService:
    def __init__(self, db: Database, store: ExamStore, candidates: CandidateService):
        self.db = db
        self.store = store
        self.cand = candidates

    # ============================================================ accounts
    def ensure_default_admin(self) -> None:
        if not self.db.scalar("SELECT COUNT(*) FROM admins"):
            h, s = hash_password(DEFAULT_ADMIN_PASSWORD)
            self.db.execute("INSERT INTO admins (username, pw_hash, pw_salt, must_change, created_at) VALUES (?,?,?,1,?)",
                            ("admin", h, s, now_iso()))
        if self.db.get_setting(EXIT_PW_KEY) is None:
            h, s = hash_password(DEFAULT_ADMIN_PASSWORD)
            self.db.set_setting(EXIT_PW_KEY, json.dumps({"hash": h, "salt": s, "default": True}))

    def login(self, username: str, password: str) -> str | None:
        a = self.db.one("SELECT * FROM admins WHERE username=?", (str(username or "").strip(),))
        if not a or not verify_password(password, a["pw_hash"], a["pw_salt"]):
            self.db.log_event(None, "admin_login_failed", f"user={str(username)[:40]}")
            return None
        token = secrets.token_urlsafe(32)
        exp = (datetime.now(timezone.utc) + timedelta(hours=SESSION_HOURS)).isoformat(timespec="seconds")
        self.db.execute("INSERT INTO admin_sessions (token, admin_id, created_at, expires_at) VALUES (?,?,?,?)",
                        (token, a["id"], now_iso(), exp))
        self.db.execute("DELETE FROM admin_sessions WHERE expires_at < ?", (now_iso(),))
        return token

    def admin_for(self, token: str | None) -> dict | None:
        if not token:
            return None
        row = self.db.one("""SELECT a.id, a.username, a.must_change, s.expires_at FROM admin_sessions s
                             JOIN admins a ON a.id = s.admin_id WHERE s.token=?""", (token,))
        if not row or parse_iso(row["expires_at"]) < datetime.now(timezone.utc):
            return None
        return {"id": row["id"], "username": row["username"], "must_change": bool(row["must_change"])}

    def logout(self, token: str) -> None:
        self.db.execute("DELETE FROM admin_sessions WHERE token=?", (token,))

    def change_password(self, admin_id: int, current: str, new: str) -> None:
        a = self.db.one("SELECT * FROM admins WHERE id=?", (admin_id,))
        if not verify_password(current, a["pw_hash"], a["pw_salt"]):
            raise ValidationError("Current password is wrong.")
        self._check_new(new)
        h, s = hash_password(new)
        self.db.execute("UPDATE admins SET pw_hash=?, pw_salt=?, must_change=0 WHERE id=?", (h, s, admin_id))

    @staticmethod
    def _check_new(pw: str) -> None:
        if len(pw or "") < 8:
            raise ValidationError("Use at least 8 characters.")

    def list_admins(self) -> list[dict]:
        return self.db.all("SELECT id, username, must_change, created_at FROM admins ORDER BY username")

    def add_admin(self, username: str, password: str) -> None:
        username = str(username or "").strip()
        if not username or len(username) > 40:
            raise ValidationError("Enter a username.")
        self._check_new(password)
        if self.db.one("SELECT id FROM admins WHERE username=?", (username,)):
            raise ValidationError("That username already exists.")
        h, s = hash_password(password)
        self.db.execute("INSERT INTO admins (username, pw_hash, pw_salt, must_change, created_at) VALUES (?,?,?,0,?)",
                        (username, h, s, now_iso()))

    def delete_admin(self, me: int, admin_id: int) -> None:
        if me == admin_id:
            raise ValidationError("You cannot delete your own account.")
        self.db.execute("DELETE FROM admins WHERE id=?", (admin_id,))

    # ------------------------------------------------ kiosk exit password
    def exit_password_info(self) -> dict:
        info = json.loads(self.db.get_setting(EXIT_PW_KEY) or "{}")
        return {"is_default": bool(info.get("default"))}

    def set_exit_password(self, pw: str) -> None:
        if len(pw or "") < 6:
            raise ValidationError("Use at least 6 characters.")
        h, s = hash_password(pw)
        self.db.set_setting(EXIT_PW_KEY, json.dumps({"hash": h, "salt": s, "default": False}))

    def check_exit_password(self, pw: str) -> bool:
        info = json.loads(self.db.get_setting(EXIT_PW_KEY) or "{}")
        return verify_password(pw, info.get("hash", ""), info.get("salt", ""))

    # ============================================================ dashboard
    def dashboard(self) -> dict:
        return {
            "exams": self.db.scalar("SELECT COUNT(*) FROM exams"),
            "active_exams": self.db.scalar("SELECT COUNT(*) FROM exams WHERE is_active=1"),
            "candidates": self.db.scalar("SELECT COUNT(*) FROM candidates"),
            "live": self.db.scalar("SELECT COUNT(*) FROM sessions WHERE status='in_progress' AND archived=0"),
            "completed": self.db.scalar("SELECT COUNT(*) FROM sessions WHERE status='completed' AND archived=0"),
            "recent": self.db.all("""
                SELECT s.id, c.name, c.external_id, e.title AS exam_title, s.status, s.score, s.max_score,
                       s.started_at, s.ended_at FROM sessions s
                JOIN candidates c ON c.id=s.candidate_id JOIN exams e ON e.id=s.exam_id
                WHERE s.archived=0 ORDER BY COALESCE(s.ended_at, s.started_at) DESC LIMIT 8"""),
        }

    # ============================================================== results
    _RESULT_SQL = f"""
        SELECT s.id, c.name, c.external_id, s.status, s.end_reason, s.score, s.max_score, s.started_at,
               s.ended_at, s.deadline, s.machine, s.ip, s.last_seen_at,
               (SELECT COUNT(*) FROM events ev WHERE ev.session_id=s.id
                  AND ev.type IN ({','.join(repr(t) for t in VIOLATION_TYPES)})) AS warnings,
               (SELECT COUNT(*) FROM runs r WHERE r.session_id=s.id) AS runs
        FROM sessions s JOIN candidates c ON c.id=s.candidate_id
        WHERE s.exam_id=? AND s.archived=0 ORDER BY c.external_id"""

    def results(self, exam_id: int) -> list[dict]:
        rows = self.db.all(self._RESULT_SQL, (exam_id,))
        for r in rows:
            r["remaining_seconds"] = self.cand.remaining(r) if r["status"] == "in_progress" else 0
            r["percent"] = round(100 * r["score"] / r["max_score"], 1) if r["score"] is not None and r["max_score"] else None
        return rows

    def per_question_scores(self, exam_id: int) -> dict:
        return {(a["session_id"], a["question_id"]): a["score"] for a in self.db.all(
            """SELECT a.session_id, a.question_id, a.score FROM answers a
               JOIN sessions s ON s.id=a.session_id WHERE s.exam_id=? AND s.archived=0""", (exam_id,))}

    def results_csv(self, exam_id: int) -> str:
        exam = self.store.get_exam(exam_id, with_tests=False)
        rows = self.results(exam_id)
        per_q = {}
        for a in self.db.all("""SELECT a.session_id, a.question_id, a.score FROM answers a
                                JOIN sessions s ON s.id=a.session_id WHERE s.exam_id=? AND s.archived=0""", (exam_id,)):
            per_q[(a["session_id"], a["question_id"])] = a["score"]
        buf = io.StringIO()
        w = csv.writer(buf)
        qs = exam["questions"]
        w.writerow(["ID", "Name", "Status", "How it ended", "Score", "Max", "Percent", "Warnings", "Runs",
                    "Started (UTC)", "Ended (UTC)", "Machine", "IP"] + [f"Q{i + 1}: {q['title']}" for i, q in enumerate(qs)])
        for r in rows:
            w.writerow([r["external_id"], r["name"], r["status"], r["end_reason"] or "", r["score"], r["max_score"],
                        r["percent"], r["warnings"], r["runs"], r["started_at"], r["ended_at"] or "", r["machine"],
                        r["ip"]] + [per_q.get((r["id"], q["id"]), 0) for q in qs])
        return buf.getvalue()

    def session_detail(self, sid: int) -> dict:
        s = self.db.one("""SELECT s.*, c.name, c.external_id, e.title AS exam_title FROM sessions s
                           JOIN candidates c ON c.id=s.candidate_id JOIN exams e ON e.id=s.exam_id WHERE s.id=?""", (sid,))
        if not s:
            raise ValidationError("Attempt not found.")
        s.pop("token", None)
        exam = self.store.get_exam(s["exam_id"])
        answers = {a["question_id"]: a for a in self.db.all("SELECT * FROM answers WHERE session_id=?", (sid,))}
        questions = []
        for q in exam["questions"]:
            a = answers.get(q["id"], {})
            item = {"id": q["id"], "type": q["type"], "title": q["title"], "points": q["points"],
                    "score": a.get("score", 0)}
            if q["type"] == "code":
                item.update(code=a.get("code", ""), best_code=a.get("best_code"), passed=a.get("passed", 0),
                            total=a.get("total", 0) or len(q["tests"]), submit_count=a.get("submit_count", 0),
                            snapshots=self.db.scalar("SELECT COUNT(*) FROM code_snapshots WHERE session_id=? AND question_id=?",
                                                     (sid, q["id"])))
            else:
                item.update(options=q["options"], correct=q["correct"],
                            choices=json.loads(a["choices"]) if a.get("choices") else [])
            questions.append(item)
        s["remaining_seconds"] = self.cand.remaining(s) if s["status"] == "in_progress" else 0
        return {
            "session": s,
            "questions": questions,
            "runs": self.db.all("""SELECT id, question_id, kind, passed, total, exit_code, timed_out, duration_ms,
                                   created_at FROM runs WHERE session_id=? ORDER BY id DESC LIMIT 300""", (sid,)),
            "events": self.db.all("SELECT type, detail, created_at FROM events WHERE session_id=? ORDER BY created_at, id", (sid,)),
            "warnings": self.cand._violations(sid),
        }

    def run_detail(self, run_id: int) -> dict:
        r = self.db.one("SELECT * FROM runs WHERE id=?", (run_id,))
        if not r:
            raise ValidationError("Run not found.")
        return r

    def snapshots(self, sid: int, qid: int) -> list[dict]:
        return self.db.all("SELECT id, code, saved_at FROM code_snapshots WHERE session_id=? AND question_id=? ORDER BY id",
                           (sid, qid))

    def end_session(self, sid: int, who: str) -> None:
        self.db.log_event(sid, "ended_by_admin", f"by={who}")
        self.cand.finish_session(sid, "admin")

    def extend_session(self, sid: int, minutes: int, who: str) -> None:
        s = self.db.one("SELECT * FROM sessions WHERE id=?", (sid,))
        if not s or s["status"] != "in_progress":
            raise ValidationError("Only a running attempt can get extra time.")
        if not 1 <= int(minutes) <= 600:
            raise ValidationError("Extra time must be 1 to 600 minutes.")
        new = parse_iso(s["deadline"]) + timedelta(minutes=int(minutes))
        self.db.execute("UPDATE sessions SET deadline=? WHERE id=?", (new.isoformat(), sid))
        self.db.log_event(sid, "time_extended", f"+{minutes} min by={who}")

    def reset_session(self, sid: int, who: str) -> None:
        s = self.db.one("SELECT * FROM sessions WHERE id=?", (sid,))
        if not s:
            raise ValidationError("Attempt not found.")
        self.db.execute("UPDATE sessions SET archived=1, token=NULL WHERE id=?", (sid,))
        self.db.log_event(sid, "reset_by_admin", f"by={who} (candidate may retake; this attempt is kept)")

    def candidates(self) -> list[dict]:
        return self.db.all("""
            SELECT c.id, c.external_id, c.name, c.created_at, c.email, c.machine, c.registered_at, c.last_seen_at,
                   COUNT(s.id) AS attempts,
                   SUM(CASE WHEN s.status='completed' THEN 1 ELSE 0 END) AS completed
            FROM candidates c LEFT JOIN sessions s ON s.candidate_id=c.id AND s.archived=0
            GROUP BY c.id ORDER BY c.name COLLATE NOCASE""")

    def candidate_attempts(self, cid: int) -> dict:
        c = self.db.one("SELECT * FROM candidates WHERE id=?", (cid,))
        if not c:
            raise ValidationError("Candidate not found.")
        c["attempts"] = self.db.all("""SELECT s.id, e.title AS exam_title, s.status, s.end_reason, s.score, s.max_score,
                                       s.started_at, s.ended_at, s.archived FROM sessions s JOIN exams e ON e.id=s.exam_id
                                       WHERE s.candidate_id=? ORDER BY s.id DESC""", (cid,))
        return c

    def add_candidate(self, name: str, email: str) -> dict:
        """Add a person before they install the app, so tests can be assigned to them."""
        from .exams import clean_email, valid_email
        name, email = " ".join(str(name or "").split()), clean_email(email)
        if not 2 <= len(name) <= 80:
            raise ValidationError("Enter the person's full name.")
        if not valid_email(email):
            raise ValidationError("Enter a valid email address.")
        if self.db.scalar("SELECT 1 FROM candidates WHERE email=? COLLATE NOCASE OR external_id=? COLLATE NOCASE",
                          (email, email)):
            raise ValidationError("A person with this email already exists.")
        cid = self.db.execute("INSERT INTO candidates (external_id, name, email, created_at) VALUES (?,?,?,?)",
                              (email, name, email, now_iso()))
        return {"id": cid}

    def delete_candidate(self, cid: int) -> None:
        if self.db.scalar("SELECT COUNT(*) FROM sessions WHERE candidate_id=?", (cid,)):
            raise ValidationError("This person has taken a test, so they cannot be removed.")
        self.db.execute("DELETE FROM candidates WHERE id=?", (cid,))

    def rename_candidate(self, cid: int, name: str) -> None:
        name = " ".join(str(name or "").split())
        if not 2 <= len(name) <= 80:
            raise ValidationError("Enter a valid name.")
        self.db.execute("UPDATE candidates SET name=? WHERE id=?", (name, cid))
