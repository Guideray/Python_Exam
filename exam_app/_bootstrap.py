"""Make sure PyExam runs with an interpreter that has its dependencies.

If someone starts it with a Python that lacks (or has broken) packages, re-launch
it with the project's own .venv instead of failing silently.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path


def _deps_ok() -> bool:
    try:
        import fastapi  # noqa: F401
        import uvicorn  # noqa: F401
        import webview  # noqa: F401
        import openpyxl  # noqa: F401
        from anyio.abc import ObjectReceiveStream  # noqa: F401  (detects a broken anyio)
        return True
    except Exception:
        return False


def ensure_env(module: str, console: bool) -> None:
    if getattr(sys, "frozen", False) or os.environ.get("PYEXAM_REEXEC") or _deps_ok():
        return
    root = Path(__file__).resolve().parent.parent
    exe = root / ".venv" / "Scripts" / ("python.exe" if console else "pythonw.exe")
    if not exe.exists():
        sys.stderr.write("PyExam: required packages are missing. Run build.ps1 once to set up the app.\n")
        sys.exit(1)
    env = dict(os.environ, PYEXAM_REEXEC="1")
    cmd = [str(exe), "-m", module, *sys.argv[1:]]
    if console:
        sys.exit(subprocess.call(cmd, cwd=root, env=env))
    subprocess.Popen(cmd, cwd=root, env=env)
    sys.exit(0)
