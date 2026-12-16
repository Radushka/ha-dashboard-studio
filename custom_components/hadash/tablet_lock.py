"""Tablet lock (free): guests and children stay on the dashboard of a shared wall tablet.

1. One PIN for every screen, set once in the studio and kept here (only a salted hash). Fire tablets, iPads, the
   Fire TV and browsers all ask for the same PIN before the wall app's setup page, "Arrange this screen" and
   "Sign out". The wall app keeps the hash too (from the page), so a tablet that cannot reach Home Assistant still
   opens its setup page with the PIN, and nobody is ever locked out.
2. Ask my phone: instead of typing a PIN where a child watches, the tablet asks the administrators' phones. Allow
   asks for Face ID or the phone's code first (iPhone), and only an administrator's phone counts (Home Assistant tells
   us whose phone pressed it). The answer is good for one ask, for 2 minutes.
3. The lock is a real switch (switch.dashboard_studio_tablet_lock), so an automation can turn it off when only
   adults are home. It is on by itself once a PIN is set. Without a PIN nothing is locked.
4. Five wrong PINs at one screen within 10 minutes: that screen waits one minute before it takes a new PIN, and the
   administrators' phones hear about it once (a calm line, not an alarm).
5. "Little hands" (theme.lock.guard, on unless off): while locked, the dashboard asks the same PIN or phone before
   grown-up taps: unlocking a door, turning the alarm off, opening a garage door or a gate. That part is the page's
   (lib/tabletLock.svelte.ts); it keeps a child from a door, not a person who knows Home Assistant.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
import hashlib
import hmac
import logging
import re
import secrets
import time
from typing import Any

import voluptuous as vol

from homeassistant.components import websocket_api
from homeassistant.core import CALLBACK_TYPE, Event, HomeAssistant, callback
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.storage import Store

from .helper_phone import admin_phones

_LOGGER = logging.getLogger(__name__)

KEY = "hadash_tablet_lock"
STORAGE_KEY = "hadash.tablet_lock"
ALLOW = "HADASH_LOCK_ALLOW_"
NO = "HADASH_LOCK_NO_"
# A PIN is 4 to 8 digits.
PIN = re.compile(r"^\d{4,8}$")
# Wrong PINs at one screen: this many within WRONG_WINDOW_S, then WAIT_S of waiting.
WRONG_MAX = 5
WRONG_WINDOW_S = 600
WAIT_S = 60
# How long a phone's Allow counts after the tablet asked.
ASK_S = 120
# The same screen asks the phones again only after this long.
ASK_AGAIN_S = 20


def pin_hash(salt: str, pin: str) -> str:
    """The stored form of a PIN. The wall apps compute the same (SHA-256 of salt + PIN, hex) when offline."""
    return hashlib.sha256((salt + pin).encode()).hexdigest()


@dataclass
class Ask:
    id: str
    wall: str
    at: float
    listeners: list[Callable[[dict[str, Any]], None]] = field(default_factory=list)
    done: str | None = None
    cancel: CALLBACK_TYPE | None = None

    @property
    def tag(self) -> str:
        return f"hadash_lock_{self.id}"


class TabletLock:
    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self._store: Store[dict[str, Any]] = Store(hass, 1, STORAGE_KEY)
        self.salt = ""
        self.hash = ""
        self.digits = 0
        # The switch's state; the switch sets it (switch.py) and restores it after a restart.
        self.on = True
        self._listeners: list[Callable[[], None]] = []
        self._wrong: dict[str, deque[float]] = {}
        self._wait: dict[str, float] = {}
        self._told: dict[str, float] = {}
        self.asks: dict[str, Ask] = {}

    async def async_load(self) -> None:
        data = await self._store.async_load()
        if isinstance(data, dict):
            self.salt = str(data.get("salt") or "")
            self.hash = str(data.get("hash") or "")
            self.digits = int(data.get("digits") or 0)

    @property
    def has_pin(self) -> bool:
        return bool(self.salt and self.hash)

    @property
    def locked(self) -> bool:
        return self.on and self.has_pin

    def summary(self) -> dict[str, Any]:
        """What every screen needs: whether it is locked, how many digits, and the offline check for the wall app."""
        return {
            "locked": self.locked,
            "switch": self.on,
            "pin": self.has_pin,
            "digits": self.digits,
            "offline": {"salt": self.salt, "hash": self.hash} if self.locked else None,
        }

    @callback
    def async_listen(self, cb: Callable[[], None]) -> Callable[[], None]:
        self._listeners.append(cb)
        return lambda: self._listeners.remove(cb) if cb in self._listeners else None

    @callback
    def changed(self) -> None:
        for cb in list(self._listeners):
            cb()

    # ---- The PIN ----

    @callback
    def set_pin(self, pin: str | None) -> bool:
        """A new PIN (the old one stops at once), or None to take the PIN away. Returns True when the switch should
        turn on: a first PIN locks the tablets, which is what setting one means."""
        first = not self.has_pin
        if pin:
            self.salt = secrets.token_hex(8)
            self.hash = pin_hash(self.salt, pin)
            self.digits = len(pin)
        else:
            self.salt = self.hash = ""
            self.digits = 0
        self._store.async_delay_save(lambda: {"salt": self.salt, "hash": self.hash, "digits": self.digits}, 1)
        self._wrong.clear()
        self._wait.clear()
        self.changed()
        return bool(pin) and first

    def check(self, pin: str, wall: str, always: bool = False) -> dict[str, Any]:
        """{ok} for a PIN typed at a screen, or {ok: False, wait: seconds} while that screen must wait.
        always: the PIN must be right even while the tablets are open (Guard mode turns off only with it)."""
        now = time.time()
        if not self.has_pin:
            return {"ok": not always}
        if not self.locked and not always:
            return {"ok": True}
        wait = self._wait.get(wall, 0) - now
        if wait > 0:
            return {"ok": False, "wait": int(wait) + 1}
        if hmac.compare_digest(pin_hash(self.salt, str(pin)), self.hash):
            self._wrong.pop(wall, None)
            return {"ok": True}
        wrong = self._wrong.setdefault(wall, deque())
        wrong.append(now)
        while wrong and now - wrong[0] > WRONG_WINDOW_S:
            wrong.popleft()
        if len(wrong) >= WRONG_MAX:
            wrong.clear()
            self._wait[wall] = now + WAIT_S
            if now - self._told.get(wall, 0) > WRONG_WINDOW_S:
                self._told[wall] = now
                self.hass.async_create_task(self._tell_tried(wall))
            return {"ok": False, "wait": WAIT_S}
        return {"ok": False, "left": WRONG_MAX - len(wrong)}

    async def _tell_tried(self, wall: str) -> None:
        where = wall or "A tablet"
        for _user, service in await admin_phones(self.hass):
            try:
                await self.hass.services.async_call(
                    "notify",
                    service,
                    {"title": "Tablet lock", "message": f"Someone tried to open the settings on {where}. It waits one minute now.", "data": {"tag": f"hadash_lock_tried_{wall}"}},
                    blocking=False,
                )
            except Exception:  # noqa: BLE001 - one phone that fails must not stop the others
                _LOGGER.warning("Tablet lock: could not reach %s", service)

    # ---- Ask my phone ----

    async def ask(self, wall: str, listener: Callable[[dict[str, Any]], None]) -> tuple[Ask, int]:
        """Asks the administrators' phones. A screen that asked a moment ago joins the same ask."""
        now = time.time()
        for old in [a for a in self.asks.values() if now - a.at > ASK_S * 2]:
            self.asks.pop(old.id, None)
        same = next((a for a in self.asks.values() if a.wall == wall and a.done is None and now - a.at < ASK_AGAIN_S), None)
        if same is not None:
            same.listeners.append(listener)
            return same, -1
        a = Ask(id=secrets.token_urlsafe(9), wall=wall, at=now, listeners=[listener])
        self.asks[a.id] = a
        # An async function, so it runs on Home Assistant's loop (a plain lambda runs in a worker thread, where
        # creating a task is refused; 15 Dec 2026).
        async def later(_now: Any) -> None:
            await self._end(a, "ended")

        a.cancel = async_call_later(self.hass, ASK_S, later)
        phones = await admin_phones(self.hass)
        where = wall or "A tablet"
        data = {
            "tag": a.tag,
            "actions": [
                # iPhone: Face ID or the code first, so a phone in a child's hands never allows.
                {"action": f"{ALLOW}{a.id}", "title": "Allow", "authenticationRequired": True},
                {"action": f"{NO}{a.id}", "title": "No"},
            ],
            "push": {"interruption-level": "time-sensitive"},
            "ttl": 0,
            "priority": "high",
        }
        for _user, service in phones:
            try:
                await self.hass.services.async_call(
                    "notify",
                    service,
                    {"title": f"{where} asks for grown-up access", "message": "Allow opens it once, for 2 minutes.", "data": data},
                    blocking=False,
                )
            except Exception:  # noqa: BLE001
                _LOGGER.warning("Tablet lock: could not reach %s", service)
        return a, len(phones)

    def leave(self, a: Ask, listener: Callable[[dict[str, Any]], None]) -> None:
        if listener in a.listeners:
            a.listeners.remove(listener)

    async def _end(self, a: Ask, how: str, by: str | None = None) -> None:
        if a.done is not None:
            return
        a.done = how
        if a.cancel:
            a.cancel()
            a.cancel = None
        for cb in list(a.listeners):
            cb({"answer": how, "by": by})
        # The message leaves the other phones, so nobody taps an Allow that would do nothing.
        for _user, service in await admin_phones(self.hass):
            try:
                await self.hass.services.async_call("notify", service, {"message": "clear_notification", "data": {"tag": a.tag}}, blocking=False)
            except Exception:  # noqa: BLE001
                pass

    async def pressed(self, event: Event) -> None:
        action = str(event.data.get("action") or "")
        if not action.startswith((ALLOW, NO)):
            return
        user = await self.hass.auth.async_get_user(event.context.user_id) if event.context.user_id else None
        if user is None or not user.is_admin:
            _LOGGER.warning("Tablet lock: a phone that is not an administrator's pressed a button; ignored")
            return
        allow = action.startswith(ALLOW)
        a = self.asks.get(action[len(ALLOW) :] if allow else action[len(NO) :])
        if a is None or a.done is not None or time.time() - a.at > ASK_S:
            return
        await self._end(a, "allow" if allow else "no", user.name)


# ---- The screens ----


def _lock(hass: HomeAssistant) -> TabletLock:
    return hass.data[KEY]


@websocket_api.websocket_command({vol.Required("type"): "hadash/lock/subscribe"})
@callback
def ws_subscribe(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """The lock now and after each change (PIN set, switch turned)."""
    lock = _lock(hass)

    @callback
    def changed() -> None:
        connection.send_message(websocket_api.event_message(msg["id"], lock.summary()))

    connection.subscriptions[msg["id"]] = lock.async_listen(changed)
    connection.send_result(msg["id"])
    changed()


@websocket_api.websocket_command({vol.Required("type"): "hadash/lock/check", vol.Required("pin"): str, vol.Optional("wall", default=""): str})
@callback
def ws_check(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    connection.send_result(msg["id"], _lock(hass).check(msg["pin"], msg["wall"][:60]))


@websocket_api.websocket_command({vol.Required("type"): "hadash/lock/ask", vol.Optional("wall", default=""): str})
@websocket_api.async_response
async def ws_ask(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """Asks the phones. The screen hears {phones} (-1: it joined an ask of a moment ago), then the answer:
    {answer: allow | no | ended, by}."""
    lock = _lock(hass)

    @callback
    def answered(ev: dict[str, Any]) -> None:
        connection.send_message(websocket_api.event_message(msg["id"], ev))

    a, phones = await lock.ask(msg["wall"][:60], answered)
    connection.subscriptions[msg["id"]] = lambda: lock.leave(a, answered)
    connection.send_result(msg["id"])
    connection.send_message(websocket_api.event_message(msg["id"], {"phones": phones}))


@websocket_api.websocket_command({vol.Required("type"): "hadash/lock/set_pin", vol.Optional("pin"): vol.Any(None, str)})
@websocket_api.require_admin
@callback
def ws_set_pin(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """The studio sets a new PIN, or takes it away (pin: null). Admins only."""
    pin = msg.get("pin") or None
    if pin is not None and not PIN.match(pin):
        connection.send_error(msg["id"], "bad_pin", "A PIN is 4 to 8 digits.")
        return
    lock = _lock(hass)
    if lock.set_pin(pin) and not lock.on:
        switch = hass.data.get(f"{KEY}_switch")
        if switch is not None:
            switch.set(True)
    connection.send_result(msg["id"], lock.summary())


async def async_setup(hass: HomeAssistant) -> None:
    lock = hass.data[KEY] = TabletLock(hass)
    await lock.async_load()
    hass.bus.async_listen("mobile_app_notification_action", lock.pressed)
    for cmd in (ws_subscribe, ws_check, ws_ask, ws_set_pin):
        websocket_api.async_register_command(hass, cmd)
