"""Publish PyExam-Setup.exe for /api/download — server path only (not the project folder)."""

from __future__ import annotations

import logging
import shutil
import urllib.request
from pathlib import Path

from .config import ACTIVE_PROFILE, DB_PATH, INSTALLER_EXE_PATH, INSTALLER_FETCH_URL, app_root, resolve_installer_file, resource_dir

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
    """Copy bundled/dist installer to the publish target if needed. Runs on every server start."""
    dst = publish_destination()
    if dst.is_file() and dst.stat().st_size > 100_000:
        return dst

    dst.parent.mkdir(parents=True, exist_ok=True)
    bundled = resource_dir() / "bundled" / STANDARD_NAME
    src_dist = app_root() / "dist" / STANDARD_NAME

    for src in (bundled, src_dist):
        if src.is_file() and src.stat().st_size > 100_000:
            shutil.copy2(src, dst)
            msg = f"Published installer {src} -> {dst}"
            log.info(msg)
            print(msg, flush=True)
            return dst

    url = (INSTALLER_FETCH_URL or "").strip()
    if url:
        try:
            log.info("Downloading installer from %s to %s", url, dst)
            print(f"Downloading installer from {url} ...", flush=True)
            with urllib.request.urlopen(url, timeout=300) as resp, open(dst, "wb") as out:
                shutil.copyfileobj(resp, out)
            if dst.is_file() and dst.stat().st_size > 100_000:
                return dst
            dst.unlink(missing_ok=True)
        except Exception as exc:  # noqa: BLE001
            dst.unlink(missing_ok=True)
            log.error("Could not download installer: %s", exc)
            print(f"Installer download failed: {exc}", flush=True)

    return dst if dst.is_file() else resolve_installer_file()


def startup_installer_report() -> dict:
    """Runs automatically when the server starts — same as: python -m exam_app.publish_installer"""
    bundled = resource_dir() / "bundled" / STANDARD_NAME
    dst = publish_destination()
    result = ensure_installer_available()
    ok = bool(result and result.is_file() and result.stat().st_size > 100_000)
    lines = [
        "========== PyExam installer (auto on server start) ==========",
        f"  profile (APP_ENV)       : {ACTIVE_PROFILE}",
        f"  database                : {DB_PATH}",
        f"  bundled source          : {bundled}",
        f"  bundled on disk         : {'yes' if bundled.is_file() else 'NO'}",
        f"  publish target          : {dst}",
    ]
    if ok and result:
        mb = result.stat().st_size / (1024 * 1024)
        lines += [
            "  status                  : OK",
            f"  installer file          : {result} ({mb:.1f} MB)",
            "  download                : /api/download/pyexam-setup.exe",
        ]
    else:
        lines += [
            "  status                  : MISSING",
            "  fix: add exam_app/bundled/PyExam-Setup.exe and restart, or scp to publish target",
        ]
    lines.append("===============================================================")
    text = "\n".join(lines)
    print(text, flush=True)
    return {"ok": ok, "path": str(result) if ok and result else None, "bundled": str(bundled)}