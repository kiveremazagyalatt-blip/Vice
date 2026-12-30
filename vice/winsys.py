"""What the Windows version needs from Windows itself, in one place.

Everything here is plain ctypes or a PowerShell one-liner, so the shared code
can call it without pulling a Windows-only package into the Linux build.
"""

from __future__ import annotations

import asyncio
import ctypes
import logging
import os
import subprocess
import sys
from pathlib import Path
from typing import Callable, Optional

log = logging.getLogger("vice.winsys")

IS_WINDOWS = sys.platform == "win32"

# Started programs get no console window of their own.
NO_WINDOW = 0x08000000 if IS_WINDOWS else 0
BELOW_NORMAL = 0x00004000 if IS_WINDOWS else 0

# Set by the tray, which is what shows notifications on Windows.
notifier: Optional[Callable[[str, str], None]] = None


def data_dir() -> Path:
    """%LOCALAPPDATA%\\Vice: the replay buffer, logs and the upload list."""
    base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    return Path(base) / "Vice"


# ── clipboard ────────────────────────────────────────────────────────────────

def copy_text_now(text: str) -> bool:
    """Put *text* on the clipboard as Unicode."""
    if not IS_WINDOWS:
        return False
    user32, kernel32 = ctypes.windll.user32, ctypes.windll.kernel32
    kernel32.GlobalAlloc.restype = ctypes.c_void_p
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
    user32.SetClipboardData.argtypes = [ctypes.c_uint, ctypes.c_void_p]
    data = ctypes.create_unicode_buffer(text)
    size = ctypes.sizeof(data)
    for _ in range(10):  # another program may hold the clipboard for a moment
        if user32.OpenClipboard(None):
            break
        import time
        time.sleep(0.05)
    else:
        return False
    try:
        user32.EmptyClipboard()
        handle = kernel32.GlobalAlloc(0x0002, size)  # GMEM_MOVEABLE
        target = kernel32.GlobalLock(handle)
        ctypes.memmove(target, data, size)
        kernel32.GlobalUnlock(handle)
        return bool(user32.SetClipboardData(13, handle))  # CF_UNICODETEXT
    finally:
        user32.CloseClipboard()


async def copy_text(text: str) -> bool:
    return await asyncio.to_thread(copy_text_now, text)


async def _powershell_clipboard(script: str, path: Path) -> tuple[bool, str]:
    """Run a clipboard script in PowerShell, which has the .NET clipboard."""
    # The path goes in as an environment variable, so no quoting can break it.
    env = {**os.environ, "VICE_CLIP_PATH": str(path)}
    try:
        proc = await asyncio.create_subprocess_exec(
            "powershell", "-NoProfile", "-STA", "-NonInteractive", "-Command",
            "Add-Type -AssemblyName System.Windows.Forms, System.Drawing; " + script,
            env=env, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
            creationflags=NO_WINDOW)
        _, err = await asyncio.wait_for(proc.communicate(), timeout=20)
    except (OSError, asyncio.TimeoutError) as exc:
        return False, str(exc)
    if proc.returncode:
        return False, (err or b"").decode(errors="replace").strip()[:200] or "PowerShell failed"
    return True, ""


async def copy_image(path: Path) -> tuple[bool, str]:
    return await _powershell_clipboard(
        "[System.Windows.Forms.Clipboard]::SetImage("
        "[System.Drawing.Image]::FromFile($env:VICE_CLIP_PATH))", path)


async def copy_file(path: Path) -> tuple[bool, str]:
    """The file itself, the way Explorer's Copy does it, so Ctrl+V in
    Discord attaches it."""
    return await _powershell_clipboard(
        "$f = New-Object System.Collections.Specialized.StringCollection; "
        "[void]$f.Add($env:VICE_CLIP_PATH); "
        "[System.Windows.Forms.Clipboard]::SetFileDropList($f)", path)


# ── the rest of the desktop ──────────────────────────────────────────────────

def open_path(target: Path | str) -> None:
    """Open a file or folder the way a double click would."""
    try:
        os.startfile(str(target))  # type: ignore[attr-defined]
    except OSError as exc:
        log.warning("Opening %s failed: %s", target, exc)


def notify(title: str, body: str) -> None:
    if notifier:
        try:
            notifier(title, body)
        except Exception as exc:
            log.debug("Notification failed: %s", exc)


def play_wav(path: Path) -> None:
    import winsound
    winsound.PlaySound(str(path), winsound.SND_FILENAME | winsound.SND_NODEFAULT)


def foreground_process() -> tuple[str, str]:
    """(exe name without .exe, window title) of the window in front."""
    if not IS_WINDOWS:
        return "", ""
    user32, kernel32 = ctypes.windll.user32, ctypes.windll.kernel32
    hwnd = user32.GetForegroundWindow()
    if not hwnd:
        return "", ""
    title = ctypes.create_unicode_buffer(512)
    user32.GetWindowTextW(hwnd, title, 512)
    pid = ctypes.c_ulong()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    exe = ""
    proc = kernel32.OpenProcess(0x1000, False, pid.value)  # QUERY_LIMITED_INFORMATION
    if proc:
        try:
            buf = ctypes.create_unicode_buffer(1024)
            size = ctypes.c_ulong(1024)
            if kernel32.QueryFullProcessImageNameW(proc, 0, buf, ctypes.byref(size)):
                exe = Path(buf.value).stem
        finally:
            kernel32.CloseHandle(proc)
    return exe, title.value


def list_displays() -> list[dict]:
    """The monitors, in the order Desktop Duplication numbers them on the
    main graphics card, as the display list in Settings expects them."""
    if not IS_WINDOWS:
        return []
    from ctypes import wintypes
    found: list[tuple[int, int, int, int, bool]] = []

    class MONITORINFO(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", wintypes.RECT),
                    ("rcWork", wintypes.RECT), ("dwFlags", wintypes.DWORD)]

    proc = ctypes.WINFUNCTYPE(ctypes.c_int, wintypes.HMONITOR, wintypes.HDC,
                              ctypes.POINTER(wintypes.RECT), wintypes.LPARAM)

    def each(monitor, _dc, _rect, _data):
        info = MONITORINFO()
        info.cbSize = ctypes.sizeof(MONITORINFO)
        if ctypes.windll.user32.GetMonitorInfoW(monitor, ctypes.byref(info)):
            r = info.rcMonitor
            found.append((r.left, r.top, r.right - r.left, r.bottom - r.top, bool(info.dwFlags & 1)))
        return 1

    ctypes.windll.user32.EnumDisplayMonitors(None, None, proc(each), 0)
    return [{"id": str(i), "label": f"Display {i + 1}: {w}x{h}" + (" (main)" if main else ""),
             "name": str(i), "width": w, "height": h}
            for i, (_x, _y, w, h, main) in enumerate(found)]


def popen_flags(low_priority: bool = False) -> dict:
    """Keyword arguments for starting a helper process without a console."""
    if not IS_WINDOWS:
        return {}
    return {"creationflags": NO_WINDOW | (BELOW_NORMAL if low_priority else 0)}


def run_hidden(cmd: list[str], **kwargs) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, **popen_flags(), **kwargs)
