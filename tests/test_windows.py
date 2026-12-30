"""The Windows build: hotkeys, game names, and the recorder's whole pipeline.

The recorder runs here with ffmpeg's test picture instead of the screen and
generated sound instead of the devices, so this runs on Linux and in the
Windows workflow alike.
"""

import asyncio
import json
import math
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

try:
    import _sandbox  # noqa: F401
except ModuleNotFoundError:
    from tests import _sandbox  # noqa: F401

from vice.config import Config, RecordingConfig

try:
    import numpy
except ModuleNotFoundError:
    numpy = None

HAS_FFMPEG = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))


class HotkeyTests(unittest.TestCase):
    def test_combos(self) -> None:
        from vice.windows_app import parse_combo
        self.assertEqual(parse_combo("KEY_F9"), (0, 0x78))
        self.assertEqual(parse_combo("KEY_LEFTCTRL+KEY_LEFTSHIFT+KEY_S"), (0x2 | 0x4, ord("S")))
        self.assertEqual(parse_combo("KEY_RIGHTALT+KEY_KP5"), (0x1, 0x65))
        for bad in ("", "KEY_LEFTCTRL", "KEY_F9+KEY_F10", "KEY_NOPE"):
            self.assertIsNone(parse_combo(bad), bad)

    def test_every_key_the_ui_can_record_is_known(self) -> None:
        from vice.windows_app import _VK
        source = (Path(__file__).parent.parent / "ui-src" / "lib" / "hotkeyCapture.ts").read_text()
        import re
        for name in re.findall(r"'(KEY_[A-Z0-9]+)'", source):
            if name not in ("KEY_LEFTCTRL", "KEY_LEFTALT", "KEY_LEFTSHIFT", "KEY_LEFTMETA"):
                self.assertIn(name, _VK, name)


class GameTests(unittest.TestCase):
    def test_games(self) -> None:
        from vice.windows_app import match_game
        self.assertEqual(match_game("cs2", "Counter-Strike 2", []), "Counter-Strike 2")
        self.assertEqual(match_game("RobloxPlayerBeta", "Roblox", []), "Roblox")
        self.assertEqual(match_game("mygame", "x", [("Mine", ["mygame"])]), "Mine")
        self.assertIsNone(match_game("explorer", "Downloads", []))


class SegmentTests(unittest.TestCase):
    def test_picking(self) -> None:
        from vice.win_recorder import pick_segments
        segs = [(f"seg{i:05d}.ts", float(i), float(i + 1)) for i in range(10)]
        self.assertEqual(pick_segments(segs, 3), ["seg00007.ts", "seg00008.ts", "seg00009.ts"])
        segs.append(("seg00010.ts", 10.0, math.inf))
        self.assertEqual(pick_segments(segs, 2), ["seg00009.ts", "seg00010.ts"])
        self.assertEqual(pick_segments([], 5), [])

    def test_plans(self) -> None:
        from vice.win_recorder import plans_for
        rc = RecordingConfig()
        labels = [p.label for p in plans_for(rc, {"h264_nvenc", "h264_qsv", "libx264"})]
        self.assertEqual(labels, ["ddagrab + h264_nvenc", "ddagrab + h264_nvenc (via memory)",
                                  "ddagrab + h264_qsv", "ddagrab + libx264", "gdigrab + libx264"])
        rc.encoder = "h264_qsv"
        self.assertEqual(plans_for(rc, {"h264_nvenc", "h264_qsv"})[0].encoder, "h264_qsv")


@unittest.skipUnless(HAS_FFMPEG and numpy is not None, "ffmpeg or numpy missing")
class RecorderTests(unittest.IsolatedAsyncioTestCase):
    async def record(self, rc_changes: dict, mic_source, seconds: int = 4) -> tuple[Path, list]:
        from vice.win_recorder import ToneSource, WindowsRecorder
        tmp = Path(tempfile.mkdtemp(prefix="vice-win-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        cfg = Config()
        cfg.output.directory = str(tmp / "clips")
        cfg.recording.buffer_duration = 15
        for name, value in rc_changes.items():
            setattr(cfg.recording, name, value)
        recorder = WindowsRecorder(cfg, tmp / "buffer", test_source="testsrc2=size=320x180:rate=30",
                                   audio_factory=lambda a, m: (ToneSource(2, 440) if a else None,
                                                               mic_source if m else None))
        saved = []
        recorder.on_clip_saved(saved.append)
        await recorder.start()
        self.assertTrue(recorder.is_healthy(), recorder.error)
        await asyncio.sleep(seconds + 2)
        path = await recorder.save_clip(seconds)
        await recorder.stop()
        self.assertIsNotNone(path, recorder.last_clip_error)
        self.assertEqual(saved, [path])
        out = subprocess.run(["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json",
                              str(path)], capture_output=True, text=True, check=True).stdout
        info = json.loads(out)
        return path, info

    async def test_a_clip_has_picture_and_sound_of_the_right_length(self) -> None:
        from vice.win_recorder import ToneSource
        path, info = await self.record({"capture_microphone": True}, ToneSource(1, 220))
        kinds = [s["codec_type"] for s in info["streams"]]
        self.assertEqual(kinds, ["video", "audio"])
        self.assertEqual(info["streams"][1]["codec_name"], "aac")
        self.assertGreaterEqual(float(info["format"]["duration"]), 4)
        self.assertLess(float(info["format"]["duration"]), 6.5)

    async def test_no_sound_at_all(self) -> None:
        path, info = await self.record({"capture_audio": False, "capture_microphone": False}, None)
        self.assertEqual([s["codec_type"] for s in info["streams"]], ["video"])

    async def test_the_noise_filter_cleans_the_microphone(self) -> None:
        from vice.win_recorder import AudioSource

        class Noise(AudioSource):
            def run(self) -> None:
                rng = numpy.random.default_rng(1)
                started, made = time.monotonic(), 0
                while not self._stop.is_set():
                    due = int((time.monotonic() - started) * 48000) - made
                    if due > 0:
                        self.push(rng.normal(0, 0.05, (due, 1)))
                        made += due
                    time.sleep(0.005)

        def loudness(path: Path) -> float:
            err = subprocess.run(["ffmpeg", "-hide_banner", "-i", str(path), "-af",
                                  "atrim=1,highpass=f=2000,volumedetect", "-f", "null", "-"],
                                 capture_output=True, text=True).stderr
            return float(err.split("mean_volume:")[1].split(" dB")[0])

        common = {"capture_audio": False, "capture_microphone": True}
        noisy, _ = await self.record({**common, "microphone_denoise": "off"}, Noise(1))
        clean, _ = await self.record({**common, "microphone_denoise": "high"}, Noise(1))
        self.assertLess(loudness(clean), loudness(noisy) - 15)


if __name__ == "__main__":
    unittest.main()


class SoundcardPatchTests(unittest.TestCase):
    def test_falls_back_to_float_when_mix_format_is_pcm(self):
        import sys
        import types
        from vice import win_recorder

        calls = {}

        class FakeFFI:
            NULL = None

            def new(self, kind, data):
                return bytes(data)

            def cast(self, kind, data):
                return data

        class Vtbl:
            def Initialize(self, ptr, mode, flags, duration, period, fmt, guid):
                calls["fmt"], calls["flags"] = fmt, flags
                return 0

        class Client:
            def __init__(self, *args, **kwargs):
                raise AssertionError

            deviceperiod = (0.01, 0.003)

        vt = types.SimpleNamespace(lpVtbl=Vtbl())
        mf = types.SimpleNamespace(
            _AudioClient=Client, _ffi=FakeFFI(),
            _ole32=types.SimpleNamespace(AUDCLNT_SHAREMODE_SHARED=0, AUDCLNT_SHAREMODE_EXCLUSIVE=1),
            _com=types.SimpleNamespace(check_error=lambda hr: None))
        pkg = types.ModuleType("soundcard")
        pkg.mediafoundation = mf
        saved = {k: sys.modules.get(k) for k in ("soundcard", "soundcard.mediafoundation")}
        sys.modules["soundcard"], sys.modules["soundcard.mediafoundation"] = pkg, mf
        try:
            win_recorder._patch_soundcard()
            client = Client.__new__(Client)
            Client.__init__(client, [[vt]], 48000, 1, None, False)
        finally:
            for k, v in saved.items():
                if v is None:
                    sys.modules.pop(k, None)
                else:
                    sys.modules[k] = v
        self.assertEqual(len(calls["fmt"]), 40)
        self.assertEqual(calls["fmt"][:2], b"\xfe\xff")
        self.assertEqual(client.samplerate, 48000)
        self.assertFalse(calls["flags"] & 0x00020000)


class ShareTokenTests(unittest.TestCase):
    def test_tokens_save_without_fchmod(self):
        import os
        import tempfile
        from pathlib import Path
        from unittest import mock
        from vice import share

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "share_tokens.json"
            saved = getattr(os, "fchmod", None)
            with mock.patch.object(share, "SHARE_TOKENS_PATH", path):
                if saved is not None:
                    del os.fchmod
                try:
                    share._save_share_tokens({"a": "b"})
                finally:
                    if saved is not None:
                        os.fchmod = saved
            self.assertEqual(path.read_text(), '{"a": "b"}')


class FrameTests(unittest.TestCase):
    def test_resize_keeps_the_opposite_edge(self):
        from vice.win_frame import resized
        start = (100, 100, 1000, 700)
        self.assertEqual(resized(start, "se", 50, 20, 900, 600), (100, 100, 1050, 720))
        self.assertEqual(resized(start, "w", -30, 0, 900, 600), (70, 100, 1030, 700))
        self.assertEqual(resized(start, "n", 0, 40, 900, 600), (100, 140, 1000, 660))
        # never below the minimum, and the right edge stays put
        x, y, w, h = resized(start, "nw", 500, 500, 900, 600)
        self.assertEqual((w, h), (900, 600))
        self.assertEqual((x + w, y + h), (1100, 800))


class GpuPathTests(unittest.TestCase):
    def _rc(self, resolution):
        from vice.config import Config
        rc = Config().recording
        rc.resolution = resolution
        rc.encoder = "auto"
        return rc

    def test_scaled_recording_stays_on_the_gpu(self):
        from vice.win_recorder import plans_for, record_command
        from pathlib import Path
        rc = self._rc("1280x720")
        plans = plans_for(rc, {"h264_nvenc", "libx264"}, filters={"scale_d3d11"})
        self.assertEqual([p.label for p in plans][:3], [
            "ddagrab + h264_nvenc (scaled on the GPU)", "ddagrab + h264_nvenc (full size)",
            "ddagrab + h264_nvenc (via memory)"])
        graph = record_command(plans[0], rc, 0, Path("."), 10, False, False)
        graph = graph[graph.index("-filter_complex") + 1]
        self.assertIn("scale_d3d11=width=1280:height=720:format=nv12", graph)
        self.assertNotIn("hwdownload", graph)
        full = record_command(plans[1], rc, 0, Path("."), 10, False, False)
        full = full[full.index("-filter_complex") + 1]
        self.assertNotIn("hwdownload", full)
        self.assertNotIn("scale", full.replace("setpts", ""))

    def test_without_the_gpu_scaler_full_size_comes_first(self):
        from vice.win_recorder import plans_for
        plans = plans_for(self._rc("1280x720"), {"h264_nvenc"}, filters=set())
        self.assertEqual(plans[0].label, "ddagrab + h264_nvenc (full size)")

    def test_native_size_needs_no_scaler(self):
        from vice.win_recorder import plans_for
        plans = plans_for(self._rc(""), {"h264_nvenc"}, filters={"scale_d3d11"})
        self.assertEqual(plans[0].label, "ddagrab + h264_nvenc")


class CushionTests(unittest.TestCase):
    def test_late_blocks_are_not_replaced_by_silence(self):
        """A device that hands over its sound in late bursts still ends up
        with no gaps, because the clock writes behind real time."""
        import time
        import numpy as np
        from vice import win_recorder as wr

        class Bursty(wr.AudioSource):
            def run(self):
                block = np.full((wr.RATE // 10, 1), 0.5, dtype=np.float32)
                while not self._stop.is_set():
                    time.sleep(0.1)
                    self.push(block)  # 100 ms at a time, late

        class Sink:
            def __init__(self):
                self.data = bytearray()

            def write(self, b):
                self.data += b

            def flush(self):
                pass

        src = Bursty(1)
        src.start()
        clock = wr.AudioClock(None, src)
        clock.cushion = 0.25
        sink = Sink()
        clock.attach(sink)
        clock.start()
        time.sleep(1.6)
        clock.stop()
        src.stop()
        mic = np.frombuffer(bytes(sink.data), dtype="<i2").reshape(-1, wr.CHANNELS)[:, 2]
        self.assertGreater(len(mic), wr.RATE)
        self.assertEqual(int((mic[wr.RATE // 20:] == 0).sum()), 0)
