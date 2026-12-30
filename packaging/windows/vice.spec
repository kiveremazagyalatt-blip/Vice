# PyInstaller build of Vice.exe. Run from the repository root:
#   pyinstaller packaging/windows/vice.spec
# with ffmpeg.exe and ffprobe.exe in build/ffmpeg.
from pathlib import Path

from PyInstaller.utils.hooks import collect_data_files, collect_submodules

root = Path(SPECPATH).parent.parent
datas = [(str(root / "vice" / name), f"vice/{name}") for name in ("ui", "data", "sounds", "fonts")]
datas += [(str(root / "packaging" / "windows" / "vice.ico"), ".")]
datas += [(str(root / "build" / "ffmpeg" / exe), "ffmpeg") for exe in ("ffmpeg.exe", "ffprobe.exe")]
datas += collect_data_files("soundcard")

hidden = collect_submodules("vice") + ["pystray._win32", "soundcard.mediafoundation"]
linux_only = ["vice.hotkey", "vice.key_overlay", "vice.overlay_host", "vice.tray", "vice.app",
              "vice.main", "vice.voice", "vice.gsr_install"]
hidden = [m for m in hidden if m not in linux_only]

a = Analysis(
    [str(root / "packaging" / "windows" / "vice_windows.py")],
    pathex=[str(root)],
    datas=datas,
    hiddenimports=hidden,
    excludes=["evdev", "tkinter", "PyQt5", "PyQt6", "PySide6", "gi", "vosk"] + linux_only,
    noarchive=False,
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz, a.scripts, [],
    exclude_binaries=True,
    name="Vice",
    icon=str(root / "packaging" / "windows" / "vice.ico"),
    console=False,
    version=None,
)
coll = COLLECT(exe, a.binaries, a.datas, name="Vice")
