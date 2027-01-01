"""Studio Sense: one mind for the whole house. It notices what is not normal, asks, and does what it was allowed to do.

Nobody writes a rule for it. Once a night it learns from Home Assistant's own three weeks of history what is normal
for each light, door, lock and reading of this home (brain_learn.py). Once a minute it compares the house with that,
and has a thought only when it can prove it:

1. range: a reading left its own normal ("The fridge is at 11°. In three weeks it was never above 6°.").
2. late: at this hour it is usually off, closed or locked already ("Usually locked by now, on 19 of 20 nights").
3. against: two things work against each other (the heating runs and a window is open).
4. empty: nobody is home, and lights are on that are usually off then.
5. long: on, open or unlocked for longer than ever is normal here.
6. notice: what the home already noticed for the walls (notices.py): a parcel, rain, a finished washer.
7. look: the home's own AI looked at everything together (brain_look.py; off until an administrator turns it on).
8. habit: something the family does by hand every day, which it offers to do (habits.py).
9. night: once, at about the time this home goes to bed, everything that is usually off, closed or locked by then.
   One yes takes care of all of it. When nothing is left, the house is ready for the night.
10. wish: what somebody asked it to watch, in a sentence (brain_wish.py).
11. slow: a little worse each day, such as a freezer that gets warmer (brain_slow.py).

It never guesses. No proof, no thought. Before it speaks it reads the home's own automations (brain_auto.py): what one
of them does soon, or does when the room is empty, needs no question. And it stays calm: a light in a room where somebody moves is left alone, one
thought leads and the others wait, and it starts at most eight new thoughts a day (safety does not count).

Permission is earned, never assumed. An administrator chooses in the Studio how far it may go: only tell, ask, or act
when allowed. For each thing it starts by asking. After three times "yes" in a row it asks once if it may do this by
itself from now on. Undo, or a hand that puts it back, takes that permission away again. "This is normal" teaches it.
On its own it only turns lights and fans off, and only where a sensor can tell that nobody is in the room. It can offer to lock a door, but a person says yes each time. It never
unlocks, and it never moves a garage door, a gate, a shade or a heater.

When nobody is home, no wall can ask. Then the administrators' phones get the question, once for each time out.

Free: its thoughts and its questions. Pro: it may act by itself, and the AI's look at everything.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta
import logging
import re
import time
from typing import Any

import voluptuous as vol

from homeassistant.components import websocket_api
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import Context, Event, HomeAssistant, State, callback
from homeassistant.helpers import area_registry as ar, device_registry as dr, entity_registry as er
from homeassistant.helpers.event import async_call_later, async_track_time_change, async_track_time_interval
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from . import brain_learn as learn, brain_slow as slow, brain_why as why, brain_wish as wish
from .brain_auto import Rules
from .const import DOMAIN, PRO, STORAGE_VERSION

_LOGGER = logging.getLogger(__name__)

BRAIN = "hadash_brain"
STORAGE_KEY = "hadash.brain"
DAYS = 21
NEED_DAYS = 7
LEARN_AT = (4, 35)
START_LEARN_S = 12 * 60
START_GRACE_S = 5 * 60
MAX_ENTITIES = 300
CAPS = ("tell", "ask", "act")
KINDS = ("range", "against", "wish", "night", "slow", "late", "empty", "long", "notice", "look", "habit")
RANK = {k: i for i, k in enumerate(KINDS)}
# These never wait for a quieter day.
SAFETY = ("range", "against")
# Bedtime: from this long before the usual hour until this long after it. What is normal is asked of the hour after.
BED_BEFORE, BED_AFTER, BED_LOOK = timedelta(minutes=45), timedelta(minutes=150), timedelta(minutes=75)
BED_SHARE = 0.8
# On or open for a shorter time than this: somebody is there.
NIGHT_S = {"light": 30 * 60, "fan": 30 * 60, "door": 20 * 60, "garage": 10 * 60, "lock": 15 * 60}
# A home that has its own "good night": a scene, a script or an automation.
GOOD_NIGHT = re.compile(r"^(good ?night|bonne nuit|gute nacht|buenas noches|welterusten|goede ?nacht)", re.I)
# An automation that takes care of it this soon.
AUTO_SOON = timedelta(minutes=45)
PER_DAY = 8
UNDO_S = 30 * 60
WATCH_FIX_S = 10 * 60
# Somebody moved in the room this recently: its lights are in use.
IN_USE_S = 10 * 60
AWAY_S = 15 * 60
YES_FOR_TRUST = 3
NO_TO_REST = 3
REST_S = 30 * 86400
LOG_MAX = 40
RANGE_HOLD_S = 20 * 60
# Airing a room for ten minutes in winter is a good habit, and no news.
AGAINST_S = 15 * 60
# So many rooms that leave their range the same way: that is the weather, or the heating.
HOUSE_ROOMS = 3
# "Late" looks only at these hours, and only at what has been so for a while.
NIGHT = {"light": (23, 5), "door": (22, 5), "lock": (22, 5)}
LATE_S = {"light": 30 * 60, "door": 20 * 60, "lock": 15 * 60}
# Not sooner than this, whatever the history says.
FLOOR_S = {"light": 45 * 60, "switch": 60 * 60, "fan": 2 * 3600, "door": 20 * 60, "garage": 20 * 60, "window": 2 * 3600, "lock": 15 * 60}

ACTIVE = {
    "light": frozenset({"on"}),
    "switch": frozenset({"on"}),
    "fan": frozenset({"on"}),
    "door": frozenset({"on"}),
    "window": frozenset({"on"}),
    "garage": frozenset({"on", "open", "opening"}),
    "lock": frozenset({"unlocked", "unlocking", "open", "opening"}),
}
DOOR = {"door": "door", "opening": "door", "window": "window", "garage_door": "garage"}
# A maker's code in a name: letters and digits in one word of four or more ("199cf2", "2C21").
CODE = re.compile(r"\b(?=[a-z]*\d)(?=\d*[a-z])[a-z0-9]{4,}\b", re.I)
UNKNOWN = ("unavailable", "unknown")
SKIP_ID = re.compile(r"tablet|phone|iphone|ipad|fire_hd|watch|pixel|galaxy|macbook|screen|kiosk|hadash|backlight|led_indicator|child_lock|do_not_disturb|status_light|status_led|indicator", re.I)
# A plug that feeds something that must stay on is never talked about.
SKIP_SWITCH = re.compile(r"camera|enabled|siren|permit|alarm|pump|fridge|freezer|server|router|modem|network|charger|medical|heater|boiler|sump|aquarium|away|snooze|detect", re.I)
# A phone's answer.
P_YES, P_NO = "HADASH_BRAIN_YES", "HADASH_BRAIN_NO"
TAG = "hadash_brain"
PHONE = {
    "en": ("Nobody is home", "{names} on. Turn off?", "Turn off", "Leave it", "and {n} more"),
    "fr": ("Il n'y a personne à la maison", "Encore allumé : {names}. Éteindre ?", "Éteindre", "Laisser", "et {n} autres"),
    "de": ("Niemand ist zu Hause", "Noch an: {names}. Ausschalten?", "Ausschalten", "So lassen", "und {n} weitere"),
    "es": ("No hay nadie en casa", "Sigue encendido: {names}. ¿Apagar?", "Apagar", "Dejar así", "y {n} más"),
    "nl": ("Er is niemand thuis", "Nog aan: {names}. Uitzetten?", "Uitzetten", "Zo laten", "en nog {n}"),
}


def in_hours(now: datetime, hours: tuple[int, int]) -> bool:
    return now.hour >= hours[0] or now.hour < hours[1]


class Brain:
    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self._store: Store[dict[str, Any]] = Store(hass, STORAGE_VERSION, STORAGE_KEY)
        self.on = False
        self.cap = "ask"
        self.ai = False
        self.phones = True
        # What is normal, from the nightly look at the history. Runs and readings are not stored; they are read again.
        self.kinds: dict[str, str] = {}
        self.norms: dict[str, dict[str, float]] = {}
        self.runs: dict[str, list[learn.Run]] = {}
        self.rules = Rules(hass)
        # When this home goes to bed, in minutes after noon.
        self.bed = float(learn.BED_DEFAULT)
        # The evening that was answered, and what stays as it is until the morning.
        self.night: dict[str, Any] = {"day": "", "ids": []}
        # What the last yes could not do: a garage that this wall does not close, a lock that gave an error.
        self.undone: list[str] = []
        # Bedtime, and nothing is left to do.
        self.ready = False
        # kind -> when somebody said "this is normal" about it.
        self.wrong: dict[str, list[float]] = {}
        self.firsts: dict[str, float] = {}
        self.away_share: dict[str, float] = {}
        self.ranges: dict[str, dict[str, float]] = {}
        self.days = 0
        self.learned_at = 0.0
        # entity -> [on now, since when, the run before: from, to]. Kept, because a restart resets last_changed.
        self.since: dict[str, list[Any]] = {}
        # matter ("long:area:kitchen") -> what the family answered.
        self.trust: dict[str, dict[str, Any]] = {}
        # entity -> seconds that are normal, because somebody said so.
        self.taught: dict[str, float] = {}
        self.hushed: dict[str, float] = {}
        self.log: list[dict[str, Any]] = []
        self.asked: dict[str, Any] = {"day": "", "keys": []}
        self.told_phone: str | None = None
        self.look: dict[str, Any] | None = None
        self.look_at: dict[str, Any] = {"day": "", "n": 0, "at": 0.0}
        self.offer: dict[str, Any] | None = None
        self.last: dict[str, Any] | None = None
        self.thoughts: list[dict[str, Any]] = []
        self._out: dict[str, float] = {}
        self._quiet_since: float | None = None
        self._ours: set[str] = set()
        self._listeners: list[Callable[[dict[str, Any]], None]] = []
        self._unsubs: list[Any] = []
        self._track: Any = None
        self._timers: set[Any] = set()
        self._learning = False
        self._looking = False
        self._started = time.time()
        # When somebody said "good night" (seconds).
        self._good_night = 0.0
        # What the family asked for in a sentence, and since when a wished reading is out.
        self.wishes: list[dict[str, Any]] = []
        self._wished: dict[str, float] = {}
        # entity -> a slow change of the last weeks.
        self.slow: dict[str, dict[str, Any]] = {}
        # Wishes that the phones got already: a restart must not say them twice.
        self._phoned: list[str] = []
        # Times in a row that the phones were asked and nobody answered, and when the last one was.
        self.unheard: list[float] = [0, 0.0]
        # Since when nobody is home.
        self.out_at: float | None = None

    # Keeping.

    async def async_load(self) -> None:
        d = await self._store.async_load() or {}
        self.on = bool(d.get("on", False))
        self.cap = d.get("cap") if d.get("cap") in CAPS else "ask"
        self.ai = bool(d.get("ai", False))
        self.phones = bool(d.get("phones", True))
        self.since = {k: list(v) for k, v in d.get("since", {}).items()}
        self.trust = dict(d.get("trust", {}))
        self.taught = {k: float(v) for k, v in d.get("taught", {}).items()}
        now = time.time()
        self.hushed = {k: float(v) for k, v in d.get("hushed", {}).items() if now - float(v) < 7 * 86400}
        self.log = list(d.get("log", []))
        self.asked = d.get("asked") or self.asked
        self.look = d.get("look")
        self.look_at = d.get("look_at") or self.look_at
        self.told_phone = d.get("told_phone")
        self.bed = float(d.get("bed", self.bed))
        self.night = d.get("night") or self.night
        self.wrong = {k: list(v) for k, v in d.get("wrong", {}).items()}
        self.wishes = list(d.get("wishes", []))
        self._phoned = list(d.get("phoned", []))
        self.unheard = list(d.get("unheard") or self.unheard)
        self.out_at = d.get("out_at")
        # A restart is not a new start: it reads the history again in some minutes.
        self.days = int(d.get("days", 0))

    def _data(self) -> dict[str, Any]:
        return {
            "on": self.on, "cap": self.cap, "ai": self.ai, "phones": self.phones, "since": self.since, "trust": self.trust, "taught": self.taught,
            "hushed": self.hushed, "log": self.log, "asked": self.asked, "look": self.look, "look_at": self.look_at, "told_phone": self.told_phone,
            "bed": self.bed, "night": self.night, "wrong": self.wrong, "wishes": self.wishes, "phoned": self._phoned, "unheard": self.unheard, "out_at": self.out_at, "days": self.days,
        }

    def _save(self) -> None:
        self._store.async_delay_save(self._data, 5)

    def pro(self) -> bool:
        manager = self.hass.data.get(PRO)
        return manager is None or manager.pro_now()

    # Names, the way people say them.

    def _area_id(self, entity_id: str) -> str | None:
        entry = er.async_get(self.hass).async_get(entity_id)
        area_id = entry.area_id if entry else None
        if not area_id and entry and entry.device_id:
            device = dr.async_get(self.hass).async_get(entry.device_id)
            area_id = device.area_id if device else None
        return area_id

    def _area(self, entity_id: str) -> str | None:
        area_id = self._area_id(entity_id)
        area = ar.async_get(self.hass).async_get_area(area_id) if area_id else None
        return area.name if area else None

    def thing(self, entity_id: str) -> dict[str, Any]:
        s = self.hass.states.get(entity_id)
        area = self._area(entity_id)
        name = str(s.name) if s else entity_id.split(".", 1)[-1].replace("_", " ").capitalize()
        out: dict[str, Any] = {"id": entity_id, "name": self._plain_name(entity_id, name, area)}
        if area:
            out["area"] = area
        return out

    def _plain_name(self, entity_id: str, name: str, area: str | None) -> str:
        """Nobody says "Alarm Panel 199cf2 Front door" or "Lock Ultra 2C21": the name without its maker's code."""
        entry = er.async_get(self.hass).async_get(entity_id)
        if entry is not None and entry.name:
            # Somebody chose this name.
            return name if not CODE.search(name) else " ".join(CODE.sub("", name).split()) or name
        own = str(entry.original_name or "") if entry is not None and entry.has_entity_name else ""
        words = name.split()
        half = len(own.split())
        # "Living Room Door Light Door Light": a device and its light with the same name.
        if half and words[-half:] == words[-2 * half : -half]:
            name = " ".join(words[:-half])
        if not CODE.search(name):
            return name
        if own and not CODE.search(own) and own != name:
            return own
        if area and entity_id.split(".")[0] in ("lock", "binary_sensor", "cover"):
            return area
        return " ".join(CODE.sub("", name).split()) or name

    # What it watches.

    def _kind(self, s: State) -> str | None:
        """What this is to the brain, or None when it is not its business."""
        eid, domain = s.entity_id, s.domain
        entry = er.async_get(self.hass).async_get(eid)
        if entry is not None and (entry.hidden_by or entry.disabled_by or entry.entity_category or entry.platform == DOMAIN):
            return None
        if SKIP_ID.search(eid):
            return None
        dc = s.attributes.get("device_class")
        if domain in ("light", "fan"):
            # A group (also a Hue room) is its lights said twice.
            return None if s.attributes.get("entity_id") or s.attributes.get("is_hue_group") else domain
        if domain == "switch":
            return "switch" if dc in (None, "outlet", "switch") and not SKIP_SWITCH.search(f"{eid} {s.name}") else None
        if domain == "lock":
            return "lock"
        if domain == "cover":
            return "garage" if dc in ("garage", "gate") else None
        if domain == "binary_sensor":
            return DOOR.get(str(dc))
        return None

    def _watched(self) -> dict[str, str]:
        out: dict[str, str] = {}
        for s in self.hass.states.async_all(("light", "fan", "switch", "lock", "cover", "binary_sensor")):
            kind = self._kind(s)
            if kind:
                out[s.entity_id] = kind
        return dict(list(out.items())[:MAX_ENTITIES])

    def _readings(self) -> dict[str, tuple[float, float, str]]:
        """Temperature and humidity in a room: entity -> (widest normal, margin, unit)."""
        out: dict[str, tuple[float, float, str]] = {}
        reg = er.async_get(self.hass)
        for s in self.hass.states.async_all("sensor"):
            dc, unit = s.attributes.get("device_class"), str(s.attributes.get("unit_of_measurement") or "")
            entry = reg.async_get(s.entity_id)
            if dc not in ("temperature", "humidity") or (entry is not None and (entry.entity_category or entry.hidden_by)):
                continue
            if SKIP_ID.search(s.entity_id) or not self._area_id(s.entity_id):
                continue
            f = 1.8 if unit == "°F" else 1.0
            out[s.entity_id] = (10 * f, 2 * f, unit) if dc == "temperature" else (35, 10, unit)
        return dict(list(out.items())[:120])

    # Learning, once a night.

    async def learn(self) -> None:
        if self._learning or not self.on:
            return
        self._learning = True
        try:
            await self._learn()
        except Exception:  # noqa: BLE001 - a history that cannot be read: it keeps what it knew
            _LOGGER.warning("Studio Sense: could not learn from the history", exc_info=True)
        finally:
            self._learning = False

    async def _learn(self) -> None:
        from .habits import HABITS

        habits = self.hass.data.get(HABITS)
        if habits is None:
            return
        self.kinds = self._watched()
        people = self.hass.states.async_entity_ids("person")
        now = time.time()
        begin = dt_util.utcnow() - timedelta(days=DAYS)
        changes = await habits._read([*self.kinds, *people], begin)
        first = min((c.at for rows in changes.values() for c in rows), default=now)
        self.days = int((now - first) // 86400)
        away = learn.away_spans([[(c.at, c.state) for c in changes.get(p, [])] for p in people], first, now) if people else []
        self.runs, self.norms, self.firsts, self.away_share = {}, {}, {}, {}
        for eid, kind in self.kinds.items():
            rows = [(c.at, c.state) for c in changes.get(eid, [])]
            if not rows:
                continue
            spans = learn.runs(rows, ACTIVE[kind])
            self.runs[eid], self.firsts[eid] = spans, rows[0][0]
            norm = learn.normal(spans, rows[0][0], now)
            if norm:
                self.norms[eid] = norm
            part = learn.on_while(spans, away)
            if part is not None:
                self.away_share[eid] = part
            # On since before the brain was turned on, or before a restart: the history knows better than last_changed.
            s = self.hass.states.get(eid)
            if spans and spans[-1][1] is None and s is not None and s.state in ACTIVE[kind]:
                known = self.since.get(eid)
                if known is None or not known[0] or known[1] > spans[-1][0]:
                    self.since[eid] = [True, spans[-1][0], None, None]
        self.bed = learn.bedtime([
            dt_util.as_local(dt_util.utc_from_timestamp(c.at)) for eid, kind in self.kinds.items() if kind == "light"
            for c in changes.get(eid, []) if c.state == "off" and c.by != "auto"
        ])
        await self._learn_ranges(begin)
        self.slow = await slow.look(self)
        self.learned_at = now
        self._save()
        self.hushed = {k: v for k, v in self.hushed.items() if now - v < 7 * 86400}
        self._follow()
        self._save()
        self.check()

    async def _learn_ranges(self, begin: datetime) -> None:
        want = self._readings()
        self.ranges = {}
        if not want:
            return
        try:
            from homeassistant.components.recorder import get_instance, statistics  # noqa: PLC0415

            instance = get_instance(self.hass)

            def read() -> tuple[dict[str, Any], dict[str, Any]]:
                meta = statistics.get_metadata(self.hass, statistic_ids=set(want))
                return meta, statistics.statistics_during_period(self.hass, begin, None, set(want), "hour", None, {"min", "max"})

            meta, got = await instance.async_add_executor_job(read)
        except Exception as err:  # noqa: BLE001 - no statistics: no readings to compare
            _LOGGER.debug("Studio Sense: no statistics (%s)", err)
            return
        for eid, (widest, margin, unit) in want.items():
            # A unit that was changed since: its old numbers say nothing.
            if eid not in meta or str(meta[eid][1].get("unit_of_measurement") or "") != unit:
                continue
            rows = [(lo, hi) for r in got.get(eid, []) if (lo := learn.number(r.get("min"))) is not None and (hi := learn.number(r.get("max"))) is not None]
            r = learn.reach(rows, widest, margin)
            if r:
                self.ranges[eid] = r

    # Watching.

    def _follow(self) -> None:
        """Remember since when each thing is on, also over a restart or a bulb that lost the network."""
        if self._track:
            self._track()
            self._track = None
        if not self.on:
            return

        @callback
        def ours(data: Any) -> bool:
            return data["entity_id"] in self.kinds

        @callback
        def changed(event: Event) -> None:
            new: State | None = event.data.get("new_state")
            if new is not None and new.state not in UNKNOWN:
                self.saw(new.entity_id, new.state in ACTIVE[self.kinds[new.entity_id]], new.last_changed.timestamp())

        self._track = self.hass.bus.async_listen("state_changed", changed, event_filter=ours)
        for eid, kind in self.kinds.items():
            s = self.hass.states.get(eid)
            if s is not None and s.state not in UNKNOWN:
                self.saw(eid, s.state in ACTIVE[kind], s.last_changed.timestamp())

    @callback
    def saw(self, eid: str, active: bool, at: float) -> None:
        was = self.since.get(eid)
        if was is not None and was[0] == active:
            return
        if was is None:
            self.since[eid] = [active, at, None, None]
        elif active:
            # Off for a moment only: the run goes on.
            back = was[2] is not None and at - (was[3] or 0) <= learn.GAP_S
            self.since[eid] = [True, was[2] if back else at, None, None]
        else:
            self.since[eid] = [False, at, was[1], at]
        self._save()

    def _since(self, s: State) -> float:
        known = self.since.get(s.entity_id)
        return float(known[1]) if known and known[0] else s.last_changed.timestamp()

    def start(self) -> None:
        @callback
        def minute(_now: datetime) -> None:
            if self.on:
                self.check()
                self.hass.async_create_task(self._after_check())

        @callback
        def nightly(_now: datetime) -> None:
            self.hass.async_create_task(self.learn())

        self._unsubs.append(async_track_time_interval(self.hass, minute, timedelta(minutes=1)))
        self._unsubs.append(async_track_time_change(self.hass, nightly, hour=LEARN_AT[0], minute=LEARN_AT[1], second=0))
        self._unsubs.append(self.hass.bus.async_listen("mobile_app_notification_action", self._pressed))
        self._later(START_LEARN_S, lambda: self.hass.async_create_task(self.learn()))

        @callback
        def on_stop(_event: Event) -> None:
            self.shutdown()

        self.hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, on_stop)

    def shutdown(self) -> None:
        for u in self._unsubs:
            u()
        self._unsubs = []
        if self._track:
            self._track()
            self._track = None
        for cancel in list(self._timers):
            cancel()
        self._timers.clear()

    def _later(self, delay: float, job: Callable[[], Any]) -> None:
        cancel: Any = None

        @callback
        def run(_now: datetime) -> None:
            self._timers.discard(cancel)
            job()

        cancel = async_call_later(self.hass, delay, run)
        self._timers.add(cancel)

    # The house, now.

    def guests(self) -> bool:
        """Guest mode: a house full of guests is not a normal day, so the brain rests."""
        eid = er.async_get(self.hass).async_get_entity_id("switch", DOMAIN, "guest_mode")
        s = self.hass.states.get(eid) if eid else None
        return s is not None and s.state == "on"

    def _moved(self, area_id: str | None, within: float) -> bool:
        """Somebody was in this room (None: anywhere) this recently, as far as a sensor can tell."""
        now = time.time()
        for s in self.hass.states.async_all("binary_sensor"):
            if s.attributes.get("device_class") not in ("motion", "occupancy", "presence"):
                continue
            where = self._area_id(s.entity_id)
            if where is None or (area_id is not None and where != area_id):
                continue
            if s.state == "on" or (s.state == "off" and now - s.last_changed.timestamp() < within):
                return True
        return False

    def everyone_out(self) -> float | None:
        """Since when nobody is home, or None. Someone whose place is not known counts as home."""
        people = self.hass.states.async_all("person")
        if not people or any(p.state == "home" for p in people):
            self.out_at = None
            return None
        if any(p.state in UNKNOWN for p in people):
            return None
        # From work to the shop is the same time out: only somebody at home ends it. A restart does not.
        if self.out_at is None:
            self.out_at = max(p.last_changed.timestamp() for p in people)
            self._save()
        return self.out_at

    def _resting(self, matter: str) -> bool:
        until = self.trust.get(matter, {}).get("rest")
        return until is not None and (until == 0 or until > time.time())

    # Thinking.

    @callback
    def check(self) -> None:
        ready = self.ready
        self.ready = False
        found = self.find(dt_util.now()) if self.on else []
        if found != self.thoughts or ready != self.ready:
            self._gone(found)
            self.thoughts = found
            self._tell()

    def _gone(self, found: list[dict[str, Any]]) -> None:
        """A thought that ended because somebody took care of it is a small mark on the day's line."""
        keys = {t["key"] for t in found}
        for t in self.thoughts:
            if t["key"] in keys or t["key"] in self.hushed or t["kind"] in ("notice", "look", "habit") or not t["things"]:
                continue
            if any(e["key"] == t["key"] for e in self.log):
                continue
            if all(self._settled(x["id"]) for x in t["things"]):
                self._write("solved", t)

    def _settled(self, eid: str) -> bool:
        s = self.hass.states.get(eid)
        if s is None or s.state in UNKNOWN:
            return False
        if eid in self.kinds:
            return s.state not in ACTIVE[self.kinds[eid]]
        return eid not in self._out

    def waking(self, t: float | None = None) -> bool:
        """Devices come back one by one, and what is normal is not read yet."""
        return (t or time.time()) - self._started < START_GRACE_S

    def find(self, now: datetime) -> list[dict[str, Any]]:
        """Every thought that has its proof now, the most useful first."""
        t = now.timestamp()
        # Also when it says nothing: who came home in the meantime ends the time out.
        self.everyone_out()
        # Right after a start, devices come back one by one: nothing is said yet.
        if self.waking(t) or self.guests():
            return []
        wished = wish.true_now(self, now)
        out: list[dict[str, Any]] = [*wished, *self._ranges(now), *self._against(now), *slow.thoughts(self)]
        if self.days >= NEED_DAYS:
            # What was left as it is at bedtime is not asked again one by one.
            answered = self.night["day"] == self._evening(now)
            taken: set[str] = set(self.night["ids"]) if answered else set()
            taken |= {x["id"] for th in wished for x in th["things"]}
            for thought in [*self._empty(now), *self._night(now), *self._late(now), *self._long(now)]:
                # Bedtime had its answer: a light is no second question, only a door or a lock is.
                if answered and thought["kind"] == "late" and thought.get("what") in ("light", "fan", "switch"):
                    continue
                # One thing, one thought: the stronger one said it already.
                thought["things"] = [x for x in thought["things"] if x["id"] not in taken]
                if thought["things"]:
                    taken |= {x["id"] for x in thought["things"]}
                    out.append(thought)
        out = self._one_question(self._without(out, wish.never(self)), now)
        said = {x["id"] for th in out for x in th["things"]}
        out += self._others(said)
        out = [th for th in out if th["key"] not in self.hushed and not self._resting(th["matter"])]
        out.sort(key=lambda th: (RANK[th["kind"]] if th["kind"] != "late" or th["things"][0]["id"].startswith("lock.") else RANK["long"], -float(th.get("over") or 0)))
        out = self._budget(out, now)
        return [self._dress(th) for th in out]

    def _one_question(self, found: list[dict[str, Any]], now: datetime) -> list[dict[str, Any]]:
        """Bedtime has one question: what somebody asked to hear in the evening is a part of it, and its answer counts for it."""
        evening = [th for th in found if th["kind"] == "wish" and th.get("at") is not None]
        if self.night["day"] == self._evening(now):
            left = set(self.night["ids"])
            return [th for th in found if th not in evening or not {x["id"] for x in th["things"]} <= left]
        night = next((th for th in found if th["kind"] == "night" and th["key"] not in self.hushed), None)
        if night is None or not evening:
            return found
        have = {x["id"] for x in night["things"]}
        for th in evening:
            night["things"] += [x for x in th["things"] if x["id"] not in have]
            have |= {x["id"] for x in th["things"]}
        order = ("lock", "garage", "door", "window", "light", "fan")
        night["things"].sort(key=lambda x: order.index(x["w"]))
        if any(x["w"] in ("light", "fan", "lock") for x in night["things"]):
            night["action"] = "night"
        return [th for th in found if th not in evening]

    def _without(self, found: list[dict[str, Any]], never: set[str]) -> list[dict[str, Any]]:
        """"Never ask about the hallway light." Said about a thing, so the rest of a thought stays."""
        if not never:
            return found
        for th in found:
            if th["kind"] != "wish":
                th["things"] = [x for x in th["things"] if x["id"] not in never]
        return [th for th in found if th["things"]]

    def _budget(self, found: list[dict[str, Any]], now: datetime) -> list[dict[str, Any]]:
        day = now.date().isoformat()
        if self.asked.get("day") != day:
            self.asked = {"day": day, "keys": [k for k in self.asked.get("keys", []) if any(th["key"] == k for th in found)][:PER_DAY]}
        keys: list[str] = self.asked["keys"]
        out = []
        for th in found:
            free = th["kind"] in SAFETY or th["kind"] in ("notice", "night", "wish") or th["key"] in keys
            if not free:
                if len(keys) >= PER_DAY:
                    continue
                keys.append(th["key"])
                self._save()
            out.append(th)
        return out

    def _dress(self, th: dict[str, Any]) -> dict[str, Any]:
        """What may be answered, by what the administrator allowed."""
        action = th.get("action") if self.cap != "tell" or th["kind"] == "habit" else None
        return {**{k: v for k, v in th.items() if k not in ("action", "over")}, "action": action, "alone": self.may_act(th)}

    def may_act(self, th: dict[str, Any]) -> bool:
        return (
            self.cap == "act" and self.pro() and th.get("action") == "off" and th["kind"] in ("long", "late", "empty")
            and self.trust.get(th["matter"], {}).get("do") is True and self._safe_alone(th)
        )

    def _safe_alone(self, th: dict[str, Any]) -> bool:
        """Lights and fans only, and only where a sensor can tell that nobody is in the room (or nobody is home)."""
        return all(x["id"].split(".")[0] in ("light", "fan") and (not th.get("busy") if th["kind"] == "empty" else self._eyes(x["id"])) for x in th["things"])

    def _eyes(self, entity_id: str) -> bool:
        area = self._area_id(entity_id)
        return area is not None and any(
            s.attributes.get("device_class") in ("motion", "occupancy", "presence") and s.state in ("on", "off") and self._area_id(s.entity_id) == area
            for s in self.hass.states.async_all("binary_sensor")
        )

    def _thought(self, kind: str, matter: str, stamp: float | str, things: list[str], **extra: Any) -> dict[str, Any]:
        return {"key": f"{kind}:{matter}:{int(stamp) if isinstance(stamp, float) else stamp}", "kind": kind, "matter": f"{kind}:{matter}", "things": [self.thing(e) for e in things], **extra}

    def _action(self, kind: str) -> str | None:
        return "off" if kind in ("light", "fan", "switch") else "lock" if kind == "lock" else None

    def _together(self, found: list[tuple[str, str, dict[str, Any]]], kind: str) -> list[dict[str, Any]]:
        """The lights of one room are one thought. The one that is most out of the ordinary gives the proof."""
        groups: dict[str, list[tuple[str, dict[str, Any]]]] = {}
        for eid, what, proof in found:
            area = self._area_id(eid) if what == "light" else None
            groups.setdefault(f"area:{area}" if area else eid, []).append((eid, {**proof, "action": self._action(what), "what": what}))
        out = []
        for matter, members in groups.items():
            members.sort(key=lambda m: -m[1]["over"])
            out.append(self._thought(kind, matter, min(m[1]["since"] for m in members), [m[0] for m in members], **members[0][1]))
        return out

    def _active(self) -> list[tuple[str, str, float]]:
        out = []
        for eid, kind in self.kinds.items():
            s = self.hass.states.get(eid)
            if s is not None and s.state in ACTIVE[kind]:
                out.append((eid, kind, self._since(s)))
        return out

    def _in_use(self, eid: str, kind: str) -> bool:
        return kind in ("light", "fan", "switch") and (area := self._area_id(eid)) is not None and self._moved(area, IN_USE_S)

    def _covered(self, eid: str, kind: str, now: datetime, within: timedelta = AUTO_SOON) -> bool:
        """An automation looks after this already."""
        return kind in ("light", "fan", "switch") and (self.rules.soon(eid, "off", now, within) or self.rules.when_empty(eid))

    def _evening(self, now: datetime) -> str:
        """The day this night belongs to: 1 AM is still last night."""
        return (now - timedelta(hours=12)).date().isoformat()

    def _bed_at(self, now: datetime) -> datetime:
        noon = (now - timedelta(hours=12)).replace(hour=12, minute=0, second=0, microsecond=0)
        return noon + timedelta(minutes=self.bed)

    def _said(self, now: datetime) -> bool:
        return 0 <= now.timestamp() - self._good_night < BED_AFTER.total_seconds()

    def _left_alone(self, eid: str, t: float) -> bool:
        """"Leave it", said about this thing earlier in the evening."""
        keys = (f"late:{eid}:", f"long:{eid}:", *((f"late:area:{a}:", f"long:area:{a}:") if (a := self._area_id(eid)) else ()))
        return any(k.startswith(keys) and t - at < 8 * 3600 for k, at in self.hushed.items())

    def _night_things(self, now: datetime, fresh: bool = False) -> list[tuple[str, str, float]]:
        """What is off, closed or locked at this time on most nights, and is not. The doors first.

        After "good night" it is what is off an hour after bedtime. Without it, a light that people still sit under on
        other nights is no question: that would be one every evening."""
        said = self._said(now)
        at = max(now, self._bed_at(now)) + BED_LOOK if said or fresh else now
        out = []
        for eid, kind, since in self._active():
            if kind not in ("light", "fan", "door", "garage", "lock") or now.timestamp() - since < self.taught.get(eid, 0):
                continue
            # Only just turned on or opened: somebody is busy there.
            if not fresh and not said and now.timestamp() - since < NIGHT_S[kind]:
                continue
            # A light is a question from bedtime on. A door or a lock may come a little earlier.
            if not fresh and not said and kind in ("light", "fan") and now < self._bed_at(now):
                continue
            if not fresh and self._left_alone(eid, now.timestamp()):
                continue
            # It may turn this one off by itself, and does.
            if not fresh and kind in ("light", "fan") and self._may_late(eid):
                continue
            # A light of a room where somebody is: that person turns it off.
            if (not fresh and self._in_use(eid, kind)) or self._covered(eid, kind, now, at - now):
                continue
            seen = learn.off_share(self.runs.get(eid, []), self.firsts.get(eid, now.timestamp()), at, DAYS)
            if seen is not None and seen["seen"] / seen["of"] >= BED_SHARE:
                out.append((eid, kind, since))
        order = ("lock", "garage", "door", "light", "fan")
        return sorted(out, key=lambda x: (order.index(x[1]), x[2]))

    def _may_late(self, eid: str) -> bool:
        area = self._area_id(eid)
        return self.cap == "act" and self.pro() and any(self.trust.get(f"late:{m}", {}).get("do") for m in (eid, f"area:{area}"))

    def _open_doors(self) -> list[tuple[str, str]]:
        """Locks and garages that are not closed, or that do not say: also the usual ones. A door may be the bathroom's."""
        out = []
        for eid, kind in self.kinds.items():
            s = self.hass.states.get(eid)
            if kind in ("lock", "garage") and s is not None and (s.state in ACTIVE[kind] or (kind == "lock" and s.state in (*UNKNOWN, "jammed"))):
                out.append((eid, kind))
        return sorted(out, key=lambda x: x[1] != "lock")

    def _is_ready(self, now: datetime) -> bool:
        """"The house is ready for the night" is a promise: nothing to ask, and every lock and garage is closed."""
        return bool(self.learned_at) and not self._night_things(now, fresh=True) and not self._open_doors()

    def _night(self, now: datetime) -> list[dict[str, Any]]:
        bed = self._bed_at(now)
        if self.night["day"] == self._evening(now):
            self.ready = self._is_ready(now) and now < bed + BED_AFTER
            return []
        # "Good night" said out loud makes it bedtime, whatever the clock says.
        # Without an answer it stays one question until the morning, and does not fall apart into many.
        morning = (bed + timedelta(hours=12)).replace(hour=5, minute=0) if bed.hour >= 12 else bed.replace(hour=5, minute=0)
        if not (bed - BED_BEFORE <= now < max(morning, bed + BED_AFTER)) and not self._said(now):
            return []
        if self.everyone_out() is not None:
            return []
        found = self._night_things(now)
        if not found:
            self.ready = self._is_ready(now) and now < bed + BED_AFTER
            return []
        things = [e for e, _k, _s in found]
        th = self._thought("night", "house", self._evening(now), things, since=min(s for _e, _k, s in found), said=self._said(now),
                           action="night" if any(k in ("light", "fan", "lock") for _e, k, _s in found) else None)
        for x, (_e, kind, _s) in zip(th["things"], found):
            x["w"] = kind
        return [th]

    def good_night(self) -> dict[str, Any] | None:
        """Somebody says good night: the question, now. None when the house is ready."""
        now = dt_util.now()
        self._good_night = now.timestamp()
        if self.night["day"] == self._evening(now):
            self.night = {"day": "", "ids": []}
        self.hushed.pop(f"night:house:{self._evening(now)}", None)
        self.check()
        mine = [th for th in self.thoughts if th["kind"] == "night" or (th["kind"] == "wish" and th.get("at") is not None)]
        return min(mine, key=lambda th: th["kind"] != "night", default=None)

    def good_night_answer(self) -> dict[str, Any]:
        """The question; or what is open as on other nights; or "ready", only when that is true now."""
        th = self.good_night()
        ids = [e for e, _k in self._open_doors() if (s := self.hass.states.get(e)) is not None and s.state not in UNKNOWN]
        return {"ok": True, "thought": th, "ready": th is None and self._is_ready(dt_util.now()), "open": [] if th else self.left(ids)}

    def _long(self, now: datetime) -> list[dict[str, Any]]:
        t = now.timestamp()
        strict = learn.strictness(self.wrong.get("long", []), t)
        found = []
        for eid, kind, since in self._active():
            norm = self.norms.get(eid)
            if norm is None:
                continue
            most = max(learn.limit(norm, FLOOR_S[kind]) * strict, self.taught.get(eid, 0))
            if t - since < most or self._in_use(eid, kind) or self._covered(eid, kind, now):
                continue
            found.append((eid, kind, {"since": since, "usual": round(norm["usual"]), "longest": round(norm["longest"]), "over": (t - since) / most}))
        # Longer than anything in three weeks, or it is not worth a word.
        found = [f for f in found if t - f[2]["since"] > f[2]["longest"]]
        return self._together(found, "long")

    def _late(self, now: datetime) -> list[dict[str, Any]]:
        t = now.timestamp()
        strict = learn.strictness(self.wrong.get("late", []), t)
        found = []
        for eid, kind, since in self._active():
            hours = "light" if kind in ("light", "fan", "switch") else "door" if kind in ("door", "garage") else kind
            if hours not in NIGHT or not in_hours(now, NIGHT[hours]) or t - since < LATE_S[hours] or self._in_use(eid, kind):
                continue
            seen = learn.nights(self.runs.get(eid, []), self.firsts.get(eid, t), now, DAYS)
            # After a few wrong questions only a night without a single exception counts.
            if seen is not None and seen["seen"] / seen["of"] >= min(1, 0.9 + (strict - 1) / 3) and not self._covered(eid, kind, now):
                found.append((eid, kind, {"since": since, "nights": seen, "over": seen["seen"] / seen["of"]}))
        return self._together(found, "late")

    def _empty(self, now: datetime) -> list[dict[str, Any]]:
        t = now.timestamp()
        out_since = self.everyone_out()
        # A sitter or a child without a phone: a sensor inside that still sees movement says that the house is not empty.
        if out_since is None or t - out_since < AWAY_S or self._moved_inside(AWAY_S - 60):
            return []
        from .lived_in import LIVED_IN

        lived = self.hass.data.get(LIVED_IN)
        if lived is not None and lived.data.get("run"):
            return []
        on = [(e, s) for e, k, s in self._active() if k in ("light", "fan") and self.away_share.get(e, 0) < 0.3]
        if not on:
            return []
        # What came on after they left is a timer, or somebody without a phone: it is not "left on".
        left = sorted((x for x in on if x[1] <= out_since + 120), key=lambda x: x[1])
        if not left:
            return []
        return [self._thought("empty", "house", out_since, [e for e, _s in left], since=left[0][1], out=out_since, action="off", what="light", busy=len(left) < len(on))]

    def _moved_inside(self, within: float) -> bool:
        now = time.time()
        for s in self.hass.states.async_all("binary_sensor"):
            if s.attributes.get("device_class") not in ("motion", "occupancy", "presence") or OUTSIDE.search(f"{s.entity_id} {self._area(s.entity_id) or ''}"):
                continue
            if s.state == "on" or (s.state == "off" and now - s.last_changed.timestamp() < within):
                return True
        return False

    def _against(self, now: datetime) -> list[dict[str, Any]]:
        """The heating or the cooling runs, and a window is open. Only when the air outside really works against it."""
        t = now.timestamp()
        climates = self.hass.states.async_all("climate")
        outside = self._outside()
        # A bathroom door lets no cold in.
        open_now = [
            (e, s) for e, k, s in self._active()
            if t - s >= AGAINST_S and (k == "window" or (k == "door" and why.OUT_DOOR.search(f"{e} {st.name if (st := self.hass.states.get(e)) else ''}")))
        ]
        out = []
        for c in climates:
            doing = c.attributes.get("hvac_action")
            inside = learn.number(c.attributes.get("current_temperature"))
            want = learn.number(c.attributes.get("temperature")) or inside
            if doing not in ("heating", "cooling") or want is None or outside is None:
                continue
            f = 1.8 if self.hass.config.units.temperature_unit == "°F" else 1.0
            if (want - outside if doing == "heating" else outside - want) < (5 * f if doing == "heating" else 2 * f):
                continue
            area = self._area_id(c.entity_id)
            # One thermostat heats the whole house; with several, each answers for its own room.
            mine = [(e, s) for e, s in open_now if len(climates) == 1 or (area and self._area_id(e) == area)]
            if mine:
                mine.sort(key=lambda x: x[1])
                out.append(self._thought("against", c.entity_id, mine[0][1], [e for e, _s in mine], since=mine[0][1], doing=doing, outside=round(outside), inside=inside))
        return out

    def _outside(self) -> float | None:
        s = next(iter(self.hass.states.async_all("weather")), None)
        return learn.number(s.attributes.get("temperature")) if s else None

    def _ranges(self, now: datetime) -> list[dict[str, Any]]:
        t = now.timestamp()
        out = []
        for eid, r in self.ranges.items():
            s = self.hass.states.get(eid)
            value = learn.number(s.state) if s else None
            taught = self.taught.get(eid, 0)
            if value is None or r["under"] - taught <= value <= r["over"] + taught:
                self._out.pop(eid, None)
                continue
            since = self._out.setdefault(eid, t)
            if t - since < RANGE_HOLD_S:
                continue
            high = value > r["over"]
            # The room it is in says nothing about how long this has been so, so the key is the day.
            out.append(self._thought("range", eid, f"{now.date()}:{'up' if high else 'down'}", [eid], value=round(value, 1), low=round(r["low"], 1), high=round(r["high"], 1),
                                     unit=s.attributes.get("unit_of_measurement"), measure=s.attributes.get("device_class"), up=high, since=since))
        return self._whole_house(out, now)

    def _whole_house(self, found: list[dict[str, Any]], now: datetime) -> list[dict[str, Any]]:
        """A warm spell makes every room warm and a dry week makes every room dry: no news. Every room that gets cold is
        one: the heating may have stopped. A fridge always speaks for itself."""
        out = []
        groups: dict[tuple[str, bool], list[dict[str, Any]]] = {}
        for th in found:
            x = th["things"][0]
            if slow.COLD.search(f"{x['id']} {x['name']}"):
                out.append(th)
            else:
                groups.setdefault((str(th["measure"]), th["up"]), []).append(th)
        for (measure, up), ths in groups.items():
            if len({th["things"][0].get("area") for th in ths}) < HOUSE_ROOMS:
                out += ths
            elif measure == "temperature" and not up:
                low = min(ths, key=lambda th: th["value"] - th["low"])
                out.append({**low, "key": f"range:house:{now.date()}:down", "matter": "range:house", "house": True, "since": min(th["since"] for th in ths)})
        return out

    def _others(self, said: set[str]) -> list[dict[str, Any]]:
        """The other parts of Dashboard Studio that notice things speak through the same mind."""
        from .habits import HABITS
        from .notices import NOTICES

        out: list[dict[str, Any]] = []
        notices = self.hass.data.get(NOTICES)
        for n in list(notices.pending) if notices else []:
            if n["kind"] == "brain" or any(x["id"] in said for x in n["things"]):
                continue
            out.append({"key": f"notice:{n['key']}", "kind": "notice", "matter": f"notice:{n['key']}", "things": [], "notice": n})
        if self.look and self.look.get("until", 0) > time.time() and not any(x in said for x in self.look.get("ids", [])):
            ids = [e for e in self.look.get("ids", []) if self.hass.states.get(e) is not None]
            on = [e for e in ids if (s := self.hass.states.get(e)) is not None and s.state == "on"]
            # Its subject was turned off already: there is nothing left to say.
            if not self.look.get("off") or on:
                out.append(self._thought("look", self.look["id"], "", on if self.look.get("off") else ids, say=self.look["say"], facts=self.look["facts"], action="off" if self.look.get("off") else None))
        habits = self.hass.data.get(HABITS)
        if habits is not None and habits.ideas:
            state = habits.state()
            if state["ideas"] and state["free_left"] != 0:
                h = state["ideas"][0]
                out.append({"key": f"habit:{h['id']}", "kind": "habit", "matter": f"habit:{h['id']}", "things": [], "habit": h, "action": "habit"})
        return out

    # Telling.

    def state(self) -> dict[str, Any]:
        from .brain_look import ai_name

        now = time.time()
        today = dt_util.now().replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        last = self.last if self.last and now - self.last["at"] < UNDO_S else None
        return {
            "on": self.on,
            "cap": self.cap,
            "ai": self.ai,
            "ai_name": ai_name(self.hass),
            "phones": self.phones,
            "phones_rest": self.phones and self._phones_rest(),
            "pro": self.pro(),
            "guests": self.guests(),
            "days": self.days,
            "need_days": NEED_DAYS,
            "knows": len(self.norms) + len(self.ranges),
            "learned_at": self.learned_at,
            "thoughts": self.thoughts,
            "ready": self.ready,
            "offer": self.offer,
            "last": {**{k: v for k, v in last.items() if not k.startswith("_")}, "left": self.left(self._not_done(last))} if last else None,
            "today": [{k: v for k, v in e.items() if k != "key"} for e in self.log if e["at"] >= today],
            "allowed": [{"matter": m, "things": x.get("things", []), "at": x.get("do_at")} for m, x in self.trust.items() if x.get("do")],
            "wishes": [wish.shown(self, w) for w in self.wishes],
            "quiet": [{"matter": m, "things": x.get("things", [])} for m, x in self.trust.items() if self._resting(m)],
        }

    def _tell(self) -> None:
        s = self.state()
        for listener in list(self._listeners):
            listener(s)

    def _write(self, what: str, th: dict[str, Any], **extra: Any) -> None:
        self.log = [*self.log, {"at": time.time(), "what": what, "kind": th["kind"], "key": th["key"], "things": th["things"], **extra}][-LOG_MAX:]
        self._save()

    # Answers.

    def _now(self, key: str) -> dict[str, Any] | None:
        return next((th for th in self.thoughts if th["key"] == key), None)

    def _remember(self, th: dict[str, Any]) -> dict[str, Any]:
        rec = self.trust.setdefault(th["matter"], {"yes": 0, "no": 0})
        rec["things"] = [{k: x[k] for k in ("name", "area") if k in x} for x in th["things"]]
        return rec

    async def answer(self, key: str, reply: str) -> bool:
        """The family's answer to a thought: yes, leave, normal, or ok (seen)."""
        th = self._now(key)
        if th is None:
            return False
        if th["kind"] == "notice":
            from .notices import NOTICES

            self.hass.data[NOTICES].read([th["notice"]["key"]])
            self.hushed[key] = time.time()
        elif th["kind"] == "wish" and reply == "normal":
            # "Stop telling me": the wish ends.
            self.unwish(th["wish"])
            self._write("normal", th)
        elif th["kind"] == "habit":
            from .habits import HABITS

            habits, idea = self.hass.data[HABITS], th["habit"]["id"]
            if reply == "yes":
                # As on the Habits tile: a new habit runs quietly first, until one tap makes it real.
                habits.accept(idea, trial=True)
                self._write("yes", {**th, "things": th["habit"]["things"]}, action="habit")
            else:
                habits.decline(idea, reply != "normal")
        elif reply == "yes":
            if not th.get("action"):
                return False
            await self.act(th, alone=False)
            if th["kind"] == "night":
                # A lock that did not lock may still be said later.
                self.night = {"day": self._evening(dt_util.now()), "ids": [x["id"] for x in th["things"] if x["w"] in ("light", "fan")]}
            rec = self._remember(th) if th["kind"] not in ("look", "wish") else {"yes": 0}
            rec.update(yes=rec.get("yes", 0) + 1, no=0)
            if rec["yes"] >= YES_FOR_TRUST and self._can_earn(th) and not rec.get("asked_do"):
                self.offer = {"matter": th["matter"], "kind": th["kind"], "things": th["things"], "yes": rec["yes"]}
        else:
            self.hushed[key] = time.time()
            if th["kind"] == "night":
                self.night = {"day": self._evening(dt_util.now()), "ids": [x["id"] for x in th["things"]]}
            if th["kind"] == "look":
                self._write(reply, th)
            elif th["kind"] == "wish":
                self._write(reply, th)
            elif reply != "ok":
                rec = self._remember(th)
                rec.update(yes=0, no=rec.get("no", 0) + 1)
                if reply == "normal":
                    self._teach(th, rec)
                    self.wrong[th["kind"]] = [*self.wrong.get(th["kind"], []), time.time()][-5:]
                elif rec["no"] >= NO_TO_REST:
                    rec.update(rest=time.time() + REST_S, no=0)
                self._write(reply, th)
            if th["kind"] == "look":
                self.look = None
        self._save()
        self.check()
        self._tell()
        return True

    def _can_earn(self, th: dict[str, Any]) -> bool:
        return self.cap == "act" and self.pro() and th["kind"] in ("long", "late", "empty") and self._safe_alone(th)

    def _teach(self, th: dict[str, Any], rec: dict[str, Any]) -> None:
        """"This is normal": it learns that, and does not bring it up again soon."""
        if th["kind"] == "long":
            for x in th["things"]:
                self.taught[x["id"]] = max(self.taught.get(x["id"], 0), 1.5 * (time.time() - th["since"]))
        elif th["kind"] == "range":
            r = self.ranges[th["things"][0]["id"]]
            self.taught[th["things"][0]["id"]] = 1.25 * max(0, th["value"] - r["over"], r["under"] - th["value"]) + 1
        else:
            rec["rest"] = time.time() + REST_S

    def teach(self, ask: dict[str, Any]) -> dict[str, Any] | None:
        got = wish.teach(self, ask)
        if got:
            self._save()
            self.check()
            self._tell()
        return got

    def unwish(self, wid: str) -> None:
        self.wishes = [w for w in self.wishes if w["id"] != wid]
        self._wished.pop(wid, None)
        self._save()

    def allow(self, matter: str, yes: bool) -> None:
        """The answer to "may I do this by myself from now on?", or the Studio takes a permission back."""
        rec = self.trust.setdefault(matter, {"yes": 0, "no": 0})
        rec["asked_do"] = True
        if yes and self.offer and self.offer["matter"] == matter and self.cap == "act" and self.pro():
            rec.update(do=True, do_at=time.time())
        elif not yes:
            rec.pop("do", None)
        if self.offer and self.offer["matter"] == matter:
            self.offer = None
        self._save()
        self.check()
        self._tell()

    # Doing.

    async def act(self, th: dict[str, Any], alone: bool) -> None:
        before: dict[str, dict[str, Any]] = {}
        by_domain: dict[str, list[str]] = {}
        for x in th["things"]:
            s = self.hass.states.get(x["id"])
            if s is None or s.state in UNKNOWN or s.state in ("off", "locked") or s.domain not in ("light", "fan", "switch", "lock"):
                continue
            before[x["id"]] = {"state": s.state, "brightness": s.attributes.get("brightness")}
            by_domain.setdefault(s.domain, []).append(x["id"])
        # A thing that says "on" a few seconds longer is not a failure, so only what nobody tried or what gave an error counts.
        self.undone = [x["id"] for x in th["things"] if self.kinds.get(x["id"]) in ("door", "garage", "window")]
        ctx = Context()
        self._ours.add(ctx.id)
        for domain, ids in by_domain.items():
            data: dict[str, Any] = {"entity_id": ids}
            service = "lock" if domain == "lock" else "turn_off"
            if domain == "light":
                data["transition"] = 3
            try:
                await self.hass.services.async_call(domain, service, data, blocking=True, context=ctx)
            except Exception as err:  # noqa: BLE001 - one device that fails must not stop the others
                _LOGGER.warning("Studio Sense: %s.%s failed: %s", domain, service, err)
                # One that did not work is not "done", and it is said.
                failed = [x for x in ids if self._left(x)]
                self.undone += failed
                for x in failed:
                    before.pop(x)
        self.hushed[th["key"]] = time.time()
        if not before:
            return
        self.last = {"at": time.time(), "alone": alone, "action": th["action"], "kind": th["kind"], "matter": th["matter"], "things": [x for x in th["things"] if x["id"] in before], "_before": before}
        # What a hand may put back: never a lock. Unlocking is not for this wall.
        self.last["undo"] = any(not e.startswith("lock.") for e in before)
        self._write("did" if alone else "yes", th, action=th["action"])
        if alone:
            self._watch_fix(dict(self.last))

    def _left(self, eid: str) -> bool:
        """Still on, open or unlocked. A lock that is turning now is not left."""
        s = self.hass.states.get(eid)
        return s is not None and (s.state in UNKNOWN or s.state in ACTIVE[self.kinds.get(eid, "light")])

    def _not_done(self, last: dict[str, Any]) -> list[str]:
        """Also a lock that took the command and is still unlocked a minute later."""
        slow_locks = [e for e in last["_before"] if e.startswith("lock.")] if time.time() - last["at"] > 60 else []
        return list(dict.fromkeys([*slow_locks, *self.undone]))

    def left(self, ids: list[str]) -> list[dict[str, Any]]:
        """What is still not done after a yes: a garage that this wall does not close, a lock that did not turn."""
        return [{**self.thing(e), "w": "light" if self.kinds.get(e) == "switch" else self.kinds.get(e, "light")} for e in ids if self._left(e)]

    async def undo(self) -> bool:
        last = self.last
        if not last or not last["undo"] or time.time() - last["at"] > UNDO_S:
            return False
        self.last = None
        ctx = Context()
        self._ours.add(ctx.id)
        for eid, was in last["_before"].items():
            if eid.startswith("lock."):
                continue
            data: dict[str, Any] = {"entity_id": eid}
            if eid.startswith("light.") and was.get("brightness"):
                data["brightness"] = was["brightness"]
            try:
                await self.hass.services.async_call(eid.split(".")[0], "turn_on", data, blocking=True, context=ctx)
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning("Studio Sense: undo of %s failed: %s", eid, err)
        self._wrong(last)
        return True

    def _wrong(self, last: dict[str, Any]) -> None:
        """It was put back: from now on it asks again before this."""
        rec = self.trust.setdefault(last["matter"], {"yes": 0, "no": 0})
        rec.pop("do", None)
        rec.pop("asked_do", None)
        rec["yes"] = 0
        self._write("undone", {"kind": last["kind"], "key": f"undone:{last['at']}", "things": last["things"]})
        self.check()
        self._tell()

    def _watch_fix(self, last: dict[str, Any]) -> None:
        """For ten minutes: a hand that turns it on again says that it was wrong."""
        ids = set(last["_before"])
        stop: list[Any] = []

        def end() -> None:
            while stop:
                stop.pop()()

        @callback
        def changed(event: Event) -> None:
            new: State | None = event.data.get("new_state")
            if new is None or new.state != "on" or new.context.id in self._ours or new.context.parent_id:
                return
            old: State | None = event.data.get("old_state")
            if old is None or old.state != "off":
                return
            end()
            if self.last and self.last["at"] == last["at"]:
                self.last = None
                self._wrong(last)

        stop.append(self.hass.bus.async_listen("state_changed", changed, event_filter=callback(lambda data: data["entity_id"] in ids)))
        self._unsubs.append(end)

        def over() -> None:
            end()
            if end in self._unsubs:
                self._unsubs.remove(end)

        self._later(WATCH_FIX_S, over)

    async def _after_check(self) -> None:
        """What was allowed is done; a question that no wall can ask goes to the phones; the AI has its look."""
        for th in list(self.thoughts):
            if th["alone"]:
                await self.act(th, alone=True)
                self.check()
                self._tell()
        empty = next((th for th in self.thoughts if th["kind"] == "empty" and th["action"]), None)
        # Once for each time out. A restart is not a new time out: only somebody at home starts the count again.
        if empty and self.phones and not self.told_phone and not self._phones_rest():
            self.told_phone = empty["key"]
            self._save()
            await self._ask_phones(empty)
        elif self.told_phone and any(p.state == "home" for p in self.hass.states.async_all("person")):
            if self.told_phone not in self.hushed:
                self.unheard = [self.unheard[0] + 1, time.time()]
            self.told_phone = None
            self._save()
            await self._clear_phones()
        # "Tell me if a window is open when nobody is home": no wall can say it, so the phones do.
        for th in self.thoughts if self.phones else []:
            if th["kind"] == "wish" and th.get("away") and th["key"] not in self._phoned:
                from .waiting_words import say

                self._phoned = [*self._phoned, th["key"]][-20:]
                self._save()
                await self._notify({"message": say({"kind": "brain", "thought": th, "things": th["things"]}, self.hass.config.language or "en"), "data": {"tag": f"{TAG}_wish"}})
        if self.ai and self.pro() and not self._looking:
            from .brain_look import look_if_due

            self._looking = True
            try:
                await look_if_due(self)
            finally:
                self._looking = False

    # The phones.

    async def _notify(self, message: dict[str, Any]) -> None:
        from .helper_phone import admin_phones

        for _user, service in await admin_phones(self.hass):
            try:
                await self.hass.services.async_call("notify", service, message, blocking=False)
            except Exception:  # noqa: BLE001 - one phone that fails must not stop the others
                _LOGGER.warning("Studio Sense: could not reach %s", service)

    async def _ask_phones(self, th: dict[str, Any]) -> None:
        title, ask, yes, no, more = PHONE.get((self.hass.config.language or "en").split("-")[0], PHONE["en"])
        names = ", ".join(x["name"] for x in th["things"][:3])
        if len(th["things"]) > 3:
            names = f"{names} {more.format(n=len(th['things']) - 3)}"
        await self._notify({"title": title, "message": ask.format(names=names), "data": {"tag": TAG, "actions": [{"action": P_YES, "title": yes}, {"action": P_NO, "title": no}]}})

    def _phones_rest(self) -> bool:
        """Three questions in a row without an answer are an answer: the phones are left alone for a month."""
        if time.time() - self.unheard[1] > REST_S:
            self.unheard = [0, 0.0]
        return self.unheard[0] >= NO_TO_REST

    async def _clear_phones(self) -> None:
        await self._notify({"message": "clear_notification", "data": {"tag": TAG}})

    async def _pressed(self, event: Event) -> None:
        action = event.data.get("action")
        if action not in (P_YES, P_NO):
            return
        user = await self.hass.auth.async_get_user(event.context.user_id) if event.context.user_id else None
        if user is None or not user.is_admin:
            _LOGGER.warning("Studio Sense: a phone that is not an administrator's answered; ignored")
            return
        self.unheard = [0, 0.0]
        self._save()
        await self._clear_phones()
        # Somebody came home in the meantime: the wall can ask now, and nothing is turned off around them.
        self.check()
        th = next((x for x in self.thoughts if x["kind"] == "empty"), None)
        if th:
            await self.answer(th["key"], "yes" if action == P_YES else "leave")

    # The Studio.

    async def set(self, change: dict[str, Any]) -> None:
        was = self.on
        for k in ("on", "cap", "ai", "phones"):
            if k in change:
                setattr(self, k, change[k])
        if change.get("phones"):
            self.unheard = [0, 0.0]
        if self.cap != "act":
            self.offer = None
        if not self.ai:
            self.look = None
        self._save()
        if self.on and not was:
            self._tell()
            await self.learn()
        elif not self.on:
            self.out_at = None
            self._follow()
        self.check()
        self._tell()

    def forget(self) -> None:
        """Forget every answer. What is normal is read from the history again anyway; what it was taught has its own list."""
        self.trust, self.taught, self.hushed, self.wrong, self.log = {}, {}, {}, {}, []
        self.night = {"day": "", "ids": []}
        self.offer = self.last = self.look = None
        self._save()
        self.check()
        self._tell()


OUTSIDE = re.compile(r"outdoor|outside|garden|yard|porch|driveway|street|patio|deck|terrace|balcony|mailbox|doorbell|garage|front.?door|house|hot.?tub|jardin|garten|terrasse|einfahrt|balkon|jard[ií]n|tuin|oprit", re.I)


async def async_setup(hass: HomeAssistant) -> None:
    brain = Brain(hass)
    await brain.async_load()
    hass.data[BRAIN] = brain
    brain.start()
    for command in (ws_subscribe, ws_answer, ws_allow, ws_undo, ws_set, ws_forget, ws_why, ws_good_night, ws_teach, ws_unwish):
        websocket_api.async_register_command(hass, command)


KEY = vol.All(str, vol.Length(min=1, max=400))


# The walls often use a plain user, so answers are open to every login. How far the brain may go is not.


@websocket_api.websocket_command({vol.Required("type"): "hadash/brain/subscribe"})
@callback
def ws_subscribe(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    brain: Brain = hass.data[BRAIN]

    @callback
    def forward(state: dict[str, Any]) -> None:
        connection.send_message(websocket_api.event_message(msg["id"], state))

    brain._listeners.append(forward)

    @callback
    def unsub() -> None:
        if forward in brain._listeners:
            brain._listeners.remove(forward)

    connection.subscriptions[msg["id"]] = unsub
    connection.send_result(msg["id"])
    forward(brain.state())


@websocket_api.websocket_command({vol.Required("type"): "hadash/brain/answer", vol.Required("key"): KEY, vol.Required("reply"): vol.In(("yes", "leave", "normal", "ok"))})
@websocket_api.async_response
async def ws_answer(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    brain: Brain = hass.data[BRAIN]
    brain.undone = []
    ok = await brain.answer(msg["key"], msg["reply"])
    connection.send_result(msg["id"], {"ok": ok, "left": brain.left(brain.undone)})


@websocket_api.websocket_command({vol.Required("type"): "hadash/brain/allow", vol.Required("matter"): KEY, vol.Required("yes"): bool})
@callback
def ws_allow(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    hass.data[BRAIN].allow(msg["matter"], msg["yes"])
    connection.send_result(msg["id"])


@websocket_api.websocket_command({vol.Required("type"): "hadash/brain/undo"})
@websocket_api.async_response
async def ws_undo(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    connection.send_result(msg["id"], {"ok": await hass.data[BRAIN].undo()})


@websocket_api.websocket_command(
    {vol.Required("type"): "hadash/brain/set", vol.Optional("on"): bool, vol.Optional("cap"): vol.In(CAPS), vol.Optional("ai"): bool, vol.Optional("phones"): bool}
)
@websocket_api.require_admin
@websocket_api.async_response
async def ws_set(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    await hass.data[BRAIN].set({k: msg[k] for k in ("on", "cap", "ai", "phones") if k in msg})
    connection.send_result(msg["id"], hass.data[BRAIN].state())


@websocket_api.websocket_command({vol.Required("type"): "hadash/brain/forget"})
@websocket_api.require_admin
@callback
def ws_forget(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    hass.data[BRAIN].forget()
    connection.send_result(msg["id"])


@websocket_api.websocket_command(
    {vol.Required("type"): "hadash/brain/why", vol.Optional("room", default=""): vol.All(str, vol.Length(max=120)), vol.Optional("area"): vol.Any(None, str), vol.Required("measure"): vol.In(("temperature", "humidity"))}
)
@websocket_api.async_response
async def ws_why(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """"Why is the bedroom cold?" What the room's reading did, and what in the house explains it. ok false: no such room."""
    from .brain_why import why_room

    brain: Brain = hass.data[BRAIN]
    got = await why_room(brain, msg["room"], msg.get("area"), msg["measure"]) if brain.on else None
    connection.send_result(msg["id"], {"ok": got is not None, **(got or {})})


@websocket_api.websocket_command({vol.Required("type"): "hadash/brain/good_night"})
@callback
def ws_good_night(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    brain: Brain = hass.data[BRAIN]
    # A home with its own good night keeps it: the words go on to that.
    mine = any(GOOD_NIGHT.search(str(s.name)) for s in hass.states.async_all(("scene", "script", "automation")))
    on = brain.on and brain.days >= NEED_DAYS and not brain.guests() and not mine and not brain.waking() and bool(brain.learned_at)
    connection.send_result(msg["id"], brain.good_night_answer() if on else {"ok": False, "thought": None})


@websocket_api.websocket_command({vol.Required("type"): "hadash/brain/teach", vol.Required("wish"): wish.WISH})
@callback
def ws_teach(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """A sentence of the family. ok false: the brain is off. wish null: nothing here fits these words."""
    brain: Brain = hass.data[BRAIN]
    on = brain.on and not brain.guests()
    connection.send_result(msg["id"], {"ok": on, "wish": brain.teach(msg["wish"]) if on else None})


@websocket_api.websocket_command({vol.Required("type"): "hadash/brain/unwish", vol.Required("wish"): vol.All(str, vol.Length(min=1, max=40))})
@callback
def ws_unwish(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    brain: Brain = hass.data[BRAIN]
    brain.unwish(msg["wish"])
    brain.check()
    brain._tell()
    connection.send_result(msg["id"])
