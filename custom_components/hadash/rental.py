"""Rental mode: a holiday rental's wall tablets, run by Home Assistant (theme.rental of the published layout).

It is its own mode, apart from guest mode. The tablets show the welcome, the house guide and the checkout list
(renderer/src/lib/rental.svelte.ts); here the stay lives, so every tablet of the house shows the same ticks, note and
language, and the host's phone hears what matters. Nothing here watches the guests: no cameras, no history, no sound.

Free: the stay from the dates typed in the studio, shared ticks and language.
Pro:
1. The booking calendar (theme.rental.calendar) starts and ends each stay. A booking site's calendar link gives no
   name ("Reserved"), so on arrival day the host's phone asks for the guest's first name (a reply box).
2. "Guests arrived" when a door first opens in the stay (or a tablet is first touched), "Guests left" with the
   checklist and the guest's note.
3. Later checkout: the guest asks on the tablet, the host taps Yes or No on the phone.
4. After checkout the house resets (lights off, music stopped, heat down) and the tablet forgets the guest.
5. The cleaner taps "Cleaning done"; the host's phone says the house is ready.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import date, datetime, timedelta
import logging
import re
import time
from typing import Any

import voluptuous as vol

from homeassistant.components import websocket_api
from homeassistant.const import EVENT_HOMEASSISTANT_STOP, EVENT_STATE_CHANGED
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import DOMAIN, PRO, STORAGE_VERSION
from .helper_phone import admin_phones

_LOGGER = logging.getLogger(__name__)

RENTAL = "hadash_rental"
STORAGE_KEY = "hadash.rental"
LATER_YES = "HADASH_RENTAL_LATER_YES"
LATER_NO = "HADASH_RENTAL_LATER_NO"
NAME = "HADASH_RENTAL_NAME_"
TIME = re.compile(r"^(\d{1,2}):(\d{2})$")
DAY = re.compile(r"^\d{4}-\d{2}-\d{2}$")
# The calendar is read again this often, and a day ahead of a stay.
CALENDAR_S = 900
# A door that opens counts as the guests' arrival.
DOOR_CLASSES = {"door", "opening", "garage_door"}
LANGS = {"en", "fr", "de", "es", "nl"}


def settings_of(layout: dict[str, Any] | None) -> dict[str, Any]:
    theme = (layout or {}).get("theme")
    r = theme.get("rental") if isinstance(theme, dict) else None
    return r if isinstance(r, dict) else {}


def at_time(day: date, hhmm: str | None, default: str) -> datetime:
    m = TIME.match(str(hhmm or "")) or TIME.match(default)
    assert m
    return datetime(day.year, day.month, day.day, int(m[1]), int(m[2]), tzinfo=dt_util.get_default_time_zone())


def _day(value: Any) -> date | None:
    """A calendar start or end as a local day: "2026-12-19" (all day) or a date-time."""
    s = str(value or "")
    if DAY.match(s):
        return date.fromisoformat(s)
    parsed = dt_util.parse_datetime(s)
    return dt_util.as_local(parsed).date() if parsed else None


def stays_from_events(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Bookings as stays: {key, from, to}. An all-day booking ends on its checkout day (the end is not included)."""
    out = []
    for e in events:
        a, b = _day(e.get("start")), _day(e.get("end"))
        if a is None or b is None or b <= a:
            continue
        out.append({"key": a.isoformat(), "from": a.isoformat(), "to": b.isoformat()})
    return sorted(out, key=lambda s: s["from"])


def pick_stay(stays: list[dict[str, Any]], now: datetime, checkout: str | None) -> dict[str, Any] | None:
    """The stay that is on now, else the next one."""
    for s in stays:
        if at_time(date.fromisoformat(s["to"]), checkout, "11:00") > now:
            return s
    return None


def clock(d: datetime) -> str:
    """3:42 PM."""
    return f"{d:%I:%M %p}".lstrip("0")


def leave_words(done: int, total: int, note: str) -> str:
    """The host's "Guests left" line."""
    parts = []
    if total:
        parts.append(f"Checklist {done} of {total}.")
    parts.append(f"Their note: “{note}”" if note else "No note.")
    return " ".join(parts)


class Rental:
    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self.store: Store[dict[str, Any]] = Store(hass, STORAGE_VERSION, STORAGE_KEY)
        self.data: dict[str, Any] = {}
        self.calendar_stays: list[dict[str, Any]] = []
        self._calendar_at = 0.0
        self._listeners: set[Callable[[dict[str, Any]], None]] = set()

    async def async_load(self) -> None:
        self.data = await self.store.async_load() or {}

    def _save(self) -> None:
        self.store.async_delay_save(lambda: self.data, 1)
        s = self.summary()
        for cb in list(self._listeners):
            cb(s)

    def async_listen(self, cb: Callable[[dict[str, Any]], None]) -> Callable[[], None]:
        self._listeners.add(cb)
        return lambda: self._listeners.discard(cb)

    def pro(self) -> bool:
        manager = self.hass.data.get(PRO)
        if manager is None:
            return True
        try:
            return bool(manager.pro_now())
        except Exception:  # noqa: BLE001 - a license problem never stops a stay
            return True

    @property
    def settings(self) -> dict[str, Any]:
        store = self.hass.data.get(DOMAIN)
        return settings_of(getattr(store, "layout", None))

    # ---- The stay ----

    def stay(self, now: datetime | None = None) -> dict[str, Any] | None:
        """The stay this house is in or waits for: {key, from, to, name, checkout, in}."""
        r = self.settings
        if not r.get("on"):
            return None
        now = now or dt_util.now()
        if r.get("calendar") and self.pro():
            # The guests who are here stay the current stay until they leave, even after a later checkout.
            here = self.data.get("stay") if self.data.get("phase") == "stay" else None
            out = dt_util.parse_datetime(str(self.data.get("checkout") or ""))
            s = next((x for x in self.calendar_stays if x["key"] == here), None) if here and out and now < out else None
            s = s or pick_stay(self.calendar_stays, now, r.get("checkout"))
            if s is None:
                return None
            s = {**s, "name": (self.data.get("names") or {}).get(s["key"]) or ""}
        elif r.get("from") and r.get("to") and DAY.match(str(r["from"])) and DAY.match(str(r["to"])):
            s = {"key": f"{r['from']}/{r['to']}", "from": r["from"], "to": r["to"], "name": r.get("name") or ""}
        else:
            return {"key": "always", "from": None, "to": None, "name": r.get("name") or "", "checkout": None, "in": True}
        later = self.data.get("later") or {}
        hhmm = later.get("time") if later.get("answer") == "yes" and later.get("stay") == s["key"] else r.get("checkout")
        leave = at_time(date.fromisoformat(s["to"]), hhmm, "11:00")
        # A stay starts at check-in time, so the hours between two bookings belong to the cleaner.
        start = at_time(date.fromisoformat(s["from"]), r.get("checkin"), "15:00")
        return {**s, "checkout": leave.isoformat(), "in": start <= now < leave}

    def summary(self) -> dict[str, Any]:
        s = self.stay()
        d = self.data
        mine = bool(s) and d.get("stay") == s["key"]
        later = d.get("later") if mine and (d.get("later") or {}).get("stay") == s["key"] else None
        return {
            "on": bool(self.settings.get("on")),
            "pro": self.pro(),
            "stay": s,
            # stay: a guest is here (or due today); cleaning: they left; ready: the cleaner is done.
            "phase": d.get("phase", "stay") if mine else "stay" if s and s["in"] else d.get("phase", "ready"),
            "done": d.get("done", []) if mine else [],
            "lang": d.get("lang") if mine else None,
            "voice": bool(d.get("voice")) if mine else False,
            "arrived": d.get("arrived") if mine else None,
            "later": later,
            "sent": bool(d.get("note_sent")) if mine else False,
        }

    async def tick(self, now: datetime | None = None) -> None:
        """Each minute: the calendar, a new stay, the name question, checkout time."""
        now = now or dt_util.now()
        r = self.settings
        if not r.get("on"):
            return
        if r.get("calendar") and self.pro() and time.time() - self._calendar_at > CALENDAR_S:
            await self._read_calendar(str(r["calendar"]), now)
        # Checkout time: the stay in the store ends, even when the calendar already shows the next booking.
        out = dt_util.parse_datetime(str(self.data.get("checkout") or ""))
        if self.data.get("phase") == "stay" and out is not None and now >= out:
            await self.leave("time")
        s = self.stay(now)
        if s is None:
            return
        if self.data.get("stay") != s["key"] and s["in"]:
            if self.data.get("phase") == "stay" and out is not None and now < out and r.get("calendar"):
                return  # the guests who are here have not left yet
            if self.data.get("phase") == "stay" and self.data.get("stay") and not r.get("calendar"):
                # The host changed the dates of the stay that is on: it goes on.
                self.data["stay"] = s["key"]
            else:
                # A new stay starts clean: nothing of the last guest is kept.
                names = self.data.get("names") or {}
                asked = self.data.get("asked") or {}
                keep = lambda d: {k: v for k, v in d.items() if k >= (s["from"] or "")}  # noqa: E731
                self.data = {"stay": s["key"], "phase": "stay", "names": keep(names), "asked": keep(asked)}
            self._save()
        if self.data.get("stay") == s["key"] and (self.data.get("checkout"), self.data.get("name")) != (s["checkout"], s["name"]):
            self.data.update({"checkout": s["checkout"], "name": s["name"]})
            self._save()
        arrival_day = s["from"] == now.date().isoformat() and now.hour >= 9
        if (s["in"] or arrival_day) and r.get("calendar") and self.pro() and not s["name"] and not (self.data.get("asked") or {}).get(s["key"]):
            await self._ask_name(s)

    async def _read_calendar(self, calendar: str, now: datetime) -> None:
        self._calendar_at = time.time()
        try:
            resp = await self.hass.services.async_call(
                "calendar", "get_events",
                {"entity_id": calendar, "start_date_time": (now - timedelta(days=40)).isoformat(), "end_date_time": (now + timedelta(days=90)).isoformat()},
                blocking=True, return_response=True,
            )
        except Exception:  # noqa: BLE001 - a calendar that does not answer keeps the stays we had
            _LOGGER.warning("Rental mode: the booking calendar %s did not answer", calendar)
            return
        events = ((resp or {}).get(calendar) or {}).get("events") or []
        self.calendar_stays = stays_from_events(events)

    # ---- The host's phone ----

    async def _phones(self, title: str, message: str, data: dict[str, Any] | None = None) -> int:
        if not self.pro():
            return 0
        phones = await admin_phones(self.hass)
        for _user, service in phones:
            try:
                await self.hass.services.async_call("notify", service, {"title": title, "message": message, **({"data": data} if data else {})}, blocking=False)
            except Exception:  # noqa: BLE001 - one phone that fails must not stop the others
                _LOGGER.warning("Rental mode: could not reach %s", service)
        return len(phones)

    async def _ask_name(self, s: dict[str, Any]) -> None:
        self.data.setdefault("asked", {})[s["key"]] = time.time()
        self._save()
        d = date.fromisoformat(s["from"])
        day = f"{d:%A} {d.day} {d:%B}"
        await self._phones(
            "Guests arrive " + ("today" if s["from"] == dt_util.now().date().isoformat() else day),
            "What is their first name? The tablet welcomes them by name.",
            {"tag": f"rental_name_{s['key']}", "actions": [{"action": f"{NAME}{s['key']}", "title": "Type the name", "behavior": "textInput", "textInputButtonTitle": "Save"}]},
        )

    async def arrived(self, how: str) -> None:
        s = self.stay()
        if not s or not s["in"] or self.data.get("stay") != s["key"] or self.data.get("arrived"):
            return
        self.data["arrived"] = time.time()
        self._save()
        when = clock(dt_util.now())
        line = f"The front door opened at {when}." if how == "door" else f"The tablet was first touched at {when}."
        await self._phones(f"{s['name']} arrived" if s["name"] else "Guests arrived", line + " The welcome is on the tablet.")

    async def ask_later(self, hhmm: str) -> bool:
        s = self.stay()
        if not s or not s["in"] or not TIME.match(hhmm) or not self.pro():
            return False
        self.data["later"] = {"stay": s["key"], "time": hhmm, "answer": None, "at": time.time()}
        self._save()
        who = s["name"] or "Your guests"
        nice = clock(at_time(date.today(), hhmm, hhmm))
        phones = await self._phones(
            "Later checkout?", f"{who} would like to leave at {nice} instead.",
            {"tag": "rental_later", "actions": [{"action": LATER_YES, "title": "Yes"}, {"action": LATER_NO, "title": "No"}]},
        )
        if not phones:
            self.data["later"]["answer"] = "none"
            self._save()
        return phones > 0

    async def leave(self, how: str, note: str = "") -> None:
        """The guests leave: the host hears it, the house resets, the tablet forgets them."""
        if not self.data.get("stay") or self.data.get("phase") != "stay":
            return
        name = str(self.data.get("name") or "")
        r = self.settings
        tasks = [t for t in (r.get("list") or []) if str(t).strip()]
        done = len([t for t in self.data.get("done", []) if t in tasks])
        note = (note or "").strip()[:500]
        pro = self.pro()
        self.data.update({"phase": "cleaning" if pro else "ready", "left": time.time(), "done": [], "lang": None, "voice": False, "note_sent": bool(note)})
        self._save()
        when = clock(dt_util.now())
        await self._phones(f"{name} left" if name else "Guests left", f"{when}. " + leave_words(done, len(tasks), note))
        if pro and r.get("reset", True):
            await self.reset(float(r.get("resetTemp") or 16))

    async def reset(self, heat: float) -> None:
        """The house between guests: lights off, music stopped, heat down (cooling up)."""
        hass = self.hass
        lights = [s.entity_id for s in hass.states.async_all("light") if s.state == "on" and not s.attributes.get("entity_id")]
        playing = [s.entity_id for s in hass.states.async_all("media_player") if s.state == "playing"]
        try:
            if lights:
                await hass.services.async_call("light", "turn_off", {"entity_id": lights}, blocking=False)
            if playing:
                await hass.services.async_call("media_player", "media_stop", {"entity_id": playing}, blocking=False)
            for c in hass.states.async_all("climate"):
                if c.state == "heat":
                    await hass.services.async_call("climate", "set_temperature", {"entity_id": c.entity_id, "temperature": heat}, blocking=False)
                elif c.state == "cool":
                    await hass.services.async_call("climate", "set_temperature", {"entity_id": c.entity_id, "temperature": 27}, blocking=False)
        except Exception:  # noqa: BLE001 - one device that fails must not stop the rest
            _LOGGER.warning("Rental mode: the house reset did not finish", exc_info=True)

    async def cleaned(self) -> None:
        if self.data.get("phase") != "cleaning":
            return
        if self.data.get("stay") == "always":
            # A house without dates has one long stay: the next guest starts it again.
            self.data = {"stay": "", "phase": "ready", "names": self.data.get("names") or {}, "asked": self.data.get("asked") or {}}
        else:
            self.data["phase"] = "ready"
        self._save()
        await self._phones("Ready for the next guest", "Cleaning is done.")

    # ---- The tablets ----

    def mine(self) -> bool:
        s = self.stay()
        return bool(s) and s["in"] and self.data.get("stay") == s["key"]

    def set_done(self, task: str, done: bool) -> None:
        if not self.mine():
            return
        tasks = [t for t in self.data.get("done", []) if t != task]
        self.data["done"] = [*tasks, task] if done else tasks
        self._save()

    def set_lang(self, lang: str | None, voice: bool | None) -> None:
        if not self.mine():
            return
        if lang is not None:
            self.data["lang"] = lang if lang in LANGS else None
        if voice is not None:
            self.data["voice"] = voice
        self._save()

    async def pressed(self, event: Event) -> None:
        action = str(event.data.get("action") or "")
        if not action.startswith(("HADASH_RENTAL_",)):
            return
        user = await self.hass.auth.async_get_user(event.context.user_id) if event.context.user_id else None
        if user is None or not user.is_admin:
            _LOGGER.warning("Rental mode: a phone that is not an administrator's pressed a button; ignored")
            return
        if action.startswith(NAME):
            name = str(event.data.get("reply_text") or "").strip()[:60]
            if name:
                self.data.setdefault("names", {})[action[len(NAME):]] = name
                self._save()
            return
        later = self.data.get("later")
        if later and later.get("answer") is None and action in (LATER_YES, LATER_NO):
            later["answer"] = "yes" if action == LATER_YES else "no"
            s = self.stay()
            if s and s["key"] == self.data.get("stay"):
                self.data["checkout"] = s["checkout"]
            self._save()

    @callback
    @callback
    def state_changed(self, event: Event) -> None:
        new = event.data.get("new_state")
        old = event.data.get("old_state")
        if new is None or new.domain != "binary_sensor" or new.state != "on" or (old is not None and old.state == "on"):
            return
        if new.attributes.get("device_class") in DOOR_CLASSES and not self.data.get("arrived") and self.mine():
            self.hass.async_create_task(self.arrived("door"))


def _rental(hass: HomeAssistant) -> Rental:
    return hass.data[RENTAL]


@websocket_api.websocket_command({vol.Required("type"): "hadash/rental/subscribe"})
@websocket_api.async_response
async def ws_subscribe(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    r = _rental(hass)
    await r.tick()

    @callback
    def changed(s: dict[str, Any]) -> None:
        connection.send_message(websocket_api.event_message(msg["id"], s))

    connection.subscriptions[msg["id"]] = r.async_listen(changed)
    connection.send_result(msg["id"])
    changed(r.summary())


@websocket_api.websocket_command({
    vol.Required("type"): "hadash/rental/do",
    vol.Required("what"): vol.In(["done", "lang", "hello", "later", "goodbye", "cleaned"]),
    vol.Optional("task"): str,
    vol.Optional("done"): bool,
    vol.Optional("lang"): vol.Any(None, str),
    vol.Optional("voice"): bool,
    vol.Optional("time"): str,
    vol.Optional("note"): str,
})
@websocket_api.async_response
async def ws_do(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """What a guest or the cleaner does at a tablet."""
    r = _rental(hass)
    what = msg["what"]
    ok: Any = True
    if what == "done":
        r.set_done(str(msg.get("task") or "")[:200], bool(msg.get("done")))
    elif what == "lang":
        r.set_lang(msg.get("lang", None) if "lang" in msg else None, msg.get("voice"))
    elif what == "hello":
        await r.arrived("tablet")
    elif what == "later":
        ok = await r.ask_later(str(msg.get("time") or ""))
    elif what == "goodbye":
        await r.leave("goodbye", str(msg.get("note") or ""))
    elif what == "cleaned":
        await r.cleaned()
    connection.send_result(msg["id"], {"ok": ok, **r.summary()})


async def async_setup(hass: HomeAssistant) -> None:
    r = hass.data[RENTAL] = Rental(hass)
    await r.async_load()
    unsubs: list[Callable[[], None]] = []

    async def minute(_now: datetime) -> None:
        await r.tick()

    unsubs.append(hass.bus.async_listen("mobile_app_notification_action", r.pressed))
    unsubs.append(hass.bus.async_listen(EVENT_STATE_CHANGED, r.state_changed))
    unsubs.append(async_track_time_interval(hass, minute, timedelta(seconds=60), cancel_on_shutdown=True))
    store = hass.data.get(DOMAIN)
    if store is not None and hasattr(store, "async_listen"):
        # A new publish (dates, name, calendar) reaches the tablets at once.
        @callback
        def published(_layout: Any) -> None:
            hass.async_create_task(_refresh(r))

        stop_store = store.async_listen(published)
        if callable(stop_store):
            unsubs.append(stop_store)

    # Nothing of Rental mode keeps running once Home Assistant stops.
    @callback
    def on_stop(_event: Event) -> None:
        while unsubs:
            unsubs.pop()()

    hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, on_stop)
    for cmd in (ws_subscribe, ws_do):
        websocket_api.async_register_command(hass, cmd)


async def _refresh(r: Rental) -> None:
    r._calendar_at = 0
    await r.tick()
    r._save()
