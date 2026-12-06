"""Live video of a camera that is not a Eufy (a Tapo, 6 Dec 2026) through the go2rtc add-on, for screens that cannot
play WebRTC (Studio TV on the Apple TV).

Home Assistant's own HLS cuts a camera's video into pieces as long as the camera's keyframe gap (8 s on a Tapo), so a
TV plays it 10 to 20 s late. go2rtc gives the same video as fragmented MP4, frame by frame, about 1 s late. The Eufy
cameras are in go2rtc already (eufy_live); another camera is handed to go2rtc only while someone watches it:

1. A screen asks "hadash/camera/live" for a camera. Dashboard Studio reads the camera's own stream address from Home
   Assistant (its RTSP address) and adds it to go2rtc under "hadash_<object id>", once for every screen.
2. The screen plays http://<home assistant>:1984/api/stream.mp4?src=<name>. go2rtc opens the camera only while a
   screen reads it.
3. A minute after the last screen left, the stream is taken out of go2rtc again. Nothing is kept in go2rtc's
   settings, and leftovers from before a restart are taken out at start.

No change to the add-on's settings: go2rtc's API adds and removes streams at runtime.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from typing import Any

import aiohttp
import voluptuous as vol

from homeassistant.components import websocket_api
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


class Go2rtc:
    """go2rtc's API: add and remove a stream at runtime."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass

    async def _send(self, method: str, params: dict[str, str]) -> Any:
        session = async_get_clientsession(self.hass)
        async with session.request(method, go2rtc_url(self.hass) + "/api/streams", params=params,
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

    def __init__(self, hass: HomeAssistant, go2rtc: Go2rtc | None = None) -> None:
        self.hass = hass
        self.go2rtc = go2rtc or Go2rtc(hass)
        self.viewers: dict[str, int] = {}
        self.added: set[str] = set()
        self._later: dict[str, asyncio.TimerHandle] = {}
        self._lock = asyncio.Lock()

    async def join(self, entity_id: str) -> str:
        """Adds the camera to go2rtc (once) and gives the stream name. Raises when it cannot be added."""
        name = stream_name(entity_id)
        async with self._lock:
            if (h := self._later.pop(name, None)) is not None:
                h.cancel()
            if name not in self.added:
                try:
                    src = await stream_source(self.hass, entity_id)
                except HomeAssistantError as err:
                    raise LookupError("no camera") from err
                if not src:
                    raise LookupError("no stream")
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


def camera_lives(hass: HomeAssistant) -> CameraLives:
    return hass.data[KEY]


async def async_setup(hass: HomeAssistant) -> None:
    hass.data[KEY] = CameraLives(hass)
    websocket_api.async_register_command(hass, ws_camera_live)

    async def started(_e: Any = None) -> None:
        await camera_lives(hass).clean()

    async def stopping(_e: Any) -> None:
        await camera_lives(hass).stop()

    if hass.is_running:
        hass.async_create_task(started())
    else:
        hass.bus.async_listen_once("homeassistant_started", started)
    hass.bus.async_listen_once("homeassistant_stop", stopping)


@websocket_api.websocket_command({vol.Required("type"): "hadash/camera/live", vol.Required("entity_id"): cv.entity_id})
@websocket_api.async_response
async def ws_camera_live(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """Watch a camera that is not a Eufy through go2rtc. One event: {"step": "live", "src": <go2rtc stream name>}.
    Errors: "eufy" (use hadash/eufy/live), "no_stream" (the camera gives no stream address), "no_go2rtc"."""
    entity_id = msg["entity_id"]
    entry = er.async_get(hass).async_get(entity_id)
    if entry is not None and entry.platform == "eufy_security":
        connection.send_error(msg["id"], "eufy", "A Eufy camera: use hadash/eufy/live")
        return
    lives = camera_lives(hass)
    try:
        name = await lives.join(entity_id)
    except LookupError:
        connection.send_error(msg["id"], "no_stream", "This camera gives no stream address")
        return
    except Exception as err:  # noqa: BLE001 - go2rtc missing or not answering: the screen uses HLS
        _LOGGER.debug("go2rtc: could not add %s: %s", entity_id, err)
        connection.send_error(msg["id"], "no_go2rtc", "go2rtc cannot be reached")
        return

    @callback
    def leave() -> None:
        lives.leave(name)

    connection.subscriptions[msg["id"]] = leave
    connection.send_result(msg["id"])
    connection.send_message(websocket_api.event_message(msg["id"], {"step": "live", "src": name}))

