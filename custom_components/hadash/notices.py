"""Notices, the home that talks first (Pro): one calm line, once, on the screen nearest the person.

Home Assistant watches the house all day, so every screen (Fire, Android, iPad) gets the same notices and the same
learning. Each minute it looks for things worth one sentence:

1. door: a lock is still unlocked at night (from 10 PM), for 15 minutes or more.
2. garage: a garage door or gate has been open for a while (30 minutes at first; see "learning").
3. rain: rain starts within 3 hours while windows, awnings or the garage are open.
4. package: a camera's package sensor (Eufy, Ring, Nest, UniFi, Doorstep watch) says one is waiting.
5. done: the washer, dryer or dishwasher finished.
6. chirp: a wall tablet heard a smoke alarm chirp, as it does when its battery is low (safety.py). Once a day.
7. power: cheaper power starts within the hour (power_clock.py), and the dishwasher, washer or dryer waits.
   Once a day.
8. battery: a sensor's battery is low (15% or less). Once a week at most.
9. wifi: a wall tablet's Wi-Fi signal was weak all day (satellite.py weak_all_day). Cameras and videos stall
   there first, so the line says why. Once a week at most.
10. note: a note from the family's own automations (the hadash.add_notification action). It can go by itself
    when its reason ends ("until the car is unplugged").
11. away (Pro): while you were out, the doorbell rang, a package came or an outside door opened (waiting.py).
12. weather (Pro): a big change: a storm, strong wind, the first snow, frost tonight, or a much colder, warmer or very
    hot tomorrow. Once a day each.
13. update: updates are waiting, by their plain names. Once a week at most.
14. reminder: a reminder that came and nobody marked done for 30 minutes, and a to-do item with a due time that
    passed (Home Assistant's to-do lists, in the last day).
15. brain: a thought of Studio Sense (brain.py), so the screen nearest the person says it, wherever its own tile is.

Waiting for you (waiting.py): a notice that nobody walked up to is not lost. It waits in this list, every screen
shows a soft waiting light, and "what are my notifications?" reads the list from any screen or Assist device.

Nothing is sent to phones and no screen talks by itself. When someone walks up to a screen, that screen asks here
for the most useful notice (claim). When two screens see the person at the same moment, the one that sees them best
(a touch or a face before a motion sensor) wins: claims wait 0.6 seconds and the best one shows it. A notice is
said once: the same garage opening is never told twice.

Learning ("it knows your normal"): 30 minutes after a notice, Home Assistant looks at the thing again. Somebody did
something (the garage closed, the package was taken), or someone touched the line: it was useful. Nothing changed:
it was ignored. For the garage and the night lock, each ignore doubles the wait (30 minutes, then 1 hour, 2 hours,
at most 4), and a quick answer brings it back down. For the others, three ignores in a row rest that notice for
7 days. The Studio shows what was learned and can forget it.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
import logging
import re
import time
from typing import Any

import voluptuous as vol

from homeassistant.components import websocket_api
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import Event, HomeAssistant, ServiceCall, State, callback
from homeassistant.helpers import area_registry as ar, config_validation as cv, device_registry as dr, entity_registry as er
from homeassistant.helpers.event import async_call_later, async_track_time_interval
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import DOMAIN, PRO, SATELLITES, STORAGE_VERSION
from .waiting import Away, Ring, updates_note, weather_notes

_LOGGER = logging.getLogger(__name__)

NOTICES = "hadash_notices"
STORAGE_KEY = "hadash.notices"
KINDS = ("door", "garage", "brain", "rain", "package", "done", "chirp", "power", "note", "reminder", "away", "weather", "battery", "wifi", "update")
# The order when several fit: safety first, then what needs hands soon, then the rest.
RANK = {k: i for i, k in enumerate(KINDS)}
CONTEST_S = 0.6
JUDGE_S = 30 * 60
QUICK_S = 10 * 60
REST_S = 7 * 86400
SAID_KEEP_S = 3 * 86400
# Learned waits (minutes): where they start and how far they may grow.
WAIT = {"garage": (30, 240), "door": (15, 120)}
NIGHT_FROM, NIGHT_TO = 22, 6
RAIN_AHEAD_S = 3 * 3600
LOW_BATTERY = 15
START_GRACE_S = 5 * 60
FORECAST_EVERY_S = 15 * 60
DAILY_EVERY_S = 60 * 60
# A note of your own waits a day at most, unless it says otherwise.
NOTE_KEEP_MIN = 24 * 60
MAX_NOTES = 20
MISSED_S = 30 * 60
TODO_EVERY_S = 10 * 60

PACKAGE = re.compile(r"package_(delivered|stranded|watch|waiting|detected)|parcel|paket|colis|paquete", re.I)
APPLIANCE = re.compile(r"washer|washing|dryer|dishwasher|laundry|lave|seche|sèche|wasch|trockner|spül|spuel|geschirr|lavadora|secadora|lavavajillas", re.I)
RUNNING = re.compile(r"^(on|run|running|wash|washing|rinse|rinsing|spin|spinning|dry|drying|active|in_use|in use|program|cycle|heating|main_wash)", re.I)
FINISHED = re.compile(r"^(off|idle|stop|stopped|standby|complete|completed|finished|finish|end|done|ready|cycle_finished|cycle finished)$", re.I)
WET = re.compile(r"rain|pour|storm|lightning|hail", re.I)
BATTERY_WORDS = re.compile(r"\s*(battery level|battery|batterie|batería|bateria|pile)\s*", re.I)
PACKAGE_WORDS = re.compile(r"\s*(package|parcel|paket|colis|paquete)\s*(delivered|stranded|watch|waiting|detected)?\s*", re.I)
WIFI_WORDS = re.compile(r"\s*(wi-?fi|wlan)\s*", re.I)
SKIP_ID = re.compile(r"tablet|phone|iphone|ipad|fire_hd|watch|pixel|galaxy|macbook", re.I)


def _since(s: State) -> float:
    return s.last_changed.timestamp()


class Notices:
    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self._store: Store[dict[str, Any]] = Store(hass, STORAGE_VERSION, STORAGE_KEY)
        # "kind:entity" -> learned wait in minutes; ignores in a row; rest until (0 = off by "stop these").
        self.waits: dict[str, int] = {}
        self.ignored: dict[str, int] = {}
        self.rest: dict[str, float] = {}
        # Notice key -> when it was said (so it is said once).
        self.said: dict[str, float] = {}
        self.pending: list[dict[str, Any]] = []
        self.forecast: list[dict[str, Any]] = []
        self.daily: list[dict[str, Any]] = []
        self.units: dict[str, Any] = {}
        self.weather_now: tuple[Any, Any] = (None, None)
        self._forecast_at = 0.0
        self._daily_at = 0.0
        self._todo_at = 0.0
        # To-do items whose due time passed: (key, text, due).
        self.todos: list[tuple[str, str, str]] = []
        # Notes from the family's own automations (hadash.add_notification): id -> note.
        self.notes: dict[str, dict[str, Any]] = {}
        # The HA Voice speaker's ring glows while notes wait (Studio, off by default).
        self.ring_on = False
        self.away = Away(hass)
        self.ring = Ring(hass)
        self._last: dict[str, str] = {}
        self._finished: dict[str, float] = {}
        # Chirps a tablet heard: screen -> (when, the room's name).
        self._chirps: dict[str, tuple[float, str]] = {}
        self._contests: dict[str, list[tuple[float, asyncio.Future[bool]]]] = {}
        self._shown: dict[str, dict[str, Any]] = {}
        self._listeners: list[Any] = []
        self._unsubs: list[Any] = []
        self._timers: dict[str, Any] = {}
        self._started = time.time()

    async def async_load(self) -> None:
        data = await self._store.async_load() or {}
        self.waits = {k: int(v) for k, v in data.get("waits", {}).items()}
        self.ignored = {k: int(v) for k, v in data.get("ignored", {}).items()}
        self.rest = {k: float(v) for k, v in data.get("rest", {}).items()}
        now = time.time()
        self.said = {k: float(v) for k, v in data.get("said", {}).items() if now - float(v) < SAID_KEEP_S}
        self.notes = {k: v for k, v in data.get("notes", {}).items() if isinstance(v, dict)}
        self.ring_on = bool(data.get("ring", False))

    def _save(self) -> None:
        self._store.async_delay_save(
            lambda: {"waits": self.waits, "ignored": self.ignored, "rest": self.rest, "said": self.said, "notes": self.notes, "ring": self.ring_on}, 2
        )

    def state(self) -> dict[str, Any]:
        return {"notices": self.pending, "learned": self.learned(), "ring": self.ring_on, "rings": len(self.ring.rings())}

    def _pro(self) -> bool:
        """Pro or the trial. pro_now(), not state(): state() writes the license store each time."""
        pro = self.hass.data.get(PRO)
        return pro is not None and pro.pro_now()

    def _tell(self) -> None:
        for listener in list(self._listeners):
            listener(self.state())

    def learned(self) -> list[dict[str, Any]]:
        """What the Studio shows: longer waits and rests, by name."""
        now = time.time()
        out: list[dict[str, Any]] = []
        for key in sorted(set(self.waits) | {k for k, until in self.rest.items() if until == 0 or until > now}):
            kind, _, entity_id = key.partition(":")
            item: dict[str, Any] = {"key": key, "kind": kind, "name": self._name(entity_id) if entity_id else ""}
            if key in self.waits and self.waits[key] != WAIT.get(kind, (0, 0))[0]:
                item["wait"] = self.waits[key]
            if key in self.rest:
                item["rest"] = self.rest[key]
            if len(item) > 3:
                out.append(item)
        return out

    def forget(self, key: str | None) -> None:
        """The Studio's "Forget": one learned thing, or all of them."""
        for d in (self.waits, self.ignored, self.rest):
            if key is None:
                d.clear()
            else:
                d.pop(key, None)
        self._save()
        self.check()

    def stop(self, kind: str, entity_id: str | None) -> None:
        """"Not these" on a screen: this kind (for this thing) is not told again until the Studio forgets it."""
        self.rest[f"{kind}:{entity_id or ''}"] = 0
        self._save()
        self.check()

    def _resting(self, kind: str, entity_id: str) -> bool:
        now = time.time()
        for key in (f"{kind}:{entity_id}", f"{kind}:"):
            until = self.rest.get(key)
            if until is not None and (until == 0 or until > now):
                return True
        return False

    def _wait(self, kind: str, entity_id: str) -> int:
        return self.waits.get(f"{kind}:{entity_id}", WAIT[kind][0])

    # Names, the way people say them.

    def _name(self, entity_id: str) -> str:
        s = self.hass.states.get(entity_id)
        reg = er.async_get(self.hass)
        entry = reg.async_get(entity_id)
        name = None
        if s is not None:
            name = s.attributes.get("friendly_name")
        if not name and entry is not None:
            name = entry.name or entry.original_name
        return str(name or entity_id.split(".", 1)[-1].replace("_", " "))

    def _area(self, entity_id: str) -> str | None:
        entry = er.async_get(self.hass).async_get(entity_id)
        area_id = entry.area_id if entry else None
        if not area_id and entry and entry.device_id:
            device = dr.async_get(self.hass).async_get(entry.device_id)
            area_id = device.area_id if device else None
        area = ar.async_get(self.hass).async_get_area(area_id) if area_id else None
        return area.name if area else None

    def _device_name(self, entity_id: str, strip: re.Pattern[str]) -> str:
        """A battery or a package sensor by its device's name: "Back door", not "Back door battery level"."""
        entry = er.async_get(self.hass).async_get(entity_id)
        if entry and entry.device_id:
            device = dr.async_get(self.hass).async_get(entry.device_id)
            if device and (device.name_by_user or device.name):
                return str(device.name_by_user or device.name)
        name = strip.sub(" ", self._name(entity_id)).strip() or self._name(entity_id)
        return name[:1].upper() + name[1:]

    def _battery_shown(self, camera: str) -> bool:
        """An enabled battery sensor of the same device is already in the list: no second line for it."""
        reg = er.async_get(self.hass)
        entry = reg.async_get(camera)
        if entry is None or entry.device_id is None:
            return False
        for e in er.async_entries_for_device(reg, entry.device_id):
            s = self.hass.states.get(e.entity_id)
            if e.domain == "sensor" and s is not None and s.attributes.get("device_class") == "battery":
                return True
        return False

    def _thing(self, s: State) -> dict[str, str]:
        return {"id": s.entity_id, "name": self._name(s.entity_id)}

    # Watching.

    def start(self) -> None:
        @callback
        def tick(_now: Any) -> None:
            self.hass.async_create_task(self.refresh())

        self._unsubs.append(async_track_time_interval(self.hass, tick, timedelta(minutes=1)))

        @callback
        def appliance(event: Event) -> None:
            new: State | None = event.data.get("new_state")
            if new is not None:
                self._watch_appliance(new)

        @callback
        def appliances_only(data: Any) -> bool:
            return bool(APPLIANCE.search(str(data["entity_id"])))

        self._unsubs.append(self.hass.bus.async_listen("state_changed", appliance, event_filter=appliances_only))
        self.away.start()
        self._unsubs.append(self.away.stop)

        @callback
        def on_stop(_event: Event) -> None:
            self.shutdown()

        self.hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, on_stop)
        self.hass.async_create_task(self.refresh())

    def shutdown(self) -> None:
        for u in self._unsubs:
            u()
        self._unsubs = []
        for cancel in self._timers.values():
            cancel()
        self._timers = {}

    def _later(self, name: str, delay: float, job: Any) -> None:
        """Run [job] on Home Assistant's loop after [delay] seconds (a plain lambda would run on a worker thread)."""

        @callback
        def run(_now: datetime) -> None:
            self._timers.pop(name, None)
            job()

        old = self._timers.pop(name, None)
        if old is not None:
            old()
        self._timers[name] = async_call_later(self.hass, delay, run)

    @callback
    def _watch_appliance(self, s: State) -> None:
        """The washer finished: it was running, and now it is off, idle or "complete"."""
        was = self._last.get(s.entity_id)
        self._last[s.entity_id] = s.state
        if s.entity_id.split(".")[0] not in ("sensor", "binary_sensor", "select"):
            return
        if was is not None and RUNNING.match(was) and FINISHED.match(s.state):
            self._finished[s.entity_id] = time.time()
        elif RUNNING.match(s.state):
            self._finished.pop(s.entity_id, None)

    async def refresh(self) -> None:
        now = time.time()
        if now - self._forecast_at > FORECAST_EVERY_S:
            self._forecast_at = now
            try:
                from .assistant import weather_forecast

                got = await weather_forecast(self.hass, None, "hourly")
                self.forecast = got.get("forecast", [])
                self.units = got.get("units") or {}
                now_w = got.get("now") or {}
                self.weather_now = (now_w.get("condition"), now_w.get("temperature"))
            except Exception:  # noqa: BLE001 - no weather: no rain notice
                self.forecast = []
        if now - self._daily_at > DAILY_EVERY_S and self._pro():
            self._daily_at = now
            try:
                from .assistant import weather_forecast

                self.daily = (await weather_forecast(self.hass, None, "daily")).get("forecast", [])
            except Exception:  # noqa: BLE001 - no daily forecast: no "colder tomorrow"
                self.daily = []
        if now - self._todo_at > TODO_EVERY_S:
            self._todo_at = now
            await self._read_todos()
        self.away.check()
        self.check()

    async def _read_todos(self) -> None:
        """To-do items with a due time that passed in the last day and are not done."""
        found: list[tuple[str, str, str]] = []
        now = dt_util.utcnow()
        for s in self.hass.states.async_all("todo"):
            try:
                got = await self.hass.services.async_call("todo", "get_items", {"entity_id": s.entity_id, "status": "needs_action"}, blocking=True, return_response=True)
            except Exception:  # noqa: BLE001 - a list that cannot be read is left out
                continue
            for item in ((got or {}).get(s.entity_id) or {}).get("items") or []:
                due = item.get("due")
                # Only items with a time: a date alone is a day's plan, not a moment that was missed.
                when = dt_util.parse_datetime(str(due)) if due and "T" in str(due) else None
                if when is None:
                    continue
                when = dt_util.as_utc(when if when.tzinfo else when.replace(tzinfo=dt_util.get_default_time_zone()))
                if timedelta(minutes=15) <= now - when <= timedelta(days=1):
                    found.append((f"todo:{s.entity_id}:{item.get('uid') or item.get('summary')}:{when.isoformat()}", str(item.get("summary") or ""), when.isoformat()))
        self.todos = found

    @callback
    def check(self) -> None:
        now = dt_util.now()
        found = self.find(now)
        if found != self.pending:
            self._seen_done(found)
            self.pending = found
            self._tell()
        self._glow(now)

    @callback
    def _glow(self, now: datetime) -> None:
        """The speaker ring glows while something waits; dimmer at night."""
        want = self.ring_on and bool(self.pending) and self._pro()
        if want or self.ring.lit:
            self.ring.update(want, now.hour >= NIGHT_FROM or now.hour < 7)

    def find(self, now: datetime) -> list[dict[str, Any]]:
        """Every notice that fits now, the most useful first. A notice already said is left out."""
        t = now.timestamp()
        # Right after Home Assistant starts, states come back from "unknown": nothing is told yet.
        if t - self._started < START_GRACE_S:
            return []
        out: list[dict[str, Any]] = []
        states = self.hass.states
        night = now.hour >= NIGHT_FROM or now.hour < NIGHT_TO

        def add(kind: str, key: str, things: list[dict[str, str]], **extra: Any) -> None:
            if key in self.said:
                return
            out.append({"key": key, "kind": kind, "things": things, **extra})

        # 1. A door unlocked at night.
        if night:
            for s in states.async_all("lock"):
                if s.state == "unlocked" and t - _since(s) >= self._wait("door", s.entity_id) * 60 and not self._resting("door", s.entity_id):
                    add("door", f"door:{s.entity_id}:{int(_since(s))}", [self._thing(s)], minutes=int((t - _since(s)) // 60))

        # 2. A garage open for a while.
        open_outside: list[State] = []
        for s in states.async_all("cover"):
            dc = s.attributes.get("device_class")
            if s.state not in ("open", "opening"):
                continue
            if dc in ("garage", "gate"):
                open_outside.append(s)
                if t - _since(s) >= self._wait("garage", s.entity_id) * 60 and not self._resting("garage", s.entity_id):
                    add("garage", f"garage:{s.entity_id}:{int(_since(s))}", [self._thing(s)], minutes=int((t - _since(s)) // 60))
            elif dc in ("awning", "window") or re.search(r"umbrella|parasol|sonnenschirm|sombrilla|skylight", s.entity_id):
                open_outside.append(s)
        windows = [s for s in states.async_all("binary_sensor") if s.attributes.get("device_class") == "window" and s.state == "on"]

        # 3. Rain coming while things are open outside. Not when it already rains.
        weather = next(iter(states.async_all("weather")), None)
        if self.forecast and (windows or open_outside) and not (weather and WET.search(weather.state)):
            at = None
            for f in self.forecast:
                try:
                    when = dt_util.parse_datetime(str(f.get("datetime")))
                except (TypeError, ValueError):
                    continue
                if when is None or when.timestamp() < t - 1800 or when.timestamp() > t + RAIN_AHEAD_S:
                    continue
                if (f.get("precipitation_probability") or 0) >= 60 or WET.search(str(f.get("condition", ""))):
                    at = when
                    break
            # 45 minutes or less: Home moments' Weather change and Soon take over, with a plan.
            if at is not None and at.timestamp() - t > 45 * 60:
                things = [self._thing(s) for s in windows + open_outside if not self._resting("rain", s.entity_id)]
                if things:
                    add("rain", f"rain:{at.date()}:{at.hour}", things, at=at.isoformat())

        # 4. A package waiting.
        for s in states.async_all("binary_sensor"):
            if s.state == "on" and PACKAGE.search(s.entity_id) and t - _since(s) >= 180 and not self._resting("package", s.entity_id):
                place = self._area(s.entity_id) or self._device_name(s.entity_id, PACKAGE_WORDS)
                add("package", f"package:{s.entity_id}:{int(_since(s))}", [{"id": s.entity_id, "name": place}])

        # 5. The washer finished (from 2 minutes to 3 hours ago; at night it waits for the morning).
        for entity_id, at in list(self._finished.items()):
            if t - at > 3 * 3600:
                self._finished.pop(entity_id, None)
            elif t - at >= 120 and not night and not self._resting("done", entity_id):
                add("done", f"done:{entity_id}:{int(at)}", [{"id": entity_id, "name": self._device_name(entity_id, re.compile(r"\s*(status|state|operation|machine state|run state|cycle)\s*", re.I))}], minutes=int((t - at) // 60))

        # 6. A smoke alarm chirps (heard in the last day), in the day, once a day.
        for screen, (at, where) in list(self._chirps.items()):
            if t - at > 86400:
                self._chirps.pop(screen, None)
            elif 9 <= now.hour < 21 and not self._resting("chirp", f"heard:{screen}"):
                add("chirp", f"chirp:{screen}:{now.date()}", [{"id": f"heard:{screen}", "name": where}])

        # 7. Cheaper power soon, and a big machine that could wait for it. Once a day.
        from .power_clock import POWER_CLOCK

        clock = self.hass.data.get(POWER_CLOCK)
        if clock is not None:
            c = clock.state(now)
            at = dt_util.parse_datetime(c["next_low"]) if c.get("next_low") and c.get("now") != "low" else None
            if at is not None and 10 * 60 <= at.timestamp() - t <= 60 * 60:
                machine = self._waiting_machine()
                if machine and not self._resting("power", machine.entity_id):
                    kind = "dishwasher" if re.search(r"dish|geschirr|spül|spuel|vaisselle|lavavajillas", machine.entity_id, re.I) else "dryer" if re.search(r"dryer|trockner|seche|sèche|secadora", machine.entity_id, re.I) else "washer"
                    name = self._device_name(machine.entity_id, re.compile(r"\s*(status|state|operation|machine state|run state|cycle|power|switch)\s*", re.I))
                    add("power", f"power:{now.date()}", [{"id": machine.entity_id, "name": name}], at=at.isoformat(), machine=kind)

        # 8. Low batteries, in the day, once a week.
        if 9 <= now.hour < 21:
            low: list[tuple[float, dict[str, str]]] = []
            for s in states.async_all("sensor"):
                if s.attributes.get("device_class") != "battery" or SKIP_ID.search(s.entity_id) or self._resting("battery", s.entity_id):
                    continue
                try:
                    level = float(s.state)
                except ValueError:
                    continue
                if 0 <= level <= LOW_BATTERY:
                    low.append((level, {"id": s.entity_id, "name": self._device_name(s.entity_id, BATTERY_WORDS)}))
            # Eufy cameras: their battery sensor is turned off by default, so the level comes from the Eufy debug
            # sensor. A doorbell on weak doorbell wiring can run down without anyone seeing it (29 Nov 2026).
            from .eufy_live import battery_level, eufy_cameras, has_battery

            counted = {x[1]["id"] for x in low}
            for camera in eufy_cameras(self.hass):
                if camera in counted or self._resting("battery", camera) or not has_battery(self.hass, camera):
                    continue
                level = battery_level(self.hass, camera)
                if level is not None and 0 <= level <= LOW_BATTERY and not self._battery_shown(camera):
                    # "charge": a camera battery is charged, not replaced; the line says so.
                    low.append((level, {"id": camera, "name": self._device_name(camera, BATTERY_WORDS), "charge": True, "level": round(level)}))
            for s in states.async_all("binary_sensor"):
                if s.attributes.get("device_class") == "battery" and s.state == "on" and not SKIP_ID.search(s.entity_id) and not self._resting("battery", s.entity_id):
                    low.append((0, {"id": s.entity_id, "name": self._device_name(s.entity_id, BATTERY_WORDS)}))
            if low:
                low.sort(key=lambda x: x[0])
                week = now.isocalendar()
                add("battery", f"battery:{week[0]}-{week[1]}", [x[1] for x in low])

        # 9. A wall tablet with weak Wi-Fi all day, in the day, once a week.
        if 9 <= now.hour < 21:
            satellites = self.hass.data.get(SATELLITES)
            registry = er.async_get(self.hass)
            weak: list[dict[str, str]] = []
            for tablet in list(satellites.tablets.values()) if satellites else []:
                sensor = registry.async_get_entity_id("sensor", DOMAIN, f"{tablet.id}-wifi")
                if sensor and tablet.connected and tablet.weak_all_day() and not self._resting("wifi", sensor):
                    weak.append({"id": sensor, "name": tablet.name or self._device_name(sensor, WIFI_WORDS)})
            if weak:
                week = now.isocalendar()
                add("wifi", f"wifi:{week[0]}-{week[1]}", weak)

        # 10. Notes of your own. One whose reason ended goes by itself.
        for nid, note in list(self.notes.items()):
            if self._note_done(note, t):
                self.notes.pop(nid, None)
                self._save()
                continue
            add("note", note["key"], [], text=note["text"], **({"title": note["title"]} if note.get("title") else {}))

        # 14. Reminders nobody marked done, and to-do items whose time passed.
        from .reminders import REMINDERS

        store = self.hass.data.get(REMINDERS)
        for r in list(store.items) if store is not None else []:
            due = dt_util.parse_datetime(str(r.get("due") or "")) if r.get("due") else None
            if r.get("kind") != "note" and due is not None and t - due.timestamp() >= MISSED_S and r.get("text"):
                add("reminder", f"reminder:{r['id']}:{r['due']}", [], text=str(r["text"]))
        for key, text, due in self.todos:
            if text:
                add("reminder", key, [], text=text, at=due, todo=True)

        # 11. While you were out (Pro).
        if self.away.note is not None and self._pro():
            n = {k: v for k, v in self.away.note.items() if not k.startswith("_")}
            add("away", n.pop("key"), n.pop("things"), **{k: v for k, v in n.items() if k != "kind"})

        # 12. Big weather changes (Pro), in the day.
        if 7 <= now.hour < 21 and (self.forecast or self.daily) and self._pro():
            for x in weather_notes(now, self.forecast, self.daily, self.units, *self.weather_now):
                if not self._resting("weather", x["type"]):
                    add("weather", f"weather:{x['type']}:{now.date()}", [], **x)

        # 13. Updates waiting, in the day, once a week.
        if 9 <= now.hour < 21 and not self._resting("update", ""):
            u = updates_note(self.hass, now)
            if u is not None:
                add("update", u["key"], u["things"])

        # 15. Studio Sense's own thoughts. It knows more about a door than line 1 or 2, so its line is the one that stays.
        from .brain import BRAIN

        brain = self.hass.data.get(BRAIN)
        if brain is not None and brain.on:
            own = [th for th in brain.thoughts if th["kind"] not in ("notice", "habit")]
            told = {x["id"] for th in own for x in th["things"]}
            out = [n for n in out if n["kind"] not in ("door", "garage") or not any(x["id"] in told for x in n["things"])]
            for th in own:
                add("brain", th["key"], th["things"], thought=th)

        out.sort(key=lambda n: RANK[n["kind"]])
        return out

    def _note_done(self, note: dict[str, Any], t: float) -> bool:
        if note.get("until") and t > float(note["until"]):
            return True
        entity = note.get("until_entity")
        cur = self.hass.states.get(entity) if entity else None
        if cur is None:
            return False
        if note.get("until_state") is not None:
            return cur.state == note["until_state"]
        return note.get("from_state") is not None and cur.state != note["from_state"]

    def _seen_done(self, found: list[dict[str, Any]]) -> None:
        """A machine that just finished: Sounds you can see (sounds_seen.py) shows it on every screen, when it is on."""
        from .sounds_seen import SEEN

        seen = self.hass.data.get(SEEN)
        if seen is None or not seen.settings.get("on"):
            return
        before = {n["key"] for n in self.pending}
        for n in found:
            # Only one that finished in the last minutes: after a restart an old one comes back, and that is no news.
            if n["kind"] == "done" and n["key"] not in before and int(n.get("minutes") or 0) < 10:
                name = n["things"][0]["name"] if n.get("things") else ""
                self.hass.async_create_task(seen.sound("done", n["key"], name=name))

    # Notes of your own (hadash.add_notification).

    def add_note(self, data: dict[str, Any]) -> bool:
        """A note that waits on the list. False when its reason has already ended."""
        nid = str(data.get("id") or f"n{int(time.time() * 1000)}")
        entity, state = data.get("until_entity"), data.get("until_state")
        cur = self.hass.states.get(entity) if entity else None
        if cur is not None and state is not None and cur.state == str(state):
            self.clear_note([nid])
            return False
        now = time.time()
        self.notes.pop(nid, None)
        while len(self.notes) >= MAX_NOTES:
            self.notes.pop(next(iter(self.notes)))
        self.notes[nid] = {
            "key": f"note:{nid}:{int(now)}",
            "text": str(data["message"]),
            "title": str(data.get("title") or ""),
            "until_entity": entity,
            "until_state": None if state is None else str(state),
            "from_state": None if not entity or state is not None else getattr(cur, "state", None),
            "until": now + 60 * int(data.get("minutes") or NOTE_KEEP_MIN),
        }
        self._save()
        self.check()
        return True

    def clear_note(self, ids: list[str]) -> None:
        if any(self.notes.pop(i, None) is not None for i in list(ids)):
            self._save()
            self.check()

    def _waiting_machine(self) -> State | None:
        """The dishwasher first, then the washer, then the dryer, when it is there and not running."""
        found: list[tuple[int, State]] = []
        for s in self.hass.states.async_all():
            if s.domain not in ("sensor", "switch", "binary_sensor", "select") or not APPLIANCE.search(s.entity_id):
                continue
            if s.state in ("unavailable", "unknown") or (s.domain in ("switch", "binary_sensor") and s.state == "on"):
                continue
            # A machine that runs now does not wait. Its other sensors (power, energy, time left) say nothing here.
            if s.domain in ("sensor", "select") and (RUNNING.search(str(s.state)) or not FINISHED.search(str(s.state))):
                continue
            order = 0 if re.search(r"dish|geschirr|spül|spuel|lave.?vaisselle|lavavajillas", s.entity_id, re.I) else 1 if re.search(r"wash|wasch|lave.?linge|lavadora", s.entity_id, re.I) else 2
            found.append((order, s))
        return min(found, key=lambda x: (x[0], x[1].entity_id))[1] if found else None

    def chirp(self, screen: str, where: str) -> None:
        """A tablet heard a low battery chirp (safety.py)."""
        self._chirps[screen] = (time.time(), where)
        self.check()

    # Telling: the nearest screen, once.

    async def claim(self, key: str, score: float) -> bool:
        """A screen with someone at it asks to say [key]. The best one within 0.6 seconds gets it."""
        if key in self.said or not any(n["key"] == key for n in self.pending):
            return False
        fut: asyncio.Future[bool] = self.hass.loop.create_future()
        contest = self._contests.get(key)
        if contest is None:
            contest = self._contests[key] = []
            self._later(f"decide:{key}", CONTEST_S, lambda: self._decide(key))
        contest.append((score, fut))
        return await fut

    @callback
    def _decide(self, key: str) -> None:
        contest = self._contests.pop(key, [])
        if not contest:
            return
        best = max(range(len(contest)), key=lambda i: (contest[i][0], -i))
        for i, (_score, fut) in enumerate(contest):
            if not fut.done():
                fut.set_result(i == best)
        self._mark_said([key])

    def read(self, keys: list[str] | None = None) -> list[dict[str, Any]]:
        """Someone heard the list ("what are my notifications?", or a tap on it): these leave it. None: all."""
        found = [n for n in self.pending if keys is None or n["key"] in keys]
        self._mark_said([n["key"] for n in found])
        for n in found:
            self.heard(n["key"])
        return found

    @callback
    def _mark_said(self, keys: list[str]) -> None:
        if not keys:
            return
        now = time.time()
        for key in keys:
            notice = next((n for n in self.pending if n["key"] == key), None)
            self.said[key] = now
            self.pending = [n for n in self.pending if n["key"] != key]
            if notice is None:
                continue
            if notice["kind"] == "note":
                for nid, note in list(self.notes.items()):
                    if note["key"] == key:
                        self.notes.pop(nid, None)
                continue
            if notice["kind"] == "away":
                self.away.note = None
                continue
            if notice["kind"] in ("weather", "update", "brain"):
                continue
            self._judge_later(notice)
        self._save()
        self._tell()
        self._glow(dt_util.now())

    def _judge_later(self, notice: dict[str, Any]) -> None:
        """30 minutes later, was it useful? (see _judge)"""
        key = notice["key"]
        before = {x["id"]: self._snapshot(x["id"]) for x in notice["things"]}
        shown = time.time()
        notice["_heard"] = False
        self._shown[key] = notice
        self._later(f"judge:{key}", JUDGE_S, lambda: self._judge(notice, before, shown))

    def heard(self, key: str) -> None:
        """Someone touched the line: it was useful."""
        n = self._shown.get(key)
        if n is not None:
            n["_heard"] = True
            for x in n["things"]:
                self.ignored.pop(f"{n['kind']}:{x['id']}", None)
            self._save()

    def _snapshot(self, entity_id: str) -> tuple[str, float] | None:
        s = self.hass.states.get(entity_id)
        return (s.state, _since(s)) if s else None

    @callback
    def _judge(self, notice: dict[str, Any], before: dict[str, Any], shown: float) -> None:
        """30 minutes later: was it useful (something changed, or someone touched it), or ignored?"""
        self._shown.pop(notice["key"], None)
        kind = notice["kind"]
        for x in notice["things"]:
            key = f"{kind}:{x['id']}"
            now_s = self._snapshot(x["id"])
            acted = now_s is not None and before.get(x["id"]) is not None and now_s != before[x["id"]]
            s = self.hass.states.get(x["id"])
            if kind == "battery":
                # A battery level moves by itself: only a new battery (a jump up) is "acted".
                try:
                    if x["id"].startswith("camera."):
                        from .eufy_live import battery_level

                        level = battery_level(self.hass, x["id"])
                        acted = level is not None and level > LOW_BATTERY + 20
                    else:
                        acted = s is not None and float(s.state) > LOW_BATTERY + 20
                except ValueError:
                    acted = False
            quick = acted and s is not None and _since(s) - shown < QUICK_S
            if acted or notice.get("_heard"):
                self.ignored.pop(key, None)
                if kind in WAIT and quick and key in self.waits:
                    start, _top = WAIT[kind]
                    self.waits[key] = max(start, int(self.waits[key] * 0.75))
                    if self.waits[key] == start:
                        self.waits.pop(key)
                continue
            if kind in WAIT:
                start, top = WAIT[kind]
                self.waits[key] = min(top, self._wait(kind, x["id"]) * 2)
            else:
                self.ignored[key] = self.ignored.get(key, 0) + 1
                if self.ignored[key] >= 3:
                    self.rest[key] = time.time() + REST_S
                    self.ignored.pop(key, None)
        self._save()
        self._tell()


async def async_setup(hass: HomeAssistant) -> None:
    notices = Notices(hass)
    await notices.async_load()
    hass.data[NOTICES] = notices
    notices.start()
    for command in (ws_subscribe, ws_claim, ws_heard, ws_stop, ws_forget, ws_read, ws_ring):
        websocket_api.async_register_command(hass, command)

    async def add(call: ServiceCall) -> None:
        notices.add_note(dict(call.data))

    async def clear(call: ServiceCall) -> None:
        notices.clear_note(call.data["id"])

    hass.services.async_register(DOMAIN, "add_notification", add, schema=ADD_SCHEMA)
    hass.services.async_register(DOMAIN, "clear_notification", clear, schema=CLEAR_SCHEMA)


ADD_SCHEMA = vol.Schema(
    {
        vol.Required("message"): vol.All(cv.string, vol.Length(min=1, max=200)),
        vol.Optional("title"): vol.All(cv.string, vol.Length(max=40)),
        vol.Optional("id"): vol.All(cv.string, vol.Length(min=1, max=64)),
        vol.Optional("until_entity"): cv.entity_id,
        vol.Optional("until_state"): cv.string,
        vol.Optional("minutes"): vol.All(vol.Coerce(int), vol.Range(min=1, max=7 * 24 * 60)),
    }
)
CLEAR_SCHEMA = vol.Schema({vol.Required("id"): vol.All(cv.ensure_list, [cv.string])})


# Like Home moments, these work for non-admin logins: wall tablets often use a plain user.


@websocket_api.websocket_command({vol.Required("type"): "hadash/notices/subscribe"})
@callback
def ws_subscribe(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    notices: Notices = hass.data[NOTICES]

    @callback
    def forward(state: dict[str, Any]) -> None:
        connection.send_message(websocket_api.event_message(msg["id"], state))

    notices._listeners.append(forward)

    @callback
    def unsub() -> None:
        if forward in notices._listeners:
            notices._listeners.remove(forward)

    connection.subscriptions[msg["id"]] = unsub
    connection.send_result(msg["id"])
    forward(notices.state())


@websocket_api.websocket_command(
    {vol.Required("type"): "hadash/notices/claim", vol.Required("key"): vol.All(str, vol.Length(min=1, max=300)), vol.Optional("score", default=1): vol.Coerce(float)}
)
@websocket_api.async_response
async def ws_claim(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    connection.send_result(msg["id"], {"ok": await hass.data[NOTICES].claim(msg["key"], msg["score"])})


@websocket_api.websocket_command({vol.Required("type"): "hadash/notices/heard", vol.Required("key"): vol.All(str, vol.Length(min=1, max=300))})
@callback
def ws_heard(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    hass.data[NOTICES].heard(msg["key"])
    connection.send_result(msg["id"])


@websocket_api.websocket_command(
    {vol.Required("type"): "hadash/notices/stop", vol.Required("kind"): vol.In(KINDS), vol.Optional("entity_id"): vol.Any(None, str)}
)
@callback
def ws_stop(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    hass.data[NOTICES].stop(msg["kind"], msg.get("entity_id"))
    connection.send_result(msg["id"], hass.data[NOTICES].state())


@websocket_api.websocket_command({vol.Required("type"): "hadash/notices/forget", vol.Optional("key"): vol.Any(None, str)})
@callback
def ws_forget(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    hass.data[NOTICES].forget(msg.get("key"))
    connection.send_result(msg["id"], hass.data[NOTICES].state())


@websocket_api.websocket_command({vol.Required("type"): "hadash/notices/read", vol.Optional("keys"): vol.Any(None, [str])})
@callback
def ws_read(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """The list was heard or seen on a screen: these leave it (all of them without keys)."""
    hass.data[NOTICES].read(msg.get("keys"))
    connection.send_result(msg["id"], hass.data[NOTICES].state())


@websocket_api.websocket_command({vol.Required("type"): "hadash/notices/ring", vol.Required("on"): bool})
@callback
def ws_ring(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """The Studio: the speaker ring glows while notes wait, or not."""
    n: Notices = hass.data[NOTICES]
    n.ring_on = msg["on"]
    if not n.ring_on:
        n.ring.off()
    n._save()
    n.check()
    connection.send_result(msg["id"], n.state())
