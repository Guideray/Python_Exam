"""Offline test writing on the candidate's PC.

While a test is in progress the desktop app does not talk to the server for every keystroke, run or warning.
Everything is kept in a SQLite file on this PC (%LOCALAPPDATA%\\PyExam\\offline.db) and the code runs here:

* start      the server opens the attempt and sends the questions (visible examples only, never hidden tests
             or correct MCQ answers) -> begin()
* writing    autosaves, typing history, runs, sample checks, submissions and warnings -> local SQLite
* heartbeat  once a minute a tiny message (new warnings only) keeps the admin's live view current and brings
             back added time or an attempt the admin ended -> heartbeat()
* finish     one upload with everything; the server grades it against all tests -> upload(). If the server
             cannot be reached the attempt stays here and is sent again automatically (also after a restart).

The page calls call(token, path, body) with the same paths and answers as the server's /api/<path>.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import runner

from .service import CLIENT_EVENTS, FOCUS_DEBOUNCE_SECONDS, VIOLATION_TYPES  # the same rules as the server

SCHEMA = """
CREATE TABLE IF NOT EXISTS attempts (
    token       TEXT PRIMARY KEY,
    server_url  TEXT NOT NULL,
    state       TEXT NOT NULL,              -- the server's start answer (questions, exam, candidate, offline)
    deadline    TEXT NOT NULL,              -- UTC; moved by the heartbeat when the admin adds time
    status      TEXT NOT NULL DEFAULT 'in_progress',  -- in_progress | finished | uploaded | discarded
    reason      TEXT,
    result      TEXT,                       -- the server's result after the upload
    upload_error TEXT,
    created_at  TEXT NOT NULL,
    finished_at TEXT
);
CREATE TABLE IF NOT EXISTS answers (
    token     TEXT NOT NULL,
    qid       INTEGER NOT NULL,
    code      TEXT,
    choices   TEXT,                         -- MCQ: JSON list
    submitted TEXT NOT NULL DEFAULT '[]',   -- coding: JSON list of submitted versions (graded on upload)
    submit_count INTEGER NOT NULL DEFAULT 0,
    last_submitted_at TEXT,
    passed    INTEGER NOT NULL DEFAULT 0,   -- visible examples passed by the last submission
    total     INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT,
    PRIMARY KEY (token, qid)
);
CREATE TABLE IF NOT EXISTS snapshots (id INTEGER PRIMARY KEY, token TEXT NOT NULL, qid INTEGER, code TEXT, at TEXT);
CREATE TABLE IF NOT EXISTS runs (id INTEGER PRIMARY KEY, token TEXT NOT NULL, qid INTEGER, kind TEXT, code TEXT,
    stdin TEXT, stdout TEXT, stderr TEXT, exit_code INTEGER, timed_out INTEGER, passed INTEGER, total INTEGER,
    duration_ms INTEGER, at TEXT);
CREATE TABLE IF NOT EXISTS events (id INTEGER PRIMARY KEY, token TEXT NOT NULL, type TEXT, detail TEXT, at TEXT,
    sent INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS idx_snap ON snapshots(token);
CREATE INDEX IF NOT EXISTS idx_runs ON runs(token);
CREATE INDEX IF NOT EXISTS idx_events ON events(token, sent);
"""


def local_db_path() -> Path:
    """Outside the install folder, so updating or reinstalling PyExam never loses an unsent test."""
    override = os.environ.get("PYEXAM_OFFLINE_DB", "").strip()
    if override:
        return Path(override)
    base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    return base / "PyExam" / "offline.db"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(d: datetime | None = None) -> str:
    return (d or _now()).isoformat(timespec="seconds")


class OfflineError(Exception):
    def __init__(self, msg: str, status: int = 400):
        super().__init__(msg)
        self.status = status


class TransportError(Exception):
    """The server could not be reached, or answered with an error (status 0 = not reached)."""

    def __init__(self, msg: str, status: int = 0):
        super().__init__(msg)
        self.status = status


class OfflineStore:
    def __init__(self, path: Path, transport):
        """transport(server_url, api_path, data, token) -> dict, raising TransportError."""
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.transport = transport
        self._lock = threading.RLock()
        with self._con() as con:
            con.executescript(SCHEMA)

    # ------------------------------------------------------------ storage
    def _con(self):
        con = sqlite3.connect(self.path, timeout=30)
        con.row_factory = sqlite3.Row
        return _Tx(con)

    def _one(self, sql, params=()):
        with self._con() as con:
            r = con.execute(sql, params).fetchone()
            return dict(r) if r else None

    def _all(self, sql, params=()):
        with self._con() as con:
            return [dict(r) for r in con.execute(sql, params).fetchall()]

    def _exec(self, sql, params=()):
        with self._con() as con:
            con.execute(sql, params)

    def _attempt(self, token: str) -> dict:
        a = self._one("SELECT * FROM attempts WHERE token=?", (token or "",))
        if not a or a["status"] == "discarded":
            raise OfflineError("Your session ended. Please sign in again.", 401)
        a["state"] = json.loads(a["state"])
        return a

    # ------------------------------------------------------------- begin
    def begin(self, server_url: str, start: dict) -> dict:
        """Keep the test the server just opened (its /api/start answer) and write it here from now on."""
        token = start.get("token") or ""
        if not token or start.get("screen") != "exam" or not start.get("offline"):
            raise OfflineError("This test cannot be written offline.")
        with self._lock:
            if self._one("SELECT 1 FROM attempts WHERE token=?", (token,)):
                return {"ok": True, "resumed": True}  # opened again (e.g. after a restart): keep what is here
            sid = (start.get("offline") or {}).get("session_id")
            for old in self._all("SELECT token, state FROM attempts WHERE status='in_progress'"):
                if sid and (json.loads(old["state"]).get("offline") or {}).get("session_id") == sid:
                    # the same attempt, reopened on this PC (the server gives it a new token): keep its work
                    with self._con() as con:
                        for table in ("answers", "snapshots", "runs", "events", "attempts"):
                            con.execute(f"UPDATE {table} SET token=? WHERE token=?", (token, old["token"]))
                    return {"ok": True, "resumed": True}
            deadline = _now() + timedelta(seconds=int(start.get("remaining_seconds") or 0))
            keep = {k: start[k] for k in ("candidate", "exam", "questions", "offline") if k in start}
            with self._con() as con:
                con.execute("INSERT INTO attempts (token, server_url, state, deadline, created_at) VALUES (?,?,?,?,?)",
                            (token, server_url, json.dumps(keep), _iso(deadline), _iso()))
                for qid, a in (start.get("answers") or {}).items():  # continuing an attempt started earlier
                    con.execute("INSERT OR REPLACE INTO answers (token, qid, code, choices, submit_count, updated_at)"
                                " VALUES (?,?,?,?,?,?)",
                                (token, int(qid), a.get("code"), json.dumps(a["choices"]) if "choices" in a else None,
                                 int(a.get("submit_count") or 0), _iso()))
        return {"ok": True}

    def current(self) -> dict | None:
        """The attempt in progress on this PC, if any (to continue it after a restart, even without network)."""
        a = self._one("SELECT token, server_url FROM attempts WHERE status='in_progress' ORDER BY created_at DESC")
        return a

    # --------------------------------------------------------- dispatch
    def call(self, token: str, path: str, body: dict | None = None) -> dict:
        body = body or {}
        with self._lock:
            a = self._attempt(token)
            if a["status"] == "in_progress" and self.remaining(a) <= 0:
                self._finish(a, "timed_out")
                a = self._attempt(token)
            if path == "state":
                return self._state(a)
            if path == "finish":
                if a["status"] == "in_progress":
                    reason = body.get("reason") if body.get("reason") in ("submitted", "timed_out") else "submitted"
                    if reason == "timed_out" and self.remaining(a) > 5:
                        reason = "submitted"
                    self._finish(a, reason)
                    a = self._attempt(token)
                return self._state(a)
            if path == "event":
                return self._event(a, str(body.get("type") or ""), str(body.get("detail") or ""))
            if a["status"] != "in_progress":
                raise OfflineError("This exam is already finished.", 409)
            q = self._question(a, body.get("qid"))
            if path == "save_code":
                return self._save_code(token, q, body.get("code"))
            if path == "answer_mcq":
                return self._answer_mcq(token, q, body.get("choices"))
            if path == "run":
                return self._run(a, q, body.get("code"), body.get("stdin"))
            if path in ("run_samples", "submit"):
                return self._check(a, q, body.get("code"), "submit" if path == "submit" else "samples")
        raise OfflineError("Unknown action.", 404)

    # ------------------------------------------------------------ helpers
    @staticmethod
    def remaining(a: dict) -> int:
        return max(0, int((datetime.fromisoformat(a["deadline"]) - _now()).total_seconds()))

    @staticmethod
    def _question(a: dict, qid) -> dict:
        try:
            qid = int(qid)
        except (TypeError, ValueError):
            raise OfflineError("Unknown question.")
        for q in a["state"]["questions"]:
            if q["id"] == qid:
                return q
        raise OfflineError("Unknown question.")

    def _violations(self, token: str) -> int:
        return self._one(f"SELECT COUNT(*) AS n FROM events WHERE token=? AND type IN "
                         f"({','.join('?' * len(VIOLATION_TYPES))})", (token, *VIOLATION_TYPES))["n"]

    def _state(self, a: dict) -> dict:
        st = a["state"]
        if a["status"] == "uploaded" and a["result"]:
            return json.loads(a["result"])
        if a["status"] != "in_progress":
            return {"screen": "result", "candidate": st["candidate"], "exam": {"title": st["exam"]["title"]},
                    "pending_upload": True,
                    "result": {"show_score": False, "score": None, "max_score": None, "end_reason": a["reason"],
                               "questions": []}}
        rows = {r["qid"]: r for r in self._all("SELECT * FROM answers WHERE token=?", (a["token"],))}
        answers = {}
        for q in st["questions"]:
            r = rows.get(q["id"])
            if q["type"] == "code":
                answers[q["id"]] = {"code": r["code"] if r and r["code"] is not None else q.get("starter_code", ""),
                                    "score": None, "passed": r["passed"] if r else 0, "total": r["total"] if r else 0,
                                    "submit_count": r["submit_count"] if r else 0, "local": True}
            else:
                answers[q["id"]] = {"choices": json.loads(r["choices"]) if r and r["choices"] else []}
        return {"screen": "exam", "candidate": st["candidate"], "exam": st["exam"], "offline": True,
                "remaining_seconds": self.remaining(a), "violations": self._violations(a["token"]),
                "questions": st["questions"], "answers": answers}

    # ------------------------------------------------------------ answers
    def _save_code(self, token: str, q: dict, code) -> dict:
        if q["type"] != "code":
            raise OfflineError("Not a coding question.")
        code = str(code or "")[:100_000]
        row = self._one("SELECT code FROM answers WHERE token=? AND qid=?", (token, q["id"]))
        if row and row["code"] == code:
            return {"saved": False}
        ts = _iso()
        with self._con() as con:
            con.execute("INSERT INTO answers (token, qid, code, updated_at) VALUES (?,?,?,?) ON CONFLICT(token, qid)"
                        " DO UPDATE SET code=excluded.code, updated_at=excluded.updated_at", (token, q["id"], code, ts))
            con.execute("INSERT INTO snapshots (token, qid, code, at) VALUES (?,?,?,?)", (token, q["id"], code, ts))
        return {"saved": True, "saved_at": ts}

    def _answer_mcq(self, token: str, q: dict, choices) -> dict:
        if q["type"] != "mcq":
            raise OfflineError("Not a multiple-choice question.")
        try:
            chosen = sorted({int(c) for c in (choices or [])})
        except (TypeError, ValueError):
            raise OfflineError("Invalid answer.")
        if any(c < 0 or c >= len(q["options"]) for c in chosen):
            raise OfflineError("Invalid answer.")
        if len(chosen) > 1 and not q.get("multiple"):
            raise OfflineError("Only one answer is allowed for this question.")
        ts = _iso()
        with self._con() as con:
            con.execute("INSERT INTO answers (token, qid, choices, submit_count, updated_at) VALUES (?,?,?,1,?)"
                        " ON CONFLICT(token, qid) DO UPDATE SET choices=excluded.choices,"
                        " updated_at=excluded.updated_at, submit_count=answers.submit_count+1",
                        (token, q["id"], json.dumps(chosen), ts))
            con.execute("INSERT INTO events (token, type, detail, at) VALUES (?,?,?,?)",
                        (token, "mcq_answer", f"q={q['id']} choices={chosen}", ts))
        return {"saved": True, "choices": chosen}

    # ------------------------------------------------------------ running
    def _timeout(self, a: dict) -> float:
        return float(a["state"].get("offline", {}).get("run_timeout") or runner.DEFAULT_TIMEOUT)

    def _run(self, a: dict, q: dict, code, stdin) -> dict:
        code = str(code or "")
        if q["type"] == "code":
            self._save_code(a["token"], q, code)
        res = runner.run_code(code, str(stdin or ""), self._timeout(a))
        self._exec("INSERT INTO runs (token, qid, kind, code, stdin, stdout, stderr, exit_code, timed_out, duration_ms,"
                   " at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                   (a["token"], q["id"], "run", code, stdin, res["stdout"], res["stderr"], res["exit_code"],
                    int(res["timed_out"]), res["duration_ms"], _iso()))
        return res

    def _check(self, a: dict, q: dict, code, kind: str) -> dict:
        """Run samples / Submit answer, on this PC against the visible examples. A submission is kept as the
        candidate's answer; the server grades it against every test (hidden ones too) when the test is uploaded."""
        if q["type"] != "code":
            raise OfflineError("Not a coding question.")
        code = str(code or "")
        self._save_code(a["token"], q, code)
        tests = [{"input": s.get("input", ""), "expected": s.get("expected", ""), "hidden": False}
                 for s in q.get("samples") or []]
        g = runner.grade(code, tests, self._timeout(a))
        ts = _iso()
        with self._con() as con:
            con.execute("INSERT INTO runs (token, qid, kind, code, stderr, passed, total, duration_ms, at)"
                        " VALUES (?,?,?,?,?,?,?,?,?)",
                        (a["token"], q["id"], kind, code, g["stderr"], g["passed"], g["total"], g["duration_ms"], ts))
            if kind == "submit":
                row = con.execute("SELECT submitted FROM answers WHERE token=? AND qid=?", (a["token"], q["id"])).fetchone()
                versions = [v for v in json.loads(row["submitted"] if row else "[]") if v != code] + [code]
                con.execute("UPDATE answers SET submitted=?, submit_count=submit_count+1, last_submitted_at=?,"
                            " passed=?, total=? WHERE token=? AND qid=?",
                            (json.dumps(versions[-20:]), ts, g["passed"], g["total"], a["token"], q["id"]))
        out = {"passed": g["passed"], "total": g["total"], "results": g["results"], "stderr": g["stderr"], "local": True}
        if kind == "submit":
            n = self._one("SELECT submit_count FROM answers WHERE token=? AND qid=?", (a["token"], q["id"]))
            out.update(points=q["points"], submit_count=n["submit_count"] if n else 1, score=None, best_score=None)
        return out

    # -------------------------------------------------------------- events
    def _event(self, a: dict, type_: str, detail: str) -> dict:
        if type_ not in CLIENT_EVENTS:
            raise OfflineError("Unknown event.")
        token = a["token"]
        if a["status"] != "in_progress":
            return {"violations": 0}
        if type_ in VIOLATION_TYPES:  # one warning at most per 5 s; a second try is recorded, not counted
            since = _iso(_now() - timedelta(seconds=FOCUS_DEBOUNCE_SECONDS))
            if self._one(f"SELECT 1 FROM events WHERE token=? AND type IN ({','.join('?' * len(VIOLATION_TYPES))})"
                         " AND at > ?", (token, *VIOLATION_TYPES, since)):
                if type_ == "escape_attempt":
                    self._exec("INSERT INTO events (token, type, detail, at) VALUES (?,?,?,?)",
                               (token, "blocked_shortcut", detail[:500], _iso()))
                return {"violations": self._violations(token)}
        self._exec("INSERT INTO events (token, type, detail, at) VALUES (?,?,?,?)", (token, type_, detail[:500], _iso()))
        n = self._violations(token)
        limit = int(a["state"].get("offline", {}).get("max_violations") or 0)
        if limit and n >= limit:
            self._finish(a, "violations")
            return {"violations": n, "finished": True}
        return {"violations": n}

    # -------------------------------------------------------------- finish
    def _finish(self, a: dict, reason: str) -> None:
        self._exec("UPDATE attempts SET status='finished', reason=?, finished_at=? WHERE token=? AND status='in_progress'",
                   (reason, _iso(), a["token"]))
        threading.Thread(target=self.upload, args=(a["token"],), name="pyexam-upload", daemon=True).start()

    def bundle(self, token: str) -> dict:
        """Everything recorded for this attempt, in the shape the server's /api/upload takes."""
        a = self._one("SELECT * FROM attempts WHERE token=?", (token,))
        answers = {}
        for r in self._all("SELECT * FROM answers WHERE token=?", (token,)):
            answers[str(r["qid"])] = {"code": r["code"], "choices": json.loads(r["choices"]) if r["choices"] else None,
                                      "submitted": json.loads(r["submitted"] or "[]"), "submit_count": r["submit_count"],
                                      "last_submitted_at": r["last_submitted_at"], "updated_at": r["updated_at"]}
        return {
            "reason": a["reason"] or "submitted", "finished_at": a["finished_at"], "answers": answers,
            "snapshots": [{"qid": r["qid"], "code": r["code"], "at": r["at"]}
                          for r in self._all("SELECT qid, code, at FROM snapshots WHERE token=? ORDER BY id", (token,))],
            "runs": [{k: r[k] for k in ("qid", "kind", "code", "stdin", "stdout", "stderr", "exit_code", "timed_out",
                                        "passed", "total", "duration_ms", "at")}
                     for r in self._all("SELECT * FROM runs WHERE token=? ORDER BY id", (token,))],
            "events": [{"type": r["type"], "detail": r["detail"], "at": r["at"]}
                       for r in self._all("SELECT type, detail, at FROM events WHERE token=? ORDER BY id", (token,))],
        }

    def upload(self, token: str) -> bool:
        """Send a finished attempt. True when the server has it (or it no longer wants it)."""
        with self._lock:
            a = self._one("SELECT * FROM attempts WHERE token=?", (token,))
            if not a or a["status"] != "finished":
                return bool(a and a["status"] in ("uploaded", "discarded"))
            data = self.bundle(token)
            server = a["server_url"]
        try:
            result = self.transport(server, "upload", data, token)
        except TransportError as exc:
            if exc.status in (401, 410):  # the attempt was reset for a retake: nothing to send any more
                self._exec("UPDATE attempts SET status='discarded', upload_error=? WHERE token=?", (str(exc), token))
                return True
            self._exec("UPDATE attempts SET upload_error=? WHERE token=?", (str(exc)[:300], token))
            return False
        self._exec("UPDATE attempts SET status='uploaded', result=?, upload_error=NULL WHERE token=?",
                   (json.dumps(result), token))
        self._prune()
        return True

    def pending(self) -> list[str]:
        return [r["token"] for r in self._all("SELECT token FROM attempts WHERE status='finished' ORDER BY created_at")]

    def _prune(self) -> None:
        """Uploaded attempts: the server has everything, so keep only the last few here (as a safety copy)."""
        old = [r["token"] for r in self._all(
            "SELECT token FROM attempts WHERE status IN ('uploaded','discarded') ORDER BY created_at DESC")][5:]
        with self._con() as con:
            for t in old:
                for table in ("answers", "snapshots", "runs", "events", "attempts"):
                    con.execute(f"DELETE FROM {table} WHERE token=?", (t,))

    # ----------------------------------------------------------- heartbeat
    def heartbeat(self, token: str) -> dict | None:
        """The once-a-minute signal for the attempt in progress. Returns the server's answer, or None offline."""
        a = self._one("SELECT * FROM attempts WHERE token=?", (token,))
        if not a or a["status"] != "in_progress":
            return None
        events = self._all("SELECT id, type, detail, at FROM events WHERE token=? AND sent=0 AND type != 'mcq_answer'"
                           " ORDER BY id LIMIT 100", (token,))
        try:
            r = self.transport(a["server_url"], "heartbeat",
                               {"events": [{"type": e["type"], "detail": e["detail"], "at": e["at"]} for e in events],
                                "remaining_seconds": self.remaining(a), "violations": self._violations(token)}, token)
        except TransportError as exc:
            if exc.status in (401, 410):  # reset for a retake (or opened on another PC): this copy is closed
                self._exec("UPDATE attempts SET status='discarded' WHERE token=? AND status='in_progress'", (token,))
                return {"status": "reset"}
            return None
        with self._lock:
            if events:
                self._exec(f"UPDATE events SET sent=1 WHERE id IN ({','.join('?' * len(events))})",
                           tuple(e["id"] for e in events))
            if r.get("status") == "reset":  # the admin allowed a retake while this attempt was open
                self._exec("UPDATE attempts SET status='discarded' WHERE token=?", (token,))
            elif r.get("status") == "completed":  # the admin ended it: finish here too and send what was written
                self._finish(self._attempt(token), r.get("end_reason") or "admin")
            elif isinstance(r.get("remaining_seconds"), int):  # the server's clock (and added time) wins
                self._exec("UPDATE attempts SET deadline=? WHERE token=?",
                           (_iso(_now() + timedelta(seconds=r["remaining_seconds"])), token))
        return r


class _Tx:
    """sqlite3 connection as a context manager that commits and always closes."""

    def __init__(self, con):
        self.con = con

    def __enter__(self):
        return self.con

    def __exit__(self, exc_type, *_):
        try:
            if exc_type is None:
                self.con.commit()
            else:
                self.con.rollback()
        finally:
            self.con.close()
