"""Publish PyExam-Setup.exe for /api/download — copy from dist/ or optional fetch URL."""

from __future__ import annotations

import logging
import shutil
import urllib.request
from pathlib import Path

from .config import INSTALLER_FETCH_URL, app_root, resolve_installer_file

log = logging.getLogger("pyexam.installer")

STANDARD_NAME = "PyExam-Setup.exe"


def _downloads_path() -> Path:
    d = app_root() / "downloads"
    d.mkdir(parents=True, exist_ok=True)
    return d / STANDARD_NAME


def ensure_installer_available() -> Path | None:
    """Make the installer available under downloads/ before serving download links."""
    found = resolve_installer_file()
    if found:
        return found

    root = app_root()
    dst = _downloads_path()
    src_dist = root / "dist" / STANDARD_NAME
    if src_dist.is_file():
        shutil.copy2(src_dist, dst)
        log.info("Copied installer %s -> %s", src_dist, dst)
        return dst

    url = (INSTALLER_FETCH_URL or "").strip()
    if url:
        try:
            log.info("Downloading installer from %s", url)
            with urllib.request.urlopen(url, timeout=120) as resp, open(dst, "wb") as out:
                shutil.copyfileobj(resp, out)
            if dst.is_file() and dst.stat().st_size > 100_000:
                return dst
            dst.unlink(missing_ok=True)
            log.error("Installer download too small or failed")
        except Exception as exc:  # noqa: BLE001
            dst.unlink(missing_ok=True)
            log.error("Could not download installer: %s", exc)

    return resolve_installer_file()