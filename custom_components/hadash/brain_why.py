"""Studio Sense, "why is the bedroom cold?": the room's own reading over the last hours, and what in the house explains it.

No AI and no guess. It says what it can see: a window that is open and since when, how much the room changed since then,
what the heating does, and how cold it is outside. When nothing explains it, it says so.
"""

from __future__ import annotations

from datetime import timedelta
import re
import time
from typing import TYPE_CHECKING, Any

from homeassistant.core import State
from homeassistant.helpers import area_registry as ar, entity_registry as er
from homeassistant.util import dt as dt_util

from . import brain_learn as learn

if TYPE_CHECKING:
    from .brain import Brain

BACK = timedelta(hours=6)
# A door inside the house explains nothing; one to the outside does.
OUT_DOOR = re.compile(r"front|back|patio|balcon|deck|terra|garden|entr|porch|main|slid|haust|jard[ií]n|tuin|voordeur|garage", re.I)
# Not the air of the room.
NOT_AIR = re.compile(r"fridge|freezer|oven|water|floor|dew|feels|target|setpoint|outdoor|outside|battery|cpu|kuhl|gefrier|refrig|congel|koel|vries", re.I)
ON_WALL = re.compile(r"door|window|motion|radar|leak|contact|fenster|\bt[uü]r|fen[eê]tre|porte|ventana|puerta|raam|deur", re.I)
# A change worth a word: degrees (Celsius), points of humidity.
STEP = {"temperature": 0.8, "humidity": 5.0}


def _number(s: State | str | None) -> float | None:
    return learn.number(s.state if isinstance(s, State) else s)


def turn(rows: list[tuple[float, float]], value: float, step: float) -> dict[str, float] | None:
    """The change that led to now: how much, and since when. The last moment it was still near its highest (or lowest).

    None when the room did not move by a step."""
    if not rows:
        return None
    top, low = max(v for _, v in rows), min(v for _, v in rows)
    far = top if top - value >= value - low else low
    by = value - far
    if abs(by) < step:
        return None
    since = max(t for t, v in rows if abs(v - far) <= 0.15 * abs(by))
    return {"by": round(by, 1), "since": since}


def at_time(rows: list[tuple[float, float]], t: float) -> float | None:
    """The reading at that moment: the last one before it."""
    before = [v for a, v in rows if a <= t]
    return before[-1] if before else None


def _sensor(brain: Brain, area: str, measure: str) -> State | None:
    reg = er.async_get(brain.hass)
    found = []
    for s in brain.hass.states.async_all("sensor"):
        entry = reg.async_get(s.entity_id)
        if s.attributes.get("device_class") != measure or _number(s) is None or brain._area_id(s.entity_id) != area:
            continue
        if NOT_AIR.search(re.sub(r"indoor.?outdoor", "", f"{s.entity_id} {s.name}", flags=re.I)) or (entry is not None and (entry.entity_category or entry.hidden_by)):
            continue
        found.append(s)
    room = ar.async_get(brain.hass).async_get_area(area)
    name = room.name.lower() if room else ""
    # The room's own thermometer first ("Bedroom Temperature" and not "Bathroom (Mama) Temperature"), and a door, a
    # window or a motion sensor last: they measure the wall they hang on.
    return min(found, key=lambda s: (bool(ON_WALL.search(str(s.name))), not str(s.name).lower().startswith(name), s.entity_id not in brain.ranges, len(s.entity_id)), default=None)


async def why_room(brain: Brain, said: str, area: str | None, measure: str) -> dict[str, Any] | None:
    from .habits import HABITS
    from .manual import find_area

    hass = brain.hass
    # A room that was named and is not in this home: not our question.
    area = find_area(hass, said) if said.strip() else area
    room = ar.async_get(hass).async_get_area(area) if area else None
    if room is None or area is None:
        return None
    climates = hass.states.async_all("climate")
    climate = next((c for c in climates if brain._area_id(c.entity_id) == area), climates[0] if len(climates) == 1 else None)
    s = _sensor(brain, area, measure)
    if s is None:
        return None
    value = _number(s)
    assert value is not None
    f = 1.8 if s.attributes.get("unit_of_measurement") == "°F" else 1.0
    step = STEP[measure] * (f if measure == "temperature" else 1)
    rows: list[tuple[float, float]] = []
    habits = hass.data.get(HABITS)
    if habits is not None:
        got = await habits._read([s.entity_id], dt_util.utcnow() - BACK)
        rows = [(c.at, v) for c in got.get(s.entity_id, []) if (v := _number(c.state)) is not None]
    now = time.time()
    out: dict[str, Any] = {"room": room.name, "area": area, "measure": measure, "value": round(value, 1), "change": turn(rows, value, step)}

    opened = []
    for eid, state in ((x.entity_id, x) for x in hass.states.async_all("binary_sensor")):
        kind = state.attributes.get("device_class")
        if state.state != "on" or kind not in ("window", "door", "opening") or brain._area_id(eid) != area:
            continue
        if kind == "door" and not OUT_DOOR.search(f"{eid} {state.name}"):
            continue
        since = brain._since(state)
        if now - since >= 120:
            opened.append((since, eid))
    if opened:
        since, _eid = min(opened)
        then = at_time(rows, since)
        by = round(value - then, 1) if then is not None else None
        out["open"] = {"things": [brain.thing(e) for _s, e in sorted(opened)], "since": since, "by": by if by is not None and abs(by) >= step / 2 else None}
    if climate is not None and measure == "temperature":
        doing = climate.attributes.get("hvac_action")
        out["heat"] = {"doing": "off" if climate.state == "off" else doing if doing in ("heating", "cooling") else "idle", "want": _number(climate.attributes.get("temperature"))}
    outside = brain._outside()
    if outside is not None and measure == "temperature":
        out["outside"] = round(outside)
    normal = brain.ranges.get(s.entity_id)
    if normal:
        out["normal"] = normal["low"] <= value <= normal["high"]
    return out
