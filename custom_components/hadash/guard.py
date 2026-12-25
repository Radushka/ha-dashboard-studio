"""Guard mode: while the house is empty, the wall tablets keep watch, and the house tells one calm story.

Radu (15 Dec 2026): "if I want to keep tabs on what's happening in my home and I have tablets all around the house,
I should be able to use the tablet's cameras to check if everything is fine." The plan he agreed is in the project
files (guard-mode/index.html).

How it works:
1. Arm. Guard mode turns on by itself when everyone has been away for AUTO_AWAY_S (and guest mode is off) and no
   phone answered "I am home" within ASK_S, or when
   someone asks (the Guard tile, the alarm panel, "Okay Nabu, guard the house"). Asked while someone is home, it
   waits and starts the moment the last person leaves. It never runs while anyone is home.
2. Watch. Each tablet that the studio ticked sends what its camera noticed while armed: how many faces, and plain
   movement. Only numbers leave the tablet. A face only counts when it is new (more faces than the tablet has seen
   since arming), so a poster or a photo on the wall never sends an alert. Plain movement on a tablet only goes in
   the log: a cat, or a lamp that Lived-in while away turned on, also moves the picture.
3. Join. Doors and windows that open, the home's own motion and person sensors and locks that open join the same
   story: "Front door opened, then a person in the kitchen" is one alert. A story stays open for INCIDENT_S after its
   last line.
4. Tell. Every administrator's phone gets one alert. New lines change the same alert (same tag, quiet), so the
   phone does not buzz again and again. Pro: the tablet that saw the person sends one still picture, which goes in
   the alert; it stays only in this Home Assistant and is deleted after STILL_KEEP_S.
5. Look in (Pro). An administrator can see a tablet's camera live from the phone, at most LOOK_S at a time, only
   while armed, nobody is home, guest mode is off, and nobody tapped "I am home" in the last HOME_PAUSE_S. The
   tablet always shows a red ring, the name of the person looking, and plays a chime: the tablet's code does that
   and no setting can turn it off. "I am home" on the tablet ends the look at once.
6. Disarm. The first family phone that comes home turns it off. From a tablet it needs the tablet PIN; from a
   phone or the studio it needs an administrator. Voice never turns it off: a stranger can talk too.
7. The log. Every arm, alert, look and disarm is written down; every adult sees it on the Guard tile, and nobody can
   edit it. Lines stay for LOG_KEEP_S.
8. Tamper. A ticked tablet that stops reporting while armed is told to the phones once.

Settings (the studio's Guard mode section, theme.guard on the main layout): {on, screens: [screen ids], auto,
pets}. "on" can only be set in the studio, which is for administrators.

Stored in .storage/hadash.guard: {armed, waiting, since, by, hold, log, stills: {id: time}}.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import timedelta
import logging
from pathlib import Path
import re
import secrets
import time
from typing import Any, Callable

from aiohttp import web
import voluptuous as vol

from homeassistant.components import websocket_api
from homeassistant.components.http import HomeAssistantView
from homeassistant.const import EVENT_HOMEASSISTANT_STARTED, EVENT_HOMEASSISTANT_STOP, EVENT_STATE_CHANGED
from homeassistant.core import CoreState, Event, HomeAssistant, callback
from homeassistant.helpers import area_registry as ar, device_registry as dr, entity_registry as er
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import DOMAIN, PRO, STORAGE_VERSION

_LOGGER = logging.getLogger(__name__)

GUARD = "hadash_guard"
STORAGE_KEY = "hadash.guard"
STILL_URL = "/api/hadash/guard/still/{still_id}"

AUTO_AWAY_S = 10 * 60
# Before it turns on by itself, Guard asks every family phone "Is anyone still home?" and waits this long.
# A phone that stays "away" at home (off the Wi-Fi, an old location) would else make the family a stranger (Radu, 23 Dec).
ASK_S = 5 * 60
INCIDENT_S = 10 * 60
LOOK_S = 120
HOME_PAUSE_S = 15 * 60
STILL_KEEP_S = 7 * 24 * 3600
LOG_KEEP_S = 30 * 24 * 3600
LOG_MAX = 400
# A ticked tablet that has not reported for this long while armed has stopped watching.
SILENT_S = 3 * 60
# A tablet that never reported this long after arming cannot watch (camera off or not allowed).
FIRST_LOOK_S = 90
# Tablet movement right after a light changed in its room is the light, not a person.
LIGHT_QUIET_S = 12
# Plain tablet movement goes in the log at most this often per room.
MOVED_LOG_S = 5 * 60
# Changes to the alert at most this often (the first one goes at once).
UPDATE_S = 20
# A still is asked once per story and tablet, and must come back within this long.
STILL_WAIT_S = 20
MAX_STILL = 600_000
MAX_FRAME = 120_000
# At most this many pictures a second reach the phone (the tablet sends about six).
FRAMES_PER_S = 8
TICK_S = 15

FAMILY = "HADASH_GUARD_FAMILY_"
OFF = "HADASH_GUARD_OFF_"
HOME = "HADASH_GUARD_HOME_"
ARM = "HADASH_GUARD_ARM_"
OPENS = ("door", "window", "garage_door", "opening")
SIGNS = ("motion", "occupancy", "presence")
PERSON = re.compile(r"\b(person|people|human|someone)\b", re.I)
NOT_A_SIGN = re.compile(r"\b(no|not|non|without|vacant|vacancy|empty|absent|absence|clear|cleared|unoccupied|fall|falls|fallen|down)\b", re.I)
PRIVATE = re.compile(r"bed|bath|toilet|wc|nursery|shower|chambre|salle de bain|schlaf|bad|dormitorio|baño|bano", re.I)


def config(layout: dict[str, Any] | None) -> dict[str, Any]:
    """The studio's Guard mode settings, read safely."""
    raw = ((layout or {}).get("theme") or {}).get("guard") or {}
    if not isinstance(raw, dict):
        raw = {}
    screens = [s for s in raw.get("screens") or [] if isinstance(s, str)]
    return {"on": raw.get("on") is True, "screens": screens, "auto": raw.get("auto") is not False, "pets": raw.get("pets") is True}


def clock(t: float) -> str:
    """2:14 PM, in the home's time."""
    d = dt_util.as_local(dt_util.utc_from_timestamp(t))
    return f"{d.hour % 12 or 12}:{d.minute:02d} {'AM' if d.hour < 12 else 'PM'}"


def is_private_room(name: str) -> bool:
    """A bedroom or a bathroom: left out unless ticked on purpose (the studio warns)."""
    return bool(PRIVATE.search(name or ""))


@dataclass
class Line:
    at: float
    text: str
    alert: bool = True


@dataclass
class Story:
    id: str
    started: float
    last: float
    lines: list[Line] = field(default_factory=list)
    sent_at: float = 0
    sent_lines: int = 0
    still: str | None = None
    asked_still: set[str] = field(default_factory=set)
    title: str = ""
    family: bool = False


@dataclass
class Look:
    id: str
    screen: str
    by: str
    user: str
    started: float
    send: Callable[[dict[str, Any]], None]
    frames: list[float] = field(default_factory=list)


@dataclass
class Tablet:
    screen: str
    send: Callable[[dict[str, Any]], None]


@dataclass
class Seen:
    looked_at: float = 0
    fewest: int | None = None
    people: int = 0
    moved_logged: float = 0
    told_silent: bool = False


class Guard:
    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self.store: Store = Store(hass, STORAGE_VERSION, STORAGE_KEY)
        self.data: dict[str, Any] = {"armed": False, "waiting": False, "since": 0, "by": "", "hold": False, "asking": 0, "log": [], "stills": {}}
        self.story: Story | None = None
        self.look: Look | None = None
        self.tablets: dict[int, Tablet] = {}
        self.seen: dict[str, Seen] = {}
        self.paused_until = 0.0
        self.away_since: float | None = None
        self.light_at: dict[str, float] = {}
        self.pending_still: dict[str, tuple[str, float]] = {}
        self._listeners: list[Callable[[], None]] = []
        self._unsubs: list[Callable[[], None]] = []
        self._send_task: asyncio.TimerHandle | None = None
        self.folder = Path(hass.config.path(".storage", "hadash_guard"))
        self._next = 1
        self.started_at = 0.0

    # ---- Starting and storing ----

    async def async_load(self) -> None:
        stored = await self.store.async_load()
        if isinstance(stored, dict):
            self.data.update({k: v for k, v in stored.items() if k in self.data})
        self._unsubs.append(self.hass.bus.async_listen(EVENT_STATE_CHANGED, self._changed))
        self._unsubs.append(async_track_time_interval(self.hass, self._tick, timedelta(seconds=TICK_S)))
        # Persons are judged only once Home Assistant has started: while it starts, a person who is home
        # can load as away for a moment, and Guard would arm (or lose a waiting ask) on that.
        running = self.hass.state is CoreState.running
        self.started_at = time.time() if running else 0.0
        if running:
            self.away_since = time.time() if self._house_empty() else None
        else:
            # Not kept in _unsubs: a one-time listener that already fired cannot be removed again at shutdown.
            self.hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STARTED, self._started)

    @callback
    def _started(self, _event: Event) -> None:
        self.started_at = time.time()
        self.away_since = time.time() if self._house_empty() else None
        self._people_changed()

    def stop(self) -> None:
        for u in self._unsubs:
            u()
        self._unsubs.clear()
        if self._send_task:
            self._send_task.cancel()

    def save(self) -> None:
        self.store.async_delay_save(lambda: self.data, 2)

    def listen(self, cb: Callable[[], None]) -> Callable[[], None]:
        self._listeners.append(cb)
        return lambda: self._listeners.remove(cb) if cb in self._listeners else None

    def changed(self) -> None:
        for cb in list(self._listeners):
            cb()
        for t in list(self.tablets.values()):
            t.send(self.tablet_state(t.screen))

    # ---- What the home says ----

    @property
    def cfg(self) -> dict[str, Any]:
        return config(self.hass.data[DOMAIN].layout if DOMAIN in self.hass.data else None)

    @property
    def pro(self) -> bool:
        pro = self.hass.data.get(PRO)
        # pro_now(), not state(): state() can start the trial, and the tile reads this on every open.
        return bool(pro) and pro.pro_now()

    @property
    def armed(self) -> bool:
        return bool(self.data["armed"])

    def _people(self) -> list[Any]:
        return self.hass.states.async_all("person")

    def _anyone_home(self) -> bool:
        """Someone is really home (a person entity says so). Used to turn Guard mode off when they come back."""
        from .presence import is_home  # noqa: PLC0415

        return any(is_home(self.hass, p) for p in self._people())

    def _house_empty(self) -> bool:
        """Sure that nobody is home: at least one person, and every person away. A person that is unknown or
        unavailable might be home, so the house is not empty then (the same rule as Lived-in)."""
        people = self._people()
        return bool(people) and not self._anyone_home() and all(p.state not in ("unknown", "unavailable") for p in people)

    def _guest_switch(self) -> bool:
        eid = er.async_get(self.hass).async_get_entity_id("switch", DOMAIN, "guest_mode")
        s = self.hass.states.get(eid) if eid else None
        return s is not None and s.state == "on"

    def _stay(self) -> bool:
        """A rental stay is running: guests live here even when the host's phone is away."""
        from .rental import RENTAL  # noqa: PLC0415

        rental = self.hass.data.get(RENTAL)
        if rental is None:
            return False
        try:
            s = rental.stay()
        except Exception:  # noqa: BLE001
            return False
        return bool(s) and bool(s.get("in"))

    def guest_mode(self) -> bool:
        """Guests are here: guest mode is on, or a rental stay is running."""
        return self._guest_switch() or self._stay()

    def _area_of_screen(self, screen: str) -> str | None:
        from .follow import FOLLOW  # noqa: PLC0415

        follow = self.hass.data.get(FOLLOW)
        return follow.area_of(screen) if follow else None

    def entity_area(self, entity_id: str) -> str | None:
        entry = er.async_get(self.hass).async_get(entity_id)
        if entry is None:
            return None
        if entry.area_id:
            return entry.area_id
        if entry.device_id and (device := dr.async_get(self.hass).async_get(entry.device_id)):
            return device.area_id
        return None

    def area_name(self, area: str | None) -> str:
        found = ar.async_get(self.hass).async_get_area(area) if area else None
        return found.name if found else ""

    def screen_name(self, screen: str) -> str:
        """The room of a screen ("Kitchen"), else the screen's own name."""
        name = self.area_name(self._area_of_screen(screen))
        if name:
            return name
        layout = self.hass.data[DOMAIN].layout or {}
        for s in layout.get("screens") or []:
            if isinstance(s, dict) and s.get("id") == screen:
                return str(s.get("name") or screen)
        return str(layout.get("title") or "Main screen") if screen == "" else screen

    def _name(self, entity_id: str, state: Any = None) -> str:
        state = state or self.hass.states.get(entity_id)
        name = str(state.attributes.get("friendly_name") or "") if state else ""
        return name or entity_id.split(".", 1)[-1].replace("_", " ")

    def _own(self, entity_id: str) -> bool:
        entry = er.async_get(self.hass).async_get(entity_id)
        return bool(entry and entry.platform == DOMAIN)

    # ---- The log ----

    def log(self, text: str, kind: str = "note", **extra: Any) -> None:
        now = time.time()
        self.data["log"] = [x for x in self.data["log"] if now - float(x.get("at", 0)) < LOG_KEEP_S][-(LOG_MAX - 1) :]
        self.data["log"].append({"at": now, "kind": kind, "text": text, **extra})
        self.save()

    # ---- Arming ----

    def can_arm(self) -> str | None:
        """Why Guard mode cannot start, or None."""
        cfg = self.cfg
        if not cfg["on"]:
            return "off"
        if not cfg["screens"] and not self._home_sensors():
            return "nothing"
        return None

    def _home_sensors(self) -> list[str]:
        return [
            s.entity_id
            for s in self.hass.states.async_all("binary_sensor")
            if s.attributes.get("device_class") in OPENS + SIGNS and not self._own(s.entity_id)
        ]

    def arm(self, by: str, who: str = "") -> dict[str, Any]:
        """Turns Guard mode on, or makes it wait until everyone has left. Returns {state} or {error}."""
        why = self.can_arm()
        if why:
            return {"error": why}
        if self.armed:
            return {"state": "armed"}
        if self.guest_mode() or (self._people() and not self._house_empty()):
            self.data.update(waiting=True, by=by, hold=False)
            self.log(f"{who or 'Someone'} asked for Guard mode. It starts when everyone has left.", "ask")
            self.save()
            self.changed()
            return {"state": "waiting"}
        self._arm_now(by, who)
        return {"state": "armed"}

    def _arm_now(self, by: str, who: str = "") -> None:
        now = time.time()
        if self.data.get("asking"):
            self._end_ask()
        self.data.update(armed=True, waiting=False, since=now, by=by, hold=False)
        self.seen = {}
        self.story = None
        self.paused_until = 0
        words = {"away": "Guard mode is on. Everyone has left.", "voice": "Guard mode is on, asked by voice."}
        self.log(words.get(by) or f"Guard mode is on. {who or 'Someone'} turned it on.", "on")
        self.save()
        self.changed()
        if by == "away":
            self.hass.async_create_task(self._tell_armed())

    def disarm(self, by: str, who: str = "") -> None:
        if not self.armed and not self.data["waiting"]:
            return
        was_armed = self.armed
        since = float(self.data.get("since") or 0)
        quiet = was_armed and not any(x.get("kind") == "alert" and float(x.get("at", 0)) >= since for x in self.data["log"])
        self.end_look("off")
        # Turned off while the house is still empty: it does not turn itself on again until someone came home.
        # A guest stay needs no hold: the stay itself keeps Guard off, and the host may live elsewhere.
        self.data.update(armed=False, waiting=False, hold=by != "guests" and not self._anyone_home())
        if self.story and self.story.sent_at:
            self.hass.async_create_task(self._clear_alert(self.story))
        self.story = None
        words = {
            "home": f"Guard mode is off. {who or 'Someone'} came home.",
            "family": f"Guard mode is off. {who or 'Someone'} said it is family.",
            "guests": "Guard mode is off. A guest stay has started.",
        }
        self.log(words.get(by) or f"Guard mode is off. {who or 'Someone'} turned it off.", "off")
        self.save()
        self.changed()
        if by == "home" and was_armed and quiet and self.pro:
            self.hass.async_create_task(self._all_quiet(who, time.time() - since))

    # ---- Signs ----

    def watching(self, screen: str) -> bool:
        return self.armed and screen in self.cfg["screens"]

    @callback
    def see(self, screen: str, people: int | None = None, moved: bool = False) -> None:
        """What a ticked tablet noticed while armed: a face count (every few seconds), or plain movement."""
        if not self.watching(screen):
            return
        now = time.time()
        s = self.seen.setdefault(screen, Seen())
        s.looked_at = now
        if s.told_silent:
            s.told_silent = False
            self.log(f"The {self.screen_name(screen).lower()} tablet is watching again.", "tablet")
        room = self.screen_name(screen)
        if people is not None:
            # A face only counts when it is new: a poster or a photo seen from the first look sets the tablet's
            # baseline (the fewest faces since arming), and only faces above it count.
            s.fewest = people if s.fewest is None else min(s.fewest, people)
            new = people - s.fewest
            if new > s.people:
                self.add("A person in the " + room.lower() if new == 1 else f"{new} people in the {room.lower()}", True, screen=screen)
            s.people = new
            return
        if moved:
            area = self._area_of_screen(screen)
            if area and now - self.light_at.get(area, 0) < LIGHT_QUIET_S:
                return
            if self.story and now - self.story.last < INCIDENT_S:
                # Something already happened: movement belongs to the same story, but does not buzz the phone.
                if now - s.moved_logged > 60:
                    s.moved_logged = now
                    self.add(f"Something moved in the {room.lower()}", False)
                return
            if now - s.moved_logged > MOVED_LOG_S:
                s.moved_logged = now
                self.log(f"Something moved in the {room.lower()}. It could be a pet or the light.", "moved")
                self.changed()

    @callback
    def _changed(self, event: Event) -> None:
        new, old = event.data.get("new_state"), event.data.get("old_state")
        if new is None:
            return
        eid = new.entity_id
        domain = new.domain
        if domain == "person":
            self._people_changed()
            return
        if domain == "switch" and eid.endswith("guest_mode"):
            self._people_changed()
            return
        if domain == "light" and old is not None and old.state != new.state:
            area = self.entity_area(eid)
            if area:
                self.light_at[area] = time.time()
            return
        if not self.armed or old is None or old.state == new.state or self._own(eid):
            return
        if domain == "lock" and new.state in ("unlocked", "open", "opening") and old.state not in ("unavailable", "unknown"):
            self.add(f"The {self._name(eid, new)} was unlocked", True)
            return
        if domain != "binary_sensor" or new.state != "on" or old.state != "off":
            return
        dc = new.attributes.get("device_class")
        name = self._name(eid, new)
        if dc in OPENS:
            self.add(f"{name} opened" if name[:1].isupper() else f"The {name} opened", True)
        elif dc in SIGNS:
            words = f"{eid.split('.', 1)[-1].replace('_', ' ')} {name}"
            if NOT_A_SIGN.search(words):
                return
            area = self.area_name(self.entity_area(eid))
            if PERSON.search(words):
                self.add(f"A person at the {area.lower()}" if area else f"{name}: a person", True)
            else:
                where = f"the {area.lower()}" if area else name
                # With pets in the house, a motion sensor alone is only a line in the story or the log.
                self.add(f"Movement in {where}", not self.cfg["pets"])

    def _people_changed(self) -> None:
        if not self.started_at:
            return
        home = self._anyone_home()
        now = time.time()
        if home:
            self.away_since = None
            if self.data.get("asking"):
                self._end_ask()
            if self.data.get("hold"):
                self.data["hold"] = False
                self.save()
            if self.armed:
                who = next((self._name(p.entity_id, p) for p in self._people() if self._is_home(p)), "")
                self.disarm("home", who.split(" ")[0])
            return
        if self.away_since is None:
            self.away_since = now
        if self.data["waiting"] and not self.guest_mode() and self._house_empty():
            self._arm_now(self.data.get("by") or "tile")

    def _is_home(self, p: Any) -> bool:
        from .presence import is_home  # noqa: PLC0415

        return is_home(self.hass, p)

    # ---- The story and the alert ----

    def add(self, text: str, alert: bool, screen: str | None = None) -> None:
        if not self.armed:
            return
        now = time.time()
        story = self.story
        if story is None or now - story.last > INCIDENT_S:
            if not alert:
                self.log(text + ".", "moved")
                self.changed()
                return
            story = self.story = Story(secrets.token_hex(4), now, now)
        if story.lines and story.lines[-1].text == text and now - story.lines[-1].at < 60:
            story.last = now
            return
        story.lines.append(Line(now, text, alert))
        story.last = now
        if alert and not story.title:
            story.title = text.replace("A person in the", "Someone is in the").replace("A person at the", "Someone is at the")
        self.log(text + ".", "alert" if alert else "moved", story=story.id)
        if screen is not None and self.pro and screen not in story.asked_still and story.still is None:
            self._ask_still(story, screen)
        self._schedule_send()
        self.changed()

    def _schedule_send(self) -> None:
        story = self.story
        if story is None or not story.title or story.family:
            return
        now = time.time()
        wait = 0 if not story.sent_at else max(0.0, UPDATE_S - (now - story.sent_at))
        if self._send_task:
            return
        self._send_task = self.hass.loop.call_later(wait, self._send_due)

    @callback
    def _send_due(self) -> None:
        self.hass.async_create_task(self._send_now())

    async def _send_now(self) -> None:
        self._send_task = None
        story = self.story
        if story is None or not self.armed or story.family or len(story.lines) == story.sent_lines:
            return
        first = not story.sent_at
        story.sent_at = time.time()
        story.sent_lines = len(story.lines)
        await self._notify_story(story, quiet=not first)

    def story_text(self, story: Story) -> str:
        return "\n".join(f"{clock(x.at)}  {x.text}" for x in story.lines[-6:])

    async def _phones(self) -> list[tuple[str, str]]:
        from .helper_phone import admin_phones  # noqa: PLC0415

        return await admin_phones(self.hass)

    async def _notify_story(self, story: Story, quiet: bool) -> None:
        look = self.pro and any(self.cfg["screens"])
        data: dict[str, Any] = {
            "tag": f"hadash_guard_{story.id}",
            "group": "hadash_guard",
            "actions": [{"action": f"{FAMILY}{story.id}", "title": "It is family"}],
            "push": {"interruption-level": "passive" if quiet else "time-sensitive"},
            "alert_once": quiet,
            "priority": "high",
            "ttl": 0,
        }
        if look:
            screen = next((x for x in self.cfg["screens"] if self._tablet_online(x)), None)
            if screen is not None:
                url = f"/hadash/index.html?guard={screen}"
                data["actions"].insert(0, {"action": "URI", "title": "Look in", "uri": url})
                data["url"] = url
                data["clickAction"] = url
        if story.still:
            data["image"] = STILL_URL.format(still_id=story.still)
        for _user, service in await self._phones():
            try:
                await self.hass.services.async_call(
                    "notify", service, {"title": story.title, "message": self.story_text(story), "data": data}, blocking=False
                )
            except Exception:  # noqa: BLE001
                _LOGGER.warning("Guard mode: could not reach %s", service, exc_info=True)

    async def _clear_alert(self, story: Story) -> None:
        for _user, service in await self._phones():
            try:
                await self.hass.services.async_call(
                    "notify", service, {"message": "clear_notification", "data": {"tag": f"hadash_guard_{story.id}"}}, blocking=False
                )
            except Exception:  # noqa: BLE001
                pass

    async def _tell(self, title: str, message: str, tag: str, actions: list[dict[str, Any]] | None = None) -> None:
        data: dict[str, Any] = {"tag": tag, "group": "hadash_guard"}
        if actions:
            data["actions"] = actions
        for _user, service in await self._phones():
            try:
                await self.hass.services.async_call("notify", service, {"title": title, "message": message, "data": data}, blocking=False)
            except Exception:  # noqa: BLE001
                _LOGGER.warning("Guard mode: could not reach %s", service, exc_info=True)

    def _ask_home(self) -> None:
        """Everyone looks away: ask the family's phones first, and turn on only if nobody is home."""
        asking = time.time()
        self.data["asking"] = asking
        self.log("Everyone looks away. Guard mode asked the phones if anyone is still home.", "ask")
        self.save()
        self.changed()
        self.hass.async_create_task(self._send_ask(int(asking)))

    def _end_ask(self) -> None:
        self.data["asking"] = 0
        self.save()
        self.hass.async_create_task(self._clear_ask())

    async def _family_phones(self) -> list[str]:
        """Every person's phones (anyone at home can answer), else the administrators' phones."""
        from .phones import phones_of  # noqa: PLC0415

        services: list[str] = []
        for p in self._people():
            for phone in phones_of(self.hass, p.entity_id):
                if phone.get("service") and phone["service"] not in services:
                    services.append(phone["service"])
        if not services:
            services = [service for _user, service in await self._phones()]
        return services

    async def _send_ask(self, asking: int) -> None:
        data = {
            "tag": "hadash_guard_ask",
            "group": "hadash_guard",
            "actions": [{"action": f"{HOME}{asking}", "title": "I am home"}, {"action": f"{ARM}{asking}", "title": "Guard the house"}],
            "push": {"interruption-level": "time-sensitive"},
            "priority": "high",
            "ttl": 0,
        }
        message = f"Your phones say everyone has left. Guard mode starts in {ASK_S // 60} minutes unless someone is home."
        for service in await self._family_phones():
            try:
                await self.hass.services.async_call(
                    "notify", service, {"title": "Is anyone still home?", "message": message, "data": data}, blocking=False
                )
            except Exception:  # noqa: BLE001
                _LOGGER.warning("Guard mode: could not reach %s", service, exc_info=True)

    async def _clear_ask(self) -> None:
        for service in await self._family_phones():
            try:
                await self.hass.services.async_call(
                    "notify", service, {"message": "clear_notification", "data": {"tag": "hadash_guard_ask"}}, blocking=False
                )
            except Exception:  # noqa: BLE001
                pass

    async def _tell_armed(self) -> None:
        await self._tell(
            "Guard mode is on",
            "Everyone has left, so the tablets keep watch. Tap Turn off if someone is still home.",
            "hadash_guard_on",
            [{"action": f"{OFF}{int(self.data['since'])}", "title": "Turn off"}],
        )

    async def _all_quiet(self, who: str, seconds: float) -> None:
        """Pro: one calm line for the person who came home, when nothing happened."""
        hours = int(seconds // 3600)
        span = f"{hours} hours" if hours > 1 else "an hour" if hours == 1 else f"{max(1, int(seconds // 60))} minutes"
        person = next((p for p in self._people() if self._is_home(p)), None)
        if person is None:
            return
        from .phones import phones_of  # noqa: PLC0415

        for phone in phones_of(self.hass, person.entity_id):
            try:
                await self.hass.services.async_call(
                    "notify", phone["service"], {"title": "All quiet", "message": f"Nothing happened while you were away, {span}.", "data": {"tag": "hadash_guard_quiet"}}, blocking=False
                )
            except Exception:  # noqa: BLE001
                pass

    @callback
    def pressed(self, event: Event) -> None:
        action = str(event.data.get("action") or "")
        if not action.startswith((FAMILY, OFF, HOME, ARM)):
            return
        self.hass.async_create_task(self._pressed(action, event.context.user_id))

    async def _pressed(self, action: str, user_id: str | None) -> None:
        user = await self.hass.auth.async_get_user(user_id) if user_id else None
        if user is None:
            return
        first = (user.name or "").split(" ")[0]
        if action.startswith((HOME, ARM)):
            # Anyone in the family may answer "Is anyone still home?": either answer only follows what they know.
            asking = int(float(self.data.get("asking") or 0))
            if not asking or action.split("_")[-1] != str(asking):
                return
            self._end_ask()
            if action.startswith(HOME):
                self.data["hold"] = True
                self.log(f"{first or 'Someone'} said they are home. Guard mode stays off until the next time someone comes home.", "ask")
                self.save()
                self.changed()
            elif self.can_arm() is None and not self.guest_mode():
                self._arm_now("away")
            return
        if not user.is_admin:
            return
        if action.startswith(FAMILY):
            if self.story and self.story.id == action[len(FAMILY) :]:
                self.story.family = True
            self.disarm("family", first)
        elif action.startswith(OFF) and self.armed:
            # The button names the arming it came with: an old message never turns off a later arming.
            if action[len(OFF) :] != str(int(self.data.get("since") or 0)):
                return
            self.disarm("phone", first)

    # ---- Still pictures (Pro) ----

    def _ask_still(self, story: Story, screen: str) -> None:
        story.asked_still.add(screen)
        token = secrets.token_hex(6)
        self.pending_still[token] = (story.id, time.time())
        dark = self._dark(screen)
        for t in self._tablets_of(screen):
            t.send({"type": "still", "token": token, "flash": dark})

    def _dark(self, screen: str) -> bool:
        """At night, the screen lights the room for the picture."""
        sun = self.hass.states.get("sun.sun")
        return sun is not None and sun.state == "below_horizon"

    async def got_still(self, token: str, data: bytes) -> bool:
        pending = self.pending_still.pop(token, None)
        story = self.story
        if pending is None or story is None or story.id != pending[0] or time.time() - pending[1] > STILL_WAIT_S or story.still:
            return False
        if len(data) > MAX_STILL or not data.startswith(b"\xff\xd8"):
            return False
        still = secrets.token_urlsafe(12)
        path = self.folder / f"{still}.jpg"

        def write() -> None:
            self.folder.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)

        await self.hass.async_add_executor_job(write)
        self.data["stills"][still] = time.time()
        story.still = still
        self.save()
        if story.sent_at:
            # The alert gets its picture (same tag, quiet).
            await self._notify_story(story, quiet=True)
        self.changed()
        return True

    def still_path(self, still: str) -> Path | None:
        if still not in self.data["stills"] or not re.fullmatch(r"[\w-]{8,40}", still):
            return None
        return self.folder / f"{still}.jpg"

    async def _clean_stills(self) -> None:
        now = time.time()
        old = [s for s, at in self.data["stills"].items() if now - float(at) > STILL_KEEP_S]
        if not old:
            return

        def remove() -> None:
            for s in old:
                (self.folder / f"{s}.jpg").unlink(missing_ok=True)

        await self.hass.async_add_executor_job(remove)
        for s in old:
            self.data["stills"].pop(s, None)
        self.save()

    # ---- Look in (Pro) ----

    def look_refusal(self, screen: str, is_admin: bool) -> str | None:
        """Why a look cannot start now, or None. Every rule here is part of the product, not a setting."""
        if not is_admin:
            return "admin"
        if not self.pro:
            return "pro"
        if not self.armed:
            return "not_armed"
        if not self._house_empty():
            # Also with no person entities, or a person that is unknown: nobody can be sure the house is empty.
            return "someone_home"
        if self.guest_mode():
            return "guest"
        if time.time() < self.paused_until:
            return "paused"
        if screen not in self.cfg["screens"]:
            return "not_ticked"
        if not self._tablet_online(screen):
            return "offline"
        if self.look is not None and self.look.screen != screen:
            return "busy"
        return None

    def start_look(self, screen: str, user_name: str, user_id: str, send: Callable[[dict[str, Any]], None]) -> Look:
        if self.look is not None:
            self.end_look("switched", tell_phone=True)
        first = (user_name or "Someone").split(" ")[0]
        look = self.look = Look(secrets.token_hex(5), screen, first, user_id, time.time(), send)
        self.log(f"{first} started looking in at the {self.screen_name(screen).lower()}.", "look", screen=screen)
        self.changed()
        return look

    def end_look(self, why: str, tell_phone: bool = True) -> None:
        look = self.look
        if look is None:
            return
        self.look = None
        took = max(1, int(time.time() - look.started))
        span = f"{took // 60} min {took % 60} s" if took >= 60 else f"{took} s"
        self.log(f"{look.by} looked in at the {self.screen_name(look.screen).lower()} for {span}.", "look", screen=look.screen)
        if tell_phone:
            try:
                look.send({"type": "end", "why": why})
            except Exception:  # noqa: BLE001
                pass
        self.changed()

    def frame(self, look_id: str, screen: str, d: str) -> None:
        look = self.look
        if look is None or look.id != look_id or look.screen != screen:
            return
        now = time.time()
        look.frames = [t for t in look.frames if now - t < 1]
        if len(look.frames) >= FRAMES_PER_S:
            return
        look.frames.append(now)
        look.send({"type": "v", "d": d})

    def someone_home_here(self, screen: str) -> None:
        """'I am home' on a tablet: the look ends at once, and looks pause. It does not turn Guard mode off, since a
        stranger could tap it too: the phones hear about it."""
        if self.look is not None and self.look.screen == screen:
            self.end_look("home")
        self.paused_until = time.time() + HOME_PAUSE_S
        room = self.screen_name(screen).lower()
        self.log(f"Someone at the {room} tablet said they are home. Looking in is paused for 15 minutes.", "home", screen=screen)
        self.changed()
        if self.armed:
            self.hass.async_create_task(
                self._tell(
                    f"Someone says they are home",
                    f"Someone tapped \"I am home\" on the {room} tablet. Looking in is paused for 15 minutes.",
                    "hadash_guard_home",
                )
            )

    # ---- Tablets ----

    def add_tablet(self, screen: str, send: Callable[[dict[str, Any]], None]) -> Callable[[], None]:
        key = self._next
        self._next += 1
        self.tablets[key] = Tablet(screen, send)
        send(self.tablet_state(screen))

        def remove() -> None:
            t = self.tablets.pop(key, None)
            if t and self.look and self.look.screen == t.screen and not self._tablets_of(t.screen):
                self.end_look("offline")

        return remove

    def _tablets_of(self, screen: str) -> list[Tablet]:
        return [t for t in self.tablets.values() if t.screen == screen]

    def _tablet_online(self, screen: str) -> bool:
        return bool(self._tablets_of(screen))

    def tablet_state(self, screen: str) -> dict[str, Any]:
        look = self.look if self.look and self.look.screen == screen else None
        return {
            "type": "state",
            "armed": self.armed,
            "watching": self.watching(screen),
            "look": {"id": look.id, "by": look.by, "until": look.started + LOOK_S} if look else None,
        }

    # ---- The clock ----

    async def _tick(self, _now: Any = None) -> None:
        now = time.time()
        cfg = self.cfg
        if not self.started_at:
            return
        if self.armed and not cfg["on"]:
            self.disarm("studio", "The studio")
            return
        if self.data["waiting"] and not self.armed and not self.guest_mode() and self._house_empty():
            # A waiting ask that a stay or guest mode held back: it starts once they are over and the house is empty.
            self._arm_now(self.data.get("by") or "tile")
            return
        if self.armed and self._stay():
            # Rental guests arrived: Guard mode never watches people who live here for a while.
            self.disarm("guests", "Guests")
            return
        # Auto: everyone away for AUTO_AWAY_S, guest mode off, and not turned off by hand during this trip.
        if not self.armed and cfg["on"] and cfg["auto"] and not self.data.get("hold") and not self.guest_mode():
            if not self._house_empty():
                self.away_since = None
                if self.data.get("asking"):
                    self._end_ask()
            else:
                self.away_since = self.away_since or now
                if now - self.away_since >= AUTO_AWAY_S and self.can_arm() is None:
                    asking = float(self.data.get("asking") or 0)
                    if not asking:
                        self._ask_home()
                    elif now - asking >= ASK_S:
                        self._end_ask()
                        self._arm_now("away")
        if self.look is not None:
            refusal = self.look_refusal(self.look.screen, True)
            if now - self.look.started >= LOOK_S:
                self.end_look("time")
            elif refusal not in (None, "busy"):
                self.end_look(refusal)
        if self.armed:
            # A tablet gets its first minute and a half after arming, and again after Home Assistant started.
            since = max(float(self.data.get("since") or now), self.started_at)
            for screen in cfg["screens"]:
                s = self.seen.get(screen)
                room = self.screen_name(screen).lower()
                if s is None:
                    if now - since > FIRST_LOOK_S:
                        s = self.seen[screen] = Seen(told_silent=True)
                        self.log(f"The {room} tablet is not watching. Its camera may be off.", "tablet")
                        self.hass.async_create_task(self._tell("A tablet is not watching", f"The {room} tablet did not start watching. Its camera may be off or not allowed.", f"hadash_guard_quiet_{screen}"))
                    continue
                if not s.told_silent and now - s.looked_at > SILENT_S:
                    s.told_silent = True
                    self.log(f"The {room} tablet stopped watching.", "tablet")
                    self.hass.async_create_task(self._tell("A tablet stopped watching", f"The {room} tablet stopped watching at {clock(s.looked_at)}.", f"hadash_guard_quiet_{screen}"))
            if self.story and now - self.story.last > INCIDENT_S:
                self.story = None
                self.changed()
        self.pending_still = {k: v for k, v in self.pending_still.items() if now - v[1] < STILL_WAIT_S}
        await self._clean_stills()

    # ---- For the tile, the studio and the alarm panel ----

    def summary(self, admin: bool) -> dict[str, Any]:
        cfg = self.cfg
        now = time.time()
        screens = []
        layout = self.hass.data[DOMAIN].layout or {}
        ids = [""] + [s.get("id") for s in layout.get("screens") or [] if isinstance(s, dict) and isinstance(s.get("id"), str)]
        for sid in ids:
            seen = self.seen.get(sid)
            screens.append(
                {
                    "id": sid,
                    "name": self.screen_name(sid),
                    "ticked": sid in cfg["screens"],
                    "private": is_private_room(self.screen_name(sid)),
                    "online": self._tablet_online(sid),
                    "watching": bool(self.armed and seen and not seen.told_silent and now - seen.looked_at < SILENT_S),
                }
            )
        story = self.story
        return {
            "on": cfg["on"],
            "auto": cfg["auto"],
            "pets": cfg["pets"],
            "armed": self.armed,
            "waiting": bool(self.data["waiting"]),
            "asking": bool(self.data.get("asking")),
            "since": self.data.get("since") or 0,
            "pro": self.pro,
            "admin": admin,
            "home": self._anyone_home(),
            "story": {"title": story.title, "lines": [{"at": x.at, "text": x.text} for x in story.lines]} if story else None,
            "look": {"screen": self.look.screen, "by": self.look.by, "until": self.look.started + LOOK_S} if self.look else None,
            "paused_until": self.paused_until if self.paused_until > now else 0,
            "screens": screens,
            "log": list(reversed(self.data["log"][-40:])),
        }

    def panel_state(self) -> str:
        if self.armed:
            return "triggered" if self.story and self.story.title and time.time() - self.story.last < INCIDENT_S else "armed_away"
        return "arming" if self.data["waiting"] or self.data.get("asking") else "disarmed"


# ---- The still picture, for the phones (signed in) ----


class StillView(HomeAssistantView):
    url = STILL_URL
    name = "api:hadash:guard:still"
    requires_auth = True

    def __init__(self, guard: Guard) -> None:
        self.guard = guard

    async def get(self, request: web.Request, still_id: str) -> web.StreamResponse:
        user = request.get("hass_user")
        if user is None or not user.is_admin:
            return web.Response(status=403)
        path = self.guard.still_path(still_id)
        if path is None or not await self.guard.hass.async_add_executor_job(path.exists):
            return web.Response(status=404)
        data = await self.guard.hass.async_add_executor_job(path.read_bytes)
        return web.Response(body=data, content_type="image/jpeg", headers={"Cache-Control": "private, max-age=3600"})


# ---- Voice: "guard the house" (Pro). It can turn Guard mode on, never off. ----

SENTENCES: dict[str, list[str]] = {
    "arm": [
        "guard the (house|home)",
        "(turn on|start) guard mode",
        "watch the (house|home)",
        "(surveille|garde) la maison",
        "(active|démarre|demarre) le mode garde",
        "(bewache|überwache|ueberwache) das haus",
        "(schalte den|starte den) wachmodus [ein|an]",
        "(vigila|cuida) la casa",
        "(activa|enciende) el modo guardia",
        "(bewaak|let op) het huis",
        "(zet|start) [de] bewakingsmodus aan",
        "start [de] bewakingsmodus",
    ],
    "disarm": [
        "(turn off|stop|end) guard mode",
        "stop guarding [the house|the home]",
        "(désactive|desactive|arrête|arrete) le mode garde",
        "(schalte den wachmodus aus|beende den wachmodus)",
        "(desactiva|apaga) el modo guardia",
        "(zet|stop) [de] bewakingsmodus (uit|stop)",
        "stop [met] bewaken",
    ],
}

TEXT = {
    "armed": {
        "en": "Guard mode is on. The tablets keep watch.",
        "fr": "Le mode garde est activé. Les tablettes surveillent.",
        "de": "Der Wachmodus ist an. Die Tablets passen auf.",
        "es": "El modo guardia está activado. Las tabletas vigilan.",
        "nl": "De bewakingsmodus staat aan. De tablets houden de wacht.",
    },
    "waiting": {
        "en": "Guard mode starts when everyone has left.",
        "fr": "Le mode garde commence quand tout le monde est parti.",
        "de": "Der Wachmodus beginnt, wenn alle gegangen sind.",
        "es": "El modo guardia empieza cuando todos se hayan ido.",
        "nl": "De bewakingsmodus start als iedereen weg is.",
    },
    "off": {
        "en": "Guard mode is not set up yet. You can turn it on in Dashboard Studio.",
        "fr": "Le mode garde n'est pas encore configuré. Vous pouvez l'activer dans Dashboard Studio.",
        "de": "Der Wachmodus ist noch nicht eingerichtet. Sie können ihn in Dashboard Studio einschalten.",
        "es": "El modo guardia aún no está configurado. Puedes activarlo en Dashboard Studio.",
        "nl": "De bewakingsmodus is nog niet ingesteld. Je kunt hem aanzetten in Dashboard Studio.",
    },
    "nothing": {
        "en": "Guard mode has no tablets or sensors to watch with yet.",
        "fr": "Le mode garde n'a encore ni tablette ni capteur pour surveiller.",
        "de": "Der Wachmodus hat noch keine Tablets oder Sensoren zum Aufpassen.",
        "es": "El modo guardia aún no tiene tabletas ni sensores para vigilar.",
        "nl": "De bewakingsmodus heeft nog geen tablets of sensoren om mee te bewaken.",
    },
    "no_voice_off": {
        "en": "For safety, Guard mode turns off from your phone, or with the PIN on a tablet.",
        "fr": "Par sécurité, le mode garde se désactive depuis votre téléphone, ou avec le code sur une tablette.",
        "de": "Aus Sicherheitsgründen schaltet sich der Wachmodus über Ihr Telefon aus, oder mit der PIN an einem Tablet.",
        "es": "Por seguridad, el modo guardia se apaga desde tu teléfono, o con el PIN en una tableta.",
        "nl": "Voor de veiligheid gaat de bewakingsmodus uit vanaf je telefoon, of met de pincode op een tablet.",
    },
    "pro": {
        "en": "Guard mode by voice is part of Dashboard Studio Pro.",
        "fr": "Le mode garde à la voix fait partie de Dashboard Studio Pro.",
        "de": "Der Wachmodus per Sprache gehört zu Dashboard Studio Pro.",
        "es": "El modo guardia por voz es parte de Dashboard Studio Pro.",
        "nl": "De bewakingsmodus met je stem hoort bij Dashboard Studio Pro.",
    },
}


def text(key: str, language: str | None) -> str:
    lang = (language or "en").split("-")[0].lower()
    return TEXT[key].get(lang, TEXT[key]["en"])


def answer_arm(guard: Guard, language: str | None) -> str:
    if not guard.pro:
        return text("pro", language)
    r = guard.arm("voice")
    return text(r.get("error") or r["state"], language)


def _register_sentences(hass: HomeAssistant, guard: Guard) -> None:
    try:
        from homeassistant.components.conversation.agent_manager import get_agent_manager
    except ImportError:
        return
    try:
        from homeassistant.components.conversation.trigger import TriggerDetails
    except ImportError:
        TriggerDetails = None

    async def arm(user_input: Any, _result: Any) -> str | None:
        return answer_arm(guard, user_input.language)

    async def disarm(user_input: Any, _result: Any) -> str | None:
        return text("no_voice_off", user_input.language)

    try:
        manager = get_agent_manager(hass)
        for sentences, call in ((SENTENCES["arm"], arm), (SENTENCES["disarm"], disarm)):
            if TriggerDetails is not None:
                manager.register_trigger(TriggerDetails(sentences, call))
            else:
                manager.register_trigger(sentences, call)
    except Exception:  # noqa: BLE001
        _LOGGER.warning("Guard mode: could not add the Assist sentences", exc_info=True)


# ---- Websocket ----


def _guard(hass: HomeAssistant) -> Guard:
    return hass.data[GUARD]


@websocket_api.websocket_command({vol.Required("type"): "hadash/guard/subscribe"})
@callback
def ws_subscribe(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    guard = _guard(hass)
    admin = bool(connection.user and connection.user.is_admin)

    @callback
    def send() -> None:
        connection.send_message(websocket_api.event_message(msg["id"], guard.summary(admin)))

    connection.subscriptions[msg["id"]] = guard.listen(send)
    connection.send_result(msg["id"])
    send()


@websocket_api.websocket_command({vol.Required("type"): "hadash/guard/tablet", vol.Optional("screen", default=""): vol.All(str, vol.Length(max=80))})
@callback
def ws_tablet(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    @callback
    def send(event: dict[str, Any]) -> None:
        connection.send_message(websocket_api.event_message(msg["id"], event))

    connection.subscriptions[msg["id"]] = _guard(hass).add_tablet(msg["screen"], send)
    connection.send_result(msg["id"])


@websocket_api.websocket_command(
    {
        vol.Required("type"): "hadash/guard/see",
        vol.Optional("screen", default=""): vol.All(str, vol.Length(max=80)),
        vol.Optional("people"): vol.All(int, vol.Range(min=0, max=20)),
        vol.Optional("moved", default=False): bool,
    }
)
@callback
def ws_see(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    _guard(hass).see(msg["screen"], msg.get("people"), msg["moved"])
    connection.send_result(msg["id"])


@websocket_api.websocket_command({vol.Required("type"): "hadash/guard/arm"})
@callback
def ws_arm(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    who = (connection.user.name if connection.user else "") or ""
    connection.send_result(msg["id"], _guard(hass).arm("tile", who.split(" ")[0]))


@websocket_api.websocket_command(
    {
        vol.Required("type"): "hadash/guard/disarm",
        vol.Optional("screen"): vol.All(str, vol.Length(max=80)),
        vol.Optional("pin"): vol.All(str, vol.Length(max=8)),
    }
)
@callback
def ws_disarm(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """From a wall it takes the tablet PIN. From a phone or the studio it takes an administrator."""
    guard = _guard(hass)
    who = ((connection.user.name if connection.user else "") or "").split(" ")[0]
    if "screen" in msg:
        from .tablet_lock import KEY as LOCK  # noqa: PLC0415

        lock = hass.data.get(LOCK)
        if not msg.get("pin"):
            # No PIN typed: the administrators' phones are asked, with Turn off.
            room = guard.screen_name(msg["screen"]).lower()
            hass.async_create_task(
                guard._tell(  # noqa: SLF001
                    "Turn Guard mode off?",
                    f"Someone at the {room} tablet asks to turn Guard mode off.",
                    "hadash_guard_ask_off",
                    [{"action": f"{OFF}{int(guard.data.get('since') or 0)}", "title": "Turn off", "authenticationRequired": True}],
                )
            )
            guard.log(f"Someone at the {room} tablet asked the phones to turn Guard mode off.", "ask")
            connection.send_result(msg["id"], {"ok": False, "why": "asked"})
            return
        if lock is None or not lock.has_pin:
            connection.send_result(msg["id"], {"ok": False, "why": "no_pin"})
            return
        checked = lock.check(msg.get("pin") or "", msg["screen"] or "main", always=True)
        if not checked.get("ok"):
            connection.send_result(msg["id"], {"ok": False, "why": "pin", "wait": checked.get("wait", 0)})
            return
        guard.disarm("tablet", f"Someone at the {guard.screen_name(msg['screen']).lower()} tablet")
        connection.send_result(msg["id"], {"ok": True})
        return
    if not (connection.user and connection.user.is_admin):
        connection.send_result(msg["id"], {"ok": False, "why": "admin"})
        return
    guard.disarm("phone", who)
    connection.send_result(msg["id"], {"ok": True})


@websocket_api.websocket_command({vol.Required("type"): "hadash/guard/home", vol.Optional("screen", default=""): vol.All(str, vol.Length(max=80))})
@callback
def ws_home(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    _guard(hass).someone_home_here(msg["screen"])
    connection.send_result(msg["id"])


@websocket_api.websocket_command(
    {
        vol.Required("type"): "hadash/guard/still",
        vol.Required("token"): vol.All(str, vol.Length(max=40)),
        vol.Required("d"): vol.All(str, vol.Length(max=MAX_STILL * 4 // 3 + 8)),
        # The page sends every Guard message with its screen name; without this key the picture was refused (24 Dec 2026).
        vol.Optional("screen", default=""): vol.All(str, vol.Length(max=80)),
    }
)
@websocket_api.async_response
async def ws_still(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    import base64  # noqa: PLC0415

    try:
        data = base64.b64decode(msg["d"], validate=True)
    except ValueError:
        connection.send_result(msg["id"], {"ok": False})
        return
    connection.send_result(msg["id"], {"ok": await _guard(hass).got_still(msg["token"], data)})


@websocket_api.websocket_command({vol.Required("type"): "hadash/guard/look", vol.Required("screen"): vol.All(str, vol.Length(max=80))})
@callback
def ws_look(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """A phone looks in: pictures come as events {type: "v", d}, and {type: "end", why} closes it."""
    guard = _guard(hass)
    user = connection.user
    refusal = guard.look_refusal(msg["screen"], bool(user and user.is_admin))
    if refusal:
        connection.send_error(msg["id"], refusal, refusal)
        return

    @callback
    def send(event: dict[str, Any]) -> None:
        connection.send_message(websocket_api.event_message(msg["id"], event))

    look = guard.start_look(msg["screen"], user.name or "", user.id, send)

    @callback
    def stop() -> None:
        if guard.look is look:
            guard.end_look("closed", tell_phone=False)

    connection.subscriptions[msg["id"]] = stop
    connection.send_result(msg["id"])
    send({"type": "start", "id": look.id, "room": guard.screen_name(msg["screen"]), "until": look.started + LOOK_S})


@websocket_api.websocket_command(
    {vol.Required("type"): "hadash/guard/frame", vol.Required("look"): str, vol.Optional("screen", default=""): vol.All(str, vol.Length(max=80)), vol.Required("d"): vol.All(str, vol.Length(max=MAX_FRAME))}
)
@callback
def ws_frame(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    _guard(hass).frame(msg["look"], msg["screen"], msg["d"])
    connection.send_result(msg["id"])


@websocket_api.websocket_command({vol.Required("type"): "hadash/guard/lights"})
@websocket_api.async_response
async def ws_lights(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """Lights on in the room being looked at (only during a look, only by the person looking)."""
    guard = _guard(hass)
    look = guard.look
    if look is None or not connection.user or connection.user.id != look.user:
        connection.send_result(msg["id"], {"ok": False})
        return
    area = guard._area_of_screen(look.screen)  # noqa: SLF001
    if not area:
        connection.send_result(msg["id"], {"ok": False})
        return
    await hass.services.async_call("light", "turn_on", {"area_id": area}, blocking=False)
    guard.log(f"{look.by} turned on the lights in the {guard.screen_name(look.screen).lower()}.", "look")
    connection.send_result(msg["id"], {"ok": True})


async def async_setup(hass: HomeAssistant) -> None:
    guard = hass.data[GUARD] = Guard(hass)
    await guard.async_load()
    hass.http.register_view(StillView(guard))
    hass.bus.async_listen("mobile_app_notification_action", guard.pressed)
    @callback
    def stopping(_event: Event) -> None:
        guard.stop()

    hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, stopping)
    for command in (ws_subscribe, ws_tablet, ws_see, ws_arm, ws_disarm, ws_home, ws_still, ws_look, ws_frame, ws_lights):
        websocket_api.async_register_command(hass, command)
    _register_sentences(hass, guard)
