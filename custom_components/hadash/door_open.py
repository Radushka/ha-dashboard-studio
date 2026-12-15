"""Open the front door by phone (free): the doorbell rings, an administrator's phone says Open or Ignore.

1. When the doorbell rings (the same rule as the tablets' doorbell moment), every administrator's phone with the
   Home Assistant app gets a message with the visitor's picture and two buttons, Open and Ignore. This is the
   studio's "Doorbell on your phone" switch (theme.moments.doorPhone), off unless it is turned on.
2. Open unlocks the door's lock. On an iPhone, Open asks for Face ID or the code first. Home Assistant tells us whose
   phone pressed it (the phone's own sign-in), and only an administrator's phone counts.
3. Open works only while the doorbell moment lasts (MOMENT_S). The message goes away from the phones when it ends,
   and a late tap does nothing: the door stays locked, and that phone hears so.
4. "Open the door" said at a wall never opens the lock. It only sends the same message to the administrators'
   phones (hadash/door/open_ask), because the visitor, a child or a TV could say it too.
5. When someone in the house opens the door during the moment (by hand, with the keypad or from a tablet), the
   phones' message changes to say so, and Open goes away. When an administrator taps Open, the other phones hear who
   opened it.
6. Talk from the phone (Pro, Eufy doorbells): a tap on the message opens the wall page on the phone with the
   doorbell moment (/hadash/index.html?door=<camera>), where Talk works as on a tablet. Quick replies ("Leave it at
   the door", "I am coming") are buttons on the message: Home Assistant's voice says them through the doorbell's
   speaker (door_talk.py), with nothing to open.
Nothing is kept after the moment.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import asyncio
import logging
import re
import secrets
import time
from typing import Any

import voluptuous as vol

from homeassistant.components import websocket_api
from homeassistant.const import EVENT_STATE_CHANGED
from homeassistant.core import CALLBACK_TYPE, Event, HomeAssistant, State, callback
from homeassistant.helpers import area_registry as ar, device_registry as dr, entity_registry as er
from homeassistant.helpers.event import async_call_later

from .const import DOMAIN, PRO
from .door_talk import talks
from .helper_phone import admin_phones
from .replay import is_bell, moment_of

_LOGGER = logging.getLogger(__name__)

KEY = "hadash_door_open"
OPEN = "HADASH_DOOR_OPEN_"
IGNORE = "HADASH_DOOR_IGNORE_"
SAY = "HADASH_DOOR_SAY_"
# Quick replies on the phone (button, sentence said at the door). Android shows only the first three buttons
# (Open, Ignore and the first reply); an iPhone shows them all.
QUICK = (
    ("Leave it at the door", "Please leave it at the door. Thank you!"),
    ("I am coming", "I am coming, one moment."),
)
# How long a quick reply waits for the doorbell's speaker to open.
SPEAKER_WAIT_S = 40
# How long Open works after the ring (or after "open the door" at a wall).
MOMENT_S = 120
# One visit is one moment, however many times the button is pressed.
SAME_VISIT_S = 60
# "Open the door" said again at a wall asks the phones again only after this long.
ASK_AGAIN_S = 30
OPENED = {"unlocked", "unlocking", "open", "opening"}
FRONT = re.compile(r"front|door|entr|porch|haust|porte|puerta", re.I)


def setting_on(layout: dict[str, Any] | None) -> bool:
    """The studio's "Doorbell on your phone" switch, on the main layout (a house setting)."""
    moments = ((layout or {}).get("theme") or {}).get("moments") or {}
    return moments.get("doorPhone") is True


@dataclass
class Moment:
    id: str
    lock: str
    camera: str | None
    at: float
    wall: str | None = None
    phoned: float = 0
    phones: int = 0
    # Set when the moment is over: opened (by whom), ended, or someone in the house opened the door.
    done: str | None = None
    # Until this time our own Open runs, so its unlock is not taken for someone in the house.
    opening: float = 0
    doors: list[str] = field(default_factory=list)
    # A quick reply being said now, so a second tap does not talk over it.
    saying: bool = False
    cancel: CALLBACK_TYPE | None = None

    @property
    def tag(self) -> str:
        return f"hadash_door_{self.id}"

    def live(self, now: float) -> bool:
        return self.done is None and now - self.at <= MOMENT_S


class DoorOpen:
    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self.moments: dict[str, Moment] = {}
        self._bells: dict[str, float] = {}

    # ---- which lock, camera and door contact ----

    def _area(self, entity_id: str) -> str | None:
        e = er.async_get(self.hass).async_get(entity_id)
        if e is None:
            return None
        if e.area_id:
            return e.area_id
        d = dr.async_get(self.hass).async_get(e.device_id) if e.device_id else None
        return d.area_id if d else None

    def _device(self, entity_id: str) -> str | None:
        e = er.async_get(self.hass).async_get(entity_id)
        return e.device_id if e else None

    def _hidden(self, entity_id: str) -> bool:
        e = er.async_get(self.hass).async_get(entity_id)
        return bool(e and (e.hidden_by or e.disabled_by))

    def _name(self, entity_id: str | None) -> str:
        if not entity_id:
            return ""
        state = self.hass.states.get(entity_id)
        return str(state.attributes.get("friendly_name") or entity_id.split(".", 1)[1].replace("_", " ")) if state else entity_id

    def _pick(self, domain: str, near: str | None) -> str | None:
        """The same device as near, then the same room, then a front door by name, then the only one in the house."""
        items = [s.entity_id for s in self.hass.states.async_all(domain) if not self._hidden(s.entity_id)]
        if not items:
            return None
        if near:
            device, area = self._device(near), self._area(near)
            for test in (lambda x: device and self._device(x) == device, lambda x: area and self._area(x) == area):
                found = [x for x in items if test(x)]
                if found:
                    return found[0]
        named = [x for x in items if FRONT.search(x) or FRONT.search(self._name(x))]
        if named:
            return named[0]
        area_names = {a.id: a.name for a in ar.async_get(self.hass).async_list_areas()}
        by_room = [x for x in items if FRONT.search(area_names.get(self._area(x) or "", ""))]
        if by_room:
            return by_room[0]
        return items[0] if len(items) == 1 else None

    def lock_for(self, near: str | None) -> str | None:
        return self._pick("lock", near)

    def camera_for(self, near: str | None) -> str | None:
        return self._pick("camera", near)

    def bell(self) -> str | None:
        """The house's doorbell, for "open the door" when nobody rang just now."""
        for state in self.hass.states.async_all(("event", "binary_sensor")):
            if is_bell(state):
                return state.entity_id
        return None

    def doors_by(self, lock: str) -> list[str]:
        """Door contacts that watch the lock's door: the same device or the same room (not hidden ones)."""
        device, area = self._device(lock), self._area(lock)
        out = []
        for state in self.hass.states.async_all("binary_sensor"):
            if state.attributes.get("device_class") not in ("door", "opening") or self._hidden(state.entity_id):
                continue
            if (device and self._device(state.entity_id) == device) or (area and self._area(state.entity_id) == area):
                out.append(state.entity_id)
        return out

    def can_talk(self, camera: str | None) -> bool:
        """Talk at the door: Pro, and a Eufy doorbell (the Eufy add-on opens its speaker)."""
        if not camera:
            return False
        pro = self.hass.data.get(PRO)
        if pro is None or pro.state().get("plan") == "free":
            return False
        e = er.async_get(self.hass).async_get(camera)
        return e is not None and e.platform == "eufy_security"

    # ---- the moment ----

    def active(self) -> Moment | None:
        now = time.time()
        live = [m for m in self.moments.values() if m.live(now)]
        return max(live, key=lambda m: m.at) if live else None

    def _start(self, lock: str, camera: str | None, wall: str | None) -> Moment:
        now = time.time()
        for old in [m for m in self.moments.values() if now - m.at > MOMENT_S * 3]:
            self.moments.pop(old.id, None)
        m = Moment(id=secrets.token_urlsafe(9), lock=lock, camera=camera, at=now, wall=wall, doors=self.doors_by(lock))
        self.moments[m.id] = m
        # An async function, so Home Assistant runs it on its own loop (a plain lambda runs in a worker thread, where
        # creating a task is refused, and the message stayed on the phones; 15 Dec 2026).
        async def later(_now: Any) -> None:
            await self._end(m)

        m.cancel = async_call_later(self.hass, MOMENT_S, later)
        return m

    async def _end(self, m: Moment) -> None:
        """The moment ran out: the message leaves the phones, so nobody taps an Open that would do nothing."""
        if m.done is None:
            m.done = "ended"
            await self._send_all(m, {"message": "clear_notification", "data": {"tag": m.tag}})

    @callback
    def _changed(self, event: Event) -> None:
        entity_id: str = event.data["entity_id"]
        new: State | None = event.data.get("new_state")
        old: State | None = event.data.get("old_state")
        if entity_id.startswith(("event.", "binary_sensor.")) and moment_of(old, new) == "ring":
            self._rang(entity_id)
        # Someone in the house opened the door during the moment.
        if new is None or old is None or new.state == old.state:
            return
        for m in list(self.moments.values()):
            if not m.live(time.time()) or time.time() < m.opening:
                continue
            if entity_id == m.lock and new.state in OPENED and old.state not in OPENED:
                self.hass.async_create_task(self._opened_inside(m, event.context.user_id))
            elif entity_id in m.doors and new.state == "on" and old.state == "off":
                self.hass.async_create_task(self._opened_inside(m, None))

    @callback
    def _rang(self, bell: str) -> None:
        store = self.hass.data.get(DOMAIN)
        if not setting_on(store.layout if store else None):
            return
        now = time.time()
        if now - self._bells.get(bell, 0) < SAME_VISIT_S:
            return
        self._bells[bell] = now
        camera = self.camera_for(bell)
        lock = self.lock_for(camera or bell)
        if not lock:
            return
        self.hass.async_create_task(self._ask(self._start(lock, camera, None)))

    async def ask_from_wall(self, wall: str | None) -> dict[str, Any]:
        """ "Open the door" said at a wall: it asks the phones, it never opens the lock."""
        m = self.active()
        if m is None:
            bell = self.bell()
            camera = self.camera_for(bell) if bell else self.camera_for(None)
            lock = self.lock_for(camera or bell)
            if not lock:
                return {"state": "no_lock"}
            m = self._start(lock, camera, wall)
        elif m.phoned and time.time() - m.phoned < ASK_AGAIN_S:
            return {"state": "asked", "phones": m.phones, "lock": self._name(m.lock), "again": False}
        else:
            m.wall = wall or m.wall
        phones = await self._ask(m)
        if not phones:
            return {"state": "no_phones", "lock": self._name(m.lock)}
        return {"state": "asked", "phones": phones, "lock": self._name(m.lock), "again": True}

    async def _ask(self, m: Moment) -> int:
        phones = await admin_phones(self.hass)
        lock = self._name(m.lock)
        title = "Someone is at the door" if not m.wall else f"{m.wall} asks to open the door"
        talk = self.can_talk(m.camera)
        message = f"Open unlocks {lock}. It works for 2 minutes." + (" Tap here to see and talk." if talk else "")
        data: dict[str, Any] = {
            "tag": m.tag,
            "actions": [
                # iPhone: Face ID or the code first, so a phone in a pocket or a child's hands never opens the door.
                {"action": f"{OPEN}{m.id}", "title": "Open", "authenticationRequired": True},
                {"action": f"{IGNORE}{m.id}", "title": "Ignore"},
            ]
            + ([{"action": f"{SAY}{i}_{m.id}", "title": button} for i, (button, _text) in enumerate(QUICK)] if talk else []),
            "push": {"interruption-level": "time-sensitive"},
            "ttl": 0,
            "priority": "high",
            "channel": "Doorbell",
        }
        if m.camera:
            # The visitor's picture; an iPhone shows the camera live when the message is opened.
            data["image"] = f"/api/camera_proxy/{m.camera}"
            data["entity_id"] = m.camera
            # A tap on the message opens the doorbell moment on the phone, with Talk (iPhone: url, Android: clickAction).
            data["url"] = data["clickAction"] = f"/hadash/index.html?door={m.camera}"
        for _user, service in phones:
            try:
                await self.hass.services.async_call(
                    "notify", service, {"title": title, "message": message, "data": data}, blocking=False
                )
            except Exception:  # noqa: BLE001 - one phone that fails must not stop the others
                _LOGGER.warning("Doorbell on your phone: could not reach %s", service)
        m.phoned = time.time()
        m.phones = len(phones)
        return len(phones)

    async def _send_all(self, m: Moment, payload: dict[str, Any], skip: str | None = None) -> None:
        for user, service in await admin_phones(self.hass):
            if user == skip:
                continue
            try:
                await self.hass.services.async_call("notify", service, payload, blocking=False)
            except Exception:  # noqa: BLE001
                pass

    async def _send_user(self, user_id: str, payload: dict[str, Any]) -> None:
        for user, service in await admin_phones(self.hass):
            if user != user_id:
                continue
            try:
                await self.hass.services.async_call("notify", service, payload, blocking=False)
            except Exception:  # noqa: BLE001
                pass

    async def _opened_inside(self, m: Moment, user_id: str | None) -> None:
        if m.done is not None:
            return
        who = await self.hass.auth.async_get_user(user_id) if user_id else None
        m.done = "inside"
        if m.cancel:
            m.cancel()
        lock = self._name(m.lock)
        text = f"{who.name} opened {lock}." if who and who.name else f"{lock} was opened from inside."
        # The same tag replaces the message, without Open.
        await self._send_all(m, {"title": "The door is answered", "message": text, "data": {"tag": m.tag}})

    async def pressed(self, event: Event) -> None:
        action = str(event.data.get("action") or "")
        if not action.startswith((OPEN, IGNORE, SAY)):
            return
        user = await self.hass.auth.async_get_user(event.context.user_id) if event.context.user_id else None
        if user is None or not user.is_admin:
            _LOGGER.warning("Doorbell on your phone: a phone that is not an administrator's pressed a button; ignored")
            return
        if action.startswith(SAY):
            which, _, moment_id = action[len(SAY):].partition("_")
            await self._quick(user.id, moment_id, which)
            return
        is_open = action.startswith(OPEN)
        moment_id = action[len(OPEN):] if is_open else action[len(IGNORE):]
        if not is_open:
            return
        m = self.moments.get(moment_id)
        if m is None or not m.live(time.time()):
            # A late tap does nothing, and says so.
            await self._send_user(user.id, {"title": "The door stays locked", "message": "Open works only while the doorbell moment lasts (2 minutes).", "data": {"tag": f"hadash_door_late_{moment_id}"}})
            return
        m.done = f"open:{user.name}"
        if m.cancel:
            m.cancel()
        # The lock's state change arrives after the call; it is ours, not someone in the house.
        m.opening = time.time() + 10
        lock = self._name(m.lock)
        try:
            await self.hass.services.async_call("lock", "unlock", {"entity_id": m.lock}, blocking=True)
        except Exception as err:  # noqa: BLE001 - the lock did not answer: the person must know
            _LOGGER.warning("Doorbell on your phone: %s did not unlock: %s", m.lock, err)
            await self._send_user(user.id, {"title": "The door did not open", "message": f"{lock} did not answer. Try the lock itself.", "data": {"tag": m.tag}})
            return
        await self._send_all(m, {"title": "The door is answered", "message": f"{user.name} opened {lock}.", "data": {"tag": m.tag}}, skip=user.id)
        await self._send_user(user.id, {"title": "Door open", "message": f"{lock} is unlocked.", "data": {"tag": m.tag}})

    async def _quick(self, user_id: str, moment_id: str, which: str) -> None:
        """A quick reply from the phone, said at the door in Home Assistant's voice. Only while the moment lasts."""
        m = self.moments.get(moment_id)
        if m is None or not m.camera or not which.isdigit() or int(which) >= len(QUICK):
            return
        if time.time() - m.at > MOMENT_S or m.saying or not self.can_talk(m.camera):
            return
        text = QUICK[int(which)][1]
        m.saying = True
        try:
            if await self.say_at_door(m.camera, text):
                return
            await self._send_user(user_id, {"title": "The doorbell did not answer", "message": "Your reply was not said. Try Talk in the message.", "data": {"tag": f"hadash_door_say_{m.id}"}})
        finally:
            m.saying = False

    async def say_at_door(self, camera: str, text: str) -> bool:
        """Says the text through the doorbell's speaker. A talk that is already open at this door (a tablet) is used
        as it is; otherwise a short one opens for the sentence and closes after it."""
        doors = talks(self.hass)
        talk = next((t for t in doors.talks.values() if t.entity_id == camera and t.step == "open"), None)
        if talk is not None:
            await talk.say(text)
            return True
        opened = asyncio.Event()
        over = asyncio.Event()

        @callback
        def heard(ev: dict[str, Any]) -> None:
            if ev.get("step") == "open":
                opened.set()
            elif ev.get("step") in ("failed", "ended"):
                over.set()

        leave = doors.begin(f"phone-{secrets.token_hex(4)}", camera, heard)
        try:
            waits = [asyncio.ensure_future(opened.wait()), asyncio.ensure_future(over.wait())]
            await asyncio.wait(waits, timeout=SPEAKER_WAIT_S, return_when=asyncio.FIRST_COMPLETED)
            for w in waits:
                w.cancel()
            talk = next((t for t in doors.talks.values() if t.entity_id == camera and t.step == "open"), None)
            if not opened.is_set() or talk is None:
                return False
            await talk.say(text)
            return True
        except Exception as err:  # noqa: BLE001 - the phone hears that it did not work
            _LOGGER.warning("Doorbell on your phone: the reply was not said: %s", err)
            return False
        finally:
            leave()


@websocket_api.websocket_command({vol.Required("type"): "hadash/door/open_ask", vol.Optional("wall"): str})
@websocket_api.async_response
async def ws_open_ask(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """A wall asks the administrators' phones to open the door. Anyone at the wall may ask; only a phone opens."""
    door: DoorOpen = hass.data[KEY]
    connection.send_result(msg["id"], await door.ask_from_wall(msg.get("wall")))


async def async_setup(hass: HomeAssistant) -> None:
    door = hass.data[KEY] = DoorOpen(hass)
    hass.bus.async_listen(EVENT_STATE_CHANGED, door._changed)
    hass.bus.async_listen("mobile_app_notification_action", door.pressed)
    websocket_api.async_register_command(hass, ws_open_ask)
