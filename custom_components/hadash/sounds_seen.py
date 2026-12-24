"""Sounds you can see (free, off until turned on): the home's important sounds become light and large words.

For people who do not hear well, or who do not hear a sound from another room. Only real events count, never a
guess:
1. The doorbell rang (an event entity of the doorbell kind here, and the tablets' own bell rule for others).
2. A timer finished: a timer on a wall tablet, or one said to a Home Assistant voice speaker.
3. A washer, dryer or dishwasher finished (the "done" notice of notices.py).
4. Someone sent the dinner bell (intercom.py).

A tablet that sees one of these tells Home Assistant here. Many tablets see the same doorbell: the first one counts,
the others are the same moment. Home Assistant keeps one shared moment, so every screen shows it together, and one
touch on "OK" ends it on every screen. When nobody touched "OK" in 3 minutes, the moment waits on the "Waiting for
you" list (notices.py), with its time, so a missed doorbell is never lost.

"Blink the lights" (off until turned on): for the doorbell and a timer, the lights that are on blink twice and come
back as they were. Lights that are off stay off, so nobody is woken in a dark room.

Calls, voice messages and wake-up alarms are for one room: that tablet shows them by itself (no Home Assistant).
Emergencies keep their own moment (safety.py); the tablets add a red light to it.

This helps people notice sounds. It does not replace a certified alarm for people who are deaf or hard of hearing.
"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime
from typing import Any

import voluptuous as vol

from homeassistant.components import websocket_api
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import STORAGE_VERSION

_LOGGER = logging.getLogger(__name__)

SEEN = "hadash_seen"
STORAGE_KEY = "hadash.seen"
KINDS = ("doorbell", "timer", "done", "bell")
# The lights blink for these; a finished washer or the dinner bell does not need it.
BLINK_FOR = ("doorbell", "timer")
# The same sound seen by many tablets (or a bell pressed twice) within this time is one moment.
SAME_S = 45
# A moment shows this long; then, if nobody touched "OK", it waits on the list.
SHOW_S = 180
# How long the missed moment waits on the list.
MISSED_MIN = 12 * 60
# One blink: off, then back, this far apart. Open for tests.
BLINK_GAP_S = 0.7
BLINKS = 2
SCENE_ID = "hadash_seen_before"

SETTINGS_SCHEMA = vol.Schema({vol.Required("on"): bool, vol.Optional("lights", default=False): bool})

WORDS = {
    # The waiting list line for a missed moment.
    "en": {"doorbell": "The doorbell rang at {time}.", "doorbell_name": "{name}: the doorbell rang at {time}.", "timer": "A timer finished at {time}.", "timer_name": "The {name} timer finished at {time}."},
    "fr": {"doorbell": "On a sonné à {time}.", "doorbell_name": "{name} : on a sonné à {time}.", "timer": "Un minuteur a sonné à {time}.", "timer_name": "Le minuteur {name} a sonné à {time}."},
    "de": {"doorbell": "Es hat um {time} geklingelt.", "doorbell_name": "{name}: Es hat um {time} geklingelt.", "timer": "Ein Timer ist um {time} abgelaufen.", "timer_name": "Der Timer {name} ist um {time} abgelaufen."},
    "es": {"doorbell": "Sonó el timbre a las {time}.", "doorbell_name": "{name}: sonó el timbre a las {time}.", "timer": "Un temporizador terminó a las {time}.", "timer_name": "El temporizador {name} terminó a las {time}."},
    "nl": {"doorbell": "De deurbel ging om {time}.", "doorbell_name": "{name}: de deurbel ging om {time}.", "timer": "Een timer was om {time} klaar.", "timer_name": "De timer {name} was om {time} klaar."},
}


class SoundsSeen:
    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self._store: Store[dict[str, Any]] = Store(hass, STORAGE_VERSION, STORAGE_KEY)
        self.settings: dict[str, Any] = {"on": False, "lights": False}
        self.moment: dict[str, Any] | None = None
        # Sound key -> when it was last seen, so the same sound from many tablets is one moment.
        self._keys: dict[str, float] = {}
        self._listeners: list[Any] = []
        self._unsubs: list[Any] = []
        self._expire: Any = None
        self._blinking = False

    async def async_load(self) -> None:
        data = await self._store.async_load() or {}
        self.settings = {**self.settings, **data.get("settings", {})}

    def state(self) -> dict[str, Any]:
        return {"settings": self.settings, "moment": self.moment}

    def _tell(self) -> None:
        for listener in list(self._listeners):
            listener(self.state())

    def set_settings(self, settings: dict[str, Any]) -> None:
        self.settings = settings
        if not settings.get("on") and self.moment:
            self._end()
        self._store.async_delay_save(lambda: {"settings": self.settings}, 2)
        self._tell()

    def start(self) -> None:
        @callback
        def bells_only(data: Any) -> bool:
            new = data.get("new_state")
            return str(data["entity_id"]).startswith("event.") and new is not None and new.attributes.get("device_class") == "doorbell"

        @callback
        def pressed(event: Event) -> None:
            old, new = event.data.get("old_state"), event.data["new_state"]
            # A press is a new time. Coming back after a restart (from unknown or unavailable) is no press.
            if old is None or old.state in ("unknown", "unavailable") or new.state in ("unknown", "unavailable") or new.state == old.state:
                return
            name = str(new.attributes.get("friendly_name") or "")
            self.hass.async_create_task(self.sound("doorbell", f"doorbell:{new.entity_id}", name=name))

        self._unsubs.append(self.hass.bus.async_listen("state_changed", pressed, event_filter=bells_only))

        @callback
        def stop(_event: Event) -> None:
            for u in self._unsubs:
                u()
            self._unsubs = []
            self._cancel_expire()

        # Kept out of _unsubs: a one-time listener removes itself when it runs.
        self.hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, stop)

    def _screen_where(self, screen: str) -> str:
        from .follow import FOLLOW

        follow = self.hass.data.get(FOLLOW)
        area_id = follow.area_of(screen) if follow and screen else None
        area = ar.async_get(self.hass).async_get_area(area_id) if area_id else None
        return area.name if area else ""

    async def sound(self, kind: str, key: str, name: str = "", where: str = "", screen: str = "") -> bool:
        """A tablet (or the bell here) saw a sound. True when it became the shared moment."""
        if not self.settings.get("on") or kind not in KINDS:
            return False
        now = time.time()
        self._keys = {k: v for k, v in self._keys.items() if now - v < SAME_S}
        if key in self._keys:
            return False
        self._keys[key] = now
        if not where and screen:
            where = self._screen_where(screen)
        self.moment = {"id": f"{key}:{int(now * 1000)}", "kind": kind, "name": name[:80], "where": where[:80], "since": now}
        self._tell()
        self._cancel_expire()
        self._expire = async_call_later(self.hass, SHOW_S, self._missed)
        if kind in BLINK_FOR and self.settings.get("lights"):
            await self._blink()
        return True

    def done(self, moment_id: str) -> None:
        """Someone touched "OK": the moment ends on every screen."""
        if self.moment and self.moment["id"] == moment_id:
            self._end()

    def _end(self) -> None:
        self._cancel_expire()
        self.moment = None
        self._tell()

    def _cancel_expire(self) -> None:
        if self._expire:
            self._expire()
            self._expire = None

    @callback
    def _missed(self, _now: datetime) -> None:
        """Nobody touched "OK": the doorbell or the timer waits on the list, with its time."""
        self._expire = None
        m = self.moment
        if not m:
            return
        self.moment = None
        self._tell()
        if m["kind"] not in ("doorbell", "timer"):
            return
        from .notices import NOTICES

        notices = self.hass.data.get(NOTICES)
        if notices is None:
            return
        text = self.missed_text(m)
        notices.add_note({"id": f"seen-{m['kind']}", "message": text, "minutes": MISSED_MIN})

    def missed_text(self, m: dict[str, Any]) -> str:
        lang = (self.hass.config.language or "en")[:2]
        w = WORDS.get(lang, WORDS["en"])
        at = dt_util.as_local(dt_util.utc_from_timestamp(m["since"]))
        when = at.strftime("%I:%M %p").lstrip("0") if lang == "en" else at.strftime("%H:%M")
        key = f"{m['kind']}_name" if m.get("name") else m["kind"]
        return w[key].format(time=when, name=m.get("name") or "")

    async def _blink(self) -> None:
        """The lights that are on blink twice, then come back as they were."""
        if self._blinking:
            return
        lights = sorted(s.entity_id for s in self.hass.states.async_all("light") if s.state == "on")
        if not lights:
            return
        self._blinking = True
        services = self.hass.services
        try:
            snapshot = services.has_service("scene", "create")
            if snapshot:
                await services.async_call("scene", "create", {"scene_id": SCENE_ID, "snapshot_entities": lights}, blocking=True)
            for _ in range(BLINKS):
                await services.async_call("light", "turn_off", {"entity_id": lights}, blocking=True)
                await asyncio.sleep(BLINK_GAP_S)
                if snapshot:
                    await services.async_call("scene", "turn_on", {"entity_id": f"scene.{SCENE_ID}"}, blocking=True)
                else:
                    await services.async_call("light", "turn_on", {"entity_id": lights}, blocking=True)
                await asyncio.sleep(BLINK_GAP_S)
        except Exception:  # noqa: BLE001 - the screens still show it
            _LOGGER.warning("Sounds you can see: the lights could not blink")
            # Never leave the lights off.
            try:
                await services.async_call("light", "turn_on", {"entity_id": lights}, blocking=False)
            except Exception:  # noqa: BLE001
                pass
        finally:
            self._blinking = False


async def async_setup(hass: HomeAssistant) -> None:
    seen = SoundsSeen(hass)
    await seen.async_load()
    hass.data[SEEN] = seen
    seen.start()
    for command in (ws_subscribe, ws_sound, ws_done, ws_settings):
        websocket_api.async_register_command(hass, command)


# Wall tablets often use a plain (non-admin) user: they may follow, tell and touch "OK". Only the settings need an admin.


@websocket_api.websocket_command({vol.Required("type"): "hadash/seen/subscribe"})
@callback
def ws_subscribe(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    seen: SoundsSeen = hass.data[SEEN]

    @callback
    def forward(state: dict[str, Any]) -> None:
        connection.send_message(websocket_api.event_message(msg["id"], state))

    seen._listeners.append(forward)

    @callback
    def unsub() -> None:
        if forward in seen._listeners:
            seen._listeners.remove(forward)

    connection.subscriptions[msg["id"]] = unsub
    connection.send_result(msg["id"])
    forward(seen.state())


@websocket_api.websocket_command(
    {
        vol.Required("type"): "hadash/seen/sound",
        vol.Required("kind"): vol.In(KINDS),
        vol.Required("key"): vol.All(str, vol.Length(min=1, max=200)),
        vol.Optional("name", default=""): vol.All(str, vol.Length(max=200)),
        vol.Optional("where", default=""): vol.All(str, vol.Length(max=200)),
        vol.Optional("screen", default=""): vol.All(str, vol.Length(max=200)),
    }
)
@websocket_api.async_response
async def ws_sound(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    shown = await hass.data[SEEN].sound(msg["kind"], msg["key"], name=msg["name"], where=msg["where"], screen=msg["screen"])
    connection.send_result(msg["id"], {"shown": shown})


@websocket_api.websocket_command({vol.Required("type"): "hadash/seen/done", vol.Required("moment"): str})
@callback
def ws_done(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    hass.data[SEEN].done(msg["moment"])
    connection.send_result(msg["id"])


@websocket_api.websocket_command({vol.Required("type"): "hadash/seen/settings", vol.Required("settings"): SETTINGS_SCHEMA})
@websocket_api.require_admin
@callback
def ws_settings(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    hass.data[SEEN].set_settings(msg["settings"])
    connection.send_result(msg["id"], hass.data[SEEN].state())
