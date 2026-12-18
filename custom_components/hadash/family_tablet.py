"""Family mode: a tablet for the parents' home, linked to this Home Assistant with a family key.

A son or daughter sets up a spare tablet here and gives it to their parents. The parents' home needs no Home
Assistant, no account and no new device. The tablet opens /hadash/family.html (renderer/src/family/) over this home's
outside address, and asks this module for what it shows.

The family key is not a Home Assistant login. It opens only this:
1. The notes, photos and visits the family sends, and the parents' reminders with Done.
2. A heart back, Done, "read", pause, and a sign that the tablet was touched.
Never a light, a lock, a camera, a room or a name of this home. Nothing here calls a service of this home.

Abuse-proofing:
1. The key is 256 random bits; only its hash is kept. It comes after the "#" of the address, so it never reaches a
   server log, and the page sends it in the X-Hadash-Family header.
2. The key is tied to the first tablet that uses it (a random device secret the page keeps, sent in X-Hadash-Device;
   only its hash is kept). A copied key on another device is refused. "Forget this tablet" ends both at once.
3. Wrong keys are counted for each address: WRONG_MAX in WRONG_WINDOW seconds closes the door to it for BLOCK_S.
   Each tablet has a limit of asks per minute.
4. Photos are served only with their own random token, and only while they are kept (PHOTO_DAYS days).
5. The parents start it themselves on the first day (the welcome), and one touch pauses all sharing until 7 AM
   tomorrow. While paused, nothing new about them is shown to the family: the family sees only "Paused".

What the family sees (hadash/family/subscribe, any signed-in screen): the shape of the parents' day (the first touch
of the day and the usual time), Done times, notes read, hearts, and whether the tablet is online. Never what was
touched. Gentle phone lines (Pro), never between 10 PM and 7 AM:
1. offline: the tablet has not asked for 45 minutes.
2. morning: no touch an hour after the usual first touch (learned from at least 5 of the last 7 days).
3. late: a reminder is not Done an hour after its time.

Hello light (Pro): a warm glow between the family's walls and the parents' tablet, like a friendship lamp on screens
they already own. A tap on the family's Family mode card makes the parents' tablet glow warm with the sender's name
(one a minute; sent in the parents' night, it waits for their 7 AM). "Send one back" there makes every family wall
glow. The parents' first sign of life in their morning (a touch, or motion the wall app sees, between 5 AM and noon by
their clock) makes the family's walls glow "Mom is up", once a day. Never while sharing is paused. The family sees
only that a hello light was seen, and when (while paused: not even that, until sharing is back).
"""

from __future__ import annotations

from collections import deque
from collections.abc import Callable
from datetime import datetime, timedelta
import hashlib
import hmac
import json
import logging
from pathlib import Path
import re
import secrets
import statistics
import time
from typing import Any
import zoneinfo

from aiohttp import ClientError, WSMsgType, web
import voluptuous as vol

from homeassistant.components import websocket_api
from homeassistant.components.http import HomeAssistantView
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.network import NoURLAvailableError, get_url
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import PRO, STORAGE_VERSION, URL_BASE
from .family_window import WINDOW, Peer

_LOGGER = logging.getLogger(__name__)

FAMILY = "hadash_family_tablet"
STORAGE_KEY = "hadash.family_tablet"
PATH = "/api/hadash/family"
HEADER = "X-Hadash-Family"
DEVICE = "X-Hadash-Device"
# The tablet's own time zone (an IANA name such as Europe/Bucharest): reminders and the day follow the parents' clock.
ZONE = "X-Hadash-Zone"
EVENT_HEART = "hadash_family_heart"

WRONG_MAX = 10
WRONG_WINDOW = 600
BLOCK_S = 3600
CALLS_MAX = 240
CALLS_WINDOW = 60

NOTES_MAX = 30
PHOTOS_MAX = 40
PHOTO_DAYS = 30
PHOTO_BYTES = 8 * 1024 * 1024
VISITS_MAX = 30
REMINDERS_MAX = 12
DAYS_KEPT = 30

OFFLINE_S = 45 * 60
LATE_S = 60 * 60
MORNING_LATE_S = 60 * 60
NIGHT = (22, 7)
# Lines for a reminder not Done may go until 11 PM (evening pills matter); LATE_LAST is the latest one is set for.
LATE_NIGHT = 23
LATE_LAST = (22, 55)
WEATHER_S = 30 * 60
TICK = timedelta(minutes=5)

# Calls go over the family window (family_window.py): the tablet is one more family home on it, "f:<tablet id>".
CALLS = True
CALL_HELLO_S = 10
CALL_MSGS_PER_S = 40
CALL_MSG_BYTES = 100_000
# The page says it is there every CALL_PING_S seconds; a line quiet for CALL_IDLE_S is closed (no aiohttp heartbeat,
# which leaves a timer behind).
# The time zone names this system knows (zoneinfo.available_timezones), read once at start.
_ZONES: frozenset[str] | None = None
CALL_PING_S = 25
CALL_IDLE_S = 70
# Close codes the page knows: 4001 the key was refused (forgotten); 4002 another tab or tablet page took the line.
CLOSE_ENDED = 4001
CLOSE_REPLACED = 4002

COLORS = ("#4f9a62", "#5a7fc0", "#c0745a", "#8a6cc0", "#3f9a9a")
_ID = re.compile(r"^[a-z0-9]{6,24}$")
_COLOR = re.compile(r"^#[0-9a-fA-F]{6}$")

# Hello light (see the top of this file).
GLOW_GAP_S = 60
GLOW_SHOW_S = 30 * 60
GLOW_IN_S = 60 * 60
GLOW_KEPT = 10
MORNING_GLOW = (5, 12)
GLOW_COLOR = "#ffb36b"
_TIME = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
_IMAGE_MAGIC = ((b"\xff\xd8\xff", "image/jpeg"), (b"\x89PNG", "image/png"), (b"RIFF", "image/webp"))

# Phone lines, in this home's language. {home} is the parents' names as the family typed them.
WORDS: dict[str, dict[str, str]] = {
    "en": {
        "title": "Family",
        "offline": "The tablet at {home} is offline. It may be unplugged.",
        "morning": "{home}: the tablet has not been touched yet this morning. Usually it is by {time}.",
        "late": "{home}: {what} is not marked Done yet. It was due at {time}.",
        "heart": "{home} sent you a heart.",
        "ring": "{home} would like to talk with {to}. Answer on a wall screen.",
    },
    "fr": {
        "title": "Famille",
        "offline": "La tablette chez {home} est hors ligne. Elle est peut-être débranchée.",
        "morning": "{home} : la tablette n'a pas encore été touchée ce matin. D'habitude, c'est avant {time}.",
        "late": "{home} : {what} n'est pas encore marqué Fait. C'était prévu à {time}.",
        "heart": "{home} vous a envoyé un cœur.",
        "ring": "{home} aimeraient parler avec {to}. Répondez sur un écran mural.",
    },
    "de": {
        "title": "Familie",
        "offline": "Das Tablet bei {home} ist offline. Vielleicht ist es ausgesteckt.",
        "morning": "{home}: Das Tablet wurde heute Morgen noch nicht berührt. Sonst passiert das bis {time}.",
        "late": "{home}: {what} ist noch nicht als Erledigt markiert. Es war für {time} geplant.",
        "heart": "{home} hat dir ein Herz geschickt.",
        "ring": "{home} möchten mit {to} sprechen. Antworten Sie an einem Wandbildschirm.",
    },
    "es": {
        "title": "Familia",
        "offline": "La tableta en casa de {home} está desconectada. Quizás está desenchufada.",
        "morning": "{home}: todavía no han tocado la tableta esta mañana. Normalmente es antes de las {time}.",
        "late": "{home}: {what} todavía no está marcado como Hecho. Era a las {time}.",
        "heart": "{home} te ha enviado un corazón.",
        "ring": "{home} quieren hablar con {to}. Conteste en una pantalla de pared.",
    },
    "nl": {
        "title": "Familie",
        "offline": "De tablet bij {home} is offline. Misschien zit de stekker eruit.",
        "morning": "{home}: de tablet is vanochtend nog niet aangeraakt. Meestal gebeurt dat voor {time}.",
        "late": "{home}: {what} is nog niet als Klaar gemarkeerd. Het was gepland om {time}.",
        "heart": "{home} stuurde je een hartje.",
        "ring": "{home} willen graag praten met {to}. Neem op bij een wandscherm.",
    },
}

# Open-Meteo weather codes, in the words the page knows (family.svelte.ts weatherHint).
def _cond(code: int) -> str:
    if code in (0, 1):
        return "sunny"
    if code in (71, 73, 75, 77, 85, 86):
        return "snowy"
    if code in (51, 53, 55, 56, 57, 61, 63, 65, 66, 67, 80, 81, 82, 95, 96, 99):
        return "rainy"
    return "cloudy"


def _hash(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _new_id() -> str:
    return secrets.token_hex(6)


def _clean(text: Any, size: int) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip()[:size]


def _photo_dir(hass: HomeAssistant) -> Path:
    return Path(hass.config.path(".storage", "hadash_family"))


class FamilyTablets:
    """Every family tablet of this home, its key, what the family sent, and the shape of the parents' days."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self._store: Store[dict[str, Any]] = Store(hass, STORAGE_VERSION, STORAGE_KEY)
        self.tablets: list[dict[str, Any]] = []
        self._listeners: set[Callable[[], None]] = set()
        self._wrong: dict[str, deque[float]] = {}
        self._blocked: dict[str, float] = {}
        self._calls: dict[str, deque[float]] = {}
        self._weather_at: dict[str, float] = {}
        # The open call line of each tablet (FamilyCallView), closed at once when the tablet is forgotten.
        self.lines: dict[str, web.WebSocketResponse] = {}

    # ---- Keeping ----

    async def async_load(self) -> None:
        data = await self._store.async_load() or {}
        self.tablets = [t for t in data.get("tablets", []) if isinstance(t, dict) and t.get("id")]

    def _save(self) -> None:
        self._store.async_delay_save(lambda: {"tablets": self.tablets}, 2)

    def async_listen(self, cb: Callable[[], None]) -> Callable[[], None]:
        self._listeners.add(cb)
        return lambda: self._listeners.discard(cb)

    def _tell(self) -> None:
        self._save()
        for cb in list(self._listeners):
            cb()

    def get(self, tablet_id: str) -> dict[str, Any] | None:
        return next((t for t in self.tablets if t["id"] == tablet_id), None)

    def pro(self) -> bool:
        manager = self.hass.data.get(PRO)
        if manager is None:
            return True
        try:
            return bool(manager.pro_now())
        except Exception:  # noqa: BLE001 - a license problem never stops the family
            return True

    # ---- Making and forgetting ----

    def address(self) -> tuple[str | None, bool]:
        """The address the tablet uses, and whether it works from outside: the tablet lives in another home."""
        try:
            return get_url(self.hass, allow_internal=False, allow_ip=True, prefer_cloud=True).rstrip("/"), True
        except NoURLAvailableError:
            pass
        try:
            return get_url(self.hass).rstrip("/"), False
        except NoURLAvailableError:
            return None, False

    def make(self, settings: dict[str, Any]) -> dict[str, Any]:
        tablet: dict[str, Any] = {
            "id": _new_id(),
            "made": time.time(),
            "key": "",
            "device": None,
            "welcomed": False,
            "paused_until": None,
            "notes": [],
            "photos": [],
            "visits": [],
            "reminders": [],
            "done": [],
            "first": {},
            "last_alive": None,
            "last_seen": None,
            "told": {},
            "notify": None,
            "hearts": [],
            "weather": None,
            "glows_out": [],
            "glows_in": [],
            "up": None,
        }
        self._apply_settings(tablet, settings)
        self.tablets.append(tablet)
        key = self._new_key(tablet)
        self._tell()
        return {"id": tablet["id"], "key": key, **self.link(key)}

    def _hang_up(self, tablet_id: str) -> None:
        if line := self.lines.pop(tablet_id, None):
            self.hass.async_create_task(line.close(code=CLOSE_ENDED, message=b"ended"))

    def _new_key(self, tablet: dict[str, Any]) -> str:
        self._hang_up(tablet["id"])
        if tablet.get("key"):
            tablet["old_keys"] = ([tablet["key"]] + tablet.get("old_keys", []))[:5]
        key = secrets.token_urlsafe(32)
        tablet["key"] = _hash(key)
        tablet["device"] = None
        tablet["welcomed"] = False
        return key

    def link(self, key: str) -> dict[str, Any]:
        address, outside = self.address()
        return {"url": f"{address}{URL_BASE}/family.html#k={key}" if address else None, "outside": outside}

    def new_key(self, tablet_id: str) -> dict[str, Any] | None:
        """A new key for the same tablet (set it up again). The old key and its tablet stop at once."""
        tablet = self.get(tablet_id)
        if tablet is None:
            return None
        key = self._new_key(tablet)
        self._tell()
        return {"id": tablet_id, "key": key, **self.link(key)}

    def forget(self, tablet_id: str) -> None:
        tablet = self.get(tablet_id)
        if tablet is None:
            return
        self.tablets.remove(tablet)
        self._hang_up(tablet_id)
        for photo in tablet.get("photos", []):
            self.hass.async_add_executor_job(self._remove_file, photo["id"])
        self._tell()

    def _apply_settings(self, tablet: dict[str, Any], s: dict[str, Any]) -> None:
        if "home" in s:
            tablet["home"] = _clean(s["home"], 60) or "Family"
        if "by" in s:
            tablet["by"] = _clean(s["by"], 30) or "Family"
        if "lang" in s:
            tablet["lang"] = s["lang"] if s["lang"] in WORDS else None
        if "town" in s:
            town = s["town"]
            tablet["town"] = town if isinstance(town, dict) and isinstance(town.get("lat"), (int, float)) and isinstance(town.get("lon"), (int, float)) else None
            tablet["weather"] = None
            self._weather_at.pop(tablet["id"], None)
        if "people" in s:
            people = []
            for i, p in enumerate(s["people"][:4]):
                name = _clean(p.get("name"), 30)
                if not name:
                    continue
                people.append({"id": p.get("id") if _ID.match(str(p.get("id") or "")) else _new_id(), "name": name, "color": p.get("color") or COLORS[i % len(COLORS)], "person": p.get("person")})
            tablet["people"] = people
        if "reminders" in s:
            out = []
            before = {r["id"]: r for r in tablet.get("reminders", [])}
            for r in s["reminders"][:REMINDERS_MAX]:
                title = _clean(r.get("title"), 60)
                if title and _TIME.match(str(r.get("time") or "")):
                    rid = r.get("id") if _ID.match(str(r.get("id") or "")) else _new_id()
                    old = before.get(rid)
                    # A new reminder, or a new time: added after its time today, it is not late until tomorrow.
                    since = old["since"] if old and old.get("time") == r["time"] and old.get("since") else time.time()
                    out.append({"id": rid, "title": title, "detail": _clean(r.get("detail"), 120), "time": r["time"], "since": since})
            tablet["reminders"] = sorted(out, key=lambda r: r["time"])
        if "notify" in s:
            tablet["notify"] = s["notify"]
        if "called" in s:
            tablet["called"] = _clean(s["called"], 30)
        if "morning_glow" in s:
            tablet["morning_glow"] = bool(s["morning_glow"])
        tablet.setdefault("home", "Family")
        tablet.setdefault("by", "Family")
        tablet.setdefault("lang", None)
        tablet.setdefault("town", None)
        tablet.setdefault("people", [])
        tablet.setdefault("called", "")
        tablet.setdefault("morning_glow", True)

    def settings(self, tablet_id: str, s: dict[str, Any]) -> bool:
        tablet = self.get(tablet_id)
        if tablet is None:
            return False
        self._apply_settings(tablet, s)
        self._tell()
        return True

    # ---- What the family sends ----

    def note(self, tablet_id: str, text: str, by: str) -> bool:
        tablet = self.get(tablet_id)
        text = _clean(text, 400)
        if tablet is None or not text:
            return False
        tablet["notes"].insert(0, {"id": _new_id(), "from": _clean(by, 30) or tablet["by"], "text": text, "at": time.time(), "read_at": None})
        del tablet["notes"][NOTES_MAX:]
        self._tell()
        return True

    def remove_note(self, tablet_id: str, note_id: str) -> None:
        tablet = self.get(tablet_id)
        if tablet:
            tablet["notes"] = [n for n in tablet["notes"] if n["id"] != note_id]
            self._tell()

    def visit(self, tablet_id: str, at: datetime, title: str, detail: str) -> bool:
        tablet = self.get(tablet_id)
        title = _clean(title, 60)
        if tablet is None or not title:
            return False
        tablet["visits"].append({"id": _new_id(), "at": at.timestamp(), "title": title, "detail": _clean(detail, 120)})
        tablet["visits"] = sorted((v for v in tablet["visits"] if v["at"] > time.time() - 86400), key=lambda v: v["at"])[:VISITS_MAX]
        self._tell()
        return True

    def remove_visit(self, tablet_id: str, visit_id: str) -> None:
        tablet = self.get(tablet_id)
        if tablet:
            tablet["visits"] = [v for v in tablet["visits"] if v["id"] != visit_id]
            self._tell()

    async def add_photo(self, tablet_id: str, data: bytes, by: str) -> bool:
        tablet = self.get(tablet_id)
        if tablet is None or not data or len(data) > PHOTO_BYTES:
            return False
        kind = next((k for magic, k in _IMAGE_MAGIC if data.startswith(magic)), None)
        if kind is None:
            return False
        photo = {"id": _new_id(), "token": secrets.token_urlsafe(16), "from": _clean(by, 30) or tablet["by"], "at": time.time(), "type": kind}
        await self.hass.async_add_executor_job(self._write_file, photo["id"], data)
        tablet["photos"].insert(0, photo)
        for old in tablet["photos"][PHOTOS_MAX:]:
            self.hass.async_add_executor_job(self._remove_file, old["id"])
        del tablet["photos"][PHOTOS_MAX:]
        self._tell()
        return True

    def remove_photo(self, tablet_id: str, photo_id: str) -> None:
        tablet = self.get(tablet_id)
        if tablet:
            tablet["photos"] = [p for p in tablet["photos"] if p["id"] != photo_id]
            self.hass.async_add_executor_job(self._remove_file, photo_id)
            self._tell()

    def _write_file(self, photo_id: str, data: bytes) -> None:
        folder = _photo_dir(self.hass)
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"{photo_id}.img").write_bytes(data)

    def _remove_file(self, photo_id: str) -> None:
        try:
            (_photo_dir(self.hass) / f"{photo_id}.img").unlink()
        except OSError:
            pass

    def read_photo(self, photo_id: str) -> bytes | None:
        try:
            return (_photo_dir(self.hass) / f"{photo_id}.img").read_bytes()
        except OSError:
            return None

    def photo_of(self, photo_id: str, token: str) -> dict[str, Any] | None:
        for tablet in self.tablets:
            for photo in tablet["photos"]:
                if photo["id"] == photo_id and hmac.compare_digest(photo["token"], token or ""):
                    return photo if time.time() - photo["at"] < PHOTO_DAYS * 86400 else None
        return None

    # ---- The door for the tablet ----

    def blocked(self, ip: str) -> bool:
        until = self._blocked.get(ip)
        if until and until > time.time():
            return True
        self._blocked.pop(ip, None)
        return False

    def check(self, key: str | None, device: str | None, ip: str) -> dict[str, Any] | None:
        """The tablet of this key and device, or None (and the wrong try is counted).

        A right key and device always pass, also from an address that is blocked: many tablets can share one
        address (a phone hotspot, a cloud relay). A key retired by "Set it up again" is refused without counting,
        so the old page cannot lock out the new one."""
        if key:
            wanted = _hash(key)
            if any(wanted in t.get("old_keys", []) for t in self.tablets):
                return None
            for tablet in self.tablets:
                if tablet.get("key") and hmac.compare_digest(tablet["key"], wanted):
                    device_hash = _hash(device) if device and len(device) >= 16 else None
                    if device_hash is None:
                        break
                    if tablet.get("device") is None:
                        # The first tablet to use the key keeps it.
                        tablet["device"] = device_hash
                        self._tell()
                    if hmac.compare_digest(tablet["device"], device_hash):
                        return tablet
                    break
        now = time.time()
        tries = self._wrong.setdefault(ip, deque())
        tries.append(now)
        while tries and tries[0] < now - WRONG_WINDOW:
            tries.popleft()
        if len(tries) >= WRONG_MAX:
            self._blocked[ip] = now + BLOCK_S
            tries.clear()
        return None

    def busy(self, tablet: dict[str, Any]) -> bool:
        now = time.time()
        calls = self._calls.setdefault(tablet["id"], deque())
        calls.append(now)
        while calls and calls[0] < now - CALLS_WINDOW:
            calls.popleft()
        return len(calls) > CALLS_MAX

    # ---- What the tablet shows ----

    def paused(self, tablet: dict[str, Any]) -> bool:
        until = tablet.get("paused_until")
        return bool(until and until > time.time())

    @staticmethod
    def _local(tablet: dict[str, Any]) -> datetime:
        """Now in the parents' own time zone (the tablet tells it), else in this home's: their pills follow their
        clock, also when they live abroad."""
        zone = dt_util.get_time_zone(tablet["tz"]) if tablet.get("tz") else None
        return dt_util.now(zone) if zone else dt_util.now()

    def zone(self, tablet: dict[str, Any], name: str | None) -> None:
        """The time zone the tablet's page says it is in, kept when it changes and is a real zone."""
        if not name or name == tablet.get("tz") or len(name) >= 64:
            return
        # Only names from the zone list read once at start: an unknown name would make Python search for it on
        # disk, inside the event loop.
        if _ZONES is not None and name not in _ZONES:
            return
        try:
            real = dt_util.get_time_zone(name) is not None
        except (ValueError, KeyError, OSError):
            real = False
        if real:
            tablet["tz"] = name
            self._save()

    def _today(self, tablet: dict[str, Any]) -> str:
        return self._local(tablet).date().isoformat()

    def _at_today(self, tablet: dict[str, Any], hhmm: str) -> float:
        h, m = (int(x) for x in hhmm.split(":"))
        return self._local(tablet).replace(hour=h, minute=m, second=0, microsecond=0).timestamp()

    def _done_today(self, tablet: dict[str, Any], rid: str) -> dict[str, Any] | None:
        day = self._today(tablet)
        return next((d for d in tablet["done"] if d["rid"] == rid and d["day"] == day), None)

    def due(self, tablet: dict[str, Any]) -> dict[str, Any] | None:
        """The reminder to show now: the first one today not done yet, or the last one done in the past 2 hours."""
        now = time.time()
        last_done = None
        for r in tablet["reminders"]:
            done = self._done_today(tablet, r["id"])
            if done is None:
                return {"id": r["id"], "title": r["title"], "detail": r.get("detail") or None, "at": self._at_today(tablet, r["time"]) * 1000, "done": None}
            if now - done["at"] < 2 * 3600:
                last_done = {"id": r["id"], "title": r["title"], "detail": r.get("detail") or None, "at": self._at_today(tablet, r["time"]) * 1000, "done": done["at"] * 1000}
        return last_done

    def page(self, tablet: dict[str, Any]) -> dict[str, Any]:
        now = time.time()
        end_of_day = self._local(tablet).replace(hour=23, minute=59, second=59).timestamp()
        visit = next((v for v in tablet["visits"] if now - 3600 < v["at"] <= end_of_day), None)
        self._drop_old_photos(tablet)
        week_ago = now - 7 * 86400
        return {
            "home": tablet["home"],
            "by": tablet["by"],
            "people": self.callable(tablet) if CALLS else [],
            "notes": [
                {"id": n["id"], "from": n["from"], "text": n["text"], "at": n["at"] * 1000, "read": bool(n.get("read_at"))}
                for n in tablet["notes"][:10]
            ],
            "photos": [{"id": p["id"], "url": f"{PATH}/photo/{p['id']}?t={p['token']}", "from": p["from"], "at": p["at"] * 1000} for p in tablet["photos"]],
            "next": {"at": visit["at"] * 1000, "title": visit["title"], "detail": visit.get("detail") or None} if visit else None,
            "due": self.due(tablet),
            "weather": tablet.get("weather"),
            "paused": tablet["paused_until"] * 1000 if self.paused(tablet) else None,
            "welcomed": bool(tablet.get("welcomed")),
            "call": None,
            "week": {
                "notes": sum(1 for n in tablet["notes"] if (n.get("read_at") or 0) > week_ago and not n.get("private")),
                "done": sum(1 for d in tablet["done"] if d["at"] > week_ago and not d.get("private")),
                "calls": sum(1 for c in tablet.get("calls", []) if c > week_ago),
            },
            "lang": tablet.get("lang"),
            "glow": self.glow_now(tablet),
            "morning": bool(tablet.get("morning_glow", True) and self.pro()),
        }

    def callable(self, tablet: dict[str, Any]) -> list[dict[str, Any]]:
        """The "Talk with" buttons: the people the family added, or the one who set the tablet up."""
        people = [{"id": p["id"], "name": p["name"], "color": p.get("color")} for p in tablet["people"]]
        return people or [{"id": "by", "name": tablet["by"], "color": COLORS[0]}]

    def rang(self, tablet: dict[str, Any], to: str) -> None:
        """The parents call: the family's phones hear it too, so a call is never missed for want of a wall nearby."""
        name = next((p["name"] for p in self.callable(tablet) if p["id"] == to or p["name"] == to), tablet["by"])
        self._phone(tablet, "ring", force=True, to=name)

    def talked(self, tablet: dict[str, Any]) -> None:
        """A call was answered, for the weekly line on the parents' sharing sheet."""
        now = time.time()
        tablet["calls"] = [c for c in tablet.get("calls", []) if c > now - 7 * 86400] + [now]
        self._save()

    def seen(self, tablet: dict[str, Any]) -> None:
        """The tablet asked: it is online. Telling the family is only for a change (offline to online)."""
        was = tablet.get("last_seen") or 0
        tablet["last_seen"] = time.time()
        if time.time() - was > OFFLINE_S:
            tablet["told"].pop("offline", None)
            self._tell()

    def act(self, tablet: dict[str, Any], body: dict[str, Any]) -> bool:
        """One tap from the tablet. False: not allowed (or not yet: calls come with a later step)."""
        action = body.get("action")
        now = time.time()
        private = self.paused(tablet)
        if action == "welcome":
            tablet["welcomed"] = True
        elif action == "alive":
            self._sign(tablet, now)
            # A touch says nothing new about the day while paused, so nothing more is kept.
            return True
        elif action == "read":
            note = next((n for n in tablet["notes"] if n["id"] == body.get("id")), None)
            if note is None:
                return False
            if not note.get("read_at"):
                note["read_at"] = now
                note["private"] = private
        elif action == "done":
            reminder = next((r for r in tablet["reminders"] if r["id"] == body.get("id")), None)
            if reminder is None:
                return False
            if self._done_today(tablet, reminder["id"]) is None:
                tablet["done"].append({"rid": reminder["id"], "day": self._today(tablet), "at": now, "private": private})
                tablet["done"] = [d for d in tablet["done"] if d["at"] > now - DAYS_KEPT * 86400]
        elif action == "heart":
            tablet["hearts"] = ([now] + tablet.get("hearts", []))[:20]
            self.hass.bus.async_fire(EVENT_HEART, {"tablet": tablet["id"], "home": tablet["home"]})
            self._phone(tablet, "heart", force=True)
        elif action == "pause":
            tomorrow = self._local(tablet) + timedelta(days=1)
            tablet["paused_until"] = tomorrow.replace(hour=7, minute=0, second=0, microsecond=0).timestamp()
        elif action == "resume":
            tablet["paused_until"] = None
        elif action in ("glow_seen", "glow_back"):
            self._glow_seen(tablet, str(body.get("id") or ""), now, private)
            # A hello light back is the parents' own reach, like a heart: it goes also while sharing is paused.
            if action == "glow_back" and (not self.pro() or not self._glow_in(tablet, "back", now)):
                return False
        else:
            return False
        if action != "alive":
            self._sign(tablet, now)
        self._tell()
        return True

    def _sign(self, tablet: dict[str, Any], now: float) -> None:
        if self.paused(tablet):
            return
        tablet["last_alive"] = now
        day = self._today(tablet)
        self._morning_glow(tablet, day)
        if day not in tablet["first"]:
            tablet["first"][day] = now
            keep = sorted(tablet["first"])[-DAYS_KEPT:]
            tablet["first"] = {d: tablet["first"][d] for d in keep}
            tablet["told"].pop("morning", None)
            self._tell()

    # ---- What the family sees ----

    def usual_morning(self, tablet: dict[str, Any]) -> float | None:
        """Minutes after midnight of the usual first touch, from at least 5 of the last 7 days, or None."""
        today = self._local(tablet).date()
        zone = self._local(tablet).tzinfo
        minutes = []
        for back in range(1, 8):
            day = (today - timedelta(days=back)).isoformat()
            ts = tablet["first"].get(day)
            if ts:
                local = dt_util.utc_from_timestamp(ts).astimezone(zone)
                minutes.append(local.hour * 60 + local.minute)
        return statistics.median(minutes) if len(minutes) >= 5 else None

    def summary(self, tablet: dict[str, Any]) -> dict[str, Any]:
        paused = self.paused(tablet)
        first = tablet["first"].get(self._today(tablet))
        usual = self.usual_morning(tablet)
        reminders = []
        for r in tablet["reminders"]:
            done = self._done_today(tablet, r["id"])
            # Done while paused: once sharing is back, the family sees that it was done, never when (the reminder's
            # own time stands in). While paused nothing about it goes out, not even that it is quiet.
            hidden = bool(done is not None and done.get("private"))
            entry = {"id": r["id"], "title": r["title"], "detail": r.get("detail"), "time": r["time"], "done": None}
            if done is not None and not (hidden and paused):
                entry["done"] = self._at_today(tablet, r["time"]) if hidden else done["at"]
                if hidden:
                    entry["quiet"] = True
            reminders.append(entry)
        return {
            "id": tablet["id"],
            "home": tablet["home"],
            "by": tablet["by"],
            "lang": tablet.get("lang"),
            "town": tablet.get("town"),
            "people": tablet["people"],
            "notify": tablet.get("notify"),
            "linked": tablet.get("device") is not None,
            "welcomed": bool(tablet.get("welcomed")),
            "paused": tablet["paused_until"] if paused else None,
            # While paused the family sees only "Paused": not even whether the tablet is on.
            "online": None if paused else bool(tablet.get("last_seen")) and time.time() - tablet["last_seen"] < 120,
            "last_seen": None if paused else tablet.get("last_seen"),
            "day": None if paused else {"first": first, "usual": usual, "last": tablet.get("last_alive")},
            "reminders": reminders,
            "notes": [self._note_seen(n, paused) for n in tablet["notes"][:10]],
            "photos": len(tablet["photos"]),
            "visits": tablet["visits"],
            "hearts": tablet.get("hearts", [])[:5],
            "told": dict(tablet["told"]),
            "pro": self.pro(),
            "called": tablet.get("called") or "",
            "morning_glow": tablet.get("morning_glow", True),
            "glows": self.glows_in(tablet, paused),
            "hello": self._hello_seen(tablet, paused),
        }

    @staticmethod
    def _note_seen(n: dict[str, Any], paused: bool) -> dict[str, Any]:
        """A note as the family sees it. Read while paused: after resume, read, with the note's own time standing in."""
        entry = {"id": n["id"], "from": n["from"], "text": n["text"], "at": n["at"], "read": n.get("read_at")}
        if n.get("private") and n.get("read_at"):
            if paused:
                entry["read"] = None
            else:
                entry["read"] = n["at"]
                entry["quiet"] = True
        return entry

    def summaries(self) -> list[dict[str, Any]]:
        return [self.summary(t) for t in self.tablets]

    # ---- Hello light (Pro) ----

    def _parents_night(self, tablet: dict[str, Any]) -> bool:
        h = self._local(tablet).hour
        return h >= NIGHT[0] or h < NIGHT[1]

    def _show_at(self, tablet: dict[str, Any], now: float) -> float:
        """When a hello light may glow on the parents' tablet: now, or their next 7 AM when it is night there."""
        if not self._parents_night(tablet):
            return now
        local = self._local(tablet)
        morning = local.replace(hour=NIGHT[1], minute=0, second=0, microsecond=0)
        if local.hour >= NIGHT[1]:
            morning += timedelta(days=1)
        return morning.timestamp()

    def glow(self, tablet_id: str, by: str, color: str | None = None) -> str:
        """The family sends a hello light: "ok", "wait" (one a minute), "pro" or "gone"."""
        tablet = self.get(tablet_id)
        if tablet is None:
            return "gone"
        if not self.pro():
            return "pro"
        now = time.time()
        out = tablet.setdefault("glows_out", [])
        if out and now - out[0]["at"] < GLOW_GAP_S:
            return "wait"
        name = _clean(by, 30) or tablet["by"]
        person = next((p for p in tablet.get("people", []) if p["name"].lower() == name.lower()), None)
        tone = color if color and _COLOR.match(color) else (person or {}).get("color") or GLOW_COLOR
        out.insert(0, {"id": _new_id(), "from": name, "color": tone, "at": now, "show_at": self._show_at(tablet, now), "seen_at": None, "private": False})
        del out[GLOW_KEPT:]
        # The tablet's call line, when it is open, hears it at once (else its next read, within 15 seconds).
        if (line := self.lines.get(tablet["id"])) is not None and not line.closed:
            self.hass.async_create_task(line.send_json({"t": "glow"}))
        self._tell()
        return "ok"

    def glow_now(self, tablet: dict[str, Any]) -> dict[str, Any] | None:
        """The hello light the parents' tablet shows now: the newest not seen yet, for 30 minutes from its time."""
        now = time.time()
        g = next((g for g in tablet.get("glows_out", []) if not g.get("seen_at")), None)
        if g is None or not g["show_at"] <= now < g["show_at"] + GLOW_SHOW_S:
            return None
        return {"id": g["id"], "from": g["from"], "color": g["color"], "at": g["at"] * 1000, "waited": g["show_at"] - g["at"] > 60}

    def _glow_seen(self, tablet: dict[str, Any], glow_id: str, now: float, private: bool) -> None:
        """Seen on the parents' tablet: this hello light, and the older ones it stood for."""
        found = False
        for g in tablet.get("glows_out", []):
            found = found or not glow_id or g["id"] == glow_id
            if found and not g.get("seen_at"):
                g["seen_at"] = now
                g["private"] = private

    def _glow_in(self, tablet: dict[str, Any], kind: str, now: float) -> bool:
        """A glow for the family's walls: "back" (the parents sent one) or "morning" (they are up)."""
        inn = tablet.setdefault("glows_in", [])
        last = next((g for g in inn if g["kind"] == kind), None)
        if kind == "back" and last and now - last["at"] < GLOW_GAP_S:
            return False
        inn.insert(0, {"key": _new_id(), "kind": kind, "at": now, "answered": None})
        del inn[GLOW_KEPT:]
        return True

    def _morning_glow(self, tablet: dict[str, Any], day: str) -> None:
        """The first sign of life in the parents' morning makes the family's walls glow, once a day."""
        if tablet.get("up") == day or not tablet.get("welcomed") or not tablet.get("morning_glow", True):
            return
        if not MORNING_GLOW[0] <= self._local(tablet).hour < MORNING_GLOW[1] or not self.pro():
            return
        tablet["up"] = day
        self._glow_in(tablet, "morning", time.time())
        self._tell()

    def glows_in(self, tablet: dict[str, Any], paused: bool) -> list[dict[str, Any]]:
        """The glows the family's walls show now. While paused, a morning glow is not shown (none is made then)."""
        now = time.time()
        return [
            {"key": g["key"], "kind": g["kind"], "at": g["at"]}
            for g in tablet.get("glows_in", [])
            if not g.get("answered") and now - g["at"] < GLOW_IN_S and not (paused and g["kind"] == "morning")
        ]

    def answer_glow(self, tablet_id: str, key: str) -> bool:
        """A family wall touched a glow: it stops on every wall."""
        tablet = self.get(tablet_id)
        g = next((g for g in (tablet or {}).get("glows_in", []) if g["key"] == key), None)
        if tablet is None or g is None:
            return False
        if not g.get("answered"):
            g["answered"] = time.time()
            self._tell()
        return True

    @staticmethod
    def _hello_seen(tablet: dict[str, Any], paused: bool) -> dict[str, Any] | None:
        """The last hello light the family sent, as the family sees it: sent, waits for their morning, or seen."""
        g = next(iter(tablet.get("glows_out", [])), None)
        if g is None:
            return None
        seen = g.get("seen_at")
        quiet = bool(seen and g.get("private"))
        if quiet and paused:
            seen = None
        return {"at": g["at"], "from": g["from"], "show_at": g["show_at"], "seen": seen, "quiet": quiet and not paused}

    # ---- Gentle lines (Pro) ----

    def _night(self, kind: str = "") -> bool:
        h = dt_util.now().hour
        return h >= (LATE_NIGHT if kind == "late" else NIGHT[0]) or h < NIGHT[1]

    def _phone(self, tablet: dict[str, Any], kind: str, force: bool = False, **fill: str) -> None:
        from .phones import phones_of

        # Never at night, except a call the parents start themselves. A heart and a call are free; the rest is Pro.
        if (self._night(kind) and kind != "ring") or (not force and not self.pro()):
            return
        lang = (self.hass.config.language or "en").split("-")[0]
        words = WORDS.get(lang, WORDS["en"])
        text = words[kind].format(home=tablet["home"], **fill)
        persons = tablet.get("notify")
        if persons is None:
            persons = [s.entity_id for s in self.hass.states.async_all("person")]
        for person in persons:
            for phone in phones_of(self.hass, person):
                self.hass.async_create_task(
                    self.hass.services.async_call("notify", phone["service"], {"title": words["title"], "message": text, "data": {"tag": f"hadash-family-{tablet['id']}-{kind}"}})
                )

    def late_at(self, tablet: dict[str, Any], reminder: dict[str, Any]) -> float:
        """When a reminder not Done is told to the family: an hour after its time, but by 10:55 PM, since lines stop
        at 11 PM, and never sooner than 15 minutes after it (so a reminder after 10:40 PM is not told). A reminder
        added after its time today waits for tomorrow."""
        at = self._at_today(tablet, reminder["time"])
        if (reminder.get("since") or 0) > at:
            return float("inf")
        cap = dt_util.now().replace(hour=LATE_LAST[0], minute=LATE_LAST[1], second=0, microsecond=0).timestamp()
        return min(at + LATE_S, max(cap, at + 15 * 60))

    def _drop_old_photos(self, tablet: dict[str, Any]) -> bool:
        """Photos past PHOTO_DAYS leave the list and the disk, and their links stop."""
        now = time.time()
        old = [p for p in tablet["photos"] if now - p["at"] >= PHOTO_DAYS * 86400]
        if not old:
            return False
        tablet["photos"] = [p for p in tablet["photos"] if p not in old]
        for photo in old:
            self.hass.async_add_executor_job(self._remove_file, photo["id"])
        return True

    def _clock(self, minutes: float) -> str:
        t = dt_util.now().replace(hour=int(minutes // 60), minute=int(minutes % 60))
        return t.strftime("%H:%M")

    async def tick(self, _now: datetime | None = None) -> None:
        now = time.time()
        changed = False
        for tablet in self.tablets:
            today = self._today(tablet)
            await self._weather(tablet)
            changed = self._drop_old_photos(tablet) or changed
            if not tablet.get("welcomed") or self.paused(tablet):
                continue
            told = tablet["told"]
            # A reminder not Done may be told until 11 PM (evening pills matter); see late_at.
            if not self._night("late"):
                for r in tablet["reminders"]:
                    key = f"late:{r['id']}"
                    if self._done_today(tablet, r["id"]) is None and now > self.late_at(tablet, r) and told.get(key) != today:
                        told[key] = today
                        self._phone(tablet, "late", what=r["title"], time=r["time"])
                        changed = True
            # No other lines at night, and nothing is marked as told then: a line due at night waits for the morning.
            if self._night():
                continue
            if tablet.get("last_seen") and now - tablet["last_seen"] > OFFLINE_S and told.get("offline") is None:
                told["offline"] = now
                self._phone(tablet, "offline")
                changed = True
            usual = self.usual_morning(tablet)
            local = self._local(tablet)
            minute = local.hour * 60 + local.minute
            if usual is not None and usual < 12 * 60 and today not in tablet["first"] and minute * 60 > usual * 60 + MORNING_LATE_S and told.get("morning") != today:
                told["morning"] = today
                self._phone(tablet, "morning", time=self._clock(usual))
                changed = True
        if changed:
            self._tell()

    async def _weather(self, tablet: dict[str, Any]) -> None:
        town = tablet.get("town")
        if not town or time.time() - self._weather_at.get(tablet["id"], 0) < WEATHER_S:
            return
        self._weather_at[tablet["id"]] = time.time()
        try:
            session = async_get_clientsession(self.hass)
            async with session.get(
                "https://api.open-meteo.com/v1/forecast",
                params={"latitude": town["lat"], "longitude": town["lon"], "current": "temperature_2m,weather_code", "timezone": "auto"},
                timeout=15,
            ) as r:
                data = await r.json()
            current = data["current"]
            tablet["weather"] = {"temp": round(float(current["temperature_2m"]), 1), "cond": _cond(int(current["weather_code"]))}
        except (ClientError, TimeoutError, KeyError, ValueError, TypeError):
            _LOGGER.debug("Family mode: no weather for %s", tablet["home"], exc_info=True)


async def find_town(hass: HomeAssistant, name: str, lang: str) -> list[dict[str, Any]]:
    """Places for a town name (Open-Meteo geocoding, no key): name, country, latitude, longitude."""
    try:
        session = async_get_clientsession(hass)
        async with session.get("https://geocoding-api.open-meteo.com/v1/search", params={"name": name, "count": 5, "language": lang, "format": "json"}, timeout=15) as r:
            data = await r.json()
    except (ClientError, TimeoutError, ValueError):
        return []
    return [
        {"name": p.get("name"), "area": ", ".join(x for x in (p.get("admin1"), p.get("country")) if x), "lat": p["latitude"], "lon": p["longitude"]}
        for p in data.get("results") or []
        if "latitude" in p and "longitude" in p
    ]


# ---- The tablet's door (no Home Assistant login) ----

_HEADERS = {
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "X-Robots-Tag": "noindex, nofollow",
}


def _ip(request: web.Request) -> str:
    return str(request.remote or "?")


class FamilyStateView(HomeAssistantView):
    """/api/hadash/family/state (GET) and /api/hadash/family/do (POST), with the key and the device in headers."""

    url = f"{PATH}/state"
    extra_urls = [f"{PATH}/do"]
    name = "hadash:family:state"
    requires_auth = False

    def _door(self, request: web.Request) -> tuple[FamilyTablets, dict[str, Any] | None, web.Response | None]:
        family: FamilyTablets = request.app["hass"].data[FAMILY]
        ip = _ip(request)
        # The key first: a right key passes even when its address is blocked (see check).
        was_blocked = family.blocked(ip)
        tablet = family.check(request.headers.get(HEADER), request.headers.get(DEVICE), ip)
        if tablet is not None:
            family.zone(tablet, request.headers.get(ZONE))
        if tablet is None:
            if was_blocked:
                return family, None, web.json_response({"error": "wait"}, status=429, headers=_HEADERS)
            return family, None, web.json_response({"error": "ended"}, status=401, headers=_HEADERS)
        if family.busy(tablet):
            return family, None, web.json_response({"error": "wait"}, status=429, headers=_HEADERS)
        return family, tablet, None

    async def get(self, request: web.Request) -> web.Response:
        if not request.path.endswith("/state"):
            raise web.HTTPMethodNotAllowed("GET", ["POST"])
        family, tablet, refused = self._door(request)
        if refused is not None:
            return refused
        family.seen(tablet)
        return web.json_response(family.page(tablet), headers=_HEADERS)

    async def post(self, request: web.Request) -> web.Response:
        if not request.path.endswith("/do"):
            raise web.HTTPMethodNotAllowed("POST", ["GET"])
        family, tablet, refused = self._door(request)
        if refused is not None:
            return refused
        if (request.content_length or 0) > 1000:
            return web.json_response({"error": "bad"}, status=400, headers=_HEADERS)
        try:
            body = await request.json()
        except ValueError:
            body = None
        if not isinstance(body, dict) or not family.act(tablet, body):
            return web.json_response({"error": "not allowed"}, status=403, headers=_HEADERS)
        return web.json_response({"ok": True}, headers=_HEADERS)


class FamilyCallView(HomeAssistantView):
    """/api/hadash/family/window: the tablet's line for calls (a websocket). A browser cannot send headers on a
    websocket, so the first message carries the key and the device secret: {"t": "hi", "key": ..., "device": ...}.
    After that the tablet is one family home on the family window (family_window.py), with the same messages."""

    url = f"{PATH}/window"
    name = "hadash:family:window"
    requires_auth = False

    async def get(self, request: web.Request) -> web.StreamResponse:
        hass = request.app["hass"]
        family: FamilyTablets = hass.data[FAMILY]
        window = hass.data.get(WINDOW)
        ip = _ip(request)
        if window is None:
            return web.json_response({"error": "off"}, status=503, headers=_HEADERS)
        ws = web.WebSocketResponse(max_msg_size=CALL_MSG_BYTES)
        await ws.prepare(request)
        try:
            first = await ws.receive(timeout=CALL_HELLO_S)
            hello = json.loads(first.data) if first.type == WSMsgType.TEXT else None
        except (TimeoutError, ValueError, TypeError):
            hello = None
        tablet = family.check(hello.get("key"), hello.get("device"), ip) if isinstance(hello, dict) and hello.get("t") == "hi" else None
        if tablet is None:
            await ws.close(code=CLOSE_ENDED, message=b"ended")
            return ws
        tablet_id = tablet["id"]

        async def send(msg: dict[str, Any]) -> None:
            if msg.get("t") == "answer":
                family.talked(tablet)
            if not ws.closed:
                await ws.send_json(msg)

        peer = Peer(f"f:{tablet_id}", tablet["home"], send)
        # One line for each tablet: a new one (the page reloaded) takes the place of the old one.
        # Closed first, with its own code, so the old page knows not to take the line back; a call on it ends.
        if (old := family.lines.get(tablet_id)) and not old.closed:
            hass.async_create_task(old.close(code=CLOSE_REPLACED, message=b"replaced"))
        family.lines[tablet_id] = ws
        await ws.send_json({"t": "ok"})
        window.joined(peer)
        family.seen(tablet)
        times: deque[float] = deque()
        try:
            while True:
                try:
                    m = await ws.receive(timeout=CALL_IDLE_S)
                except TimeoutError:
                    break
                if m.type in (WSMsgType.CLOSE, WSMsgType.CLOSING, WSMsgType.CLOSED, WSMsgType.ERROR):
                    break
                if m.type != WSMsgType.TEXT:
                    if m.type in (WSMsgType.ERROR, WSMsgType.CLOSE):
                        break
                    continue
                # Forgotten or set up again in the Studio: the line closes at once.
                if family.get(tablet_id) is not tablet or not tablet.get("key"):
                    break
                now = time.time()
                times.append(now)
                while times and times[0] < now - 1:
                    times.popleft()
                if len(times) > CALL_MSGS_PER_S:
                    continue
                try:
                    msg = json.loads(m.data)
                except ValueError:
                    continue
                if not isinstance(msg, dict):
                    continue
                kind = msg.get("t")
                if kind == "ring":
                    msg["name"] = tablet["home"]
                elif kind == "answer":
                    family.talked(tablet)
                window.from_peer(peer, msg)
                # A ring the family's home took (not busy, not a second ring in a row): their phones hear it too.
                if kind == "ring" and window.call and window.call.id == msg.get("call") and window.call.peer == peer.key:
                    family.rang(tablet, str(msg.get("to") or "")[:40])
        finally:
            if not ws.closed:
                await ws.close()
            if family.lines.get(tablet_id) is ws:
                del family.lines[tablet_id]
            window.left(peer)
        return ws


class FamilyPhotoView(HomeAssistantView):
    """/api/hadash/family/photo/<id>?t=<token>: one photo the family sent. An <img> cannot send headers, so each
    photo has its own random token instead of the key."""

    url = f"{PATH}/photo/{{photo_id:[a-z0-9]+}}"
    name = "hadash:family:photo"
    requires_auth = False

    async def get(self, request: web.Request, photo_id: str) -> web.Response:
        hass = request.app["hass"]
        family: FamilyTablets = hass.data[FAMILY]
        photo = family.photo_of(photo_id, request.query.get("t", "")) if _ID.match(photo_id) else None
        if photo is None:
            return web.Response(status=404, headers=_HEADERS)
        data = await hass.async_add_executor_job(family.read_photo, photo_id)
        if data is None:
            return web.Response(status=404, headers=_HEADERS)
        return web.Response(body=data, content_type=photo.get("type") or "image/jpeg", headers={**_HEADERS, "Cache-Control": "private, max-age=86400"})


class FamilyUploadView(HomeAssistantView):
    """/api/hadash/family/upload/<tablet> (POST, signed in): a photo from a family phone, the raw image as the body."""

    url = f"{PATH}/upload/{{tablet_id:[a-z0-9]+}}"
    name = "hadash:family:upload"
    requires_auth = True

    async def post(self, request: web.Request, tablet_id: str) -> web.Response:
        hass = request.app["hass"]
        if (request.content_length or 0) > PHOTO_BYTES:
            return web.json_response({"error": "too big"}, status=413)
        # read(n) gives only what has arrived so far: read to the end, within the limit.
        buf = bytearray()
        while chunk := await request.content.read(64 * 1024):
            buf += chunk
            if len(buf) > PHOTO_BYTES:
                return web.json_response({"error": "too big"}, status=413)
        data = bytes(buf)
        user = request.get("hass_user")
        by = _clean(request.query.get("from"), 30) or (user.name if user else "")
        ok = await hass.data[FAMILY].add_photo(tablet_id, data, by)
        return web.json_response({"ok": ok}, status=200 if ok else 400)


# ---- The family's screens (signed in) ----


def _admin(connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> bool:
    if connection.user and connection.user.is_admin:
        return True
    connection.send_error(msg["id"], "unauthorized", "Only an admin can set up a family tablet.")
    return False


# Extra keys (a summary sent back as it came, with Done for today) are dropped, never refused.
_PEOPLE = [vol.Schema({vol.Optional("id"): str, vol.Required("name"): str, vol.Optional("color"): str, vol.Optional("person"): vol.Any(None, str)}, extra=vol.REMOVE_EXTRA)]
_REMINDERS = [vol.Schema({vol.Optional("id"): str, vol.Required("title"): str, vol.Optional("detail"): vol.Any(None, str), vol.Required("time"): str}, extra=vol.REMOVE_EXTRA)]
_TOWN = vol.Any(None, {vol.Required("name"): str, vol.Optional("area"): str, vol.Required("lat"): vol.Coerce(float), vol.Required("lon"): vol.Coerce(float)})
_SETTINGS = {
    vol.Optional("home"): str,
    vol.Optional("by"): str,
    vol.Optional("lang"): vol.Any(None, vol.In(tuple(WORDS))),
    vol.Optional("town"): _TOWN,
    vol.Optional("people"): _PEOPLE,
    vol.Optional("reminders"): _REMINDERS,
    vol.Optional("notify"): vol.Any(None, [vol.Match(r"^person\.[a-z0-9_]+$")]),
    vol.Optional("called"): str,
    vol.Optional("morning_glow"): bool,
}


@websocket_api.websocket_command({vol.Required("type"): "hadash/family/subscribe"})
@callback
def ws_subscribe(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """Every family tablet, as the family sees it. Any signed-in screen: the family's own walls and phones."""
    family: FamilyTablets = hass.data[FAMILY]

    @callback
    def changed() -> None:
        connection.send_message(websocket_api.event_message(msg["id"], {"tablets": family.summaries()}))

    connection.subscriptions[msg["id"]] = family.async_listen(changed)
    connection.send_result(msg["id"])
    changed()


@websocket_api.websocket_command({vol.Required("type"): "hadash/family/make", **_SETTINGS})
@callback
def ws_make(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """A new family tablet: {id, key, url}. The key is shown only now."""
    if not _admin(connection, msg):
        return
    settings = {k: v for k, v in msg.items() if k not in ("id", "type")}
    connection.send_result(msg["id"], hass.data[FAMILY].make(settings))


@websocket_api.websocket_command({vol.Required("type"): "hadash/family/new_key", vol.Required("tablet"): str})
@callback
def ws_new_key(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    if not _admin(connection, msg):
        return
    connection.send_result(msg["id"], hass.data[FAMILY].new_key(msg["tablet"]))


@websocket_api.websocket_command({vol.Required("type"): "hadash/family/forget", vol.Required("tablet"): str})
@callback
def ws_forget(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """Forget this tablet: its key stops at once, and what the family sent to it is removed."""
    if not _admin(connection, msg):
        return
    hass.data[FAMILY].forget(msg["tablet"])
    connection.send_result(msg["id"], {})


@websocket_api.websocket_command({vol.Required("type"): "hadash/family/settings", vol.Required("tablet"): str, **_SETTINGS})
@callback
def ws_settings(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    if not _admin(connection, msg):
        return
    settings = {k: v for k, v in msg.items() if k not in ("id", "type", "tablet")}
    connection.send_result(msg["id"], {"ok": hass.data[FAMILY].settings(msg["tablet"], settings)})


def _person_of(hass: HomeAssistant, connection: websocket_api.ActiveConnection) -> str:
    user = connection.user
    for state in hass.states.async_all("person") if user else ():
        if state.attributes.get("user_id") == user.id:
            return str(state.attributes.get("friendly_name") or state.name)
    return ""


def _sender(hass: HomeAssistant, connection: websocket_api.ActiveConnection, given: str | None) -> str:
    if given:
        return given
    user = connection.user
    if user is None:
        return ""
    for state in hass.states.async_all("person"):
        if state.attributes.get("user_id") == user.id:
            return str(state.attributes.get("friendly_name") or state.name)
    return user.name or ""


@websocket_api.websocket_command({vol.Required("type"): "hadash/family/note", vol.Required("tablet"): str, vol.Required("text"): str, vol.Optional("from"): str})
@callback
def ws_note(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """A note for the parents' tablet, from any signed-in family screen."""
    ok = hass.data[FAMILY].note(msg["tablet"], msg["text"], _sender(hass, connection, msg.get("from")))
    connection.send_result(msg["id"], {"ok": ok})


@websocket_api.websocket_command({vol.Required("type"): "hadash/family/glow", vol.Required("tablet"): str, vol.Optional("from"): str, vol.Optional("color"): str})
@callback
def ws_glow(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """A hello light for the parents' tablet, from any signed-in family screen: {ok, why}."""
    # A wall often signs in as a plain user ("Kitchen"): only a person's own name goes, else the one who set it up.
    why = hass.data[FAMILY].glow(msg["tablet"], msg.get("from") or _person_of(hass, connection), msg.get("color"))
    connection.send_result(msg["id"], {"ok": why == "ok", "why": why})


@websocket_api.websocket_command({vol.Required("type"): "hadash/family/glow_seen", vol.Required("tablet"): str, vol.Required("key"): str})
@callback
def ws_glow_seen(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """A family wall touched a glow from the parents: it stops on every wall."""
    connection.send_result(msg["id"], {"ok": hass.data[FAMILY].answer_glow(msg["tablet"], msg["key"])})


@websocket_api.websocket_command({vol.Required("type"): "hadash/family/visit", vol.Required("tablet"): str, vol.Required("at"): str, vol.Required("title"): str, vol.Optional("detail"): str})
@callback
def ws_visit(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    at = dt_util.parse_datetime(msg["at"])
    if at is None:
        connection.send_error(msg["id"], "invalid_format", "at must be a date and time")
        return
    if at.tzinfo is None:
        at = at.replace(tzinfo=dt_util.get_default_time_zone())
    connection.send_result(msg["id"], {"ok": hass.data[FAMILY].visit(msg["tablet"], at, msg["title"], msg.get("detail", ""))})


@websocket_api.websocket_command({vol.Required("type"): "hadash/family/remove", vol.Required("tablet"): str, vol.Required("kind"): vol.In(("note", "photo", "visit")), vol.Required("item"): str})
@callback
def ws_remove(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    family: FamilyTablets = hass.data[FAMILY]
    {"note": family.remove_note, "photo": family.remove_photo, "visit": family.remove_visit}[msg["kind"]](msg["tablet"], msg["item"])
    connection.send_result(msg["id"], {})


@websocket_api.websocket_command({vol.Required("type"): "hadash/family/town", vol.Required("name"): str})
@websocket_api.async_response
async def ws_town(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """Places for the parents' town, for their weather."""
    lang = (hass.config.language or "en").split("-")[0]
    connection.send_result(msg["id"], {"places": await find_town(hass, msg["name"][:80], lang)})


async def async_setup(hass: HomeAssistant) -> None:
    global _ZONES  # noqa: PLW0603 - read once, then only looked at
    _ZONES = frozenset(await hass.async_add_executor_job(zoneinfo.available_timezones))
    family = FamilyTablets(hass)
    await family.async_load()
    hass.data[FAMILY] = family
    hass.http.register_view(FamilyStateView())
    hass.http.register_view(FamilyPhotoView())
    hass.http.register_view(FamilyCallView())
    hass.http.register_view(FamilyUploadView())
    for command in (ws_subscribe, ws_make, ws_new_key, ws_forget, ws_settings, ws_note, ws_glow, ws_glow_seen, ws_visit, ws_remove, ws_town):
        websocket_api.async_register_command(hass, command)
    async_track_time_interval(hass, family.tick, TICK, cancel_on_shutdown=True)
