"""SQLite storage for exams, questions, candidates, attempts and the full audit trail.

All exam content (questions, test cases, MCQs, answers, results) lives in the SQLite file
only. Uploads (Excel, JSON import) are parsed in memory and written here — never saved as
separate question files on disk.
"""

from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT
);

CREATE TABLE IF NOT EXISTS admins (
    id          INTEGER PRIMARY KEY,
    username    TEXT NOT NULL UNIQUE COLLATE NOCASE,
    pw_hash     TEXT NOT NULL,
    pw_salt     TEXT NOT NULL,
    must_change INTEGER NOT NULL DEFAULT 0,
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS admin_sessions (
    token      TEXT PRIMARY KEY,
    admin_id   INTEGER NOT NULL REFERENCES admins(id) ON DELETE CASCADE,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS exams (
    id                INTEGER PRIMARY KEY,
    title             TEXT NOT NULL,
    description       TEXT NOT NULL DEFAULT '',
    instructions      TEXT NOT NULL DEFAULT '[]',   -- JSON list of strings
    duration_minutes  INTEGER NOT NULL DEFAULT 60,
    run_timeout       REAL NOT NULL DEFAULT 5,
    show_score        INTEGER NOT NULL DEFAULT 1,
    block_paste       INTEGER NOT NULL DEFAULT 1,
    max_violations    INTEGER NOT NULL DEFAULT 0,
    shuffle_questions INTEGER NOT NULL DEFAULT 0,
    access_code       TEXT NOT NULL DEFAULT '',
    is_active         INTEGER NOT NULL DEFAULT 0,
    created_at        TEXT NOT NULL,
    updated_at        TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS questions (
    id                 INTEGER PRIMARY KEY,
    exam_id            INTEGER NOT NULL REFERENCES exams(id) ON DELETE CASCADE,
    position           INTEGER NOT NULL DEFAULT 0,
    type               TEXT NOT NULL CHECK (type IN ('code', 'mcq')),
    title              TEXT NOT NULL,
    body               TEXT NOT NULL DEFAULT '',     -- Markdown
    points             REAL NOT NULL DEFAULT 10,
    starter_code       TEXT NOT NULL DEFAULT '',
    reference_solution TEXT NOT NULL DEFAULT '',
    options            TEXT NOT NULL DEFAULT '[]',   -- MCQ: JSON list of option texts
    correct            TEXT NOT NULL DEFAULT '[]',   -- MCQ: JSON list of correct indexes
    multiple           INTEGER NOT NULL DEFAULT 0,   -- MCQ: more than one answer allowed
    negative_points    REAL NOT NULL DEFAULT 0,      -- MCQ: deducted for a wrong answer
    created_at         TEXT NOT NULL,
    updated_at         TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS test_cases (
    id          INTEGER PRIMARY KEY,
    question_id INTEGER NOT NULL REFERENCES questions(id) ON DELETE CASCADE,
    position    INTEGER NOT NULL DEFAULT 0,
    input       TEXT NOT NULL DEFAULT '',
    expected    TEXT NOT NULL DEFAULT '',
    hidden      INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS candidates (
    id          INTEGER PRIMARY KEY,
    external_id TEXT NOT NULL UNIQUE,              -- roll / employee / any ID
    name        TEXT NOT NULL,
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sessions (
    id             INTEGER PRIMARY KEY,
    candidate_id   INTEGER NOT NULL REFERENCES candidates(id),
    exam_id        INTEGER NOT NULL REFERENCES exams(id),
    token          TEXT UNIQUE,
    question_order TEXT NOT NULL DEFAULT '[]',
    started_at     TEXT NOT NULL,
    deadline       TEXT NOT NULL,
    ended_at       TEXT,
    status         TEXT NOT NULL DEFAULT 'in_progress',  -- in_progress | completed
    end_reason     TEXT,                                 -- submitted | timed_out | violations | admin
    score          REAL,
    max_score      REAL,
    machine        TEXT,
    ip             TEXT,
    last_seen_at   TEXT,
    archived       INTEGER NOT NULL DEFAULT 0            -- 1 = reset by admin (kept for history)
);

CREATE TABLE IF NOT EXISTS answers (
    session_id        INTEGER NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    question_id       INTEGER NOT NULL,
    code              TEXT NOT NULL DEFAULT '',
    choices           TEXT,                   -- MCQ: JSON list of chosen indexes
    updated_at        TEXT,
    best_code         TEXT,
    passed            INTEGER NOT NULL DEFAULT 0,
    total             INTEGER NOT NULL DEFAULT 0,
    score             REAL NOT NULL DEFAULT 0,
    submit_count      INTEGER NOT NULL DEFAULT 0,
    last_submitted_at TEXT,
    PRIMARY KEY (session_id, question_id)
);

CREATE TABLE IF NOT EXISTS code_snapshots (
    id          INTEGER PRIMARY KEY,
    session_id  INTEGER NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    question_id INTEGER NOT NULL,
    code        TEXT NOT NULL,
    saved_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS runs (
    id          INTEGER PRIMARY KEY,
    session_id  INTEGER NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    question_id INTEGER NOT NULL,
    kind        TEXT NOT NULL,          -- run | samples | submit | final | graded (offline submission)
    code        TEXT NOT NULL,
    stdin       TEXT,
    stdout      TEXT,
    stderr      TEXT,
    exit_code   INTEGER,
    timed_out   INTEGER,
    passed      INTEGER,
    total       INTEGER,
    duration_ms INTEGER,
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS events (
    id          INTEGER PRIMARY KEY,
    session_id  INTEGER REFERENCES sessions(id) ON DELETE CASCADE,
    type        TEXT NOT NULL,
    detail      TEXT,
    created_at  TEXT NOT NULL
);

-- Tests can be limited to chosen people (by email), also before they have installed the app.
CREATE TABLE IF NOT EXISTS exam_invites (
    exam_id INTEGER NOT NULL REFERENCES exams(id) ON DELETE CASCADE,
    email   TEXT NOT NULL COLLATE NOCASE,
    PRIMARY KEY (exam_id, email)
);

CREATE INDEX IF NOT EXISTS idx_q_exam ON questions(exam_id, position);
CREATE INDEX IF NOT EXISTS idx_tc_q ON test_cases(question_id, position);
CREATE INDEX IF NOT EXISTS idx_sess_exam ON sessions(exam_id, archived);
CREATE INDEX IF NOT EXISTS idx_events_session ON events(session_id);
CREATE INDEX IF NOT EXISTS idx_runs_session ON runs(session_id);
CREATE INDEX IF NOT EXISTS idx_snap_session ON code_snapshots(session_id, question_id);
"""


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def parse_iso(value: str) -> datetime:
    return datetime.fromisoformat(value)


class Database:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        with self.connect() as con:
            con.executescript(SCHEMA)
            self._migrate(con)

    # Columns added after the first release. Older databases get them on start; nothing is lost.
    NEW_COLUMNS = {
        "exams": [("audience", "TEXT NOT NULL DEFAULT 'everyone'"),  # everyone | invited
                  ("starts_at", "TEXT NOT NULL DEFAULT ''"),          # UTC ISO time, '' = any time
                  ("ends_at", "TEXT NOT NULL DEFAULT ''")],
        "candidates": [("email", "TEXT"), ("machine", "TEXT"), ("registered_at", "TEXT"), ("last_seen_at", "TEXT")],
        # offline = written in the desktop app and uploaded once at the end; uploaded_at = when that arrived
        "sessions": [("mode", "TEXT NOT NULL DEFAULT 'online'"), ("uploaded_at", "TEXT")],
    }

    def _migrate(self, con) -> None:
        for table, cols in self.NEW_COLUMNS.items():
            have = {r[1] for r in con.execute(f"PRAGMA table_info({table})")}
            for name, decl in cols:
                if name not in have:
                    try:
                        con.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")
                    except sqlite3.OperationalError as exc:  # another copy (admin/test app) added it just now
                        if "duplicate column" not in str(exc):
                            raise
        con.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_cand_email ON candidates(email COLLATE NOCASE) "
                    "WHERE email IS NOT NULL")

    @contextmanager
    def connect(self):
        """Short-lived connection, serialised: simple and safe for a lab-sized load."""
        with self._lock:
            con = sqlite3.connect(self.path, timeout=30)
            con.row_factory = sqlite3.Row
            con.execute("PRAGMA journal_mode=WAL")
            con.execute("PRAGMA foreign_keys=ON")
            try:
                yield con
                con.commit()
            except Exception:
                con.rollback()
                raise
            finally:
                con.close()

    def one(self, sql: str, params=()) -> dict | None:
        with self.connect() as con:
            row = con.execute(sql, params).fetchone()
            return dict(row) if row else None

    def all(self, sql: str, params=()) -> list[dict]:
        with self.connect() as con:
            return [dict(r) for r in con.execute(sql, params).fetchall()]

    def execute(self, sql: str, params=()) -> int:
        with self.connect() as con:
            return con.execute(sql, params).lastrowid

    def scalar(self, sql: str, params=()):
        with self.connect() as con:
            row = con.execute(sql, params).fetchone()
            return row[0] if row else None

    def log_event(self, session_id: int | None, type_: str, detail: str = "", at: str | None = None) -> None:
        self.execute(
            "INSERT INTO events (session_id, type, detail, created_at) VALUES (?,?,?,?)",
            (session_id, type_, (detail or "")[:2000], at or now_iso()),
        )

    # ---------------------------------------------------------- settings
    def get_setting(self, key: str, default: str | None = None) -> str | None:
        v = self.scalar("SELECT value FROM settings WHERE key=?", (key,))
        return default if v is None else v

    def set_setting(self, key: str, value: str) -> None:
        self.execute("INSERT INTO settings (key, value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                     (key, value))
