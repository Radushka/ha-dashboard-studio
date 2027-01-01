"""Studio Sense, before it speaks: does an automation of this home already do that?

Reads the home's own automations (the ones that are on) and lists what each one turns off, on, locks or closes, and
when. A light that the sunrise rule turns off in ten minutes needs no question, and a light that a motion rule looks
after is not forgotten. Only plain actions count; what a script or a template would do is not guessed.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers import config_validation as cv, device_registry as dr, entity_registry as er
from homeassistant.util import dt as dt_util

VERBS = {"turn_off": "off", "turn_on": "on", "lock": "lock", "close_cover": "close", "open_cover": "open"}
EMPTY = ("motion", "occupancy", "presence")


@dataclass
class Rule:
    """One automation: what it does to which things, and what starts it."""

    does: dict[str, set[str]] = field(default_factory=dict)
    # Minutes after midnight, and (sunrise or sunset, seconds after it).
    at: list[int] = field(default_factory=list)
    sun: list[tuple[str, int]] = field(default_factory=list)
    # It waits until a room is empty.
    empty: bool = False


def _list(x: Any) -> list[Any]:
    return list(x) if isinstance(x, (list, tuple)) else [] if x is None else [x]


def _words(x: Any) -> list[str]:
    return [p.strip() for v in _list(x) if isinstance(v, str) for p in v.split(",") if p.strip()]


def _steps(node: Any) -> Iterator[dict[str, Any]]:
    """Every single action, also inside choose, if, repeat, sequence and parallel."""
    if isinstance(node, (list, tuple)):
        for x in node:
            yield from _steps(x)
    elif isinstance(node, dict) and node.get("enabled") is not False:
        if "action" in node or "service" in node or "type" in node:
            yield node
        for key in ("sequence", "then", "else", "default", "choose", "parallel", "repeat"):
            if key in node:
                yield from _steps(node[key])


class Rules:
    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self.rules: list[Rule] = []
        self._read_at = 0.0

    def members(self, entity_id: str, depth: int = 0) -> set[str]:
        """The thing itself, and the lamps of a group (also a room of the Hue app)."""
        out = {entity_id}
        s = self.hass.states.get(entity_id)
        if s is None or depth > 3:
            return out
        for x in _list(s.attributes.get("entity_id")):
            if isinstance(x, str) and x != entity_id:
                out |= self.members(x, depth + 1)
        if s.attributes.get("is_hue_group"):
            names = set(_words(_list(s.attributes.get("lights"))))
            out |= {x.entity_id for x in self.hass.states.async_all("light") if x.name in names}
        return out

    def _targets(self, step: dict[str, Any]) -> set[str]:
        ent, dev = er.async_get(self.hass), dr.async_get(self.hass)
        out: set[str] = set()
        for place in (step, step.get("target"), step.get("data")):
            if not isinstance(place, dict):
                continue
            for x in _words(place.get("entity_id")):
                if x == "all":
                    out |= {s.entity_id for s in self.hass.states.async_all()}
                    continue
                # An action on a device names the entity by its registry id.
                entry = ent.async_get(x)
                out |= self.members(entry.entity_id if entry else x)
            for area in _words(place.get("area_id")):
                out |= {e.entity_id for e in er.async_entries_for_area(ent, area)}
                for d in dr.async_entries_for_area(dev, area):
                    out |= {e.entity_id for e in er.async_entries_for_device(ent, d.id) if not e.area_id}
            if place is not step:
                for d in _words(place.get("device_id")):
                    out |= {e.entity_id for e in er.async_entries_for_device(ent, d)}
        return out

    def _rule(self, config: dict[str, Any]) -> Rule:
        rule = Rule()
        for step in _steps(config.get("actions", config.get("action"))):
            said = str(step.get("action") or step.get("service") or "")
            domain, _, verb = said.partition(".")
            if not verb:
                domain, verb = str(step.get("domain") or ""), str(step.get("type") or "")
            does = VERBS.get(verb)
            if does is None:
                continue
            for eid in self._targets(step):
                if domain in ("homeassistant", "group") or eid.split(".")[0] == domain:
                    rule.does.setdefault(does, set()).add(eid)
        for t in _list(config.get("triggers", config.get("trigger"))):
            if not isinstance(t, dict) or t.get("enabled") is False:
                continue
            kind = t.get("trigger") or t.get("platform")
            if kind == "time":
                for at in _words(t.get("at")):
                    s = self.hass.states.get(at)
                    when = dt_util.parse_time(s.state if s else at)
                    if when:
                        rule.at.append(when.hour * 60 + when.minute)
            elif kind == "sun" and t.get("event") in ("sunrise", "sunset"):
                try:
                    off = int(cv.time_period(t.get("offset") or 0).total_seconds())
                except Exception:  # noqa: BLE001 - an offset nobody can read: the sun itself
                    off = 0
                rule.sun.append((t["event"], off))
            elif kind == "state" and "off" in _words(t.get("to")):
                rule.empty = rule.empty or any(
                    (s := self.hass.states.get(e)) is not None and s.attributes.get("device_class") in EMPTY for e in _words(t.get("entity_id"))
                )
            elif kind == "device" and t.get("type") in ("no_motion", "not_occupied", "not_present"):
                rule.empty = True
        return rule

    def read(self) -> list[Rule]:
        """The automations that are on. Read again at most once in five minutes: a home changes them rarely."""
        from .manual import automation_config

        now = dt_util.utcnow().timestamp()
        if now - self._read_at < 300:
            return self.rules
        self._read_at = now
        self.rules = []
        for s in self.hass.states.async_all("automation"):
            config = automation_config(self.hass, s.entity_id) if s.state == "on" else None
            if config:
                rule = self._rule(config)
                if rule.does:
                    self.rules.append(rule)
        return self.rules

    def _times(self, rule: Rule, now: datetime) -> Iterator[datetime]:
        """When it runs next, by the clock or the sun."""
        from homeassistant.helpers.sun import get_astral_event_date

        now = dt_util.as_local(now)
        for day in (now, now + timedelta(days=1)):
            for m in rule.at:
                yield day.replace(hour=m // 60, minute=m % 60, second=0, microsecond=0)
            for event, off in rule.sun:
                try:
                    at = get_astral_event_date(self.hass, event, day.date())
                except Exception:  # noqa: BLE001 - no sunrise there on that day
                    at = None
                if at is not None:
                    yield dt_util.as_local(at) + timedelta(seconds=off)

    def soon(self, entity_id: str, action: str, now: datetime, within: timedelta) -> bool:
        """An automation does this by itself before long."""
        return any(
            timedelta(0) <= at - now <= within
            for r in self.read() if entity_id in r.does.get(action, ()) for at in self._times(r, now)
        )

    def when_empty(self, entity_id: str) -> bool:
        """An automation turns it off once the room is empty."""
        return any(r.empty and entity_id in r.does.get("off", ()) for r in self.read())

    def does_at(self, entity_id: str, action: str, minute: float, within: float = 40) -> bool:
        """An automation already does this at about that minute of the day."""
        today = dt_util.now()
        for r in self.read():
            if entity_id in r.does.get(action, ()):
                for at in self._times(r, today):
                    apart = abs(at.hour * 60 + at.minute - minute) % 1440
                    if min(apart, 1440 - apart) <= within:
                        return True
        return False
