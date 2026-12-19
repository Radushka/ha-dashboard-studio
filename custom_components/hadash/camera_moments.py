"""Camera day ribbon (Pro): today's moments at each camera, with one small picture each.

Home Assistant keeps no camera video, so "what happened outside today" is lost the moment it passes. Here each time a
camera's own sensor sees a person, a car, an animal, a parcel or the doorbell, we keep the moment and one picture
from the camera (Home Assistant's last picture: a battery camera is not woken for it). Plain motion is kept as a
moment without a picture: trees and shadows would fill the disk. The Cameras page draws the day as one ribbon, and a
tap on a mark shows that moment's picture in the big spot.

Pictures are small (640 px JPEG), at most PER_DAY per camera per day, and deleted after KEEP_DAYS days.

Free keeps the moments without pictures: the ribbon's marks and its summary. Pro adds the pictures. A moment while
nobody was home is marked "away", so the wall can say what came by while the family was out.
"""

from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta
from io import BytesIO
import logging
from pathlib import Path
import re
import secrets
import shutil
from typing import Any

from aiohttp import web
import voluptuous as vol

from homeassistant.components import websocket_api
from homeassistant.components.http import KEY_AUTHENTICATED, HomeAssistantView
from homeassistant.components.http.auth import async_sign_path
from homeassistant.const import EVENT_HOMEASSISTANT_STOP, EVENT_STATE_CHANGED
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import async_track_time_change
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import PRO, STORAGE_VERSION

_LOGGER = logging.getLogger(__name__)

MOMENTS = "hadash_camera_moments"
STORAGE_KEY = "hadash.camera_moments"
PICTURE_URL = "/api/hadash/moment"
SIGN_FOR = timedelta(hours=6)
KEEP_DAYS = 2
PER_DAY = 80
WIDTH = 640
# One person standing at the door for a minute is one moment, not twelve.
JOIN = timedelta(seconds=90)
# The picture a moment after the sensor turns on shows the person, not the empty path before them.
SHOOT_AFTER = 1.5
KINDS = ("person", "vehicle", "animal", "package", "doorbell", "motion")
PICTURED = {"person", "vehicle", "animal", "package", "doorbell"}
# A camera that tells only "motion" (no person, car or parcel sensor) keeps a picture for its motion too, a few a
# day: without one, nobody can see or ask who came to that door.
MOTION_PER_DAY = 30

# Read from the sensor's id and name, as the tablets do (renderer lib/cameraParts.ts).
_KIND = [
    ("doorbell", re.compile(r"doorbell|ringing|_ring$|_ding$|visitor|button_press|pressed")),
    ("package", re.compile(r"package|parcel")),
    ("person", re.compile(r"person|people|human|pedestrian|face")),
    ("vehicle", re.compile(r"vehicle|car\b|_car|truck")),
    ("animal", re.compile(r"animal|pet\b|_pet|dog|cat\b|_cat")),
]
_NOT = re.compile(r"tamper|sound|cry|audio|debug|battery|_snooze|privacy|night")


def kind_of(entity_id: str, name: str, device_class: str | None) -> str | None:
    """person, vehicle, ... for a camera's sensor, or None when it is not about something at the camera."""
    words = f"{entity_id.split('.', 1)[1]} {name.lower()}"
    if _NOT.search(words):
        return None
    if entity_id.startswith("event.") and device_class != "doorbell":
        return None
    for kind, pattern in _KIND:
        if pattern.search(words):
            return kind
    if entity_id.startswith("event."):
        return "doorbell"
    if device_class in ("motion", "occupancy", "presence") or "motion" in words:
        return "motion"
    return None


def _shrink(data: bytes) -> bytes:
    from PIL import Image, ImageOps  # noqa: PLC0415 - Home Assistant ships Pillow; imported late.

    with Image.open(BytesIO(data)) as img:
        img = ImageOps.exif_transpose(img)
        if img.width > WIDTH:
            img = img.resize((WIDTH, max(1, round(img.height * WIDTH / img.width))), Image.Resampling.LANCZOS)
        if img.mode != "RGB":
            img = img.convert("RGB")
        out = BytesIO()
        img.save(out, "JPEG", quality=72, optimize=True, progressive=True)
        return out.getvalue()


class CameraMoments:
    """{"moments": [{id, camera, kind, at, end, picture}]}: today's and yesterday's moments, oldest first."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self._store: Store[dict[str, Any]] = Store(hass, STORAGE_VERSION, STORAGE_KEY)
        self.moments: list[dict[str, Any]] = []
        self.folder = Path(hass.config.path("hadash", "moments"))
        self._listeners: set[Any] = set()
        self._sensors: dict[str, tuple[str, str]] = {}  # sensor -> (camera, kind)
        self._motion_only: set[str] = set()
        # Ask the cameras (camera_ask.py): the home's AI reads each picture. Off until an administrator turns it on.
        self.reading = False
        self.reader: Any = None

    async def async_load(self) -> None:
        data = await self._store.async_load() or {}
        self.moments = data.get("moments", []) if isinstance(data, dict) else []
        self.reading = bool(data.get("reading")) if isinstance(data, dict) else False
        await self.async_tidy()

    def _save(self) -> None:
        self._store.async_delay_save(lambda: {"moments": self.moments, "reading": self.reading}, 5)

    def has_sensors(self) -> bool:
        return bool(self._sensors)

    @callback
    def changed_moment(self, moment: dict[str, Any]) -> None:
        """A moment got its words: saved, and every open Cameras page gets them."""
        self._save()
        self._tell(moment)

    @callback
    def set_reading(self, on: bool) -> None:
        self.reading = on
        self._save()

    @callback
    def map_sensors(self) -> None:
        """Which sensor belongs to which camera: the same device, as the tablets match them."""
        reg = er.async_get(self.hass)
        cameras: dict[str, str] = {}
        for entry in reg.entities.values():
            if entry.domain == "camera" and entry.device_id and not entry.disabled_by:
                cameras.setdefault(entry.device_id, entry.entity_id)
        sensors: dict[str, tuple[str, str]] = {}
        for entry in reg.entities.values():
            if entry.domain not in ("binary_sensor", "event") or entry.disabled_by or entry.device_id not in cameras:
                continue
            state = self.hass.states.get(entry.entity_id)
            name = str(state.attributes.get("friendly_name", "")) if state else (entry.name or entry.original_name or "")
            device_class = (state.attributes.get("device_class") if state else None) or entry.device_class or entry.original_device_class
            kind = kind_of(entry.entity_id, name, device_class)
            if kind:
                sensors[entry.entity_id] = (cameras[entry.device_id], kind)
        self._sensors = sensors
        smart = {cam for cam, kind in sensors.values() if kind != "motion"}
        self._motion_only = {cam for cam, kind in sensors.values() if kind == "motion"} - smart

    @callback
    def changed(self, event: Event) -> None:
        entity_id: str = event.data["entity_id"]
        found = self._sensors.get(entity_id)
        if found is None:
            return
        new, old = event.data.get("new_state"), event.data.get("old_state")
        if new is None or new.state in ("unavailable", "unknown"):
            return
        if entity_id.startswith("binary_sensor."):
            if new.state != "on" or (old is not None and old.state == "on"):
                return
        elif old is None or old.state == new.state or old.state in ("unavailable", "unknown"):
            # An event entity's state is the time of its last press: a new time is a new press.
            return
        self.add(found[0], found[1], dt_util.utcnow())

    @callback
    def add(self, camera: str, kind: str, at: datetime) -> dict[str, Any] | None:
        # The same thing at the same camera a moment ago: the moment only grows.
        for m in reversed(self.moments[-40:]):
            if m["camera"] == camera and m["kind"] == kind and at - datetime.fromisoformat(m["end"]) < JOIN:
                m["end"] = at.isoformat()
                self._save()
                self._tell(m)
                return m
        moment = {"id": secrets.token_hex(6), "camera": camera, "kind": kind, "at": at.isoformat(), "end": at.isoformat(), "picture": False}
        if self._everyone_out():
            moment["away"] = True
        self.moments.append(moment)
        self._save()
        self._tell(moment)
        if self.pro() and self._wants_picture(camera, kind):
            # A short wait lets the camera catch the visitor, not the empty porch.
            # A background task, so HA cancels it on stop instead of leaving a timer.
            self.hass.async_create_background_task(self._shoot_soon(moment), "hadash camera moment picture")
        return moment

    def _everyone_out(self) -> bool:
        """The home has people in Home Assistant and each of them is out: not_home or in another zone. A person with
        no tracker ("unknown") may well be home, so the house does not count as empty then."""
        people = self.hass.states.async_all("person")
        return bool(people) and all(p.state not in ("home", "unknown", "unavailable", "") for p in people)

    def _wants_picture(self, camera: str, kind: str) -> bool:
        if kind in PICTURED:
            return self._pictured_today(camera) < PER_DAY
        return kind == "motion" and camera in self._motion_only and self._pictured_today(camera) < MOTION_PER_DAY

    def _pictured_today(self, camera: str) -> int:
        today = dt_util.now().date()
        return sum(1 for m in self.moments if m["camera"] == camera and m["picture"] and _local_day(m["at"]) == today)

    async def _shoot_soon(self, moment: dict[str, Any]) -> None:
        await asyncio.sleep(SHOOT_AFTER)
        await self._shoot(moment)

    async def _shoot(self, moment: dict[str, Any]) -> None:
        try:
            body = await self.hass.async_add_executor_job(_shrink, await _camera_picture(self.hass, moment["camera"]))
            path = self._path(moment)
            await self.hass.async_add_executor_job(_write, path, body)
        except Exception:  # noqa: BLE001
            # A camera that is off or asleep: the moment stays, without a picture.
            _LOGGER.debug("Camera moment: no picture from %s", moment["camera"], exc_info=True)
            return
        moment["picture"] = True
        self._save()
        self._tell(moment)
        if self.reading and self.reader is not None:
            self.hass.async_create_background_task(self.reader.read(moment), "hadash camera moment words")

    def _path(self, moment: dict[str, Any]) -> Path:
        return self.folder / _local_day(moment["at"]).isoformat() / f"{moment['id']}.jpg"

    def picture(self, moment_id: str) -> Path | None:
        for m in self.moments:
            if m["id"] == moment_id and m["picture"]:
                return self._path(m)
        return None

    async def async_tidy(self, *_: Any) -> None:
        """Only today's and yesterday's moments stay, with their pictures."""
        first = dt_util.now().date() - timedelta(days=KEEP_DAYS - 1)
        self.moments = [m for m in self.moments if _local_day(m["at"]) >= first]
        self._save()
        await self.hass.async_add_executor_job(_tidy_folder, self.folder, first)

    def pro(self) -> bool:
        manager = self.hass.data.get(PRO)
        return manager is not None and manager.pro_now()

    def day(self, when: date) -> list[dict[str, Any]]:
        return [self.shown(m) for m in self.moments if _local_day(m["at"]) == when]

    def shown(self, m: dict[str, Any]) -> dict[str, Any]:
        out = {k: m[k] for k in ("id", "camera", "kind", "at", "end")}
        if m.get("words"):
            out["words"] = m["words"]
        if m.get("away"):
            out["away"] = True
        if m["picture"] and self.pro():
            out["picture"] = async_sign_path(self.hass, f"{PICTURE_URL}?id={m['id']}", SIGN_FOR)
        return out

    def listen(self, send: Any) -> Any:
        self._listeners.add(send)
        return lambda: self._listeners.discard(send)

    @callback
    def _tell(self, moment: dict[str, Any]) -> None:
        shown = self.shown(moment)
        for send in list(self._listeners):
            send(shown)


async def _camera_picture(hass: HomeAssistant, camera: str) -> bytes:
    """Home Assistant's picture of the camera now (its last one, for a battery camera)."""
    from homeassistant.components.camera import async_get_image  # noqa: PLC0415

    return (await async_get_image(hass, camera, timeout=10)).content


def _local_day(at: str) -> date:
    return dt_util.as_local(datetime.fromisoformat(at)).date()


def _write(path: Path, body: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(body)


def _tidy_folder(folder: Path, first: date) -> None:
    if not folder.is_dir():
        return
    for day in folder.iterdir():
        try:
            if day.is_dir() and date.fromisoformat(day.name) < first:
                shutil.rmtree(day, ignore_errors=True)
        except ValueError:
            continue


class MomentPictureView(HomeAssistantView):
    """One moment's picture. The address comes signed with the moments."""

    url = PICTURE_URL
    name = "api:hadash:moment"
    # Checked in get(): an address signed before Home Assistant restarted is refused quietly (403), as for photos.
    requires_auth = False

    async def get(self, request: web.Request) -> web.StreamResponse:
        if not request[KEY_AUTHENTICATED]:
            return web.Response(status=403)
        hass: HomeAssistant = request.app["hass"]
        moments: CameraMoments | None = hass.data.get(MOMENTS)
        path = moments.picture(request.query.get("id", "")) if moments else None
        if path is None or not await hass.async_add_executor_job(path.is_file):
            return web.Response(status=404)
        body = await hass.async_add_executor_job(path.read_bytes)
        return web.Response(body=body, content_type="image/jpeg", headers={"Cache-Control": "private, max-age=86400"})


async def async_setup(hass: HomeAssistant) -> None:
    moments = hass.data[MOMENTS] = CameraMoments(hass)
    await moments.async_load()
    moments.map_sensors()
    from .camera_ask import Reader  # noqa: PLC0415

    moments.reader = Reader(hass, moments)
    hass.http.register_view(MomentPictureView())
    websocket_api.async_register_command(hass, ws_subscribe)
    websocket_api.async_register_command(hass, ws_reading)
    hass.bus.async_listen(EVENT_STATE_CHANGED, moments.changed)

    @callback
    def registry_changed(_event: Event) -> None:
        moments.map_sensors()

    hass.bus.async_listen(er.EVENT_ENTITY_REGISTRY_UPDATED, registry_changed)
    stop = async_track_time_change(hass, moments.async_tidy, hour=0, minute=1, second=0)

    @callback
    def stopping(_event: Event) -> None:
        stop()

    hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, stopping)


# Works for non-admin logins: wall tablets often use a plain user.
@websocket_api.websocket_command({vol.Required("type"): "hadash/moments/subscribe"})
@callback
def ws_subscribe(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """Today's and yesterday's moments now, then each new or grown moment as it happens. Free: no pictures."""
    moments: CameraMoments = hass.data[MOMENTS]
    pro = moments.pro()

    @callback
    def send(moment: dict[str, Any]) -> None:
        connection.send_message(websocket_api.event_message(msg["id"], {"moment": moment}))

    connection.subscriptions[msg["id"]] = moments.listen(send)
    connection.send_result(msg["id"])
    from .camera_ask import ai_name  # noqa: PLC0415

    today = dt_util.now().date()
    # The first list comes as an event too: the tablets' websocket library passes on events only.
    connection.send_message(
        websocket_api.event_message(
            msg["id"],
            {"pro": pro, "moments": moments.day(today), "yesterday": moments.day(today - timedelta(days=1)),
             "sensors": moments.has_sensors(), "reading": pro and moments.reading, "ai": ai_name(hass) if pro else None,
             "admin": bool(connection.user and connection.user.is_admin)},
        )
    )


@websocket_api.websocket_command({vol.Required("type"): "hadash/moments/reading", vol.Required("on"): bool})
@websocket_api.require_admin
@callback
def ws_reading(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """Ask the cameras: the home's AI reads each new picture (on), or no picture leaves the home (off)."""
    moments: CameraMoments = hass.data[MOMENTS]
    moments.set_reading(msg["on"])
    if moments.reading and moments.reader is not None:
        # Today's pictures so far get their words too, newest first, so the ribbon fills in at once.
        today = dt_util.now().date()
        waiting = [m for m in moments.moments if m["picture"] and not m.get("words") and _local_day(m["at"]) == today]
        for m in reversed(waiting[-30:]):
            hass.async_create_background_task(moments.reader.read(m), "hadash camera moment words")
    connection.send_result(msg["id"], {"reading": moments.reading})
