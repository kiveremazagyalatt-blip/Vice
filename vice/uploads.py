"""Clip uploads to the user's own clip server (the server/ folder).

Three pieces:
  ClipHost       the server's HTTP API, one instance per address and token
  UploadStore    which clip is on which server under which id, on disk
  UploadManager  what the share server talks to: one upload at a time, each
                 with a state the UI can show

The server hands out the id, so a link never gives away the clip's filename,
and replacing a clip after a trim keeps the link that was already sent.
"""

from __future__ import annotations

import asyncio
import base64
import ipaddress
import json
import logging
import os
import re
import shutil
import time
from pathlib import Path
from typing import Awaitable, Callable, NamedTuple, Optional
from urllib.parse import urlsplit

import aiohttp

from . import __version__, winsys
from .runtime import actual_home_dir

log = logging.getLogger("vice.uploads")

UPLOADS_PATH = actual_home_dir() / ".local" / "share" / "vice" / "uploads.json"

# What the settings API shows instead of a saved token, and what a form that
# left the field alone sends back.
TOKEN_MASK = "••••••••"

_CHUNK = 256 * 1024
_ATTEMPTS = 3


class UploadError(Exception):
    """Why an upload did not happen, worded for the person who pressed Share."""


class Prepared(NamedTuple):
    """A clip made ready for the web: what goes up, and what describes it."""
    video: Path
    thumb: Optional[Path]
    meta: dict
    cleanup: Callable[[], None]


# ── the server's API ─────────────────────────────────────────────────────────

def _check_address(url: str) -> None:
    """Refuse to send the token in the clear across the internet."""
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise UploadError(f"{url} is not a web address.")
    if parts.scheme == "https" or parts.hostname == "localhost":
        return
    try:
        if ipaddress.ip_address(parts.hostname).is_private:
            return
    except ValueError:
        pass
    raise UploadError("The clip server address has to start with https://.")


class ClipHost:
    def __init__(self, url: str, token: str, limit_mbit: float = 0.0) -> None:
        self.url = url.rstrip("/")
        self._token = token
        self._bytes_per_s = limit_mbit * 1_000_000 / 8

    def _session(self) -> aiohttp.ClientSession:
        _check_address(self.url)
        return aiohttp.ClientSession(
            headers={"Authorization": f"Bearer {self._token}",
                     "User-Agent": f"Vice/{__version__}"},
            # No overall limit: a big clip on a slow line takes as long as it
            # takes. A server that goes quiet is what has to be noticed.
            timeout=aiohttp.ClientTimeout(total=None, sock_connect=15, sock_read=120),
        )

    async def _call(self, method: str, path: str, *, ok_missing: bool = False, **kwargs) -> dict:
        try:
            async with self._session() as session:
                # A redirect would carry the token to wherever it points.
                async with session.request(method, f"{self.url}{path}",
                                           allow_redirects=False, **kwargs) as res:
                    if res.status == 404 and ok_missing:
                        return {}
                    return await self._result(res)
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as exc:
            reason = str(exc) or exc.__class__.__name__
            raise ConnectionError(f"Could not reach {self.url}: {reason}") from exc

    async def _result(self, res: aiohttp.ClientResponse) -> dict:
        try:
            body = json.loads(await res.text())
        except ValueError:
            body = None
        if 200 <= res.status < 300 and isinstance(body, dict):
            return body
        if isinstance(body, dict) and body.get("error"):
            raise UploadError(str(body["error"]))
        if res.status == 413:
            raise UploadError("The web server in front of the clip server refused the size. "
                              "Raise client_max_body_size in nginx.")
        if res.status in (502, 503, 504):
            raise ConnectionError(f"{self.url} answered {res.status}: the clip server behind it is not running.")
        raise UploadError(f"{self.url} answered {res.status}, which is not a Vice clip server.")

    async def ping(self) -> dict:
        info = await self._call("GET", "/api/ping")
        if info.get("service") != "vice-clips":
            raise UploadError(f"{self.url} is not a Vice clip server.")
        return info

    async def put_video(self, video: Path, meta: dict, clip_id: Optional[str],
                        progress: Callable[[float], None]) -> dict:
        """Send the video, as a new clip or in place of *clip_id*."""
        size = video.stat().st_size

        async def body():
            sent, started = 0, time.monotonic()
            with video.open("rb") as fh:
                while chunk := await asyncio.to_thread(fh.read, _CHUNK):
                    yield chunk
                    sent += len(chunk)
                    progress(sent / size)
                    if self._bytes_per_s:
                        ahead = sent / self._bytes_per_s - (time.monotonic() - started)
                        if ahead > 0:
                            await asyncio.sleep(ahead)

        headers = {
            "Content-Type": "video/mp4",
            "Content-Length": str(size),
            "X-Vice-Meta": base64.b64encode(json.dumps(meta).encode()).decode(),
        }
        if clip_id:
            return await self._call("PUT", f"/api/clips/{clip_id}", data=body(), headers=headers)
        return await self._call("POST", "/api/clips", data=body(), headers=headers)

    async def put_thumb(self, clip_id: str, thumb: Path) -> None:
        data = await asyncio.to_thread(thumb.read_bytes)
        await self._call("PUT", f"/api/clips/{clip_id}/thumb", data=data,
                         headers={"Content-Type": "image/jpeg"})

    async def describe(self, clip_id: str, meta: dict) -> None:
        await self._call("PATCH", f"/api/clips/{clip_id}", json=meta, ok_missing=True)

    async def new_link(self, clip_id: str) -> dict:
        return await self._call("POST", f"/api/clips/{clip_id}/new-link")

    async def exists(self, clip_id: str) -> bool:
        return bool(await self._call("GET", f"/api/clips/{clip_id}", ok_missing=True))

    async def delete(self, clip_id: str) -> None:
        await self._call("DELETE", f"/api/clips/{clip_id}", ok_missing=True)


# ── what is uploaded where ───────────────────────────────────────────────────

class UploadStore:
    def __init__(self, path: Optional[Path] = None) -> None:
        self._path = path or UPLOADS_PATH
        self.clips: dict[str, dict] = {}
        # Clips deleted while the server could not be reached. Without this a
        # clip somebody deleted on purpose would quietly stay online.
        self.trash: list[dict] = []
        try:
            data = json.loads(self._path.read_text())
            self.clips = {str(k): v for k, v in data.get("clips", {}).items()
                          if isinstance(v, dict) and v.get("id") and v.get("url")}
            self.trash = [t for t in data.get("trash", []) if isinstance(t, dict) and t.get("id")]
        except FileNotFoundError:
            pass
        except (OSError, ValueError, AttributeError) as exc:
            log.warning("Upload list %s is unreadable: %s", self._path, exc)

    def save(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_suffix(".json.tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as fh:
            json.dump({"clips": self.clips, "trash": self.trash}, fh)
        tmp.replace(self._path)


def file_stamp(path: Path) -> str:
    """Identifies the exact file that was uploaded, so a trim is noticed."""
    try:
        st = path.stat()
    except OSError:
        return ""
    return f"{st.st_size}-{st.st_mtime_ns}"


_DEFAULT_NAME = re.compile(r"Vice_(Clip|Session)_(\d+)(?:_.+)?", re.I)


def clip_title(slug: str, game: Optional[str] = None) -> str:
    """The clip's name as a person would write it, for the embed's title."""
    auto = _DEFAULT_NAME.fullmatch(slug)
    if auto:
        name = f"{auto[1].capitalize()} {auto[2]}"
        return f"{game} · {name}" if game else name
    return re.sub(r"[_\-\s]+", " ", slug).strip() or slug


# ── uploads in progress ──────────────────────────────────────────────────────

class UploadManager:
    """Uploads clips one at a time and remembers how each one went.

    *prepare* turns a clip into something the web can play, and *changed* is
    told a slug whenever what the UI shows for it is out of date.
    """

    def __init__(self, cfg, prepare: Callable[[str], Awaitable[Prepared]],
                 path_for: Callable[[str], Optional[Path]],
                 changed: Callable[[str], None]) -> None:
        self._cfg = cfg
        self._prepare = prepare
        self._path_for = path_for
        self._changed = changed
        self.store = UploadStore()
        self._tasks: dict[str, asyncio.Task] = {}
        self._progress: dict[str, float] = {}
        self._errors: dict[str, str] = {}
        self._one_at_a_time = asyncio.Lock()
        self._background: set[asyncio.Task] = set()

    # ── settings ──

    @property
    def _sharing(self):
        return self._cfg.sharing

    @property
    def enabled(self) -> bool:
        sh = self._sharing
        return bool(getattr(sh, "upload_enabled", False) and sh.upload_url and sh.upload_token)

    def _host(self) -> ClipHost:
        sh = self._sharing
        return ClipHost(sh.upload_url, sh.upload_token, sh.upload_limit_mbit)

    # ── what the UI shows ──

    def _record(self, slug: str) -> Optional[dict]:
        """The clip's entry on the server in use now, if it has one."""
        record = self.store.clips.get(slug)
        return record if record and record.get("host") == self._sharing.upload_url else None

    def url(self, slug: str) -> str:
        record = self._record(slug)
        return record["url"] if record else ""

    def state(self, slug: str) -> Optional[dict]:
        """None while uploads are off, so the UI falls back to tunnel links."""
        if not self.enabled:
            return None
        if slug in self._tasks:
            return {"state": "working", "progress": round(self._progress.get(slug, 0.0), 3)}
        if slug in self._errors:
            return {"state": "error", "error": self._errors[slug]}
        return {"state": "done" if self._record(slug) else "none"}

    # ── uploading ──

    def start(self, slug: str) -> asyncio.Task:
        """Upload *slug* unless it is already on its way. The task's result is
        the clip's link."""
        task = self._tasks.get(slug)
        if task is None:
            self._errors.pop(slug, None)
            self._progress[slug] = 0.0
            task = asyncio.create_task(self._run(slug))
            self._tasks[slug] = task
            task.add_done_callback(lambda done: self._finished(slug, done))
            self._changed(slug)
        return task

    def _finished(self, slug: str, task: asyncio.Task) -> None:
        # A cancelled upload may already have been replaced by a new one.
        if self._tasks.get(slug) is not task:
            return
        del self._tasks[slug]
        self._progress.pop(slug, None)
        if not task.cancelled() and task.exception() is not None:
            self._errors[slug] = str(task.exception()) or "The upload failed."
            log.warning("Upload of %s failed: %s", slug, self._errors[slug])
        self._changed(slug)

    async def ensure(self, slug: str) -> str:
        """The link to the clip as it is now, uploading it first if needed."""
        if not self.enabled:
            raise UploadError("Uploads to your own server are turned off.")
        path = self._path_for(slug)
        record = self._record(slug)
        if (slug not in self._tasks and record and path
                and record.get("src") == file_stamp(path)):
            try:
                if await self._host().exists(record["id"]):
                    return record["url"]
                # Deleted or expired on the server, so the old link is dead.
                self.store.clips.pop(slug, None)
                self.store.save()
            except (ConnectionError, UploadError) as exc:
                log.info("Could not check %s on the clip server: %s", slug, exc)
                return record["url"]
        task = self.start(slug)
        # wait() rather than awaiting the task: closing the window mid-upload
        # must not abort it, and a rename or trim that restarts the upload
        # must not look like this request being cancelled.
        await asyncio.wait({task})
        if task.cancelled():
            raise UploadError("The clip changed while it was uploading. Press Share again.")
        return task.result()

    async def _run(self, slug: str) -> str:
        async with self._one_at_a_time:
            path = self._path_for(slug)
            if path is None or not path.exists():
                raise UploadError("The clip is no longer on disk.")
            stamp = file_stamp(path)
            prepared = await self._prepare(slug)
            try:
                return await self._send(slug, stamp, prepared)
            finally:
                prepared.cleanup()

    async def _send(self, slug: str, stamp: str, prepared: Prepared) -> str:
        host = self._host()
        size = prepared.video.stat().st_size
        for attempt in range(1, _ATTEMPTS + 1):
            try:
                # Asked before sending anything: a refusal halfway through the
                # body closes the connection, and its reason is lost with it.
                room = (await host.ping()).get("room_bytes")
                if isinstance(room, int) and size > room:
                    raise UploadError(f"The clip is {size / 1048576:.0f} MB and the clip "
                                      f"server has room for {room / 1048576:.0f} MB.")
                record = self._record(slug)
                clip_id = record["id"] if record else None
                if clip_id and not await host.exists(clip_id):
                    clip_id = None
                made = await host.put_video(prepared.video, prepared.meta, clip_id,
                                            lambda done: self._on_progress(slug, done))
                # Recorded before the thumbnail goes up, so a failure there
                # retries into this clip instead of leaving a second copy.
                self.store.clips[slug] = {"id": made["id"], "url": made["url"],
                                          "host": host.url, "src": ""}
                self.store.save()
                if prepared.thumb:
                    await host.put_thumb(made["id"], prepared.thumb)
                self.store.clips[slug]["src"] = stamp
                self.store.save()
                self.empty_trash()
                log.info("Uploaded %s to %s", slug, made["url"])
                return made["url"]
            except ConnectionError as exc:
                if attempt == _ATTEMPTS:
                    raise UploadError(str(exc)) from exc
                log.info("Upload of %s interrupted (%s), trying again", slug, exc)
                await asyncio.sleep(2 ** attempt)
        raise AssertionError("unreachable")

    def _on_progress(self, slug: str, done: float) -> None:
        before = self._progress.get(slug, 0.0)
        self._progress[slug] = done
        if int(done * 20) != int(before * 20):
            self._changed(slug)

    # ── following the library ──

    def _cancel(self, slug: str) -> bool:
        task = self._tasks.pop(slug, None)
        self._progress.pop(slug, None)
        self._errors.pop(slug, None)
        if task:
            task.cancel()
        return task is not None

    def replaced(self, slug: str) -> None:
        """A different recording took over this name. The old clip stays on
        the server under its own link; the new one starts from nothing."""
        self._cancel(slug)
        if self.store.clips.pop(slug, None) is not None:
            self.store.save()

    def edited(self, slug: str) -> None:
        """The clip's file changed. Its link has to show the new version."""
        uploading = self._cancel(slug)
        if self.enabled and (uploading or self._record(slug)):
            self.start(slug)

    def described(self, slug: str, meta: dict) -> None:
        """The clip's title or game changed, but not its picture."""
        record = self._record(slug)
        if self.enabled and record:
            self._in_background(self._host().describe(record["id"], meta))

    def renamed(self, old: str, new: str, title: str) -> None:
        if old == new:
            return
        uploading = self._cancel(old)
        record = self.store.clips.pop(old, None)
        if record is not None:
            self.store.clips[new] = record
            self.store.save()
        if uploading and self.enabled:
            self.start(new)
        else:
            self.described(new, {"title": title})

    def deleted(self, slug: str) -> None:
        self._cancel(slug)
        record = self.store.clips.pop(slug, None)
        if record is None:
            return
        if getattr(self._sharing, "upload_delete_remote", True):
            self.store.trash.append({"host": record["host"], "id": record["id"]})
        self.store.save()
        self.empty_trash()

    async def remove(self, slug: str) -> None:
        """Take the clip off the server and keep it here."""
        self._cancel(slug)
        record = self._record(slug)
        if record:
            await self._host().delete(record["id"])
            self.store.clips.pop(slug, None)
            self.store.save()
        self._changed(slug)

    async def new_link(self, slug: str) -> str:
        record = self._record(slug)
        if slug in self._tasks or not record:
            raise UploadError("This clip is not on your server yet.")
        record.update({k: v for k, v in (await self._host().new_link(record["id"])).items()
                       if k in ("id", "url")})
        self.store.save()
        return record["url"]

    def empty_trash(self) -> None:
        """Delete what could not be deleted when the user asked for it."""
        if self.enabled and any(t["host"] == self._sharing.upload_url for t in self.store.trash):
            self._in_background(self._empty_trash())

    async def _empty_trash(self) -> None:
        host = self._host()
        for item in [t for t in self.store.trash if t["host"] == host.url]:
            await host.delete(item["id"])
            if item in self.store.trash:
                self.store.trash.remove(item)
                self.store.save()

    def _in_background(self, coro) -> None:
        async def quiet() -> None:
            try:
                await coro
            except (ConnectionError, UploadError) as exc:
                log.info("The clip server did not take a change: %s", exc)
        task = asyncio.create_task(quiet())
        self._background.add(task)
        task.add_done_callback(self._background.discard)

    async def stop(self) -> None:
        tasks = [*self._tasks.values(), *self._background]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


# ── the desktop ──────────────────────────────────────────────────────────────

async def copy_text(text: str) -> bool:
    """Put *text* on the clipboard from the daemon. The window may be closed,
    and is never focused while somebody is in a game."""
    if winsys.IS_WINDOWS:
        return await winsys.copy_text(text)
    if shutil.which("wl-copy") and os.environ.get("WAYLAND_DISPLAY"):
        cmd = ["wl-copy"]
    elif shutil.which("xclip"):
        cmd = ["xclip", "-selection", "clipboard"]
    else:
        return False
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd, stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
        proc.stdin.write(text.encode())
        await proc.stdin.drain()
        proc.stdin.close()
        # Both fork to keep owning the selection, so the parent exits at once.
        return await asyncio.wait_for(proc.wait(), timeout=5) == 0
    except (OSError, asyncio.TimeoutError) as exc:
        log.warning("Copying the link to the clipboard failed: %s", exc)
        return False


async def desktop_notify(title: str, body: str) -> None:
    if winsys.IS_WINDOWS:
        winsys.notify(title, body)
        return
    if not shutil.which("notify-send"):
        return
    try:
        proc = await asyncio.create_subprocess_exec(
            "notify-send", "--app-name=Vice", "--icon=vice", "--", title, body,
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
        await asyncio.wait_for(proc.wait(), timeout=5)
    except (OSError, asyncio.TimeoutError) as exc:
        log.debug("Desktop notification failed: %s", exc)
