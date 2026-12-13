"""Default test-server URL baked into Windows builds (from config.server.ini at build time)."""

from __future__ import annotations

import json
import re
from configparser import ConfigParser
from pathlib import Path
from urllib.parse import urlparse

from .config import PUBLIC_CLIENT_URL, resource_dir

_IP_HOST = re.compile(r"^\d{1,3}(?:\.\d{1,3}){3}$")

BUNDLED_REL = Path("bundled") / "client_defaults.json"


def _read_json(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return {}


def is_unsuitable_client_url(url: str) -> bool:
    """Raw IP or :80 on IP breaks nginx virtual hosts — use the public domain instead."""
    u = (url or "").strip().rstrip("/")
    if not u:
        return False
    try:
        p = urlparse(u if "://" in u else "http://" + u)
    except ValueError:
        return True
    host = (p.hostname or "").lower()
    if _IP_HOST.match(host):
        return True
    if host in ("localhost", "127.0.0.1", "::1"):
        return True
    return False


def canonical_client_server_url(url: str) -> str:
    """URL stored in pyexam.json and used by the desktop app."""
    u = (url or "").strip().rstrip("/")
    if u and not u.startswith(("http://", "https://")):
        u = "http://" + u
    preferred = bundled_server_url()
    if preferred and (not u or is_unsuitable_client_url(u)):
        return preferred
    return u


def bundled_server_url() -> str:
    """server_url from packaged client_defaults.json, if any."""
    for base in (resource_dir(), Path(__file__).resolve().parent):
        url = (_read_json(base / BUNDLED_REL).get("server_url") or "").strip().rstrip("/")
        if url:
            return url
    env = (PUBLIC_CLIENT_URL or "").strip().rstrip("/")
    return env


def installer_default_server_url(meipass: Path | None = None) -> str:
    """Default for PyExam-Setup.exe (file next to payload.zip inside the one-file bundle)."""
    if meipass is not None:
        url = (_read_json(meipass / "client_defaults.json").get("server_url") or "").strip().rstrip("/")
        if url:
            return url
    return bundled_server_url()


def write_bundled_from_ini(ini_path: Path, out: Path | None = None) -> Path:
    """Build step: copy [client] public_url into exam_app/bundled/client_defaults.json."""
    out = out or Path(__file__).resolve().parent / BUNDLED_REL
    cp = ConfigParser()
    cp.read(ini_path, encoding="utf-8")
    url = ""
    try:
        url = cp.get("client", "public_url", fallback="").strip().rstrip("/")
    except Exception:
        pass
    out.parent.mkdir(parents=True, exist_ok=True)
    payload = {"server_url": url} if url else {}
    out.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return out


if __name__ == "__main__":
    import sys

    ini = "config.server.ini"
    if len(sys.argv) >= 3 and sys.argv[1] == "write-from-ini":
        ini = sys.argv[2]
    elif len(sys.argv) >= 2 and sys.argv[1] != "write-from-ini":
        ini = sys.argv[1]
    out = write_bundled_from_ini(Path(ini))
    data = _read_json(out)
    print(f"Wrote {out} server_url={data.get('server_url')!r}")