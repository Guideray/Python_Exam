"""Windows lockdown while a test is in progress.

* KeyboardBlocker swallows the shortcuts used to leave the app (Win, Alt+Tab, Ctrl+Esc, ...).
* ForegroundGuard keeps the exam window in front. Touchpad and touch-screen gestures (three/four-finger
  swipes for Task View, other desktops or the desktop, edge swipes) are handled by Windows before any app
  sees them, so they cannot be blocked; the guard closes Task View / Start / panels at once, pulls the
  exam back within about a tenth of a second, and empties the clipboard so nothing copied elsewhere can
  be pasted into the test.
* SystemLock turns off Task Manager for this Windows user during the test (so the app cannot be ended from
  Ctrl+Alt+Del), and always puts it back afterwards, also after a crash (restore_leftovers on next start).

Limits (by Windows design): Ctrl+Alt+Del itself and Win+L cannot be blocked; signing out or switching off
the PC ends the app. The test then stays in progress on the server and continues with the same deadline.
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
    user32.GetClassNameW.argtypes = [wt.HWND, wt.LPWSTR, ctypes.c_int]
    user32.keybd_event.argtypes = [wt.BYTE, wt.BYTE, wt.DWORD, ctypes.c_size_t]
    user32.OpenClipboard.argtypes = [wt.HWND]
    user32.OpenClipboard.restype = wt.BOOL
    kernel32.GetModuleHandleW.argtypes = [wt.LPCWSTR]
    kernel32.GetModuleHandleW.restype = wt.HMODULE
    kernel32.GetCurrentThreadId.restype = wt.DWORD

WH_KEYBOARD_LL = 13
WM_KEYDOWN, WM_SYSKEYDOWN, WM_QUIT = 0x0100, 0x0104, 0x0012
LLKHF_ALTDOWN = 0x20
VK_TAB, VK_ESCAPE, VK_SPACE, VK_F4 = 0x09, 0x1B, 0x20, 0x73
VK_LWIN, VK_RWIN, VK_APPS, VK_SNAPSHOT = 0x5B, 0x5C, 0x5D, 0x2C
VK_CONTROL, VK_SHIFT = 0x11, 0x10
OWN_KEY_TAG = 0x50594558  # "PYEX": marks key presses PyExam sends itself, so its own keyboard block lets them through


def press_keys(*vks: int) -> None:
    """Press and release a key combination, tagged as PyExam's own (e.g. Win+Tab to close Task View)."""
    for vk in vks:
        user32.keybd_event(vk, 0, 0, OWN_KEY_TAG)
    for vk in reversed(vks):
        user32.keybd_event(vk, 0, 0x0002, OWN_KEY_TAG)  # KEYEVENTF_KEYUP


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
            if kb.dwExtraInfo == OWN_KEY_TAG:
                return user32.CallNextHookEx(None, n_code, w_param, l_param)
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


# Windows' own overlays that a key press or gesture opens on top of the exam (Task View, Alt+Tab, Start,
# search, notification/quick-settings panels, taskbar, desktop). Escape closes the ones that are menus.
SHELL_CLASSES = {
    "XamlExplorerHostIslandWindow": "Task View",   # Windows 11 Task View / app switcher (3-finger swipe up)
    "MultitaskingViewFrame": "Task View",          # Windows 10
    "TaskSwitcherWnd": "Task View",
    "ForegroundStaging": "Task View",              # shown for a moment while Task View opens
    "Windows.UI.Core.CoreWindow": "Start or a Windows panel",
    "ControlCenterWindow": "Quick settings",
    "Shell_TrayWnd": "Taskbar",
    "Shell_SecondaryTrayWnd": "Taskbar",
    "NotifyIconOverflowWindow": "Taskbar",
    "TopLevelWindowForOverflowXamlIsland": "Taskbar",
    "Progman": "Desktop",                          # 4-finger swipe down / show desktop
    "WorkerW": "Desktop",
}


def window_class(hwnd) -> str:
    if not (IS_WINDOWS and hwnd):
        return ""
    buf = ctypes.create_unicode_buffer(256)
    user32.GetClassNameW(hwnd, buf, 256)
    return buf.value


def clear_clipboard() -> bool:
    """Empty the Windows clipboard (text copied outside the test must not get into it)."""
    if not IS_WINDOWS:
        return False
    for _ in range(5):  # another program may hold it for a moment
        if user32.OpenClipboard(None):
            try:
                return bool(user32.EmptyClipboard())
            finally:
                user32.CloseClipboard()
        time.sleep(0.02)
    return False


class ForegroundGuard:
    """Keeps the exam window topmost and focused; brings it back at once if anything else comes in front."""

    HWND_TOPMOST = wt.HWND(-1)
    SWP_FLAGS = 0x0001 | 0x0002 | 0x0040  # NOSIZE | NOMOVE | SHOWWINDOW
    GA_ROOTOWNER = 3

    def __init__(self, window_title: str, should_run, on_tick=None, interval: float = 0.04, get_hwnd=None,
                 on_away=None):
        self.title = window_title
        self.get_hwnd = get_hwnd
        self.should_run = should_run
        self.on_tick = on_tick
        self.on_away = on_away  # called once per time away, with what was in front (e.g. "Task View")
        self.interval = interval
        self._stop = threading.Event()
        self._pid = os.getpid()
        self._away = False
        self._toggles = 0        # Win+Tab presses sent to close the Task View that is open now
        self._last_toggle = 0.0
        self._tv_since = 0.0     # when the Task View now in front first appeared
        self._reported: dict[str, float] = {}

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

    def check_once(self) -> None:
        hwnd = None
        if self.get_hwnd:
            try:
                hwnd = self.get_hwnd()
            except Exception:
                hwnd = None
        hwnd = hwnd or user32.FindWindowW(None, self.title)
        if not hwnd:
            return
        fg = user32.GetForegroundWindow()
        if self._ours(hwnd, fg):
            if self._away:  # back in the test: anything copied while away is thrown out
                self._away = False
                self._toggles = 0
                clear_clipboard()
            return
        cls = window_class(fg)
        what = SHELL_CLASSES.get(cls, "Another window")
        now = time.monotonic()
        if cls == "ForegroundStaging" or what != "Task View":
            self._tv_since = 0.0
        elif not self._tv_since:
            self._tv_since = now
        if what == "Task View":
            # Task View keeps the focus and ignores Escape while it animates open; Win+Tab toggles it shut.
            # Measured on Windows 11: usually gone ~0.05 s after it appears, at worst ~0.8 s. At most two are
            # sent, only while Task View itself is in front (more can reopen it); after that Escape until it closes.
            if self._tv_since and self._toggles < 2 and now - self._last_toggle > 0.3:
                press_keys(VK_LWIN, VK_TAB)
                self._toggles += 1
                self._last_toggle = now
            elif now - self._last_toggle > 0.15:
                press_keys(VK_ESCAPE)
        elif what in ("Start or a Windows panel", "Quick settings"):
            press_keys(VK_ESCAPE)  # close the menu itself, not just cover it
        self._bring_back(hwnd, fg)
        clear_clipboard()
        if not self._away:
            self._away = True
            if now - self._reported.get(what, 0) < 3.0:  # one swipe shows two windows: report it once
                return
            self._reported[what] = now
            if self.on_away:
                try:
                    self.on_away(what)
                except Exception:
                    pass

    def _loop(self):
        while not self._stop.wait(self.interval):
            if self.on_tick:
                try:
                    self.on_tick()
                except Exception:
                    pass
            if not IS_WINDOWS or not self.should_run():
                self._away = False
                continue
            try:
                self.check_once()
            except Exception:
                pass

    def start(self):
        threading.Thread(target=self._loop, name="fg-guard", daemon=True).start()

    def stop(self):
        self._stop.set()


class SystemLock:
    r"""Per-user Windows settings changed while a test is in progress (no admin rights needed):

    * Task Manager off (a per-user policy), so PyExam cannot be ended from Ctrl+Alt+Del;
    * touchpad three/four-finger swipes and taps, and touch edge swipes, set to "Nothing", so a swipe does not
      open Task View, other desktops or panels at all (the foreground guard still closes them if they appear).

    What was there before is remembered under HKCU\Software\PyExam\Lockdown and put back on unlock, on the next
    start after a crash, and on uninstall."""

    POLICY_KEY = r"Software\Microsoft\Windows\CurrentVersion\Policies\System"
    TOUCHPAD_KEY = r"Software\Microsoft\Windows\CurrentVersion\PrecisionTouchPad"
    STATE_KEY = r"Software\PyExam\Lockdown"
    VALUE = "DisableTaskMgr"
    TOUCHPAD_VALUES = ("ThreeFingerSlideEnabled", "FourFingerSlideEnabled", "ThreeFingerTapEnabled",
                       "FourFingerTapEnabled", "EnableEdgy")
    NOT_SET = 0xFFFFFFFF

    @classmethod
    def _items(cls):
        """(key, value, value while locked, name it is remembered under)"""
        yield cls.POLICY_KEY, "DisableTaskMgr", 1, "DisableTaskMgr"
        for v in cls.TOUCHPAD_VALUES:
            yield cls.TOUCHPAD_KEY, v, 0, "Touchpad." + v

    @classmethod
    def enable(cls) -> bool:
        if not IS_WINDOWS:
            return False
        import winreg
        ok = True
        for key, value, locked, saved in cls._items():
            try:
                with winreg.CreateKey(winreg.HKEY_CURRENT_USER, cls.STATE_KEY) as st:
                    try:
                        winreg.QueryValueEx(st, saved)  # already remembered (still locked from before)
                    except FileNotFoundError:
                        try:
                            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key) as k:
                                before = int(winreg.QueryValueEx(k, value)[0]) & 0xFFFFFFFF
                        except (FileNotFoundError, OSError, ValueError):
                            before = cls.NOT_SET
                        winreg.SetValueEx(st, saved, 0, winreg.REG_DWORD, before)
                with winreg.CreateKey(winreg.HKEY_CURRENT_USER, key) as k:
                    winreg.SetValueEx(k, value, 0, winreg.REG_DWORD, locked)
            except OSError:
                ok = False
        cls._apply()
        return ok

    @classmethod
    def restore_leftovers(cls) -> None:
        """Put every setting back exactly as it was before PyExam changed it (safe to call any time)."""
        if not IS_WINDOWS:
            return
        import winreg
        changed = False
        for key, value, _locked, saved in cls._items():
            try:
                with winreg.OpenKey(winreg.HKEY_CURRENT_USER, cls.STATE_KEY, 0,
                                    winreg.KEY_READ | winreg.KEY_SET_VALUE) as st:
                    before = int(winreg.QueryValueEx(st, saved)[0]) & 0xFFFFFFFF
                    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, key) as k:
                        if before == cls.NOT_SET:
                            try:
                                winreg.DeleteValue(k, value)
                            except FileNotFoundError:
                                pass
                        else:
                            winreg.SetValueEx(k, value, 0, winreg.REG_DWORD, before)
                    winreg.DeleteValue(st, saved)
                    changed = True
            except (FileNotFoundError, OSError, ValueError):
                pass
        if changed:
            cls._apply()

    @staticmethod
    def _apply() -> None:
        """Tell Windows the touchpad settings changed: re-send its own touchpad parameters (unchanged) with a
        change notice, and broadcast a setting change, as the Settings app does."""
        try:
            import ctypes
            from ctypes import wintypes
            user32 = ctypes.WinDLL("user32", use_last_error=True)
            SPI_GETTOUCHPADPARAMETERS, SPI_SETTOUCHPADPARAMETERS = 0x00AE, 0x00AF
            buf = (ctypes.c_uint32 * 11)()  # TOUCHPAD_PARAMETERS, 44 bytes
            buf[0] = 1                       # TOUCHPAD_PARAMETERS_VERSION_1
            if user32.SystemParametersInfoW(SPI_GETTOUCHPADPARAMETERS, ctypes.sizeof(buf), ctypes.byref(buf), 0):
                user32.SystemParametersInfoW(SPI_SETTOUCHPADPARAMETERS, ctypes.sizeof(buf), ctypes.byref(buf), 0x02)
            result = wintypes.DWORD()
            user32.SendMessageTimeoutW(0xFFFF, 0x001A, 0, "PrecisionTouchPad", 0x0002, 300, ctypes.byref(result))
        except Exception:
            pass

    disable = restore_leftovers
