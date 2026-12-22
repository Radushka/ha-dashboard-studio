"""Guest room: the guest reaches the host from the guest room's tablet (free).

A guest room is one screen that belongs to a guest (renderer lib/guestRoom). Its "Message" tile sends a short
message to the phones of the administrators (the Home Assistant app). The phone shows three answers: On my way,
In 10 minutes, I will call you. The first answer pressed goes back to the tablet, which shows it under the message.

Nothing else is reachable from here: the message is plain words, never a command for the house.

The last day of a stay (optional, guestRoom.lastDay of the screen): that day at checkout time the phones ask
"Has Sophie left?". "Yes, turn Guest room off" turns it off on that screen (a new publish); "Staying another day"
moves the last day to tomorrow. Without an answer nothing changes, and the phones ask again the next day.
"""

from __future__ import annotations

from collections.abc import Callable
import copy
from datetime import date, datetime, timedelta
import logging
import secrets
import time
from typing import Any

import voluptuous as vol

from homeassistant.components import websocket_api
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import DOMAIN
from .helper_phone import admin_phones

_LOGGER = logging.getLogger(__name__)

GUEST_ROOM = "hadash_guest_room"
ANSWER = "HADASH_GUESTROOM_"
ANSWERS = {"way": "On my way", "ten": "In 10 minutes", "call": "I will call you"}
MAX_WORDS = 300
KEEP_SECONDS = 6 * 3600
LEFT = "HADASH_GUESTROOM_LEFT_"
STAYING = "HADASH_GUESTROOM_STAY_"
CHECKOUT = "11:00"
# A tablet cannot send more than this many messages in a short while (a child, or a stuck button).
BURST = 5
BURST_SECONDS = 600


class GuestRoom:
    """The messages of the last hours and their answers, kept in memory only."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self.sent: dict[str, dict[str, Any]] = {}
        self._listeners: list[Callable[[dict[str, Any]], None]] = []
        # The stay-end questions already asked: "<screen>|<date>" -> time. Kept, so a restart does not ask twice.
        self._store: Store[dict[str, Any]] = Store(hass, 1, "hadash.guest_room")
        self.asked: dict[str, float] = {}

    async def async_load(self) -> None:
        self.asked = dict(((await self._store.async_load()) or {}).get("asked", {}))

    def _forget(self) -> None:
        old = time.time() - KEEP_SECONDS
        for key in [k for k, m in self.sent.items() if m["at"] < old]:
            del self.sent[key]

    def recent(self, screen: str, seconds: float = BURST_SECONDS) -> int:
        since = time.time() - seconds
        return sum(1 for m in self.sent.values() if m["screen"] == screen and m["at"] >= since)

    @callback
    def async_listen(self, cb: Callable[[dict[str, Any]], None]) -> Callable[[], None]:
        self._listeners.append(cb)
        return lambda: self._listeners.remove(cb)

    def _tell(self, m: dict[str, Any]) -> None:
        for cb in list(self._listeners):
            cb(public(m))

    async def send(self, words: str, guest: str, room: str, screen: str) -> dict[str, Any]:
        self._forget()
        words = " ".join(words.split())[:MAX_WORDS]
        if not words:
            return {"ok": False, "why": "empty"}
        if self.recent(screen) >= BURST:
            return {"ok": False, "why": "busy"}
        key = secrets.token_hex(6)
        who = guest.strip()[:40] or "Your guest"
        where = room.strip()[:40] or "the guest room"
        phones = await admin_phones(self.hass)
        for _user, service in phones:
            try:
                await self.hass.services.async_call(
                    "notify",
                    service,
                    {
                        "title": f"{who} in {where}",
                        "message": words,
                        "data": {
                            "tag": f"hadash_guestroom_{key}",
                            "actions": [{"action": f"{ANSWER}{a}_{key}", "title": t} for a, t in ANSWERS.items()],
                        },
                    },
                    blocking=False,
                )
            except Exception:  # noqa: BLE001 - one phone that fails must not stop the others
                _LOGGER.warning("Guest room: could not reach %s", service)
        m = {"id": key, "words": words, "screen": screen, "at": time.time(), "phones": len(phones), "answer": None, "by": None}
        self.sent[key] = m
        self._tell(m)
        return {"ok": bool(phones), **public(m)}

    async def pressed(self, event: Event) -> None:
        action = str(event.data.get("action") or "")
        if action.startswith((LEFT, STAYING)):
            await self._stay_answer(action, event)
            return
        if not action.startswith(ANSWER):
            return
        kind, _, key = action[len(ANSWER):].partition("_")
        m = self.sent.get(key)
        if m is None or kind not in ANSWERS or m["answer"]:
            return
        user = await self.hass.auth.async_get_user(event.context.user_id) if event.context.user_id else None
        if user is None or not user.is_admin:
            _LOGGER.warning("Guest room: a phone that is not an administrator's answered; ignored")
            return
        m["answer"] = kind
        m["by"] = (user.name or "").split(" ")[0] or None
        self._tell(m)
        # The other phones stop asking: one answer is enough.
        for _user, service in await admin_phones(self.hass):
            try:
                await self.hass.services.async_call(
                    "notify", service, {"message": "clear_notification", "data": {"tag": f"hadash_guestroom_{key}"}}, blocking=False
                )
            except Exception:  # noqa: BLE001
                pass


    # ---- The last day of the stay ----

    def _layout(self) -> dict[str, Any] | None:
        store = self.hass.data.get(DOMAIN)
        layout = getattr(store, "layout", None)
        return layout if isinstance(layout, dict) else None

    def due(self, now: datetime) -> list[dict[str, Any]]:
        """Guest rooms whose last day has come and whose checkout time has passed, not yet asked today."""
        out = []
        for screen in (self._layout() or {}).get("screens") or []:
            room = ((screen or {}).get("layout") or {}).get("guestRoom") or {}
            last = _day(room.get("lastDay"))
            if not room.get("on") or last is None or now.date() < last:
                continue
            hh, _, mm = str(room.get("checkout") or CHECKOUT).partition(":")
            try:
                at = now.replace(hour=int(hh), minute=int(mm or 0), second=0, microsecond=0)
            except ValueError:
                at = now.replace(hour=11, minute=0, second=0, microsecond=0)
            if now < at or f"{screen.get('id')}|{now.date().isoformat()}" in self.asked:
                continue
            out.append({"id": str(screen.get("id") or ""), "name": str(screen.get("name") or ""), "guest": str(room.get("name") or "").strip()})
        return out

    async def tick(self, now: datetime | None = None) -> None:
        now = now or dt_util.now()
        old = time.time() - 30 * 86400
        for key in [k for k, v in self.asked.items() if v < old]:
            del self.asked[key]
        for s in self.due(now):
            self.asked[f"{s['id']}|{now.date().isoformat()}"] = time.time()
            self._store.async_delay_save(lambda: {"asked": self.asked}, 1)
            who = s["guest"] or "your guest"
            for _user, service in await admin_phones(self.hass):
                try:
                    await self.hass.services.async_call(
                        "notify",
                        service,
                        {
                            "title": f"Has {who} left?",
                            "message": f"Guest room is still on for {s['name'] or 'the guest room'}.",
                            "data": {
                                "tag": f"hadash_guestroom_end_{s['id']}",
                                "actions": [
                                    {"action": f"{LEFT}{s['id']}", "title": "Yes, turn Guest room off"},
                                    {"action": f"{STAYING}{s['id']}", "title": "Staying another day"},
                                ],
                            },
                        },
                        blocking=False,
                    )
                except Exception:  # noqa: BLE001 - one phone that fails must not stop the others
                    _LOGGER.warning("Guest room: could not reach %s", service)

    def room_of(self, screen_id: str) -> dict[str, Any] | None:
        """The guestRoom settings of one screen in the published layout, or None."""
        for screen in (self._layout() or {}).get("screens") or []:
            if str((screen or {}).get("id")) == screen_id:
                room = ((screen or {}).get("layout") or {}).get("guestRoom")
                return room if isinstance(room, dict) else None
        return None

    def rooms(self) -> list[dict[str, str]]:
        """Screens set up for Guest room once (the studio keeps guestRoom after it is turned off)."""
        out = []
        for screen in (self._layout() or {}).get("screens") or []:
            room = ((screen or {}).get("layout") or {}).get("guestRoom")
            if isinstance(room, dict) and screen.get("id"):
                out.append({"id": str(screen["id"]), "name": str(screen.get("name") or screen["id"])})
        return out

    async def change(self, screen_id: str, fn: Callable[[dict[str, Any]], bool], user: str | None) -> bool:
        """Change one screen's guestRoom and publish it. fn returns False when there is nothing to change."""
        store = self.hass.data.get(DOMAIN)
        layout = self._layout()
        if layout is None or not hasattr(store, "async_publish"):
            return False
        new = copy.deepcopy(layout)
        screen = next((x for x in new.get("screens") or [] if str(x.get("id")) == screen_id), None)
        room = ((screen or {}).get("layout") or {}).get("guestRoom")
        if not isinstance(room, dict) or not fn(room):
            return False
        await store.async_publish(new, user)
        return True

    async def _stay_answer(self, action: str, event: Event) -> None:
        left = action.startswith(LEFT)
        screen_id = action[len(LEFT if left else STAYING):]
        user = await self.hass.auth.async_get_user(event.context.user_id) if event.context.user_id else None
        if user is None or not user.is_admin:
            _LOGGER.warning("Guest room: a phone that is not an administrator's answered; ignored")
            return

        def end(room: dict[str, Any]) -> bool:
            if not room.get("on"):
                return False
            if left:
                # Off on that screen; the name and the Wi-Fi stay ready for the next guest. The last day is done.
                room.pop("on", None)
                room.pop("lastDay", None)
            else:
                last = _day(room.get("lastDay")) or dt_util.now().date()
                room["lastDay"] = (max(last, dt_util.now().date()) + timedelta(days=1)).isoformat()
            return True

        if not await self.change(screen_id, end, user.name):
            return
        for _user, service in await admin_phones(self.hass):
            try:
                await self.hass.services.async_call(
                    "notify", service, {"message": "clear_notification", "data": {"tag": f"hadash_guestroom_end_{screen_id}"}}, blocking=False
                )
            except Exception:  # noqa: BLE001
                pass


def _day(value: Any) -> date | None:
    try:
        return date.fromisoformat(str(value)[:10]) if value else None
    except ValueError:
        return None


def public(m: dict[str, Any]) -> dict[str, Any]:
    """What a tablet sees: the words, when, how many phones, and the answer in plain words."""
    return {
        "id": m["id"], "words": m["words"], "screen": m["screen"], "at": m["at"], "phones": m["phones"],
        "answer": ANSWERS.get(m["answer"] or ""), "answer_key": m["answer"], "by": m["by"],
    }


def _room(hass: HomeAssistant) -> GuestRoom:
    return hass.data[GUEST_ROOM]


@websocket_api.websocket_command({
    vol.Required("type"): "hadash/guestroom/message",
    vol.Required("words"): str,
    vol.Optional("guest", default=""): str,
    vol.Optional("room", default=""): str,
    vol.Optional("screen", default=""): str,
})
@websocket_api.async_response
async def ws_message(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """The guest's message to the host's phones."""
    result = await _room(hass).send(msg["words"], msg["guest"], msg["room"], msg["screen"][:80])
    connection.send_result(msg["id"], result)


@websocket_api.websocket_command({vol.Required("type"): "hadash/guestroom/subscribe", vol.Optional("screen", default=""): str})
@callback
def ws_subscribe(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """This screen's messages and their answers, as they come."""
    r = _room(hass)
    screen = msg["screen"]

    @callback
    def changed(m: dict[str, Any]) -> None:
        if m["screen"] == screen:
            connection.send_message(websocket_api.event_message(msg["id"], m))

    connection.subscriptions[msg["id"]] = r.async_listen(changed)
    connection.send_result(msg["id"])
    r._forget()
    last = max((m for m in r.sent.values() if m["screen"] == screen), key=lambda m: m["at"], default=None)
    if last:
        changed(public(last))


async def async_setup(hass: HomeAssistant) -> None:
    r = hass.data[GUEST_ROOM] = GuestRoom(hass)
    await r.async_load()

    async def minute(_now: datetime) -> None:
        await r.tick()

    unsubs = [
        hass.bus.async_listen("mobile_app_notification_action", r.pressed),
        async_track_time_interval(hass, minute, timedelta(seconds=60), cancel_on_shutdown=True),
    ]

    @callback
    def on_stop(_event: Event) -> None:
        while unsubs:
            unsubs.pop()()

    hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, on_stop)
    for cmd in (ws_message, ws_subscribe):
        websocket_api.async_register_command(hass, cmd)
