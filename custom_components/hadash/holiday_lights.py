"""Holiday lights with no setup (free).

From the first Sunday of Advent to 6 January, the home's festive lights come on at sunset and go off at bedtime,
every year, with no dates to edit. The lights are found by their names (a tree, a garland, "Christmas", in English,
French, German and Spanish), or picked once on the Holiday lights tile. Home Assistant keeps the times here, so it
works when every tablet sleeps.

Turned off by hand in the evening, they stay off until the next sunset: each evening turns them on once.

Stored: {"enabled": bool, "lights": [entity_id] or None (found by name), "off_at": "HH:MM", "done": "YYYY-MM-DD"}.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import date, datetime, time, timedelta
import logging
import re
from typing import Any

import voluptuous as vol

from homeassistant.components import websocket_api
from homeassistant.const import EVENT_HOMEASSISTANT_STOP, SUN_EVENT_SUNSET
from homeassistant.core import Event, HomeAssistant, ServiceCall, callback
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.event import async_track_sunrise, async_track_sunset, async_track_time_change
from homeassistant.helpers.storage import Store
from homeassistant.helpers.sun import get_astral_event_date
from homeassistant.util import dt as dt_util

from .const import DOMAIN, STORAGE_VERSION

_LOGGER = logging.getLogger(__name__)

HOLIDAY_LIGHTS = "hadash_holiday_lights"
STORAGE_KEY = "hadash.holiday_lights"
DEFAULT_OFF = "23:00"
DOMAINS = ("light", "switch")
MAX_LIGHTS = 24
# Names that mean festive lights. A plain "string" or "tree" alone is common enough in a home to count.
FESTIVE = re.compile(
    r"christmas|xmas|holiday|festive|advent|garland|fairy|twinkle|tree|nativity|\bstar\b|icicle|wreath|"
    r"no[eë]l|sapin|guirlande|f[eê]te|weihnacht|tannenbaum|lichterkette|christbaum|adventskranz|"
    r"navidad|navide|[aá]rbol|bel[eé]n|guirnalda",
    re.IGNORECASE,
)


def advent_sunday(year: int) -> date:
    """The first Sunday of Advent: the fourth Sunday before Christmas, between 27 November and 3 December."""
    christmas = date(year, 12, 25)
    # Christmas itself does not count: a Christmas on Sunday has Advent start four weeks earlier.
    last = christmas - timedelta(days=(christmas.weekday() + 1) % 7 or 7)
    return last - timedelta(weeks=3)


def season(today: date) -> tuple[date, date]:
    """The season that holds today, or the next one: Advent Sunday to 6 January."""
    if today.month == 1 and today.day <= 6:
        return advent_sunday(today.year - 1), date(today.year, 1, 6)
    start = advent_sunday(today.year)
    return start, date(today.year + 1, 1, 6)


def in_season(today: date) -> bool:
    start, end = season(today)
    return start <= today <= end


def festive(entity_id: str, name: str) -> bool:
    return entity_id.split(".")[0] in DOMAINS and bool(FESTIVE.search(f"{entity_id.replace('_', ' ')} {name}"))


def parse_hhmm(text: str) -> time:
    h, m = (int(x) for x in text.split(":"))
    return time(h, m)


class HolidayLights:
    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self._store: Store[dict[str, Any]] = Store(hass, STORAGE_VERSION, STORAGE_KEY)
        self.data: dict[str, Any] = {"enabled": True, "lights": None, "off_at": DEFAULT_OFF, "done": ""}
        self._unsubs: list[Callable[[], None]] = []
        self._listeners: set[Callable[[dict[str, Any]], None]] = set()

    async def async_load(self) -> None:
        self.data.update(await self._store.async_load() or {})
        self._arm()
        self.hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, self._stop)
        # Home Assistant started in the evening, in the season: the lights come on, once.
        self.hass.async_create_task(self._evening(starting=True))

    @callback
    def _stop(self, _event: Event | None = None) -> None:
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()

    def _arm(self) -> None:
        self._stop()
        off = parse_hhmm(self.data.get("off_at") or DEFAULT_OFF)
        # Callbacks on the event loop (a plain lambda would run in a worker thread).
        @callback
        def evening() -> None:
            self.hass.async_create_task(self._evening())

        @callback
        def bedtime(_now: datetime | None = None) -> None:
            self.hass.async_create_task(self._bedtime())

        self._unsubs.append(async_track_sunset(self.hass, evening))
        self._unsubs.append(async_track_time_change(self.hass, bedtime, hour=off.hour, minute=off.minute, second=0))
        # Bedtime after midnight (1:00): the evening ends the next day, so sunrise ends it at the latest.
        self._unsubs.append(async_track_sunrise(self.hass, bedtime))

    def _changed(self) -> None:
        self._store.async_delay_save(lambda: self.data, 1)
        info = self.info()
        for listener in list(self._listeners):
            listener(info)

    @callback
    def async_listen(self, cb: Callable[[dict[str, Any]], None]) -> Callable[[], None]:
        self._listeners.add(cb)
        return lambda: self._listeners.discard(cb)

    def found(self) -> list[str]:
        """The festive lights found by name, best first (lights before plugs)."""
        out = [
            s.entity_id
            for s in self.hass.states.async_all(DOMAINS)
            if festive(s.entity_id, str(s.attributes.get("friendly_name", "")))
        ]
        return sorted(out, key=lambda x: (not x.startswith("light."), x))[:MAX_LIGHTS]

    def lights(self) -> list[str]:
        picked = self.data.get("lights")
        return [x for x in picked if self.hass.states.get(x)] if picked is not None else self.found()

    def _evening_window(self, now: datetime) -> tuple[datetime | None, datetime]:
        """Today's sunset and bedtime (local time). Bedtime before 6 AM belongs to the next morning."""
        local = dt_util.as_local(now)
        sunset = get_astral_event_date(self.hass, SUN_EVENT_SUNSET, local.date())
        off = parse_hhmm(self.data.get("off_at") or DEFAULT_OFF)
        bed = local.replace(hour=off.hour, minute=off.minute, second=0, microsecond=0)
        if off.hour < 6:
            bed += timedelta(days=1)
        return (dt_util.as_local(sunset) if sunset else None), bed

    async def _evening(self, starting: bool = False) -> None:
        now = dt_util.now()
        today = now.date()
        if not self.data.get("enabled", True) or not in_season(today) or self.data.get("done") == today.isoformat():
            return
        sunset, bed = self._evening_window(now)
        if starting and (sunset is None or not sunset <= now < bed):
            return
        if now >= bed:
            return
        self.data["done"] = today.isoformat()
        await self._switch(True)
        self._changed()

    async def _bedtime(self) -> None:
        if not self.data.get("enabled", True) or not in_season((dt_util.now() - timedelta(hours=6)).date()):
            return
        await self._switch(False)
        self._changed()

    async def _switch(self, on: bool) -> None:
        for entity_id in self.lights():
            state = self.hass.states.get(entity_id)
            if state is None or state.state == ("on" if on else "off"):
                continue
            try:
                await self.hass.services.async_call(entity_id.split(".")[0], "turn_on" if on else "turn_off", {"entity_id": entity_id}, blocking=True)
            except Exception:  # noqa: BLE001 - one light that cannot be reached must not stop the others
                _LOGGER.warning("Holiday lights: could not turn %s %s", "on" if on else "off", entity_id, exc_info=True)

    async def set(self, change: dict[str, Any]) -> None:
        for key in ("enabled", "lights", "off_at"):
            if key in change:
                self.data[key] = change[key]
        if "off_at" in change:
            self._arm()
        self._changed()

    async def now(self, on: bool) -> None:
        """The tile's tap: all of them on or off now. The evening plan stays as it is."""
        await self._switch(on)
        self._changed()

    def info(self) -> dict[str, Any]:
        today = dt_util.now().date()
        start, end = season(today)
        return {
            "enabled": bool(self.data.get("enabled", True)),
            "lights": self.lights(),
            "picked": self.data.get("lights") is not None,
            "found": self.found(),
            "off_at": self.data.get("off_at") or DEFAULT_OFF,
            "start": start.isoformat(),
            "end": end.isoformat(),
            "in_season": start <= today <= end,
        }


async def async_setup(hass: HomeAssistant) -> None:
    store = HolidayLights(hass)
    await store.async_load()
    hass.data[HOLIDAY_LIGHTS] = store
    for command in (ws_subscribe, ws_set, ws_now):
        websocket_api.async_register_command(hass, command)

    async def lights_now(call: ServiceCall) -> None:
        await store.now(call.data["on"])

    hass.services.async_register(DOMAIN, "holiday_lights", lights_now, schema=vol.Schema({vol.Required("on"): cv.boolean}))


HHMM = vol.Match(r"^([01]?\d|2[0-3]):[0-5]\d$")


@websocket_api.websocket_command({vol.Required("type"): "hadash/holiday_lights/subscribe"})
@callback
def ws_subscribe(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    store: HolidayLights = hass.data[HOLIDAY_LIGHTS]

    @callback
    def forward(info: dict[str, Any]) -> None:
        connection.send_message(websocket_api.event_message(msg["id"], info))

    connection.subscriptions[msg["id"]] = store.async_listen(forward)
    connection.send_result(msg["id"])
    forward(store.info())


@websocket_api.websocket_command(
    {
        vol.Required("type"): "hadash/holiday_lights/set",
        vol.Optional("enabled"): bool,
        vol.Optional("lights"): vol.Any(None, vol.All([vol.All(cv.entity_id, vol.Match(r"^(light|switch)\."))], vol.Length(max=MAX_LIGHTS))),
        vol.Optional("off_at"): HHMM,
    }
)
@websocket_api.async_response
async def ws_set(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    store: HolidayLights = hass.data[HOLIDAY_LIGHTS]
    await store.set({k: v for k, v in msg.items() if k in ("enabled", "lights", "off_at")})
    connection.send_result(msg["id"], store.info())


@websocket_api.websocket_command({vol.Required("type"): "hadash/holiday_lights/now", vol.Required("on"): bool})
@websocket_api.async_response
async def ws_now(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    store: HolidayLights = hass.data[HOLIDAY_LIGHTS]
    await store.now(msg["on"])
    connection.send_result(msg["id"], store.info())
