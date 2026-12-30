"""The Windows recorder: a replay buffer made of one-second pieces on disk.

One ffmpeg process captures the screen (Desktop Duplication, or GDI where
that is refused), encodes it on the GPU where it can, and writes it as a
rolling ring of short MPEG-TS segments. Saving a clip joins the newest
segments into an MP4 without encoding anything again, which is why it takes
a moment and costs no frames in the game.

The sound does not come from ffmpeg, which cannot record what the speakers
play on Windows. Vice records the speakers and the microphone itself and
feeds them to ffmpeg's stdin as one three-channel stream (desktop left,
desktop right, microphone). That stream is the clock: it carries exactly 48000
samples for every second since it started, padding silence while a device
has nothing, so a sample's place in it says when it happened. The picture is
put on the same clock by its first frame, which is stamped with the wall
clock when it arrives. Everything after that keeps ffmpeg's own timing.

The parts here that are not Windows API calls run on Linux too, which is how
the tests drive the whole pipeline with a test picture and test tones.
"""

from __future__ import annotations

import asyncio
import csv
import logging
import math
import shutil
import subprocess
import sys
import struct
import threading
import time
from collections import deque
from pathlib import Path
from typing import Callable, Optional

from .config import Config
from .media import probe_media_detailed
from .recorder import Recorder, _denoise_filter, _next_clip_path, filename_tag
from .runtime import resolve_path

log = logging.getLogger("vice.win_recorder")

RATE = 48000
CHANNELS = 3          # desktop left, desktop right, microphone
SEGMENT_SECONDS = 1
_TICK = 0.01
# The clock writes this far behind real time. A device that delivers a block
# late, because the game had every core busy for a moment, then still has
# its sound in by the time it is written, instead of the gap being filled
# with silence. The picture is unaffected: both are timed from the moment the
# sound was captured, not from when it reached ffmpeg.
_CUSHION = 0.25
# How far a device may run ahead of the clock before its oldest sound is
# dropped. Devices run on their own crystal, so they drift a little.
_MAX_LAG = int(RATE * (_CUSHION + 0.35))
_BLOCK = RATE // 50  # 20 ms per read from the device
NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0
ABOVE_NORMAL = 0x00008000 if sys.platform == "win32" else 0


def boost_thread(task: str = "Pro Audio") -> None:
    """Ask Windows to schedule this thread like an audio thread (MMCSS), so a
    game holding every core does not starve it. Does nothing elsewhere."""
    if sys.platform != "win32":
        return
    try:
        import ctypes
        from ctypes import wintypes
        avrt = ctypes.WinDLL("avrt")
        index = wintypes.DWORD(0)
        avrt.AvSetMmThreadCharacteristicsW.restype = wintypes.HANDLE
        handle = avrt.AvSetMmThreadCharacteristicsW(task, ctypes.byref(index))
        if handle:
            avrt.AvSetMmThreadPriority(handle, 1)  # AVRT_PRIORITY_HIGH
    except Exception as exc:
        log.debug("Could not raise the thread's priority: %s", exc)


# ── sound ────────────────────────────────────────────────────────────────────

class AudioSource:
    """A device feeding one or two channels into the mix. Subclasses fill
    *self._buffer* with float frames from their own thread."""

    def __init__(self, channels: int) -> None:
        self.channels = channels
        self._chunks: deque = deque()
        self._held = 0
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self.error = ""

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run_guarded, daemon=True,
                                        name=type(self).__name__)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _run_guarded(self) -> None:
        try:
            self.run()
        except Exception as exc:  # a device that is gone is silence, not a crash
            self.error = str(exc) or type(exc).__name__
            log.warning("%s stopped: %s", type(self).__name__, self.error)

    def run(self) -> None:
        raise NotImplementedError

    def push(self, frames) -> None:
        import numpy as np
        frames = np.asarray(frames, dtype=np.float32).reshape(-1, self.channels)
        with self._lock:
            self._chunks.append(frames)
            self._held += len(frames)
            while self._held > _MAX_LAG and len(self._chunks) > 1:
                self._held -= len(self._chunks.popleft())

    def drain(self) -> None:
        """Forget what is buffered, which belongs to the time before now."""
        with self._lock:
            self._chunks.clear()
            self._held = 0

    def take(self, count: int):
        """Exactly *count* frames: what arrived, then silence."""
        import numpy as np
        out = np.zeros((count, self.channels), dtype=np.float32)
        filled = 0
        with self._lock:
            while filled < count and self._chunks:
                chunk = self._chunks[0]
                n = min(count - filled, len(chunk))
                out[filled:filled + n] = chunk[:n]
                filled += n
                self._held -= n
                if n == len(chunk):
                    self._chunks.popleft()
                else:
                    self._chunks[0] = chunk[n:]
        return out


class ToneSource(AudioSource):
    """A test tone at real time, for the tests and for `vice-windows selftest`
    on machines without sound devices."""

    def __init__(self, channels: int, freq: float, level: float = 0.2) -> None:
        super().__init__(channels)
        self.freq, self.level, self._n = freq, level, 0

    def run(self) -> None:
        import numpy as np
        started = time.monotonic()
        while not self._stop.is_set():
            due = int((time.monotonic() - started) * RATE) - self._n
            if due > 0:
                t = (np.arange(self._n, self._n + due) / RATE)[:, None]
                self.push(np.repeat(np.sin(2 * np.pi * self.freq * t) * self.level, self.channels, 1))
                self._n += due
            time.sleep(0.005)


_soundcard = None
_soundcard_lock = threading.Lock()


def _float_format(channels: int, samplerate: int) -> bytes:
    """A WAVEFORMATEXTENSIBLE asking for 32-bit float, byte for byte.

    soundcard's own struct is laid out with padding the real one has not,
    so the bytes are written here instead of through it.
    """
    mask = {1: 0x4, 2: 0x3}.get(channels, (1 << channels) - 1)
    return (struct.pack("<HHIIHHH", 0xFFFE, channels, samplerate, samplerate * channels * 4,
                        channels * 4, 32, 22)
            + struct.pack("<HI", 32, mask)
            + struct.pack("<IHH", 3, 0, 0x10) + bytes([0x80, 0, 0, 0xAA, 0, 0x38, 0x9B, 0x71]))


def _patch_soundcard() -> None:
    """Let soundcard open devices whose shared format is not 32-bit float.

    soundcard asserts that a device's mix format is extensible float, and
    many microphones report 16-bit PCM instead. Windows converts for us
    anyway (AUTOCONVERTPCM), so on such a device we ask for float directly.
    """
    try:
        from soundcard import mediafoundation as mf
    except Exception:
        return
    client = getattr(mf, "_AudioClient", None)
    if client is None or getattr(client, "_vice_patched", False):
        return
    original = client.__init__

    def init(self, ptr, samplerate, channels, blocksize, isloopback, exclusive_mode=False):
        try:
            return original(self, ptr, samplerate, channels, blocksize, isloopback, exclusive_mode)
        except AssertionError:
            pass
        self._ptr = ptr
        self.channelmap = list(range(channels)) if isinstance(channels, int) else list(channels)
        if blocksize is None:
            blocksize = self.deviceperiod[0] * samplerate
        count = len(set(self.channelmap))
        raw = mf._ffi.new("char[]", _float_format(count, int(samplerate)))
        fmt = mf._ffi.cast("WAVEFORMATEXTENSIBLE*", raw)
        sharemode = (mf._ole32.AUDCLNT_SHAREMODE_EXCLUSIVE if exclusive_mode
                     else mf._ole32.AUDCLNT_SHAREMODE_SHARED)
        flags = 0x00100000 | 0x80000000 | 0x08000000 | 0x00080000
        if isloopback:
            flags |= 0x00020000
        duration = int(blocksize / samplerate * 10_000_000)
        hr = self._ptr[0][0].lpVtbl.Initialize(self._ptr[0], sharemode, flags, duration, 0, fmt,
                                               mf._ffi.NULL)
        mf._com.check_error(hr)
        self.samplerate = samplerate
        self._idle_start_time = None

    client.__init__ = init
    client._vice_patched = True


def soundcard_module():
    """soundcard, imported once on a thread of its own that never ends.

    Its import joins COM's multithreaded apartment and fails if the thread
    already joined COM, and two threads importing it at once see it half
    done. The thread staying alive keeps the apartment open for the device
    threads, which then use it without joining themselves. The window's
    thread needs the other kind of apartment, so it must not be this one.
    """
    global _soundcard
    with _soundcard_lock:
        if _soundcard is None:
            done = threading.Event()
            failure: list[BaseException] = []

            def keeper() -> None:
                global _soundcard
                try:
                    import soundcard
                    _patch_soundcard()
                    _soundcard = soundcard
                except BaseException as exc:
                    failure.append(exc)
                done.set()
                threading.Event().wait()  # keep COM alive

            threading.Thread(target=keeper, daemon=True, name="SoundcardCOM").start()
            done.wait(20)
            if failure:
                raise failure[0]
            if _soundcard is None:
                raise RuntimeError("The sound system did not start")
        return _soundcard


class DeviceSource(AudioSource):
    """The speakers (loopback) or a microphone, through WASAPI.

    Follows the default device: plugging in a headset moves the recording to
    it within a couple of seconds, the way the rest of Windows behaves.
    """

    def __init__(self, loopback: bool, name: str = "") -> None:
        super().__init__(2 if loopback else 1)
        self.loopback, self.name = loopback, name

    def _device(self, sc):
        if self.loopback:
            speaker = sc.default_speaker()
            return sc.get_microphone(id=str(speaker.name), include_loopback=True), speaker.name
        if self.name:
            for mic in sc.all_microphones():
                if self.name.lower() in mic.name.lower():
                    return mic, mic.name
            log.warning("Microphone %r not found, using the default one", self.name)
        mic = sc.default_microphone()
        return mic, mic.name

    def run(self) -> None:
        sc = soundcard_module()
        boost_thread()
        while not self._stop.is_set():
            try:
                device, label = self._device(sc)
                log.info("Recording %s from %s", "desktop sound" if self.loopback else "the microphone", label)
                checked = time.monotonic()
                with device.recorder(samplerate=RATE, channels=self.channels, blocksize=_BLOCK * 2) as rec:
                    while not self._stop.is_set():
                        self.push(rec.record(numframes=_BLOCK))
                        if time.monotonic() - checked > 2:
                            checked = time.monotonic()
                            if self._device(sc)[1] != label:
                                log.info("The default %s changed", "speaker" if self.loopback else "microphone")
                                break
                self.error = ""
            except Exception as exc:
                self.error = str(exc) or type(exc).__name__
                log.warning("Sound device failed, trying again: %s", self.error)
                self._stop.wait(2)


class AudioClock:
    """Writes the three-channel stream to ffmpeg at exactly the real rate.

    *started_at* is the wall clock, in microseconds, of the stream's first
    sample, which is what the picture's timestamps are measured from.
    """

    def __init__(self, desktop: Optional[AudioSource], mic: Optional[AudioSource]) -> None:
        self.desktop, self.mic = desktop, mic
        self.started_at = 0
        self._sinks: list = []
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        # Test sources make their sound on time, so they need no cushion.
        real = any(isinstance(s, DeviceSource) for s in (desktop, mic))
        self.cushion = _CUSHION if real else 0.0

    def start(self) -> None:
        """Start the clock. The sources are started by their owner, because
        they outlive any one ffmpeg."""
        for source in (self.desktop, self.mic):
            if source:
                source.drain()
        self.started_at = time.time_ns() // 1000
        self._origin = time.monotonic()
        self._thread = threading.Thread(target=self._run, daemon=True, name="AudioClock")
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=2)

    def attach(self, sink) -> None:
        with self._lock:
            self._sinks.append(sink)

    def detach(self, sink) -> None:
        with self._lock:
            if sink in self._sinks:
                self._sinks.remove(sink)

    def _run(self) -> None:
        import numpy as np
        boost_thread()
        written = 0
        while not self._stop.is_set():
            due = int((time.monotonic() - self._origin - self.cushion) * RATE) - written
            if due > 0:
                frame = np.zeros((due, CHANNELS), dtype=np.float32)
                if self.desktop:
                    frame[:, 0:2] = self.desktop.take(due)
                if self.mic:
                    frame[:, 2:3] = self.mic.take(due)
                data = (np.clip(frame, -1, 1) * 32767).astype("<i2").tobytes()
                written += due
                with self._lock:
                    sinks = list(self._sinks)
                for sink in sinks:
                    try:
                        sink.write(data)
                        sink.flush()
                    except (OSError, ValueError):
                        self.detach(sink)  # ffmpeg is gone; the recorder restarts it
            self._stop.wait(_TICK)


# ── ffmpeg ───────────────────────────────────────────────────────────────────

def ffmpeg_path() -> str:
    return shutil.which("ffmpeg") or "ffmpeg"


def available_encoders() -> set[str]:
    try:
        out = subprocess.run([ffmpeg_path(), "-hide_banner", "-encoders"], capture_output=True,
                             text=True, timeout=10, creationflags=NO_WINDOW).stdout
    except (OSError, subprocess.TimeoutExpired):
        return set()
    return {line.split()[1] for line in out.splitlines() if line.startswith(" V")}


def first_frame_clock(started_at: int) -> str:
    """setpts expression putting the first frame at its arrival on the wall
    clock, measured from the sound's first sample, and keeping the source's
    own spacing after it. Register 0 holds the offset from then on."""
    us = "PTS*TB*1000000"
    return (f"setpts='({us}+if(eq(N\\,0)\\,st(0\\,RTCTIME-{started_at}-{us})\\,ld(0)))"
            f"/(TB*1000000)'")


class Plan:
    """One way to record: where the picture comes from and what encodes it."""

    def __init__(self, capture: str, encoder: str, download: bool = False,
                 gpu_scale: bool = False, full_size: bool = False) -> None:
        self.capture, self.encoder = capture, encoder
        # Hand the encoder ordinary frames instead of the GPU's own. Slower,
        # but it works where a driver cannot share the captured texture.
        self.download = download
        # Resize on the GPU (scale_d3d11), so the picture never leaves it.
        self.gpu_scale = gpu_scale
        # Record at the screen's own size rather than copy every frame off
        # the GPU to resize it, when resizing on the GPU is not possible.
        self.full_size = full_size

    @property
    def label(self) -> str:
        extra = (" (via memory)" if self.download else " (scaled on the GPU)" if self.gpu_scale
                 else " (full size)" if self.full_size else "")
        return f"{self.capture} + {self.encoder}{extra}"

    @property
    def on_gpu(self) -> bool:
        return self.encoder not in ("libx264", "libx265")

    def __repr__(self) -> str:
        return f"Plan({self.label})"


def available_filters() -> set[str]:
    try:
        out = subprocess.run([ffmpeg_path(), "-hide_banner", "-filters"], capture_output=True,
                             text=True, timeout=10, creationflags=NO_WINDOW).stdout
    except (OSError, subprocess.TimeoutExpired):
        return set()
    names = set()
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 2 and len(parts[0]) <= 3 and not parts[0].startswith("="):
            names.add(parts[1])
    return names


def plans_for(rc, encoders: set[str], test_source: str = "",
              filters: Optional[set[str]] = None) -> list[Plan]:
    """Every way worth trying, best first.

    The picture stays on the GPU wherever it can: copying every frame of a
    1080p desktop back to system memory, sixty times a second, stalls the
    GPU the game is drawing on and costs both of them frames.
    """
    if test_source:
        return [Plan("test", "libx264")]
    wanted = (rc.encoder or "auto").strip()
    order = ["h264_nvenc", "h264_amf", "h264_qsv"]
    if wanted not in ("auto", "copy", ""):
        order = [wanted] + [e for e in order if e != wanted]
    gpu = [e for e in order if e in encoders and not e.startswith("lib")]
    cpu = "libx265" if wanted == "libx265" and "libx265" in encoders else "libx264"
    sized = _size(rc) is not None
    can_scale = "scale_d3d11" in (filters or set())
    plans = []
    for e in gpu:
        if e == "h264_qsv":  # QSV is given ordinary frames anyway
            plans.append(Plan("ddagrab", e))
            continue
        if sized and can_scale:
            plans.append(Plan("ddagrab", e, gpu_scale=True))
        plans.append(Plan("ddagrab", e, full_size=sized))
        plans.append(Plan("ddagrab", e, download=True))
    plans += [Plan("ddagrab", cpu), Plan("gdigrab", cpu)]
    return plans


def _size(rc) -> Optional[tuple[int, int]]:
    try:
        w, h = (int(x) for x in str(rc.resolution or "").lower().split("x"))
        return (w - w % 2, h - h % 2) if w > 0 and h > 0 else None
    except ValueError:
        return None


def _display_index(rc) -> int:
    try:
        return max(0, int(str(rc.display or "0").strip()))
    except ValueError:
        return 0


def record_command(plan: Plan, rc, started_at: int, segment_dir: Path, wrap: int,
                   audio: bool, mic: bool, test_source: str = "") -> list[str]:
    """The ffmpeg command for *plan*, writing segments into *segment_dir*."""
    fps = max(10, min(int(rc.fps or 60), 240))
    quality = max(10, min(int(rc.crf or 23), 40))
    size = _size(rc)
    cmd = [ffmpeg_path(), "-hide_banner", "-loglevel", "warning", "-nostats", "-copyts"]

    if plan.capture == "test":
        cmd += ["-f", "lavfi", "-i", f"{test_source},realtime"]
    elif plan.capture == "ddagrab":
        cmd += ["-f", "lavfi", "-i",
                f"ddagrab=output_idx={_display_index(rc)}:framerate={fps}:draw_mouse=1"]
    else:
        cmd += ["-f", "gdigrab", "-framerate", str(fps), "-draw_mouse", "1", "-i", "desktop"]

    if audio or mic:
        # No -thread_queue_size: current ffmpeg gives every input its own
        # thread and takes that option for outputs only.
        cmd += ["-f", "s16le", "-ar", str(RATE),
                "-ac", str(CHANNELS), "-i", "pipe:0"]

    # The picture: onto the shared clock, then whatever the encoder wants.
    chain = [first_frame_clock(started_at)]
    on_d3d = plan.capture == "ddagrab"
    if plan.full_size or plan.gpu_scale:
        size = None if plan.full_size else size
    if on_d3d and plan.gpu_scale and size:
        # Resized and converted to the encoder's own format on the GPU.
        chain.append(f"scale_d3d11=width={size[0]}:height={size[1]}:format=nv12")
        size = None
    elif on_d3d and (size or plan.download or plan.encoder in ("h264_qsv", "libx264", "libx265")):
        chain += ["hwdownload", "format=bgra"]
        on_d3d = False
    if size:
        # Only reached on the CPU paths. Bilinear is plenty for a clip and
        # several times cheaper than bicubic at 60 fps.
        chain.append(f"scale={size[0]}:{size[1]}:flags=fast_bilinear")
    if not on_d3d:
        chain.append("format=nv12" if plan.on_gpu else "format=yuv420p")
    graph = [f"[0:v]{','.join(chain)}[v]"]

    # The sound: desktop and microphone out of the three channels, the
    # microphone cleaned up on the way, then one track, since that is what
    # Discord and browsers play.
    if audio or mic:
        parts = []
        if audio and mic:
            graph.append("[1:a]asplit=2[da][ma]")
            desk_in, mic_in = "[da]", "[ma]"
        else:
            desk_in = mic_in = "[1:a]"
        if audio:
            graph.append(f"{desk_in}pan=stereo|c0=c0|c1=c1,volume={rc.desktop_volume:g}[desk]")
            parts.append("[desk]")
        if mic:
            level = str(getattr(rc, "microphone_denoise", "off") or "off")
            clean = _denoise_filter(level)
            graph.append(f"{mic_in}pan=mono|c0=c2" + (f",{clean}" if clean else "")
                         + f",volume={rc.microphone_volume:g},pan=stereo|c0=c0|c1=c0[mic]")
            parts.append("[mic]")
        if len(parts) == 2:
            graph.append("[desk][mic]amix=inputs=2:normalize=0:duration=first:dropout_transition=0[a]")
        else:
            graph.append(f"{parts[0]}anull[a]")

    cmd += ["-filter_complex", ";".join(graph), "-map", "[v]"]
    if audio or mic:
        cmd += ["-map", "[a]", "-c:a", "aac", "-b:a", "160k", "-ar", str(RATE)]

    cmd += ["-c:v", plan.encoder, "-g", str(fps),
            "-force_key_frames", f"expr:gte(t,n_forced*{SEGMENT_SECONDS})"]
    if plan.encoder.endswith("_nvenc"):
        cmd += ["-preset", "p4", "-tune", "hq", "-rc", "vbr", "-cq", str(quality), "-b:v", "0",
                "-maxrate", "60M", "-bufsize", "120M", "-bf", "0", "-forced-idr", "1"]
    elif plan.encoder.endswith("_amf"):
        cmd += ["-usage", "lowlatency", "-quality", "speed", "-rc", "cqp",
                "-qp_i", str(quality), "-qp_p", str(quality), "-bf", "0"]
    elif plan.encoder.endswith("_qsv"):
        cmd += ["-preset", "veryfast", "-global_quality", str(quality), "-look_ahead", "0", "-bf", "0"]
    else:
        cmd += ["-preset", "ultrafast", "-crf", str(quality), "-bf", "0"]

    cmd += ["-f", "segment", "-segment_time", str(SEGMENT_SECONDS), "-segment_format", "mpegts",
            "-segment_wrap", str(wrap), "-segment_list", "segments.csv",
            "-segment_list_type", "csv", "-segment_list_size", str(wrap),
            "-reset_timestamps", "0", "-max_muxing_queue_size", "4096",
            str(segment_dir / "seg%05d.ts")]
    return cmd


def read_segments(segment_dir: Path, wrap: int) -> list[tuple[str, float, float]]:
    """(file, start, end) of the finished segments, oldest first, followed by
    the one still being written, whose end is unknown (math.inf)."""
    listed: list[tuple[str, float, float]] = []
    for _ in range(5):  # ffmpeg rewrites the list after every segment
        try:
            with (segment_dir / "segments.csv").open(newline="") as fh:
                listed = [(row[0], float(row[1]), float(row[2])) for row in csv.reader(fh) if len(row) >= 3]
            if listed:
                break
        except (OSError, ValueError):
            pass
        time.sleep(0.05)
    if not listed:
        return []
    last = listed[-1]
    try:
        following = f"seg{(int(last[0][3:8]) + 1) % wrap:05d}.ts"
        newest = segment_dir / following
        if newest.stat().st_mtime >= (segment_dir / last[0]).stat().st_mtime and newest.stat().st_size:
            listed.append((following, last[2], math.inf))
    except (OSError, ValueError):
        pass
    return listed


def pick_segments(segments: list[tuple[str, float, float]], seconds: float) -> list[str]:
    """The newest segments that together hold at least *seconds*."""
    if not segments:
        return []
    end = segments[-1][1] + SEGMENT_SECONDS if math.isinf(segments[-1][2]) else segments[-1][2]
    # From the newest segment that starts early enough. Segments start on a
    # keyframe, so starting on one keeps the clip clean.
    first = 0
    for i, segment in enumerate(segments):
        if segment[1] <= end - seconds + 0.001:
            first = i
    return [s[0] for s in segments[first:]]


# ── the recorder ─────────────────────────────────────────────────────────────

class WindowsRecorder(Recorder):
    """Recorder for Windows. *test_source* replaces the screen with an ffmpeg
    test picture, and *audio_factory* the sound devices with test tones."""

    def __init__(self, cfg: Config, buffer_dir: Path, test_source: str = "",
                 audio_factory: Optional[Callable[[bool, bool], tuple]] = None) -> None:
        super().__init__(cfg)
        self.buffer_dir = buffer_dir
        self.test_source = test_source
        self._audio_factory = audio_factory or self._devices
        self._proc: Optional[subprocess.Popen] = None
        self._clock: Optional[AudioClock] = None
        self._sources: tuple = (None, None)
        self._filters: Optional[set[str]] = None
        self._log: deque[str] = deque(maxlen=40)
        self._watchdog: Optional[asyncio.Task] = None
        self._stopping = False
        self.plan: Optional[Plan] = None
        self.cpu_fallback = False
        self.cpu_fallback_reason: Optional[str] = None
        self.codec_fallback = False
        self.error = ""

    @property
    def name(self) -> str:
        return f"Windows ({self.plan.label})" if self.plan else "Windows"

    def last_output(self) -> str:
        return "\n".join(self._log)

    def is_healthy(self) -> bool:
        return bool(self._proc and self._proc.poll() is None)

    @staticmethod
    def _devices(audio: bool, mic: bool) -> tuple:
        return (DeviceSource(loopback=True) if audio else None,
                DeviceSource(loopback=False) if mic else None)

    def _wrap(self) -> int:
        return max(10, int(self.cfg.recording.buffer_duration or 120)) // SEGMENT_SECONDS + 4

    def _wants(self) -> tuple[bool, bool]:
        rc = self.cfg.recording
        return bool(rc.capture_audio), bool(rc.capture_microphone)

    # ── starting and stopping ──

    async def start(self) -> None:
        self._stopping = False
        await asyncio.to_thread(self._start_blocking)
        self._running = self.is_healthy()
        if self._watchdog is None or self._watchdog.done():
            self._watchdog = asyncio.create_task(self._watch())

    def _start_blocking(self) -> None:
        audio, mic = self._wants()
        if audio or mic:
            desk_src, mic_src = self._audio_factory(audio, mic)
            if mic and mic_src is not None and isinstance(mic_src, DeviceSource):
                wanted = str(self.cfg.recording.microphone_source or "")
                mic_src.name = wanted.split(":", 1)[1] if wanted.startswith("device:") else ""
            self._sources = (desk_src, mic_src)
            for source in self._sources:
                if source:
                    source.start()
        else:
            self._sources = (None, None)

        encoders = available_encoders()
        if self._filters is None:
            self._filters = available_filters()
        plans = plans_for(self.cfg.recording, encoders, self.test_source, self._filters)
        if self.plan and any(p.label == self.plan.label for p in plans):
            # The one that worked last time goes first, so a restart after a
            # settings change does not try the failing ones again.
            plans.sort(key=lambda p: p.label != self.plan.label)
        reasons = []
        for plan in plans:
            why = self._launch(plan, audio, mic)
            if not why:
                self.plan = plan
                self.error = ""
                self.cpu_fallback = not plan.on_gpu and plan.capture != "test"
                self.cpu_fallback_reason = ("; ".join(reasons) or None) if self.cpu_fallback else None
                log.info("Recording with %s", plan.label)
                return
            reasons.append(f"{plan.label}: {why}")
            log.warning("Could not record with %s: %s", plan.label, why)
        self.error = "Recording could not start. " + " | ".join(reasons[-3:])
        self._stop_sources()

    def _launch(self, plan: Plan, audio: bool, mic: bool) -> str:
        """Start ffmpeg with *plan*. Returns why it failed, or "" once the
        first segment is on disk."""
        shutil.rmtree(self.buffer_dir, ignore_errors=True)
        self.buffer_dir.mkdir(parents=True, exist_ok=True)
        # Every ffmpeg counts the sound from its own first sample, so every
        # ffmpeg gets a clock of its own. Reusing one after a failed attempt
        # would put the sound off by however long that attempt took.
        if self._clock:
            self._clock.stop()
        self._clock = AudioClock(*self._sources) if (audio or mic) else None
        if self._clock:
            self._clock.start()
        started_at = self._clock.started_at if self._clock else time.time_ns() // 1000
        cmd = record_command(plan, self.cfg.recording, started_at, self.buffer_dir, self._wrap(),
                             audio and self._clock is not None, mic and self._clock is not None,
                             self.test_source)
        log.debug("ffmpeg: %s", subprocess.list2cmdline(cmd))
        self._log.clear()
        proc = subprocess.Popen(cmd, cwd=self.buffer_dir,
                                stdin=subprocess.PIPE if self._clock else subprocess.DEVNULL,
                                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                                # A notch above normal: the game in front gets
                                # a boost from Windows, and without this the
                                # recorder is what loses when the CPU is full.
                                creationflags=NO_WINDOW | ABOVE_NORMAL)
        threading.Thread(target=self._drain, args=(proc,), daemon=True).start()
        if self._clock:
            self._clock.attach(proc.stdin)
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                time.sleep(0.2)  # let the log reader catch the last words
                break
            if (self.buffer_dir / "segments.csv").exists():
                self._proc = proc
                return ""
            time.sleep(0.1)
        if self._clock and proc.stdin:
            self._clock.detach(proc.stdin)
        self._kill(proc)
        lines = [l for l in self._log if l.strip()]
        if lines:
            log.warning("ffmpeg's output with %s:\n  %s", plan.label, "\n  ".join(lines[-25:]))
        # The first error is the cause; what follows is mostly its fallout.
        causes = [l for l in lines if "rror" in l or "ailed" in l or "nvalid" in l] or lines
        return " / ".join(causes[:3])[:600] if causes else "ffmpeg wrote nothing"

    def _drain(self, proc: subprocess.Popen) -> None:
        for raw in iter(proc.stderr.readline, b""):
            line = raw.decode(errors="replace").rstrip()
            if line:
                self._log.append(line)
                log.debug("ffmpeg: %s", line)

    @staticmethod
    def _kill(proc: subprocess.Popen) -> None:
        if proc.poll() is None:
            proc.kill()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass

    async def stop(self) -> None:
        self._stopping = True
        if self._watchdog:
            self._watchdog.cancel()
            self._watchdog = None
        await asyncio.to_thread(self._stop_blocking)
        self._running = False

    def _stop_blocking(self) -> None:
        if self._proc:
            if self._clock and self._proc.stdin:
                self._clock.detach(self._proc.stdin)
            self._kill(self._proc)
            self._proc = None
        if self._clock:
            self._clock.stop()
            self._clock = None
        self._stop_sources()

    def _stop_sources(self) -> None:
        if self._clock:
            self._clock.stop()
            self._clock = None
        for source in self._sources:
            if source:
                source.stop()
        self._sources = (None, None)

    async def _watch(self) -> None:
        """Start ffmpeg again when it dies, which a driver reset or leaving a
        fullscreen game can cause."""
        while not self._stopping:
            await asyncio.sleep(2)
            if self._stopping or self.is_healthy():
                continue
            log.warning("ffmpeg stopped, restarting it: %s", self.last_output().splitlines()[-1:] or "")
            await asyncio.to_thread(self._stop_blocking)
            await asyncio.to_thread(self._start_blocking)
            self._running = self.is_healthy()

    # ── clips ──

    async def save_clip(self, duration: Optional[int] = None) -> Optional[Path]:
        self.last_save_signal_at = time.monotonic()
        seconds = int(duration or self.cfg.recording.clip_duration or 30)
        if not self.is_healthy():
            self.last_clip_error = self.error or "Vice is not recording right now."
            return None
        # The segment being written holds up to the last second; giving it a
        # moment means the clip ends where the key was pressed.
        await asyncio.sleep(0.4)
        names = pick_segments(read_segments(self.buffer_dir, self._wrap()), seconds)
        if not names:
            self.last_clip_error = "Nothing has been recorded yet."
            return None
        out_dir = resolve_path(self.cfg.output.directory)
        out_dir.mkdir(parents=True, exist_ok=True)
        tag = await self._clip_tag()
        path = _next_clip_path(out_dir, "mp4", filename_tag(tag), self._clip_name_template())
        tmp = path.with_name(f".{path.stem}.part.mp4")
        ok, why = await asyncio.to_thread(self._join, names, tmp)
        if not ok:
            tmp.unlink(missing_ok=True)
            self.last_clip_error = f"Could not save the clip: {why}"
            log.warning(self.last_clip_error)
            return None
        tmp.replace(path)
        meta, why = await probe_media_detailed(path)
        if not meta:
            self.last_clip_error = f"The saved clip does not play: {why}"
            return None
        self._emit(path)
        return path

    def _join(self, names: list[str], out: Path) -> tuple[bool, str]:
        # Copied first: the ring may overwrite the oldest piece while ffmpeg
        # reads, and copying a few MB takes far less time than that.
        staging = self.buffer_dir.parent / "saving"
        shutil.rmtree(staging, ignore_errors=True)
        staging.mkdir(parents=True)
        try:
            for name in names:
                shutil.copyfile(self.buffer_dir / name, staging / name)
            cmd = [ffmpeg_path(), "-hide_banner", "-loglevel", "error",
                   "-i", "concat:" + "|".join(names), "-map", "0", "-c", "copy",
                   "-avoid_negative_ts", "make_zero", "-movflags", "+faststart",
                   "-f", "mp4", "-y", str(out)]
            proc = subprocess.run(cmd, cwd=staging, capture_output=True, timeout=120,
                                  creationflags=NO_WINDOW)
            if proc.returncode:
                return False, proc.stderr.decode(errors="replace").strip()[-300:]
            return True, ""
        except (OSError, subprocess.TimeoutExpired) as exc:
            return False, str(exc)
        finally:
            shutil.rmtree(staging, ignore_errors=True)

    async def start_session(self, tag: Optional[str] = None) -> Optional[Path]:
        log.warning("Session recording is not available on Windows yet")
        return None
