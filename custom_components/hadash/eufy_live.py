"""Eufy live: one owner in Home Assistant for every Eufy camera's live video, shared by every screen.

What we learned at the front door (26 Nov 2026):
1. Each screen woke the camera by itself. Two screens at once gave "already running" errors, and a screen that
   closed could stop the video another screen still watched.
2. The Eufy video lands in the go2rtc add-on under the camera's serial number, but the screens asked for it by
   the entity name. That only works once Home Assistant already calls the camera "streaming", so a screen that asked
   a moment too early got "does not support streaming" or an old still picture.
3. Cameras behind one HomeBase share one link, and that link carries one video at a time. A start for the doorbell
   ended the front door video in the same second. The screens' "fresh picture" wakes did exactly that, every few
   minutes, so a live front door video kept dropping.
4. A stop sent while a start is still on its way is lost, and the video then runs on with nobody watching.

What the owner does instead:
1. A screen says "I am watching" (hadash/eufy/live). The first one wakes the camera; the others join that video.
   Every screen plays it straight from go2rtc by its stream name (the serial number).
2. One video per HomeBase. A screen someone watches always wins over a fresh picture: a picture wake waits for its
   turn ("busy") and is skipped when the link stays taken. When two people watch two cameras of one HomeBase, the
   newest tap wins, and the other screen is told "busy" until the link is free.
3. While someone watches, a video that ends by itself is started again quietly, with growing pauses. Screens hear
   "waking", "live", "retrying", "busy", "resting" or "sleeping", so they can show calm words instead of a grey tile.
4. When the last screen leaves, the camera sleeps after a short wait, so a tile that opens full screen does not
   wake it twice. Also a video the owner did not start is stopped then, so it never blocks its HomeBase.
5. A sweeper stops leftover videos: a Eufy camera that streams with nobody watching it in go2rtc for a minute.
6. Wired cameras wake early: a ring or a person at the door starts the video before anyone taps, so it is ready
   when someone looks. Battery cameras are never woken early.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import time
from datetime import timedelta
from collections.abc import Callable
from typing import Any

import aiohttp
import voluptuous as vol

from homeassistant.components import websocket_api
from homeassistant.const import EVENT_STATE_CHANGED
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.util import dt as dt_util

from .eufy import EUFY, _camera, _not_running

_LOGGER = logging.getLogger(__name__)

KEY = "hadash_eufy_live"
ALREADY = "already_running"
# The last screen left: the camera sleeps after this wait, unless a screen comes back.
GRACE_S = 8.0
# Least time between a stop and the next start of the same camera. The Eufy add-on says "stopped" before it is, and a
# start sent too soon left it answering "already running" with no video until it restarted (the doorbell, 1 Jan 2027:
# the Cameras page opened and closed ten times in a row).
STOP_GAP_S = 3.0
# A start nobody asked for by hand (a page that opens, a fresh picture) waits this long, so a page that only flashes
# by wakes no camera at all.
SETTLE_S = 1.5
# A wake that gives no video in this time counts as failed.
WAKE_S = 20.0
# Pauses between tries after a failed wake; after the last one the owner rests and tries once a minute.
RETRY_S = (2.0, 4.0, 8.0, 15.0)
REST_S = 60.0
# A picture wake waits this long for a busy HomeBase, then gives up (the picture is simply not refreshed).
PICTURE_WAIT_S = 20.0
# An early wake (ring or person) holds the video this long when no screen joins.
EARLY_S = 25.0
# An early wake happens at most once in this time for each camera.
EARLY_GAP_S = 60.0
# Sensors of the camera's own device that start an early wake.
# Only a ring or a person: a doorbell also has motion, sound, pet and package sensors, which must not wake it.
EARLY_WORDS = ("_ringing", "person_detected", "motion_human")
# The sweeper: how often it looks, how long a video may stream unwatched, and the least time between two stops.
SWEEP_S = 30.0
UNWATCHED_S = 60.0
SWEEP_GAP_S = 120.0
# How long the HomeBase of each camera is remembered before it is asked again.
LINKS_S = 6 * 3600.0
GO2RTC = "http://localhost:1984/"
# The source the eufy_security integration gives each go2rtc stream between videos.
PLACEHOLDER = "tcp://127.0.0.1:65535"
# Self-repair. The Eufy add-on can get stuck (19 Dec 2026): it answers "already running" and sends no video,
# for every camera, until it restarts. A watched camera that fails to start this many times in this time
# (a failed wake, or a video that ends within SHORT_LIVE_S) makes the owner restart the add-on.
HEAL_FAILS = 3
HEAL_WINDOW_S = 180.0
SHORT_LIVE_S = 20.0
# At most one restart in this time, and at most this many in a day.
# Each restart signs in to the Eufy cloud again, and many sign-ins can bring a captcha or a block: keep it rare.
HEAL_GAP_S = 30 * 60.0
HEAL_DAY_MAX = 3
# A camera that still fails this soon after a restart has a problem of its own (weak Wi-Fi, no power):
# it starts no restart for this long, so one bad camera never keeps restarting the add-on for all of them.
HEAL_AFTER_S = 10 * 60.0
HEAL_IGNORE_S = 6 * 3600.0
# The add-on takes about a minute to come back: failures in this time after a restart do not count.
HEAL_SETTLE_S = 90.0
# Where the add-on's log is kept at each restart, to find the add-on's own bug later.
HEAL_LOGS = "hadash_eufy_heal"
# "Streaming" with no video in go2rtc for this long is a dry video: it is stopped and started again. A video this
# owner did not start itself (or started long ago and found dry on a new look) gets the shorter wait.
# go2rtc is asked every DRY_CHECK_S while a camera streams.
DRY_S = 8.0
DRY_FOUND_S = 3.0
DRY_CHECK_S = 2.0
# A start answered "already running" with no video arriving after this wait: a stale video, stopped and started again.
STALE_S = 3.0


def _device(hass: HomeAssistant, entity_id: str) -> dr.DeviceEntry | None:
    entry = er.async_get(hass).async_get(entity_id)
    if entry is None or entry.device_id is None:
        return None
    return dr.async_get(hass).async_get(entry.device_id)


def serial_of(hass: HomeAssistant, entity_id: str) -> str | None:
    """The camera's serial number. The eufy_security integration names the go2rtc stream after it.
    The device registry has no serial number for Eufy cameras: the serial is the device identifier."""
    device = _device(hass, entity_id)
    if device is None:
        return None
    for domain, ident in device.identifiers:
        if domain == EUFY and ident:
            return str(ident)
    return device.serial_number or None


def _device_entities(hass: HomeAssistant, entity_id: str) -> list[str]:
    entry = er.async_get(hass).async_get(entity_id)
    if entry is None or entry.device_id is None:
        return []
    return [e.entity_id for e in er.async_entries_for_device(er.async_get(hass), entry.device_id)]


def has_battery(hass: HomeAssistant, entity_id: str) -> bool:
    """A camera on a battery. The battery sensor counts even when it is turned off in Home Assistant: the Eufy
    integration turns most sensors off by default (the doorbell's battery sensor was off, so the doorbell was
    taken for a wired camera and woken for pictures until its battery was nearly empty)."""
    entry = er.async_get(hass).async_get(entity_id)
    if entry is None or entry.device_id is None:
        return False
    reg = er.async_get(hass)
    return any(
        e.domain == "sensor" and ("battery" in e.entity_id or str(e.unique_id).endswith("_battery"))
        for e in er.async_entries_for_device(reg, entry.device_id, include_disabled_entities=True)
    )


# A battery camera may still wake for a fresh picture while its battery is at least this full (a camera on a solar
# panel at 100 % loses nothing). Below it, only a tap wakes it.
PICTURE_BATTERY_MIN = 60


def battery_level(hass: HomeAssistant, entity_id: str) -> float | None:
    """The battery level of a Eufy device, in percent, or None when it is not known.
    The battery sensor is usually turned off by the Eufy integration, so its "debug" sensor is read too: that one
    is on by default and carries every property the Eufy add-on knows, the battery level among them."""
    entry = er.async_get(hass).async_get(entity_id)
    if entry is None or entry.device_id is None:
        return None
    reg = er.async_get(hass)
    for e in er.async_entries_for_device(reg, entry.device_id, include_disabled_entities=True):
        state = hass.states.get(e.entity_id)
        if state is None:
            continue
        uid = str(e.unique_id)
        if e.domain == "sensor" and uid.endswith("_device_battery"):
            try:
                return float(state.state)
            except ValueError:
                continue
        if e.domain == "binary_sensor" and uid.startswith("eufy_security_device_") and uid.endswith("_debug"):
            attrs = state.attributes
            props = attrs.get("properties") if isinstance(attrs.get("properties"), dict) else attrs
            level = props.get("battery")
            if isinstance(level, (int, float)) and not isinstance(level, bool):
                return float(level)
    return None


def picture_wake_allowed(hass: HomeAssistant, entity_id: str) -> bool:
    """A wired camera always; a battery camera only while its battery is well filled."""
    if not has_battery(hass, entity_id):
        return True
    level = battery_level(hass, entity_id)
    return level is not None and level >= PICTURE_BATTERY_MIN


def way_of(hass: HomeAssistant, entity_id: str) -> str:
    """RTSP when the camera's own RTSP switch is on, else P2P (Eufy's own link, as the Eufy app uses)."""
    for e in _device_entities(hass, entity_id):
        if e.startswith("switch.") and "rtsp" in e:
            state = hass.states.get(e)
            if state is not None and state.state == "on":
                return "rtsp"
    return "p2p"


def eufy_cameras(hass: HomeAssistant) -> list[str]:
    return [e.entity_id for e in er.async_get(hass).entities.values() if e.platform == EUFY and e.domain == "camera"]


class Links:
    """Which cameras share one HomeBase. Asked from the Eufy add-on itself (read only): each device's
    stationSerialNumber. A camera with its own link (a wall light, a standalone camera) is its own station.
    When the add-on cannot be asked, every camera that is not a station itself counts as behind one HomeBase:
    that is careful, never wrong in the bad way (two videos fighting)."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self.station: dict[str, str] = {}
        self.at = 0.0
        self.lock = asyncio.Lock()

    def _addon(self) -> str | None:
        for entry in self.hass.config_entries.async_entries(EUFY):
            host, port = entry.data.get("host"), entry.data.get("port", 3000)
            if host:
                return f"ws://{host}:{port}"
        return None

    async def refresh(self) -> None:
        async with self.lock:
            if time.monotonic() - self.at < LINKS_S and self.station:
                return
            url = self._addon()
            if url is None:
                return
            try:
                self.station = await asyncio.wait_for(self._ask(url), 15)
            except Exception as err:  # noqa: BLE001 - without the answer the careful grouping is used
                _LOGGER.debug("Eufy add-on: could not read the HomeBase of each camera: %s", err)
                self.at = time.monotonic() - LINKS_S + 300  # ask again in 5 minutes
                return
            self.at = time.monotonic()
            _LOGGER.debug("Eufy add-on: HomeBase of each camera: %s", self.station)

    async def _ask(self, url: str) -> dict[str, str]:
        session = async_get_clientsession(self.hass)
        found: dict[str, str] = {}
        async with session.ws_connect(url, heartbeat=10) as ws:
            n = 0

            async def ask(command: dict[str, Any]) -> dict[str, Any]:
                nonlocal n
                n += 1
                mid = f"hadash-{n}"
                await ws.send_str(json.dumps({"messageId": mid, **command}))
                async for msg in ws:
                    if msg.type != aiohttp.WSMsgType.TEXT:
                        break
                    data = json.loads(msg.data)
                    if data.get("type") == "result" and data.get("messageId") == mid:
                        return data
                raise ConnectionError("the add-on closed the link")

            await ask({"command": "set_api_schema", "schemaVersion": 21})
            state = (await ask({"command": "start_listening"})).get("result", {}).get("state", {})
            stations = set(state.get("stations") or [])
            for serial in state.get("devices") or []:
                if serial in stations:
                    found[serial] = serial
                    continue
                answer = await ask({"command": "device.get_properties", "serialNumber": serial})
                props = answer.get("result", {}).get("properties", {}) if answer.get("success") else {}
                found[serial] = props.get("stationSerialNumber") or "homebase"
        return found

    def of(self, hass: HomeAssistant, entity_id: str) -> str:
        serial = serial_of(hass, entity_id) or entity_id
        if serial in self.station:
            return self.station[serial]
        # Not known (yet): the careful guess. Models T84A1 (wall light) and T8400 (indoor) have their own link.
        return serial if serial[:5] in ("T84A1", "T8400") else "homebase"


class Viewer:
    def __init__(self, send: Callable[[dict[str, Any]], None], picture: bool, warm: bool = False, auto: bool = False) -> None:
        self.send = send
        self.picture = picture
        # Nobody asked by hand: a page that opened, a fresh picture, or a warm start.
        self.auto = auto
        # A warm start (the Cameras page's next camera, started early): ranks as a picture, and gives way at once
        # when its HomeBase is busy, so it never ends or delays a video that someone watches.
        self.warm = warm
        self.at = time.monotonic()


class Live:
    """The live video of one camera, and the screens that watch it."""

    def __init__(self, owner: Lives, entity_id: str) -> None:
        self.owner = owner
        self.hass = owner.hass
        self.entity_id = entity_id
        self.viewers: dict[int, Viewer] = {}
        self.step = "sleeping"
        self.why = ""
        self.task: asyncio.Task | None = None
        self.held_until = 0.0
        self.next_viewer = 0
        self.early_at = -EARLY_GAP_S  # not 0: this clock starts at 0 when the machine starts, and a ring then was missed
        self.woke_at = -WAKE_S
        self.live_at = 0.0
        self.fails: list[float] = []
        self.dry_since = 0.0
        self.dry_checked = 0.0
        self.dries = 0
        self.stopped_at = -STOP_GAP_S
        self.joined_at = 0.0

    # The screens

    def join(
        self, send: Callable[[dict[str, Any]], None], picture: bool = False, warm: bool = False, auto: bool = False
    ) -> Callable[[], None]:
        self.next_viewer += 1
        viewer = self.next_viewer
        if not self.viewers:
            self.joined_at = time.monotonic()
        self.viewers[viewer] = Viewer(send, picture or warm, warm, auto or picture or warm)
        send(self.message())
        self._ensure_running()

        @callback
        def leave() -> None:
            self.viewers.pop(viewer, None)

        return leave

    def hold(self, seconds: float) -> None:
        """Keep the video for a while without a screen (an early wake)."""
        self.held_until = max(self.held_until, time.monotonic() + seconds)
        self._ensure_running()

    def wanted(self) -> bool:
        return bool(self.viewers) or time.monotonic() < self.held_until

    def watched(self) -> bool:
        """Someone looks at the video (not only a fresh picture)."""
        return any(not v.picture for v in self.viewers.values()) or time.monotonic() < self.held_until

    def too_soon(self) -> float:
        """Seconds to wait before a start may be sent: after a stop, and while only a passing page asks."""
        now = time.monotonic()
        wait = self.stopped_at + STOP_GAP_S - now
        if now >= self.held_until and all(v.auto for v in self.viewers.values()):
            wait = max(wait, self.joined_at + SETTLE_S - now)
        return max(0.0, wait)

    def rank(self) -> tuple[int, float]:
        """Who gets the HomeBase: someone watching beats a picture wake; then the newest tap wins."""
        watching = [v.at for v in self.viewers.values() if not v.picture]
        if watching:
            return (2, max(watching))
        if time.monotonic() < self.held_until:
            return (1, self.held_until)
        return (0, max((v.at for v in self.viewers.values()), default=0.0))

    def message(self) -> dict[str, Any]:
        msg: dict[str, Any] = {"step": self.step, "way": way_of(self.hass, self.entity_id)}
        src = serial_of(self.hass, self.entity_id)
        if src:
            msg["src"] = src
        if self.why:
            msg["why"] = self.why
        return msg

    def _say(self, step: str, why: str = "") -> None:
        if step == self.step and why == self.why:
            return
        self.step, self.why = step, why
        msg = self.message()
        for viewer in list(self.viewers.values()):
            viewer.send(msg)

    # The camera

    def streaming(self) -> bool:
        camera = _camera(self.hass, self.entity_id)
        live = getattr(camera, "is_streaming", None)
        if isinstance(live, bool):
            return live
        state = self.hass.states.get(self.entity_id)
        return state is not None and state.state == "streaming"

    async def _call(self, service: str) -> None:
        await self.hass.services.async_call(EUFY, service, target={"entity_id": self.entity_id}, blocking=True)

    async def _wake(self, way: str) -> bool:
        """Start the video. True once the camera streams. Another start a moment earlier counts as success."""
        self.woke_at = time.monotonic()
        try:
            await asyncio.wait_for(self._call(f"start_{way}_livestream"), WAKE_S)
        except asyncio.TimeoutError:
            self.why = "no answer from the camera"
        except Exception as err:  # noqa: BLE001 - the camera's answer decides what happens next
            if ALREADY not in str(err) and getattr(err, "error_code", None) != f"device_livestream_{ALREADY}":
                self.why = str(err)[:120]
                _LOGGER.debug("%s: wake failed: %s", self.entity_id, err)
                return False
            if way == "p2p" and not await self._stale_cleared():
                return False
        until = time.monotonic() + WAKE_S
        while time.monotonic() < until:
            if self.streaming():
                return True
            if not self.wanted() or self.owner.blocked(self):
                return False
            await asyncio.sleep(0.5)
        self.why = self.why or "the camera did not send video"
        return False

    async def _dry(self) -> bool:
        """The Eufy integration says "streaming", but no video arrives in go2rtc (the Front Door, 24 Dec 2026).

        After a broken video the integration can keep "streaming" for ever: it restarted the video by itself, the
        add-on dropped it, and the news never came. This owner then said "live" to every screen and never sent a
        start, so the screens showed "The live view could not start" and the picture stayed old for 20 hours,
        until a stop was sent by hand. So "live" is only said while video really arrives: a dry video is stopped
        (the add-on answers "not running", which sets the integration right) and the loop wakes the camera again.
        True when the loop should go round again without saying "live"."""
        now = time.monotonic()
        if now - self.dry_checked < DRY_CHECK_S:
            return bool(self.dry_since) and self.step != "live"
        self.dry_checked = now
        flows = await self.owner.video_flows(self.entity_id)
        if flows is not False:
            self.dry_since = 0.0
            if flows:
                self.dries = 0
            return False
        self.dry_since = self.dry_since or now
        if now - self.dry_since < (DRY_S if self.step == "live" or now - self.woke_at < WAKE_S else DRY_FOUND_S):
            if self.step == "live":
                return False
            # Not yet shown as live: wait for the video before saying so.
            self._say("waking" if self.step in ("sleeping", "waking", "busy") else "retrying")
            await asyncio.sleep(0.5)
            return True
        self.dry_since = 0.0
        self.live_at = 0.0
        _LOGGER.warning("%s says it is streaming, but no video arrives, so Dashboard Studio stops it and starts it again", self.entity_id)
        try:
            await asyncio.wait_for(self._call("stop_p2p_livestream"), WAKE_S)
        except Exception as err:  # noqa: BLE001 - "not running" is the expected answer
            if not isinstance(err, asyncio.TimeoutError) and not _not_running(err):
                _LOGGER.debug("%s: stop of a dry video failed: %s", self.entity_id, err)
        if self.streaming():
            self._set_idle()
        # Each dry video in a row is a failed start: enough of them while someone watches reach the repair, and the
        # pauses grow, so an add-on that takes starts but sends nothing is not asked every few seconds for ever.
        self.dries += 1
        self.why = "the Eufy add-on sends no video"
        if self.watched():
            await self._failed()
        if self.dries <= len(RETRY_S):
            self._say("retrying", self.why)
            await self._pause(RETRY_S[self.dries - 1])
        else:
            self._say("resting", self.why)
            await self._pause(REST_S)
        return True

    def _set_idle(self) -> None:
        """The integration still says "streaming" after the stop (without the add-on's "stopped" news it never
        changes): set its status to idle the way its own "stopped" handler does, so the next start is a real one."""
        camera = _camera(self.hass, self.entity_id)
        product = getattr(camera, "product", None)
        idle = getattr(type(getattr(product, "stream_status", None)), "IDLE", None)
        if product is None or idle is None:
            return
        product.stream_status = idle
        try:
            camera.async_write_ha_state()
        except Exception:  # noqa: BLE001 - the status is what matters
            pass

    async def _stale_cleared(self) -> bool:
        """"Already running" can be another screen's start (fine) or a stale video in the add-on that sends
        nothing (19 Dec 2026). go2rtc tells: no bytes after a moment means stale, so it is stopped and started
        once more. That clears one camera without restarting the add-on for all of them. False when it failed."""
        await asyncio.sleep(STALE_S)
        if await self.owner.video_flows(self.entity_id) is not False:
            return True
        _LOGGER.debug("%s: the add-on says the video runs, but none arrives: stop and start again", self.entity_id)
        try:
            await asyncio.wait_for(self._call("stop_p2p_livestream"), WAKE_S)
        except Exception:  # noqa: BLE001 - "not running" is fine here
            pass
        await asyncio.sleep(2.0)
        try:
            await asyncio.wait_for(self._call("start_p2p_livestream"), WAKE_S)
        except Exception as err:  # noqa: BLE001
            self.why = "the Eufy add-on sends no video"
            _LOGGER.debug("%s: start after the stop failed: %s", self.entity_id, err)
            return False
        return True

    async def sleep(self, way: str) -> None:
        """Put the camera back to sleep. A start still on its way is waited for first: a stop sent before the
        video arrives is lost, and the video then runs with nobody watching. A video that already ended gets no
        stop, so the log stays quiet."""
        until = self.woke_at + WAKE_S
        while not self.streaming() and time.monotonic() < until and not self.wanted():
            await asyncio.sleep(0.2)
        if self.wanted() or not self.streaming():
            return
        # Home Assistant may still say "streaming" after Eufy ended the video (the integration misses that news).
        # The bytes in go2rtc tell the truth: no video arriving means there is nothing to stop.
        if way == "p2p" and await self.owner.video_flows(self.entity_id) is False:
            _LOGGER.debug("%s: the video had already ended, so no stop is sent", self.entity_id)
            return
        try:
            # Never wait for ever: an add-on that does not answer would hold this camera's task, and no screen
            # could start the camera again.
            await asyncio.wait_for(self._call(f"stop_{way}_livestream"), WAKE_S)
        except asyncio.TimeoutError:
            _LOGGER.debug("%s: no answer to the stop", self.entity_id)
        except Exception as err:  # noqa: BLE001
            if not _not_running(err):
                _LOGGER.debug("%s: stop failed: %s", self.entity_id, err)
        finally:
            self.stopped_at = time.monotonic()

    def _ensure_running(self) -> None:
        if self.task is None or self.task.done():
            self.task = self.hass.async_create_background_task(self._run(), f"hadash eufy live {self.entity_id}")

    async def _run(self) -> None:
        await self.owner.links.refresh()
        way = way_of(self.hass, self.entity_id)
        tries = 0
        busy_since: float | None = None
        cancelled = False
        try:
            while True:
                if not self.wanted():
                    # The last screen left: wait a moment, a full screen view may open right after the tile.
                    left = time.monotonic()
                    while not self.wanted() and time.monotonic() - left < GRACE_S:
                        await asyncio.sleep(0.5)
                    if not self.wanted():
                        break
                if self.owner.blocked(self):
                    # Another camera of the same HomeBase is watched: wait for the link. A picture gives up.
                    busy_since = busy_since or time.monotonic()
                    # Its video ends because another camera took the HomeBase: that is no failure.
                    self.live_at = 0.0
                    self._say("busy")
                    waited = time.monotonic() - busy_since
                    if not self.watched():
                        for key, viewer in list(self.viewers.items()):
                            if viewer.warm or (viewer.picture and waited > PICTURE_WAIT_S):
                                viewer.send({**self.message(), "step": "busy", "gave_up": True})
                                self.viewers.pop(key, None)
                    await asyncio.sleep(1.0)
                    continue
                busy_since = None
                if self.streaming():
                    if way == "p2p" and await self._dry():
                        continue
                    tries = 0
                    self._say("live")
                    await asyncio.sleep(1.0)
                    continue
                self.dry_since = 0.0
                # Not streaming while someone wants it: first wake, or the video ended by itself.
                if self.live_at and time.monotonic() - self.live_at < SHORT_LIVE_S and self.watched():
                    # The video ended a few seconds after it started: what a stuck add-on does.
                    await self._failed()
                self.live_at = 0.0
                self._say("waking" if self.step in ("sleeping", "waking", "busy") else "retrying")
                if (wait := self.too_soon()) > 0:
                    await asyncio.sleep(min(wait, 0.25))
                    continue
                if await self._wake(way):
                    tries = 0
                    self.why = ""
                    self.live_at = time.monotonic()
                    self._say("live")
                    continue
                if not self.wanted() or self.owner.blocked(self):
                    continue
                if self.watched():
                    await self._failed()
                tries += 1
                if tries <= len(RETRY_S):
                    self._say("retrying", self.why)
                    await self._pause(RETRY_S[tries - 1])
                else:
                    # Many tries in a row: the camera or its link is down. Rest, and try again once a minute.
                    self._say("resting", self.why)
                    await self._pause(REST_S)
        except asyncio.CancelledError:
            # Home Assistant stops: nothing more is sent, so the shutdown never waits for a camera.
            cancelled = True
            raise
        finally:
            if not cancelled and not self.owner.blocked(self):
                await self.sleep(way)
            self.why = ""
            self._say("sleeping")
            # A screen came back while the camera was put to sleep: wake it again for that screen.
            if not cancelled and self.wanted() and self.hass.is_running:
                self.task = None
                self._ensure_running()

    async def _failed(self) -> None:
        """One failed start while a screen watches. Enough of them in a short time ask the owner to repair."""
        now = time.monotonic()
        if self.owner.healed and now - self.owner.healed[-1] < HEAL_SETTLE_S:
            return
        self.fails = [t for t in self.fails if now - t < HEAL_WINDOW_S] + [now]
        if len(self.fails) >= HEAL_FAILS:
            self.fails = []
            await self.owner.heal(self)

    async def _pause(self, seconds: float) -> None:
        until = time.monotonic() + seconds
        while time.monotonic() < until and self.wanted() and not self.owner.blocked(self):
            await asyncio.sleep(0.5)


class Pictures:
    """When each Eufy camera's picture really changed, for the picture's age on the screens.

    The Front Door, 19 Dec 2026: the tile said "1 min ago" over a picture from 4:22 AM. Eufy keeps the camera's
    picture from its last live video only; a detection's picture goes to the separate event image entity, and a
    wake whose video never arrives ("no data for 5 seconds") changes the camera's state but not its picture. So
    neither the event image's time nor the camera's last change is the time of the picture on screen.
    The owner looks at the picture itself each time a video ends: a new picture gets the time of that moment, the
    same picture keeps its old time. On the first look (Home Assistant started) Eufy shows its last event
    picture, so that picture gets the event image's time."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self.at: dict[str, float] = {}
        self.sums: dict[str, str] = {}
        self.subs: dict[int, Callable[[dict[str, Any]], None]] = {}
        self._next = 0

    def message(self) -> dict[str, Any]:
        return {"pictures": {entity_id: round(at * 1000) for entity_id, at in self.at.items()}}

    def join(self, send: Callable[[dict[str, Any]], None]) -> Callable[[], None]:
        self._next += 1
        key = self._next
        self.subs[key] = send
        send(self.message())
        return lambda: self.subs.pop(key, None) and None

    def event_picture_time(self, entity_id: str) -> float | None:
        """The time of Eufy's last event picture: the state of the image entity on the camera's device."""
        reg = er.async_get(self.hass)
        entry = reg.async_get(entity_id)
        if entry is None or entry.device_id is None:
            return None
        for e in er.async_entries_for_device(reg, entry.device_id):
            if e.domain != "image":
                continue
            state = self.hass.states.get(e.entity_id)
            at = dt_util.parse_datetime(state.state) if state is not None else None
            if at is not None:
                return at.timestamp()
        return None

    async def look(self, entity_id: str, fresh_start: bool = False) -> None:
        """Look at the camera's picture now. fresh_start: the camera has just come (back) to Home Assistant, so a
        changed picture is Eufy's event picture, not a frame from a video."""
        camera = _camera(self.hass, entity_id)
        if camera is None or not hasattr(camera, "async_camera_image"):
            return
        try:
            image = await camera.async_camera_image()
        except Exception:  # noqa: BLE001 - no picture now: keep what we know
            return
        if not image:
            return
        digest = hashlib.sha1(bytes(image)).hexdigest()
        old = self.sums.get(entity_id)
        self.sums[entity_id] = digest
        if old == digest:
            return
        at = self.event_picture_time(entity_id) if old is None or fresh_start else time.time()
        if at is None:
            return
        self.at[entity_id] = at
        msg = self.message()
        for send in list(self.subs.values()):
            send(msg)

    async def look_all(self) -> None:
        for entity_id in eufy_cameras(self.hass):
            if entity_id not in self.sums:
                await self.look(entity_id)


class Lives:
    """Every Eufy camera's Live, one video per HomeBase, the sweeper, and the early wake on a ring or a person."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self.lives: dict[str, Live] = {}
        self.links = Links(hass)
        self.unwatched_since: dict[str, float] = {}
        self.swept_at: dict[str, float] = {}
        self.pictures = Pictures(hass)
        self.healed: list[float] = []
        self.ignored_until: dict[str, float] = {}

    def _addon_slug(self) -> str | None:
        """The Eufy add-on's slug, from the address the eufy_security integration uses (its host name)."""
        for entry in self.hass.config_entries.async_entries(EUFY):
            host = str(entry.data.get("host") or "")
            # The add-on's own host name ("402f1039-eufy-security-ws"), never an IP address or another machine.
            if "eufy" in host and "." not in host and ":" not in host:
                return host.replace("-", "_")
        return None

    async def _keep_log(self, slug: str) -> None:
        """The add-on's log from the moment it got stuck, kept in /config/hadash_eufy_heal (at most 10 files)."""
        token = os.environ.get("SUPERVISOR_TOKEN")
        if not token:
            return
        try:
            async with async_get_clientsession(self.hass).get(
                f"http://supervisor/addons/{slug}/logs", headers={"Authorization": f"Bearer {token}"},
                timeout=aiohttp.ClientTimeout(total=10),
            ) as res:
                text = await res.text()
        except Exception as err:  # noqa: BLE001 - the restart matters more than the log
            _LOGGER.debug("Could not read the Eufy add-on log: %s", err)
            return
        folder = self.hass.config.path(HEAL_LOGS)
        name = dt_util.now().strftime("%Y-%m-%d-%H%M%S") + ".log"
        lines = text.splitlines()[-600:]

        def write() -> None:
            os.makedirs(folder, exist_ok=True)
            with open(os.path.join(folder, name), "w", encoding="utf-8") as f:
                f.write("\n".join(lines) + "\n")
            for old in sorted(os.listdir(folder))[:-10]:
                os.remove(os.path.join(folder, old))

        try:
            await self.hass.async_add_executor_job(write)
        except OSError as err:
            _LOGGER.debug("Could not keep the Eufy add-on log: %s", err)

    async def heal(self, live: Live) -> bool:
        """Restart the Eufy add-on, because a watched camera keeps failing to start. Limits keep it rare.
        True when the restart was asked."""
        now = time.monotonic()
        name = live.entity_id
        if now < self.ignored_until.get(name, 0.0):
            return False
        if self.healed and now - self.healed[-1] < HEAL_AFTER_S:
            # Still failing right after a restart: this camera's own trouble, not the add-on's.
            self.ignored_until[name] = now + HEAL_IGNORE_S
            _LOGGER.warning("%s still does not start after the Eufy add-on restarted, so it starts no more restarts for 6 hours", name)
            return False
        self.healed = [t for t in self.healed if now - t < 24 * 3600.0]
        if (self.healed and now - self.healed[-1] < HEAL_GAP_S) or len(self.healed) >= HEAL_DAY_MAX:
            return False
        slug = self._addon_slug()
        if slug is None or not self.hass.services.has_service("hassio", "addon_restart"):
            return False
        # Eufy asks for a sign-in (a captcha or a code): a restart would not help, and could make Eufy block us.
        if any(flow["handler"] == EUFY for flow in self.hass.config_entries.flow.async_progress()):
            return False
        self.healed.append(now)
        await self._keep_log(slug)
        _LOGGER.warning("The Eufy add-on sends no video (%s failed to start %d times), so Dashboard Studio restarts it", name, HEAL_FAILS)
        live.why = "restarting the Eufy add-on"
        try:
            await self.hass.services.async_call("hassio", "addon_restart", {"addon": slug}, blocking=False)
        except Exception as err:  # noqa: BLE001 - a restart that cannot be asked changes nothing
            _LOGGER.warning("Could not restart the Eufy add-on: %s", err)
            return False
        return True

    def get(self, entity_id: str) -> Live:
        live = self.lives.get(entity_id)
        if live is None:
            live = self.lives[entity_id] = Live(self, entity_id)
        return live

    def blocked(self, live: Live) -> bool:
        """True when another camera of the same HomeBase is wanted by someone with a higher rank."""
        link = self.links.of(self.hass, live.entity_id)
        mine = live.rank()
        for other in self.lives.values():
            if other is live or not other.wanted() or self.links.of(self.hass, other.entity_id) != link:
                continue
            if other.rank() > mine:
                return True
        return False

    def _camera_for(self, sensor_id: str) -> str | None:
        """The Eufy camera of the same device as this sensor, for a wired camera only."""
        reg = er.async_get(self.hass)
        entry = reg.async_get(sensor_id)
        if entry is None or entry.device_id is None or entry.platform != EUFY:
            return None
        for e in er.async_entries_for_device(reg, entry.device_id):
            if e.domain == "camera" and not has_battery(self.hass, e.entity_id):
                return e.entity_id
        return None

    async def _go2rtc_streams(self) -> dict[str, Any] | None:
        """go2rtc's streams, or None when go2rtc cannot be asked."""
        url = GO2RTC
        for entry in self.hass.config_entries.async_entries("webrtc"):
            url = entry.data.get("url") or url
        try:
            async with async_get_clientsession(self.hass).get(url.rstrip("/") + "/api/streams", timeout=aiohttp.ClientTimeout(total=5)) as res:
                streams = await res.json(content_type=None)
        except Exception:  # noqa: BLE001
            return None
        return streams if isinstance(streams, dict) else None

    async def _watched_in_go2rtc(self) -> dict[str, int] | None:
        """Viewers of each go2rtc stream, or None when go2rtc cannot be asked (then nothing is swept)."""
        streams = await self._go2rtc_streams()
        if streams is None:
            return None
        return {name: len((s or {}).get("consumers") or []) for name, s in streams.items()}

    async def video_flows(self, entity_id: str) -> bool | None:
        """True while the camera's video arrives in go2rtc, False when it does not, None when go2rtc cannot tell.
        Between videos the stream keeps only the integration's placeholder source (tcp://127.0.0.1:65535)."""
        serial = serial_of(self.hass, entity_id)
        streams = await self._go2rtc_streams()
        if streams is None or not serial:
            return None
        if serial not in streams:
            return None
        for producer in (streams[serial] or {}).get("producers") or []:
            if not str(producer.get("url", "")).startswith(PLACEHOLDER):
                return True
        return False

    async def sweep(self) -> None:
        """Stop leftover videos: a Eufy camera that streams for a minute with nobody watching it anywhere.
        Such a video blocks its HomeBase, so the camera someone opens next cannot start."""
        now = time.monotonic()
        streaming = [e for e in eufy_cameras(self.hass) if (s := self.hass.states.get(e)) is not None and s.state == "streaming"]
        for e in list(self.unwatched_since):
            if e not in streaming:
                self.unwatched_since.pop(e)
        if not streaming:
            return
        viewers = await self._watched_in_go2rtc()
        if viewers is None:
            return
        for entity_id in streaming:
            live = self.get(entity_id)
            serial = serial_of(self.hass, entity_id)
            seen = viewers.get(serial or "", 0) + viewers.get(entity_id, 0)
            if live.wanted() or seen:
                self.unwatched_since.pop(entity_id, None)
                continue
            since = self.unwatched_since.setdefault(entity_id, now)
            if now - since < UNWATCHED_S or now - self.swept_at.get(entity_id, -SWEEP_GAP_S) < SWEEP_GAP_S:
                continue
            self.swept_at[entity_id] = now
            _LOGGER.debug("%s: streamed %d s with nobody watching, so it is stopped", entity_id, now - since)
            await live.sleep(way_of(self.hass, entity_id))

    @callback
    @callback
    def _camera_changed(self, entity_id: str, old: Any, new: Any) -> None:
        """A Eufy camera's video ended (its picture may be new), or the camera came back to Home Assistant."""
        if new is None or new.state in ("streaming", "unavailable", "unknown"):
            return
        before = old.state if old is not None else None
        if before not in ("streaming", None, "unavailable", "unknown"):
            return
        entry = er.async_get(self.hass).async_get(entity_id)
        if entry is None or entry.platform != EUFY:
            return
        fresh_start = before != "streaming"
        self.hass.async_create_background_task(self.pictures.look(entity_id, fresh_start), f"hadash eufy picture {entity_id}")

    def async_start(self) -> Callable[[], None]:
        @callback
        def changed(event: Event) -> None:
            entity_id: str = event.data.get("entity_id", "")
            if entity_id.startswith("camera."):
                self._camera_changed(entity_id, event.data.get("old_state"), event.data.get("new_state"))
                return
            if not entity_id.startswith("binary_sensor.") or not any(w in entity_id for w in EARLY_WORDS):
                return
            new = event.data.get("new_state")
            old = event.data.get("old_state")
            if new is None or new.state != "on" or (old is not None and old.state == "on"):
                return
            camera = self._camera_for(entity_id)
            if camera is None:
                return
            live = self.get(camera)
            now = time.monotonic()
            if now - live.early_at < EARLY_GAP_S:
                return
            live.early_at = now
            _LOGGER.debug("%s: early wake, because %s turned on", camera, entity_id)
            live.hold(EARLY_S)

        async def sweep(_now: Any) -> None:
            await self.sweep()

        async def first_look(_event: Any = None) -> None:
            await self.pictures.look_all()

        if self.hass.is_running:
            self.hass.async_create_background_task(first_look(), "hadash eufy first picture look")
        else:
            self.hass.bus.async_listen_once("homeassistant_started", first_look)

        stops = [
            self.hass.bus.async_listen(EVENT_STATE_CHANGED, changed),
            async_track_time_interval(self.hass, sweep, timedelta(seconds=SWEEP_S), name="hadash eufy sweeper"),
        ]

        @callback
        def stop_all() -> None:
            for stop in stops:
                stop()

        return stop_all


def lives(hass: HomeAssistant) -> Lives:
    if KEY not in hass.data:
        hass.data[KEY] = Lives(hass)
    return hass.data[KEY]


async def async_setup(hass: HomeAssistant) -> None:
    stop = lives(hass).async_start()
    hass.bus.async_listen_once("homeassistant_stop", lambda _e: stop())


@websocket_api.websocket_command(
    {
        vol.Required("type"): "hadash/eufy/live",
        vol.Required("entity_id"): cv.entity_id,
        vol.Optional("picture", default=False): bool,
        # Started by the screen itself (the Cameras page plays its main camera at once), not by a tap: a battery
        # camera that is not well filled is not woken for it either.
        vol.Optional("auto", default=False): bool,
        # The Cameras page starts its next camera early (lib/cameraWarm): gives way at once to anyone watching.
        vol.Optional("warm", default=False): bool,
    }
)
@callback
def ws_eufy_live(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """Watch a Eufy camera's live video, or wake it for one fresh picture (picture: true, gives way to anyone
    watching). Events: {"step": "waking"|"live"|"retrying"|"busy"|"resting"|"sleeping", "src": <go2rtc stream
    name>, "way": "p2p"|"rtsp", "why"?: text, "gave_up"?: true}. The video sleeps once every screen left."""

    @callback
    def send(event: dict[str, Any]) -> None:
        connection.send_message(websocket_api.event_message(msg["id"], event))

    # Only Eufy cameras: another camera (a Tapo, 6 Dec 2026) got "retrying" for ever here, and a screen that asked
    # never went on to Home Assistant's own stream.
    entry = er.async_get(hass).async_get(msg["entity_id"])
    if entry is None or entry.platform != "eufy_security":
        connection.send_error(msg["id"], "not_eufy", "Not a Eufy camera: use Home Assistant's own stream")
        return
    connection.send_result(msg["id"])
    live = lives(hass).get(msg["entity_id"])
    if (msg["picture"] or msg["auto"] or msg["warm"]) and not picture_wake_allowed(hass, msg["entity_id"]):
        # A battery camera that is not well filled never wakes only for a fresh picture: each wake costs battery,
        # and a weak battery stops the camera sending its own pictures and alerts (a doorbell on weak doorbell
        # wiring went from 48 % to 4 % in a day of picture wakes, 29 Nov 2026). It keeps Eufy's own event
        # picture; a tap still opens live video.
        send({**live.message(), "step": "resting", "why": "battery", "gave_up": True})
        connection.subscriptions[msg["id"]] = lambda: None
        return
    connection.subscriptions[msg["id"]] = live.join(send, msg["picture"], msg["warm"], msg["auto"])


@websocket_api.websocket_command({vol.Required("type"): "hadash/eufy/pictures"})
@callback
def ws_eufy_pictures(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """When each Eufy camera's picture really changed: {"pictures": {entity_id: milliseconds}}, sent at once and
    again after each change. A camera that is missing has no known time yet."""

    @callback
    def send(event: dict[str, Any]) -> None:
        connection.send_message(websocket_api.event_message(msg["id"], event))

    pictures = lives(hass).pictures
    connection.send_result(msg["id"])
    connection.subscriptions[msg["id"]] = pictures.join(send)
    if any(entity_id not in pictures.sums for entity_id in eufy_cameras(hass)):
        hass.async_create_background_task(pictures.look_all(), "hadash eufy picture look")
