"""Uploads to the user's own clip server, against the real server/clipserver.py."""

import asyncio
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

try:
    import _sandbox  # noqa: F401
except ModuleNotFoundError:
    from tests import _sandbox  # noqa: F401

try:
    import aiohttp
    from aiohttp import web

    from vice import uploads
    from vice.share import ShareServer
except ModuleNotFoundError:
    aiohttp = None

from vice import config as config_mod
from vice.config import Config, RecordingConfig, SharingConfig, normalize_upload_url

ROOT = Path(__file__).resolve().parent.parent
TOKEN = "test-token-" + "x" * 32
HAS_FFMPEG = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))


def load_clipserver():
    spec = importlib.util.spec_from_file_location("clipserver", ROOT / "server" / "clipserver.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules["clipserver"] = module
    spec.loader.exec_module(module)
    return module


def make_clip(path: Path, *args: str, audio: int = 1) -> Path:
    cmd = ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=s=320x180:r=30:d=2"]
    for i in range(audio):
        cmd += ["-f", "lavfi", "-i", f"sine=f={300 * (i + 1)}:d=2"]
    cmd += ["-map", "0:v", *sum((["-map", f"{i + 1}:a"] for i in range(audio)), [])]
    subprocess.run([*cmd, *(args or ("-c:v", "libx264", "-c:a", "aac")), str(path)], check=True)
    return path


def probe(path: Path) -> list[dict]:
    out = subprocess.run(["ffprobe", "-v", "error", "-show_streams", "-of", "json", str(path)],
                         capture_output=True, check=True).stdout
    return json.loads(out)["streams"]


@unittest.skipIf(aiohttp is None, "aiohttp missing")
class ClipServerCase(unittest.IsolatedAsyncioTestCase):
    """A running clip server on a free port, with its library in a temp folder."""

    env: dict = {}

    async def asyncSetUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="vice-uploads-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.clipserver = load_clipserver()
        await self.start_server()
        self.http = aiohttp.ClientSession()
        self.addAsyncCleanup(self.http.close)
        self.auth = {"Authorization": f"Bearer {TOKEN}"}

    async def start_server(self, port: int = 0) -> None:
        env = {"PUBLIC_URL": "https://clip.example.com", "UPLOAD_TOKEN": TOKEN,
               "SITE_NAME": "Test <clips>", "DATA_DIR": str(self.tmp / "data"), **self.env}
        with mock.patch.dict(os.environ, env):
            self.settings = self.clipserver.Settings()
        self.server = self.clipserver.ClipServer(self.settings)
        self.server.library.open()
        self.runner = web.AppRunner(self.server.app())
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", port)
        await site.start()
        self.port = site._server.sockets[0].getsockname()[1]
        self.url = f"http://127.0.0.1:{self.port}"
        self.settings.public_url = self.url
        self.addAsyncCleanup(self.runner.cleanup)

    async def call(self, method: str, path: str, **kwargs):
        kwargs.setdefault("headers", self.auth)
        async with self.http.request(method, self.url + path, **kwargs) as res:
            return res.status, await res.read(), res.headers

    async def upload_bytes(self, data: bytes = b"\0\0\0\x18ftypisom" + b"x" * 5000) -> str:
        status, body, _ = await self.call("POST", "/api/clips", data=data)
        self.assertEqual(status, 201, body)
        return json.loads(body)["id"]


class ClipServerTests(ClipServerCase):
    async def test_the_api_needs_the_token(self) -> None:
        clip = await self.upload_bytes()
        for headers in ({}, {"Authorization": "Bearer nope"}, {"Authorization": TOKEN}):
            for method, path in (("GET", "/api/ping"), ("POST", "/api/clips"),
                                 ("DELETE", f"/api/clips/{clip}"), ("GET", f"/api/clips/{clip}")):
                status, _, _ = await self.call(method, path, headers=headers)
                self.assertEqual(status, 401, (method, path))
        self.assertEqual((await self.call("GET", f"/{clip}", headers={}))[0], 200)

    async def test_video_supports_seeking(self) -> None:
        clip = await self.upload_bytes(b"\0\0\0\x18ftypisom" + bytes(range(256)))
        status, body, headers = await self.call("GET", f"/{clip}.mp4", headers={"Range": "bytes=12-15"})
        self.assertEqual((status, body), (206, bytes(range(4))))
        self.assertEqual(headers["Content-Type"], "video/mp4")
        self.assertEqual(headers["X-Content-Type-Options"], "nosniff")

    async def test_only_mp4_is_accepted(self) -> None:
        status, _, _ = await self.call("POST", "/api/clips", data=b"<html><script>alert(1)</script>")
        self.assertEqual(status, 415)
        self.assertEqual(self.server.library.ids(), [])
        self.assertEqual(list(self.server.library.incoming.iterdir()), [])

    async def test_titles_cannot_inject_markup(self) -> None:
        clip = await self.upload_bytes()
        nasty = '"><script>alert(1)</script>'
        await self.call("PATCH", f"/api/clips/{clip}", json={"title": nasty, "game": nasty, "color": "red;}"})
        _, body, headers = await self.call("GET", f"/{clip}", headers={})
        self.assertNotIn(b"<script>alert", body)
        self.assertIn(b"&quot;&gt;&lt;script&gt;alert(1)", body)
        self.assertNotIn(b"red;", body)
        self.assertIn("script-src 'nonce-", headers["Content-Security-Policy"])

    async def test_ids_cannot_leave_the_library(self) -> None:
        for path in ("/api/clips/..%2F..%2Fetc%2F", "/..%2f..%2fetc", "/.incoming", "/api/clips/.incoming"):
            status, _, _ = await self.call("GET", path)
            self.assertEqual(status, 404, path)

    async def test_an_upload_that_is_cut_off_leaves_nothing(self) -> None:
        reader, writer = await asyncio.open_connection("127.0.0.1", self.port)
        writer.write(f"POST /api/clips HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer {TOKEN}\r\n"
                     "Content-Length: 90000\r\n\r\n".encode() + b"\0\0\0\x18ftypisom" + b"x" * 100)
        await writer.drain()
        await asyncio.sleep(0.2)
        writer.close()
        await asyncio.sleep(0.3)
        self.assertEqual(self.server.library.ids(), [])
        self.assertEqual(list(self.server.library.incoming.iterdir()), [])
        self.assertEqual(self.server._arriving, 0)

    async def test_a_new_link_ends_the_old_one(self) -> None:
        clip = await self.upload_bytes()
        _, body, _ = await self.call("POST", f"/api/clips/{clip}/new-link")
        fresh = json.loads(body)["id"]
        self.assertEqual((await self.call("GET", f"/{clip}"))[0], 404)
        self.assertEqual((await self.call("GET", f"/{fresh}"))[0], 200)

    async def test_expired_clips_are_deleted(self) -> None:
        old, new = await self.upload_bytes(), await self.upload_bytes()
        meta = self.server.library.get(old)
        self.server.library.put(old, {**meta, "created": meta["created"] - 8 * 86400})
        self.settings.keep_days = 7
        self.server.delete_expired()
        self.assertEqual(self.server.library.ids(), [new])

    def test_a_missing_token_stops_the_server(self) -> None:
        self.settings.token = ""
        with self.assertRaises(SystemExit):
            self.settings.check()


class ClipServerLimitTests(ClipServerCase):
    env = {"MAX_UPLOAD_MB": "1", "MAX_STORAGE_GB": "0.0015"}

    async def test_limits(self) -> None:
        mp4 = b"\0\0\0\x18ftypisom"
        status, body, _ = await self.call("POST", "/api/clips", data=mp4 + b"x" * 1024 * 1024)
        self.assertEqual(status, 413)
        await self.upload_bytes(mp4 + b"x" * 900 * 1024)
        status, body, _ = await self.call("POST", "/api/clips", data=mp4 + b"x" * 900 * 1024)
        self.assertEqual(status, 507)
        self.assertIn("full", json.loads(body)["error"])


@unittest.skipUnless(HAS_FFMPEG, "ffmpeg missing")
class UploadTests(ClipServerCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        uploads.UPLOADS_PATH.unlink(missing_ok=True)
        self.clips = self.tmp / "clips"
        self.clips.mkdir()
        cfg = Config(sharing=SharingConfig(cloudflare_tunnel=False, upload_enabled=True,
                                           upload_url=self.url, upload_token=TOKEN))
        cfg.output.directory = str(self.clips)
        self.cfg = cfg
        self.share = ShareServer(cfg)
        self.addAsyncCleanup(self.share.uploads.stop)
        for name in ("copy_text", "desktop_notify"):
            patcher = mock.patch(f"vice.share.{name}", mock.AsyncMock(return_value=True))
            setattr(self, name, patcher.start())
            self.addCleanup(patcher.stop)

    async def settle(self) -> None:
        """Wait for everything add_clip and friends started."""
        for _ in range(400):
            busy = [*self.share._announcing, *self.share.uploads._background,
                    *self.share.uploads._tasks.values()]
            if not busy:
                return
            await asyncio.wait(busy)
            await asyncio.sleep(0)
        self.fail("uploads never settled")

    async def test_a_saved_clip_is_uploaded_and_its_link_copied(self) -> None:
        clip = make_clip(self.clips / "Vice_Clip_4_Overwatch-2.mp4")
        self.assertEqual(self.share.add_clip(clip, game="Overwatch 2"), "")
        self.assertEqual(self.share._clip_json(clip.stem, clip, {})["upload"]["state"], "working")
        await self.settle()

        url = self.share.share_url(clip.stem)
        self.assertRegex(url, rf"^{self.url}/[A-Za-z0-9]{{10}}$")
        self.copy_text.assert_awaited_once_with(url)
        info = self.share._clip_json(clip.stem, clip, {})
        self.assertEqual((info["upload"], info["share_is_public"]), ({"state": "done"}, True))

        path = url.removeprefix(self.url)
        _, body, _ = await self.call("GET", path, headers={})
        page = body.decode()
        rev = self.server.library.get(path[1:])["rev"]
        for tag in ('property="og:type" content="video.other"',
                    f'property="og:video" content="{url}/{rev}.mp4"',
                    f'property="og:image" content="{url}/{rev}.jpg"',
                    'property="og:image:width" content="320"',
                    'property="og:video:width" content="320"',
                    'property="og:title" content="Overwatch 2 · Clip 4"',
                    'property="og:site_name" content="Test &lt;clips&gt;"'):
            self.assertIn(tag, page)
        self.assertEqual((await self.call("GET", f"{path}/{rev}.jpg", headers={}))[0], 200)

    async def uploaded_streams(self, slug: str) -> list[dict]:
        clip_id = self.share.share_url(slug).rsplit("/", 1)[1]
        return probe(self.server.library.folder(clip_id) / "video.mp4")

    async def test_every_upload_plays_in_a_browser(self) -> None:
        cases = {
            "opus": (("-c:v", "libx264", "-c:a", "libopus"), 1, ".mp4"),
            "hevc": (("-c:v", "libx265", "-x265-params", "log-level=none", "-c:a", "aac"), 1, ".mp4"),
            "mkv": (("-c:v", "libx264", "-c:a", "libopus"), 1, ".mkv"),
            "tracks": (("-c:v", "libx264", "-c:a", "aac"), 2, ".mp4"),
            "silent": (("-c:v", "libx264"), 0, ".mp4"),
        }
        for slug, (args, audio, ext) in cases.items():
            with self.subTest(slug):
                clip = make_clip(self.clips / f"{slug}{ext}", *args, audio=audio)
                self.share.add_clip(clip)
                await self.settle()
                codecs = [s["codec_name"] for s in await self.uploaded_streams(slug)]
                self.assertEqual(codecs, ["h264", "aac"] if audio else ["h264"])

    async def test_a_clip_over_the_cap_is_encoded_to_fit(self) -> None:
        self.cfg.sharing.upload_max_mb = 1
        clip = make_clip(self.clips / "big.mp4", "-c:v", "libx264", "-b:v", "20M", "-minrate", "20M",
                         "-maxrate", "20M", "-bufsize", "20M", "-x264-params", "nal-hrd=cbr", "-c:a", "aac")
        self.assertGreater(clip.stat().st_size, 1024 * 1024)
        self.share.add_clip(clip)
        await self.settle()
        clip_id = self.share.share_url("big").rsplit("/", 1)[1]
        self.assertLess((self.server.library.folder(clip_id) / "video.mp4").stat().st_size, 1024 * 1024)

    async def test_sessions_wait_for_share(self) -> None:
        clip = make_clip(self.clips / "Vice_Session_1.mp4")
        self.share.add_clip(clip, session=True)
        await self.settle()
        self.assertEqual(self.share.uploads.state(clip.stem), {"state": "none"})
        url = await self.share.uploads.ensure(clip.stem)
        self.assertEqual(url, self.share.share_url(clip.stem))
        # A second press answers with the same link and uploads nothing.
        self.assertEqual(await self.share.uploads.ensure(clip.stem), url)
        self.assertEqual(len(self.server.library.ids()), 1)

    async def test_an_edited_clip_keeps_its_link(self) -> None:
        clip = make_clip(self.clips / "a.mp4")
        self.share.add_clip(clip)
        await self.settle()
        url, clip_id = self.share.share_url("a"), self.server.library.ids()[0]
        before = self.server.library.get(clip_id)
        make_clip(clip, "-t", "1", "-c:v", "libx264", "-c:a", "aac")
        self.share._meta.pop("a")
        self.share.uploads.edited("a")
        await self.settle()
        after = self.server.library.get(clip_id)
        self.assertEqual(self.share.share_url("a"), url)
        self.assertGreater(after["rev"], before["rev"])
        self.assertLess(after["duration"], before["duration"])

    async def test_rename_and_delete_follow_the_clip(self) -> None:
        clip = make_clip(self.clips / "Vice_Clip_1.mp4")
        self.share.add_clip(clip)
        await self.settle()
        url, clip_id = self.share.share_url(clip.stem), self.server.library.ids()[0]

        req = mock.MagicMock(match_info={"slug": clip.stem}, json=mock.AsyncMock(
            return_value={"name": "Insane wallbang"}))
        await self.share._api_rename(req)
        await self.settle()
        self.assertEqual(self.share.share_url("Insane-wallbang"), url)
        self.assertEqual(self.server.library.get(clip_id)["title"], "Insane wallbang")

        await self.share._api_delete(mock.MagicMock(match_info={"slug": "Insane-wallbang"}))
        await self.settle()
        self.assertEqual(self.server.library.ids(), [])

    async def test_a_clip_can_outlive_the_local_file(self) -> None:
        self.cfg.sharing.upload_delete_remote = False
        self.share.add_clip(make_clip(self.clips / "a.mp4"))
        await self.settle()
        await self.share._api_delete(mock.MagicMock(match_info={"slug": "a"}))
        await self.settle()
        self.assertEqual(len(self.server.library.ids()), 1)

    async def test_a_delete_while_the_server_is_down_is_retried(self) -> None:
        self.share.add_clip(make_clip(self.clips / "a.mp4"))
        await self.settle()
        await self.runner.cleanup()
        await self.share._api_delete(mock.MagicMock(match_info={"slug": "a"}))
        await self.settle()
        self.assertEqual(len(self.share.uploads.store.trash), 1)

        await self.start_server(self.port)
        # A restart of Vice reads the list back from disk.
        again = ShareServer(self.cfg)
        self.addAsyncCleanup(again.uploads.stop)
        again.uploads.empty_trash()
        await asyncio.gather(*again.uploads._background)
        self.assertEqual(self.server.library.ids(), [])
        self.assertEqual(uploads.UploadStore().trash, [])

    async def test_a_reused_name_gets_its_own_link(self) -> None:
        clip = make_clip(self.clips / "Vice_Clip_1.mp4")
        self.share.add_clip(clip)
        await self.settle()
        old = self.share.share_url(clip.stem)
        self.share.add_clip(make_clip(clip))
        await self.settle()
        self.assertNotEqual(self.share.share_url(clip.stem), old)
        self.assertEqual(len(self.server.library.ids()), 2)

    async def test_a_clip_gone_from_the_server_is_uploaded_again(self) -> None:
        self.share.add_clip(make_clip(self.clips / "a.mp4"))
        await self.settle()
        self.server.library.delete(self.server.library.ids()[0])
        url = await self.share.uploads.ensure("a")
        self.assertEqual((await self.call("GET", url.removeprefix(self.url)))[0], 200)

    async def test_failures_say_why(self) -> None:
        clip = make_clip(self.clips / "a.mp4")
        self.cfg.sharing.upload_token = "wrong"
        with self.assertLogs("vice.uploads", "WARNING"):
            self.share.add_clip(clip)
            await self.settle()
        state = self.share.uploads.state("a")
        self.assertEqual(state["state"], "error")
        self.assertIn("token", state["error"])
        self.assertEqual(self.desktop_notify.await_args.args[0], "Clip not uploaded")

    async def test_a_lost_connection_is_retried_without_a_second_copy(self) -> None:
        clip = make_clip(self.clips / "a.mp4")
        real, calls = uploads.ClipHost.put_thumb, []

        async def flaky(host, *args):
            calls.append(args)
            if len(calls) == 1:
                raise ConnectionError("gone")
            await real(host, *args)

        with mock.patch.object(uploads.ClipHost, "put_thumb", flaky), \
                mock.patch("vice.uploads.asyncio.sleep", mock.AsyncMock()):
            self.share.add_clip(clip)
            url = await self.share.uploads.ensure("a")
        self.assertTrue(url)
        self.assertEqual(len(calls), 2)
        self.assertEqual(len(self.server.library.ids()), 1)

    async def test_the_settings_api_never_shows_the_token(self) -> None:
        with mock.patch.object(config_mod, "CONFIG_PATH", self.tmp / "config.toml"), \
                mock.patch.object(config_mod, "CONFIG_DIR", self.tmp):
            config_mod.save(self.cfg)
            self.assertEqual((self.tmp / "config.toml").stat().st_mode & 0o777, 0o600)
            shown = json.loads((await self.share._api_get_config(None)).text)
            self.assertEqual(shown["sharing"]["upload_token"], uploads.TOKEN_MASK)
            req = mock.MagicMock(json=mock.AsyncMock(return_value={
                "sharing": {"upload_token": uploads.TOKEN_MASK, "upload_auto": False}}))
            answer = json.loads((await self.share._api_set_config(req)).text)
            self.assertFalse(answer["restart_required"])
            saved = config_mod.load().sharing
        self.assertEqual((saved.upload_token, saved.upload_auto), (TOKEN, False))

    async def test_without_a_server_links_stay_as_they_were(self) -> None:
        self.cfg.sharing.upload_enabled = False
        clip = make_clip(self.clips / "a.mp4")
        self.assertIn("/c/", self.share.add_clip(clip))
        self.assertIsNone(self.share._clip_json("a", clip, {})["upload"])
        self.assertEqual(self.share.uploads._tasks, {})


@unittest.skipIf(aiohttp is None, "aiohttp missing")
class UploadDetailTests(unittest.TestCase):
    def test_titles(self) -> None:
        for slug, game, title in (
            ("Vice_Clip_4", None, "Clip 4"),
            ("Vice_Clip_4_Overwatch-2", "Overwatch 2", "Overwatch 2 · Clip 4"),
            ("Vice_Session_2", "Minecraft", "Minecraft · Session 2"),
            ("Insane-wallbang", "CS2", "Insane wallbang"),
        ):
            self.assertEqual(uploads.clip_title(slug, game), title)

    def test_the_token_is_not_sent_in_the_clear(self) -> None:
        for ok in ("https://clip.example.com", "http://localhost:8790", "http://192.168.1.5:8790"):
            uploads._check_address(ok)
        for bad in ("http://clip.example.com", "http://8.8.8.8", "ftp://x", "nonsense"):
            with self.assertRaises(uploads.UploadError):
                uploads._check_address(bad)

    def test_addresses_are_tidied(self) -> None:
        self.assertEqual(normalize_upload_url(" clip.example.com/ "), "https://clip.example.com")
        self.assertEqual(normalize_upload_url(None), "")


class DenoiseTests(unittest.TestCase):
    def test_off_changes_nothing(self) -> None:
        from vice.recorder import _gsr_audio_args, _save_audio_pass_wanted
        rc = RecordingConfig(capture_microphone=True)
        self.assertFalse(_save_audio_pass_wanted(rc))
        self.assertEqual(_gsr_audio_args(rc), ["-a", "default_output|default_input"])

    def test_the_microphone_is_recorded_on_its_own_track(self) -> None:
        from vice.recorder import Recorder, GSRRecorder, _gsr_audio_args
        rc = RecordingConfig(capture_microphone=True, microphone_denoise="high")
        split = ["-a", "default_output", "-a", "default_input"]
        self.assertEqual(_gsr_audio_args(rc), split)
        self.assertTrue(issubclass(GSRRecorder, Recorder))
        cmd = GSRRecorder._gsr_session_cmd(Path("/tmp/s.mp4"), rc)
        self.assertEqual([a for i, a in enumerate(cmd) if a == "-a" or cmd[i - 1] == "-a"], split)

    def test_without_a_microphone_there_is_nothing_to_filter(self) -> None:
        from vice.recorder import _save_audio_pass_wanted
        self.assertFalse(_save_audio_pass_wanted(RecordingConfig(microphone_denoise="high")))

    def test_only_microphone_tracks_are_filtered(self) -> None:
        from vice.recorder import _track_volume_cmd
        layout = ["default_output|default_input", "default_output", "default_input"]
        graph = " ".join(_track_volume_cmd(Path("c.mp4"), Path("t.mp4"), layout, True,
                                           [1.0] * 3, [("aac", 0)] * 3, "medium"))
        self.assertEqual(graph.count("highpass"), 1)
        self.assertIn("[0:a:2]aformat=channel_layouts=stereo,aresample=48000,highpass", graph)
        self.assertIn("[mix]", graph)

    def test_an_unknown_strength_means_off(self) -> None:
        cfg = Config(recording=RecordingConfig(microphone_denoise="extreme"))
        with self.assertLogs("vice.config", "WARNING"):
            config_mod.clamp_recording_limits(cfg)
        self.assertEqual(cfg.recording.microphone_denoise, "off")


@unittest.skipUnless(HAS_FFMPEG, "ffmpeg missing")
class DenoisePassTests(unittest.IsolatedAsyncioTestCase):
    """The real ffmpeg pass on a clip whose mic track is nothing but noise."""

    def level(self, path: Path, band: str) -> float:
        err = subprocess.run(["ffmpeg", "-hide_banner", "-i", str(path), "-af",
                              f"atrim=1,{band},volumedetect", "-f", "null", "-"],
                             capture_output=True, text=True).stderr
        return float(err.split("mean_volume:")[1].split(" dB")[0])

    async def test_mic_noise_goes_and_desktop_audio_stays(self) -> None:
        from vice import recorder
        with tempfile.TemporaryDirectory() as tmp:
            clip = Path(tmp) / "c.mp4"
            subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=160x90:d=4",
                            "-f", "lavfi", "-i", "sine=f=440:d=4", "-f", "lavfi", "-i", "anoisesrc=d=4:a=0.05",
                            "-map", "0:v", "-map", "1:a", "-map", "2:a", "-c:v", "libx264", "-c:a", "aac",
                            str(clip)], check=True)
            original = clip.read_bytes()
            rc = RecordingConfig(capture_microphone=True, microphone_volume=0.99)
            levels = {}
            for strength in ("off", "high"):
                clip.write_bytes(original)
                rc.microphone_denoise = strength
                rc.desktop_volume = 1.02  # so that "off" mixes down as well
                await recorder._apply_volume_mix(clip, rc)
                self.assertEqual(len([s for s in probe(clip) if s["codec_type"] == "audio"]), 1)
                levels[strength] = (self.level(clip, "highpass=f=3000"), self.level(clip, "lowpass=f=600"))
            self.assertLess(levels["high"][0], levels["off"][0] - 15)
            self.assertAlmostEqual(levels["high"][1], levels["off"][1], delta=1)


if __name__ == "__main__":
    unittest.main()
