"""Install / update / uninstall PyExam for the current Windows user (no admin rights needed).

Used by PyExam-Setup.exe (install, update) and by `PyExam.exe --uninstall` (Windows "Apps" > Uninstall).
Installs to %LOCALAPPDATA%\\Programs\\PyExam. Only pyexam.json (server URL) may be kept on update; exams live on the server.
"""

from __future__ import annotations

import ctypes
import json
import os
import shutil
import subprocess
import sys
import tempfile
import zipfile
from ctypes import wintypes as wt
from pathlib import Path

APP_NAME = "PyExam"
PUBLISHER = "PyExam"
CANDIDATE_EXE = "PyExam.exe"
ADMIN_EXE = "PyExam Admin.exe"
APP_EXES = (CANDIDATE_EXE, ADMIN_EXE)
KEEP = ("pyexam.json",)  # server URL only; no local exam database on candidate PCs
MUTEXES = ("PyExamSecureTest", "PyExamAdminWindow")  # see single.py
NO_WINDOW = 0x08000000


class Layout:
    """Where things go. PYEXAM_TEST_ROOT redirects everything (used by the automated checks)."""

    def __init__(self):
        test_root = os.environ.get("PYEXAM_TEST_ROOT")
        if test_root:
            root = Path(test_root)
            self.install_dir = root / "Programs" / APP_NAME
            self.desktop = root / "Desktop"
            self.start_menu = root / "StartMenu" / APP_NAME
            self.reg_key = r"Software\PyExamTest\Uninstall\PyExam"
        else:
            local = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
            roaming = Path(os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming")
            self.install_dir = local / "Programs" / APP_NAME
            self.desktop = _desktop_dir()
            self.start_menu = roaming / "Microsoft" / "Windows" / "Start Menu" / "Programs" / APP_NAME
            self.reg_key = r"Software\Microsoft\Windows\CurrentVersion\Uninstall\PyExam"


def _desktop_dir() -> Path:
    """The real desktop folder (also when it is redirected to OneDrive)."""
    try:
        buf = ctypes.create_unicode_buffer(260)
        ctypes.windll.shell32.SHGetFolderPathW(None, 0x0010, None, 0, buf)  # CSIDL_DESKTOPDIRECTORY
        if buf.value:
            return Path(buf.value)
    except Exception:
        pass
    return Path.home() / "Desktop"


# ------------------------------------------------------------------ checks
def running_apps() -> list[str]:
    """Names of PyExam windows that are open right now."""
    if os.name != "nt":
        return []
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenMutexW.argtypes = [wt.DWORD, wt.BOOL, wt.LPCWSTR]
    k32.OpenMutexW.restype = wt.HANDLE
    names = []
    for mutex, label in zip(MUTEXES, ("PyExam", "PyExam Admin")):
        h = k32.OpenMutexW(0x00100000, False, f"Local\\{mutex}")  # SYNCHRONIZE
        if h:
            k32.CloseHandle(h)
            names.append(label)
    return names


def installed_version(layout: Layout) -> str | None:
    if not (layout.install_dir / "PyExam.exe").exists():
        return None
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, layout.reg_key) as k:
            return winreg.QueryValueEx(k, "DisplayVersion")[0]
    except OSError:
        return "unknown"


# ------------------------------------------------------------------ install
def installed_profile(layout: Layout) -> dict | None:
    """The person this copy was installed for (kept on update)."""
    try:
        p = json.loads((layout.install_dir / "pyexam.json").read_text(encoding="utf-8")).get("profile") or {}
        return p if p.get("email") else None
    except (OSError, ValueError, AttributeError):
        return None


def register_online(server_url: str, profile: dict) -> bool:
    """Tell the test server about this person right away (if its address is known). Never blocks setup."""
    if not (server_url and profile):
        return False
    import urllib.request
    try:
        req = urllib.request.Request(server_url.rstrip("/") + "/api/register", method="POST",
                                     data=json.dumps({**profile, "machine": os.environ.get("COMPUTERNAME", "")}).encode(),
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=3):
            return True
    except Exception:
        return False  # PyExam registers the person itself when it opens


def install(payload_zip: Path, version: str, layout: Layout, server_url: str = "", progress=None,
            profile: dict | None = None) -> Path:
    """Unpack the app, optional server URL file, shortcuts and the Windows uninstall entry."""
    d = layout.install_dir
    d.mkdir(parents=True, exist_ok=True)
    for item in d.iterdir():  # remove the old program files, keep data
        if item.name in KEEP:
            continue
        if item.is_dir():
            shutil.rmtree(item)
        else:
            item.unlink()

    with zipfile.ZipFile(payload_zip) as z:
        members = [m for m in z.infolist() if m.filename.split("/")[0] not in KEEP]
        total = sum(m.file_size for m in members) or 1
        done = 0
        for m in members:
            base = m.filename.replace("\\", "/").split("/")[-1]
            if base == ADMIN_EXE:
                continue
            z.extract(m, d)
            done += m.file_size
            if progress:
                progress(done / total)

    admin_path = d / ADMIN_EXE
    if admin_path.is_file():
        admin_path.unlink()

    local_data = d / "data"
    if local_data.is_dir():
        shutil.rmtree(local_data, ignore_errors=True)

    from .config import write_pyexam_json
    from .client_defaults import bundled_server_url, canonical_client_server_url

    cfg_path = d / "pyexam.json"
    kept_profile = profile
    if kept_profile is None and cfg_path.is_file():
        try:
            leg = json.loads(cfg_path.read_text(encoding="utf-8")).get("profile") or {}
            if leg.get("email"):
                kept_profile = {"name": leg["name"], "email": leg["email"]}
        except (OSError, ValueError, TypeError):
            pass
    url = canonical_client_server_url(server_url or bundled_server_url())
    # Always rewrite install-dir pyexam.json (Setup.exe's app_root is not the install folder).
    write_pyexam_json(url, kept_profile, path=cfg_path)
    if url and kept_profile:
        register_online(url, kept_profile)

    make_shortcuts(layout)
    register(layout, version)
    return d


def make_shortcuts(layout: Layout) -> None:
    d = layout.install_dir
    links = [
        (layout.desktop / "PyExam.lnk", d / CANDIDATE_EXE, "Take a Python test"),
        (layout.start_menu / "PyExam.lnk", d / CANDIDATE_EXE, "Take a Python test"),
    ]
    for lnk, _, _ in links:
        lnk.parent.mkdir(parents=True, exist_ok=True)
    script = "$s = New-Object -ComObject WScript.Shell\n" + "".join(
        f"$l = $s.CreateShortcut('{_ps(lnk)}'); $l.TargetPath = '{_ps(target)}'; "
        f"$l.WorkingDirectory = '{_ps(d)}'; $l.Description = '{_ps(desc)}'; "
        f"$l.IconLocation = '{_ps(target)},0'; $l.Save()\n"
        for lnk, target, desc in links)
    subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", script],
                   creationflags=NO_WINDOW, capture_output=True, timeout=60)


def remove_shortcuts(layout: Layout) -> None:
    for lnk in (layout.desktop / "PyExam.lnk", layout.desktop / "PyExam Admin.lnk"):
        try:
            lnk.unlink()
        except OSError:
            pass
    shutil.rmtree(layout.start_menu, ignore_errors=True)


def _ps(p) -> str:
    return str(p).replace("'", "''")


def _dir_size_kb(d: Path) -> int:
    return sum(f.stat().st_size for f in d.rglob("*") if f.is_file()) // 1024


def register(layout: Layout, version: str) -> None:
    """Show PyExam in Windows Settings > Apps, with an Uninstall button."""
    import winreg
    d = layout.install_dir
    exe = d / "PyExam.exe"
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, layout.reg_key) as k:
        for name, value in (("DisplayName", APP_NAME), ("DisplayVersion", version), ("Publisher", PUBLISHER),
                            ("InstallLocation", str(d)), ("DisplayIcon", f"{exe},0"),
                            ("UninstallString", f'"{exe}" --uninstall'),
                            ("QuietUninstallString", f'"{exe}" --uninstall --silent')):
            winreg.SetValueEx(k, name, 0, winreg.REG_SZ, value)
        for name, value in (("NoModify", 1), ("NoRepair", 1), ("EstimatedSize", _dir_size_kb(d))):
            winreg.SetValueEx(k, name, 0, winreg.REG_DWORD, value)


def unregister(layout: Layout) -> None:
    import winreg
    try:
        winreg.DeleteKey(winreg.HKEY_CURRENT_USER, layout.reg_key)
    except OSError:
        pass


# ------------------------------------------------------------------ uninstall
def _msg(text: str, flags: int) -> int:
    return ctypes.windll.user32.MessageBoxW(None, text, "Uninstall PyExam", flags | 0x00010000)  # topmost


def uninstall(argv: list[str]) -> None:
    """Entry for `PyExam.exe --uninstall [--silent] [--remove-data]`."""
    silent = "--silent" in argv
    layout = Layout()
    d = layout.install_dir
    if not silent and _msg("Remove PyExam from this computer?", 0x4 | 0x20) != 6:  # Yes/No, question
        return
    while running_apps():
        if silent:
            return
        if _msg("Please close " + " and ".join(running_apps()) + " first, then press Retry.", 0x5 | 0x30) != 4:
            return
    remove_data = "--remove-data" in argv

    remove_shortcuts(layout)
    unregister(layout)
    try:
        from .lockdown import SystemLock
        SystemLock.restore_leftovers()  # never leave Task Manager turned off
    except Exception:
        pass

    # This program is running from the folder being removed, so a small helper deletes it after we exit.
    if remove_data:
        targets = [d]
    elif d.exists():
        targets = [d / n for n in os.listdir(d) if n not in KEEP]
    else:
        targets = []
    sysdir = Path(os.environ.get("SystemRoot") or r"C:\Windows") / "System32"  # full paths: never another 'find'
    pid = os.getpid()
    lines = ["@echo off", ":wait",
             f'"{sysdir}\\tasklist.exe" /NH /FI "PID eq {pid}" 2>nul | "{sysdir}\\find.exe" " {pid} " >nul && '
             f'("{sysdir}\\ping.exe" -n 2 127.0.0.1 >nul & goto wait)']
    for t in targets:
        lines.append(f'if exist "{t}\\*" (rmdir /s /q "{t}") else (del /f /q "{t}" 2>nul)')
    lines += [f'rmdir "{d}" 2>nul', 'del "%~f0"']
    fd, bat = tempfile.mkstemp(suffix=".cmd", prefix="pyexam-uninstall-")
    with os.fdopen(fd, "w", encoding="mbcs" if os.name == "nt" else "utf-8") as f:
        f.write("\r\n".join(lines) + "\r\n")
    subprocess.Popen([str(sysdir / "cmd.exe"), "/c", bat], creationflags=NO_WINDOW | 0x00000200,  # own group
                     close_fds=True, cwd=tempfile.gettempdir())
    if not silent:
        _msg("PyExam has been removed." + ("" if remove_data else "\n\nReinstall PyExam-Setup.exe to use it again."), 0x40)
    sys.exit(0)
