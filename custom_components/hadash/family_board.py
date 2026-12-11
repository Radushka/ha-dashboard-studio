"""Family board: stars for chores, and chores that come back each morning.

The Family board (renderer FamilyBoardView) shows the week of each person and their chores, taken from Home
Assistant's own calendars and to-do lists. When a chore is ticked on the board, a star goes to its person; the stars
are kept here so every tablet and the TV show the same count. A chore ticked with "again" comes back (not done) at
4 AM the next day, so a child's daily chores need no setup: tick today, there again tomorrow.

The family goal (Pro) is one shared reward for the week's stars of everyone together ("Pizza night", 30 stars),
set on any tablet; the stars start again each Monday, the goal stays.

Stored: {"stars": [{"person": "person.leo", "list": "todo.leo", "uid": "...", "day": "YYYY-MM-DD", "again": bool,
"back": bool}], "goal": {"text": str, "stars": int} or None}. Stars older than STAR_DAYS days go away.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import date, datetime, timedelta
import logging
from typing import Any

import voluptuous as vol

from homeassistant.components import websocket_api
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.event import async_track_time_change
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import STORAGE_VERSION

_LOGGER = logging.getLogger(__name__)

FAMILY_BOARD = "hadash_family_board"
STORAGE_KEY = "hadash.family_board"
STAR_DAYS = 35
MAX_STARS = 3000
MORNING_HOUR = 4


def to_reopen(stars: list[dict[str, Any]], today: date) -> list[dict[str, Any]]:
    """The stars whose chores come back this morning: ticked before today with "again", not brought back yet.
    One per chore: the same chore ticked on two days comes back once."""
    seen: set[tuple[str, str]] = set()
    out = []
    for s in reversed(stars):
        key = (s["list"], s["uid"])
        if key in seen:
            continue
        seen.add(key)
        if s.get("again") and not s.get("back") and s["day"] < today.isoformat():
            out.append(s)
    return out


def trim(stars: list[dict[str, Any]], today: date) -> list[dict[str, Any]]:
    oldest = (today - timedelta(days=STAR_DAYS)).isoformat()
    return [s for s in stars if s["day"] >= oldest][-MAX_STARS:]


class FamilyBoard:
    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self.store: Store[dict[str, Any]] = Store(hass, STORAGE_VERSION, STORAGE_KEY)
        self.stars: list[dict[str, Any]] = []
        self.goal: dict[str, Any] | None = None
        self._listeners: list[Callable[[], None]] = []

    async def async_load(self) -> None:
        data = await self.store.async_load() or {}
        self.stars = trim(list(data.get("stars") or []), dt_util.now().date())
        self.goal = data.get("goal") or None
        self._unsub = async_track_time_change(self.hass, self._morning, hour=MORNING_HOUR, minute=0, second=0)
        self.hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, self._stop)

    def _stop(self, _event: Event | None = None) -> None:
        if self._unsub:
            self._unsub()
            self._unsub = None

    def _changed(self) -> None:
        self.store.async_delay_save(lambda: {"stars": self.stars, "goal": self.goal}, 2)
        for cb in list(self._listeners):
            cb()

    def info(self) -> dict[str, Any]:
        return {"stars": [{k: s[k] for k in ("person", "list", "uid", "day")} for s in self.stars], "goal": self.goal}

    def set_goal(self, text: str, stars: int) -> None:
        self.goal = {"text": text, "stars": stars} if text and stars else None
        self._changed()

    def async_listen(self, cb: Callable[[], None]) -> Callable[[], None]:
        self._listeners.append(cb)
        return lambda: self._listeners.remove(cb)

    def star(self, person: str, todo: str, uid: str, again: bool) -> None:
        today = dt_util.now().date().isoformat()
        # Ticked twice the same day (ticked, unticked, ticked): still one star.
        if any(s["list"] == todo and s["uid"] == uid and s["day"] == today for s in self.stars):
            return
        self.stars.append({"person": person, "list": todo, "uid": uid, "day": today, "again": again, "back": False})
        self.stars = trim(self.stars, dt_util.now().date())
        self._changed()

    def unstar(self, todo: str, uid: str) -> None:
        """Unticked again the same day: the star goes back."""
        today = dt_util.now().date().isoformat()
        before = len(self.stars)
        self.stars = [s for s in self.stars if not (s["list"] == todo and s["uid"] == uid and s["day"] == today)]
        if len(self.stars) != before:
            self._changed()

    async def _morning(self, _now: datetime | None = None) -> None:
        today = dt_util.now().date()
        for s in to_reopen(self.stars, today):
            s["back"] = True
            if self.hass.states.get(s["list"]) is None:
                continue
            try:
                await self.hass.services.async_call("todo", "update_item", {"entity_id": s["list"], "item": s["uid"], "status": "needs_action"}, blocking=True)
            except Exception:  # noqa: BLE001 - the chore was deleted or renamed: nothing to bring back.
                _LOGGER.debug("Family board: chore %s in %s is gone", s["uid"], s["list"])
        self.stars = trim(self.stars, today)
        self._changed()


async def async_setup(hass: HomeAssistant) -> None:
    board = FamilyBoard(hass)
    await board.async_load()
    hass.data[FAMILY_BOARD] = board
    for command in (ws_subscribe, ws_star, ws_unstar, ws_goal):
        websocket_api.async_register_command(hass, command)


@websocket_api.websocket_command({vol.Required("type"): "hadash/board/subscribe"})
@callback
def ws_subscribe(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    board: FamilyBoard = hass.data[FAMILY_BOARD]

    @callback
    def forward() -> None:
        connection.send_message(websocket_api.event_message(msg["id"], board.info()))

    connection.subscriptions[msg["id"]] = board.async_listen(forward)
    connection.send_result(msg["id"])
    forward()


@websocket_api.websocket_command(
    {
        vol.Required("type"): "hadash/board/star",
        vol.Required("person"): vol.All(str, vol.Match(r"^person\.[a-z0-9_]+$")),
        vol.Required("list"): vol.All(cv.entity_id, vol.Match(r"^todo\.")),
        vol.Required("uid"): vol.All(str, vol.Length(min=1, max=200)),
        vol.Optional("again", default=True): bool,
    }
)
@callback
def ws_star(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    hass.data[FAMILY_BOARD].star(msg["person"], msg["list"], msg["uid"], msg["again"])
    connection.send_result(msg["id"])


@websocket_api.websocket_command(
    {
        vol.Required("type"): "hadash/board/unstar",
        vol.Required("list"): vol.All(cv.entity_id, vol.Match(r"^todo\.")),
        vol.Required("uid"): vol.All(str, vol.Length(min=1, max=200)),
    }
)
@callback
def ws_unstar(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    hass.data[FAMILY_BOARD].unstar(msg["list"], msg["uid"])
    connection.send_result(msg["id"])


@websocket_api.websocket_command(
    {
        vol.Required("type"): "hadash/board/goal",
        vol.Required("text"): vol.All(str, vol.Length(max=60)),
        vol.Required("stars"): vol.All(int, vol.Range(min=0, max=500)),
    }
)
@callback
def ws_goal(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """The family goal; empty text or 0 stars takes it away."""
    hass.data[FAMILY_BOARD].set_goal(msg["text"].strip(), msg["stars"])
    connection.send_result(msg["id"])
