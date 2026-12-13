"""Publish PyExam-Setup.exe to the server path. Run on Linux after git pull:

    APP_ENV=server .venv/bin/python -m exam_app.publish_installer
"""

from __future__ import annotations

import sys

from .config import config_summary
from .installer_asset import startup_installer_report


def main() -> None:
    info = startup_installer_report()
    print("config:", config_summary())
    sys.exit(0 if info.get("ok") else 1)


if __name__ == "__main__":
    from ._bootstrap import ensure_env

    ensure_env("exam_app.publish_installer", console=True)
    main()