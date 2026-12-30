"""The Windows window's own title bar: moving, resizing and maximizing a
window that has no frame from Windows.

The window is made without the Windows frame so the title bar can be Vice's.
That frame is also what normally moves, resizes and maximizes a window, so
this module does those jobs:

* Moving hands the drag to Windows itself (the same message a click on a real
  title bar sends), so it is smooth and Aero Snap works.
* Resizing is driven from the page, which reports where the pointer is; a
  window without a frame cannot be resized by Windows.
* Maximizing fills the monitor's work area. A frameless window that Windows
  maximizes covers the taskbar too.

The geometry is plain functions so it can be tested anywhere.
"""

from __future__ import annotations

import logging
import sys
from typing import Optional

log = logging.getLogger("vice.windows")

IS_WINDOWS = sys.platform == "win32"

WM_NCLBUTTONDOWN = 0x00A1
HTCAPTION = 2

Rect = tuple[int, int, int, int]  # left, top, width, height


def resized(start: Rect, edge: str, dx: int, dy: int, min_w: int, min_h: int) -> Rect:
    """*start* dragged by (*dx*, *dy*) on *edge* ("n", "se", "w", ...), never
    smaller than the minimum. The opposite edge stays where it was."""
    x, y, w, h = start
    if "e" in edge:
        w = max(min_w, w + dx)
    if "s" in edge:
        h = max(min_h, h + dy)
    if "w" in edge:
        nw = max(min_w, w - dx)
        x += w - nw
        w = nw
    if "n" in edge:
        nh = max(min_h, h - dy)
        y += h - nh
        h = nh
    return x, y, w, h


class Frame:
    """Window operations on one top-level window, by its handle."""

    def __init__(self, hwnd: int = 0) -> None:
        self.hwnd = hwnd
        self.maximized = False
        self._restore: Optional[Rect] = None

    # ── Win32 ──

    @staticmethod
    def _user32():
        import ctypes
        return ctypes.windll.user32

    def rect(self) -> Rect:
        import ctypes
        from ctypes import wintypes
        r = wintypes.RECT()
        self._user32().GetWindowRect(self.hwnd, ctypes.byref(r))
        return r.left, r.top, r.right - r.left, r.bottom - r.top

    def place(self, rect: Rect) -> None:
        SWP_NOZORDER, SWP_NOACTIVATE = 0x0004, 0x0010
        x, y, w, h = (int(v) for v in rect)
        self._user32().SetWindowPos(self.hwnd, 0, x, y, w, h, SWP_NOZORDER | SWP_NOACTIVATE)

    def work_area(self) -> Rect:
        import ctypes
        from ctypes import wintypes

        class MONITORINFO(ctypes.Structure):
            _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", wintypes.RECT),
                        ("rcWork", wintypes.RECT), ("dwFlags", wintypes.DWORD)]

        user32 = self._user32()
        user32.MonitorFromWindow.restype = wintypes.HMONITOR
        monitor = user32.MonitorFromWindow(self.hwnd, 2)  # MONITOR_DEFAULTTONEAREST
        info = MONITORINFO()
        info.cbSize = ctypes.sizeof(MONITORINFO)
        user32.GetMonitorInfoW(monitor, ctypes.byref(info))
        r = info.rcWork
        return r.left, r.top, r.right - r.left, r.bottom - r.top

    def start_move(self) -> None:
        """Hand the drag that has just started over to Windows."""
        user32 = self._user32()
        user32.ReleaseCapture()
        user32.PostMessageW(self.hwnd, WM_NCLBUTTONDOWN, HTCAPTION, 0)

    def polish(self) -> None:
        """Rounded corners and a shadow, the way Windows 11 draws its own
        windows. Older Windows ignores what it does not know."""
        import ctypes
        try:
            dwm = ctypes.windll.dwmapi
            round_ = ctypes.c_int(2)  # DWMWCP_ROUND
            dwm.DwmSetWindowAttribute(self.hwnd, 33, ctypes.byref(round_), ctypes.sizeof(round_))
            policy = ctypes.c_int(2)  # DWMNCRP_ENABLED, which brings the shadow back
            dwm.DwmSetWindowAttribute(self.hwnd, 2, ctypes.byref(policy), ctypes.sizeof(policy))

            class MARGINS(ctypes.Structure):
                _fields_ = [("l", ctypes.c_int), ("r", ctypes.c_int),
                            ("t", ctypes.c_int), ("b", ctypes.c_int)]
            dwm.DwmExtendFrameIntoClientArea(self.hwnd, ctypes.byref(MARGINS(0, 0, 0, 1)))
        except Exception as exc:
            log.debug("Could not round the window: %s", exc)

    # ── maximize ──

    def toggle_maximize(self) -> bool:
        if self.maximized:
            self.restore_size()
        else:
            self._restore = self.rect()
            self.place(self.work_area())
            self.maximized = True
        return self.maximized

    def restore_size(self) -> None:
        if self._restore:
            self.place(self._restore)
        self.maximized = False

    def unsnap_for_move(self, pointer_x: int, pointer_y: int) -> None:
        """Dragging a maximized window puts it back to its own size under the
        pointer first, the way Windows does."""
        if not self.maximized or not self._restore:
            return
        mx, my, mw, _ = self.rect()
        x, y, w, h = self._restore
        share = (pointer_x - mx) / mw if mw else 0.5
        self.place((int(pointer_x - w * share), max(my, pointer_y - 16), w, h))
        self.maximized = False


def window_handle(window) -> int:
    """The handle of a pywebview window on Windows, or 0."""
    native = getattr(window, "native", None)
    handle = getattr(native, "Handle", None)
    if handle is None:
        return 0
    try:
        return int(handle.ToInt64())
    except Exception:
        try:
            return int(handle)
        except Exception:
            return 0
