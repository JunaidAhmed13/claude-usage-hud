"""Small ctypes layer over user32 for finding and following the Claude window."""
from __future__ import annotations

import ctypes
import ctypes.wintypes as w
import os

user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32
dwmapi = ctypes.windll.dwmapi

user32.GetWindowLongPtrW.restype = ctypes.c_ssize_t
user32.GetWindowLongPtrW.argtypes = [w.HWND, ctypes.c_int]
user32.SetWindowLongPtrW.restype = ctypes.c_ssize_t
user32.SetWindowLongPtrW.argtypes = [w.HWND, ctypes.c_int, ctypes.c_ssize_t]
user32.GetWindow.restype = w.HWND
user32.GetWindow.argtypes = [w.HWND, ctypes.c_uint]
user32.GetForegroundWindow.restype = w.HWND
user32.GetAncestor.restype = w.HWND
user32.GetAncestor.argtypes = [w.HWND, ctypes.c_uint]

GWL_EXSTYLE = -20
WS_EX_TRANSPARENT = 0x20
WS_EX_LAYERED = 0x80000
WS_EX_TOOLWINDOW = 0x80
WS_EX_NOACTIVATE = 0x08000000
GW_HWNDPREV = 3
GA_ROOT = 2
HWND_TOPMOST = w.HWND(-1)
SWP_NOSIZE, SWP_NOACTIVATE, SWP_NOZORDER = 0x1, 0x10, 0x4
DWMWA_CLOAKED = 14

TARGET_EXE = "claude.exe"
TARGET_CLASS = "Chrome_WidgetWin_1"

_exe_cache: dict[int, str] = {}


def _pid(hwnd) -> int:
    pid = w.DWORD()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return pid.value


def exe_name(hwnd) -> str:
    pid = _pid(hwnd)
    if pid in _exe_cache:
        return _exe_cache[pid]
    name = ""
    h = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if h:
        buf = ctypes.create_unicode_buffer(520)
        n = w.DWORD(520)
        if kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(n)):
            name = os.path.basename(buf.value).lower()
        kernel32.CloseHandle(h)
    if len(_exe_cache) > 512:
        _exe_cache.clear()
    _exe_cache[pid] = name
    return name


def rect(hwnd):
    r = w.RECT()
    if not user32.GetWindowRect(hwnd, ctypes.byref(r)):
        return None
    return r.left, r.top, r.right, r.bottom


def _cloaked(hwnd) -> bool:
    v = ctypes.c_int(0)
    dwmapi.DwmGetWindowAttribute(hwnd, DWMWA_CLOAKED, ctypes.byref(v), ctypes.sizeof(v))
    return v.value != 0


def _class(hwnd) -> str:
    buf = ctypes.create_unicode_buffer(128)
    user32.GetClassNameW(hwnd, buf, 128)
    return buf.value


def usable(hwnd) -> bool:
    return bool(hwnd) and user32.IsWindowVisible(hwnd) and not user32.IsIconic(hwnd) and not _cloaked(hwnd)


def find_claude_window(current=None):
    """The Claude window to dock to.

    Claude can have several full-size top-level windows stacked on each other.
    Keep the current one while it is still usable so the HUD doesn't hop
    between them; otherwise prefer the foreground one, then the topmost.
    """
    found = []

    @ctypes.WINFUNCTYPE(ctypes.c_bool, w.HWND, w.LPARAM)
    def cb(hwnd, _):  # EnumWindows walks top to bottom in z-order
        if usable(hwnd) and _class(hwnd) == TARGET_CLASS and exe_name(hwnd) == TARGET_EXE:
            r = rect(hwnd)
            if r and (r[2] - r[0]) > 300 and (r[3] - r[1]) > 200:
                found.append(hwnd)
        return True

    user32.EnumWindows(cb, 0)
    if not found:
        return None
    fg = user32.GetForegroundWindow()
    if fg in found:
        return fg
    if current in found:
        return current
    return found[0]


def claude_is_foreground() -> bool:
    fg = user32.GetForegroundWindow()
    return bool(fg) and exe_name(user32.GetAncestor(fg, GA_ROOT) or fg) == TARGET_EXE


def covered(target, area, ignore) -> bool:
    """True if a visible window above `target` in z-order overlaps `area`."""
    l, t, r, b = area
    h = user32.GetWindow(target, GW_HWNDPREV)
    steps = 0
    while h and steps < 400:
        steps += 1
        if h != ignore and usable(h) and exe_name(h) != TARGET_EXE:
            wr = rect(h)
            ex = user32.GetWindowLongPtrW(h, GWL_EXSTYLE)
            # Overlays, tooltips and tool palettes don't count as covering Claude.
            if wr and not (ex & (WS_EX_TRANSPARENT | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE)) and wr[0] < r and wr[2] > l and wr[1] < b and wr[3] > t:
                return True
        h = user32.GetWindow(h, GW_HWNDPREV)
    return False


def set_click_through(hwnd, on: bool) -> None:
    ex = user32.GetWindowLongPtrW(hwnd, GWL_EXSTYLE)
    ex |= WS_EX_LAYERED | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE
    ex = ex | WS_EX_TRANSPARENT if on else ex & ~WS_EX_TRANSPARENT
    user32.SetWindowLongPtrW(hwnd, GWL_EXSTYLE, ex)


def move(hwnd, x: int, y: int) -> None:
    user32.SetWindowPos(hwnd, HWND_TOPMOST, int(x), int(y), 0, 0, SWP_NOSIZE | SWP_NOACTIVATE)


def work_area_at(x: int, y: int):
    """Work area (l, t, r, b) of the monitor containing a physical point."""
    class MONITORINFO(ctypes.Structure):
        _fields_ = [("cbSize", w.DWORD), ("rcMonitor", w.RECT), ("rcWork", w.RECT), ("dwFlags", w.DWORD)]
    user32.MonitorFromPoint.restype = w.HMONITOR
    mon = user32.MonitorFromPoint(w.POINT(int(x), int(y)), 2)  # nearest
    mi = MONITORINFO()
    mi.cbSize = ctypes.sizeof(mi)
    user32.GetMonitorInfoW(mon, ctypes.byref(mi))
    r = mi.rcWork
    return r.left, r.top, r.right, r.bottom
