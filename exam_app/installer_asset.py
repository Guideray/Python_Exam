"""Publish PyExam-Setup.exe for /api/download — server path only (not the project folder)."""

from __future__ import annotations

import logging
import shutil
import urllib.request
from pathlib import Path

from .config import ACTIVE_PROFILE, INSTALLER_EXE_PATH, INSTALLER_FETCH_URL, app_root, resolve_installer_file, resource_dir

log = logging.getLogger("pyexam.installer")

STANDARD_NAME = "PyExam-Setup.exe"


def publish_destination() -> Path:
    """Where the installer lives on disk (outside the repo on production servers)."""
    if INSTALLER_EXE_PATH:
        return INSTALLER_EXE_PATH
    if ACTIVE_PROFILE == "server":
        return Path("/var/lib/pyexam") / STANDARD_NAME
    return app_root() / "downloads" / STANDARD_NAME


def ensure_installer_available() -> Path | None:
    found = resolve_installer_file()
    if found:
        return found

    dst = publish_destination()
    dst.parent.mkdir(parents=True, exist_ok=True)

    bundled = resource_dir() / "bundled" / STANDARD_NAME
    if bundled.is_file():
        shutil.copy2(bundled, dst)
        msg = f"Published installer {bundled} -> {dst}"
        log.info(msg)
        print(msg, flush=True)
        return dst
    log.warning("Bundled installer missing: %s", bundled)
    print(f"WARNING: bundled installer not found at {bundled}", flush=True)

    src_dist = app_root() / "dist" / STANDARD_NAME
    if src_dist.is_file():
        shutil.copy2(src_dist, dst)
        log.info("Published installer from dist to %s", dst)
        return dst

    url = (INSTALLER_FETCH_URL or "").strip()
    if url:
        try:
            log.info("Downloading installer from %s to %s", url, dst)
            with urllib.request.urlopen(url, timeout=300) as resp, open(dst, "wb") as out:
                shutil.copyfileobj(resp, out)
            if dst.is_file() and dst.stat().st_size > 100_000:
                return dst
            dst.unlink(missing_ok=True)
        except Exception as exc:  # noqa: BLE001
            dst.unlink(missing_ok=True)
            log.error("Could not download installer: %s", exc)

    return resolve_installer_file()