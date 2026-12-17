#!/usr/bin/env python3
"""Vice clip server: keeps your clips online under your own domain.

Vice uploads a clip here and gets back a short link. Opening the link shows a
player; pasting it into Discord shows the clip as an embed that plays inline.

Every clip is a folder in DATA_DIR named after its id, holding video.mp4,
thumb.jpg and clip.json, so a backup is a copy of that folder.

Settings come from the environment, see .env.example. Run it with no arguments
to serve, or use it on the command line:
    clipserver.py list              every clip, newest first
    clipserver.py delete ID [ID..]  take clips offline
"""

from __future__ import annotations

import asyncio
import base64
import hmac
import html
import json
import logging
import os
import re
import secrets
import shutil
import string
import sys
import time
from contextlib import suppress
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from aiohttp import web

log = logging.getLogger("clipserver")

ID_CHARS = string.ascii_letters + string.digits
ID_LENGTH = 10
ID = "{id:[A-Za-z0-9]{%d}}" % ID_LENGTH
MB = 1024 * 1024


def env_number(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    try:
        return float(raw) if raw else default
    except ValueError:
        sys.exit(f"{name}={raw!r} is not a number.")


class Settings:
    def __init__(self) -> None:
        self.public_url = os.environ.get("PUBLIC_URL", "").strip().rstrip("/")
        self.token = os.environ.get("UPLOAD_TOKEN", "").strip()
        self.site_name = os.environ.get("SITE_NAME", "").strip()[:100] or "Vice"
        self.data = Path(os.environ.get("DATA_DIR", "data"))
        self.max_upload = int(env_number("MAX_UPLOAD_MB", 500) * MB)
        self.max_storage = int(env_number("MAX_STORAGE_GB", 20) * 1024 * MB)
        self.keep_days = env_number("KEEP_DAYS", 0)
        self.host = os.environ.get("HOST", "0.0.0.0")
        self.port = int(env_number("PORT", 8080))

    def check(self) -> None:
        if not re.fullmatch(r"https?://[^/\s]+", self.public_url):
            sys.exit("PUBLIC_URL has to be this server's address, like https://clip.example.com")
        if len(self.token) < 24:
            sys.exit("UPLOAD_TOKEN is missing or too short. Make one with: openssl rand -hex 32")


# ── storage ──────────────────────────────────────────────────────────────────

def clean_meta(raw: object) -> dict:
    """Only the known fields, each with a sane type and size."""
    raw = raw if isinstance(raw, dict) else {}
    out: dict = {}
    for name, limit in (("title", 200), ("game", 100)):
        if isinstance(raw.get(name), str):
            out[name] = " ".join(raw[name].split())[:limit]
    for name in ("width", "height", "duration", "recorded"):
        value = raw.get(name)
        if isinstance(value, (int, float)) and not isinstance(value, bool) and 0 < value < 1e11:
            out[name] = value
    if isinstance(raw.get("color"), str) and re.fullmatch(r"#[0-9a-fA-F]{6}", raw["color"]):
        out["color"] = raw["color"]
    return out


def jpeg_size(data: bytes) -> Optional[tuple[int, int]]:
    """(width, height) from a JPEG's frame header, or None if it is not one."""
    if data[:3] != b"\xff\xd8\xff":
        return None
    at = 2
    while at + 9 < len(data) and data[at] == 0xFF:
        marker, length = data[at + 1], int.from_bytes(data[at + 2:at + 4], "big")
        if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
            height, width = (int.from_bytes(data[at + i:at + i + 2], "big") for i in (5, 7))
            return width, height
        at += 2 + length
    return None


class Library:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.incoming = root / ".incoming"

    def open(self) -> None:
        """Get the folders ready. Uploads that a restart cut off are dropped."""
        shutil.rmtree(self.incoming, ignore_errors=True)
        self.incoming.mkdir(parents=True)

    def folder(self, clip_id: str) -> Path:
        return self.root / clip_id

    def ids(self) -> list[str]:
        if not self.root.is_dir():
            return []
        return [p.name for p in self.root.iterdir()
                if re.fullmatch(rf"[A-Za-z0-9]{{{ID_LENGTH}}}", p.name) and p.is_dir()]

    def get(self, clip_id: str) -> Optional[dict]:
        try:
            return json.loads((self.folder(clip_id) / "clip.json").read_text())
        except (OSError, ValueError):
            return None

    def put(self, clip_id: str, meta: dict) -> None:
        target = self.folder(clip_id) / "clip.json"
        tmp = target.with_suffix(".tmp")
        tmp.write_text(json.dumps(meta, ensure_ascii=False))
        tmp.replace(target)

    def new_id(self) -> str:
        while True:
            clip_id = "".join(secrets.choice(ID_CHARS) for _ in range(ID_LENGTH))
            if not self.folder(clip_id).exists():
                return clip_id

    def delete(self, clip_id: str) -> bool:
        folder = self.folder(clip_id)
        if not folder.is_dir():
            return False
        shutil.rmtree(folder)
        return True

    def size(self, clip_id: str) -> int:
        total = 0
        for item in self.folder(clip_id).glob("*"):
            with suppress(OSError):
                total += item.stat().st_size
        return total

    def used(self) -> int:
        return sum(self.size(clip_id) for clip_id in self.ids())


# ── pages ────────────────────────────────────────────────────────────────────

TEXT = {
    "en": {"copy": "Copy link", "copied": "Copied", "download": "Download",
           "gone": "This clip is not here", "gone_body": "It was deleted, or the link is incomplete.",
           "home": "Clips are only reachable through their own link."},
    "hu": {"copy": "Link másolása", "copied": "Kimásolva", "download": "Letöltés",
           "gone": "Ez a klip nincs itt", "gone_body": "Törölték, vagy hiányos a link.",
           "home": "A klipek csak a saját linkjükön érhetők el."},
}

STYLE = """
:root{color-scheme:dark;--accent:%(color)s}
*{box-sizing:border-box}
body{margin:0;min-height:100vh;min-height:100dvh;display:grid;place-items:center;
  padding:clamp(12px,3vw,40px);background:#0c0d10;color:#eceef2;
  font:16px/1.45 system-ui,-apple-system,"Segoe UI",sans-serif}
main{width:min(1200px,100%%,calc((100vh - 190px)*var(--ratio,1.778)));min-width:min(100%%,300px)}
video{display:block;width:100%%;aspect-ratio:var(--ratio,1.778);background:#000;border-radius:10px;
  box-shadow:0 24px 90px -24px var(--accent)}
.row{position:relative;display:flex;flex-wrap:wrap;gap:12px 20px;align-items:center;justify-content:space-between;margin-top:18px}
h1{margin:0;font-size:clamp(18px,2.4vw,24px);line-height:1.25;font-weight:650;overflow-wrap:anywhere}
p{margin:4px 0 0;color:#9aa0ab;font-size:14px;font-variant-numeric:tabular-nums}
.act{display:flex;gap:8px}
.act>*{font:inherit;font-size:14px;font-weight:550;color:inherit;text-decoration:none;cursor:pointer;
  background:#1b1d23;border:1px solid #2b2e37;border-radius:8px;padding:9px 14px;white-space:nowrap}
.act>*:hover{background:#24272f}
.act>*:focus-visible,video:focus-visible{outline:2px solid var(--accent);outline-offset:2px}
.note{text-align:center;max-width:44ch}
"""

SCRIPT = """
const b=document.getElementById('copy');
b.onclick=async()=>{await navigator.clipboard.writeText(location.href);
const was=b.textContent;b.textContent=b.dataset.done;setTimeout(()=>b.textContent=was,1600)};
"""


def language(req: web.Request) -> dict:
    wanted = req.headers.get("Accept-Language", "").lower()
    return {**TEXT["hu" if wanted.startswith("hu") else "en"],
            "lang": "hu" if wanted.startswith("hu") else "en"}


def respond(head: str, body: str, *, lang: str, color: str = "#0099ff", script: str = "",
            status: int = 200) -> web.Response:
    nonce = secrets.token_urlsafe(12)
    tail = f'<script nonce="{nonce}">{script}</script>' if script else ""
    return web.Response(
        status=status, content_type="text/html", charset="utf-8",
        text=f'<!DOCTYPE html>\n<html lang="{lang}"><head><meta charset="utf-8">\n'
             f'<meta name="viewport" content="width=device-width,initial-scale=1">\n{head}\n'
             f'<style nonce="{nonce}">{STYLE % {"color": color}}</style></head>\n'
             f"<body>{body}{tail}</body></html>\n",
        headers={
            "Content-Security-Policy":
                f"default-src 'none'; media-src 'self'; img-src 'self'; style-src 'nonce-{nonce}'; "
                f"script-src 'nonce-{nonce}'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
            "Cache-Control": "no-cache",
            "Vary": "Accept-Language",
        })


def clip_page(settings: Settings, clip_id: str, meta: dict, text: dict) -> web.Response:
    esc = lambda value: html.escape(str(value), quote=True)  # noqa: E731
    title, game = meta.get("title") or "Clip", meta.get("game", "")
    width, height = int(meta.get("width", 1920)), int(meta.get("height", 1080))
    color = meta.get("color", "#0099ff")
    page = f"{settings.public_url}/{clip_id}"
    # The revision makes Discord fetch a trimmed clip again: it caches a video
    # by its address for much longer than it caches the page.
    video = f"{page}/{meta['rev']}.mp4"
    thumb = f"{page}/{meta['rev']}.jpg"
    # https://docs.discord.com/developers/link-previews/overview: og:video plus
    # a video og:type plays inline, and without og:image there is no preview.
    tags = [
        ("name", "theme-color", color),
        ("name", "robots", "noindex"),
        ("property", "og:site_name", settings.site_name),
        ("property", "og:title", title),
        ("property", "og:url", page),
        ("property", "og:type", "video.other"),
        ("property", "og:video", video),
        ("property", "og:video:secure_url", video),
        ("property", "og:video:type", "video/mp4"),
        ("property", "og:video:width", width),
        ("property", "og:video:height", height),
        ("name", "twitter:card", "player"),
        ("name", "twitter:title", title),
        ("name", "twitter:player:stream", video),
        ("name", "twitter:player:stream:content_type", "video/mp4"),
        ("name", "twitter:player:width", width),
        ("name", "twitter:player:height", height),
    ]
    if meta.get("thumb"):
        tags += [
            ("property", "og:image", thumb),
            ("property", "og:image:width", meta["thumb"][0]),
            ("property", "og:image:height", meta["thumb"][1]),
            ("name", "twitter:image", thumb),
        ]
    head = "\n".join([f"<title>{esc(title)}</title>",
                      *(f'<meta {kind}="{name}" content="{esc(value)}">' for kind, name, value in tags)])
    if game and game.lower() not in title.lower():
        head += (f'\n<link rel="alternate" type="application/json+oembed" '
                 f'href="{page}/oembed.json" title="{esc(title)}">')

    seconds = round(meta.get("duration", 0))
    when = datetime.fromtimestamp(meta.get("recorded") or meta["created"], timezone.utc)
    facts = " · ".join(filter(None, [game, f"{seconds // 60}:{seconds % 60:02d}" if seconds else "",
                                     when.strftime("%Y-%m-%d")]))
    poster = f' poster="/{clip_id}/{meta["rev"]}.jpg"' if meta.get("thumb") else ""
    body = (f'<main><video src="/{clip_id}/{meta["rev"]}.mp4"{poster} controls autoplay playsinline></video>'
            f'<div class="row"><div><h1>{esc(title)}</h1><p>{esc(facts)}</p></div>'
            f'<div class="act"><button type="button" id="copy" data-done="{text["copied"]}">{text["copy"]}</button>'
            f'<a href="/{clip_id}.mp4" download>{text["download"]}</a></div></div></main>')
    response = respond(head, body, lang=text["lang"], color=color, script=SCRIPT)
    ratio = f"main,video{{--ratio:{width / height:.4f}}}"
    response.text = response.text.replace("</style>", f"{ratio}</style>", 1)
    return response


def message_page(title: str, line: str, text: dict, status: int = 200) -> web.Response:
    return respond(f"<title>{html.escape(title)}</title>",
                   f'<div class="note"><h1>{html.escape(title)}</h1><p>{html.escape(line)}</p></div>',
                   lang=text["lang"], status=status)


# ── the server ───────────────────────────────────────────────────────────────

def problem(status: int, why: str) -> web.Response:
    return web.json_response({"ok": False, "error": why}, status=status)


class ClipServer:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.library = Library(settings.data)
        # Space promised to uploads still arriving, so two at once cannot
        # both take the last of the room.
        self._arriving = 0

    def app(self) -> web.Application:
        app = web.Application(middlewares=[self._guard])
        r = app.router
        r.add_get("/", self.home)
        r.add_get("/healthz", self.health)
        r.add_get("/robots.txt", self.robots)
        r.add_get("/api/ping", self.ping)
        r.add_post("/api/clips", self.upload)
        r.add_get(f"/api/clips/{ID}", self.describe)
        r.add_put(f"/api/clips/{ID}", self.replace)
        r.add_patch(f"/api/clips/{ID}", self.edit)
        r.add_delete(f"/api/clips/{ID}", self.delete)
        r.add_put(f"/api/clips/{ID}/thumb", self.put_thumb)
        r.add_post(f"/api/clips/{ID}/new-link", self.new_link)
        r.add_get(f"/{ID}", self.page)
        r.add_get(f"/{ID}.mp4", self.video)
        r.add_get(f"/{ID}/oembed.json", self.oembed)
        r.add_get(f"/{ID}/{{rev:\\d+}}.mp4", self.video)
        r.add_get(f"/{ID}/{{rev:\\d+}}.jpg", self.thumb)
        app.cleanup_ctx.append(self._housekeeping)
        return app

    @web.middleware
    async def _guard(self, req: web.Request, handler) -> web.StreamResponse:
        if req.path.startswith("/api/"):
            given = req.headers.get("Authorization", "")
            if not hmac.compare_digest(given.encode(), f"Bearer {self.settings.token}".encode()):
                return problem(401, "The clip server does not accept this token.")
        try:
            response = await handler(req)
        except web.HTTPNotFound:
            if req.path.startswith("/api/"):
                return problem(404, "The clip server has no such clip.")
            text = language(req)
            response = message_page(text["gone"], text["gone_body"], text, status=404)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Robots-Tag"] = "noindex"
        response.headers["Referrer-Policy"] = "no-referrer"
        return response

    async def _housekeeping(self, _: web.Application):
        async def expire() -> None:
            while True:
                try:
                    await asyncio.to_thread(self.delete_expired)
                except OSError as exc:
                    log.warning("Deleting expired clips failed: %s", exc)
                await asyncio.sleep(3600)
        task = asyncio.create_task(expire()) if self.settings.keep_days > 0 else None
        yield
        if task:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

    def delete_expired(self) -> None:
        oldest = time.time() - self.settings.keep_days * 86400
        for clip_id in self.library.ids():
            meta = self.library.get(clip_id)
            if meta and meta["created"] < oldest:
                self.library.delete(clip_id)
                log.info("Deleted %s, older than %g days", clip_id, self.settings.keep_days)

    def _clip(self, req: web.Request) -> tuple[str, dict]:
        clip_id = req.match_info["id"]
        meta = self.library.get(clip_id)
        if meta is None:
            raise web.HTTPNotFound()
        return clip_id, meta

    def _links(self, clip_id: str) -> dict:
        return {"ok": True, "id": clip_id, "url": f"{self.settings.public_url}/{clip_id}"}

    # ── for Vice ──

    def _room(self, used: int) -> int:
        """The largest upload that fits right now."""
        free = shutil.disk_usage(self.settings.data).free - 512 * MB
        limits = [self.settings.max_upload, free - self._arriving]
        if self.settings.max_storage:
            limits.append(self.settings.max_storage - used - self._arriving)
        return max(0, min(limits))

    async def ping(self, _: web.Request) -> web.Response:
        used = await asyncio.to_thread(self.library.used)
        return web.json_response({"ok": True, "service": "vice-clips", "used_bytes": used,
                                  "clips": len(self.library.ids()), "room_bytes": self._room(used)})

    async def _receive(self, req: web.Request) -> Path | web.Response:
        """The request's body as a file, or the reason it was refused."""
        size = req.content_length
        if not size:
            return problem(411, "The upload has no size.")
        if size > self.settings.max_upload:
            return problem(413, f"The clip server takes clips up to {self.settings.max_upload // MB} MB.")
        if size > self._room(await asyncio.to_thread(self.library.used)):
            return problem(507, "The clip server is full. Delete some clips or raise MAX_STORAGE_GB.")
        target = self.library.incoming / f"{secrets.token_hex(8)}.mp4"
        self._arriving += size
        complete = False
        try:
            got = 0
            with target.open("wb") as fh:
                async for chunk in req.content.iter_chunked(MB):
                    if not got and chunk[4:8] != b"ftyp":
                        return problem(415, "Only MP4 clips can be uploaded.")
                    got += len(chunk)
                    await asyncio.to_thread(fh.write, chunk)
            complete = got == size
            return target if complete else problem(400, "The upload was cut short.")
        except ConnectionError:
            return problem(400, "The upload was cut short.")
        finally:
            self._arriving -= size
            if not complete:
                target.unlink(missing_ok=True)

    @staticmethod
    def _sent_meta(req: web.Request) -> dict:
        try:
            return clean_meta(json.loads(base64.b64decode(req.headers.get("X-Vice-Meta", ""))))
        except ValueError:
            return {}

    async def upload(self, req: web.Request) -> web.Response:
        received = await self._receive(req)
        if not isinstance(received, Path):
            return received
        clip_id = self.library.new_id()
        now = int(time.time())
        folder = self.library.folder(clip_id)
        folder.mkdir()
        received.replace(folder / "video.mp4")
        self.library.put(clip_id, {**self._sent_meta(req), "created": now, "rev": now})
        log.info("New clip %s", clip_id)
        return web.json_response(self._links(clip_id), status=201)

    async def replace(self, req: web.Request) -> web.Response:
        self._clip(req)
        received = await self._receive(req)
        if not isinstance(received, Path):
            return received
        try:
            clip_id, meta = self._clip(req)
        except web.HTTPNotFound:  # deleted while the new version was arriving
            received.unlink(missing_ok=True)
            raise
        received.replace(self.library.folder(clip_id) / "video.mp4")
        self.library.put(clip_id, {**meta, **self._sent_meta(req),
                                   "rev": max(int(time.time()), meta["rev"] + 1)})
        return web.json_response(self._links(clip_id))

    async def put_thumb(self, req: web.Request) -> web.Response:
        clip_id, meta = self._clip(req)
        data = await req.read()
        size = jpeg_size(data)
        if not size:
            return problem(415, "The thumbnail is not a JPEG.")
        (self.library.folder(clip_id) / "thumb.jpg").write_bytes(data)
        self.library.put(clip_id, {**meta, "thumb": size})
        return web.json_response(self._links(clip_id))

    async def describe(self, req: web.Request) -> web.Response:
        clip_id, meta = self._clip(req)
        return web.json_response({**self._links(clip_id), "clip": meta})

    async def edit(self, req: web.Request) -> web.Response:
        clip_id, meta = self._clip(req)
        try:
            changes = clean_meta(await req.json())
        except ValueError:
            return problem(400, "That is not JSON.")
        self.library.put(clip_id, {**meta, **changes})
        return web.json_response(self._links(clip_id))

    async def new_link(self, req: web.Request) -> web.Response:
        clip_id, _ = self._clip(req)
        fresh = self.library.new_id()
        self.library.folder(clip_id).rename(self.library.folder(fresh))
        return web.json_response(self._links(fresh))

    async def delete(self, req: web.Request) -> web.Response:
        clip_id, _ = self._clip(req)
        await asyncio.to_thread(self.library.delete, clip_id)
        log.info("Deleted %s", clip_id)
        return web.json_response({"ok": True})

    # ── for everybody ──

    async def home(self, req: web.Request) -> web.Response:
        text = language(req)
        return message_page(self.settings.site_name, text["home"], text)

    async def health(self, _: web.Request) -> web.Response:
        return web.Response(text="ok")

    async def robots(self, _: web.Request) -> web.Response:
        # Open on purpose: link previews are made by robots. Search engines
        # are kept out by the noindex on every page instead.
        return web.Response(text="User-agent: *\nAllow: /\n")

    async def page(self, req: web.Request) -> web.Response:
        clip_id, meta = self._clip(req)
        return clip_page(self.settings, clip_id, meta, language(req))

    async def oembed(self, req: web.Request) -> web.Response:
        """Puts the game above the title in Discord, which shows no
        description on a video embed."""
        _, meta = self._clip(req)
        return web.json_response({"version": "1.0", "type": "video",
                                  "author_name": meta.get("game", "")})

    def _file(self, req: web.Request, name: str, kind: str) -> web.FileResponse:
        clip_id, _ = self._clip(req)
        path = self.library.folder(clip_id) / name
        if not path.is_file():
            raise web.HTTPNotFound()
        # Private keeps a CDN in front from serving a clip after its deletion.
        return web.FileResponse(path, headers={"Content-Type": kind,
                                               "Cache-Control": "private, max-age=600"})

    async def video(self, req: web.Request) -> web.FileResponse:
        return self._file(req, "video.mp4", "video/mp4")

    async def thumb(self, req: web.Request) -> web.FileResponse:
        return self._file(req, "thumb.jpg", "image/jpeg")


# ── command line ─────────────────────────────────────────────────────────────

def list_clips(settings: Settings, library: Library) -> None:
    clips = [(meta, clip_id) for clip_id in library.ids() if (meta := library.get(clip_id))]
    for meta, clip_id in sorted(clips, key=lambda c: c[0]["created"], reverse=True):
        made = datetime.fromtimestamp(meta["created"]).strftime("%Y-%m-%d %H:%M")
        print(f"{clip_id}  {made}  {library.size(clip_id) / MB:7.1f} MB  {meta.get('title', '')}")
    limit = f" of {settings.max_storage / 1024 / MB:g} GB" if settings.max_storage else ""
    print(f"{len(clips)} clips, {library.used() / 1024 / MB:.2f} GB{limit}")


def main() -> None:
    settings = Settings()
    library = Library(settings.data)
    args = sys.argv[1:]
    if args == ["list"]:
        list_clips(settings, library)
    elif len(args) > 1 and args[0] == "delete":
        for clip_id in args[1:]:
            found = bool(re.fullmatch(r"[A-Za-z0-9]+", clip_id)) and library.delete(clip_id)
            print(f"{clip_id}: {'deleted' if found else 'no such clip'}")
    elif args:
        sys.exit(__doc__)
    else:
        settings.check()
        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
        library.open()
        log.info("Serving clips for %s", settings.public_url)
        web.run_app(ClipServer(settings).app(), host=settings.host, port=settings.port,
                    access_log=None, print=None)


if __name__ == "__main__":
    main()
