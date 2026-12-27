"""Lived-in while away: when everyone is out after dark, the home's lights follow a real evening of the family.

Timers that switch lamps at the same minutes every night are easy to spot from the street. This uses the home's own
history instead: the same weekday last week (or the week before, when last week was a replay or had no history).
Each change is moved 10 to 20 minutes, earlier or later, so no two evenings look the same. Lights that were switched
together (a scene, a room) stay together.

1. It starts when every person is away, the evening has come (from half an hour before sunset), and guest mode is
   off. Nobody away long enough (20 minutes) means a walk to the mailbox never starts it.
2. Free: once turned on, it starts by itself and the lights follow last week at the usual times.
3. Pro: an administrator's phone first asks "Make the home look lived-in?" (Yes, Until we are back, Not tonight).
   Shades follow too. The tile shows "Your home tonight", a picture of the evening, room by room. When the family is
   back, the person who came home gets a short summary of the evening on their phone.
4. When someone comes home, it stops. The lights it turned on stay on for 3 minutes, so nobody walks into a dark
   house, then everything goes back as it was before, except what a person changed or a room where someone moves.
5. A light that someone changes during the evening (an app, a wall switch, an automation) is left alone from then on.
6. The evening ends at 4 AM at the latest; the lights go back as they were.
7. Days away, marked on the calendar's year page ("We are away"): on those evenings it starts by itself, even when
   it is turned off for every other day, and no phone is asked. Everyone must still be out.

Stored: {"enabled", "ask", "shades", "evening" (the evening already asked or run), "declined", "trip", "replayed" (days
that were replays, never used as a model), "run" (the evening in progress), "last" (the summary of the last evening),
"away" (the days away, [{"from": "2027-02-14", "to": "2027-02-21"}], both ends included)}.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable
from datetime import date, datetime, timedelta
import logging
import random
import re
import time
from typing import Any

import voluptuous as vol

from homeassistant.components import websocket_api
from homeassistant.const import EVENT_HOMEASSISTANT_STOP, EVENT_STATE_CHANGED, SUN_EVENT_SUNRISE, SUN_EVENT_SUNSET
from homeassistant.core import Context, Event, HomeAssistant, ServiceCall, State, callback
from homeassistant.helpers import area_registry as ar, config_validation as cv, device_registry as dr, entity_registry as er
from homeassistant.helpers.event import async_track_point_in_utc_time, async_track_time_interval
from homeassistant.helpers.storage import Store
from homeassistant.helpers.sun import get_astral_event_date
from homeassistant.util import dt as dt_util

from .const import DOMAIN, PRO, STORAGE_VERSION

_LOGGER = logging.getLogger(__name__)

LIVED_IN = "hadash_lived_in"
STORAGE_KEY = "hadash.lived_in"
# The evening runs from 4 AM to 4 AM: 1 AM belongs to the evening before.
NIGHT_END_H = 4
# Everyone away at least this long before it starts or asks.
AWAY_FOR_S = 20 * 60
# Days away from the calendar: how many ranges are kept, and how long one may be.
AWAY_MAX = 40
AWAY_LONGEST_DAYS = 366
# Evening: from this long before sunset.
DUSK_EARLY_S = 30 * 60
# Too late to start: less than this before the night ends.
LATE_S = 90 * 60
# How far each change moves, in minutes, earlier or later.
SHIFT_MIN, SHIFT_MAX = 10, 20
# Changes this close in the model evening are one moment (a scene, a room) and move together.
TOGETHER_S = 20
# A light that was on for less than this in the model evening was a passing flick: not copied.
FLICK_S = 90
# Each light's changes stay in their order, at least this far apart.
GAP_S = 60
# Arriving home: the lights it turned on stay on this long, then go back.
ARRIVE_S = 3 * 60
# The summary on the tile stays this long.
LAST_S = 12 * 3600
# Weeks back to look for a model evening.
WEEKS = (1, 2, 3)
MAX_LIGHTS = 40
ASKED_TTL_S = 6 * 3600

YES = "HADASH_LIVEDIN_YES"
TRIP = "HADASH_LIVEDIN_TRIP"
NO = "HADASH_LIVEDIN_NO"
STOP = "HADASH_LIVEDIN_STOP"
TAG = "hadash_lived_in"

SKIP_ID = re.compile(r"tablet|phone|iphone|ipad|fire_hd|watch|pixel|galaxy|macbook|screen|kiosk|hadash|backlight|led_indicator|indicator|status_light|night_light_camera|camera", re.I)
SHADE_CLASSES = ("blind", "curtain", "shade", "shutter")


# The plan, as plain functions (tests/test_lived_in.py).


def night_end(now: datetime) -> datetime:
    """The end of this evening: the next 4 AM (local)."""
    local = dt_util.as_local(now)
    end = local.replace(hour=NIGHT_END_H, minute=0, second=0, microsecond=0)
    return end if local < end else end + timedelta(days=1)


def evening_of(now: datetime) -> date:
    """The evening that holds this moment: 1 AM belongs to the day before."""
    return (dt_util.as_local(now) - timedelta(hours=NIGHT_END_H)).date()


def merge_away(ranges: list[dict[str, str]], start: date, end: date, on: bool, today: date) -> list[dict[str, str]]:
    """The days away with these days added (ranges that touch become one) or taken away (every range they touch).

    Ranges that ended before yesterday are dropped; at most AWAY_MAX stay.
    """
    if end < start:
        start, end = end, start
    end = min(end, start + timedelta(days=AWAY_LONGEST_DAYS))
    out: list[tuple[date, date]] = []
    for r in ranges:
        try:
            a, b = date.fromisoformat(r["from"]), date.fromisoformat(r["to"])
        except (KeyError, TypeError, ValueError):
            continue
        if b < today - timedelta(days=1):
            continue
        if b < start - timedelta(days=1) or a > end + timedelta(days=1):
            out.append((a, b))
        elif on:
            start, end = min(a, start), max(b, end)
        elif b < start or a > end:
            out.append((a, b))
    if on and end >= today - timedelta(days=1):
        out.append((start, end))
    return [{"from": a.isoformat(), "to": b.isoformat()} for a, b in sorted(out)[:AWAY_MAX]]


def model_days(evening: date, replayed: set[str]) -> list[date]:
    """The same weekday one, two and three weeks back, without the evenings that were replays themselves."""
    return [d for w in WEEKS if (d := evening - timedelta(weeks=w)).isoformat() not in replayed]


def build_plan(
    changes: dict[str, list[tuple[float, str]]],
    start: float,
    end: float,
    weeks: int,
    rng: random.Random,
) -> list[tuple[float, str, str]]:
    """Tonight's steps (time, entity, state) from the model evening's changes, moved `weeks` weeks forward.

    `changes` holds each thing's changes in the model evening, oldest first, with the state before the window as the
    first entry when it is known. `start` and `end` are tonight's start and end (timestamps). The first step of each
    thing puts it as it was at that minute in the model evening.
    """
    back = timedelta(weeks=weeks)

    def forward(ts: float) -> float:
        # Wall-clock weeks: a daylight saving change in between keeps the evening at the same hours.
        return (dt_util.as_local(dt_util.utc_from_timestamp(ts)) + back).timestamp()

    model_start = (dt_util.as_local(dt_util.utc_from_timestamp(start)) - back).timestamp()
    model_end = (dt_util.as_local(dt_util.utc_from_timestamp(end)) - back).timestamp()

    # The moments: changes of any thing within TOGETHER_S of each other move by the same amount.
    stamps = sorted({ts for rows in changes.values() for ts, _ in rows if model_start < ts < model_end})
    moves: dict[float, float] = {}
    last_ts, last_move = -1e18, 0.0
    for ts in stamps:
        if ts - last_ts > TOGETHER_S:
            last_move = rng.choice((-1, 1)) * rng.uniform(SHIFT_MIN * 60, SHIFT_MAX * 60)
        moves[ts] = last_move
        last_ts = ts

    plan: list[tuple[float, str, str]] = []
    for entity_id, rows in changes.items():
        rows = sorted(rows)
        before = [s for ts, s in rows if ts <= model_start + 1]
        inside = [(ts, s) for ts, s in rows if model_start + 1 < ts < model_end]
        # Passing flicks (on and off again within FLICK_S) are not copied.
        kept: list[tuple[float, str]] = []
        i = 0
        while i < len(inside):
            ts, s = inside[i]
            if i + 1 < len(inside) and inside[i + 1][0] - ts < FLICK_S and inside[i + 1][1] != s:
                i += 2
                continue
            kept.append((ts, s))
            i += 1
        steps: list[tuple[float, str]] = [(start, before[-1])] if before else []
        for ts, s in kept:
            at = max(forward(ts) + moves.get(ts, 0.0), start + 30)
            if steps and at < steps[-1][0] + GAP_S:
                at = steps[-1][0] + GAP_S
            if at >= end:
                break
            if steps and steps[-1][1] == s:
                continue
            steps.append((at, s))
        plan.extend((at, entity_id, s) for at, s in steps)
    plan.sort()
    return plan


def lanes(plan: list[tuple[float, str, str]], ids: list[str], until: float) -> list[list[float]]:
    """When any of these things is on (lights) or closed (shades), as [from, to] pairs, for the picture."""
    on: dict[str, bool] = {}
    out: list[list[float]] = []
    began: float | None = None
    for at, eid, s in plan:
        if eid not in ids:
            continue
        on[eid] = s in ("on", "closed")
        lit = any(on.values())
        if lit and began is None:
            began = at
        elif not lit and began is not None:
            out.append([began, at])
            began = None
    if began is not None:
        out.append([began, until])
    return out


class LivedIn:
    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self._store: Store[dict[str, Any]] = Store(hass, STORAGE_VERSION, STORAGE_KEY)
        self.data: dict[str, Any] = {
            "enabled": False,
            "ask": True,
            "shades": True,
            "evening": "",
            "declined": "",
            "trip": False,
            "replayed": [],
            "run": None,
            "last": None,
            "away": [],
        }
        self._away_since: float | None = None
        self._unsubs: list[Callable[[], None]] = []
        self._timer: Callable[[], None] | None = None
        self._restore_timer: Callable[[], None] | None = None
        self._listeners: set[Callable[[dict[str, Any]], None]] = set()
        self._ours: dict[str, float] = {}
        self._expect: dict[str, str] = {}
        self._preview: dict[str, Any] | None = None
        self.rng = random.Random()

    # Starting and stopping with Home Assistant.

    async def async_load(self) -> None:
        self.data.update(await self._store.async_load() or {})
        if not self._everyone_away():
            self._away_since = None
        else:
            self._away_since = time.time() - AWAY_FOR_S if self.data.get("run") else time.time()

        @callback
        def tick(_now: datetime) -> None:
            self.hass.async_create_task(self._tick())

        self._unsubs.append(async_track_time_interval(self.hass, tick, timedelta(minutes=1)))
        self._unsubs.append(self.hass.bus.async_listen(EVENT_STATE_CHANGED, self._changed))
        self._unsubs.append(self.hass.bus.async_listen("mobile_app_notification_action", self._pressed))
        self.hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, self._shutdown)
        run = self.data.get("run")
        if run:
            # Home Assistant restarted during an evening: go on with the steps still to come, or end it.
            if run.get("until", 0) > time.time() and self._everyone_away():
                for eid, s in run.get("now", {}).items():
                    self._expect[eid] = s
                self._arm()
            else:
                self.hass.async_create_task(self.stop("night" if run.get("until", 0) <= time.time() else "home"))

    @callback
    def _shutdown(self, _event: Event | None = None) -> None:
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()
        self._cancel()
        if self._restore_timer:
            self._restore_timer()
            self._restore_timer = None

    def _cancel(self) -> None:
        if self._timer:
            self._timer()
            self._timer = None

    def _save(self) -> None:
        self._store.async_delay_save(lambda: self.data, 1)

    def _tell(self) -> None:
        self._save()
        info = self.info()
        for listener in list(self._listeners):
            listener(info)

    @callback
    def async_listen(self, cb: Callable[[dict[str, Any]], None]) -> Callable[[], None]:
        self._listeners.add(cb)
        return lambda: self._listeners.discard(cb)

    def pro(self) -> bool:
        manager = self.hass.data.get(PRO)
        if manager is None:
            return True
        try:
            return manager.state().get("plan") in ("pro", "trial")
        except Exception:  # noqa: BLE001 - a license problem never stops the evening
            return True

    # The home.

    def _people(self) -> list[State]:
        return [s for s in self.hass.states.async_all("person")]

    def _guest_mode(self) -> bool:
        eid = er.async_get(self.hass).async_get_entity_id("switch", DOMAIN, "guest_mode")
        s = self.hass.states.get(eid) if eid else None
        return s is not None and s.state == "on"

    def _everyone_away(self) -> bool:
        people = self._people()
        return bool(people) and all(p.state not in ("home", "unknown", "unavailable") for p in people) and not self._guest_mode()

    def _sun(self, d: date, event: str) -> datetime | None:
        try:
            at = get_astral_event_date(self.hass, event, d)
        except Exception:  # noqa: BLE001
            return None
        return dt_util.as_local(at) if at else None

    def evening_started(self, now: datetime) -> bool:
        """From half an hour before sunset until the night ends at 4 AM."""
        local = dt_util.as_local(now)
        if local.hour < NIGHT_END_H:
            return True
        sunset = self._sun(local.date(), SUN_EVENT_SUNSET)
        if sunset is None:
            return local.hour >= 17
        return local >= sunset - timedelta(seconds=DUSK_EARLY_S)

    def _area_id(self, entity_id: str) -> str | None:
        entry = er.async_get(self.hass).async_get(entity_id)
        area_id = entry.area_id if entry else None
        if not area_id and entry and entry.device_id:
            device = dr.async_get(self.hass).async_get(entry.device_id)
            area_id = device.area_id if device else None
        return area_id

    def _room(self, entity_id: str) -> str:
        area_id = self._area_id(entity_id)
        area = ar.async_get(self.hass).async_get_area(area_id) if area_id else None
        return area.name if area else ""

    def things(self, shades: bool) -> list[str]:
        """The lights (and, with Pro, the shades) that may follow the model evening."""
        from .holiday_lights import festive

        ents = er.async_get(self.hass)
        out: list[str] = []
        for s in self.hass.states.async_all(("light", "cover") if shades else ("light",)):
            eid = s.entity_id
            entry = ents.async_get(eid)
            if entry is not None and (entry.hidden_by or entry.disabled_by or entry.entity_category):
                continue
            if SKIP_ID.search(eid) or s.attributes.get("entity_id"):
                # Not a screen's light, and not a group (its members are here on their own).
                continue
            if eid.startswith("cover.") and s.attributes.get("device_class") not in SHADE_CLASSES:
                continue
            if eid.startswith("light.") and festive(eid, str(s.attributes.get("friendly_name", ""))):
                # Holiday lights keep their own evening plan.
                continue
            out.append(eid)
        return sorted(out)[:MAX_LIGHTS]

    async def _history(self, ids: list[str], start: datetime, end: datetime) -> dict[str, list[tuple[float, str]]]:
        """Each thing's states between start and end, with the state at start first. Home Assistant's own database."""
        from homeassistant.components.recorder import get_instance, history

        def read() -> dict[str, list[tuple[float, str]]]:
            got = history.get_significant_states(
                self.hass, start, end, ids, include_start_time_state=True, significant_changes_only=False, minimal_response=False, no_attributes=True
            )
            out: dict[str, list[tuple[float, str]]] = {}
            for eid, states in got.items():
                rows = [
                    (s.last_changed.timestamp(), _plain(s.state))
                    for s in states
                    if isinstance(s, State) and _plain(s.state) is not None
                ]
                if rows:
                    out[eid] = rows  # type: ignore[assignment]
            return out

        if not ids:
            return {}
        try:
            instance = get_instance(self.hass)
        except (KeyError, RuntimeError):
            return {}
        try:
            return await instance.async_add_executor_job(read)
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Lived-in: history failed: %s", err)
            return {}

    async def make_plan(self, now: datetime) -> dict[str, Any] | None:
        """Tonight's plan from the first model evening that has history. None when no evening has any."""
        shades = bool(self.data.get("shades", True)) and self.pro()
        ids = self.things(shades)
        end = night_end(now)
        evening = evening_of(now)
        for model in model_days(evening, set(self.data.get("replayed") or [])):
            weeks = (evening - model).days // 7
            model_start = dt_util.as_local(now) - timedelta(weeks=weeks)
            model_end = end - timedelta(weeks=weeks)
            changes = await self._history(ids, model_start, model_end)
            # An evening with no light on at all is no model (the history was not kept, or nobody was home).
            if not any(s == "on" for rows in changes.values() for _, s in rows):
                continue
            steps = build_plan(changes, now.timestamp(), end.timestamp(), weeks, self.rng)
            if not steps:
                continue
            return {"model": model.isoformat(), "weeks": weeks, "steps": steps, "start": now.timestamp(), "until": end.timestamp()}
        return None

    # Every minute: is it time to ask, or to start?

    async def _tick(self) -> None:
        now = dt_util.now()
        away = self._everyone_away()
        if not away:
            self._away_since = None
            if self.data.get("run"):
                await self.stop("home")
            return
        if self._away_since is None:
            self._away_since = time.time()
        if self.data.get("run"):
            return
        planned = self.away_on(evening_of(now))
        if not (self.data.get("enabled") or planned) or time.time() - self._away_since < AWAY_FOR_S:
            return
        if not self.evening_started(now) or night_end(now).timestamp() - now.timestamp() < LATE_S:
            return
        evening = evening_of(now).isoformat()
        if self.data.get("evening") == evening:
            return
        self.data["evening"] = evening
        if self.pro() and self.data.get("ask", True) and not self.data.get("trip") and not planned:
            # No phone to ask: it starts by itself, as it would without Pro.
            if await self._ask():
                self._tell()
                return
        await self.start()

    async def _ask(self) -> int:
        from .helper_phone import admin_phones

        phones = await admin_phones(self.hass)
        weekday = dt_util.now().strftime("%A")
        data = {
            "tag": TAG,
            "actions": [
                {"action": YES, "title": "Yes"},
                {"action": TRIP, "title": "Until we are back"},
                {"action": NO, "title": "Not tonight"},
            ],
            "ttl": 0,
            "priority": "high",
            "channel": "Home",
        }
        message = f"Everyone is out and it is getting dark. The lights can follow last {weekday} evening, each a little earlier or later."
        for _user, service in phones:
            try:
                await self.hass.services.async_call(
                    "notify", service, {"title": "Make the home look lived-in?", "message": message, "data": data}, blocking=False
                )
            except Exception:  # noqa: BLE001 - one phone that fails must not stop the others
                _LOGGER.warning("Lived-in: could not reach %s", service)
        self.data["asked"] = time.time()
        return len(phones)

    async def _pressed(self, event: Event) -> None:
        action = str(event.data.get("action") or "")
        if action not in (YES, TRIP, NO, STOP):
            return
        user = await self.hass.auth.async_get_user(event.context.user_id) if event.context.user_id else None
        if user is None or not user.is_admin:
            _LOGGER.warning("Lived-in: a phone that is not an administrator's answered; ignored")
            return
        await self._clear_phones()
        if action == STOP:
            await self.stop("asked")
            return
        if action == NO:
            self.data["declined"] = evening_of(dt_util.now()).isoformat()
            self.data.pop("asked", None)
            self._tell()
            return
        if action == TRIP:
            self.data["trip"] = True
        if not self._everyone_away():
            # Someone came home before the answer: nothing to do tonight.
            self._tell()
            return
        await self.start()

    async def _clear_phones(self) -> None:
        from .helper_phone import admin_phones

        for _user, service in await admin_phones(self.hass):
            try:
                await self.hass.services.async_call("notify", service, {"message": "clear_notification", "data": {"tag": TAG}}, blocking=False)
            except Exception:  # noqa: BLE001
                pass

    # The evening.

    async def start(self) -> bool:
        """Start now (from the phone's Yes, the tile, the service or by itself). False when no evening has history."""
        if self.data.get("run"):
            return True
        if not self._everyone_away():
            # Someone is home: it would stop again at the next minute.
            return False
        now = dt_util.now()
        plan = await self.make_plan(now)
        self.data.pop("asked", None)
        if plan is None:
            self.data["last"] = {"at": time.time(), "none": True}
            self._tell()
            return False
        before: dict[str, dict[str, Any]] = {}
        for eid in {eid for _, eid, _ in plan["steps"]}:
            s = self.hass.states.get(eid)
            if s is None:
                continue
            before[eid] = {"state": s.state, "brightness": s.attributes.get("brightness"), "position": s.attributes.get("current_position")}
        self.data["run"] = {
            **plan,
            "before": before,
            "left": [],
            "now": {},
            "done": 0,
            "lit": [],
            "first_on": None,
            "last_off": None,
        }
        self.data["evening"] = evening_of(now).isoformat()
        replayed = [d for d in self.data.get("replayed") or [] if d >= (now.date() - timedelta(weeks=4)).isoformat()]
        self.data["replayed"] = sorted({*replayed, self.data["evening"]})
        self._arm()
        self._tell()
        return True

    def _arm(self) -> None:
        """Do the steps that are due, and wait for the next one."""
        self._cancel()
        run = self.data.get("run")
        if not run:
            return
        nxt = next((at for at, _, _ in run["steps"] if at > run.get("at", 0)), None)
        if nxt is None:
            return

        @callback
        def due(_now: datetime) -> None:
            self._timer = None
            self.hass.async_create_task(self._due())

        when = dt_util.utc_from_timestamp(max(nxt, time.time() + 0.05))
        self._timer = async_track_point_in_utc_time(self.hass, due, when)

    async def _due(self) -> None:
        run = self.data.get("run")
        if not run:
            return
        now = time.time()
        for at, eid, state in run["steps"]:
            if at <= run.get("at", 0) or at > now + 1:
                continue
            await self._step(run, eid, state)
        run["at"] = now + 1
        self._arm()
        self._tell()

    async def _step(self, run: dict[str, Any], eid: str, state: str) -> None:
        if eid in run["left"]:
            return
        s = self.hass.states.get(eid)
        if s is None or s.state in ("unavailable", "unknown"):
            return
        if _plain(s.state) == state:
            run["now"][eid] = state
            return
        domain = eid.split(".")[0]
        service = {"on": "turn_on", "off": "turn_off", "open": "open_cover", "closed": "close_cover"}[state]
        await self._call(domain, service, {"entity_id": eid})
        run["now"][eid] = state
        self._expect[eid] = state
        run["done"] += 1
        if domain == "light" and eid not in run["lit"] and state == "on":
            run["lit"].append(eid)
        if state == "on" and run.get("first_on") is None:
            run["first_on"] = time.time()
        if state == "off":
            run["last_off"] = time.time()

    async def _call(self, domain: str, service: str, data: dict[str, Any]) -> None:
        ctx = Context()
        self._ours[ctx.id] = time.time()
        if len(self._ours) > 400:
            for k in sorted(self._ours, key=self._ours.__getitem__)[:200]:
                self._ours.pop(k, None)
        try:
            await self.hass.services.async_call(domain, service, data, blocking=True, context=ctx)
        except Exception as err:  # noqa: BLE001 - one light that cannot be reached must not stop the others
            _LOGGER.debug("Lived-in: %s.%s %s failed: %s", domain, service, data.get("entity_id"), err)

    @callback
    def _changed(self, event: Event) -> None:
        eid = event.data.get("entity_id", "")
        if eid.startswith("person.") or eid.endswith("guest_mode"):
            # Someone home: stop at once, not at the next minute.
            if self.data.get("run") and not self._everyone_away():
                self.hass.async_create_task(self.stop("home"))
            if eid.startswith("person.") and self._everyone_away() and self._away_since is None:
                self._away_since = time.time()
            if not self._everyone_away():
                self._away_since = None
                if self.data.get("trip"):
                    self.data["trip"] = False
                    self._save()
            return
        run = self.data.get("run")
        if not run or eid not in run.get("before", {}):
            return
        new, old = event.data.get("new_state"), event.data.get("old_state")
        if new is None or old is None or new.state == old.state:
            return
        if event.context.id in self._ours:
            return
        # A device that reports our own change later says the same state: still ours.
        if _plain(new.state) == self._expect.get(eid) or new.state in ("unavailable", "unknown"):
            return
        if eid not in run["left"]:
            run["left"].append(eid)
            self._save()

    async def stop(self, why: str) -> None:
        """End the evening: "home" (someone came back), "night" (4 AM), "asked" (the tile, the phone or a service)."""
        run = self.data.get("run")
        if not run:
            return
        self._cancel()
        self.data["run"] = None
        summary = self._summary(run, why)
        self.data["last"] = summary
        self._tell()
        if why == "home":
            # Nobody walks into a dark house: the lights go back in 3 minutes.
            @callback
            def later(_now: datetime) -> None:
                self._restore_timer = None
                self.hass.async_create_task(self._restore(run, arrived=True))

            if self._restore_timer:
                self._restore_timer()
            self._restore_timer = async_track_point_in_utc_time(self.hass, later, dt_util.utcnow() + timedelta(seconds=ARRIVE_S))
            if self.pro() and summary.get("changes"):
                await self._tell_phone(summary)
        else:
            await self._restore(run, arrived=False)
        await self._clear_phones()

    async def _restore(self, run: dict[str, Any], arrived: bool) -> None:
        for eid, was in run.get("before", {}).items():
            if eid in run["left"] or eid not in run["now"]:
                continue
            s = self.hass.states.get(eid)
            if s is None or s.state in ("unavailable", "unknown"):
                continue
            if _plain(s.state) != run["now"].get(eid):
                # Changed since: a person did it.
                continue
            if eid.startswith("cover."):
                # Shades stay as the evening left them: opening them at night would look odd.
                continue
            if arrived and _plain(s.state) == "on" and self._moving_near(eid):
                continue
            state = _plain(was.get("state"))
            if state is None or state == _plain(s.state):
                continue
            data: dict[str, Any] = {"entity_id": eid}
            if state == "on" and was.get("brightness"):
                data["brightness"] = was["brightness"]
            await self._call("light", "turn_on" if state == "on" else "turn_off", data)
        self._expect.clear()

    def _moving_near(self, entity_id: str, within_s: float = ARRIVE_S + 60) -> bool:
        area_id = self._area_id(entity_id)
        if not area_id:
            return False
        now = time.time()
        for s in self.hass.states.async_all("binary_sensor"):
            if s.attributes.get("device_class") not in ("motion", "occupancy", "presence") or self._area_id(s.entity_id) != area_id:
                continue
            if s.state == "on" or (s.state == "off" and now - s.last_changed.timestamp() < within_s):
                return True
        return False

    def _summary(self, run: dict[str, Any], why: str) -> dict[str, Any]:
        model = date.fromisoformat(run["model"])
        rooms = sorted({self._room(e) for e in run.get("lit", []) if self._room(e)})
        shades = sum(1 for e in run.get("now", {}) if e.startswith("cover."))
        return {
            "at": time.time(),
            "why": why,
            "model": run["model"],
            "weekday": model.strftime("%A"),
            "from": run.get("start"),
            "to": time.time(),
            "changes": run.get("done", 0),
            "lights": len(run.get("lit", [])),
            "rooms": rooms,
            "shades": shades,
            "first_on": run.get("first_on"),
            "last_off": run.get("last_off"),
        }

    async def _tell_phone(self, summary: dict[str, Any]) -> None:
        """The summary goes to the phone of whoever just came home (or the administrators' phones)."""
        from .helper_phone import admin_phones
        from .phones import phones_of

        services: list[str] = []
        for p in self._people():
            if p.state == "home" and time.time() - p.last_changed.timestamp() < 15 * 60:
                services += [ph["service"] for ph in phones_of(self.hass, p.entity_id)]
        if not services:
            services = [s for _u, s in await admin_phones(self.hass)]
        text = summary_words(summary)
        for service in dict.fromkeys(services):
            try:
                await self.hass.services.async_call("notify", service, {"title": "Welcome back", "message": text, "data": {"tag": f"{TAG}_back"}}, blocking=False)
            except Exception:  # noqa: BLE001
                pass

    # For the tile.

    def _rooms(self, steps: list[tuple[float, str, str]], until: float) -> list[dict[str, Any]]:
        by_room: dict[str, list[str]] = defaultdict(list)
        shades: list[str] = []
        for eid in dict.fromkeys(e for _, e, _ in steps):
            if eid.startswith("cover."):
                shades.append(eid)
            else:
                by_room[self._room(eid) or "Home"].append(eid)
        out = []
        for room, ids in by_room.items():
            lit = lanes(steps, ids, until)
            if lit:
                out.append({"name": room, "lanes": [[round(a), round(b)] for a, b in lit], "lights": len(ids)})
        out.sort(key=lambda r: r["lanes"][0][0])
        if shades:
            out.append({"name": "Shades", "shades": True, "lanes": [[round(a), round(b)] for a, b in lanes(steps, shades, until)], "lights": len(shades)})
        return out[:8]

    async def preview(self) -> dict[str, Any] | None:
        """What tonight would look like if everyone left now (Pro picture, before going out)."""
        now = dt_util.now()
        if not self.evening_started(now):
            sunset = self._sun(now.date(), SUN_EVENT_SUNSET)
            if sunset is not None:
                now = sunset - timedelta(seconds=DUSK_EARLY_S)
        plan = await self.make_plan(now)
        if plan is None:
            return None
        self._preview = {
            "model": plan["model"],
            "start": plan["start"],
            "until": plan["until"],
            "rooms": self._rooms(plan["steps"], plan["until"]),
        }
        return self._preview

    def state_word(self) -> str:
        run = self.data.get("run")
        if run:
            return "running"
        if not self.data.get("enabled") and not self.away_on(evening_of(dt_util.now())):
            return "off"
        if not self._everyone_away():
            return "ready"
        if self.data.get("asked") and time.time() - self.data["asked"] < ASKED_TTL_S:
            return "asked"
        evening = evening_of(dt_util.now()).isoformat()
        if self.data.get("declined") == evening:
            return "declined"
        return "waiting"

    def info(self) -> dict[str, Any]:
        run = self.data.get("run")
        pro = self.pro()
        out: dict[str, Any] = {
            "enabled": bool(self.data.get("enabled")),
            "ask": bool(self.data.get("ask", True)),
            "shades": bool(self.data.get("shades", True)),
            "trip": bool(self.data.get("trip")),
            "pro": pro,
            "state": self.state_word(),
            "away": self._everyone_away(),
            "lights": len(self.things(False)),
            "away_days": self.away_days(),
            "planned": self.away_on(evening_of(dt_util.now())),
        }
        sunset = self._sun(dt_util.now().date(), SUN_EVENT_SUNSET)
        if sunset is not None:
            out["dusk"] = (sunset - timedelta(seconds=DUSK_EARLY_S)).timestamp()
        if run:
            model = date.fromisoformat(run["model"])
            nxt = next(((at, e, s) for at, e, s in run["steps"] if at > run.get("at", 0)), None)
            out["run"] = {
                "model": run["model"],
                "weekday": model.strftime("%A"),
                "weeks": run.get("weeks", 1),
                "start": run["start"],
                "until": run["until"],
                "done": run.get("done", 0),
                "left": len(run.get("left", [])),
                "next": {"at": nxt[0], "room": self._room(nxt[1]), "state": nxt[2]} if nxt else None,
                # The picture is Pro; the free tile shows the line only.
                "rooms": self._rooms(run["steps"], run["until"]) if pro else [],
            }
        last = self.data.get("last")
        if last and time.time() - last.get("at", 0) < LAST_S and pro:
            out["last"] = {**last, "words": summary_words(last)} if not last.get("none") else last
        elif last and last.get("none") and time.time() - last.get("at", 0) < LAST_S:
            out["last"] = last
        return out

    # Days away, from the calendar's year page.

    def away_days(self) -> list[dict[str, str]]:
        return [r for r in self.data.get("away") or [] if isinstance(r, dict) and r.get("from") and r.get("to")]

    def away_on(self, evening: date) -> bool:
        key = evening.isoformat()
        return any(r["from"] <= key <= r["to"] for r in self.away_days())

    def set_away(self, start: date, end: date, on: bool) -> list[dict[str, str]]:
        self.data["away"] = merge_away(self.away_days(), start, end, on, dt_util.now().date())
        self._tell()
        return self.data["away"]

    async def set(self, change: dict[str, Any]) -> None:
        for key in ("enabled", "ask", "shades"):
            if key in change:
                self.data[key] = bool(change[key])
        if change.get("enabled") is False and self.data.get("run"):
            await self.stop("asked")
        self._tell()


def _plain(state: str | None) -> str | None:
    """On, off, open or closed; anything else (opening, unavailable) is no step."""
    return state if state in ("on", "off", "open", "closed") else None


def _clock(ts: float | None) -> str:
    if not ts:
        return ""
    t = dt_util.as_local(dt_util.utc_from_timestamp(ts))
    return t.strftime("%I:%M %p").lstrip("0")


def summary_words(s: dict[str, Any]) -> str:
    """One calm sentence for the phone and the tile: what the home did while everyone was out."""
    if s.get("none"):
        return "There was no evening in the history to follow yet."
    lights = s.get("lights", 0)
    rooms = s.get("rooms") or []
    where = ""
    if rooms:
        where = rooms[0] if len(rooms) == 1 else ", ".join(rooms[:-1]) + f" and {rooms[-1]}"
        where = f" in the {where}" if len(rooms) <= 3 else f" in {len(rooms)} rooms"
    lit = f"{lights} light{'s' if lights != 1 else ''}{where}" if lights else "The lights"
    span = ""
    if s.get("first_on") and s.get("last_off") and s["last_off"] > s["first_on"]:
        span = f" from {_clock(s['first_on'])} to {_clock(s['last_off'])}"
    shades = " The shades closed for the night." if s.get("shades") else ""
    return f"While you were out, {lit} came on and went off{span}, like a {s.get('weekday', 'usual')} evening at home.{shades}"


async def async_setup(hass: HomeAssistant) -> None:
    store = LivedIn(hass)
    await store.async_load()
    hass.data[LIVED_IN] = store
    for command in (ws_subscribe, ws_set, ws_start, ws_stop, ws_preview, ws_away):
        websocket_api.async_register_command(hass, command)

    async def lived_in(call: ServiceCall) -> None:
        if call.data["on"]:
            await store.start()
        else:
            await store.stop("asked")

    hass.services.async_register(DOMAIN, "lived_in", lived_in, schema=vol.Schema({vol.Required("on"): cv.boolean}))


@websocket_api.websocket_command({vol.Required("type"): "hadash/lived_in/subscribe"})
@callback
def ws_subscribe(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    store: LivedIn = hass.data[LIVED_IN]

    @callback
    def forward(info: dict[str, Any]) -> None:
        connection.send_message(websocket_api.event_message(msg["id"], info))

    connection.subscriptions[msg["id"]] = store.async_listen(forward)
    connection.send_result(msg["id"])
    forward(store.info())


@websocket_api.websocket_command(
    {
        vol.Required("type"): "hadash/lived_in/set",
        vol.Optional("enabled"): bool,
        vol.Optional("ask"): bool,
        vol.Optional("shades"): bool,
    }
)
@websocket_api.async_response
async def ws_set(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    store: LivedIn = hass.data[LIVED_IN]
    await store.set({k: v for k, v in msg.items() if k in ("enabled", "ask", "shades")})
    connection.send_result(msg["id"], store.info())


@websocket_api.websocket_command({vol.Required("type"): "hadash/lived_in/start"})
@websocket_api.async_response
async def ws_start(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    store: LivedIn = hass.data[LIVED_IN]
    started = await store.start()
    connection.send_result(msg["id"], {"started": started, **store.info()})


@websocket_api.websocket_command({vol.Required("type"): "hadash/lived_in/stop"})
@websocket_api.async_response
async def ws_stop(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    store: LivedIn = hass.data[LIVED_IN]
    await store.stop("asked")
    connection.send_result(msg["id"], store.info())


@websocket_api.websocket_command({vol.Required("type"): "hadash/lived_in/preview"})
@websocket_api.async_response
async def ws_preview(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    store: LivedIn = hass.data[LIVED_IN]
    if not store.pro():
        connection.send_result(msg["id"], {"pro": False})
        return
    connection.send_result(msg["id"], {"pro": True, "tonight": await store.preview()})


@websocket_api.websocket_command(
    {
        vol.Required("type"): "hadash/lived_in/away",
        vol.Optional("from"): cv.date,
        vol.Optional("to"): cv.date,
        vol.Optional("on", default=True): bool,
    }
)
@callback
def ws_away(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """The days away. With "from" and "to": adds them (on) or takes away every range they touch (on: false)."""
    store: LivedIn = hass.data[LIVED_IN]
    if "from" in msg and "to" in msg:
        from .camera_ask import guests_here  # noqa: PLC0415

        if guests_here(hass):
            # Guest mode or a rental stay: guests read the calendar but never say when the home is empty.
            connection.send_error(msg["id"], "guests", "Days away cannot be changed while guests are here")
            return
        store.set_away(msg["from"], msg["to"], msg["on"])
    connection.send_result(msg["id"], {"days": store.away_days(), "enabled": bool(store.data.get("enabled")), "lights": len(store.things(False))})
