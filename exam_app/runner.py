"""Runs student code in a separate, guarded Python process and grades it."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from .config import is_frozen

DEFAULT_TIMEOUT = 5.0
MAX_OUTPUT = 64_000
CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0
SANDBOX = Path(__file__).with_name("sandbox.py")

# Never run more student programs at once than the machine can take.
_slots = threading.BoundedSemaphore(max(2, (os.cpu_count() or 2)))


def _command(script: Path) -> list[str]:
    if is_frozen():
        return [sys.executable, "--exec-student", str(script)]
    return [sys.executable, "-I", "-X", "utf8", "-B", str(script.parent / "sandbox.py"), str(script)]


def _clip(text: str) -> str:
    if len(text) > MAX_OUTPUT:
        return text[:MAX_OUTPUT] + "\n... [output truncated]"
    return text


def _drain(stream, sink: list, limit: int):
    """Read everything (so the child never blocks) but keep only `limit` bytes."""
    kept, truncated = 0, False
    while True:
        chunk = stream.read(8192)
        if not chunk:
            break
        take = chunk[: max(0, limit - kept)]
        if take:
            sink.append(take)
            kept += len(take)
        if len(take) < len(chunk):
            truncated = True
    if truncated:
        sink.append(b"\n... [output truncated]")


def run_code(code: str, stdin: str = "", timeout: float = DEFAULT_TIMEOUT) -> dict:
    """Execute `code` with `stdin`. Never raises for student errors."""
    with _slots, tempfile.TemporaryDirectory(prefix="pyexam_") as tmp:
        tmp_p = Path(tmp)
        script = tmp_p / "main.py"
        script.write_text(code, encoding="utf-8")
        if not is_frozen():
            shutil.copyfile(SANDBOX, tmp_p / "sandbox.py")
        env = {
            "PYTHONIOENCODING": "utf-8",
            "PYTHONUTF8": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
            "SYSTEMROOT": os.environ.get("SYSTEMROOT", ""),
            "TEMP": tmp,
            "TMP": tmp,
        }
        start = time.perf_counter()
        proc = subprocess.Popen(
            _command(script), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            cwd=tmp, env=env, creationflags=CREATE_NO_WINDOW,
        )
        out_chunks: list[bytes] = []
        err_chunks: list[bytes] = []
        readers = [
            threading.Thread(target=_drain, args=(proc.stdout, out_chunks, MAX_OUTPUT), daemon=True),
            threading.Thread(target=_drain, args=(proc.stderr, err_chunks, MAX_OUTPUT), daemon=True),
        ]
        for r in readers:
            r.start()
        try:
            proc.stdin.write((stdin or "").replace("\r\n", "\n").encode("utf-8"))
            proc.stdin.close()
        except OSError:
            pass
        timed_out = False
        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            proc.kill()
            proc.wait()
        for r in readers:
            r.join(timeout=2)
        duration_ms = int((time.perf_counter() - start) * 1000)

    out = b"".join(out_chunks).decode("utf-8", "replace").replace("\r\n", "\n")
    err = b"".join(err_chunks).decode("utf-8", "replace").replace("\r\n", "\n")
    if timed_out:
        hint = (" Your program is waiting for input() that was not given, or it has an infinite loop."
                if "input(" in code else " Check for an infinite loop.")
        err = (err + "\n" if err else "") + f"Time limit exceeded ({timeout:g}s).{hint}"
    return {
        "stdout": _clip(out),
        "stderr": _clip(err),
        "exit_code": None if timed_out else proc.returncode,
        "timed_out": timed_out,
        "duration_ms": duration_ms,
    }


def normalize(text: str) -> str:
    """Compare outputs ignoring trailing spaces and trailing blank lines."""
    lines = (text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    lines = [ln.rstrip() for ln in lines]
    while lines and lines[-1] == "":
        lines.pop()
    return "\n".join(lines)


def grade(code: str, tests: list[dict], timeout: float = DEFAULT_TIMEOUT, reveal_hidden: bool = False) -> dict:
    """Run every test; return pass counts and per-test details (hidden data stays hidden)."""
    if not tests:
        return {"passed": 0, "total": 0, "results": [], "stderr": "", "duration_ms": 0}

    def one(idx_test):
        idx, test = idx_test
        res = run_code(code, test.get("input", ""), timeout)
        ok = (not res["timed_out"]) and res["exit_code"] == 0 and normalize(res["stdout"]) == normalize(test["expected"])
        hidden = bool(test.get("hidden"))
        item = {"index": idx + 1, "hidden": hidden, "passed": ok, "timed_out": res["timed_out"],
                "duration_ms": res["duration_ms"]}
        if not hidden or reveal_hidden:
            item.update(input=test.get("input", ""), expected=test["expected"], actual=res["stdout"], stderr=res["stderr"])
        elif res["stderr"].strip():
            item["error"] = res["stderr"].strip().splitlines()[-1][:200]
        return item, res

    with ThreadPoolExecutor(max_workers=min(4, len(tests))) as pool:
        pairs = list(pool.map(one, enumerate(tests)))
    results = [p[0] for p in pairs]
    first_err = next((p[1]["stderr"] for p in pairs if p[1]["stderr"] and (reveal_hidden or not p[0]["hidden"])), "")
    return {
        "passed": sum(1 for r in results if r["passed"]),
        "total": len(tests),
        "results": results,
        "stderr": _clip(first_err),
        "duration_ms": sum(r["duration_ms"] for r in results),
    }
