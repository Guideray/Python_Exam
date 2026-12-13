"""Windows lockdown: block escape shortcuts and keep the exam window in front.

Limits (by Windows design, no user-mode app can change these):
  * Ctrl+Alt+Del and Win+L are handled by Windows itself and cannot be blocked.
  * A user with admin rights / Task Manager access could kill the process.
    If that happens the session stays 'in_progress' and resumes (with the same
    deadline) the next time the student logs in, and the DB shows the gap.
"""

from __future__ import annotations

import ctypes
import os
import queue
import threading
import time
from ctypes import wintypes as wt

IS_WINDOWS = os.name == "nt"

if IS_WINDOWS:
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    HOOKPROC = ctypes.WINFUNCTYPE(wt.LPARAM, ctypes.c_int, wt.WPARAM, wt.LPARAM)

    class KBDLLHOOKSTRUCT(ctypes.Structure):
        _fields_ = [
            ("vkCode", wt.DWORD),
            ("scanCode", wt.DWORD),
            ("flags", wt.DWORD),
            ("time", wt.DWORD),
            ("dwExtraInfo", ctypes.c_size_t),
        ]

    user32.SetWindowsHookExW.argtypes = [ctypes.c_int, HOOKPROC, wt.HINSTANCE, wt.DWORD]
    user32.SetWindowsHookExW.restype = wt.HHOOK
    user32.CallNextHookEx.argtypes = [wt.HHOOK, ctypes.c_int, wt.WPARAM, wt.LPARAM]
    user32.CallNextHookEx.restype = wt.LPARAM
    user32.UnhookWindowsHookEx.argtypes = [wt.HHOOK]
    user32.GetMessageW.argtypes = [ctypes.POINTER(wt.MSG), wt.HWND, wt.UINT, wt.UINT]
    user32.PostThreadMessageW.argtypes = [wt.DWORD, wt.UINT, wt.WPARAM, wt.LPARAM]
    user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
    user32.GetAsyncKeyState.restype = ctypes.c_short
    user32.FindWindowW.argtypes = [wt.LPCWSTR, wt.LPCWSTR]
    user32.FindWindowW.restype = wt.HWND
    user32.GetForegroundWindow.restype = wt.HWND
    user32.GetAncestor.argtypes = [wt.HWND, wt.UINT]
    user32.GetAncestor.restype = wt.HWND
    user32.GetWindowThreadProcessId.argtypes = [wt.HWND, ctypes.POINTER(wt.DWORD)]
    user32.GetWindowThreadProcessId.restype = wt.DWORD
    user32.AttachThreadInput.argtypes = [wt.DWORD, wt.DWORD, wt.BOOL]
    user32.SetForegroundWindow.argtypes = [wt.HWND]
    user32.ShowWindow.argtypes = [wt.HWND, ctypes.c_int]
    user32.IsIconic.argtypes = [wt.HWND]
    user32.SetWindowPos.argtypes = [wt.HWND, wt.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wt.UINT]
    user32.BringWindowToTop.argtypes = [wt.HWND]
    kernel32.GetModuleHandleW.argtypes = [wt.LPCWSTR]
    kernel32.GetModuleHandleW.restype = wt.HMODULE
    kernel32.GetCurrentThreadId.restype = wt.DWORD

WH_KEYBOARD_LL = 13
WM_KEYDOWN, WM_SYSKEYDOWN, WM_QUIT = 0x0100, 0x0104, 0x0012
LLKHF_ALTDOWN = 0x20
VK_TAB, VK_ESCAPE, VK_SPACE, VK_F4 = 0x09, 0x1B, 0x20, 0x73
VK_LWIN, VK_RWIN, VK_APPS, VK_SNAPSHOT = 0x5B, 0x5C, 0x5D, 0x2C
VK_CONTROL, VK_SHIFT = 0x11, 0x10


class KeyboardBlocker:
    """Low-level keyboard hook that swallows shortcuts used to leave the app."""

    def __init__(self, on_blocked=None):
        self.on_blocked = on_blocked
        self._thread: threading.Thread | None = None
        self._thread_id = 0
        self._hook = None
        self._proc = None  # keep a reference so it is not garbage collected
        self._events: queue.Queue[str] = queue.Queue()
        self._last: dict[str, float] = {}

    @staticmethod
    def classify(vk: int, flags: int) -> str | None:
        alt = bool(flags & LLKHF_ALTDOWN)
        if vk in (VK_LWIN, VK_RWIN):
            return "Windows key"
        if vk == VK_APPS:
            return "Menu key"
        if vk == VK_SNAPSHOT:
            return "Print Screen"
        if alt and vk == VK_TAB:
            return "Alt+Tab"
        if alt and vk == VK_ESCAPE:
            return "Alt+Esc"
        if alt and vk == VK_F4:
            return "Alt+F4"
        if alt and vk == VK_SPACE:
            return "Alt+Space"
        if vk == VK_ESCAPE and user32.GetAsyncKeyState(VK_CONTROL) & 0x8000:
            if user32.GetAsyncKeyState(VK_SHIFT) & 0x8000:
                return "Ctrl+Shift+Esc"
            return "Ctrl+Esc"
        return None

    def _callback(self, n_code, w_param, l_param):
        if n_code == 0:
            kb = ctypes.cast(l_param, ctypes.POINTER(KBDLLHOOKSTRUCT)).contents
            name = self.classify(kb.vkCode, kb.flags)
            if name:
                if w_param in (WM_KEYDOWN, WM_SYSKEYDOWN):
                    self._events.put(name)  # handled off the hook thread: hooks must return fast
                return 1
        return user32.CallNextHookEx(None, n_code, w_param, l_param)

    def _hook_loop(self):
        self._thread_id = kernel32.GetCurrentThreadId()
        self._proc = HOOKPROC(self._callback)
        self._hook = user32.SetWindowsHookExW(WH_KEYBOARD_LL, self._proc, kernel32.GetModuleHandleW(None), 0)
        if not self._hook:
            return
        msg = wt.MSG()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            pass
        user32.UnhookWindowsHookEx(self._hook)
        self._hook = None

    def _report_loop(self):
        while True:
            name = self._events.get()
            if name is None:
                return
            now = time.monotonic()
            if now - self._last.get(name, 0) < 1.0:  # auto-repeat: log once per second
                continue
            self._last[name] = now
            if self.on_blocked:
                try:
                    self.on_blocked(name)
                except Exception:
                    pass

    def start(self) -> bool:
        if not IS_WINDOWS:
            return False
        self._thread = threading.Thread(target=self._hook_loop, name="kbd-hook", daemon=True)
        self._thread.start()
        threading.Thread(target=self._report_loop, name="kbd-report", daemon=True).start()
        time.sleep(0.2)
        return self._hook is not None

    def stop(self):
        if self._thread_id:
            user32.PostThreadMessageW(self._thread_id, WM_QUIT, 0, 0)
        self._events.put(None)


class ForegroundGuard:
    """Keeps the exam window topmost and focused; brings it back if something steals focus."""

    HWND_TOPMOST = wt.HWND(-1)
    SWP_FLAGS = 0x0001 | 0x0002 | 0x0040  # NOSIZE | NOMOVE | SHOWWINDOW
    GA_ROOTOWNER = 3

    def __init__(self, window_title: str, should_run, on_tick=None, interval: float = 0.5, get_hwnd=None):
        self.title = window_title
        self.get_hwnd = get_hwnd
        self.should_run = should_run
        self.on_tick = on_tick
        self.interval = interval
        self._stop = threading.Event()
        self._pid = os.getpid()

    def _ours(self, hwnd, fg) -> bool:
        if not fg:
            return False
        if fg == hwnd or user32.GetAncestor(fg, self.GA_ROOTOWNER) == hwnd:
            return True
        pid = wt.DWORD()
        user32.GetWindowThreadProcessId(fg, ctypes.byref(pid))
        return pid.value == self._pid

    def _bring_back(self, hwnd, fg):
        cur = kernel32.GetCurrentThreadId()
        other = user32.GetWindowThreadProcessId(fg, None) if fg else 0
        attached = bool(other and other != cur and user32.AttachThreadInput(cur, other, True))
        try:
            if user32.IsIconic(hwnd):
                user32.ShowWindow(hwnd, 9)  # SW_RESTORE
            user32.SetWindowPos(hwnd, self.HWND_TOPMOST, 0, 0, 0, 0, self.SWP_FLAGS)
            user32.BringWindowToTop(hwnd)
            user32.SetForegroundWindow(hwnd)
        finally:
            if attached:
                user32.AttachThreadInput(cur, other, False)

    def _loop(self):
        while not self._stop.wait(self.interval):
            if self.on_tick:
                try:
                    self.on_tick()
                except Exception:
                    pass
            if not IS_WINDOWS or not self.should_run():
                continue
            hwnd = None
            if self.get_hwnd:
                try:
                    hwnd = self.get_hwnd()
                except Exception:
                    hwnd = None
            hwnd = hwnd or user32.FindWindowW(None, self.title)
            if not hwnd:
                continue
            fg = user32.GetForegroundWindow()
            if not self._ours(hwnd, fg):
                self._bring_back(hwnd, fg)

    def start(self):
        threading.Thread(target=self._loop, name="fg-guard", daemon=True).start()

    def stop(self):
        self._stop.set()
