"""Tomorrow, played (Pro): what the home has planned for a day, for the film of the day ahead.

The wall plays tomorrow as a short film (renderer lib/dayAhead.ts). The weather comes from the forecast and the
events from the calendars; this file adds what the home itself will do: the automations that start at a clock time
or at sunrise or sunset, on that day.

It never guesses. An automation shows only when it is sure to run: it is on, it starts at a time we can tell for that
day, and every check it makes is about the time, the weekday or the sun. One that also checks a person, a door or a
sensor may or may not run, so it stays out (we only count those). The sentence is the one the home manual writes
(manual.py), without its "At 7:00 AM," start, because the film shows the hour itself.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from typing import Any

import voluptuous as vol
from homeassistant.components import websocket_api
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import config_validation as cv, entity_registry as er
from homeassistant.helpers.sun import get_astral_event_date
from homeassistant.util import dt as dt_util

import re

from .manual import _targets, automation_config, can_read, describe, name_of

WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
# The film has room for a few runs: the rest would be a list, not a story.
MOST = 12


def _clock(value: Any) -> time | None:
    """ "07:30", "07:30:00" -> 07:30. Anything else (a template, an entity) -> None."""
    if not isinstance(value, str) or not value[:1].isdigit():
        return None
    try:
        return cv.time(value)
    except vol.Invalid:
        return None


def _offset(value: Any) -> timedelta:
    if not value:
        return timedelta()
    try:
        return cv.time_period(value)
    except vol.Invalid:
        return timedelta()


def _days(value: Any) -> list[str] | None:
    """A weekday option ("mon" or ["sat", "sun"]); None when there is none."""
    if value is None:
        return None
    days = value if isinstance(value, list) else [value]
    return [str(d).lower()[:3] for d in days]


def _sun(hass: HomeAssistant, event: str, day: date) -> datetime | None:
    at = get_astral_event_date(hass, event, day)
    return dt_util.as_local(at) if at else None


def _starts(hass: HomeAssistant, trigger: dict[str, Any], day: date) -> list[tuple[datetime, str]]:
    """When this trigger fires on that day: (time, "time" | "sunrise" | "sunset"). Empty when it can't be told."""
    kind = trigger.get("trigger") or trigger.get("platform")
    tz = dt_util.get_default_time_zone()
    if kind == "sun":
        event = "sunset" if trigger.get("event") == "sunset" else "sunrise"
        at = _sun(hass, event, day)
        return [(at + _offset(trigger.get("offset")), event)] if at else []
    if kind != "time":
        return []
    days = _days(trigger.get("weekday"))
    if days is not None and WEEKDAYS[day.weekday()] not in days:
        return []
    out: list[tuple[datetime, str]] = []
    ats = trigger.get("at")
    for a in ats if isinstance(ats, list) else [ats]:
        clock = _clock(a)
        if clock is not None:
            out.append((datetime.combine(day, clock, tz), "time"))
            continue
        if not isinstance(a, str) or "." not in a:
            continue
        state = hass.states.get(a)
        if state is None or state.state in ("unknown", "unavailable", ""):
            continue
        if a.startswith("input_datetime."):
            attrs = state.attributes
            if not attrs.get("has_time"):
                continue
            if attrs.get("has_date") and (attrs.get("year"), attrs.get("month"), attrs.get("day")) != (day.year, day.month, day.day):
                continue
            out.append((datetime.combine(day, time(int(attrs.get("hour", 0)), int(attrs.get("minute", 0))), tz), "time"))
        elif state.attributes.get("device_class") == "timestamp":
            at = dt_util.parse_datetime(state.state)
            if at is not None and dt_util.as_local(at).date() == day:
                out.append((dt_util.as_local(at), "time"))
    return out


def _sure(hass: HomeAssistant, condition: Any, at: datetime) -> bool | None:
    """True or False when the check is only about the clock, the weekday or the sun; None when it is about anything
    else (then we can't know if the automation will run)."""
    if not isinstance(condition, dict):
        return None
    if condition.get("enabled") is False:
        return True
    kind = condition.get("condition")
    if kind == "and":
        found = [_sure(hass, c, at) for c in condition.get("conditions", [])]
        return None if None in found else all(found)
    if kind == "time":
        days = _days(condition.get("weekday"))
        if days is not None and WEEKDAYS[at.weekday()] not in days:
            return False
        after, before = condition.get("after"), condition.get("before")
        a, b = _clock(after), _clock(before)
        if (after is not None and a is None) or (before is not None and b is None):
            return None
        now = at.time()
        if a and b and a > b:
            return now >= a or now < b
        return (a is None or now >= a) and (b is None or now < b)
    if kind == "sun":
        ok = True
        for side in ("after", "before"):
            event = condition.get(side)
            if event is None:
                continue
            sun = _sun(hass, "sunset" if event == "sunset" else "sunrise", at.date())
            if sun is None:
                return None
            sun += _offset(condition.get(f"{side}_offset"))
            ok = ok and (at >= sun if side == "after" else at < sun)
        # "after sunset, before sunrise" means the night: either side is enough.
        if condition.get("after") == "sunset" and condition.get("before") == "sunrise":
            sunset = _sun(hass, "sunset", at.date())
            sunrise = _sun(hass, "sunrise", at.date())
            if sunset is None or sunrise is None:
                return None
            return at >= sunset + _offset(condition.get("after_offset")) or at < sunrise + _offset(condition.get("before_offset"))
        return ok
    return None


def _kind(touches: list[str]) -> str:
    domains = {e.split(".")[0] for e in touches}
    for kind, have in (("heat", {"climate", "water_heater"}), ("cover", {"cover"}), ("light", {"light"}),
                       ("lock", {"lock"}), ("clean", {"vacuum", "lawn_mower"}), ("play", {"media_player"})):
        if domains & have:
            return kind
    return "other"


# ---------- Short words for the film ----------

# What a plain call does, in one word the screen turns into its language (lib/dayAheadFacts.ts).
DOES = {
    ("light", "turn_on"): "on", ("light", "turn_off"): "off", ("switch", "turn_on"): "on", ("switch", "turn_off"): "off",
    ("fan", "turn_on"): "on", ("fan", "turn_off"): "off", ("homeassistant", "turn_on"): "on", ("homeassistant", "turn_off"): "off",
    ("cover", "open_cover"): "open", ("cover", "close_cover"): "close", ("lock", "lock"): "lock", ("lock", "unlock"): "unlock",
    ("vacuum", "start"): "clean", ("lawn_mower", "start_mowing"): "clean", ("scene", "turn_on"): "scene",
    ("climate", "set_temperature"): "set", ("climate", "turn_off"): "off", ("water_heater", "turn_off"): "off",
}
SKIP = ("notify", "persistent_notification", "logbook", "system_log", "tts", "input_text", "input_number", "input_select",
        "input_boolean", "input_datetime", "counter", "media_player")


def short_name(hass: HomeAssistant, eid: str) -> str:
    """ "Bedroom Lightstrip" -> "bedroom lightstrip", "canvas 5EC3" -> "canvas", "TV Lights" -> "TV lights"."""
    words = [w for w in name_of(hass, eid).replace("_", " ").split() if not (re.search(r"\d", w) and re.search(r"[a-z]", w, re.I))]
    if words and words[0].lower() == "the":
        words = words[1:]
    out = [w if (w.isupper() and 1 < len(w) <= 4) or "'" in w or "’" in w else w.lower() for w in words]
    return " ".join(out) or name_of(hass, eid).lower()


def _plural(name: str) -> bool:
    last = name.split(" ")[-1].lower()
    return last.endswith("s") and not last.endswith(("ss", "us", "is"))


def say(hass: HomeAssistant, config: dict[str, Any]) -> list[dict[str, Any]] | None:
    """The automation's steps as short parts: {"do", "who", "plural", "n", "domain", "value"}. None when a step is more
    than a plain call (a wait, a choice, a template): then the film uses the manual's sentence."""
    actions = config.get("actions", config.get("action", []))
    actions = actions if isinstance(actions, list) else [actions]
    parts: list[dict[str, Any]] = []
    for a in actions:
        if not isinstance(a, dict) or a.get("enabled") is False:
            continue
        service = str(a.get("action") or a.get("service") or "")
        if "." not in service or "{" in service:
            return None
        domain, verb = service.split(".", 1)
        if domain in SKIP:
            continue
        does = DOES.get((domain, verb))
        if domain == "climate" and verb == "set_hvac_mode":
            mode = str((a.get("data") or {}).get("hvac_mode", ""))
            does = {"heat": "heat", "cool": "cool", "off": "off", "heat_cool": "heat", "auto": "heat"}.get(mode)
        if does is None:
            return None
        eids, _ = _targets(hass, a)
        eids = [e for e in eids if not e.endswith(".unknown_target")]
        if not eids:
            return None
        value = ""
        if does == "set":
            temp = (a.get("data") or {}).get("temperature")
            if not isinstance(temp, (int, float)):
                return None
            value = f"{temp:g}°"
        kinds = {e.split(".")[0] for e in eids}
        part = {"do": does, "domain": next(iter(kinds)) if len(kinds) == 1 else "mixed", "n": len(eids), "value": value}
        if len(eids) <= 2:
            names = [short_name(hass, e) for e in eids]
            part["who"] = names
            part["plural"] = len(names) > 1 or _plural(names[0])
        parts.append(part)
    return parts or None


def plan(hass: HomeAssistant, day: date, user: Any = None) -> dict[str, Any]:
    """The automations that will run on that day, in order, and how many might."""
    quiet = not (user is None or getattr(user, "is_admin", False))
    reg = er.async_get(hass)
    runs: list[dict[str, Any]] = []
    unsure = 0
    for state in hass.states.async_all("automation"):
        if state.state != "on":
            continue
        entry = reg.async_get(state.entity_id)
        if entry is not None and (entry.hidden_by or entry.disabled_by):
            continue
        config = automation_config(hass, state.entity_id)
        if not isinstance(config, dict):
            continue
        triggers = config.get("triggers", config.get("trigger", []))
        triggers = triggers if isinstance(triggers, list) else [triggers]
        conditions = config.get("conditions", config.get("condition", []))
        conditions = conditions if isinstance(conditions, list) else [conditions]
        starts = [s for t in triggers if isinstance(t, dict) and t.get("enabled") is not False for s in _starts(hass, t, day)]
        if not starts:
            continue
        # The sentence without its start: "the window shades open."
        said = describe(hass, {**config, "triggers": [], "conditions": []}, quiet)
        text = said["text"]
        short = say(hass, config)
        if not text or not said["touches"] and "message" not in text:
            continue
        if user is not None and not all(can_read(user, e) for e in said["touches"]):
            continue
        for at, why in sorted(starts):
            found = [_sure(hass, c, at) for c in conditions]
            if None in found:
                unsure += 1
                break
            if not all(found):
                continue
            runs.append({"at": at.isoformat(), "id": state.entity_id, "name": state.name, "text": text,
                         "kind": _kind(said["touches"]), "by": why, "say": short})
    runs.sort(key=lambda r: r["at"])
    return {"day": day.isoformat(), "runs": runs[:MOST], "more": max(0, len(runs) - MOST), "unsure": unsure}


async def async_setup(hass: HomeAssistant) -> None:
    websocket_api.async_register_command(hass, ws_plan)


@websocket_api.websocket_command({vol.Required("type"): "hadash/ahead/plan", vol.Required("day"): cv.date})
@callback
def ws_plan(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    connection.send_result(msg["id"], plan(hass, msg["day"], connection.user))
