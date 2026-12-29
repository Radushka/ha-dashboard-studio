"""Photos and videos from a phone on a wall screen or TV (Pro, part of Send to screen).

In the iPhone's Photos app: pick photos or a video, Share, Studio, then a screen. The iPhone makes copies at the
screen's size and sends them here, one by one; the screen opens at once and fills in as they arrive. The phone then
is the remote: a swipe there moves the picture on the wall.

Privacy: the files live in the system's temporary folder, never in the configuration (so never in a backup), and are
deleted when the show ends: closed on the wall or the phone, nobody touched it for a while, or Home Assistant stops.
Each photo is written again without its hidden facts (the place it was taken). "Keep" is the person's own choice: it
copies the show into Home Assistant's Media, where the screensaver can use it.

GET  /api/hadash/show/screens                {pro, most, screens: [{id, name, tv, on}]}
POST /api/hadash/show/start                  {screen, items: [{kind, w, h, seconds?, thumb?}]} -> {show, where, waking}
POST /api/hadash/show/<show>/put/<n>         the file as the body (JPEG or MP4)
GET  /api/hadash/show/<show>                 where the show is now, for the phone
POST /api/hadash/show/<show>/do              {do: go|play|pause|end|keep, at?}
                                             {do: seek, time}: to this second of the video
                                             {do: item, at, w, h, seconds?, thumb?}: more about one item, once known
GET  /api/hadash/show/<show>/file/<n>?t=     the file for the wall (an <img> cannot send headers: a random token)
"""

from __future__ import annotations

import base64
import binascii
import logging
import secrets
import shutil
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Any

import voluptuous as vol
from aiohttp import web
from homeassistant.components import websocket_api
from homeassistant.components.http import HomeAssistantView
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.util import dt as dt_util

from .const import PRO, TVS
from .send import SEND, Sender
from .voice import VOICE, Wall

_LOGGER = logging.getLogger(__name__)

SHOWS = "hadash_phone_shows"
PATH = "/api/hadash/show"
MAX_ITEMS = 300
PHOTO_BYTES = 40 * 1024 * 1024
VIDEO_BYTES = 2 * 1024 * 1024 * 1024
# The disk keeps at least this much free.
SPARE_BYTES = 1024 * 1024 * 1024
THUMB_BYTES = 24 * 1024
MAX_SIDE = 2560
# A show ends by itself: nobody touched it, no screen shows it, or it is simply very old.
QUIET_FOR = 45 * 60
UNSEEN_FOR = 3 * 60
STALLED_FOR = 3 * 60
OLDEST = 4 * 3600

_HEADERS = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}


@dataclass
class Item:
    kind: str
    w: int
    h: int
    seconds: float = 0
    thumb: str = ""
    file: Path | None = None
    got: float = 0
    failed: bool = False
    busy: bool = False


@dataclass
class Show:
    id: str
    token: str
    user: str
    by: str
    screen: str
    where: str
    items: list[Item]
    folder: Path
    at: int = 0
    playing: bool = True
    # How far the video on the screen is, as the wall last said, and when it said so.
    second: float = 0
    timed: float = field(default_factory=time.monotonic)
    born: float = field(default_factory=time.monotonic)
    touched: float = field(default_factory=time.monotonic)
    fed: float = field(default_factory=time.monotonic)
    seen: float = field(default_factory=time.monotonic)
    listeners: set[Callable[[dict[str, Any]], None]] = field(default_factory=set)
    kept: str = ""
    ended: bool = False

    def item(self, n: int) -> dict[str, Any]:
        i = self.items[n]
        return {
            "kind": i.kind,
            "w": i.w,
            "h": i.h,
            "seconds": i.seconds,
            "thumb": i.thumb,
            "got": round(i.got, 2),
            "failed": i.failed,
            "url": f"{PATH}/{self.id}/file/{n}?t={self.token}" if i.file else "",
        }

    def state(self) -> dict[str, Any]:
        """All of it, for a wall that starts to show it."""
        return {"by": self.by, "at": self.at, "playing": self.playing, "items": [self.item(n) for n in range(len(self.items))]}

    def now(self) -> float:
        """How far the video is: the wall's last word, and the clock since then while it plays."""
        item = self.items[self.at]
        if item.kind != "video":
            return 0
        return min(item.seconds, self.second + (time.monotonic() - self.timed if self.playing and self.second else 0))

    def brief(self) -> dict[str, Any]:
        """For the phone: where the show is. No pictures, the phone has them."""
        return {"time": round(self.now(), 1), "at": self.at, "playing": self.playing, "seen": bool(self.listeners), "kept": self.kept, "ended": self.ended}

    @callback
    def tell(self, change: dict[str, Any]) -> None:
        for listener in list(self.listeners):
            listener(change)


def _clean_photo(source: Path, target: Path) -> tuple[int, int]:
    """The photo upright, at most the screen's size, without its hidden facts (place, camera). Its colors stay right."""
    from PIL import (  # Home Assistant ships Pillow; imported late to keep startup light.
        Image,
        ImageOps,
    )

    from .photos import _heif_ok

    _heif_ok()
    with Image.open(source) as opened:
        profile = opened.info.get("icc_profile")
        img = ImageOps.exif_transpose(opened)
        if max(img.size) > MAX_SIDE:
            img.thumbnail((MAX_SIDE, MAX_SIDE), Image.Resampling.LANCZOS)
        if img.mode != "RGB":
            img = img.convert("RGB")
            profile = None
        # A new picture from the pixels alone: nothing hidden comes along.
        img.info.clear()
        img.save(target, "JPEG", quality=88, optimize=True, progressive=True, **({"icc_profile": profile} if profile else {}))
        return img.size


def _thumb(value: Any) -> str:
    """The phone's small picture of an item, as an address the wall can show at once; "" when it is anything else."""
    if not isinstance(value, str) or not value or len(value) > THUMB_BYTES * 4 // 3 + 4:
        return ""
    try:
        data = base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError):
        return ""
    return f"data:image/jpeg;base64,{value}" if data.startswith(b"\xff\xd8\xff") else ""


def _number(value: Any, low: float, high: float, default: float) -> float:
    try:
        return max(low, min(high, float(value)))
    except (TypeError, ValueError, OverflowError):
        return default


def _second(value: Any) -> float | None:
    """A second in a video; anything else is no second at all."""
    second = _number(value, 0, 6 * 3600, -1)
    return second if second >= 0 else None


def _item(raw: dict[str, Any]) -> Item:
    return Item(
        kind="video" if raw.get("kind") == "video" else "photo",
        w=int(_number(raw.get("w"), 1, 20000, 4)),
        h=int(_number(raw.get("h"), 1, 20000, 3)),
        seconds=_number(raw.get("seconds"), 0, 6 * 3600, 0),
        thumb=_thumb(raw.get("thumb")),
    )


class Shows:
    """The shows of the home: at most one for each screen."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self.shows: dict[str, Show] = {}
        self.root = Path(tempfile.gettempdir()) / "hadash-show"
        self._sweep: Callable[[], None] | None = None

    async def start(self, user: Any, screen: dict[str, Any], raw: list[Any]) -> tuple[Show | None, bool]:
        """Opens the show on the screen. (None, False): the screen is off. The bool: a TV is waking up for it."""
        hass = self.hass
        sender: Sender = hass.data[SEND]
        walls = [w for w in hass.data[VOICE].walls.values() if w.screen == screen["id"]]
        hosts = [h for h, tv in hass.data[TVS].tvs.items() if tv.get("screen") == screen["id"]]
        if not walls and not hosts:
            return None, False
        for old in [s for s in self.shows.values() if s.screen == screen["id"]]:
            await self.end(old)
        items = [_item(r) for r in raw]
        show_id = secrets.token_hex(8)
        folder = self.root / show_id
        await hass.async_add_executor_job(lambda: folder.mkdir(parents=True, mode=0o700))
        by = (user.name or "").strip().split(" ")[0][:30]
        show = self.shows[show_id] = Show(show_id, secrets.token_urlsafe(18), user.id, by, screen["id"], screen["name"], items, folder)
        if self._sweep is None:
            self._sweep = async_track_time_interval(hass, self._tidy, timedelta(seconds=20), cancel_on_shutdown=True)
        sender.last = [screen["id"], *[s for s in sender.last if s != screen["id"]]]
        sender._save()
        for host in hosts:
            hass.async_create_background_task(sender._wake_tv(host), f"hadash wake {host}")
        command = {"action": "show", "show": show_id}
        for wall in walls:
            wall.send(command)
        return show, not walls

    @callback
    def joined(self, wall: Wall) -> None:
        """A screen started listening: a show that runs there is shown (again). A TV in another app may still count as
        listening while its page sleeps, so what start() sent is lost; its page joins anew when the app comes to the
        front (Kitchen TV, 29 Dec 2026). The same after a page loaded again in the middle of a show. A page that shows
        it already ignores this."""
        for show in self.shows.values():
            if show.screen == wall.screen:
                wall.send({"action": "show", "show": show.id})

    async def end(self, show: Show) -> None:
        if self.shows.pop(show.id, None) is None:
            return
        show.ended = True
        show.tell({"ended": True})
        show.listeners.clear()
        await self.hass.async_add_executor_job(lambda: shutil.rmtree(show.folder, ignore_errors=True))
        if not self.shows and self._sweep:
            self._sweep()
            self._sweep = None

    async def _tidy(self, _now: Any) -> None:
        now = time.monotonic()
        for show in list(self.shows.values()):
            if show.listeners:
                show.seen = now
            if now - show.fed > STALLED_FOR:
                # The phone went away before it sent everything: the show goes on with what is here.
                for n, item in enumerate(show.items):
                    if not item.file and not item.failed and not item.busy:
                        item.failed = True
                        show.tell({"item": n, **show.item(n)})
            # Once around with nobody touching it is always allowed: a photo stays 8 seconds.
            quiet = QUIET_FOR + sum(i.seconds or 8 for i in show.items)
            nothing = all(i.failed for i in show.items)
            if nothing or now - show.touched > quiet or now - show.seen > UNSEEN_FOR or now - show.born > OLDEST:
                await self.end(show)

    async def take(self, show: Show, n: int, request: web.Request) -> int:
        """One file from the phone, straight to the disk. The answer is an HTTP status."""
        item = show.items[n]
        if item.file or item.busy:
            return 200 if item.file else 409
        limit = VIDEO_BYTES if item.kind == "video" else PHOTO_BYTES
        total = request.content_length or 0
        if total > limit:
            return 413
        run = self.hass.async_add_executor_job
        free = (await run(shutil.disk_usage, show.folder)).free
        if free - total < SPARE_BYTES:
            return 507
        item.busy, item.failed = True, False
        raw = show.folder / f"{n}.part"
        done = show.folder / f"{n}.{'mp4' if item.kind == 'video' else 'jpg'}"
        got, told = 0, 0.0
        head = b""
        try:
            out = await run(raw.open, "wb")
            try:
                async for chunk in request.content.iter_chunked(256 * 1024):
                    if show.ended:
                        return 410
                    got += len(chunk)
                    # Checked again as it arrives: a sender may not tell the size, or tell it wrong.
                    if got > limit or got > total + SPARE_BYTES // 2:
                        return 413
                    if len(head) < 12:
                        head += chunk[:12]
                    await run(out.write, chunk)
                    now = time.monotonic()
                    show.fed = now
                    if total and now - told > 0.5:
                        told = now
                        item.got = min(0.99, got / total)
                        show.tell({"item": n, "got": round(item.got, 2)})
            finally:
                await run(out.close)
            if not got or (total and got < total):
                return 400
            if item.kind == "video":
                if head[4:8] != b"ftyp":
                    return 415
                await run(raw.rename, done)
            else:
                try:
                    item.w, item.h = await run(_clean_photo, raw, done)
                except Exception as err:  # noqa: BLE001 - not a picture, or one this home cannot open
                    _LOGGER.debug("A photo from a phone could not be opened: %s", err)
                    return 415
            if show.ended:
                return 410
            item.file, item.got = done, 1
            return 200
        finally:
            item.busy = False
            show.fed = time.monotonic()
            await run(lambda: raw.unlink(missing_ok=True))
            if show.ended:
                # It ended while this file was arriving: nothing stays behind.
                await run(lambda: shutil.rmtree(show.folder, ignore_errors=True))
            else:
                item.failed = item.file is None
                show.tell({"item": n, **show.item(n)})

    async def do(self, show: Show, what: str, at: int | None, auto: bool = False, second: float | None = None) -> bool:
        if not auto:
            show.touched = time.monotonic()
        if what == "end":
            await self.end(show)
            return True
        if what == "keep":
            return await self.keep(show)
        if what in ("seek", "time"):
            if second is None or second < 0:
                return False
            show.second, show.timed = second, time.monotonic()
            # "time" is only the wall's word on how far it is; "seek" is a wish, for the wall.
            if what == "seek":
                show.tell({"seek": round(second, 2)})
            return True
        if what == "go" and at is not None:
            at = max(0, min(len(show.items) - 1, at))
            if at != show.at:
                show.at, show.second = at, 0
        elif what in ("play", "pause"):
            show.second, show.timed = show.now(), time.monotonic()
            show.playing = what == "play"
        else:
            return False
        show.tell({"at": show.at, "playing": show.playing})
        return True

    async def keep(self, show: Show) -> bool:
        """The person's own choice: the show goes into Media, in "From phones", in a folder for the day."""
        if show.kept:
            return True
        dirs = self.hass.config.media_dirs
        base = dirs.get("local") or next(iter(dirs.values()), None)
        files = [i.file for i in show.items if i.file]
        if not base or not files:
            return False
        now = dt_util.now()
        folder = Path(base) / "From phones" / now.strftime("%Y-%m-%d")
        stamp = now.strftime("%H%M%S")

        def copy() -> None:
            folder.mkdir(parents=True, exist_ok=True)
            for n, file in enumerate(files, 1):
                shutil.copyfile(file, folder / f"{stamp}-{n:03d}{file.suffix}")

        try:
            await self.hass.async_add_executor_job(copy)
        except OSError as err:
            _LOGGER.warning("The photos from a phone could not be kept: %s", err)
            return False
        show.kept = f"From phones/{folder.name}"
        return True

    async def clear(self) -> None:
        for show in list(self.shows.values()):
            await self.end(show)
        await self.hass.async_add_executor_job(lambda: shutil.rmtree(self.root, ignore_errors=True))


# ---- The phone ----


def _json(data: dict[str, Any], status: int = 200) -> web.Response:
    return web.json_response(data, status=status, headers=_HEADERS)


def _pro(hass: HomeAssistant) -> bool:
    return hass.data[PRO].state()["plan"] != "free"


async def _body(request: web.Request) -> dict[str, Any]:
    try:
        data = await request.json()
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _mine(request: web.Request, show_id: str) -> Show | None:
    """The show, for the person who started it."""
    show = request.app["hass"].data[SHOWS].shows.get(show_id)
    return show if show and show.user == request["hass_user"].id else None


class ScreensView(HomeAssistantView):
    url = f"{PATH}/screens"
    name = "hadash:show:screens"

    async def get(self, request: web.Request) -> web.Response:
        hass: HomeAssistant = request.app["hass"]
        # Only screens that can show something now: a tablet that is on, or a TV that can be woken.
        screens = [s for s in hass.data[SEND].screens() if s["on"] or s["tv"]]
        return _json({"pro": _pro(hass), "most": MAX_ITEMS, "screens": screens})


class StartView(HomeAssistantView):
    url = f"{PATH}/start"
    name = "hadash:show:start"

    async def post(self, request: web.Request) -> web.Response:
        hass: HomeAssistant = request.app["hass"]
        if not _pro(hass):
            return _json({"error": "pro"}, 402)
        data = await _body(request)
        raw = [r for r in data.get("items") or [] if isinstance(r, dict)] if isinstance(data.get("items"), list) else []
        if not raw or len(raw) > MAX_ITEMS:
            return _json({"error": "items"}, 400)
        screen = next((s for s in hass.data[SEND].screens() if s["id"] == str(data.get("screen", ""))), None)
        if screen is None:
            return _json({"error": "screen"}, 404)
        show, waking = await hass.data[SHOWS].start(request["hass_user"], screen, raw)
        if show is None:
            return _json({"error": "off"}, 409)
        return _json({"show": show.id, "where": show.where, "waking": waking})


class PutView(HomeAssistantView):
    url = f"{PATH}/{{show_id:[a-f0-9]+}}/put/{{n:\\d{{1,3}}}}"
    name = "hadash:show:put"

    async def post(self, request: web.Request, show_id: str, n: str) -> web.Response:
        show = _mine(request, show_id)
        if show is None or int(n) >= len(show.items):
            return _json({"error": "ended"}, 410)
        status = await request.app["hass"].data[SHOWS].take(show, int(n), request)
        return _json({"ok": status == 200}, status)


class StateView(HomeAssistantView):
    url = f"{PATH}/{{show_id:[a-f0-9]+}}"
    name = "hadash:show:state"

    async def get(self, request: web.Request, show_id: str) -> web.Response:
        show = _mine(request, show_id)
        if show is None:
            return _json({"ended": True}, 410)
        # The phone is still here, perhaps busy for minutes with the copy of a long video.
        show.fed = time.monotonic()
        return _json(show.brief())


class DoView(HomeAssistantView):
    url = f"{PATH}/{{show_id:[a-f0-9]+}}/do"
    name = "hadash:show:do"

    async def post(self, request: web.Request, show_id: str) -> web.Response:
        show = _mine(request, show_id)
        if show is None:
            return _json({"ended": True}, 410)
        data = await _body(request)
        at = data.get("at")
        if data.get("do") == "item":
            if type(at) is not int or not 0 <= at < len(show.items):
                return _json({"ok": False}, 400)
            now, new = show.items[at], _item(data)
            now.w, now.h, now.seconds, now.thumb = new.w, new.h, new.seconds, new.thumb or now.thumb
            show.fed = time.monotonic()
            show.tell({"item": at, **show.item(at)})
            return _json({"ok": True, **show.brief()})
        ok = await request.app["hass"].data[SHOWS].do(show, str(data.get("do") or ""), at if type(at) is int else None, second=_second(data.get("time")))
        return _json({"ok": ok, **show.brief()}, 200 if ok else 400)


class FileView(HomeAssistantView):
    url = f"{PATH}/{{show_id:[a-f0-9]+}}/file/{{n:\\d{{1,3}}}}"
    name = "hadash:show:file"
    # An <img> or a <video> cannot send headers: the show's random token opens its files, and only while it lasts.
    requires_auth = False

    async def get(self, request: web.Request, show_id: str, n: str) -> web.StreamResponse:
        show = request.app["hass"].data[SHOWS].shows.get(show_id)
        if show is None or not secrets.compare_digest(show.token.encode(), request.query.get("t", "").encode()) or int(n) >= len(show.items):
            return web.Response(status=404, headers=_HEADERS)
        item = show.items[int(n)]
        if item.file is None:
            return web.Response(status=404, headers=_HEADERS)
        kind = "video/mp4" if item.kind == "video" else "image/jpeg"
        # Parts of a video on request (Range), so the player can start at once and jump. Never kept by the browser.
        return web.FileResponse(item.file, headers={**_HEADERS, "Content-Type": kind})


# ---- The wall ----


@websocket_api.websocket_command({vol.Required("type"): "hadash/show/subscribe", vol.Required("show"): str})
@callback
def ws_subscribe(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """Everything about the show once, then each change."""
    show: Show | None = hass.data[SHOWS].shows.get(msg["show"])
    if show is None:
        connection.send_error(msg["id"], "not_found", "The show has ended")
        return

    @callback
    def tell(change: dict[str, Any]) -> None:
        connection.send_message(websocket_api.event_message(msg["id"], change))

    @callback
    def stop() -> None:
        show.listeners.discard(tell)
        show.seen = time.monotonic()

    show.listeners.add(tell)
    show.seen = time.monotonic()
    connection.subscriptions[msg["id"]] = stop
    connection.send_result(msg["id"])
    tell(show.state())


@websocket_api.websocket_command(
    {
        vol.Required("type"): "hadash/show/do",
        vol.Required("show"): str,
        vol.Required("do"): vol.In(("go", "play", "pause", "end", "seek", "time")),
        vol.Optional("at"): int,
        vol.Optional("time"): vol.All(vol.Coerce(float), vol.Range(min=0, max=6 * 3600)),
        vol.Optional("auto", default=False): bool,
    }
)
@websocket_api.async_response
async def ws_do(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """A touch on the wall, or the wall's own next photo (auto)."""
    show = hass.data[SHOWS].shows.get(msg["show"])
    ok = await hass.data[SHOWS].do(show, msg["do"], msg.get("at"), msg["auto"], msg.get("time")) if show else False
    connection.send_result(msg["id"], {"ok": ok})


async def async_setup(hass: HomeAssistant) -> None:
    shows = hass.data[SHOWS] = Shows(hass)
    # Files of a show that Home Assistant could not end (a power cut).
    await shows.clear()
    for view in (ScreensView(), StartView(), PutView(), DoView(), FileView(), StateView()):
        hass.http.register_view(view)
    websocket_api.async_register_command(hass, ws_subscribe)
    websocket_api.async_register_command(hass, ws_do)

    async def stopping(_event: Any) -> None:
        await shows.clear()

    hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, stopping)
