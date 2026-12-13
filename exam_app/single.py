"""Allow only one copy of an app at a time (Windows named mutex)."""

from __future__ import annotations

import ctypes
import os
from ctypes import wintypes as wt

_handles = []  # keep mutex handles alive for the whole process
ERROR_ALREADY_EXISTS = 183


def acquire(name: str) -> bool:
    """True if this is the first copy. Released automatically when the process exits."""
    if os.name != "nt":
        return True
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateMutexW.argtypes = [ctypes.c_void_p, wt.BOOL, wt.LPCWSTR]
    k32.CreateMutexW.restype = wt.HANDLE
    h = k32.CreateMutexW(None, False, f"Local\\{name}")
    if not h:
        return True
    if ctypes.get_last_error() == ERROR_ALREADY_EXISTS:
        k32.CloseHandle(h)
        return False
    _handles.append(h)
    return True


def focus_window(title: str) -> bool:
    """Bring an existing window to the front."""
    if os.name != "nt":
        return False
    u32 = ctypes.WinDLL("user32", use_last_error=True)
    u32.FindWindowW.argtypes = [wt.LPCWSTR, wt.LPCWSTR]
    u32.FindWindowW.restype = wt.HWND
    hwnd = u32.FindWindowW(None, title)
    if not hwnd:
        return False
    if u32.IsIconic(hwnd):
        u32.ShowWindow(hwnd, 9)  # SW_RESTORE
    u32.SetForegroundWindow(hwnd)
    return True


def acquire_or_focus(name: str, title: str, wait: float = 8.0) -> bool:
    """True if this copy should open. If another copy is open, bring it to the front and return False.
    If the other copy is just closing (no window any more), wait for it to finish and then open."""
    import time
    end = time.monotonic() + wait
    while True:
        if acquire(name):
            return True
        if focus_window(title):
            return False
        if time.monotonic() > end:
            return False
        time.sleep(0.25)
