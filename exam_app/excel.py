"""Excel template, question import, and Excel export of tests and results.

Imports read from bytes in memory; persistence is the caller's job (ExamStore → SQLite).
Exports build bytes in memory for download only — no exam data is written to disk by this module.
"""

from __future__ import annotations

import io
import re
from datetime import date, datetime

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.datavalidation import DataValidation

from . import runner
from .exams import ValidationError, clean_question

CODING_SHEET = "Coding questions"
MCQ_SHEET = "MCQ questions"
SETTINGS_SHEET = "Test settings"
HELP_SHEET = "How to use"
TEMPLATE_TESTS = 6
LETTERS = "ABCDEFGH"

HEAD_FILL = PatternFill("solid", fgColor="0E639C")
HEAD_FONT = Font(bold=True, color="FFFFFF")
REQ_FILL = PatternFill("solid", fgColor="094771")
EXAMPLE_FONT = Font(color="555555", italic=True)
THIN = Side(style="thin", color="BBBBBB")
WRAP = Alignment(wrap_text=True, vertical="top")
CODE_FONT = Font(name="Consolas", size=10)


# --------------------------------------------------------------- helpers
def _txt(v) -> str:
    if v is None:
        return ""
    if isinstance(v, bool):
        return "Yes" if v else "No"
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    if isinstance(v, (datetime, date)):
        return v.isoformat()
    return str(v).replace("\r\n", "\n").replace("\r", "\n")


def _yes(v) -> bool:
    return _txt(v).strip().lower() in ("yes", "y", "true", "1", "hidden", "x", "✓")


def _num(v, default: float) -> float:
    t = _txt(v).strip()
    if not t:
        return default
    try:
        return float(t)
    except ValueError:
        raise ValidationError(f"'{t}' is not a number")


def _style_header(ws, headers: list[str], required: set[int], widths: dict[int, int]) -> None:
    for i, h in enumerate(headers, start=1):
        c = ws.cell(row=1, column=i, value=h)
        c.fill = REQ_FILL if i in required else HEAD_FILL
        c.font = HEAD_FONT
        c.alignment = Alignment(wrap_text=True, vertical="center")
        c.border = Border(bottom=THIN)
        ws.column_dimensions[get_column_letter(i)].width = widths.get(i, 18)
    ws.row_dimensions[1].height = 34
    ws.freeze_panes = "B2"


def _to_bytes(wb: Workbook) -> bytes:
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def coding_headers(n_tests: int) -> list[str]:
    h = ["Title *", "Question text *", "Points", "Starter code", "Reference solution"]
    for i in range(1, n_tests + 1):
        h += [f"Test {i} input", f"Test {i} output", f"Test {i} hidden"]
    return h


MCQ_HEADERS = ["Title *", "Question text *", "Points"] + [f"Option {L}" + (" *" if L in "AB" else "") for L in "ABCDEF"] + \
              ["Correct answer *", "Minus marks if wrong"]


def _coding_sheet(wb: Workbook, n_tests: int):
    ws = wb.create_sheet(CODING_SHEET)
    widths = {1: 26, 2: 50, 3: 8, 4: 34, 5: 40}
    for i in range(n_tests):
        widths.update({6 + i * 3: 16, 7 + i * 3: 16, 8 + i * 3: 9})
    _style_header(ws, coding_headers(n_tests), {1, 2}, widths)
    dv = DataValidation(type="list", formula1='"Yes,No"', allow_blank=True)
    ws.add_data_validation(dv)
    for i in range(n_tests):
        col = get_column_letter(8 + i * 3)
        dv.add(f"{col}2:{col}500")
    return ws


def _mcq_sheet(wb: Workbook):
    ws = wb.create_sheet(MCQ_SHEET)
    _style_header(ws, MCQ_HEADERS, {1, 2, 4, 5, 10}, {1: 26, 2: 50, 3: 8, 4: 20, 5: 20, 6: 20, 7: 20, 8: 20, 9: 20, 10: 16, 11: 12})
    return ws


def _settings_sheet(wb: Workbook, s: dict):
    ws = wb.create_sheet(SETTINGS_SHEET)
    ws.column_dimensions["A"].width = 28
    ws.column_dimensions["B"].width = 80
    rows = [
        ("Test title", s.get("title", "")),
        ("Description", s.get("description", "")),
        ("Duration (minutes)", s.get("duration_minutes", 60)),
        ("Access code", s.get("access_code", "")),
        ("Instructions (one per line)", "\n".join(s.get("instructions", []))),
    ]
    for r, (k, v) in enumerate(rows, start=1):
        ws.cell(row=r, column=1, value=k).font = Font(bold=True)
        c = ws.cell(row=r, column=2, value=v)
        c.alignment = WRAP
    ws.row_dimensions[5].height = 120
    return ws


def _write_row(ws, row: int, values: list, code_cols: set[int] = frozenset(), example: bool = False):
    for i, v in enumerate(values, start=1):
        c = ws.cell(row=row, column=i, value=v)
        c.alignment = WRAP
        if i in code_cols:
            c.font = CODE_FONT
        elif example:
            c.font = EXAMPLE_FONT


# -------------------------------------------------------------- template
def template_bytes() -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.title = HELP_SHEET
    ws.column_dimensions["A"].width = 110
    lines = [
        ("PyExam: question template", Font(bold=True, size=14)),
        ("", None),
        ("1. Fill in the 'Coding questions' and/or 'MCQ questions' sheets. One question per row. Columns marked * are required.", None),
        ("2. Delete the example rows (or overwrite them) before importing.", None),
        ("3. In the admin portal open a test and choose 'Import from Excel', or choose 'New test from Excel' on the Tests page.", None),
        ("4. In the test, multiple-choice questions come first, then coding questions (each in the order of its sheet).", None),
        ("", None),
        ("CODING QUESTIONS", Font(bold=True)),
        ("• Question text: what the candidate must do. Put **two stars** around words for bold and `backticks` around code.", None),
        ("• Starter code: what appears in the editor at the start (optional).", None),
        ("• Reference solution: your correct program. It is never shown to candidates.", None),
        ("• Tests: the input the program receives and the output it must print. Use Alt+Enter for a new line inside a cell.", None),
        ("• Leave a test's output empty and PyExam fills it in by running your reference solution.", None),
        ("• Hidden = Yes keeps that test secret: it is only used when the candidate submits.", None),
        (f"• The sheet has room for {TEMPLATE_TESTS} tests. Need more? Add columns named 'Test 7 input', 'Test 7 output', 'Test 7 hidden', and so on.", None),
        ("", None),
        ("MCQ QUESTIONS", Font(bold=True)),
        ("• Give at least options A and B (up to F).", None),
        ("• Correct answer: the letter of the right option, e.g. B. If several are right, list them: A, C.", None),
        ("• Minus marks if wrong: points taken away for a wrong answer (optional). No answer always scores 0.", None),
        ("", None),
        ("TEST SETTINGS (optional)", Font(bold=True)),
        ("• Used only when you create a new test from this file: title, duration, access code and instructions.", None),
    ]
    for r, (text, font) in enumerate(lines, start=1):
        c = ws.cell(row=r, column=1, value=text)
        c.alignment = Alignment(wrap_text=True)
        if font:
            c.font = font

    cs = _coding_sheet(wb, TEMPLATE_TESTS)
    _write_row(cs, 2, ["Sum of two numbers", "Read two integers, each on its own line, and print their sum.", 10,
                       "a = int(input())\nb = int(input())\n", "a = int(input())\nb = int(input())\nprint(a + b)\n",
                       "3\n5", "8", "No", "-10\n4", "-6", "No", "100\n200", "", "Yes"], {4, 5}, example=True)
    _write_row(cs, 3, ["Reverse a word", "Read one word and print it backwards.", 10, "word = input()\n",
                       "print(input()[::-1])\n", "hello", "", "No", "python", "", "Yes", "a", "", "Yes"], {4, 5}, example=True)
    ms = _mcq_sheet(wb)
    _write_row(ms, 2, ["List slicing", "What does `[10, 20, 30, 40][1:3]` give?", 2, "[10, 20]", "[20, 30]",
                       "[20, 30, 40]", "[10, 20, 30]", "", "", "B", 0], example=True)
    _write_row(ms, 3, ["Mutable types", "Which of these types are **mutable**?", 2, "list", "tuple", "dict", "str", "", "",
                       "A, C", 0.5], example=True)
    _settings_sheet(wb, {"title": "My Python test", "description": "Coding problems and multiple-choice questions.",
                         "duration_minutes": 45, "instructions": []})
    wb.active = 0
    return _to_bytes(wb)


# ---------------------------------------------------------------- import
def _header_map(ws) -> dict[str, int]:
    out = {}
    for c in ws[1]:
        name = re.sub(r"[*\s]+", " ", _txt(c.value)).strip().lower()
        if name:
            out[name] = c.column - 1
    return out


def _find(hmap: dict[str, int], *starts: str):
    for name, idx in hmap.items():
        if any(name.startswith(s) for s in starts):
            return idx
    return None


def parse_workbook(data: bytes) -> dict:
    """Read questions (and optional settings) from an uploaded workbook. Never raises for bad rows."""
    try:
        wb = load_workbook(io.BytesIO(data), data_only=True, read_only=False)
    except Exception:
        raise ValidationError("This file could not be read. Please upload an Excel file (.xlsx) based on the template.")
    questions, errors = [], []
    sheets = {ws.title.strip().lower(): ws for ws in wb.worksheets}
    coding = sheets.get(CODING_SHEET.lower())
    mcq = sheets.get(MCQ_SHEET.lower())
    if coding is None and mcq is None:
        raise ValidationError(f"The file has no '{CODING_SHEET}' or '{MCQ_SHEET}' sheet. Please use the template.")

    if coding is not None:
        h = _header_map(coding)
        c_title, c_text = _find(h, "title"), _find(h, "question text", "question")
        c_pts, c_start, c_ref = _find(h, "points", "marks"), _find(h, "starter"), _find(h, "reference", "solution")
        tests_cols: dict[int, dict] = {}
        for name, idx in h.items():
            m = re.match(r"test\s*(\d+)\s*(input|output|expected|hidden)", name)
            if m:
                kind = {"expected": "output"}.get(m.group(2), m.group(2))
                tests_cols.setdefault(int(m.group(1)), {})[kind] = idx
        if c_title is None or c_text is None:
            errors.append(f"{CODING_SHEET}: the 'Title' and 'Question text' columns are missing.")
        else:
            for r_idx, row in enumerate(coding.iter_rows(min_row=2, values_only=True), start=2):
                get = lambda i: _txt(row[i]) if i is not None and i < len(row) else ""  # noqa: E731
                title, text = get(c_title).strip(), get(c_text)
                if not title and not text and not any(_txt(v).strip() for v in row):
                    continue
                where = f"{CODING_SHEET}, row {r_idx}" + (f" ({title})" if title else "")
                try:
                    tests = []
                    for n in sorted(tests_cols):
                        cols = tests_cols[n]
                        inp, out = get(cols.get("input")), get(cols.get("output"))
                        if not inp.strip() and not out.strip():
                            continue
                        tests.append({"input": inp, "expected": out, "hidden": _yes(get(cols.get("hidden"))), "_n": n})
                    questions.append({
                        "type": "code", "title": title, "body": text, "points": _num(get(c_pts), 10),
                        "starter_code": get(c_start), "reference_solution": get(c_ref), "tests": tests,
                        "_where": where,
                    })
                except ValidationError as exc:
                    errors.append(f"{where}: {exc}")

    if mcq is not None:
        h = _header_map(mcq)
        c_title, c_text = _find(h, "title"), _find(h, "question text", "question")
        c_pts, c_ok, c_neg = _find(h, "points", "marks"), _find(h, "correct"), _find(h, "minus", "negative")
        opt_cols = sorted((name[-1].upper(), idx) for name, idx in h.items() if re.fullmatch(r"option [a-h]", name))
        if c_title is None or c_text is None or c_ok is None or not opt_cols:
            errors.append(f"{MCQ_SHEET}: the 'Title', 'Question text', 'Option A…' and 'Correct answer' columns are needed.")
        else:
            for r_idx, row in enumerate(mcq.iter_rows(min_row=2, values_only=True), start=2):
                get = lambda i: _txt(row[i]) if i is not None and i < len(row) else ""  # noqa: E731
                title, text = get(c_title).strip(), get(c_text)
                if not title and not text and not any(_txt(v).strip() for v in row):
                    continue
                where = f"{MCQ_SHEET}, row {r_idx}" + (f" ({title})" if title else "")
                try:
                    letters, options = [], []
                    for letter, idx in opt_cols:
                        val = get(idx).strip()
                        if val:
                            letters.append(letter)
                            options.append(val)
                    raw = get(c_ok).upper()
                    picked = re.findall(r"\b([A-H])\b", raw.replace(",", " ").replace(";", " ").replace("&", " "))
                    if not picked:
                        raise ValidationError("write the correct option letter(s) in 'Correct answer', e.g. B or A, C")
                    missing = [p for p in picked if p not in letters]
                    if missing:
                        raise ValidationError(f"correct answer {', '.join(missing)} has no option text")
                    correct = sorted({letters.index(p) for p in picked})
                    questions.append({
                        "type": "mcq", "title": title, "body": text, "points": _num(get(c_pts), 1),
                        "options": options, "correct": correct, "multiple": len(correct) > 1,
                        "negative_points": _num(get(c_neg), 0), "_where": where,
                    })
                except ValidationError as exc:
                    errors.append(f"{where}: {exc}")

    settings = {}
    ss = sheets.get(SETTINGS_SHEET.lower())
    if ss is not None:
        for row in ss.iter_rows(min_row=1, max_col=2, values_only=True):
            key, val = _txt(row[0]).strip().lower(), _txt(row[1] if len(row) > 1 else "")
            if key.startswith("test title"):
                settings["title"] = val.strip()
            elif key.startswith("description"):
                settings["description"] = val.strip()
            elif key.startswith("duration"):
                try:
                    settings["duration_minutes"] = int(float(val))
                except ValueError:
                    pass
            elif key.startswith("access code"):
                settings["access_code"] = val.strip()
            elif key.startswith("instructions"):
                settings["instructions"] = [ln.strip() for ln in val.splitlines() if ln.strip()]
    # multiple-choice questions first, then coding (each in sheet order)
    questions.sort(key=lambda q: 0 if q["type"] == "mcq" else 1)
    return {"questions": questions, "errors": errors, "settings": settings}


def finalize(parsed: dict, timeout: float = 5.0) -> dict:
    """Fill missing outputs from the reference solution, then validate every question."""
    ok, errors = [], list(parsed["errors"])
    for q in parsed["questions"]:
        where = q.pop("_where", "")
        try:
            if q["type"] == "code":
                blanks = [t for t in q["tests"] if not t["expected"].strip()]
                if blanks:
                    if not q["reference_solution"].strip():
                        raise ValidationError(
                            f"test {blanks[0]['_n']} has no output and there is no reference solution to work it out")
                    for t in blanks:
                        r = runner.run_code(q["reference_solution"], t["input"], timeout)
                        if r["timed_out"] or r["exit_code"] != 0:
                            last = (r["stderr"].strip().splitlines() or ["it took too long"])[-1]
                            raise ValidationError(f"the reference solution failed on test {t['_n']}: {last}")
                        t["expected"] = r["stdout"].rstrip()
                        t["filled"] = True
                given = [t for t in q["tests"] if not t.get("filled")]
                if given and q["reference_solution"].strip():
                    g = runner.grade(q["reference_solution"], given, timeout, reveal_hidden=True)
                    bad = [given[r["index"] - 1]["_n"] for r in g["results"] if not r["passed"]]
                    if bad:
                        raise ValidationError(f"the reference solution does not pass test(s) {', '.join(map(str, bad))}; "
                                              "check the outputs")
            clean_question(q)
            ok.append(q)
        except ValidationError as exc:
            errors.append(f"{where}: {exc}")
    return {"questions": ok, "errors": errors, "settings": parsed.get("settings", {})}


def summary(q: dict) -> dict:
    if q["type"] == "code":
        return {"type": "code", "title": q["title"], "points": q["points"], "tests": len(q["tests"]),
                "hidden": sum(1 for t in q["tests"] if t["hidden"]),
                "filled": sum(1 for t in q["tests"] if t.get("filled")),
                "has_reference": bool(q["reference_solution"].strip())}
    return {"type": "mcq", "title": q["title"], "points": q["points"], "options": len(q["options"]),
            "correct": ", ".join(LETTERS[i] for i in q["correct"]), "negative_points": q["negative_points"]}


def strip_private(q: dict) -> dict:
    q = dict(q)
    if q["type"] == "code":
        q["tests"] = [{"input": t["input"], "expected": t["expected"], "hidden": t["hidden"]} for t in q["tests"]]
    return q


# ---------------------------------------------------------------- export
def exam_bytes(exam: dict) -> bytes:
    wb = Workbook()
    wb.remove(wb.active)
    codes = [q for q in exam["questions"] if q["type"] == "code"]
    n_tests = max([TEMPLATE_TESTS] + [len(q["tests"]) for q in codes])
    cs = _coding_sheet(wb, n_tests)
    for r, q in enumerate(codes, start=2):
        vals = [q["title"], q["body"], q["points"], q["starter_code"], q["reference_solution"]]
        for t in q["tests"]:
            vals += [t["input"], t["expected"], "Yes" if t["hidden"] else "No"]
        _write_row(cs, r, vals, {4, 5})
    ms = _mcq_sheet(wb)
    for r, q in enumerate([q for q in exam["questions"] if q["type"] == "mcq"], start=2):
        opts = (q["options"] + [""] * 6)[:6]
        _write_row(ms, r, [q["title"], q["body"], q["points"], *opts,
                           ", ".join(LETTERS[i] for i in q["correct"]), q["negative_points"]])
    _settings_sheet(wb, exam)
    return _to_bytes(wb)


def results_bytes(exam: dict, rows: list[dict], per_q: dict) -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.title = "Results"
    qs = exam["questions"]
    headers = ["ID", "Name", "Status", "How it ended", "Score", "Out of", "Percent", "Warnings", "Runs",
               "Started", "Ended", "Computer"] + [f"Q{i + 1}. {q['title']} ({q['points']:g})" for i, q in enumerate(qs)]
    _style_header(ws, headers, set(), {1: 14, 2: 24, 3: 13, 4: 16, 10: 20, 11: 20, 12: 18})
    ended = {"submitted": "Submitted", "timed_out": "Time ran out", "violations": "Too many warnings", "admin": "Ended by admin"}

    def local(iso):
        if not iso:
            return ""
        return datetime.fromisoformat(iso).astimezone().strftime("%Y-%m-%d %H:%M:%S")

    for r, row in enumerate(rows, start=2):
        vals = [row["external_id"], row["name"], "Completed" if row["status"] == "completed" else "In progress",
                ended.get(row["end_reason"] or "", ""), row["score"], row["max_score"],
                (row["percent"] or 0) / 100 if row["percent"] is not None else None, row["warnings"], row["runs"],
                local(row["started_at"]), local(row["ended_at"]), row["machine"] or ""]
        vals += [per_q.get((row["id"], q["id"]), 0) for q in qs]
        for i, v in enumerate(vals, start=1):
            c = ws.cell(row=r, column=i, value=v)
            if i == 7 and v is not None:
                c.number_format = "0.0%"
    ws.auto_filter.ref = f"A1:{get_column_letter(len(headers))}{max(1, len(rows) + 1)}"
    return _to_bytes(wb)
