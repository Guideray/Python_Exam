"""Paths, INI settings, shell JSON and password hashing."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import sys
from configparser import ConfigParser, NoSectionError
from pathlib import Path

APP_TITLE = "PyExam Secure Test"
DEFAULT_ADMIN_PASSWORD = "admin123"

# Filled by _apply_ini() below (and optional environment overrides).
ACTIVE_PROFILE = "dev"
DATA_DIR: Path
DB_PATH: Path
INSTALLER_EXE_PATH: Path | None = None
INSTALLER_FETCH_URL = ""
DEFAULT_PORT = 8000
SERVER_BIND_HOST = "127.0.0.1"
PUBLIC_CLIENT_URL = ""


def is_frozen() -> bool:
    return bool(getattr(sys, "frozen", False))


def app_root() -> Path:
    """Folder that holds config.ini, data/ and pyexam.json (next to the .exe when packaged)."""
    if is_frozen():
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def resource_dir() -> Path:
    """Folder holding bundled read-only resources (web UIs, sample exam)."""
    if is_frozen():
        return Path(getattr(sys, "_MEIPASS")) / "exam_app"
    return Path(__file__).resolve().parent


def _resolve_path(value: str) -> Path:
    raw = os.path.expanduser(value.strip())
    p = Path(raw)
    if not p.is_absolute():
        p = app_root() / p
    return p.resolve()


def load_env_file(path: Path | None = None) -> None:
    """Load variables from .env next to the app (does not override existing environment variables)."""
    env_path = path or (app_root() / ".env")
    if not env_path.is_file():
        return
    try:
        text = env_path.read_text(encoding="utf-8")
    except OSError:
        return
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        if "=" not in line:
            continue
        key, _, val = line.partition("=")
        key, val = key.strip(), val.strip()
        if not key:
            continue
        if len(val) >= 2 and val[0] == val[-1] and val[0] in "\"'":
            val = val[1:-1]
        if key not in os.environ:
            os.environ[key] = val


def _profile_name(cp: ConfigParser) -> str:
    """dev | server — APP_ENV in .env wins, then PYEXAM_PROFILE, then config.ini."""
    for key in ("APP_ENV", "PYEXAM_PROFILE"):
        v = os.environ.get(key, "").strip().lower()
        if v in ("dev", "server"):
            return v
    return cp.get("pyexam", "profile", fallback="dev").strip().lower() or "dev"


def _load_ini() -> ConfigParser:
    root = app_root()
    cp = ConfigParser()
    cp.read_dict({"pyexam": {"profile": "dev"}, "database": {"path": "data/pyexam.db"},
                  "server": {"host": "127.0.0.1", "port": "8000"}})
    main = root / "config.ini"
    if main.is_file():
        loaded = ConfigParser()
        loaded.read(main, encoding="utf-8")
        for section in loaded.sections():
            if not cp.has_section(section):
                cp.add_section(section)
            for key, val in loaded.items(section):
                cp.set(section, key, val)
    profile = _profile_name(cp)
    profile_file = root / f"config.{profile}.ini"
    if profile_file.is_file():
        loaded = ConfigParser()
        loaded.read(profile_file, encoding="utf-8")
        for section in loaded.sections():
            if not cp.has_section(section):
                cp.add_section(section)
            for key, val in loaded.items(section):
                cp.set(section, key, val)
    cp.set("pyexam", "profile", profile)
    return cp


def client_server_url_from_request(request) -> str:
    """Public URL for downloads and lab setup — never localhost when a proxy or [client] public_url is set."""
    if PUBLIC_CLIENT_URL:
        return PUBLIC_CLIENT_URL.rstrip("/")
    fwd_host = (request.headers.get("x-forwarded-host") or request.headers.get("host") or "").split(",")[0].strip()
    proto = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
    host = (request.url.hostname or "").lower()
    if fwd_host and host in ("127.0.0.1", "localhost", "::1"):
        scheme = proto or request.url.scheme or "http"
        return f"{scheme}://{fwd_host}".rstrip("/")
    base = str(request.base_url).rstrip("/")
    if proto == "https" and base.startswith("http://"):
        base = "https://" + base[len("http://") :]
    return base


def _apply_ini() -> None:
    global ACTIVE_PROFILE, DATA_DIR, DB_PATH, INSTALLER_EXE_PATH, INSTALLER_FETCH_URL
    global DEFAULT_PORT, SERVER_BIND_HOST, PUBLIC_CLIENT_URL
    load_env_file()
    cp = _load_ini()
    ACTIVE_PROFILE = cp.get("pyexam", "profile", fallback="dev")

    db_path = os.environ.get("PYEXAM_DB_PATH", "").strip()
    if db_path:
        DB_PATH = _resolve_path(db_path)
    else:
        data_dir = os.environ.get("PYEXAM_DATA_DIR", "").strip()
        if data_dir:
            DB_PATH = _resolve_path(data_dir) / "pyexam.db"
        else:
            DB_PATH = _resolve_path(cp.get("database", "path", fallback="data/pyexam.db"))
    DATA_DIR = DB_PATH.parent

    SERVER_BIND_HOST = cp.get("server", "host", fallback="127.0.0.1").strip() or "127.0.0.1"
    try:
        DEFAULT_PORT = cp.getint("server", "port", fallback=8000)
    except (ValueError, NoSectionError):
        DEFAULT_PORT = 8000

    inst = os.environ.get("PYEXAM_INSTALLER_PATH", "").strip()
    if not inst:
        try:
            inst = cp.get("installer", "path", fallback="").strip()
        except NoSectionError:
            inst = ""
    INSTALLER_EXE_PATH = _resolve_path(inst) if inst else None
    try:
        INSTALLER_FETCH_URL = cp.get("installer", "fetch_url", fallback="").strip()
    except NoSectionError:
        INSTALLER_FETCH_URL = ""
    pub = os.environ.get("PYEXAM_PUBLIC_URL", "").strip()
    if not pub:
        try:
            pub = cp.get("client", "public_url", fallback="").strip()
        except NoSectionError:
            pub = ""
    PUBLIC_CLIENT_URL = pub.rstrip("/")
    if not INSTALLER_FETCH_URL:
        INSTALLER_FETCH_URL = os.environ.get("PYEXAM_INSTALLER_FETCH_URL", "").strip()


def installer_search_paths() -> list[Path]:
    """Paths checked in order for PyExam-Setup.exe (first existing file wins)."""
    root = app_root()
    out: list[Path] = []
    if INSTALLER_EXE_PATH:
        out.append(INSTALLER_EXE_PATH)
    out.extend([
        resource_dir() / "bundled" / "PyExam-Setup.exe",
        root / "dist" / "PyExam-Setup.exe",
        root / "downloads" / "PyExam-Setup.exe",
    ])
    seen: set[Path] = set()
    unique: list[Path] = []
    for p in out:
        r = p.resolve()
        if r not in seen:
            seen.add(r)
            unique.append(r)
    return unique


def resolve_installer_file() -> Path | None:
    for p in installer_search_paths():
        if p.is_file():
            return p
    return None


_apply_ini()

SHELL_CONFIG_PATH = app_root() / "pyexam.json"
WEB_DIR = resource_dir() / "web"
SAMPLE_EXAM_PATH = resource_dir() / "sample_exam.json"


def config_summary() -> dict:
    return {
        "profile": ACTIVE_PROFILE,
        "database": str(DB_PATH),
        "host": SERVER_BIND_HOST,
        "port": DEFAULT_PORT,
        "installer": str(INSTALLER_EXE_PATH) if INSTALLER_EXE_PATH else None,
    }


# ------------------------------------------------------------------ hashing
def hash_password(password: str, salt: bytes | None = None) -> tuple[str, str]:
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", (password or "").encode("utf-8"), salt, 200_000).hex()
    return digest, salt.hex()


def verify_password(password: str, digest: str, salt_hex: str) -> bool:
    if not digest or not salt_hex:
        return False
    actual, _ = hash_password(password, bytes.fromhex(salt_hex))
    return hmac.compare_digest(actual, digest)


# ------------------------------------------------- desktop shell settings
def shell_error_log_path() -> Path:
    """Crash log beside the app — not under data/ (candidate PCs do not use a local database)."""
    return app_root() / "pyexam-errors.log"


def write_pyexam_json(server_url: str = "", profile: dict | None = None, *, path: Path | None = None) -> None:
    """Persist only server_url + optional install profile (never exit passwords or IPs)."""
    from .client_defaults import bundled_server_url, canonical_client_server_url

    data: dict = {}
    url = canonical_client_server_url(server_url)
    if not url:
        url = bundled_server_url()
    if url:
        data["server_url"] = url
    if profile and profile.get("email"):
        data["profile"] = {"name": profile["name"], "email": profile["email"]}
    path = path or SHELL_CONFIG_PATH
    if not data:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
        return
    try:
        path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    except OSError:
        pass


def load_shell_config() -> dict:
    """Read pyexam.json — strips legacy fields and normalizes the server address."""
    from .client_defaults import canonical_client_server_url

    cfg: dict = {}
    dirty = False
    if SHELL_CONFIG_PATH.exists():
        try:
            raw = json.loads(SHELL_CONFIG_PATH.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                cfg = raw
        except (OSError, ValueError):
            cfg = {}
    for drop in ("exit_password_hash", "exit_password_salt"):
        if drop in cfg:
            cfg.pop(drop, None)
            dirty = True
    raw_url = (cfg.get("server_url") or "").strip()
    url = canonical_client_server_url(raw_url)
    if url != raw_url.rstrip("/"):
        dirty = True
    cfg["server_url"] = url
    if dirty:
        write_pyexam_json(url, cfg.get("profile") if isinstance(cfg.get("profile"), dict) else None)
    return cfg


def save_shell_config(cfg: dict) -> None:
    write_pyexam_json(cfg.get("server_url", ""), cfg.get("profile") if isinstance(cfg.get("profile"), dict) else None)