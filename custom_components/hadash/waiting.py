"""Waiting for you: notifications that wait until someone asks (Alexa's yellow ring, done our way).

The home already keeps a short list of things worth one sentence (notices.py). A screen says one of them when
someone walks up. When nobody walks up, the notice used to be lost. Now it waits:

1. Every screen shows a soft waiting light while something waits (renderer widgets/WaitingLight.svelte). A tap opens
   the list. The light never makes a sound.
2. "What are my notifications?", "anything new?", "what did I miss?" read the list aloud, from a wall tablet or from
   any Assist device (the HA Voice speaker, a phone). Heard notes leave the list.
3. The HA Voice speaker's light ring glows softly while notes wait (a Studio choice, off by default).
4. Notes tidy themselves: the garage closed, so its note goes. A note of your own can name its reason too.

New things worth a note (Pro): big weather changes, and "while you were out" (the doorbell rang, a package came, a
door opened while nobody was home). Free: updates waiting, and notes from your own automations
(hadash.add_notification).

Everything here is small and plain: notices.py asks [weather_notes], [Away] and [updates_note] in its minute check.
"""

from __future__ import annotations

from datetime import datetime, timedelta
import logging
import re
import time
from typing import Any

from homeassistant.core import Event, HomeAssistant, State, callback
from homeassistant.util import dt as dt_util

_LOGGER = logging.getLogger(__name__)

# Weather: what counts as a big change. In Celsius and km/h; other units are turned into these first.
SWING_C = 8.0
HOT_C = 32.0
WIND_KMH = 50.0
WEATHER_AHEAD_H = 18
WEATHER_ORDER = ("storm", "wind", "snow", "frost", "colder", "warmer", "hot")

# While you were out: only absences of 20 minutes or more, and a door that opens in the 3 minutes before someone is
# home again is the person coming in.
AWAY_MIN_S = 20 * 60
COMING_IN_S = 3 * 60
AWAY_KEEP_S = 12 * 3600
SAME_THING_S = 2 * 60

DOORBELL = re.compile(r"doorbell|door_bell|ding|ring_press|button_press|sonnette|klingel|timbre", re.I)
PACKAGE = re.compile(r"package_(delivered|stranded|watch|waiting|detected)|parcel|paket|colis|paquete", re.I)
DOOR_CLASSES = ("door", "garage_door", "opening")
OUTSIDE_DOOR = re.compile(r"front|back|main|entry|entrance|porch|patio|deck|garage|side|yard|garden|terrace|balcony|outside|exterior|vorne|eingang|haust|entr[ée]e|principal|puerta", re.I)

# The HA Voice speaker's light ring (ESPHome "LED Ring"); other ESPHome voice satellites often name it the same way.
RING = re.compile(r"^light\.[a-z0-9_]*(voice|satellite|assist)[a-z0-9_]*(led_ring|_ring)$")
RING_COLOR = (255, 166, 48)


def _c(value: Any, unit: str | None) -> float | None:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    return (v - 32) * 5 / 9 if unit and "F" in unit else v


def _kmh(value: Any, unit: str | None) -> float | None:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    u = (unit or "km/h").lower()
    if "mph" in u or "mi" in u:
        return v * 1.609
    if "m/s" in u:
        return v * 3.6
    if "kn" in u:
        return v * 1.852
    return v


def _when(f: dict[str, Any]) -> datetime | None:
    try:
        when = dt_util.parse_datetime(str(f.get("datetime")))
    except (TypeError, ValueError):
        return None
    return dt_util.as_local(when) if when else None


def weather_notes(now: datetime, hourly: list[dict[str, Any]], daily: list[dict[str, Any]], units: dict[str, Any], current: str | None, temp_now: Any) -> list[dict[str, Any]]:
    """Big weather changes worth a note, the most pressing first, at most two.

    [now] is local time. Each note is {"type": ..., plus what its sentence needs}: "colder"/"warmer" carry "degrees"
    in the user's own unit (in fives, never a long number); "snow", "wind", "storm" carry "at"."""
    tu, wu = units.get("temperature"), units.get("wind_speed")
    out: dict[str, dict[str, Any]] = {}
    t_now = _c(temp_now, tu)
    soon = [(w, f) for f in hourly if (w := _when(f)) is not None and now - timedelta(hours=1) <= w <= now + timedelta(hours=WEATHER_AHEAD_H)]
    cur = str(current or "")
    for w, f in soon:
        cond = str(f.get("condition") or "")
        if "storm" not in out and cond in ("lightning", "lightning-rainy") and "lightning" not in cur:
            out["storm"] = {"type": "storm", "at": w.isoformat()}
        wind = _kmh(f.get("wind_gust_speed") or f.get("wind_speed"), wu)
        if "wind" not in out and wind is not None and wind >= WIND_KMH:
            out["wind"] = {"type": "wind", "at": w.isoformat()}
        if "snow" not in out and cond in ("snowy", "snowy-rainy") and "snow" not in cur:
            out["snow"] = {"type": "snow", "at": w.isoformat()}
    lows = [c for _w, f in soon if (c := _c(f.get("temperature"), tu)) is not None]
    if lows and t_now is not None and t_now >= 3 and min(lows) <= 0:
        out["frost"] = {"type": "frost"}

    today = now.date()
    by_day = {w.date(): f for f in daily if (w := _when(f)) is not None}
    a, b = by_day.get(today), by_day.get(today + timedelta(days=1))
    if a and b:
        hi_a, hi_b = _c(a.get("temperature"), tu), _c(b.get("temperature"), tu)
        if hi_a is not None and hi_b is not None:
            swing = hi_b - hi_a
            if abs(swing) >= SWING_C:
                # In the user's own unit, in fives: "about 10 degrees colder".
                raw = abs(float(b["temperature"]) - float(a["temperature"]))
                degrees = max(5, int(round(raw / 5)) * 5)
                kind = "colder" if swing < 0 else "warmer"
                out[kind] = {"type": kind, "degrees": degrees}
            if hi_b >= HOT_C and hi_a < HOT_C - 2:
                out["hot"] = {"type": "hot"}
    return [out[k] for k in WEATHER_ORDER if k in out][:2]


class Away:
    """While you were out: what happened at the doors while nobody was home, told once someone is back."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self.since: float | None = None
        self.events: list[tuple[str, str, float]] = []
        self.note: dict[str, Any] | None = None
        self._unsub: Any = None
        self._home: bool | None = None

    def start(self) -> None:
        @callback
        def changed(event: Event) -> None:
            self.seen(event.data["entity_id"], event.data.get("old_state"), event.data.get("new_state"))

        self._unsub = self.hass.bus.async_listen("state_changed", changed)

    def stop(self) -> None:
        if self._unsub:
            self._unsub()
            self._unsub = None

    def _anyone_home(self) -> bool | None:
        people = self.hass.states.async_all("person")
        if not people:
            return None
        from .presence import is_home

        return any(is_home(self.hass, p) for p in people)

    @callback
    def seen(self, entity_id: str, old: State | None, new: State | None, now: float | None = None) -> None:
        now = time.time() if now is None else now
        if entity_id.startswith(("person.", "device_tracker.")):
            self.check(now)
            return
        if self.since is None or new is None or old is None or old.state == new.state or new.state in ("unavailable", "unknown"):
            return
        if old.state in ("unavailable", "unknown"):
            return
        kind = self._kind(entity_id, new)
        if kind is None:
            return
        # A doorbell that rings three times in a minute is one visit.
        if any(e[0] == kind and e[1] == entity_id and now - e[2] < SAME_THING_S for e in self.events):
            return
        self.events.append((kind, entity_id, now))
        del self.events[:-50]

    def _kind(self, entity_id: str, s: State) -> str | None:
        domain = entity_id.split(".")[0]
        dc = s.attributes.get("device_class")
        if domain == "event" and (dc == "doorbell" or DOORBELL.search(entity_id)):
            return "ring"
        if domain == "binary_sensor" and s.state == "on":
            if PACKAGE.search(entity_id):
                return "package"
            if dc == "doorbell" or (DOORBELL.search(entity_id) and dc in (None, "occupancy", "sound", "running")):
                return "ring"
            if dc in DOOR_CLASSES and (dc == "garage_door" or OUTSIDE_DOOR.search(entity_id) or OUTSIDE_DOOR.search(str(s.attributes.get("friendly_name", "")))):
                return "door"
        if domain == "cover" and dc in ("garage", "gate") and s.state in ("open", "opening"):
            return "door"
        return None

    @callback
    def check(self, now: float | None = None) -> None:
        now = time.time() if now is None else now
        home = self._anyone_home()
        if home is None:
            return
        if not home and self.since is None:
            self.since, self.events = now, []
        elif home and self.since is not None:
            since, events = self.since, [e for e in self.events if e[0] != "door" or now - e[2] > COMING_IN_S]
            self.since, self.events = None, []
            if now - since >= AWAY_MIN_S and events:
                self.note = self._make(since, now, events)
        if self.note and now - self.note["_at"] > AWAY_KEEP_S:
            self.note = None

    def _make(self, since: float, now: float, events: list[tuple[str, str, float]]) -> dict[str, Any]:
        from .notices import NOTICES

        names = self.hass.data[NOTICES]._name if NOTICES in self.hass.data else (lambda e: e)
        rang = sum(1 for e in events if e[0] == "ring")
        packages = sum(1 for e in events if e[0] == "package")
        doors: list[dict[str, str]] = []
        for kind, entity_id, _t in events:
            if kind == "door" and entity_id not in [d["id"] for d in doors]:
                doors.append({"id": entity_id, "name": names(entity_id)})
        return {"key": f"away:{int(since)}", "kind": "away", "things": doors, "rang": rang, "packages": packages, "hours": round((now - since) / 3600, 1), "_at": now}


def updates_note(hass: HomeAssistant, now: datetime) -> dict[str, Any] | None:
    """Updates waiting, once a week, by their plain names: Home Assistant first."""
    from .notices import NOTICES

    names = hass.data[NOTICES]._name
    things: list[tuple[int, dict[str, str]]] = []
    for s in hass.states.async_all("update"):
        if s.state != "on":
            continue
        name = re.sub(r"\s*(firmware|update|software)\s*$", "", names(s.entity_id), flags=re.I).strip() or names(s.entity_id)
        first = 0 if re.search(r"home assistant (core|operating system|supervisor)", name, re.I) else 1
        things.append((first, {"id": s.entity_id, "name": name}))
    if not things:
        return None
    things.sort(key=lambda x: (x[0], x[1]["name"].lower()))
    week = now.isocalendar()
    return {"key": f"update:{week[0]}-{week[1]}", "kind": "update", "things": [x[1] for x in things]}


class Ring:
    """The HA Voice speaker's light ring glows softly while notes wait, and goes dark when the list is empty.

    Only a ring this code lit is turned off again: when someone changes the ring by hand, it is theirs."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self.lit: dict[str, tuple[int, ...]] = {}

    def rings(self) -> list[str]:
        return [s.entity_id for s in self.hass.states.async_all("light") if RING.match(s.entity_id)]

    @callback
    def update(self, want: bool, night: bool) -> None:
        for entity_id in self.rings():
            s = self.hass.states.get(entity_id)
            if s is None or s.state == "unavailable":
                continue
            ours = entity_id in self.lit
            if ours and (s.state != "on" or tuple(s.attributes.get("rgb_color") or ()) not in ((), self.lit[entity_id])):
                # Someone changed it: it is theirs now.
                self.lit.pop(entity_id, None)
                ours = False
            if want and s.state != "on":
                self.lit[entity_id] = RING_COLOR
                self.hass.async_create_task(
                    self.hass.services.async_call("light", "turn_on", {"entity_id": entity_id, "rgb_color": list(RING_COLOR), "brightness_pct": 12 if night else 35}, blocking=False)
                )
            elif not want and ours:
                self.lit.pop(entity_id, None)
                self.hass.async_create_task(self.hass.services.async_call("light", "turn_off", {"entity_id": entity_id}, blocking=False))

    def off(self) -> None:
        for entity_id in list(self.lit):
            self.hass.async_create_task(self.hass.services.async_call("light", "turn_off", {"entity_id": entity_id}, blocking=False))
        self.lit.clear()
