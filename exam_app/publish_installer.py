"""Publish PyExam-Setup.exe to the server path. Run on Linux after git pull:

    APP_ENV=server .venv/bin/python -m exam_app.publish_installer
"""

from __future__ import annotations

import sys

from .config import ACTIVE_PROFILE, config_summary, resource_dir
from .installer_asset import STANDARD_NAME, ensure_installer_available, publish_destination


def main() -> None:
    bundled = resource_dir() / "bundled" / STANDARD_NAME
    print("profile:", ACTIVE_PROFILE)
    print("bundled source:", bundled, "exists=" + str(bundled.is_file()))
    print("publish to:", publish_destination())
    dest = ensure_installer_available()
    if dest:
        print("OK:", dest, "size=", dest.stat().st_size)
        sys.exit(0)
    print("FAILED: installer not published. Put", bundled, "on the server (git pull with exam_app/bundled/).")
    print("config:", config_summary())
    sys.exit(1)


if __name__ == "__main__":
    from ._bootstrap import ensure_env

    ensure_env("exam_app.publish_installer", console=True)
    main()