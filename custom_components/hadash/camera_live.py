"""Live video of a camera that is not a Eufy (a Tapo, a Reolink) through go2rtc, for screens that cannot play WebRTC
(Studio TV on the Apple TV).

Home Assistant's own HLS cuts a camera's video into pieces as long as the camera's keyframe gap (8 s on a Tapo), and
the Apple TV's player waits for whole pieces: 10 to 25 s late, with stalls (6 Dec 2026). go2rtc gives the same video
as fragmented MP4, frame by frame, about 1 s late. A camera is handed to go2rtc only while someone watches it:

1. A screen asks "hadash/camera/live" for a camera. Dashboard Studio reads the camera's own stream address from Home
   Assistant (its RTSP address) and adds it to go2rtc under "hadash_<object id>", once for every screen.
2. First choice, for everyone: Home Assistant's own go2rtc (the go2rtc integration, Docker and OS installs since
   2024.11). It cannot be reached from the network, so the screen reads the video through Home Assistant, signed in
   with its own token: /api/hadash/camera/live.mp4?src=<name>. Else the go2rtc add-on, read straight from port 1984.
   Without either, the screen plays Home Assistant's HLS. go2rtc opens the camera only while a screen reads it.
   A camera Home Assistant's own go2rtc already has under its entity id (Home Assistant's WebRTC, a wall or a browser
   showing it) is shared instead: one connection to the camera for everyone. A Tapo lets only a few in at once, and a
   second one of our own was refused (502, "just a still picture" on the Bedroom Apple TV, 7 Dec 2026).
3. A minute after the last screen left, the stream is taken out of go2rtc again. Nothing is written to any go2rtc
   settings (streams are added and removed at runtime), and leftovers from before a restart are taken out at start.
"""

from __future__ import annotations

import asyncio
from http import HTTPStatus
import logging
from collections.abc import Callable
from typing import Any

import aiohttp
from aiohttp import web
import voluptuous as vol

from homeassistant.components import websocket_api
from homeassistant.components.http import KEY_HASS, HomeAssistantView
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.aiohttp_client import async_get_clientsession

_LOGGER = logging.getLogger(__name__)

KEY = "hadash_camera_live"
GO2RTC = "http://localhost:1984/"
PREFIX = "hadash_"
# Kept this long after the last screen left: opening the camera again starts at once.
KEEP_S = 60.0


def go2rtc_url(hass: HomeAssistant) -> str:
    url = GO2RTC
    for entry in hass.config_entries.async_entries("webrtc"):
        url = entry.data.get("url") or url
    return url.rstrip("/")


def stream_name(entity_id: str) -> str:
    return PREFIX + entity_id.split(".", 1)[-1]


async def stream_source(hass: HomeAssistant, entity_id: str) -> str | None:
    """The camera's own stream address (RTSP), as Home Assistant's stream uses it."""
    from homeassistant.components.camera import async_get_stream_source  # noqa: PLC0415

    return await async_get_stream_source(hass, entity_id)


def builtin_go2rtc(hass: HomeAssistant) -> tuple[str, aiohttp.ClientSession] | None:
    """Home Assistant's own go2rtc (the go2rtc integration, 2024.11 and later): its address and its signed-in
    session. Home Assistant starts it with random credentials, reachable only from inside Home Assistant (a local
    socket). Not a public API: when a Home Assistant renames it, None, and the screens use the add-on or HLS."""
    config = hass.data.get("go2rtc")
    url, session = getattr(config, "url", None), getattr(config, "session", None)
    if not isinstance(url, str) or not url or session is None or getattr(session, "closed", True):
        return None
    return url.rstrip("/"), session


class Go2rtc:
    """go2rtc's API: add and remove a stream at runtime. Home Assistant's own go2rtc (builtin) or the add-on."""

    def __init__(self, hass: HomeAssistant, builtin: bool = False) -> None:
        self.hass = hass
        self.builtin = builtin

    def where(self) -> tuple[str, aiohttp.ClientSession]:
        if self.builtin:
            if (found := builtin_go2rtc(self.hass)) is None:
                raise ConnectionError("Home Assistant's own go2rtc is not there")
            return found
        return go2rtc_url(self.hass), async_get_clientsession(self.hass)

    async def _send(self, method: str, params: dict[str, str]) -> Any:
        url, session = self.where()
        async with session.request(method, url + "/api/streams", params=params,
                                   timeout=aiohttp.ClientTimeout(total=5)) as res:
            res.raise_for_status()
            return await res.json(content_type=None) if method == "GET" else None

    async def add(self, name: str, src: str) -> None:
        await self._send("PUT", {"name": name, "src": src})

    async def remove(self, name: str) -> None:
        await self._send("DELETE", {"src": name})

    async def names(self) -> list[str]:
        streams = await self._send("GET", {})
        return list(streams) if isinstance(streams, dict) else []


class CameraLives:
    """The cameras handed to go2rtc now, and the screens that watch each."""

    def __init__(self, hass: HomeAssistant, go2rtc: Go2rtc | None = None, share: bool = False) -> None:
        self.hass = hass
        self.go2rtc = go2rtc or Go2rtc(hass)
        self.viewers: dict[str, int] = {}
        self.added: set[str] = set()
        # Home Assistant's own go2rtc: its streams by entity id are used as they are, never added or taken out.
        self.share = share
        self.shared: set[str] = set()
        self._later: dict[str, asyncio.TimerHandle] = {}
        self._lock = asyncio.Lock()

    async def join(self, entity_id: str) -> str:
        """Adds the camera to go2rtc (once) and gives the stream name. Raises when it cannot be added."""
        name = stream_name(entity_id)
        async with self._lock:
            if (h := self._later.pop(name, None)) is not None:
                h.cancel()
            if self.share and name not in self.added:
                try:
                    theirs = entity_id in await self.go2rtc.names()
                except Exception as err:  # noqa: BLE001 - go2rtc not answering: adding ours says so
                    _LOGGER.debug("go2rtc: could not list streams: %s", err)
                    theirs = False
                if theirs:
                    self.shared.add(entity_id)
                    self.viewers[entity_id] = self.viewers.get(entity_id, 0) + 1
                    return entity_id
            if name not in self.added:
                try:
                    src = await stream_source(self.hass, entity_id)
                except HomeAssistantError as err:
                    raise LookupError("no camera") from err
                if not src:
                    raise LookupError("no stream")
                entry = er.async_get(self.hass).async_get(entity_id)
                platform = entry.platform if entry else ""
                if platform == "generic" and "://" in src and not src.startswith("ffmpeg:"):
                    # As Home Assistant's own WebRTC does for generic cameras: go2rtc reads them through ffmpeg.
                    src = "ffmpeg:" + src
                await self.go2rtc.add(name, src)
                self.added.add(name)
            self.viewers[name] = self.viewers.get(name, 0) + 1
        return name

    @callback
    def leave(self, name: str) -> None:
        self.viewers[name] = max(0, self.viewers.get(name, 0) - 1)
        if self.viewers[name] == 0 and name in self.added and name not in self._later:
            self._later[name] = self.hass.loop.call_later(KEEP_S, lambda: self.hass.async_create_task(self._drop(name)))

    async def _drop(self, name: str) -> None:
        async with self._lock:
            self._later.pop(name, None)
            if self.viewers.get(name, 0) > 0 or name not in self.added:
                return
            self.added.discard(name)
            try:
                await self.go2rtc.remove(name)
            except Exception as err:  # noqa: BLE001 - go2rtc away: nothing left to take out
                _LOGGER.debug("go2rtc: could not remove %s: %s", name, err)

    async def clean(self) -> None:
        """Takes out streams left in go2rtc from before a restart (only ours, by their name)."""
        try:
            for name in await self.go2rtc.names():
                if name.startswith(PREFIX) and name not in self.added:
                    await self.go2rtc.remove(name)
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("go2rtc: could not clean up: %s", err)

    async def stop(self) -> None:
        for h in self._later.values():
            h.cancel()
        self._later.clear()
        for name in list(self.added):
            self.viewers[name] = 0
            await self._drop(name)


def camera_lives(hass: HomeAssistant, builtin: bool = False) -> CameraLives:
    return hass.data[KEY][builtin]


async def async_setup(hass: HomeAssistant) -> None:
    hass.data[KEY] = {False: CameraLives(hass), True: CameraLives(hass, Go2rtc(hass, builtin=True), share=True)}
    websocket_api.async_register_command(hass, ws_camera_live)
    hass.http.register_view(LiveMP4View())

    async def started(_e: Any = None) -> None:
        for lives in hass.data[KEY].values():
            await lives.clean()

    async def stopping(_e: Any) -> None:
        for lives in hass.data[KEY].values():
            await lives.stop()

    if hass.is_running:
        hass.async_create_task(started())
    else:
        hass.bus.async_listen_once("homeassistant_started", started)
    hass.bus.async_listen_once("homeassistant_stop", stopping)


def mp4_path(name: str) -> str:
    return f"/api/hadash/camera/live.mp4?src={name}"


class LiveMP4View(HomeAssistantView):
    """go2rtc's fragmented MP4 of a camera in Home Assistant's own go2rtc, passed through to a signed-in screen.
    Home Assistant's go2rtc cannot be reached from the network, so the video goes through Home Assistant itself.
    Only streams this integration added for someone watching now (hadash/camera/live)."""

    url = "/api/hadash/camera/live.mp4"
    name = "api:hadash:camera_live"
    requires_auth = True

    async def get(self, request: web.Request) -> web.StreamResponse:
        hass = request.app[KEY_HASS]
        name = request.query.get("src", "")
        lives = camera_lives(hass, builtin=True)
        ours = name.startswith(PREFIX) and name in lives.added
        if not (ours or name in lives.shared) or (found := builtin_go2rtc(hass)) is None:
            return web.Response(status=HTTPStatus.NOT_FOUND)
        url, session = found
        # Kept as watched while the video flows, even if the screen's websocket blinks.
        lives.viewers[name] = lives.viewers.get(name, 0) + 1
        # mp4=flac: the camera's sound comes along (a full-screen camera on Studio TV), G.711 as FLAC, AAC as it is.
        params = {"src": name} | ({"mp4": "flac"} if request.query.get("mp4") == "flac" else {})
        try:
            async with session.get(url + "/api/stream.mp4", params=params,
                                   timeout=aiohttp.ClientTimeout(total=None, sock_connect=5, sock_read=20)) as res:
                if res.status != HTTPStatus.OK:
                    return web.Response(status=HTTPStatus.BAD_GATEWAY)
                out = web.StreamResponse(headers={"Cache-Control": "no-store"})
                out.content_type = res.headers.get("Content-Type", "video/mp4").split(";")[0]
                await out.prepare(request)
                async for chunk in res.content.iter_any():
                    await out.write(chunk)
                return out
        except (aiohttp.ClientError, TimeoutError, ConnectionResetError) as err:
            _LOGGER.debug("go2rtc: video of %s ended: %s", name, err)
            return web.Response(status=HTTPStatus.BAD_GATEWAY)
        finally:
            lives.leave(name)


@websocket_api.websocket_command({vol.Required("type"): "hadash/camera/live", vol.Required("entity_id"): cv.entity_id})
@websocket_api.async_response
async def ws_camera_live(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """Watch a camera that is not a Eufy through go2rtc, while subscribed. One event:
    {"step": "live", "path": "/api/hadash/camera/live.mp4?src=…"} through Home Assistant's own go2rtc (signed in with
    the screen's token), else {"step": "live", "src": <stream name>} in the go2rtc add-on (port 1984).
    Errors: "eufy" (use hadash/eufy/live), "no_stream" (the camera gives no stream address), "no_go2rtc"."""
    entity_id = msg["entity_id"]
    entry = er.async_get(hass).async_get(entity_id)
    if entry is not None and entry.platform == "eufy_security":
        connection.send_error(msg["id"], "eufy", "A Eufy camera: use hadash/eufy/live")
        return
    event: dict[str, Any] | None = None
    lives: CameraLives | None = None
    name = ""
    for builtin in (True, False):
        if builtin and builtin_go2rtc(hass) is None:
            continue
        lives = camera_lives(hass, builtin)
        try:
            name = await lives.join(entity_id)
        except LookupError:
            connection.send_error(msg["id"], "no_stream", "This camera gives no stream address")
            return
        except Exception as err:  # noqa: BLE001 - this go2rtc missing or not answering: the next one, then HLS
            _LOGGER.debug("go2rtc (%s): could not add %s: %s", "built in" if builtin else "add-on", entity_id, err)
            continue
        event = {"step": "live", "path": mp4_path(name)} if builtin else {"step": "live", "src": name}
        break
    if event is None or lives is None:
        connection.send_error(msg["id"], "no_go2rtc", "go2rtc cannot be reached")
        return
    joined = lives

    @callback
    def leave() -> None:
        joined.leave(name)

    connection.subscriptions[msg["id"]] = leave
    connection.send_result(msg["id"])
    connection.send_message(websocket_api.event_message(msg["id"], event))
