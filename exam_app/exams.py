"""Exam and question management used by the admin portal."""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone

from .config import SAMPLE_EXAM_PATH
from .db import Database, now_iso

EXAM_FIELDS = ("title", "description", "instructions", "duration_minutes", "run_timeout", "show_score",
               "block_paste", "max_violations", "shuffle_questions", "access_code", "is_active",
               "audience", "starts_at", "ends_at")
EMAIL_RE = re.compile(r"^[^@\s,;]+@[^@\s,;]+\.[^@\s,;]+$")


def clean_email(v) -> str:
    return str(v or "").strip().lower()[:120]


def valid_email(v: str) -> bool:
    return bool(EMAIL_RE.match(v or ""))


def parse_when(v) -> str:
    """A date/time from the admin page -> UTC ISO text ('' = no limit)."""
    v = str(v or "").strip()
    if not v:
        return ""
    try:
        dt = datetime.fromisoformat(v.replace("Z", "+00:00"))
    except ValueError:
        raise ValidationError("Enter a valid date and time.")
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat()


class ValidationError(ValueError):
    pass


def _bool(v) -> int:
    return 1 if v in (True, 1, "1", "true", "on", "yes") else 0


def clean_exam(data: dict) -> dict:
    title = str(data.get("title", "")).strip()
    if not title:
        raise ValidationError("Exam title is required.")
    instructions = data.get("instructions", [])
    if isinstance(instructions, str):
        instructions = [ln.strip() for ln in instructions.splitlines() if ln.strip()]
    try:
        duration = int(data.get("duration_minutes", 60))
        timeout = float(data.get("run_timeout", 5))
        max_v = int(data.get("max_violations", 0) or 0)
    except (TypeError, ValueError):
        raise ValidationError("Duration, time limit and warnings limit must be numbers.")
    if not 1 <= duration <= 1440:
        raise ValidationError("Duration must be between 1 and 1440 minutes.")
    if not 1 <= timeout <= 60:
        raise ValidationError("Run time limit must be between 1 and 60 seconds.")
    starts, ends = parse_when(data.get("starts_at")), parse_when(data.get("ends_at"))
    if starts and ends and ends <= starts:
        raise ValidationError("The closing time must be after the opening time.")
    audience = "invited" if data.get("audience") == "invited" else "everyone"
    return {
        "audience": audience,
        "starts_at": starts,
        "ends_at": ends,
        "title": title[:200],
        "description": str(data.get("description", ""))[:5000],
        "instructions": json.dumps([str(i)[:500] for i in instructions][:30]),
        "duration_minutes": duration,
        "run_timeout": timeout,
        "show_score": _bool(data.get("show_score", 1)),
        "block_paste": _bool(data.get("block_paste", 1)),
        "max_violations": max(0, max_v),
        "shuffle_questions": _bool(data.get("shuffle_questions", 0)),
        "access_code": str(data.get("access_code", "") or "").strip()[:50],
        "is_active": _bool(data.get("is_active", 0)),
    }


def clean_question(data: dict) -> dict:
    qtype = data.get("type")
    if qtype not in ("code", "mcq"):
        raise ValidationError("Question type must be 'code' or 'mcq'.")
    title = str(data.get("title", "")).strip()
    if not title:
        raise ValidationError("Question title is required.")
    try:
        points = float(data.get("points", 10))
        negative = float(data.get("negative_points", 0) or 0)
    except (TypeError, ValueError):
        raise ValidationError("Points must be numbers.")
    if points <= 0:
        raise ValidationError("Points must be greater than 0.")
    q = {
        "type": qtype, "title": title[:200], "body": str(data.get("body", ""))[:20000], "points": points,
        "starter_code": "", "reference_solution": "", "options": "[]", "correct": "[]",
        "multiple": 0, "negative_points": 0.0, "tests": [],
    }
    if qtype == "code":
        q["starter_code"] = str(data.get("starter_code", ""))[:20000]
        q["reference_solution"] = str(data.get("reference_solution", ""))[:50000]
        tests = []
        for t in data.get("tests", []) or []:
            inp, exp = str(t.get("input", "")), str(t.get("expected", ""))
            if not inp.strip() and not exp.strip():
                continue
            tests.append({"input": inp[:100000], "expected": exp[:100000], "hidden": _bool(t.get("hidden", 0))})
        if not tests:
            raise ValidationError("A coding question needs at least one test case.")
        q["tests"] = tests
    else:
        options = [str(o).strip()[:1000] for o in (data.get("options") or [])]
        if len(options) < 2 or any(not o for o in options):
            raise ValidationError("An MCQ needs at least 2 options and no empty options.")
        if len(options) > 8:
            raise ValidationError("An MCQ can have at most 8 options.")
        try:
            correct = sorted({int(i) for i in (data.get("correct") or [])})
        except (TypeError, ValueError):
            raise ValidationError("Correct answers must be option numbers.")
        if not correct or any(i < 0 or i >= len(options) for i in correct):
            raise ValidationError("Mark at least one correct option.")
        multiple = _bool(data.get("multiple", 0))
        if len(correct) > 1 and not multiple:
            raise ValidationError("Several options are marked correct: turn on 'more than one answer'.")
        q.update(options=json.dumps(options), correct=json.dumps(correct), multiple=multiple,
                 negative_points=max(0.0, negative))
    return q


class ExamStore:
    def __init__(self, db: Database):
        self.db = db

    # ------------------------------------------------------------- reads
    @staticmethod
    def _exam_out(row: dict) -> dict:
        row = dict(row)
        row["instructions"] = json.loads(row.get("instructions") or "[]")
        for k in ("show_score", "block_paste", "shuffle_questions", "is_active"):
            row[k] = bool(row[k])
        return row

    @staticmethod
    def question_out(row: dict, tests: list[dict] | None = None) -> dict:
        q = dict(row)
        q["options"] = json.loads(q.get("options") or "[]")
        q["correct"] = json.loads(q.get("correct") or "[]")
        q["multiple"] = bool(q["multiple"])
        if tests is not None:
            q["tests"] = [{"id": t["id"], "input": t["input"], "expected": t["expected"], "hidden": bool(t["hidden"])}
                          for t in tests]
        return q

    def list_exams(self) -> list[dict]:
        rows = self.db.all("""
            SELECT e.*,
              (SELECT COUNT(*) FROM questions q WHERE q.exam_id=e.id) AS question_count,
              (SELECT COALESCE(SUM(points),0) FROM questions q WHERE q.exam_id=e.id) AS total_points,
              (SELECT COUNT(*) FROM sessions s WHERE s.exam_id=e.id AND s.archived=0) AS attempts,
              (SELECT COUNT(*) FROM sessions s WHERE s.exam_id=e.id AND s.archived=0 AND s.status='in_progress') AS live,
              (SELECT COUNT(*) FROM exam_invites i WHERE i.exam_id=e.id) AS invite_count
            FROM exams e ORDER BY e.is_active DESC, e.updated_at DESC""")
        return [self._exam_out(r) for r in rows]

    def get_exam(self, exam_id: int, with_tests: bool = True) -> dict | None:
        row = self.db.one("SELECT * FROM exams WHERE id=?", (exam_id,))
        if not row:
            return None
        exam = self._exam_out(row)
        exam["questions"] = self.questions(exam_id, with_tests)
        exam["total_points"] = sum(q["points"] for q in exam["questions"])
        exam["attempts"] = self.db.scalar("SELECT COUNT(*) FROM sessions WHERE exam_id=? AND archived=0", (exam_id,))
        exam["invites"] = self.invites(exam_id)
        return exam

    def invites(self, exam_id: int) -> list[str]:
        return [r["email"] for r in self.db.all("SELECT email FROM exam_invites WHERE exam_id=? ORDER BY email",
                                                (exam_id,))]

    def set_invites(self, exam_id: int, emails) -> None:
        if isinstance(emails, str):
            emails = re.split(r"[\s,;]+", emails)
        clean = sorted({clean_email(e) for e in emails or [] if clean_email(e)})
        bad = [e for e in clean if not valid_email(e)]
        if bad:
            raise ValidationError("Not a valid email: " + ", ".join(bad[:3]))
        with self.db.connect() as con:
            con.execute("DELETE FROM exam_invites WHERE exam_id=?", (exam_id,))
            con.executemany("INSERT INTO exam_invites (exam_id, email) VALUES (?,?)", [(exam_id, e) for e in clean])

    def questions(self, exam_id: int, with_tests: bool = True) -> list[dict]:
        qs = self.db.all("SELECT * FROM questions WHERE exam_id=? ORDER BY position, id", (exam_id,))
        out = []
        for q in qs:
            tests = self.db.all("SELECT * FROM test_cases WHERE question_id=? ORDER BY position, id", (q["id"],)) \
                if with_tests else None
            out.append(self.question_out(q, tests))
        return out

    def get_question(self, qid: int) -> dict | None:
        q = self.db.one("SELECT * FROM questions WHERE id=?", (qid,))
        if not q:
            return None
        tests = self.db.all("SELECT * FROM test_cases WHERE question_id=? ORDER BY position, id", (qid,))
        return self.question_out(q, tests)

    # ------------------------------------------------------------ writes
    def create_exam(self, data: dict) -> int:
        e = clean_exam(data)
        ts = now_iso()
        cols = ", ".join(EXAM_FIELDS)
        exam_id = self.db.execute(
            f"INSERT INTO exams ({cols}, created_at, updated_at) VALUES ({', '.join('?' * len(EXAM_FIELDS))}, ?, ?)",
            (*[e[k] for k in EXAM_FIELDS], ts, ts))
        if "invites" in data:
            self.set_invites(exam_id, data["invites"])
        return exam_id

    def update_exam(self, exam_id: int, data: dict) -> None:
        e = clean_exam(data)
        if "invites" in data:
            self.set_invites(exam_id, data["invites"])  # checked first: a bad email changes nothing
        sets = ", ".join(f"{k}=?" for k in EXAM_FIELDS)
        self.db.execute(f"UPDATE exams SET {sets}, updated_at=? WHERE id=?",
                        (*[e[k] for k in EXAM_FIELDS], now_iso(), exam_id))

    def set_active(self, exam_id: int, active: bool) -> None:
        if active and not self.db.scalar("SELECT COUNT(*) FROM questions WHERE exam_id=?", (exam_id,)):
            raise ValidationError("Add at least one question before activating the exam.")
        self.db.execute("UPDATE exams SET is_active=?, updated_at=? WHERE id=?", (int(active), now_iso(), exam_id))

    def delete_exam(self, exam_id: int) -> None:
        if self.db.scalar("SELECT COUNT(*) FROM sessions WHERE exam_id=?", (exam_id,)):
            raise ValidationError("This exam has attempts, so it cannot be deleted. Deactivate it instead.")
        self.db.execute("DELETE FROM exams WHERE id=?", (exam_id,))

    def save_question(self, exam_id: int, data: dict, qid: int | None = None) -> int:
        q = clean_question(data)
        ts = now_iso()
        cols = ("type", "title", "body", "points", "starter_code", "reference_solution", "options", "correct",
                "multiple", "negative_points")
        with self.db.connect() as con:
            if qid is None:
                pos = con.execute("SELECT COALESCE(MAX(position), 0) + 1 FROM questions WHERE exam_id=?",
                                  (exam_id,)).fetchone()[0]
                qid = con.execute(
                    f"INSERT INTO questions (exam_id, position, {', '.join(cols)}, created_at, updated_at)"
                    f" VALUES (?, ?, {', '.join('?' * len(cols))}, ?, ?)",
                    (exam_id, pos, *[q[c] for c in cols], ts, ts)).lastrowid
            else:
                con.execute(f"UPDATE questions SET {', '.join(f'{c}=?' for c in cols)}, updated_at=? "
                            "WHERE id=? AND exam_id=?", (*[q[c] for c in cols], ts, qid, exam_id))
            con.execute("DELETE FROM test_cases WHERE question_id=?", (qid,))
            for i, t in enumerate(q["tests"]):
                con.execute("INSERT INTO test_cases (question_id, position, input, expected, hidden) VALUES (?,?,?,?,?)",
                            (qid, i, t["input"], t["expected"], t["hidden"]))
            con.execute("UPDATE exams SET updated_at=? WHERE id=?", (ts, exam_id))
        return qid

    def delete_question(self, exam_id: int, qid: int) -> None:
        self.db.execute("DELETE FROM questions WHERE id=? AND exam_id=?", (qid, exam_id))

    def reorder(self, exam_id: int, ids: list[int]) -> None:
        with self.db.connect() as con:
            for pos, qid in enumerate(ids):
                con.execute("UPDATE questions SET position=? WHERE id=? AND exam_id=?", (pos, int(qid), exam_id))

    # ----------------------------------------------------- import/export
    def export_exam(self, exam_id: int) -> dict:
        e = self.get_exam(exam_id)
        if not e:
            raise ValidationError("Exam not found.")
        out = {k: e[k] for k in EXAM_FIELDS if k != "is_active"}
        out["invites"] = e["invites"]
        out["questions"] = []
        for q in e["questions"]:
            item = {"type": q["type"], "title": q["title"], "body": q["body"], "points": q["points"]}
            if q["type"] == "code":
                item.update(starter_code=q["starter_code"], reference_solution=q["reference_solution"],
                            tests=[{"input": t["input"], "expected": t["expected"], "hidden": t["hidden"]} for t in q["tests"]])
            else:
                item.update(options=q["options"], correct=q["correct"], multiple=q["multiple"],
                            negative_points=q["negative_points"])
            out["questions"].append(item)
        return out

    def import_exam(self, data: dict, title_suffix: str = "") -> int:
        if not isinstance(data, dict):
            raise ValidationError("The file is not a PyExam exam.")
        data = dict(data)
        data["title"] = str(data.get("title", "Imported exam")) + title_suffix
        data["is_active"] = 0
        questions = data.get("questions") or []
        for i, q in enumerate(questions):  # validate everything before writing anything
            try:
                clean_question(q)
            except ValidationError as exc:
                raise ValidationError(f"Question {i + 1}: {exc}")
        exam_id = self.create_exam(data)
        for q in questions:
            self.save_question(exam_id, q)
        return exam_id

    def duplicate(self, exam_id: int) -> int:
        return self.import_exam(self.export_exam(exam_id), " (copy)")

    def seed_sample(self) -> None:
        if self.db.scalar("SELECT COUNT(*) FROM exams"):
            return
        data = json.loads(SAMPLE_EXAM_PATH.read_text(encoding="utf-8"))
        exam_id = self.import_exam(data)
        self.set_active(exam_id, True)
