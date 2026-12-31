"""The bins are out: one tap on the bin stops the reminder on every screen.

Coming up (renderer lib/comingUp.ts) reminds the family of bin day, from Home Assistant's own calendars. When one
person took the bins out, they tap the bin on any screen (or say "the bins are out"), and every screen stops at once.
The calendar itself stays as it is. A bin day is known by its date and its words, "2026-12-31|recycling day", so the
next week's bins come back by themselves.

Stored: {"out": {key: time}}. A day that is over goes away.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import date, timedelta
import re
import time
from typing import Any

import voluptuous as vol

from homeassistant.components import websocket_api
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import STORAGE_VERSION

BINS = "hadash_bins"
STORAGE_KEY = "hadash.bins"
MAX_KEYS = 60
KEY = re.compile(r"^\d{4}-\d{2}-\d{2}\|.{1,200}$")


def trim(out: dict[str, float], today: date) -> dict[str, float]:
    """Yesterday stays too: a tablet in another time zone, or a bin day that ends after midnight."""
    oldest = (today - timedelta(days=1)).isoformat()
    return dict(sorted((k, v) for k, v in out.items() if k[:10] >= oldest)[:MAX_KEYS])


class BinsOut:
    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self._store: Store[dict[str, Any]] = Store(hass, STORAGE_VERSION, STORAGE_KEY)
        self.out: dict[str, float] = {}
        self._listeners: list[Callable[[], None]] = []

    async def async_load(self) -> None:
        data = await self._store.async_load() or {}
        self.out = trim(dict(data.get("out") or {}), dt_util.now().date())

    def info(self) -> dict[str, Any]:
        return {"out": sorted(trim(self.out, dt_util.now().date()))}

    def set(self, keys: list[str], out: bool) -> None:
        for key in keys:
            if out:
                self.out.setdefault(key, time.time())
            else:
                self.out.pop(key, None)
        self.out = trim(self.out, dt_util.now().date())
        self._store.async_delay_save(lambda: {"out": self.out}, 2)
        for cb in list(self._listeners):
            cb()

    def is_out(self, day: str, words: str) -> bool:
        """An event of the calendar, by its day and its words, is marked as done."""
        return bin_key(day, words) in self.out

    def async_listen(self, cb: Callable[[], None]) -> Callable[[], None]:
        self._listeners.append(cb)
        return lambda: self._listeners.remove(cb)


def bin_key(day: str, words: str) -> str:
    """The same key as the screens make (renderer lib/comingUp.ts binKey)."""
    import unicodedata  # noqa: PLC0415

    flat = "".join(c for c in unicodedata.normalize("NFD", words.strip().lower()) if not "\u0300" <= c <= "\u036f")
    return f"{day[:10]}|{flat[:200]}"


async def async_setup(hass: HomeAssistant) -> None:
    bins = BinsOut(hass)
    await bins.async_load()
    hass.data[BINS] = bins
    for command in (ws_subscribe, ws_set):
        websocket_api.async_register_command(hass, command)


# Anyone at a wall may say that the bins are out; it changes nothing but the reminder.


@websocket_api.websocket_command({vol.Required("type"): "hadash/bins/subscribe"})
@callback
def ws_subscribe(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    bins: BinsOut = hass.data[BINS]

    @callback
    def forward() -> None:
        connection.send_message(websocket_api.event_message(msg["id"], bins.info()))

    connection.subscriptions[msg["id"]] = bins.async_listen(forward)
    connection.send_result(msg["id"])
    forward()


@websocket_api.websocket_command(
    {
        vol.Required("type"): "hadash/bins/set",
        vol.Required("keys"): vol.All([vol.All(str, vol.Match(KEY))], vol.Length(min=1, max=10)),
        vol.Required("out"): bool,
    }
)
@callback
def ws_set(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    hass.data[BINS].set(msg["keys"], msg["out"])
    connection.send_result(msg["id"])
