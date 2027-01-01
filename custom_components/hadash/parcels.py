"""Parcels on their way (free): one calm list for every screen, from the sources the home already has.

We keep no connection to a carrier ourselves. Two sources are read, both, when they are there:

1. The parcel integrations of the community (github.com/ha-parcel-integrations, more than 90 carriers). Each has sensors
   whose "parcels" attribute lists parcels in one shared shape (their "parcel contract"). A carrier that can follow a
   single number has the action <carrier>.track_parcel. They tell the expected day.
2. Home Assistant's own 17TRACK integration, through its action get_packages. It tells the status and the last place,
   and no expected day, so we never show one for it.

What the family adds here stays here: a parcel's name, "this is a surprise", and "it is inside". A surprise is never
sent to the screens with its sender, and its name is never given to the source.

The number can be said or typed at the wall, or pasted on a phone: the wall shows a code to scan, the phone opens one
small page (no login) that can do one thing, hand over a text to that wall. The link works once and for ten minutes,
and the wall reads the number from the text and asks before it adds anything.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta
import hmac
import logging
from pathlib import Path
import re
import secrets
import time
from typing import Any

from aiohttp import web
import voluptuous as vol

from homeassistant.components import websocket_api
from homeassistant.components.http import HomeAssistantView
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant, State, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import async_track_state_change_event, async_track_time_interval
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import STORAGE_VERSION

_LOGGER = logging.getLogger(__name__)

PARCELS = "hadash_parcels"
STORAGE_KEY = "hadash.parcels"
SEVENTEEN = "seventeentrack"
AGGREGATOR = "parcel_aggregator"
LOOK_EVERY = timedelta(minutes=2)
# 17TRACK is asked over the internet: every 15 minutes is plenty, its own integration asks every 10.
ASK_EVERY = 15 * 60
# A delivered parcel stays this long, unless somebody says that it is inside.
KEEP = timedelta(hours=36)
FORGET = 90 * 86400
MAX_MARKS = 300

STATUSES = {"registered", "in_transit", "out_for_delivery", "at_pickup_point", "delivered", "returning", "problem", "unknown"}
SEVENTEEN_STATUS = {
    "not_found": "registered",
    "in_transit": "in_transit",
    "ready_to_be_picked_up": "at_pickup_point",
    "delivered": "delivered",
    "undelivered": "problem",
    "alert": "problem",
    # No news for a long time. The carrier does not say what happened.
    "expired": "unknown",
}


# ---- Reading the sources: pure functions ----


def code_of(value: Any) -> str:
    """A tracking number as one word: "1z 999-aa1" is "1Z999AA1"."""
    return re.sub(r"[^A-Z0-9]", "", str(value or "").upper())


def _text(value: Any, longest: int = 80) -> str | None:
    text = " ".join(str(value).split()) if value not in (None, "") else ""
    return text[:longest] or None


def _when(value: Any) -> str | None:
    """A time as ISO text with its zone; a time without a zone is the home's."""
    parsed = value if isinstance(value, datetime) else dt_util.parse_datetime(str(value)) if value else None
    if parsed is None:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt_util.get_default_time_zone())
    return parsed.isoformat()


def read_contract(raw: Any, domain: str) -> dict[str, Any] | None:
    """One parcel of the community's shared shape. A return that is over, or a broken row, is None."""
    if not isinstance(raw, dict) or not isinstance(raw.get("status"), str):
        return None
    code = code_of(raw.get("barcode"))
    if not code:
        return None
    status = raw["status"] if raw["status"] in STATUSES else "unknown"
    if status == "returning" and raw.get("delivered"):
        return None
    return {
        "code": code,
        "source": domain,
        "carrier": _text(raw.get("carrier"), 40),
        "name": _text(raw.get("contents")),
        "from": _text(raw.get("sender"), 60),
        "status": status,
        "place": _text(raw.get("pickup_point"), 60) if raw.get("pickup") else None,
        "pickup": bool(raw.get("pickup")),
        "due_from": _when(raw.get("planned_from")),
        "due_to": _when(raw.get("planned_to")),
        "delivered_at": _when(raw.get("delivered_at")),
        "exact": raw.get("delivered_at") is not None,
    }


def read_seventeen(raw: Any) -> dict[str, Any] | None:
    """One package of 17TRACK's get_packages. Its time has no sure time zone, so it is never "exact"."""
    if not isinstance(raw, dict):
        return None
    code = code_of(raw.get("tracking_number"))
    if not code:
        return None
    name = _text(raw.get("friendly_name"))
    key = re.sub(r"[^a-z]+", "_", str(raw.get("status") or "").lower()).strip("_")
    status = SEVENTEEN_STATUS.get(key, "unknown")
    return {
        "code": code,
        "source": SEVENTEEN,
        "carrier": None,
        "name": None if name and code_of(name) == code else name,
        "from": None,
        "status": status,
        "place": _text(raw.get("location"), 60),
        "pickup": status == "at_pickup_point",
        "due_from": None,
        "due_to": None,
        "delivered_at": _when(raw.get("timestamp")) if status == "delivered" else None,
        "exact": False,
    }


def one_each(parcels: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The same parcel from several sources is one parcel: the carrier's own, then the collected list, then 17TRACK."""
    rank = {SEVENTEEN: 2, AGGREGATOR: 1}
    out: dict[str, dict[str, Any]] = {}
    for p in sorted(parcels, key=lambda p: rank.get(p["source"], 0)):
        first = out.setdefault(p["code"], p)
        if first is not p and not first.get("name"):
            first["name"] = p.get("name")
    return list(out.values())


# ---- The list ----


class Parcels:
    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self._store: Store[dict[str, Any]] = Store(hass, STORAGE_VERSION, STORAGE_KEY)
        # Per number: name, secret, inside, moving (last seen on its way), here (first seen delivered), at.
        self.marks: dict[str, dict[str, Any]] = {}
        self.seventeen: list[dict[str, Any]] = []
        self.names: dict[str, str] = {}
        self._asked: float | None = None
        self._moving: dict[str, float] = {}
        self._listeners: list[Callable[[], None]] = []
        self._stop: list[Callable[[], None]] = []
        self._tracked: set[str] = set()
        self._untrack: Callable[[], None] | None = None
        self._last: dict[str, Any] | None = None
        self.phone: dict[str, Any] | None = None

    async def async_load(self) -> None:
        data = await self._store.async_load() or {}
        marks = data.get("marks")
        old = time.time() - FORGET
        if isinstance(marks, dict):
            self.marks = {k: v for k, v in marks.items() if isinstance(v, dict) and v.get("at", 0) > old}

    def _save(self) -> None:
        if len(self.marks) > MAX_MARKS:
            keep = sorted(self.marks, key=lambda k: self.marks[k].get("at", 0))[-MAX_MARKS:]
            self.marks = {k: self.marks[k] for k in keep}
        self._store.async_delay_save(lambda: {"marks": self.marks}, 5)

    def mark(self, code: str, **what: Any) -> None:
        self.marks[code] = {**self.marks.get(code, {}), **what, "at": time.time()}
        self._save()

    # ---- Sources ----

    def seventeen_entry(self) -> Any:
        for entry in self.hass.config_entries.async_entries(SEVENTEEN):
            if entry.state is ConfigEntryState.LOADED:
                return entry
        return None

    def carriers(self) -> list[dict[str, str]]:
        """Where a new number can go: each carrier that follows single numbers, then 17TRACK."""
        out = []
        for domain, services in self.hass.services.async_services().items():
            if "track_parcel" in services:
                out.append({"id": domain, "name": self.names.get(domain) or domain.replace("_", " ").title()})
        out.sort(key=lambda c: c["name"].lower())
        if self.seventeen_entry() is not None and self.hass.services.has_service(SEVENTEEN, "add_package"):
            out.append({"id": SEVENTEEN, "name": "17TRACK"})
        return out

    async def _learn_names(self) -> None:
        from homeassistant.loader import async_get_integration  # noqa: PLC0415

        for domain, services in self.hass.services.async_services().items():
            if "track_parcel" in services and domain not in self.names:
                try:
                    self.names[domain] = (await async_get_integration(self.hass, domain)).name
                except Exception:  # noqa: BLE001 (a name only: the domain will do)
                    self.names[domain] = domain.replace("_", " ").title()

    def _contract_states(self) -> list[tuple[State, str]]:
        """The sensors that list incoming parcels, with their integration."""
        reg = er.async_get(self.hass)
        out = []
        for state in self.hass.states.async_all("sensor"):
            if not isinstance(state.attributes.get("parcels"), list):
                continue
            entry = reg.async_get(state.entity_id)
            words = f"{state.entity_id} {entry.unique_id if entry else ''} {(entry.translation_key or '') if entry else ''}"
            if "outgoing" in words:
                continue
            out.append((state, entry.platform if entry else "parcels"))
        return out

    async def _ask_seventeen(self) -> None:
        entry = self.seventeen_entry()
        if entry is None:
            self.seventeen = []
            return
        self._asked = time.monotonic()
        try:
            answer = await self.hass.services.async_call(
                SEVENTEEN, "get_packages", {"config_entry_id": entry.entry_id}, blocking=True, return_response=True
            )
        except Exception as err:  # noqa: BLE001 (17TRACK is away: the last list stays)
            _LOGGER.debug("17TRACK did not answer: %s", err)
            return
        rows = (answer or {}).get("packages")
        self.seventeen = [p for raw in rows if (p := read_seventeen(raw))] if isinstance(rows, list) else []

    # ---- What the screens see ----

    def info(self) -> dict[str, Any]:
        """The whole answer for a screen. Guests see no parcels."""
        from .camera_ask import guests_here  # noqa: PLC0415

        if guests_here(self.hass):
            return {"ready": True, "sources": False, "carriers": [], "parcels": [], "guests": True}
        states = self._contract_states()
        carriers = self.carriers()
        rows = [p for state, domain in states for raw in state.attributes["parcels"] if (p := read_contract(raw, domain))]
        now = dt_util.utcnow()
        changed = False
        out = []
        for p in one_each(rows + [dict(p) for p in self.seventeen]):
            mark = self.marks.get(p["code"], {})
            if p["status"] != "delivered":
                self._moving[p["code"]] = now.timestamp()
                if not mark.get("moving") or mark.get("inside") or mark.get("here"):
                    self.marks[p["code"]] = {**mark, "moving": now.timestamp(), "inside": False, "here": None, "at": now.timestamp()}
                    changed = True
            else:
                if not mark.get("here"):
                    mark = {**mark, "here": now.timestamp(), "moving": self._moving.get(p["code"]) or mark.get("moving"), "at": now.timestamp()}
                    self.marks[p["code"]] = mark
                    changed = True
                here = dt_util.utc_from_timestamp(mark["here"])
                told = dt_util.parse_datetime(p["delivered_at"]) if p["delivered_at"] else None
                at = told if told and p["exact"] else here
                if mark.get("inside") or now - at > KEEP or (told and now - told > KEEP + timedelta(days=1)):
                    continue
                # From when a camera may have seen it: an hour before the carrier's own time, or, without a sure time,
                # since it was last known to be on its way. "watched": we saw it on its way, so we may say what we missed.
                moving = mark.get("moving")
                since = at - timedelta(hours=1) if told and p["exact"] else max(dt_util.utc_from_timestamp(moving) if moving else at, at - timedelta(hours=14))
                p.update(delivered_at=at.isoformat(), here=here.isoformat(), door_from=since.isoformat(), watched=bool(moving))
            mark = self.marks.get(p["code"], {})
            p["name"] = mark.get("name") or p["name"]
            p["secret"] = bool(mark.get("secret"))
            if p["secret"]:
                # A surprise: the sender would tell it, and so would a name that came from the source.
                p["from"] = None
                p["name"] = mark.get("name")
            p.pop("exact")
            out.append(p)
        if changed:
            self._save()
        return {"ready": True, "sources": bool(states or carriers), "carriers": carriers, "parcels": out}

    # ---- Following ----

    @callback
    def async_listen(self, cb: Callable[[], None]) -> Callable[[], None]:
        self._listeners.append(cb)
        if len(self._listeners) == 1:
            self._stop.append(async_track_time_interval(self.hass, self._look, LOOK_EVERY))
            self.hass.async_create_task(self._look())

        def stop() -> None:
            if cb in self._listeners:
                self._listeners.remove(cb)
            if not self._listeners:
                for s in self._stop:
                    s()
                self._stop.clear()
                if self._untrack:
                    self._untrack()
                self._untrack = None
                self._tracked = set()

        return stop

    async def _look(self, _now: datetime | None = None) -> None:
        await self._learn_names()
        if self._asked is None or time.monotonic() - self._asked >= ASK_EVERY or (self.seventeen and self.seventeen_entry() is None):
            await self._ask_seventeen()
        if not self._listeners:
            return
        ids = {state.entity_id for state, _ in self._contract_states()}
        if ids != self._tracked:
            if self._untrack:
                self._untrack()
            self._tracked = ids
            self._untrack = async_track_state_change_event(self.hass, sorted(ids), self._changed) if ids else None
        self.tell()

    @callback
    def _changed(self, _event: Any) -> None:
        self.tell()

    @callback
    def tell(self, *, always: bool = False) -> None:
        info = self.info()
        if info == self._last and not always:
            return
        self._last = info
        for cb in list(self._listeners):
            cb()

    # ---- Adding and ending ----

    async def add(self, code: str, carrier: str | None, name: str | None, secret: bool) -> str | None:
        """Follow a number. None when it went well, else why not: choose, none, more, or refused."""
        places = [c["id"] for c in self.carriers()]
        if not places:
            return "none"
        if carrier is None and len(places) == 1:
            carrier = places[0]
        if carrier not in places:
            return "choose"
        # The name of a surprise stays here: the source shows its names in Home Assistant.
        shown = None if secret else name
        try:
            if carrier == SEVENTEEN:
                await self.hass.services.async_call(
                    SEVENTEEN,
                    "add_package",
                    {"config_entry_id": self.seventeen_entry().entry_id, "package_tracking_number": code, "package_friendly_name": shown or "Parcel"},
                    blocking=True,
                )
            else:
                data: dict[str, Any] = {"tracking_code": code}
                known, needed = self._fields(carrier)
                if needed - {"tracking_code"}:
                    return "more"
                if shown and "contents" in known:
                    data["contents"] = shown
                await self.hass.services.async_call(carrier, "track_parcel", data, blocking=True)
        except Exception as err:  # noqa: BLE001 (any refusal is told to the person at the wall)
            _LOGGER.warning("%s did not take the parcel: %s", carrier, err)
            return "refused"
        self.mark(code, name=name, secret=secret, inside=False, here=None)
        if carrier == SEVENTEEN:
            await self._ask_seventeen()
        await self._look()
        self.tell(always=True)
        return None

    def _fields(self, domain: str) -> tuple[set[str], set[str]]:
        """The fields of a carrier's track_parcel, and the ones it cannot do without."""
        service = self.hass.services.async_services_for_domain(domain).get("track_parcel")
        fields = getattr(getattr(service, "schema", None), "schema", None)
        if not isinstance(fields, dict):
            return set(), set()
        return {str(k) for k in fields}, {str(k) for k in fields if type(k).__name__ == "Required"}

    async def remove(self, code: str) -> bool:
        """Stop following a parcel, where it is followed."""
        done = False
        entry = self.seventeen_entry()
        try:
            if entry is not None and any(p["code"] == code for p in self.seventeen):
                await self.hass.services.async_call(SEVENTEEN, "archive_package", {"config_entry_id": entry.entry_id, "package_tracking_number": code}, blocking=True)
                self.seventeen = [p for p in self.seventeen if p["code"] != code]
                done = True
            for state, domain in self._contract_states():
                if domain != AGGREGATOR and self.hass.services.has_service(domain, "untrack_parcel"):
                    raw = next((r for r in state.attributes["parcels"] if isinstance(r, dict) and code_of(r.get("barcode")) == code), None)
                    if raw is not None:
                        await self.hass.services.async_call(domain, "untrack_parcel", {"tracking_code": str(raw["barcode"])}, blocking=True)
                        done = True
                        break
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("The parcel is still followed: %s", err)
            return False
        if done:
            self.marks.pop(code, None)
            self._save()
        self.tell()
        return done


async def async_setup(hass: HomeAssistant) -> None:
    parcels = Parcels(hass)
    await parcels.async_load()
    hass.data[PARCELS] = parcels
    for command in (ws_subscribe, ws_add, ws_mark, ws_remove, ws_phone):
        websocket_api.async_register_command(hass, command)
    hass.http.register_view(ParcelPageView())
    hass.http.register_view(ParcelPasteView())


# ---- The screens ----
# Anyone at a wall of the home may add a parcel or say that it is inside. Guests may not (they see none).

CODE = vol.All(str, code_of, vol.Match(r"^[A-Z0-9]{6,40}$"))
NAME = vol.All(str, lambda s: " ".join(s.split())[:60])


def _guests(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> bool:
    from .camera_ask import guests_here  # noqa: PLC0415

    if guests_here(hass):
        connection.send_error(msg["id"], "guests", "Parcels are private while guests are here.")
        return True
    return False


@websocket_api.websocket_command({vol.Required("type"): "hadash/parcels/subscribe"})
@callback
def ws_subscribe(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    parcels: Parcels = hass.data[PARCELS]

    @callback
    def forward() -> None:
        connection.send_message(websocket_api.event_message(msg["id"], parcels.info()))

    # The answer first: the first look may tell the screens at once.
    connection.send_result(msg["id"])
    forward()
    connection.subscriptions[msg["id"]] = parcels.async_listen(forward)


@websocket_api.websocket_command(
    {
        vol.Required("type"): "hadash/parcels/add",
        vol.Required("code"): CODE,
        vol.Optional("carrier"): vol.Any(None, str),
        vol.Optional("name"): NAME,
        vol.Optional("secret", default=False): bool,
    }
)
@websocket_api.async_response
async def ws_add(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    if _guests(hass, connection, msg):
        return
    problem = await hass.data[PARCELS].add(msg["code"], msg.get("carrier"), msg.get("name") or None, msg["secret"])
    connection.send_result(msg["id"], {"problem": problem})


@websocket_api.websocket_command(
    {
        vol.Required("type"): "hadash/parcels/mark",
        vol.Required("code"): CODE,
        vol.Optional("inside"): bool,
        vol.Optional("name"): NAME,
        vol.Optional("secret"): bool,
    }
)
@callback
def ws_mark(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    if _guests(hass, connection, msg):
        return
    parcels: Parcels = hass.data[PARCELS]
    parcels.mark(msg["code"], **{k: msg[k] for k in ("inside", "name", "secret") if k in msg})
    parcels.tell()
    connection.send_result(msg["id"])


@websocket_api.websocket_command({vol.Required("type"): "hadash/parcels/remove", vol.Required("code"): CODE})
@websocket_api.async_response
async def ws_remove(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    if _guests(hass, connection, msg):
        return
    connection.send_result(msg["id"], {"done": await hass.data[PARCELS].remove(msg["code"])})


# ---- Paste on a phone ----

PATH = "/api/hadash/parcel"
HEADER = "X-Hadash-Parcel"
PAGE = Path(__file__).parent / "parcel_page.html"
PHONE_LIVES = 600
LONGEST = 4000
WRONG_MAX = 20


@websocket_api.websocket_command({vol.Required("type"): "hadash/parcels/phone"})
@callback
def ws_phone(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """A wall asks for a link for a phone, and hears here what the phone pasted. A newer link ends the older one."""
    if _guests(hass, connection, msg):
        return
    from .guest_link import base_url  # noqa: PLC0415

    parcels: Parcels = hass.data[PARCELS]
    base = base_url(hass)
    link = {"key": secrets.token_urlsafe(24), "ends": time.monotonic() + PHONE_LIVES, "wrong": 0}

    @callback
    def pasted(text: str) -> None:
        connection.send_message(websocket_api.event_message(msg["id"], {"text": text}))

    link["pasted"] = pasted
    parcels.phone = link

    @callback
    def stop() -> None:
        if parcels.phone is link:
            parcels.phone = None

    connection.subscriptions[msg["id"]] = stop
    connection.send_result(msg["id"])
    # The key sits after the "#", so it reaches no server log.
    connection.send_message(websocket_api.event_message(msg["id"], {"url": f"{base}{PATH}#{link['key']}" if base else None}))


class ParcelPageView(HomeAssistantView):
    """/api/hadash/parcel: the page itself, one box and one button. It holds nothing of the house."""

    url = PATH
    name = "hadash:parcel"
    requires_auth = False

    async def get(self, request: web.Request) -> web.Response:
        from .guest_link import _PAGE_HEADERS  # noqa: PLC0415

        text = await request.app["hass"].async_add_executor_job(PAGE.read_text)
        return web.Response(text=text, content_type="text/html", headers=_PAGE_HEADERS)


class ParcelPasteView(HomeAssistantView):
    """/api/hadash/parcel/paste (POST): the pasted text, with the key in a header. It only reaches the wall that asked."""

    url = f"{PATH}/paste"
    name = "hadash:parcel:paste"
    requires_auth = False

    async def post(self, request: web.Request) -> web.Response:
        from .guest_link import _HEADERS  # noqa: PLC0415

        parcels: Parcels = request.app["hass"].data[PARCELS]
        link = parcels.phone
        key = request.headers.get(HEADER, "")
        if link is None or time.monotonic() > link["ends"] or link["wrong"] >= WRONG_MAX:
            return web.json_response({"error": "ended"}, status=401, headers=_HEADERS)
        if not hmac.compare_digest(key.encode(), link["key"].encode()):
            link["wrong"] += 1
            return web.json_response({"error": "ended"}, status=401, headers=_HEADERS)
        if (request.content_length or 0) > LONGEST * 4:
            return web.json_response({"error": "long"}, status=413, headers=_HEADERS)
        body = await request.content.read(LONGEST * 4)
        text = body.decode("utf-8", "replace")[:LONGEST].strip()
        if not text:
            return web.json_response({"error": "empty"}, status=400, headers=_HEADERS)
        parcels.phone = None
        link["pasted"](text)
        return web.json_response({"ok": True}, headers=_HEADERS)
