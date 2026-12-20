"""How this home works: the home's own manual, written from Home Assistant, in plain words.

Every smart home has one person who knows how it works. This file lets the house explain itself to everyone
else, with no setup and no AI:

1. Each automation becomes one plain sentence ("When the front door opens after dark, the hallway light turns
   on."). The sentence is built from the automation itself, so it is always up to date. An automation that is too
   complex for a clean sentence gets an honest short summary ("It does different things depending on the moment.
   It can change the hallway light and the porch light."), never a wrong one.
2. "Why did the hallway light turn on?" The last change of the device, who or what made it, and, when it was an
   automation, its sentence.
3. "How do I make the living room warmer?" The one control to use, in the room that was said or the screen's own.
4. The manual itself, for an audience: everyone at home, a guest, a sitter, or the new owners (the handover guide,
   which also lists each room's devices and the services the home uses). The owner can add notes (the Wi-Fi, where
   the keys are, who to call) for each audience.

Rule (Radu, 16 Dec 2026): for someone who has no idea about smart homes. We understand the details; we explain
them very simply. No entity ids, no service names, no YAML words ever reach the person.

Free: the sentences, Why, How do I and the manual for the family. Pro: the guest and sitter tours, the handover
guide and the voice answers on the wall (voice on the wall is Pro already).
"""

from __future__ import annotations

import logging
import re
import secrets
import time
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

import voluptuous as vol

from homeassistant.components import websocket_api
from homeassistant.core import HomeAssistant, State, callback
from homeassistant.helpers import area_registry as ar, device_registry as dr, entity_registry as er
from homeassistant.auth.models import User
from homeassistant.auth.permissions.const import POLICY_READ
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import DOMAIN, PRO, STORAGE_VERSION

_LOGGER = logging.getLogger(__name__)

MANUAL = "hadash_manual"
STORAGE_KEY = "hadash.manual"
AUDIENCES = ("family", "guest", "sitter", "handover")
PRO_AUDIENCES = ("guest", "sitter", "handover")
MAX_NOTES = 40
MAX_NOTE = 600
# How far back "why" looks.
WHY_HOURS = 48

# What each audience is shown. A guest never sees locks, the alarm, cameras or the house's own rules about them.
SHOWN = {
    "guest": {"light", "climate", "cover", "fan", "media_player", "scene", "humidifier", "water_heater"},
    "sitter": {"light", "climate", "cover", "fan", "media_player", "scene", "lock", "alarm_control_panel", "humidifier",
               "water_heater", "vacuum"},
}
# What a guest's or a sitter's guide never tells, even when it only starts or checks a rule:
# who is home, where the phones are, the cameras, and for a guest the locks and the alarm.
PRIVATE = {
    "guest": {"lock", "alarm_control_panel", "person", "device_tracker", "camera"},
    "sitter": {"person", "device_tracker", "camera"},
}
# A guest's or a sitter's guide shows a rule only when every part of it is of a kind below (and its devices
# are of the kinds the guide shows): anything new or unknown stays out.
SAFE_TRIGGERS = {"state", "numeric_state", "time", "time_pattern", "sun", "homeassistant", "device"}
SAFE_CONDITIONS = {"state", "numeric_state", "time", "sun", "and", "or", "not", "trigger", "device"}
# Helpers (input_boolean "nobody home", ...) are left out: their names can tell who is away.
SAFE_PLACES = {"sensor", "binary_sensor", "sun", "weather", "switch", "notify", "tts", "persistent_notification", "homeassistant"}
# Sensors that tell about the locks or who is home.
PRIVATE_SENSORS = {"lock", "presence"}
# Step keys that are no device and no change.
PLAIN_KEYS = {"alias", "enabled", "continue_on_error", "id", "variables", "delay", "stop", "data", "target", "for",
              "to", "from", "at", "weekday", "after", "before", "after_offset", "before_offset", "above", "below",
              "attribute", "type", "subtype", "event", "offset", "hours", "minutes", "seconds", "response_variable",
              "metadata", "mode", "max", "description", "trigger", "platform", "condition", "action", "service",
              "entity_id", "device_id", "area_id", "domain", "state", "count", "timeout", "triggers", "conditions",
              "actions", "if", "then", "else", "choose", "default", "sequence", "parallel", "repeat", "while", "until",
              "wait_for_trigger", "message", "title", "scene", "brightness_pct", "temperature", "position", "option",
              "not_from", "not_to", "continue_on_timeout", "options"}


def parts(hass: HomeAssistant, config: Any) -> set[str]:
    """Every kind of thing a rule starts on, checks or changes: "lock", "binary_sensor:lock", "trigger:calendar",
    "template", "step:event", ... Registry ids, devices and areas are turned into what they are."""
    reg = er.async_get(hass)
    found: set[str] = set()

    def _device_kinds(device_id: str | None) -> set[str]:
        """A battery sensor of a lock is about the lock; a phone's sensors are about where someone is."""
        if not device_id:
            return set()
        entries = er.async_entries_for_device(reg, device_id)
        kinds = {e.domain for e in entries} & {"lock", "alarm_control_panel", "device_tracker", "person", "camera"}
        # A phone: its sensors come from the companion app. (The entities' own platform: no deprecated device fields.)
        if any(e.platform == "mobile_app" for e in entries):
            kinds.add("device_tracker")
        return kinds

    def entity(value: Any) -> None:
        for raw in _ids(value):
            eid = er.async_resolve_entity_id(reg, raw) or raw
            if "." not in eid:
                found.add("unknown")
                continue
            domain = eid.split(".")[0]
            found.add(domain)
            reg_entry = reg.async_get(eid)
            found.update(_device_kinds(reg_entry.device_id if reg_entry else None))
            if domain == "binary_sensor":
                state = hass.states.get(eid)
                entry = reg.async_get(eid)
                cls = (state.attributes.get("device_class") if state else None) or (
                    entry.device_class or entry.original_device_class if entry else None)
                found.add(f"binary_sensor:{cls}")

    def walk(node: Any) -> None:
        if isinstance(node, list):
            for item in node:
                walk(item)
            return
        if not isinstance(node, dict):
            return
        for key in ("value_template", "wait_template"):
            if key in node:
                found.add("template")
        kind = node.get("trigger", node.get("platform")) if "condition" not in node else None
        if isinstance(kind, str):
            found.add(f"trigger:{kind}")
        cond = node.get("condition")
        if isinstance(cond, str):
            found.add(f"condition:{cond}")
        for key in ("action", "service"):
            value = node.get(key)
            if isinstance(value, str) and "." in value:
                found.add(value.split(".")[0])
            elif isinstance(value, str):
                found.add("template" if "{" in value else "unknown")
        if "event" in node and "trigger" not in node and "platform" not in node:
            found.add("step:event")
        if isinstance(node.get("domain"), str):
            found.add(node["domain"])
        if "entity_id" in node:
            entity(node["entity_id"])
        if "scene" in node:
            entity(node["scene"])
        for device_id in _ids(node.get("device_id")):
            domains = {e.domain for e in er.async_entries_for_device(reg, device_id)}
            found.update(domains or {"unknown"})
            found.update(_device_kinds(device_id))
        for target in (node.get("target"), node.get("data")):
            if not isinstance(target, dict):
                continue
            act = str(node.get("action") or node.get("service") or "")
            for eid in _in_places(hass, _ids(target.get("area_id")), [], act.split(".")[0] if "." in act else ""):
                entity(eid)
            if "entity_id" in target:
                entity(target["entity_id"])
            for device_id in _ids(target.get("device_id")):
                found.update({e.domain for e in er.async_entries_for_device(reg, device_id)} or {"unknown"})
                found.update(_device_kinds(device_id))
        for key, value in node.items():
            if key in ("target", "data", "metadata", "variables"):
                continue
            if key not in PLAIN_KEYS:
                found.add(f"key:{key}")
            if isinstance(value, (dict, list)):
                walk(value)

    if isinstance(config, dict):
        for key in ("triggers", "trigger", "conditions", "condition", "actions", "action"):
            walk(config.get(key))
    return found


def safe_for(audience: str, found: set[str]) -> bool:
    """A rule may be in a guest's or a sitter's guide: every part is of a kind that guide may tell."""
    shown = SHOWN.get(audience)
    if shown is None:
        return True
    private = PRIVATE.get(audience, set())
    for part in found:
        kind, _, rest = part.partition(":")
        if part in ("unknown", "template") or kind in ("step", "key"):
            return False
        if kind == "trigger":
            if rest not in SAFE_TRIGGERS:
                return False
            continue
        if kind == "condition":
            if rest not in SAFE_CONDITIONS:
                return False
            continue
        if kind == "binary_sensor" and rest:
            if rest in PRIVATE_SENSORS:
                return False
            continue
        if part in private or (part not in shown and part not in SAFE_PLACES):
            return False
    return True


# Safety devices a guest is told about: the ones that mean "leave the house".
GUEST_SAFETY = ("smoke", "carbon_monoxide", "gas")
# Integrations that are part of Home Assistant itself, not services the new owners need.
NOT_SERVICES = {"sun", "backup", "hassio", "go2rtc", "radio_browser", "google_translate", "shopping_list", "met",
                "analytics", "cloud", "onboarding", "default_config", "homeassistant", "persistent_notification"}
# What can be used from a screen, in the order a room lists it.
CONTROLS = ("light", "climate", "cover", "fan", "media_player", "lock", "alarm_control_panel", "vacuum", "humidifier",
            "water_heater", "switch", "scene")
# Safety devices: the manual says what to do when one of them goes off.
SAFETY_CLASSES = ("smoke", "carbon_monoxide", "gas", "moisture", "safety")


def plain(value: str) -> str:
    from .voice import plain as _plain

    return _plain(value)


# ---------- Names ----------


def _state(hass: HomeAssistant, eid: str) -> State | None:
    return hass.states.get(eid) if isinstance(eid, str) else None


def name_of(hass: HomeAssistant, eid: str) -> str:
    """The name the family sees, never the id: "Hallway light", else the id's words ("hallway light")."""
    state = _state(hass, eid)
    if state is not None and state.name and state.name != eid:
        return str(state.name)
    tail = eid.split(".", 1)[-1] if isinstance(eid, str) else str(eid)
    return tail.replace("_", " ").strip().capitalize() or "a device"


def the(hass: HomeAssistant, eid: str) -> str:
    """The name as said in a sentence: "the hallway light", "Angela", "Radu's iPhone"."""
    name = name_of(hass, eid)
    if eid.split(".")[0] in ("person", "zone"):
        return name
    first = name.split(" ")[0]
    # A person's thing, a brand in capitals or a name with a number stays as written, without "the".
    if "'" in first or "’" in first or any(c.isdigit() for c in first) or (first.isupper() and len(first) > 1):
        return name
    # "Bed Light" stays "the Bed Light": a name that capitalises its other words is kept as written.
    if (len(name) > 1 and name[1].isupper()) or any(w[:1].isupper() for w in name.split(" ")[1:]):
        return "the " + name
    return "the " + name[0].lower() + name[1:]


def _cap(text: str) -> str:
    return text[:1].upper() + text[1:] if text else text


def _join(items: list[str], word: str = "and") -> str:
    items = [i for i in items if i]
    if len(items) <= 1:
        return "".join(items)
    return ", ".join(items[:-1]) + f" {word} " + items[-1]


def _ids(value: Any) -> list[str]:
    if isinstance(value, str):
        return [v.strip() for v in value.split(",") if v.strip()]
    if isinstance(value, list):
        return [v for v in value if isinstance(v, str)]
    return []


def _many(hass: HomeAssistant, eids: list[str], word: str = "and") -> str:
    return _join([the(hass, e) for e in eids], word)


def _area_name(hass: HomeAssistant, area_id: str) -> str:
    area = ar.async_get(hass).async_get_area(area_id)
    return area.name if area else area_id.replace("_", " ")


def _device_name(hass: HomeAssistant, device_id: str) -> str:
    device = dr.async_get(hass).async_get(device_id)
    return (device.name_by_user or device.name) if device else "a device"


def area_of(hass: HomeAssistant, eid: str) -> str | None:
    entry = er.async_get(hass).async_get(eid)
    if entry is None:
        return None
    if entry.area_id:
        return entry.area_id
    device = dr.async_get(hass).async_get(entry.device_id) if entry.device_id else None
    return device.area_id if device else None


# ---------- Times ----------


def clock(value: Any) -> str:
    """ "07:00:00" -> "7:00 AM"; "22:30" -> "10:30 PM"."""
    m = re.match(r"^(\d{1,2}):(\d{2})", str(value))
    if not m:
        return str(value)
    h, mi = int(m.group(1)), int(m.group(2))
    return f"{(h % 12) or 12}:{mi:02d} {'AM' if h < 12 else 'PM'}"


def duration(value: Any) -> str:
    """5 minutes, 1 hour and 30 minutes, 30 seconds: from seconds, "00:05:00" or {"minutes": 5}."""
    seconds = 0.0
    if isinstance(value, (int, float)):
        seconds = float(value)
    elif isinstance(value, str):
        parts = [p for p in value.split(":") if p.strip()]
        try:
            nums = [float(p) for p in parts]
        except ValueError:
            return "a while"
        while len(nums) < 3:
            nums.insert(0, 0.0)
        seconds = nums[-3] * 3600 + nums[-2] * 60 + nums[-1]
    elif isinstance(value, dict):
        try:
            seconds = (float(value.get("days", 0)) * 86400 + float(value.get("hours", 0)) * 3600
                       + float(value.get("minutes", 0)) * 60 + float(value.get("seconds", 0)))
        except (TypeError, ValueError):
            return "a while"
    elif isinstance(value, timedelta):
        seconds = value.total_seconds()
    else:
        return "a while"
    seconds = int(round(seconds))
    if seconds <= 0:
        return "a moment"
    h, rest = divmod(seconds, 3600)
    m, s = divmod(rest, 60)
    out = []
    if h:
        out.append(f"{h} hour" + ("s" if h > 1 else ""))
    if m:
        out.append(f"{m} minute" + ("s" if m > 1 else ""))
    if s and not h:
        out.append(f"{s} second" + ("s" if s > 1 else ""))
    return _join(out)


WEEKDAYS = {"mon": "Monday", "tue": "Tuesday", "wed": "Wednesday", "thu": "Thursday", "fri": "Friday", "sat": "Saturday",
            "sun": "Sunday"}


def days(value: Any) -> str:
    got = _ids(value)
    if set(got) == {"mon", "tue", "wed", "thu", "fri"}:
        return "on weekdays"
    if set(got) == {"sat", "sun"}:
        return "on weekends"
    if len(got) == 7 or not got:
        return ""
    return "on " + _join([WEEKDAYS.get(d, d) + "s" for d in got])


# ---------- What a device does, in words ----------

OPENINGS = {"door", "window", "garage_door", "opening", "garage"}
PRESENCE = {"motion", "occupancy", "presence"}
BINARY_ON = {
    "moisture": ("finds water", "is dry again", "finds water", "is dry"),
    "smoke": ("smells smoke", "is clear again", "smells smoke", "is clear"),
    "carbon_monoxide": ("senses carbon monoxide", "is clear again", "senses carbon monoxide", "is clear"),
    "gas": ("smells gas", "is clear again", "smells gas", "is clear"),
    "sound": ("hears a sound", "is quiet again", "hears a sound", "is quiet"),
    "vibration": ("feels a shake", "is still again", "feels a shake", "is still"),
    "plug": ("is plugged in", "is unplugged", "is plugged in", "is unplugged"),
    "power": ("gets power", "loses power", "has power", "has no power"),
    "battery": ("runs low", "is charged again", "is low", "is fine"),
    "problem": ("has a problem", "is fine again", "has a problem", "is fine"),
    "connectivity": ("comes online", "goes offline", "is online", "is offline"),
    "running": ("starts", "stops", "runs", "is stopped"),
    "light": ("sees light", "sees darkness", "sees light", "is dark"),
}
ALARM = {
    "armed_away": ("is armed for when everyone is out", "is armed for when everyone is out"),
    "armed_home": ("is armed with people at home", "is armed with people at home"),
    "armed_night": ("is armed for the night", "is armed for the night"),
    "armed_vacation": ("is armed for a holiday", "is armed for a holiday"),
    "disarmed": ("is turned off", "is off"),
    "triggered": ("goes off", "is going off"),
    "arming": ("starts to arm", "is arming"),
    "pending": ("is about to go off", "is about to go off"),
}


def _cls(hass: HomeAssistant, eid: str) -> str:
    state = _state(hass, eid)
    return str(state.attributes.get("device_class") or "") if state else ""


def becomes(hass: HomeAssistant, eid: str, to: Any) -> str:
    """The verb for a change: "opens", "turns on", "comes home". to: the new state, or None for any change."""
    domain = eid.split(".")[0]
    cls = _cls(hass, eid)
    to = None if to is None else str(to)
    if eid == "sun.sun":
        return {"above_horizon": "rises", "below_horizon": "sets"}.get(to or "", "moves")
    if domain == "binary_sensor":
        if cls in OPENINGS or (not cls and re.search(r"door|window|gate", eid)):
            return {"on": "opens", "off": "closes"}.get(to or "", "opens or closes")
        if cls in PRESENCE:
            return {"on": "sees someone", "off": "sees no one for a while"}.get(to or "", "sees someone come or go")
        if cls == "lock":
            return {"on": "unlocks", "off": "locks"}.get(to or "", "locks or unlocks")
        if cls in BINARY_ON:
            on, off, _a, _b = BINARY_ON[cls]
            return {"on": on, "off": off}.get(to or "", "changes")
        return {"on": "turns on", "off": "turns off"}.get(to or "", "changes")
    if domain in ("person", "device_tracker"):
        if to == "home":
            return "comes home"
        if to == "not_home":
            return "leaves home"
        if to:
            return f"arrives at {to}"
        return "comes or goes"
    if domain == "cover":
        return {"open": "opens", "closed": "closes", "opening": "starts to open", "closing": "starts to close"}.get(to or "", "moves")
    if domain == "lock":
        return {"locked": "locks", "unlocked": "unlocks", "jammed": "gets stuck", "open": "opens"}.get(to or "", "locks or unlocks")
    if domain == "media_player":
        return {"playing": "starts playing", "paused": "pauses", "off": "turns off", "idle": "stops", "on": "turns on",
                "standby": "goes to sleep"}.get(to or "", "changes what it plays")
    if domain == "alarm_control_panel":
        return ALARM.get(to or "", ("changes", ""))[0]
    if domain == "climate":
        return {"heat": "switches to heating", "cool": "switches to cooling", "off": "turns off", "auto": "switches to auto",
                "heat_cool": "switches to auto", "fan_only": "switches to fan only", "dry": "switches to drying"}.get(to or "", "changes")
    if domain == "vacuum":
        return {"cleaning": "starts cleaning", "docked": "goes back to its base", "returning": "heads back to its base",
                "error": "gets stuck", "paused": "pauses"}.get(to or "", "changes")
    if domain in ("input_select", "select"):
        return f"is set to “{to}”" if to else "is changed"
    if domain in ("sensor", "input_number", "number", "input_text", "weather"):
        return f"changes to {to}" if to else "changes"
    if domain in ("button", "input_button"):
        return "is pressed"
    if domain == "event":
        return "fires"
    if domain == "update":
        return {"on": "has an update ready"}.get(to or "", "changes")
    return {"on": "turns on", "off": "turns off", "unavailable": "stops answering"}.get(to or "", "changes")


def is_now(hass: HomeAssistant, eid: str, state: Any) -> str:
    """The same as a state to check: "is open", "is home", "is armed for the night"."""
    domain = eid.split(".")[0]
    cls = _cls(hass, eid)
    s = str(state)
    if domain == "binary_sensor":
        if cls in OPENINGS or (not cls and re.search(r"door|window|gate", eid)):
            return {"on": "is open", "off": "is closed"}.get(s, f"is {s}")
        if cls in PRESENCE:
            return {"on": "sees someone", "off": "sees no one"}.get(s, f"is {s}")
        if cls == "lock":
            return {"on": "is unlocked", "off": "is locked"}.get(s, f"is {s}")
        if cls in BINARY_ON:
            _a, _b, on, off = BINARY_ON[cls]
            return {"on": on, "off": off}.get(s, f"is {s}")
    if domain in ("person", "device_tracker"):
        return {"home": "is home", "not_home": "is away"}.get(s, f"is at {s}")
    if domain == "alarm_control_panel":
        return ALARM.get(s, ("", f"is {s.replace('_', ' ')}"))[1]
    if domain == "media_player":
        return {"playing": "is playing", "paused": "is paused", "off": "is off", "idle": "is on but quiet"}.get(s, f"is {s}")
    if domain == "sun":
        return {"below_horizon": "is down", "above_horizon": "is up"}.get(s, f"is {s}")
    if domain == "climate":
        return {"heat": "is heating", "cool": "is cooling", "off": "is off"}.get(s, f"is set to {s.replace('_', ' ')}")
    return f"is {s.replace('_', ' ')}"


PAST = {
    "turns on": "turned on", "turns off": "turned off", "opens": "opened", "closes": "closed", "locks": "locked",
    "unlocks": "unlocked", "starts playing": "started playing", "pauses": "paused", "stops": "stopped",
    "goes to sleep": "went to sleep", "comes home": "came home", "leaves home": "left home",
    "starts cleaning": "started cleaning", "goes back to its base": "went back to its base", "gets stuck": "got stuck",
    "goes off": "went off", "is turned off": "was turned off", "starts to open": "started to open",
    "starts to close": "started to close", "sees someone": "saw someone", "sees no one for a while": "saw no one for a while",
    "switches to heating": "switched to heating", "switches to cooling": "switched to cooling", "switches to auto": "switched to auto",
    "stops answering": "stopped answering", "changes": "changed",
}


def past(verb: str) -> str:
    if verb in PAST:
        return PAST[verb]
    if verb.startswith("is "):
        return "was " + verb[3:]
    if verb.startswith("changes to "):
        return "changed to " + verb[11:]
    if verb.startswith("arrives at "):
        return "arrived at " + verb[11:]
    head, _, rest = verb.partition(" ")
    if head.endswith("s"):
        head = head[:-1] + ("d" if head[:-1].endswith("e") else "ed")
    return (head + " " + rest).strip()


# ---------- Triggers ----------


class Words:
    """What a sentence is built from, and whether it says everything (clear) or only a summary."""

    def __init__(self, quiet: bool = False) -> None:
        self.clear = True
        self.touches: list[str] = []
        self.watches: list[str] = []
        # The devices its conditions look at.
        self.checks: list[str] = []
        # quiet: for a guest, a sitter or a login that is not an administrator: no message text, no phone names.
        self.quiet = quiet


def _offset(value: Any) -> str:
    if not value:
        return ""
    text = str(value)
    sign = "before" if text.startswith("-") else "after"
    d = duration(text.lstrip("+-"))
    return f"{d} {sign}" if d not in ("a moment", "a while") else ""


def trigger_words(hass: HomeAssistant, t: dict[str, Any], w: Words) -> str:
    kind = t.get("trigger") or t.get("platform")
    if kind == "state":
        eids = _ids(t.get("entity_id"))
        w.watches += eids
        if not eids:
            w.clear = False
            return "when something changes"
        to = t.get("to")
        if isinstance(to, list):
            to = to[0] if len(to) == 1 else None
        if to is None and t.get("from") is not None and not t.get("attribute"):
            frm = t.get("from")
            frm = frm[0] if isinstance(frm, list) and frm else frm
            verb = {"on": "turns off", "off": "turns on", "home": "leaves home", "not_home": "comes home",
                    "open": "closes", "closed": "opens", "locked": "unlocks", "unlocked": "locks"}.get(str(frm), "changes")
            if eids[0].startswith("binary_sensor."):
                verb = becomes(hass, eids[0], "off" if str(frm) == "on" else "on" if str(frm) == "off" else None)
        else:
            verb = becomes(hass, eids[0], to)
        if t.get("attribute"):
            verb = "changes"
        who = _many(hass, eids, "or")
        if t.get("for"):
            stay = is_now(hass, eids[0], to) if to is not None else "stays the same"
            if stay.startswith("sees no one"):
                return f"when {who} has seen no one for {duration(t['for'])}"
            return f"when {who} {stay.replace('is ', 'has been ', 1) if stay.startswith('is ') else stay} for {duration(t['for'])}"
        return f"when {who} {verb}"
    if kind == "numeric_state":
        eids = _ids(t.get("entity_id"))
        w.watches += eids
        who = _many(hass, eids, "or") or "a reading"
        unit = ""
        if eids:
            state = _state(hass, eids[0])
            unit = str(state.attributes.get("unit_of_measurement") or "") if state else ""
        what = f"{who}" if not t.get("attribute") else f"{who}"
        above, below = t.get("above"), t.get("below")
        if isinstance(above, str) or isinstance(below, str):
            w.clear = False
            return f"when {what} goes past a set level"
        stay = f" for {duration(t['for'])}" if t.get("for") else ""
        if above is not None and below is not None:
            return f"when {what} is between {above} and {below}{(' ' + unit) if unit else ''}{stay}"
        if above is not None:
            return f"when {what} {'has been' if stay else 'goes'} above {above}{(' ' + unit) if unit else ''}{stay}"
        if below is not None:
            return f"when {what} {'has been' if stay else 'drops'} below {below}{(' ' + unit) if unit else ''}{stay}"
        return f"when {what} changes"
    if kind == "sun":
        event = "sunset" if t.get("event") == "sunset" else "sunrise"
        off = _offset(t.get("offset"))
        return f"{off} {event}" if off else f"at {event}"
    if kind == "time":
        at = t.get("at")
        ats = at if isinstance(at, list) else [at]
        out = []
        for a in ats:
            if isinstance(a, str) and "." in a and not a[0].isdigit():
                out.append(f"at the time set in {the(hass, a)}")
            elif isinstance(a, dict):
                w.clear = False
                out.append("at a set time")
            else:
                out.append(f"at {clock(a)}")
        when = _join(out, "or")
        day = days(t.get("weekday"))
        return f"{when} {day}".strip() if when.startswith("at ") else when
    if kind == "time_pattern":
        h, m, s = t.get("hours"), t.get("minutes"), t.get("seconds")
        for value, unit in ((s, "second"), (m, "minute"), (h, "hour")):
            if isinstance(value, str) and value.startswith("/"):
                n = value[1:]
                return f"every {n} {unit}s" if n != "1" else f"every {unit}"
        if m is not None and h is None:
            return "every hour"
        return "at set times"
    if kind == "homeassistant":
        return "when the home system starts" if t.get("event") == "start" else "when the home system stops"
    if kind == "zone":
        eids = _ids(t.get("entity_id"))
        w.watches += eids
        zone = name_of(hass, t.get("zone", "")) if t.get("zone") else "a place"
        if t.get("zone") == "zone.home":
            zone = "home"
        verb = "arrives at" if t.get("event", "enter") == "enter" else "leaves"
        if zone == "home":
            return f"when {_many(hass, eids, 'or')} {'comes home' if verb == 'arrives at' else 'leaves home'}"
        return f"when {_many(hass, eids, 'or')} {verb} {zone}"
    if kind == "device":
        eid = t.get("entity_id")
        who = the(hass, eid) if isinstance(eid, str) and _state(hass, eid) else ("the " + _device_name(hass, t.get("device_id", "")))
        if isinstance(eid, str):
            w.watches.append(eid)
        typ = str(t.get("type") or "")
        sub = str(t.get("subtype") or "").replace("_", " ")
        if "press" in typ or "click" in typ or "button" in typ:
            return f"when {sub or 'a button'} on {who} is pressed" if sub else f"when {who} is pressed"
        words = {"turned_on": "turns on", "turned_off": "turns off", "opened": "opens", "closed": "closes",
                 "motion": "sees someone", "no_motion": "sees no one for a while", "locked": "locks", "unlocked": "unlocks",
                 "changed_states": "changes", "occupied": "sees someone", "not_occupied": "sees no one"}
        if typ in words:
            return f"when {who} {words[typ]}"
        return f"when {who} {typ.replace('_', ' ') or 'does something'}"
    if kind == "conversation":
        said = _ids(t.get("command")) or ([t["command"]] if isinstance(t.get("command"), str) else [])
        if said:
            return f"when someone says “{said[0].split('[')[0].strip()}”"
        return "when someone says a set sentence"
    if kind == "calendar":
        cal = t.get("entity_id")
        what = "starts" if t.get("event") == "start" else "ends"
        return f"when an event {what} in {the(hass, cal) if isinstance(cal, str) else 'the calendar'}"
    if kind == "tag":
        return "when a tag is scanned"
    if kind == "webhook":
        return "when another app sends a signal"
    if kind == "mqtt":
        w.clear = False
        return "when a device sends a message"
    if kind == "event":
        w.clear = False
        typ = str(t.get("event_type") or "")
        if typ == "mobile_app_notification_action":
            return "when someone answers a message on a phone"
        return "when a signal comes"
    if kind == "template":
        w.clear = False
        return "when a special check becomes true"
    if kind == "persistent_notification":
        return "when a note appears"
    w.clear = False
    return "when something happens"


# ---------- Conditions ----------


def condition_words(hass: HomeAssistant, c: Any, w: Words) -> str:
    if isinstance(c, str):
        w.clear = False
        return "a special check passes"
    if not isinstance(c, dict) or c.get("enabled") is False:
        return ""
    kind = c.get("condition")
    w.checks += _ids(c.get("entity_id"))
    if kind == "state":
        eids = _ids(c.get("entity_id"))
        state = c.get("state")
        states = state if isinstance(state, list) else [state]
        if c.get("attribute") or not eids:
            w.clear = False
            return "a check passes"
        words = _join([is_now(hass, eids[0], s) for s in states if s is not None], "or")
        stay = f" for {duration(c['for'])}" if c.get("for") else ""
        return f"{_many(hass, eids)} {words}{stay}"
    if kind == "numeric_state":
        eids = _ids(c.get("entity_id"))
        who = _many(hass, eids) or "a reading"
        above, below = c.get("above"), c.get("below")
        if isinstance(above, str) or isinstance(below, str):
            w.clear = False
            return f"{who} is past a set level"
        if above is not None and below is not None:
            return f"{who} is between {above} and {below}"
        if above is not None:
            return f"{who} is above {above}"
        if below is not None:
            return f"{who} is below {below}"
        return ""
    if kind == "sun":
        after, before = c.get("after"), c.get("before")
        if after == "sunset" and before == "sunrise":
            return "it is dark"
        if after == "sunrise" and before == "sunset":
            return "it is daytime"
        if after == "sunset":
            return "it is after sunset"
        if before == "sunrise":
            return "it is before sunrise"
        if after == "sunrise":
            return "it is after sunrise"
        if before == "sunset":
            return "it is before sunset"
        return ""
    if kind == "time":
        after, before = c.get("after"), c.get("before")
        day = days(c.get("weekday"))
        part = ""
        if after and before:
            part = f"it is between {clock(after)} and {clock(before)}"
        elif after:
            part = f"it is after {clock(after)}"
        elif before:
            part = f"it is before {clock(before)}"
        if day:
            return f"{part} {day}".strip() if part else f"it is {day[3:]}" if day.startswith("on ") else day
        return part
    if kind == "zone":
        eids = _ids(c.get("entity_id"))
        zone = c.get("zone", "")
        return f"{_many(hass, eids)} {'is home' if zone == 'zone.home' else 'is at ' + name_of(hass, zone)}"
    if kind in ("and", "or"):
        parts = [condition_words(hass, x, w) for x in c.get("conditions", [])]
        return _join([p for p in parts if p], "and" if kind == "and" else "or")
    if kind == "not":
        w.clear = False
        return "a check does not pass"
    if kind == "trigger":
        # Which of its starts it was: the sentence can't say that well, so it is only a summary.
        w.clear = False
        return ""
    w.clear = False
    return "a special check passes"


# ---------- Actions ----------

VERBS = {
    "turn_on": "turns on", "turn_off": "turns off", "toggle": "switches on or off",
    "open_cover": "opens", "close_cover": "closes", "stop_cover": "stops", "toggle_cover": "opens or closes",
    "lock": "locks", "unlock": "unlocks", "open": "opens",
    "media_play": "plays", "media_pause": "pauses", "media_stop": "stops", "media_play_pause": "plays or pauses",
    "media_next_track": "skips to the next song", "volume_mute": "goes quiet", "volume_up": "gets louder",
    "volume_down": "gets quieter", "play_media": "starts playing", "select_source": "changes what it plays",
    "start": "starts cleaning", "return_to_base": "goes back to its base", "pause": "pauses", "stop": "stops",
    "clean_spot": "cleans one spot", "alarm_arm_away": "is armed for when everyone is out",
    "alarm_arm_home": "is armed with people at home", "alarm_arm_night": "is armed for the night",
    "alarm_disarm": "is turned off", "alarm_trigger": "goes off", "snapshot": "takes a picture", "record": "records a video",
    "press": "is pressed", "reload": "reloads", "increment": "counts up", "decrement": "counts down", "reset": "starts over",
    "set_preset_mode": "changes its mode", "oscillate": "turns side to side", "update": "updates",
    "send_command": "gets a command", "install": "installs an update",
}
SILENT = {"logbook", "system_log", "recorder", "logger", "persistent_notification_dismiss"}


def _targets(hass: HomeAssistant, a: dict[str, Any]) -> tuple[list[str], str]:
    """The devices an action touches, and how to say them ("the hallway light", "the lights in the kitchen")."""
    target = a.get("target") if isinstance(a.get("target"), dict) else {}
    data = a.get("data") if isinstance(a.get("data"), dict) else {}
    eids = _ids(target.get("entity_id")) + _ids(data.get("entity_id")) + _ids(a.get("entity_id"))
    eids = [e for e in eids if e != "all"]
    domain = str(a.get("action") or a.get("service") or "").split(".")[0]
    said = []
    if eids:
        said.append(_many(hass, eids))
    for area in _ids(target.get("area_id")) + _ids(data.get("area_id")):
        kind = {"light": "the lights", "cover": "the shades", "fan": "the fans", "media_player": "the speakers",
                "climate": "the heating", "switch": "the switches"}.get(domain, "everything")
        said.append(f"{kind} in the {_area_name(hass, area)}" if not _area_name(hass, area).lower().startswith("the ") else f"{kind} in {_area_name(hass, area)}")
    for device in _ids(target.get("device_id")) + _ids(data.get("device_id")):
        said.append("the " + _device_name(hass, device))
    for floor in _ids(target.get("floor_id")):
        said.append(f"everything on the {floor.replace('_', ' ')}")
    for label in _ids(target.get("label_id")):
        said.append(f"everything marked “{label.replace('_', ' ')}”")
    if "all" in _ids(target.get("entity_id")) + _ids(data.get("entity_id")):
        said.append({"light": "all the lights", "cover": "all the shades", "media_player": "all the speakers"}.get(domain, "everything"))
    # Rooms and devices count as the devices in them, so the guides know what the rule changes.
    more = _in_places(hass, _ids(target.get("area_id")) + _ids(data.get("area_id")),
                      _ids(target.get("device_id")) + _ids(data.get("device_id")), domain)
    return eids + [e for e in more if e not in eids], _join(said)


def _in_places(hass: HomeAssistant, areas: list[str], devices: list[str], domain: str = "") -> list[str]:
    """The entities in some rooms and devices; only those of the action's own kind when it has one (light.turn_on)."""
    if not areas and not devices:
        return []
    reg = er.async_get(hass)
    dev_reg = dr.async_get(hass)
    found: list[er.RegistryEntry] = []
    for area in areas:
        found += er.async_entries_for_area(reg, area)
        for device in dr.async_entries_for_area(dev_reg, area):
            found += [e for e in er.async_entries_for_device(reg, device.id) if not e.area_id or e.area_id == area]
    for device in devices:
        found += er.async_entries_for_device(reg, device)
    own = domain if domain and domain not in ("homeassistant", "scene", "script") else ""
    out = [e.entity_id for e in found if not e.disabled_by and (not own or e.domain == own)]
    if not out and own:
        # Nothing of that kind there: say it is "something", so the guides keep the rule out.
        return [f"{own}.unknown_target"]
    return list(dict.fromkeys(out))


def _notify_to(hass: HomeAssistant, service: str) -> str:
    """notify.mobile_app_radus_iphone -> "Radu's iPhone"."""
    if service.startswith("mobile_app_"):
        from homeassistant.util import slugify

        slug = service[len("mobile_app_"):]
        # Each phone of the Home Assistant app is one config entry, named like the phone ("Radu's iPhone").
        for entry in hass.config_entries.async_entries("mobile_app"):
            name = str(entry.data.get("device_name") or entry.title or "")
            if name and slugify(name) == slug:
                return name
        return "a phone"
    return ""


def action_words(hass: HomeAssistant, a: dict[str, Any], w: Words) -> str | None:
    """One step, as a clause: "the hallway light turns on". None: a step the person never needs to hear."""
    if not isinstance(a, dict) or a.get("enabled") is False:
        return None
    if "delay" in a:
        return None  # waits are told by the sentence builder
    if "scene" in a and isinstance(a["scene"], str):
        w.touches.append(a["scene"])
        return f"the scene “{name_of(hass, a['scene'])}” starts"
    if "event" in a and "action" not in a:
        return None
    if "variables" in a or "stop" in a:
        return None
    if a.get("device_id") and a.get("domain") and a.get("type"):
        eid = a.get("entity_id")
        who = the(hass, eid) if isinstance(eid, str) and _state(hass, eid) else "the " + _device_name(hass, a["device_id"])
        if isinstance(eid, str):
            w.touches.append(eid)
        typ = str(a["type"])
        verb = VERBS.get(typ) or {"turn_on": "turns on", "turn_off": "turns off", "toggle": "switches on or off",
                                  "brightness_increase": "gets brighter", "brightness_decrease": "gets dimmer",
                                  "flash": "flashes"}.get(typ)
        if verb is None:
            w.clear = False
            verb = "does something"
        return f"{who} {verb}"
    service = str(a.get("action") or a.get("service") or "")
    if not service or "." not in service:
        return None
    domain, name = service.split(".", 1)
    data = a.get("data") if isinstance(a.get("data"), dict) else {}
    eids, who = _targets(hass, a)
    w.touches += eids
    if domain in SILENT:
        return None
    if domain == "notify" or domain == "persistent_notification":
        to = _notify_to(hass, name) if domain == "notify" else ""
        message = data.get("message")
        if domain == "persistent_notification":
            return "a note shows in the home app"
        if w.quiet:
            return "a message is sent to a phone"
        about = f": “{message}”" if isinstance(message, str) and "{" not in message and len(message) < 90 else ""
        return f"a message goes to {to}{about}" if to and to != "a phone" else f"a message is sent{about}"
    if domain in ("tts", "assist_satellite") or (domain == DOMAIN and name in ("announce", "say")):
        message = data.get("message") or data.get("text")
        where = who
        if not where:
            players = _ids(data.get("media_player_entity_id")) + _ids(data.get("entity_id"))
            where = _many(hass, players)
        line = f" “{message}”" if isinstance(message, str) and "{" not in message and len(message) < 90 and not w.quiet else " a message"
        return f"{where or 'a speaker'} says{line}"
    if domain == "scene" and name == "turn_on":
        return f"the scene “{name_of(hass, eids[0])}” starts" if len(eids) == 1 else f"{who} start"
    if domain == "script":
        if name in ("turn_on", "toggle"):
            return f"the routine “{name_of(hass, eids[0])}” runs" if eids else "a routine runs"
        if name == "turn_off":
            return f"the routine “{name_of(hass, eids[0])}” stops" if eids else "a routine stops"
        w.touches.append(f"script.{name}")
        return f"the routine “{name_of(hass, 'script.' + name)}” runs"
    if domain == "automation":
        what = {"trigger": "runs", "turn_on": "is switched on", "turn_off": "is switched off"}.get(name, "changes")
        return f"the automation “{name_of(hass, eids[0])}” {what}" if eids else f"another automation {what}"
    if domain == "climate":
        if name == "set_temperature":
            temp = data.get("temperature")
            if temp is None and data.get("target_temp_low") is not None:
                return f"{who or 'the heating'} is set to between {data['target_temp_low']}° and {data.get('target_temp_high')}°"
            return f"{who or 'the heating'} is set to {temp}°" if temp is not None else f"{who or 'the heating'} changes"
        if name == "set_hvac_mode":
            mode = str(data.get("hvac_mode", ""))
            return f"{who or 'the heating'} {becomes(hass, eids[0] if eids else 'climate.x', mode)}"
        if name == "set_preset_mode":
            return f"{who or 'the heating'} switches to “{str(data.get('preset_mode', '')).replace('_', ' ')}”"
    if domain == "light" and name == "turn_on":
        extra = ""
        if data.get("brightness_pct") is not None:
            extra = f" at {data['brightness_pct']}%"
        elif data.get("brightness") is not None:
            try:
                extra = f" at {round(float(data['brightness']) / 255 * 100)}%"
            except (TypeError, ValueError):
                extra = ""
        if data.get("color_temp_kelvin") or data.get("kelvin"):
            k = data.get("color_temp_kelvin") or data.get("kelvin")
            try:
                extra += " in a warm white" if float(k) < 3500 else " in a cool white"
            except (TypeError, ValueError):
                pass
        elif data.get("color_name"):
            extra += f" in {data['color_name']}"
        elif data.get("rgb_color") or data.get("hs_color") or data.get("xy_color"):
            extra += " in a color"
        who = who or "the lights"
        return f"{who} {agree(who, 'turns on')}{extra}"
    if domain == "media_player":
        if name == "volume_set":
            level = data.get("volume_level")
            try:
                return f"the volume of {who or 'the speaker'} goes to {round(float(level) * 100)}%"
            except (TypeError, ValueError):
                return f"the volume of {who or 'the speaker'} changes"
        if name == "play_media":
            return f"{who or 'a speaker'} starts playing"
    if domain in ("input_number", "number") and name == "set_value":
        return f"{who} is set to {data.get('value')}"
    if domain in ("input_select", "select") and name == "select_option":
        return f"{who} is set to “{data.get('option')}”"
    if domain in ("input_datetime",) and name == "set_datetime":
        return f"{who} gets a new time"
    if domain in ("input_text", "text") and name == "set_value":
        return f"{who} gets new words"
    if domain == "fan" and name == "set_percentage":
        return f"{who} runs at {data.get('percentage')}%"
    if domain == "cover" and name == "set_cover_position":
        pos = data.get("position")
        return f"{who} opens to {pos}%" if pos not in (0, "0") else f"{who} closes"
    if domain == "siren" and name == "turn_on":
        return f"{who or 'the siren'} sounds"
    if domain == "homeassistant" and name in ("restart", "stop", "reload_all", "reload_core_config"):
        return "the home system restarts" if name == "restart" else "the home system reloads"
    if domain == "timer":
        verb = {"start": "starts", "cancel": "stops", "pause": "pauses", "finish": "ends"}.get(name)
        if verb:
            return f"{who or 'a timer'} {verb}"
    if domain == "counter" and name in ("increment", "decrement", "reset"):
        return f"{who} {VERBS[name]}"
    verb = VERBS.get(name)
    if verb and who:
        # "the lights in the kitchen turn on", "the hallway light turns on"
        return f"{who} {agree(who, verb)}"
    w.clear = False
    if who:
        return f"{who} changes"
    return "one more step runs"


def many_things(who: str) -> bool:
    return " and " in who or who.startswith(("the lights", "the shades", "the fans", "the speakers", "the switches", "all ", "they"))


def agree(who: str, verb: str) -> str:
    """ "turns on" -> "turn on" when the subject is many things: "the lights in the kitchen turn on"."""
    if not many_things(who):
        return verb
    head, _, rest = verb.partition(" ")
    if head == "is":
        head = "are"
    elif head == "goes":
        head = "go"
    elif head.endswith(("ches", "shes", "sses", "xes")):
        head = head[:-2]
    elif head.endswith("s") and not head.endswith("ss"):
        head = head[:-1]
    return (head + " " + rest).strip()


def _steps(hass: HomeAssistant, actions: Any, w: Words, depth: int = 0) -> list[tuple[str, str]]:
    """The actions as (kind, words): kind "do" for a clause, "wait" for a pause, "sum" for a summary sentence."""
    if isinstance(actions, dict):
        actions = [actions]
    if not isinstance(actions, list):
        return []
    out: list[tuple[str, str]] = []
    for a in actions:
        if not isinstance(a, dict) or a.get("enabled") is False:
            continue
        if "delay" in a:
            out.append(("wait", duration(a["delay"])))
            continue
        if "wait_for_trigger" in a:
            trig = a["wait_for_trigger"]
            trig = trig if isinstance(trig, list) else [trig]
            words = _join([trigger_words(hass, t, w) for t in trig if isinstance(t, dict)], "or")
            out.append(("until", words.replace("when ", "", 1)))
            continue
        if "wait_template" in a:
            w.clear = False
            out.append(("until", "a special check passes"))
            continue
        if a.get("condition"):
            words = condition_words(hass, a, w)
            if words:
                out.append(("only", words))
            continue
        if "parallel" in a or "sequence" in a:
            out += _steps(hass, a.get("parallel") or a.get("sequence"), w, depth + 1)
            continue
        if "if" in a and "then" in a and depth < 2:
            cond = a["if"] if isinstance(a["if"], list) else [a["if"]]
            cw = _join([condition_words(hass, c, w) for c in cond], "and")
            then = _clauses(_steps(hass, a["then"], w, depth + 1), w)
            other = _clauses(_steps(hass, a.get("else"), w, depth + 1), w) if a.get("else") else ""
            if cw and then:
                text = f"if {cw}, {then}" + (f"; if not, {other}" if other else "")
                out.append(("sum", _cap(text) + "."))
            elif then or other:
                w.clear = False
            continue
        if "choose" in a and depth < 2:
            options = a["choose"] if isinstance(a["choose"], list) else [a["choose"]]
            parts = []
            for o in options[:2]:
                conds = o.get("conditions", [])
                conds = conds if isinstance(conds, list) else [conds]
                cw = _join([condition_words(hass, c, w) for c in conds], "and")
                then = _clauses(_steps(hass, o.get("sequence"), w, depth + 1), w)
                if cw and then:
                    parts.append(f"if {cw}, {then}")
            if len(options) > 2 or not parts:
                inner = Words(w.quiet)
                for o in options:
                    _steps(hass, o.get("sequence"), inner, depth + 1)
                if a.get("default"):
                    _steps(hass, a.get("default"), inner, depth + 1)
                w.touches += inner.touches
                names = _many(hass, list(dict.fromkeys(e for e in inner.touches if _state(hass, e)))[:4])
                out.append(("sum", "It does different things depending on the moment." + (f" It can change {names}." if names else "")))
                continue
            default = _clauses(_steps(hass, a.get("default"), w, depth + 1), w) if a.get("default") else ""
            text = "; ".join(parts) + (f"; otherwise, {default}" if default else "")
            out.append(("sum", _cap(text) + "."))
            continue
        if ("if" in a or "choose" in a) and depth >= 2:
            # Too deep to tell well: what it can change, as a summary.
            inner = Words(w.quiet)
            for key in ("then", "else", "default"):
                _steps(hass, a.get(key), inner, depth + 1)
            for o in a.get("choose") or []:
                if isinstance(o, dict):
                    _steps(hass, o.get("sequence"), inner, depth + 1)
            w.touches += inner.touches
            names = _many(hass, list(dict.fromkeys(e for e in inner.touches if _state(hass, e)))[:4])
            out.append(("sum", "It does different things depending on the moment." + (f" It can change {names}." if names else "")))
            continue
        if "repeat" in a:
            rep = a["repeat"] if isinstance(a["repeat"], dict) else {}
            inner = _clauses(_steps(hass, rep.get("sequence"), w, depth + 1), w)
            count = rep.get("count")
            if inner:
                times = f"{count} times" if isinstance(count, int) else "a few times"
                out.append(("sum", _cap(f"{times}, {inner}.")))
            continue
        clause = action_words(hass, a, w)
        if clause:
            out.append(("do", clause))
    return out


def _clauses(steps: list[tuple[str, str]], w: Words | None = None) -> str:
    """Steps inside a branch, in one run of words. Waits and checks stay in it, in order."""
    parts: list[str] = []
    group: list[str] = []
    lead = ""
    for kind, text in steps:
        if kind == "do":
            group.append(text)
            continue
        if group:
            parts.append(f"{lead} {_join(group)}".strip())
            group = []
        lead = ""
        if kind == "wait":
            lead = f"then after {text},"
        elif kind == "until":
            lead = f"then when {text},"
        elif kind == "only":
            parts.append(f"only if {text}")
        else:
            # A summary inside a branch can't be told in one run of words.
            if w is not None:
                w.clear = False
    if group:
        parts.append(f"{lead} {_join(group)}".strip())
    elif lead and w is not None:
        w.clear = False
    return ", ".join(parts)


def _sentences(lead: str, steps: list[tuple[str, str]]) -> str:
    """Puts the steps after the lead: "When X, A and B. After 5 minutes, C." Repeated devices become "it"."""
    out: list[str] = []
    group: list[str] = []
    prefix = lead
    last_who = ""

    def flush() -> None:
        nonlocal group, prefix
        if group:
            body = _join(group)
            out.append(_cap(f"{prefix}, {body}." if prefix else f"{body}."))
            group = []
            prefix = ""

    for kind, text in steps:
        if kind == "do":
            # "the hallway light turns off" right after "the hallway light turns on": "it turns off again".
            if last_who and text.startswith(last_who + " ") and not group:
                rest = text[len(last_who) + 1:]
                text = ("they " if many_things(last_who) else "it ") + rest
                if rest.startswith(("turns off", "turn off", "closes", "close", "locks", "lock ")) or rest in ("lock",):
                    text += " again"
            group.append(text)
            m = re.match(r"^(the [\w' ]+?|[\w']+(?: [\w']+)?) (turns?|opens?|closes?|locks?|unlocks?|is|are|starts?|stops?|pauses?)\b", text)
            last_who = m.group(1) if m else ""
        elif kind == "wait":
            flush()
            prefix = f"after {text}"
        elif kind == "until":
            flush()
            prefix = f"then, when {text}"
        elif kind == "only":
            flush()
            out.append(_cap(f"it goes on only if {text}."))
        elif kind == "sum":
            flush()
            # Keep the start: "When the door opens, if it is dark, ..." not a bare "If it is dark, ...".
            out.append(_cap(f"{prefix}, {text[:1].lower()}{text[1:]}" if prefix and not text.startswith("It ") else text))
            prefix = ""
    flush()
    return " ".join(out)


def describe(hass: HomeAssistant, config: dict[str, Any] | None, quiet: bool = False) -> dict[str, Any]:
    """An automation in plain words: {"text", "clear", "touches", "watches", "checks"}. clear False: only a summary.

    quiet: never tell what a message says or which phone it goes to (guests, sitters, people who are not admins)."""
    w = Words(quiet)
    if not isinstance(config, dict):
        return {"text": "", "clear": False, "touches": [], "watches": [], "checks": []}
    triggers = config.get("triggers", config.get("trigger", []))
    triggers = triggers if isinstance(triggers, list) else [triggers]
    conditions = config.get("conditions", config.get("condition", []))
    conditions = conditions if isinstance(conditions, list) else [conditions]
    actions = config.get("actions", config.get("action", []))

    trig = [trigger_words(hass, t, w) for t in triggers if isinstance(t, dict) and t.get("enabled") is not False]
    trig = list(dict.fromkeys(x for x in trig if x))
    lead = _join(trig, "or")
    conds = [condition_words(hass, c, w) for c in conditions]
    conds = [c for c in conds if c]
    # "after dark" reads better on the trigger: "when the front door opens after dark".
    tail = ""
    if "it is dark" in conds or "it is after sunset" in conds:
        tail = " after dark" if "it is dark" in conds else " after sunset"
        conds = [c for c in conds if c not in ("it is dark", "it is after sunset")]
    if lead:
        lead = lead + tail
        if conds:
            lead += " and " + _join(conds)
    elif conds:
        lead = "when " + _join(conds)
    steps = _steps(hass, actions, w)
    if not trig:
        w.clear = False
    text = _sentences(lead, steps)
    if not text:
        names = _many(hass, list(dict.fromkeys(e for e in w.touches if _state(hass, e)))[:4])
        if lead:
            text = _cap(lead) + (f", it can change {names}." if names else ", it runs a few steps.")
        w.clear = False
    # A sentence that grew too long is no help: the summary, with the devices it changes.
    if len(text) > 320:
        w.clear = False
        names = _many(hass, list(dict.fromkeys(e for e in w.touches if _state(hass, e)))[:4])
        text = _cap(f"{lead}, it runs a few steps.") + (f" It changes {names}." if names else "")
    return {"text": text, "clear": w.clear, "touches": list(dict.fromkeys(w.touches)), "watches": list(dict.fromkeys(w.watches)),
            "checks": list(dict.fromkeys(w.checks))}


def automation_config(hass: HomeAssistant, eid: str) -> dict[str, Any] | None:
    component = hass.data.get("automation")
    entity = component.get_entity(eid) if component is not None and hasattr(component, "get_entity") else None
    config = getattr(entity, "raw_config", None)
    return real_config(hass, config) if isinstance(config, dict) else None


def real_config(hass: HomeAssistant, config: dict[str, Any]) -> dict[str, Any]:
    """While an automation tries it first, the manual tells what it will really do, not the quiet note."""
    actions = config.get("actions", config.get("action"))
    first = actions[0] if isinstance(actions, list) and len(actions) == 1 else actions
    if not isinstance(first, dict):
        return config
    from .helper import HELPER, TRIAL_EVENT

    if first.get("event") != TRIAL_EVENT:
        return config
    store = hass.data.get(HELPER)
    change_id = (first.get("event_data") or {}).get("change")
    change = next((c for c in getattr(store, "changes", []) if c.get("id") == change_id), None)
    real = change.get("new") if change else None
    return real if isinstance(real, dict) else config


def automations(hass: HomeAssistant, quiet: bool = False) -> list[dict[str, Any]]:
    """Every automation in plain words, with the rooms it belongs to."""
    reg = er.async_get(hass)
    out = []
    for state in hass.states.async_all("automation"):
        entry = reg.async_get(state.entity_id)
        if entry is not None and (entry.hidden_by or entry.disabled_by):
            continue
        said = describe(hass, automation_config(hass, state.entity_id), quiet)
        if not said["text"]:
            continue
        rooms = []
        own = area_of(hass, state.entity_id)
        if own:
            rooms.append(own)
        for eid in said["touches"] + said["watches"]:
            area = area_of(hass, eid)
            if area and area not in rooms:
                rooms.append(area)
        last = state.attributes.get("last_triggered")
        out.append({
            "id": state.entity_id,
            "name": state.name,
            "on": state.state == "on",
            "text": said["text"],
            "clear": said["clear"],
            "rooms": rooms,
            "domains": sorted({e.split(".")[0] for e in said["touches"]}),
            "touches": said["touches"],
            # Everything it starts on or checks: a guide for guests leaves out rules that watch people or locks.
            "sees": sorted({e.split(".")[0] for e in said["watches"] + said["checks"]}),
            "parts": sorted(parts(hass, automation_config(hass, state.entity_id))),
            "uses": list(dict.fromkeys(said["touches"] + said["watches"] + said["checks"])),
            "last": last.isoformat() if isinstance(last, datetime) else None,
        })
    out.sort(key=lambda a: (not a["on"], a["name"].lower()))
    return out


# ---------- Why ----------


def _person_of_user(hass: HomeAssistant, user_id: str) -> State | None:
    for state in hass.states.async_all("person"):
        if state.attributes.get("user_id") == user_id:
            return state
    return None


async def why(hass: HomeAssistant, eid: str, user: User | None = None, quiet: bool = False) -> dict[str, Any]:
    """Why the device is as it is: the newest change, what made it, and the automation's own sentence."""
    state = _state(hass, eid)
    if state is None or not can_read(user, eid):
        return {"ok": False, "text": "I can't find that device."}
    quiet = quiet or not (user is None or user.is_admin)
    name = name_of(hass, eid)
    now_is = is_now(hass, eid, state.state)
    base = {"ok": True, "entity_id": eid, "name": name, "now": now_is}
    rows: list[dict[str, Any]] = []
    if "logbook" in hass.config.components:
        try:
            from homeassistant.components.logbook.helpers import async_determine_event_types
            from homeassistant.components.logbook.processor import EventProcessor
            from homeassistant.components.recorder import get_instance

            end = dt_util.utcnow()
            start = end - timedelta(hours=WHY_HOURS)
            processor = EventProcessor(hass, async_determine_event_types(hass, [eid], None), [eid], None, None, True, True)
            rows = await get_instance(hass).async_add_executor_job(processor.get_events, start, end)
        except Exception:  # noqa: BLE001 - no history is a calm answer, never an error
            _LOGGER.debug("Home manual: no history for %s", eid, exc_info=True)
            rows = []
    changes = [r for r in rows if r.get("state") is not None and r.get("entity_id") == eid]
    if not changes:
        return {**base, "by": {"kind": "unknown"},
                "text": f"{_cap(the(hass, eid))} {now_is}. Nothing changed it in the last two days."}
    row = changes[-1]
    when = row.get("when")
    at = dt_util.utc_from_timestamp(when) if isinstance(when, (int, float)) else None
    did = past(becomes(hass, eid, row.get("state")))
    head = f"{_cap(the(hass, eid))} {did}"
    by: dict[str, Any] = {"kind": "self"}
    how = None
    ctx = str(row.get("context_entity_id") or "")
    by_auto = row.get("context_event_type") == "automation_triggered" or ctx.startswith("automation.")
    by_script = row.get("context_event_type") == "script_started" or ctx.startswith("script.")
    # The logbook gives the user of the parent context too: an automation a person started still did it.
    if row.get("context_user_id") and not by_auto and not by_script:
        person = _person_of_user(hass, row["context_user_id"])
        if person is not None:
            first = str(person.name).split(" ")[0]
            by = {"kind": "person", "name": first, "picture": person.attributes.get("entity_picture")}
            reason = f"{first} did it, on a screen or in the app."
        else:
            by = {"kind": "screen"}
            reason = "Someone did it on a screen or in the app."
    elif by_auto:
        auto = str(row.get("context_entity_id") or "")
        auto_name = row.get("context_name") or (name_of(hass, auto) if auto else "an automation")
        said = describe(hass, automation_config(hass, auto), quiet) if auto and can_read(user, auto) else {"text": ""}
        how = said.get("text") or None
        by = {"kind": "automation", "name": auto_name, "id": auto or None}
        reason = f"The automation “{auto_name}” did it."
    elif by_script:
        by = {"kind": "routine", "name": row.get("context_name") or "a routine"}
        reason = f"The routine “{by['name']}” did it."
    elif row.get("context_entity_id") and row.get("context_entity_id") != eid:
        other = str(row["context_entity_id"])
        by = {"kind": "device", "name": name_of(hass, other), "id": other}
        reason = f"It followed {the(hass, other)}."
    else:
        reason = "It changed by itself, or from its own switch or app."
    out = {**base, "at": at.isoformat() if at else None, "did": did, "by": by, "how": how}
    out["text"] = f"{head}. {reason}" + (f" {how}" if how else "")
    out["speech"] = f"{head} at {clock(dt_util.as_local(at).strftime('%H:%M'))}. {reason}" + (f" {how}" if how else "") if at else out["text"]
    return out


# ---------- How do I ----------

GOALS: list[tuple[tuple[str, ...], str, str]] = [
    # (words, domain, what to do)
    (("warmer", "warm", "heat", "hotter", "cold", "freezing", "chaud", "warm", "warmer", "caliente", "calor"), "climate", "warmer"),
    (("cooler", "cool", "colder", "hot", "too warm", "frais", "kuhler", "frio", "fresco"), "climate", "cooler"),
    (("thermostat", "temperature", "heating", "air conditioning", "ac"), "climate", "set"),
    (("brighter", "more light", "light", "lights", "lamp", "dark", "lumiere", "licht", "luz"), "light", "light"),
    (("darker", "dim", "dimmer", "less light"), "light", "dim"),
    (("blind", "blinds", "shade", "shades", "curtain", "curtains", "shutter", "volet", "rollo", "persiana"), "cover", "cover"),
    (("lock", "unlock", "door lock", "front door", "verrou", "schloss", "cerradura"), "lock", "lock"),
    (("alarm", "security", "arm", "disarm"), "alarm_control_panel", "alarm"),
    (("music", "song", "songs", "speaker", "radio", "playlist", "musique", "musik", "musica"), "media_player", "music"),
    (("tv", "television", "movie", "watch", "netflix", "youtube", "tele", "fernseher"), "media_player", "tv"),
    (("fan", "ventilator", "ventilateur", "ventilador"), "fan", "fan"),
    (("vacuum", "clean", "robot", "aspirateur", "staubsauger", "aspiradora"), "vacuum", "vacuum"),
]
TELL = {
    "warmer": "Tap the plus button to make it warmer. The heat starts on its own.",
    "cooler": "Tap the minus button to make it cooler.",
    "set": "Tap plus or minus to choose the temperature you want.",
    "light": "Tap a light to turn it on or off. Slide it to make it brighter or dimmer.",
    "dim": "Slide the light to the left to make it dimmer.",
    "cover": "Tap to open or close. Slide to stop it part way.",
    "lock": "Tap to lock or unlock. The screen asks you once before it unlocks.",
    "alarm": "Tap to arm it when you leave, and enter the code to turn it off when you come back.",
    "music": "Tap play. Use the slider for the volume.",
    "tv": "Use the TV page: the big pad moves around, the middle button chooses.",
    "fan": "Tap to turn the fan on or off. Slide for the speed.",
    "vacuum": "Tap start. It goes back to its base on its own when it is done.",
    "scene": "Tap it once. Everything in it changes together.",
}


def can_read(user: User | None, eid: str) -> bool:
    """None is Home Assistant itself (voice, tests): it may read everything."""
    if user is None or user.is_admin:
        return True
    try:
        return bool(user.permissions.check_entity(eid, POLICY_READ))
    except Exception:  # noqa: BLE001
        return False


def _usable(hass: HomeAssistant, state: State) -> bool:
    entry = er.async_get(hass).async_get(state.entity_id)
    if entry is not None and (entry.disabled_by or entry.hidden_by or entry.entity_category is not None):
        return False
    if entry is not None and entry.platform == DOMAIN:
        return False
    if state.state == "unavailable":
        return False
    return True


def find_area(hass: HomeAssistant, said: str) -> str | None:
    words = f" {plain(said)} "
    best: tuple[int, str] | None = None
    for area in ar.async_get(hass).async_list_areas():
        for n in [area.name, *(area.aliases or [])]:
            p = plain(n)
            if p and f" {p} " in words and (best is None or len(p) > best[0]):
                best = (len(p), area.id)
    return best[1] if best else None


def how(hass: HomeAssistant, said: str, area: str | None = None, audience: str = "family",
        user: User | None = None) -> dict[str, Any]:
    """The one control for a goal: {"text", "controls": [entity ids], "kind", "area"}."""
    text = f" {plain(said)} "
    room = find_area(hass, said) or area
    # A scene named in the words wins: "how do I start movie night" is the Movie night scene.
    allowed = SHOWN.get(audience)
    if allowed is None or "scene" in allowed:
        for state in hass.states.async_all("scene"):
            n = plain(str(state.name))
            if n and len(n) > 3 and f" {n} " in text and _usable(hass, state) and can_read(user, state.entity_id):
                return {"ok": True, "kind": "scene", "controls": [state.entity_id], "area": area_of(hass, state.entity_id),
                        "text": f"Use the scene “{state.name}”. {TELL['scene']}"}
    goal = None
    for words, domain, what in GOALS:
        if any(f" {plain(w)} " in text for w in words):
            goal = (domain, what)
            break
    if goal is None:
        return {"ok": False, "text": "I am not sure what you want to do. Try “make it warmer”, “more light” or “play music”."}
    domain, what = goal
    if allowed is not None and domain not in allowed:
        return {"ok": False, "text": "Please ask the person who lives here for that one."}
    found = [s for s in hass.states.async_all(domain) if _usable(hass, s) and can_read(user, s.entity_id)]
    if domain == "media_player":
        tv = [s for s in found if s.attributes.get("device_class") == "tv" or "tv" in plain(str(s.name)).split()]
        found = tv if what == "tv" and tv else [s for s in found if s not in tv] or found if what == "music" else found
    if domain == "light":
        found = [s for s in found if not s.attributes.get("entity_id")] or found
    if not found:
        return {"ok": False, "text": {"climate": "This home has no thermostat on the screens.",
                                      "light": "This home has no lights on the screens."}.get(domain, "This home has nothing for that yet.")}
    here = [s for s in found if room and area_of(hass, s.entity_id) == room]
    pick = here or found
    # Lights: the ones of the room; else the first few. One thermostat, one lock, one player.
    many = 4 if domain in ("light", "cover") else 1
    pick = sorted(pick, key=lambda s: (s.state in ("unavailable", "unknown"), str(s.name)))[:many]
    where = _area_name(hass, room) if room and here else ""
    names = _join([str(s.name) for s in pick])
    lead = f"Use {names}" + (f" in the {where}" if where and plain(where) not in plain(names) else "") + "."
    if domain == "climate":
        s = pick[0]
        cur, target = s.attributes.get("current_temperature"), s.attributes.get("temperature")
        if cur is not None and target is not None:
            lead += f" It is {round(float(cur))}° now and set to {target}°."
    return {"ok": True, "kind": domain, "controls": [s.entity_id for s in pick], "area": room if here else None,
            "text": f"{lead} {TELL[what]}"}


# ---------- The manual ----------

HOW_TO_USE = {
    "light": "Tap to turn on or off. Slide to make it brighter or dimmer.",
    "climate": "Tap plus or minus for the temperature you want.",
    "cover": "Tap to open or close.",
    "fan": "Tap to turn on or off.",
    "media_player": "Tap play or pause. Slide for the volume.",
    "lock": "Tap to lock or unlock.",
    "alarm_control_panel": "Arm it when you leave. Enter the code to turn it off.",
    "vacuum": "Tap start. It goes back to its base by itself.",
    "humidifier": "Tap to turn on or off.",
    "water_heater": "Tap plus or minus for the water temperature.",
    "switch": "Tap to turn on or off.",
    "scene": "Tap once. Everything in it changes together.",
}
KIND_WORD = {"light": "Lights", "climate": "Heating and cooling", "cover": "Shades", "fan": "Fans", "media_player": "Music and TV",
             "lock": "Locks", "alarm_control_panel": "Alarm", "vacuum": "Robot vacuum", "humidifier": "Air", "water_heater": "Hot water",
             "switch": "Switches", "scene": "Scenes"}
SAFETY_TEXT = {
    "smoke": "If {name} sounds, leave the house first. Then call for help.",
    "carbon_monoxide": "If {name} sounds, open the windows, leave the house and call for help.",
    "gas": "If {name} sounds, do not turn anything on or off. Leave the house and call for help.",
    "moisture": "If {name} finds water, the screens show it. Turn off the water and dry the spot.",
    "safety": "If {name} warns, follow what the screen says.",
}


class Manual:
    """The owner's notes for each audience, kept in Home Assistant. Everything else is read live."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self._store: Store[dict[str, Any]] = Store(hass, STORAGE_VERSION, STORAGE_KEY)
        self.notes: list[dict[str, Any]] = []
        self._listeners: list[Callable[[], None]] = []

    async def async_load(self) -> None:
        data = await self._store.async_load() or {}
        notes = data.get("notes") if isinstance(data, dict) else None
        self.notes = [n for n in notes if isinstance(n, dict) and n.get("id")] if isinstance(notes, list) else []

    def _save(self) -> None:
        self._store.async_delay_save(lambda: {"notes": self.notes}, 1)
        for listener in list(self._listeners):
            listener()

    def pro(self) -> bool:
        manager = self.hass.data.get(PRO)
        if manager is None:
            return True
        try:
            # pro_now() does not write the license store, state() does.
            if hasattr(manager, "pro_now"):
                return bool(manager.pro_now())
            return manager.state().get("plan") in ("pro", "trial")
        except Exception:  # noqa: BLE001 - a license problem never hides the manual
            return True

    def _services(self) -> list[str]:
        """The services the home uses, by the integration's own name ("Philips Hue"), never an entry's title
        (that can be an email address)."""
        from homeassistant.loader import async_get_loaded_integration

        names = set()
        for entry in self.hass.config_entries.async_entries():
            if entry.disabled_by or entry.domain in NOT_SERVICES or entry.domain == DOMAIN:
                continue
            try:
                names.add(async_get_loaded_integration(self.hass, entry.domain).name)
            except Exception:  # noqa: BLE001 - not loaded yet: left out
                continue
        return sorted(names, key=str.lower)

    def save_note(self, note_id: str | None, title: str, text: str, audiences: list[str]) -> dict[str, Any]:
        title = " ".join(title.split())[:60]
        text = text.strip()[:MAX_NOTE]
        audiences = [a for a in audiences if a in AUDIENCES] or list(AUDIENCES)
        if not title and not text:
            return {"ok": False, "reason": "empty"}
        for note in self.notes:
            if note["id"] == note_id:
                note.update(title=title, text=text)
                note["for"] = audiences
                self._save()
                return {"ok": True, "id": note_id}
        if len(self.notes) >= MAX_NOTES:
            return {"ok": False, "reason": "full"}
        new = {"id": secrets.token_hex(4), "title": title, "text": text, "for": audiences, "created": time.time()}
        self.notes.append(new)
        self._save()
        return {"ok": True, "id": new["id"]}

    def delete_note(self, note_id: str) -> bool:
        before = len(self.notes)
        self.notes = [n for n in self.notes if n["id"] != note_id]
        if len(self.notes) != before:
            self._save()
            return True
        return False

    def book(self, audience: str = "family", user: User | None = None) -> dict[str, Any]:
        """The manual for one audience: rooms with what to use and what happens by itself, notes, safety.

        user None is Home Assistant itself (voice). People who are not admins get the family and guest
        guides only, see only what they may read, and never the words of a message."""
        hass = self.hass
        pro = self.pro()
        admin = user is None or user.is_admin
        if audience not in AUDIENCES or (audience in ("sitter", "handover") and not admin):
            audience = "family"
        locked = audience in PRO_AUDIENCES and not pro
        # Without Pro a guest still gets only a guest's page (what to use, safety), never the family guide:
        # the wall in guest mode asks for it. The sitter and new owners guides fall back to the family one (admins).
        lite = locked and audience == "guest"
        if locked and not lite:
            audience = "family"
        allowed = SHOWN.get(audience)
        private = PRIVATE.get(audience, set())
        quiet = not admin or audience in ("guest", "sitter")
        handover = audience == "handover"
        areas = {a.id: a for a in ar.async_get(hass).async_list_areas()}
        rooms: dict[str | None, dict[str, Any]] = {}

        def room(area: str | None) -> dict[str, Any]:
            if area not in rooms:
                a = areas.get(area) if area else None
                rooms[area] = {"id": area, "name": a.name if a else "Around the home", "floor": getattr(a, "floor_id", None),
                               "use": {}, "happens": [], "devices": [], "scenes": []}
            return rooms[area]

        for domain in CONTROLS:
            if allowed is not None and domain not in allowed:
                continue
            for state in hass.states.async_all(domain):
                if not _usable(hass, state) or not can_read(user, state.entity_id):
                    continue
                if domain == "light" and state.attributes.get("entity_id"):
                    continue
                # Switches are only told when they belong to a room and for the family and the handover:
                # a switch can be a pump or a heater.
                if domain == "switch" and (allowed is not None or not area_of(hass, state.entity_id)):
                    continue
                r = room(area_of(hass, state.entity_id))
                if domain == "scene":
                    r["scenes"].append({"id": state.entity_id, "name": state.name})
                    continue
                r["use"].setdefault(domain, []).append({"id": state.entity_id, "name": state.name})

        autos = automations(hass, quiet) if not lite else []
        for auto in autos:
            if not auto["on"] and not handover:
                continue
            if allowed is not None and (not auto["domains"] or any(d not in allowed and d not in ("notify",) for d in auto["domains"])):
                continue
            if any(d in private for d in auto["sees"]) or not safe_for(audience, set(auto["parts"])):
                continue
            if not can_read(user, auto["id"]) or not all(can_read(user, e) for e in auto["uses"]):
                continue
            item = {"id": auto["id"], "name": auto["name"], "text": auto["text"], "clear": auto["clear"], "on": auto["on"]}
            if audience in ("guest", "sitter"):
                item.pop("name")
            target = auto["rooms"][0] if auto["rooms"] else None
            room(target)["happens"].append(item)

        safety = []
        for state in hass.states.async_all("binary_sensor"):
            cls = state.attributes.get("device_class")
            if cls in SAFETY_CLASSES and _usable(hass, state) and can_read(user, state.entity_id):
                if audience == "guest" and cls not in GUEST_SAFETY:
                    continue
                where = area_of(hass, state.entity_id)
                safety.append({"id": state.entity_id, "name": state.name, "room": areas[where].name if where in areas else None,
                               "text": SAFETY_TEXT[cls].format(name=the(hass, state.entity_id))})

        if handover:
            dev_reg = dr.async_get(hass)
            # The devices that have something on the screens, from the entity registry (no walk over all devices).
            device_ids = {e.device_id for e in er.async_get(hass).entities.values() if e.device_id and not e.disabled_by}
            for device_id in sorted(device_ids):
                device = dev_reg.async_get(device_id)
                if device is None or device.disabled_by or device.entry_type is not None:
                    continue
                if not (device.manufacturer or device.model):
                    continue
                r = room(device.area_id if device.area_id in areas else None)
                r["devices"].append({"name": device.name_by_user or device.name or "", "maker": device.manufacturer or "",
                                     "model": device.model or ""})
            services = self._services()
        else:
            services = []

        out_rooms = []
        for r in rooms.values():
            use = [{"kind": d, "title": KIND_WORD.get(d, d), "how": HOW_TO_USE.get(d, ""), "items": sorted(items, key=lambda i: i["name"].lower())}
                   for d, items in sorted(r["use"].items(), key=lambda kv: CONTROLS.index(kv[0]))]
            if not use and not r["happens"] and not r["scenes"] and not r["devices"]:
                continue
            out_rooms.append({"id": r["id"], "name": r["name"], "floor": r["floor"], "use": use,
                              "scenes": sorted(r["scenes"], key=lambda s: s["name"].lower()), "happens": r["happens"],
                              "devices": sorted(r["devices"], key=lambda d: d["name"].lower())})
        # Rooms in the order of the house (floors), "Around the home" last.
        out_rooms.sort(key=lambda r: (r["id"] is None, str(r["floor"] or ""), r["name"].lower()))
        notes = [{"id": n["id"], "title": n.get("title", ""), "text": n.get("text", ""), "for": n.get("for", list(AUDIENCES))}
                 for n in self.notes if audience in n.get("for", AUDIENCES)] if not lite else []
        count_auto = sum(len(r["happens"]) for r in out_rooms)
        return {
            "audience": audience,
            "locked": locked,
            "pro": pro,
            "home": hass.config.location_name or "Home",
            # The screen puts the home's name in, in its own language: t(intro, {home}).
            "intro": INTRO[audience],
            "rooms": out_rooms,
            "safety": safety,
            "notes": notes,
            "services": services,
            "counts": {"rooms": len([r for r in out_rooms if r["id"]]), "automations": count_auto,
                       "controls": sum(len(u["items"]) for r in out_rooms for u in r["use"])},
            "made": dt_util.now().isoformat(),
        }


INTRO = {
    "family": "This is how {home} works. Each room shows what you can use and what the home does by itself.",
    "guest": "Welcome! Here is how to use the lights, the heating and the music. Nothing here can break.",
    "sitter": "Thank you for looking after {home}. Here is what you can use, what the home does by itself, and what to do if something goes wrong.",
    "handover": "This guide tells the new people of {home} how everything works: each room, what happens by itself, the devices and the services the home uses.",
}


# ---------- Voice ----------

SENTENCES = {
    "why": [
        "why (did|does|is|has) [the] {name} (turn|turned|switch|switched|go|gone|come|came) (on|off)",
        "why (did|does|has) [the] {name} (open|opened|close|closed|lock|locked|unlock|unlocked|start|started|stop|stopped)",
        "why is [the] {name} (on|off|open|closed|locked|unlocked|playing|running)",
        "who (turned|switched) (on|off) [the] {name}",
        "who (opened|closed|locked|unlocked) [the] {name}",
    ],
    "tour": [
        "how does (this|the|my|our) (house|home) work",
        "(show|open) [me] the (home|house) (manual|guide)",
        "(give|show) me a tour [of the (house|home)]",
        "(home|house) (manual|guide)",
    ],
}


def find_device(hass: HomeAssistant, said: str, area: str | None = None) -> str | None:
    """The device a name means, in the talker's room first: "hallway light", "the front door"."""
    want = plain(re.sub(r"^(the|my|our) ", "", said.strip().lower()))
    if not want:
        return None
    ranked: list[tuple[int, int, str]] = []
    for state in hass.states.async_all():
        if state.domain in ("automation", "script", "update", "zone", "sun"):
            continue
        label = plain(str(state.name))
        rank = 0 if label == want else 1 if want in label else 2 if all(w in label.split() for w in want.split()) else -1
        if rank < 0:
            continue
        ranked.append((rank, 0 if area and area_of(hass, state.entity_id) == area else 1, state.entity_id))
    ranked.sort()
    return ranked[0][2] if ranked else None


@callback
def async_register_voice(hass: HomeAssistant) -> None:
    """Why and How do I, by voice, on every Assist: the wall, the HA app, a voice speaker. The tour opens on a wall."""
    try:
        from homeassistant.components.conversation.agent_manager import get_agent_manager
    except ImportError:
        return
    from .remember import _register

    def slot(result: Any, key: str) -> str:
        entity = result.entities.get(key)
        return str(entity.text if entity is not None else "").strip()

    def room_of(user_input: Any) -> str | None:
        from .room_sound import area_of_device

        return area_of_device(hass, getattr(user_input, "device_id", None))

    async def on_why(user_input: Any, result: Any) -> str | None:
        eid = find_device(hass, slot(result, "name"), room_of(user_input))
        if eid is None:
            return "I can't find that device. Please say its name as the screen shows it."
        got = await why(hass, eid, quiet=True)
        return got.get("speech") or got["text"]

    async def on_tour(user_input: Any, result: Any) -> str | None:
        hass.bus.async_fire(f"{DOMAIN}_manual_open", {"device_id": getattr(user_input, "device_id", None)})
        manual: Manual = hass.data[MANUAL]
        book = manual.book("family")
        c = book["counts"]
        return (f"Here is how the home works. It has {c['rooms']} rooms, and it does {c['automations']} things by itself. "
                "Ask me “why did the light turn on?” or “how do I make it warmer?” any time.")

    try:
        manager = get_agent_manager(hass)
        # "How do I ..." is not taken here: on a wall the screen answers it (and shows the control), and any
        # other question that starts the same way ("how do I cook rice") stays the AI's.
        for key, call in (("why", on_why), ("tour", on_tour)):
            _register(manager, SENTENCES[key], call)
    except Exception:  # noqa: BLE001
        _LOGGER.warning("Home manual: could not add the Assist sentences", exc_info=True)


# ---------- Set up and the screens ----------


async def async_setup(hass: HomeAssistant) -> None:
    manual = hass.data[MANUAL] = Manual(hass)
    await manual.async_load()
    for command in (ws_book, ws_why, ws_how, ws_describe, ws_note_save, ws_note_delete):
        websocket_api.async_register_command(hass, command)
    async_register_voice(hass)


AUDIENCE = vol.In(AUDIENCES)


@websocket_api.websocket_command({vol.Required("type"): "hadash/manual/book", vol.Optional("audience", default="family"): AUDIENCE})
@callback
def ws_book(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    book = hass.data[MANUAL].book(msg["audience"], connection.user)
    book["admin"] = bool(connection.user and connection.user.is_admin)
    connection.send_result(msg["id"], book)


@websocket_api.websocket_command({vol.Required("type"): "hadash/manual/why", vol.Required("entity_id"): str})
@websocket_api.async_response
async def ws_why(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    connection.send_result(msg["id"], await why(hass, msg["entity_id"], connection.user))


@websocket_api.websocket_command(
    {vol.Required("type"): "hadash/manual/how", vol.Required("text"): vol.All(str, vol.Length(max=200)),
     vol.Optional("area"): vol.Any(None, str), vol.Optional("audience", default="family"): AUDIENCE}
)
@callback
def ws_how(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    connection.send_result(msg["id"], how(hass, msg["text"], msg.get("area"), msg["audience"], connection.user))


@websocket_api.websocket_command({vol.Required("type"): "hadash/manual/describe", vol.Required("entity_id"): str})
@websocket_api.require_admin
@callback
def ws_describe(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """One automation's sentence (the studio and the Logbook use it)."""
    connection.send_result(msg["id"], describe(hass, automation_config(hass, msg["entity_id"])))


@websocket_api.websocket_command(
    {vol.Required("type"): "hadash/manual/note/save", vol.Optional("note"): vol.Any(None, str),
     vol.Optional("title", default=""): vol.All(str, vol.Length(max=120)), vol.Optional("text", default=""): vol.All(str, vol.Length(max=2000)),
     vol.Optional("for", default=list(AUDIENCES)): [AUDIENCE]}
)
@websocket_api.require_admin
@callback
def ws_note_save(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    connection.send_result(msg["id"], hass.data[MANUAL].save_note(msg.get("note"), msg["title"], msg["text"], msg["for"]))


@websocket_api.websocket_command({vol.Required("type"): "hadash/manual/note/delete", vol.Required("note"): str})
@websocket_api.require_admin
@callback
def ws_note_delete(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    connection.send_result(msg["id"], {"ok": hass.data[MANUAL].delete_note(msg["note"])})
