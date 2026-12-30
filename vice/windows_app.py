"""Vice for Windows: the recorder, the hotkeys, the tray icon and the window.

The library, settings, editor, uploads and the whole web UI are the same code
as on Linux. What lives here is what Linux does with gpu-screen-recorder,
evdev and systemd: recording (win_recorder), a global hotkey (RegisterHotKey),
starting with Windows (the Run key) and a tray icon.

    Vice.exe               open the window, record in the background
    Vice.exe --background  start in the tray, as Windows does at sign-in
    Vice.exe --selftest    record a few seconds, save a clip, check it, exit
"""

from __future__ import annotations

import argparse
import asyncio
import ctypes
import json
import logging
import logging.handlers
import os
import subprocess
import sys
import threading
import time
import webbrowser
from pathlib import Path
from typing import Callable, Optional

from . import __version__, win_frame, winsys

log = logging.getLogger("vice.windows")

APP_ID = "Vice"
MUTEX_NAME = "ViceClipperSingleInstance"  # Inno Setup's AppMutex looks for it
SHOW_EVENT = "Local\\ViceClipperShowWindow"
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"


# ── process setup ────────────────────────────────────────────────────────────

def bundle_dir() -> Path:
    """Where the program's own files are: PyInstaller's folder, or the repo."""
    return Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent.parent))


def prepare_process() -> None:
    """Make the shared code find ffmpeg and start it without console windows."""
    ffmpeg = bundle_dir() / "ffmpeg"
    if (ffmpeg / "ffmpeg.exe").exists():
        os.environ["PATH"] = f"{ffmpeg}{os.pathsep}{os.environ.get('PATH', '')}"
    if not winsys.IS_WINDOWS:
        return
    # The window is a GUI program, so every ffmpeg, ffprobe and powershell
    # the shared code starts would flash a console. asyncio's subprocesses go
    # through subprocess.Popen too, so this covers them as well.
    original = subprocess.Popen.__init__

    def without_console(self, *args, **kwargs):
        kwargs["creationflags"] = kwargs.get("creationflags", 0) | winsys.NO_WINDOW
        original(self, *args, **kwargs)

    subprocess.Popen.__init__ = without_console  # type: ignore[method-assign]
    # A notch above normal, so a game holding every core does not starve the
    # hotkeys, the sound threads and the window.
    try:
        ctypes.windll.kernel32.SetPriorityClass(ctypes.windll.kernel32.GetCurrentProcess(), 0x8000)
    except Exception:
        pass


def setup_logging(debug: bool) -> Path:
    folder = winsys.data_dir()
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "vice.log"
    handler = logging.handlers.RotatingFileHandler(path, maxBytes=2_000_000, backupCount=2,
                                                   encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    root = logging.getLogger()
    root.addHandler(handler)
    if sys.stderr is not None:
        root.addHandler(logging.StreamHandler())
    root.setLevel(logging.DEBUG if debug else logging.INFO)
    return path


# ── hotkeys ──────────────────────────────────────────────────────────────────

_VK = {f"KEY_F{n}": 0x6F + n for n in range(1, 25)}
_VK.update({f"KEY_{chr(c)}": c for c in range(ord("A"), ord("Z") + 1)})
_VK.update({f"KEY_{d}": ord(str(d)) for d in range(10)})
_VK.update({f"KEY_KP{d}": 0x60 + d for d in range(10)})
_VK.update({
    "KEY_KPPLUS": 0x6B, "KEY_KPMINUS": 0x6D, "KEY_KPASTERISK": 0x6A, "KEY_KPSLASH": 0x6F,
    "KEY_KPDOT": 0x6E, "KEY_KPENTER": 0x0D, "KEY_INSERT": 0x2D, "KEY_DELETE": 0x2E,
    "KEY_HOME": 0x24, "KEY_END": 0x23, "KEY_PAGEUP": 0x21, "KEY_PAGEDOWN": 0x22,
    "KEY_SCROLLLOCK": 0x91, "KEY_PAUSE": 0x13, "KEY_SYSRQ": 0x2C, "KEY_TAB": 0x09,
    "KEY_CAPSLOCK": 0x14, "KEY_NUMLOCK": 0x90, "KEY_UP": 0x26, "KEY_DOWN": 0x28,
    "KEY_LEFT": 0x25, "KEY_RIGHT": 0x27, "KEY_BACKSPACE": 0x08, "KEY_ENTER": 0x0D,
    "KEY_SPACE": 0x20, "KEY_MINUS": 0xBD, "KEY_EQUAL": 0xBB, "KEY_LEFTBRACE": 0xDB,
    "KEY_RIGHTBRACE": 0xDD, "KEY_BACKSLASH": 0xDC, "KEY_SEMICOLON": 0xBA,
    "KEY_APOSTROPHE": 0xDE, "KEY_GRAVE": 0xC0, "KEY_COMMA": 0xBC, "KEY_DOT": 0xBE,
    "KEY_SLASH": 0xBF,
})
_MODS = {"KEY_LEFTCTRL": 0x2, "KEY_RIGHTCTRL": 0x2, "KEY_LEFTALT": 0x1, "KEY_RIGHTALT": 0x1,
         "KEY_LEFTSHIFT": 0x4, "KEY_RIGHTSHIFT": 0x4, "KEY_LEFTMETA": 0x8, "KEY_RIGHTMETA": 0x8}
MOD_NOREPEAT = 0x4000


def parse_combo(combo: str) -> Optional[tuple[int, int]]:
    """(modifiers, virtual key) for a Vice hotkey such as KEY_LEFTCTRL+KEY_F9."""
    mods, key = 0, None
    for part in (p.strip().upper() for p in str(combo or "").split("+") if p.strip()):
        if part in _MODS:
            mods |= _MODS[part]
        elif part in _VK and key is None:
            key = _VK[part]
        else:
            return None
    return (mods, key) if key is not None else None


class Hotkeys(threading.Thread):
    """Global hotkeys through RegisterHotKey, on a thread with its own
    message loop. Windows delivers them even while a game is focused."""

    WM_HOTKEY, WM_REBIND, WM_QUIT = 0x0312, 0x8001, 0x0012

    def __init__(self, on_press: Callable[[str], None]) -> None:
        super().__init__(daemon=True, name="Hotkeys")
        self._on_press = on_press
        self._wanted: dict[str, str] = {}
        self._bound: dict[int, str] = {}
        self.failed: list[str] = []
        self._tid = 0
        self._ready = threading.Event()

    def bind(self, wanted: dict[str, str]) -> None:
        """*wanted* maps an action name to a hotkey string."""
        if wanted == self._wanted and self._tid:
            return
        self._wanted = dict(wanted)
        self._ready.wait(5)
        if self._tid:
            ctypes.windll.user32.PostThreadMessageW(self._tid, self.WM_REBIND, 0, 0)

    def stop(self) -> None:
        if self._tid:
            ctypes.windll.user32.PostThreadMessageW(self._tid, self.WM_QUIT, 0, 0)

    def _rebind(self) -> None:
        user32 = ctypes.windll.user32
        for hid in self._bound:
            user32.UnregisterHotKey(None, hid)
        self._bound.clear()
        failed = []
        for hid, (action, combo) in enumerate(self._wanted.items(), start=1):
            parsed = parse_combo(combo)
            if not parsed or not user32.RegisterHotKey(None, hid, parsed[0] | MOD_NOREPEAT, parsed[1]):
                failed.append(combo)
                log.warning("Hotkey %s for %s could not be registered%s", combo, action,
                            "" if parsed else " (unknown key)")
                continue
            self._bound[hid] = action
        self.failed = failed
        log.info("Hotkeys: %s", ", ".join(f"{a}={c}" for a, c in self._wanted.items()) or "none")

    def run(self) -> None:
        from ctypes import wintypes
        user32 = ctypes.windll.user32
        msg = wintypes.MSG()
        # A thread has no message queue until it asks for a message once.
        user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 0)
        self._tid = ctypes.windll.kernel32.GetCurrentThreadId()
        self._ready.set()
        self._rebind()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            if msg.message == self.WM_HOTKEY and msg.wParam in self._bound:
                self._on_press(self._bound[msg.wParam])
            elif msg.message == self.WM_REBIND:
                self._rebind()


# ── starting with Windows ────────────────────────────────────────────────────

def autostart_command() -> str:
    exe = Path(sys.executable)
    return f'"{exe}" --background' if getattr(sys, "frozen", False) else ""


def set_autostart(enabled: bool) -> None:
    if not winsys.IS_WINDOWS or not getattr(sys, "frozen", False):
        return
    import winreg
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
        if enabled:
            winreg.SetValueEx(key, APP_ID, 0, winreg.REG_SZ, autostart_command())
        else:
            try:
                winreg.DeleteValue(key, APP_ID)
            except FileNotFoundError:
                pass


# ── games ────────────────────────────────────────────────────────────────────

def _load_games() -> list[tuple[str, list[str]]]:
    try:
        data = json.loads((Path(__file__).parent / "data" / "games.json").read_text(encoding="utf-8"))
        return [(g["name"], g.get("matches") or []) for g in data]
    except (OSError, ValueError, KeyError) as exc:
        log.warning("games.json is unreadable: %s", exc)
        return []


_GAMES = _load_games()


def match_game(exe: str, title: str, custom: list[tuple[str, list[str]]]) -> Optional[str]:
    """The listed game whose longest name fragment is in the exe or title.
    Longest wins, so a specific entry beats a generic one that also fits."""
    haystacks = [exe.lower(), f"{exe.lower()}.exe", title.lower()]
    for entries in (custom, _GAMES):
        best, best_len = None, 0
        for name, needles in entries:
            for needle in needles:
                n = str(needle).lower()
                if n and len(n) > best_len and any(n in h for h in haystacks if h):
                    best, best_len = name, len(n)
        if best:
            return best
    return None


# ── the daemon ───────────────────────────────────────────────────────────────

class WindowsDaemon:
    """Runs on its own asyncio loop, in a thread beside the window."""

    def __init__(self, cfg, test_source: str = "", audio_factory=None, hotkeys: bool = True) -> None:
        from .win_recorder import WindowsRecorder
        self.cfg = cfg
        self.recorder = WindowsRecorder(cfg, winsys.data_dir() / "buffer", test_source, audio_factory)
        self.recorder.on_clip_saved(self._on_clip_saved)
        self.recorder.clip_tag_cb = self._game_tag
        self.share = None
        self.loop: Optional[asyncio.AbstractEventLoop] = None
        self.hotkeys = Hotkeys(self._hotkey) if hotkeys and winsys.IS_WINDOWS else None
        self._clip_lock = asyncio.Lock()
        self._clip_task: Optional[asyncio.Task] = None
        self._last_game: Optional[str] = None
        self._signature = self._recording_signature()
        self._stopped = asyncio.Event()
        self.ready = threading.Event()
        self.quit_cb: Callable[[], None] = lambda: None

    # ── lifecycle ──

    async def run(self) -> None:
        from .share import ShareServer
        self.loop = asyncio.get_running_loop()
        self._stopped = asyncio.Event()
        self.share = ShareServer(self.cfg)
        self.share.trigger_clip_cb = self.trigger_clip
        self.share.get_status_cb = self.status
        self.share.apply_config_cb = self.apply_config
        self.share.check_update_cb = self._no_update
        self.share.key_overlay_move_cb = lambda *_: None
        self.share.install_gsr_cb = self._no_update
        await self.share.start()
        await self.recorder.start()
        if self.hotkeys:
            self.hotkeys.start()
            self.hotkeys.bind(self._wanted_hotkeys())
        self.ready.set()
        self._broadcast_status()
        await self._stopped.wait()
        await self.recorder.stop()
        if self.hotkeys:
            self.hotkeys.stop()
        await self.share.stop()

    def stop(self) -> None:
        if self.loop:
            self.loop.call_soon_threadsafe(self._stopped.set)

    def url(self) -> str:
        return f"http://127.0.0.1:{self.cfg.sharing.port}/"

    async def _no_update(self, *_):
        return None

    # ── status ──

    def _clips_in_library(self) -> int:
        try:
            return self.share.clip_count() if self.share else 0
        except Exception:
            return 0

    def status(self) -> dict:
        import shutil
        from .runtime import resolve_path
        try:
            usage = shutil.disk_usage(resolve_path(self.cfg.output.directory))
            disk = {"free_bytes": usage.free, "total_bytes": usage.total}
        except OSError:
            disk = None
        healthy = self.recorder.is_healthy()
        return {
            "ready": healthy, "recording": healthy,
            "recorder_error": None if healthy else (self.recorder.error or "Starting…"),
            "cpu_fallback": self.recorder.cpu_fallback,
            "cpu_fallback_reason": self.recorder.cpu_fallback_reason,
            "codec_fallback": False,
            "backend": self.recorder.name,
            "clips": self._clips_in_library(),
            "session_active": False, "session_elapsed": 0.0,
            "clip_key": self.cfg.hotkeys.clip,
            "hotkeys_available": not (self.hotkeys and self.hotkeys.failed),
            "disk": disk, "update": None, "key_overlay": None, "voice": None,
            "gsr": {"source": "native", "flatpak": False},
            "window_capture_unavailable": "windows",
            "platform": {"device": "desktop", "os_id": "windows", "variant": "", "immutable": False,
                         "fedora_atomic": False, "packaging": "windows", "session": "windows"},
        }

    def _broadcast_status(self) -> None:
        if self.share:
            asyncio.ensure_future(self.share.broadcast({"type": "status", **self.status()}),
                                  loop=self.loop)

    # ── clips ──

    def _wanted_hotkeys(self) -> dict[str, str]:
        hk = self.cfg.hotkeys
        wanted = {"clip": hk.clip} if hk.clip else {}
        for i, preset in enumerate(getattr(hk, "clip_presets", []) or []):
            if preset.key:
                wanted[f"preset:{i}"] = preset.key
        return wanted

    def _hotkey(self, action: str) -> None:
        """Called on the hotkey thread."""
        if not self.loop:
            return
        duration = None
        if action.startswith("preset:"):
            try:
                duration = self.cfg.hotkeys.clip_presets[int(action[7:])].duration
            except (IndexError, ValueError):
                return
        if self._ignored_game_focused():
            return
        asyncio.run_coroutine_threadsafe(self.trigger_clip(duration), self.loop)

    def _ignored_game_focused(self) -> bool:
        skip = [s.lower() for s in getattr(self.cfg.hotkeys, "disable_while_focused", []) or [] if s]
        if not skip:
            return False
        exe, title = winsys.foreground_process()
        return any(s in exe.lower() or s in title.lower() for s in skip)

    async def trigger_clip(self, duration: Optional[int] = None) -> None:
        if self._clip_task and not self._clip_task.done():
            log.info("Clip save already in progress; ignoring new trigger")
            return
        self._clip_task = asyncio.create_task(self._save_clip(duration))

    async def _save_clip(self, duration: Optional[int]) -> None:
        from . import audio
        n = self.cfg.notifications
        async with self._clip_lock:
            if self.share:
                await self.share.broadcast({"type": "clip_saving"})
            audio.play_clip(n.sound_volume, n.clip_sound, n.sound_pack)
            saved = await self.recorder.save_clip(duration)
            if saved is None:
                audio.play_clip_failed(n.sound_volume, n.clip_failed_sound, n.sound_pack)
                if self.share:
                    await self.share.broadcast({"type": "clip_error",
                                                "error": self.recorder.last_clip_error})
                winsys.notify("Clip not saved", self.recorder.last_clip_error)

    def _game_tag(self) -> Optional[str]:
        exe, title = winsys.foreground_process()
        custom = [(g.name, list(g.matches)) for g in getattr(self.cfg.discord, "custom_games", [])]
        self._last_game = match_game(exe, title, custom) if exe else None
        return self._last_game if getattr(self.cfg.output, "tag_clips_with_game", True) else None

    def _on_clip_saved(self, path: Path) -> None:
        log.info("Clip saved: %s", path)
        if self.share:
            self.share.add_clip(path, game=self._last_game)
            self._last_game = None
            self._broadcast_status()

    # ── settings ──

    def _recording_signature(self) -> tuple:
        rc = self.cfg.recording
        return (rc.fps, rc.resolution, rc.encoder, rc.crf, rc.display, rc.buffer_duration,
                rc.capture_audio, rc.capture_microphone, rc.microphone_source,
                rc.microphone_denoise, rc.desktop_volume, rc.microphone_volume)

    async def apply_config(self) -> None:
        if self.hotkeys:
            self.hotkeys.bind(self._wanted_hotkeys())
        signature = self._recording_signature()
        if signature != self._signature:
            self._signature = signature
            async with self._clip_lock:
                log.info("Recording settings changed, restarting the recorder")
                await self.recorder.stop()
                await self.recorder.start()
        self._broadcast_status()


# ── the window and the tray ──────────────────────────────────────────────────

class WindowApi:
    """What the web UI calls as window.pywebview.api.*"""

    def __init__(self, app: "WindowsApp") -> None:
        self._app = app

    def keep_running(self) -> None:
        self._app.hide()

    def quit_app(self) -> None:
        self._app.quit()

    def copy_to_clipboard(self, text: str) -> bool:
        return winsys.copy_text_now(text or "")

    def open_url(self, url: str) -> None:
        if str(url).startswith(("http://", "https://")):
            webbrowser.open(url)

    def log_debug(self, msg: str) -> None:
        log.debug("ui: %s", str(msg)[:500])

    def set_tray_labels(self, open_label: str, quit_label: str) -> None:
        self._app.labels = (str(open_label), str(quit_label))

    # ── the title bar ──

    def win_minimize(self) -> None:
        if self._app.window:
            self._app.window.minimize()

    def win_toggle_maximize(self) -> bool:
        return self._app.frame.toggle_maximize() if self._app.frame.hwnd else False

    def win_is_maximized(self) -> bool:
        return self._app.frame.maximized

    def win_close(self) -> None:
        self._app.hide()  # the X keeps Vice recording in the tray, as before

    def win_start_move(self) -> bool:
        return self._app.start_move()

    def win_begin_resize(self, edge: str) -> None:
        self._app.begin_resize(str(edge))

    def win_resize_step(self) -> None:
        self._app.resize_step()


MIN_SIZE = (900, 600)


class WindowsApp:
    def __init__(self, daemon: WindowsDaemon, background: bool) -> None:
        self.daemon = daemon
        self.background = background
        self.window = None
        self.tray = None
        self.labels = ("Open Vice", "Quit")
        self._quitting = False
        self.frame = win_frame.Frame()
        self._resize: Optional[tuple] = None

    # ── the frameless window ──

    @staticmethod
    def _cursor() -> tuple[int, int]:
        from ctypes import wintypes
        point = wintypes.POINT()
        ctypes.windll.user32.GetCursorPos(ctypes.byref(point))
        return point.x, point.y

    def _min_size(self) -> tuple[int, int]:
        try:
            scale = ctypes.windll.user32.GetDpiForWindow(self.frame.hwnd) / 96 or 1
        except Exception:
            scale = 1
        return int(MIN_SIZE[0] * scale), int(MIN_SIZE[1] * scale)

    def _on_ui(self, fn: Callable[[], None]) -> None:
        """Run *fn* on the window's own thread. Releasing the mouse has to
        happen there: the web view holds it for that thread."""
        native = getattr(self.window, "native", None)
        try:
            import System  # pythonnet, which pywebview runs on
            native.BeginInvoke(System.Action(fn))
        except Exception:
            fn()

    def start_move(self) -> bool:
        if not self.frame.hwnd:
            return False

        def go() -> None:
            self.frame.unsnap_for_move(*self._cursor())
            self.frame.start_move()
        self._on_ui(go)
        return True

    def begin_resize(self, edge: str) -> None:
        if self.frame.hwnd and not self.frame.maximized:
            self._resize = (edge, self.frame.rect(), self._cursor())

    def resize_step(self) -> None:
        if not self._resize:
            return
        edge, start, (cx, cy) = self._resize
        x, y = self._cursor()
        self.frame.place(win_frame.resized(start, edge, x - cx, y - cy, *self._min_size()))

    def show(self) -> None:
        if self.window:
            self.window.show()
            self.window.restore()

    def hide(self) -> None:
        if self.window:
            self.window.hide()

    def quit(self) -> None:
        if self._quitting:
            return
        self._quitting = True
        self.daemon.stop()
        if self.tray:
            self.tray.stop()
        if self.window:
            self.window.destroy()

    def _tray(self) -> None:
        import pystray
        from PIL import Image
        icon_path = bundle_dir() / "vice.ico"
        image = Image.open(icon_path) if icon_path.exists() else Image.new("RGBA", (64, 64), "#1e88ff")

        def save_clip(*_):
            if self.daemon.loop:
                asyncio.run_coroutine_threadsafe(self.daemon.trigger_clip(), self.daemon.loop)

        menu = pystray.Menu(
            pystray.MenuItem(lambda _: self.labels[0], lambda *_: self.show(), default=True),
            pystray.MenuItem("Save clip", save_clip),
            pystray.MenuItem("Open clips folder", lambda *_: winsys.open_path(
                Path(os.path.expandvars(os.path.expanduser(self.daemon.cfg.output.directory))))),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem(lambda _: self.labels[1], lambda *_: self.quit()),
        )
        self.tray = pystray.Icon(APP_ID, image, "Vice", menu)
        winsys.notifier = lambda title, body: self.tray.notify(body or " ", title)
        self.tray.run_detached()

    def _watch_show_event(self) -> None:
        """A second Vice.exe asks this one to come to the front."""
        kernel32 = ctypes.windll.kernel32
        event = kernel32.CreateEventW(None, False, False, SHOW_EVENT)
        while not self._quitting:
            if kernel32.WaitForSingleObject(event, 1000) == 0:
                self.show()

    def run(self) -> None:
        import webview
        if not self.daemon.ready.wait(60):
            log.error("The daemon did not start in time")
        self._tray()
        threading.Thread(target=self._watch_show_event, daemon=True).start()
        self.window = webview.create_window(
            "Vice", self.daemon.url() + "?native=1&titlebar=1", js_api=WindowApi(self),
            width=1280, height=820, min_size=MIN_SIZE, hidden=self.background,
            background_color="#0c0d10", frameless=True, easy_drag=False)

        def shown() -> None:
            self.frame.hwnd = win_frame.window_handle(self.window)
            if self.frame.hwnd:
                self.frame.polish()
            else:
                log.warning("No window handle; the title bar cannot move the window")

        self.window.events.shown += shown

        def closing() -> bool:
            if self._quitting:
                return True
            self.hide()  # closing the window keeps Vice recording, like Linux
            return False

        self.window.events.closing += closing
        storage = winsys.data_dir() / "webview"
        webview.start(gui="edgechromium", private_mode=False, storage_path=str(storage))
        self.quit()


# ── entry points ─────────────────────────────────────────────────────────────

def _run_daemon_thread(daemon: WindowsDaemon) -> threading.Thread:
    def target() -> None:
        try:
            asyncio.run(daemon.run())
        except Exception:
            log.exception("The Vice daemon crashed")
            winsys.notify("Vice stopped", "See vice.log in %LOCALAPPDATA%\\Vice")
            daemon.ready.set()
    thread = threading.Thread(target=target, daemon=True, name="daemon")
    thread.start()
    return thread


def load_windows_config():
    from .config import CONFIG_PATH, load, save
    first_run = not CONFIG_PATH.exists()
    cfg = load()
    if first_run:
        # The tunnel needs cloudflared, which Windows does not have; your own
        # clip server is what makes links here.
        cfg.sharing.cloudflare_tunnel = False
        save(cfg)
    return cfg


def selftest(out: Path, seconds: int, upload_url: str, upload_token: str) -> int:
    """Record, save a clip and check it, for CI. Writes a JSON report."""
    from .media import probe_media
    from .win_recorder import ToneSource
    report: dict = {"version": __version__, "ok": False}
    cfg = load_windows_config()
    cfg.recording.capture_microphone = True
    cfg.recording.microphone_denoise = "medium"
    if upload_url:
        cfg.sharing.upload_enabled = True
        cfg.sharing.upload_url = upload_url
        cfg.sharing.upload_token = upload_token
    daemon = WindowsDaemon(cfg, audio_factory=lambda a, m: (ToneSource(2, 440), ToneSource(1, 220)),
                           hotkeys=False)
    _run_daemon_thread(daemon)
    try:
        daemon.ready.wait(60)
        report["backend"] = daemon.recorder.name
        report["error"] = daemon.recorder.error
        time.sleep(seconds + 2)
        future = asyncio.run_coroutine_threadsafe(daemon.recorder.save_clip(seconds), daemon.loop)
        path = future.result(120)
        report["clip"] = str(path) if path else None
        report["clip_error"] = daemon.recorder.last_clip_error
        if path:
            meta = asyncio.run_coroutine_threadsafe(probe_media(path), daemon.loop).result(60)
            report["probe"] = meta
            import urllib.request
            status = json.loads(urllib.request.urlopen(daemon.url() + "api/status", timeout=10).read())
            report["status_backend"] = status.get("backend")
            clips = json.loads(urllib.request.urlopen(daemon.url() + "api/clips", timeout=10).read())
            report["library"] = len(clips if isinstance(clips, list) else clips.get("clips", []))
            report["ok"] = bool(meta and meta.get("duration", 0) >= seconds - 1 and report["library"])
            if upload_url:
                link = asyncio.run_coroutine_threadsafe(
                    daemon.share.uploads.ensure(path.stem), daemon.loop).result(300)
                report["upload"] = link
                report["ok"] = report["ok"] and link.startswith(upload_url)
        report["ffmpeg"] = daemon.recorder.last_output()[-1500:]
    except Exception as exc:
        log.exception("Self-test failed")
        report["exception"] = repr(exc)
    finally:
        daemon.stop()
        time.sleep(2)
        out.write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
    return 0 if report["ok"] else 1


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="Vice")
    parser.add_argument("--background", action="store_true")
    parser.add_argument("--debug", action="store_true")
    parser.add_argument("--selftest", metavar="REPORT")
    parser.add_argument("--seconds", type=int, default=5)
    parser.add_argument("--upload-url", default="")
    parser.add_argument("--upload-token", default="")
    args = parser.parse_args(argv)

    prepare_process()
    setup_logging(args.debug)
    log.info("Vice %s for Windows starting", __version__)

    if args.selftest:
        return selftest(Path(args.selftest), args.seconds, args.upload_url, args.upload_token)

    kernel32 = ctypes.windll.kernel32
    kernel32.CreateMutexW(None, False, MUTEX_NAME)
    if kernel32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
        event = kernel32.OpenEventW(0x0002, False, SHOW_EVENT)  # EVENT_MODIFY_STATE
        if event:
            kernel32.SetEvent(event)
        return 0

    daemon = WindowsDaemon(load_windows_config())
    _run_daemon_thread(daemon)
    WindowsApp(daemon, args.background).run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
