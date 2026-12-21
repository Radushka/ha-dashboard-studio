"""Guest room: the guest reaches the host from the guest room's tablet (free).

A guest room is one screen that belongs to a guest (renderer lib/guestRoom). Its "Message" tile sends a short
message to the phones of the administrators (the Home Assistant app). The phone shows three answers: On my way,
In 10 minutes, I will call you. The first answer pressed goes back to the tablet, which shows it under the message.

Nothing else is reachable from here: the message is plain words, never a command for the house.
"""

from __future__ import annotations

from collections.abc import Callable
import logging
import secrets
import time
from typing import Any

import voluptuous as vol

from homeassistant.components import websocket_api
from homeassistant.core import Event, HomeAssistant, callback

from .helper_phone import admin_phones

_LOGGER = logging.getLogger(__name__)

GUEST_ROOM = "hadash_guest_room"
ANSWER = "HADASH_GUESTROOM_"
ANSWERS = {"way": "On my way", "ten": "In 10 minutes", "call": "I will call you"}
MAX_WORDS = 300
KEEP_SECONDS = 6 * 3600
# A tablet cannot send more than this many messages in a short while (a child, or a stuck button).
BURST = 5
BURST_SECONDS = 600


class GuestRoom:
    """The messages of the last hours and their answers, kept in memory only."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self.sent: dict[str, dict[str, Any]] = {}
        self._listeners: list[Callable[[dict[str, Any]], None]] = []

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
    hass.bus.async_listen("mobile_app_notification_action", r.pressed)
    for cmd in (ws_message, ws_subscribe):
        websocket_api.async_register_command(hass, cmd)
