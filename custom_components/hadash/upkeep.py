"""House care by real use (free): what the house needs, from how long things really ran, not from the calendar.

A furnace filter does not wear out in three months. It wears out in hours of air through it. Home Assistant already
knows those hours, so this part counts them and says, in plain words, what needs care and when:

1. Counted by real use. Each thing gets a typical life in running hours, and the hours it really ran are counted
   from Home Assistant's history:
   - the furnace or heat pump filter: hours of heating, cooling or fan (climate hvac_action), 300 hours;
   - a dehumidifier filter: 250 hours on; a humidifier pad: 500 hours on; an air purifier filter: 4000 hours on;
   - a hot tub filter: 120 hours of heating (a rinse);
   - a robot vacuum's brushes: 20 hours of cleaning, only when the vacuum does not report its own parts.
   The life can be changed on the card. "Done" starts the count again, with Undo.
2. Told by the device. Some devices report their own parts: a dishwasher's salt or rinse aid, a vacuum's filter
   time left, a printer's ink. Those are shown as the device says, never guessed.
3. Batteries. A battery at 20 % or less, or a battery that is low by its own sensor. The daily level is kept for a
   few months, so the card can say "about 3 weeks left" before it is low. Phones, tablets, cars and other things
   that charge themselves are left out. A smoke alarm says so, because that one matters most.

Each item says how soon: "about 4 days" from the hours it ran each day lately. Nothing needs setup. Everything is
free. The count runs every 30 minutes in the recorder's own thread, so it never slows Home Assistant down. The
tablets ask with hadash/upkeep/list.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
import logging
import re
import time
from typing import Any

import voluptuous as vol

from homeassistant.components import websocket_api
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import Event, HomeAssistant, State, callback
from homeassistant.helpers import area_registry as ar, device_registry as dr, entity_registry as er
from homeassistant.helpers.event import async_call_later, async_track_time_interval
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import STORAGE_VERSION
from .energy import profile

_LOGGER = logging.getLogger(__name__)

UPKEEP = "hadash_upkeep"
STORAGE_KEY = "hadash.upkeep"
EVERY = timedelta(minutes=30)
FIRST_LOOK_S = 120
# The first count goes back this far (Home Assistant keeps 10 days of history by default).
SEED = timedelta(days=10)
# One count never reads more than this, after a long stop.
MAX_WINDOW = timedelta(days=30)
KEEP_RATE_DAYS = 21
KEEP_BATTERY_DAYS = 120
UNDO_S = 30 * 60
SOON_SHARE = 0.9
SOON_DAYS = 7
BATTERY_DUE, BATTERY_SOON, BATTERY_SHOW = 10, 20, 30
BATTERY_FORECAST_DAYS = 30

# Typical life in running hours. Kept on the safe side: a filter a little early is fine, a burned blower is not.
LIFE: dict[str, float] = {
    "hvac": 300,
    "dehumidifier": 250,
    "humidifier": 500,
    "purifier": 4000,
    "spa": 120,
    "vacuum": 20,
}
HVAC_RUN = {"heating": "heat", "cooling": "cool", "fan": "fan", "drying": "fan"}

L = r"(?<![a-zà-ÿ])"


def _w(*words: str) -> re.Pattern[str]:
    return re.compile(L + "(?:" + "|".join(words) + ")", re.I)


SPA = _w(r"hot.?tub", r"spa(?![a-z])", "jacuzzi", "whirlpool", "sauna")
PURIFIER = _w("purif", r"air.?clean", "luftrein", "épurat", "epurat", "purificador", "luchtrein")
SMOKE = _w("smoke", "fumée", "fumee", "rauch", "humo", r"co(?![a-z])", "carbon", "monoxide", "nest.?protect")
# Things that charge themselves: their battery is not a job.
RECHARGE = _w(
    "phone", "iphone", "pixel", "galaxy", "ipad", "tablet", "kindle", "fire.?hd", "watch", "laptop", "macbook", "car(?![a-z])",
    "vehicle", "tesla", r"ev(?![a-z])", "powerwall", "ups(?![a-z])", "inverter", "solar", "home.?battery", "storage", "mower",
    "roomba", "vacuum", "robot", "headphone", "airpods", "earbud", "remote.?app",
)
RECHARGE_PLATFORMS = {
    "mobile_app", "hadash", "fully_kiosk", "icloud", "icloud3", "ios", "tesla", "tesla_fleet", "teslemetry", "tessie",
    "powerwall", "enphase_envoy", "solaredge", "huawei_solar", "victron", "apcupsd", "nut", "roomba", "roborock",
    "ecovacs", "xiaomi_miio", "dreame", "husqvarna_automower", "bmw_connected_drive", "mercedes_me", "renault",
    "kia_uvo", "hyundai", "volvo", "audi_connect", "android_ip_webcam", "browser_mod", "apple_tv", "androidtv",
}

# What a device says about its own parts. thing -> words.
THINGS: list[tuple[str, re.Pattern[str]]] = [
    ("salt", _w("salt", "sel(?![a-z])", "salz", "sal(?![a-z])", "zout")),
    ("rinse", _w(r"rinse", "rinçage", "rincage", "klarspül", "klarspul", "abrillantador", "glansspoel")),
    ("descale", _w("descal", "détartr", "detartr", "entkalk", "descalcif", "ontkalk")),
    ("filter", _w("filter", "filtre", "filtro")),
    ("brush", _w("brush", "brosse", "bürste", "burste", "cepillo", "borstel", "roller")),
    ("mop", _w("mop", "pad(?![a-z])", "serpill")),
    ("bag", _w("dust.?bag", "bag(?![a-z])", "sac(?![a-z])", "beutel")),
    ("bin", _w(r"bin(?![a-z])", "bin.?full", "dustbin", "bac(?![a-z])", "behälter")),
    ("tank", _w("water.?tank", "tank", "réservoir", "reservoir", "wassertank", "depósito")),
    ("ink", _w("ink", "encre", "tinte", "tinta", "inkt", "cartridge")),
    ("toner", _w("toner",)),
    ("sensor", _w(r"sensor.?dirty", "sensor.?clean")),
    ("water", _w(r"water.?filter", "wasserfilter")),
]
LEFT = _w("left", "remaining", "life", "level", "restant", "restante", "verbleib", "rest(?![a-z])", "resterend", "niveau", "nivel", "füllstand", "health")
USED = _w("used", "usage", "dirt", "worn", "verbrauch", "utilis")
DUE_STATES = {"on", "present", "true", "low", "empty", "nearly_empty", "problem", "warning", "full", "refill", "replace", "needed", "required"}
TIME_UNITS = {"h": 1.0, "min": 1 / 60, "s": 1 / 3600, "d": 24.0}


def thing_of(words: str) -> str | None:
    """The part a device reports on ("salt", "filter"), from its plain words, or None."""
    for thing, pattern in THINGS:
        if pattern.search(words):
            return thing
    return None


def run_kind(entity_id: str, name: str, attrs: dict[str, Any], platform: str | None = None) -> str | None:
    """Which wear this entity's running time counts toward, or None."""
    domain, key = entity_id.split(".", 1)
    words = f"{key} {name}"
    if domain == "climate":
        # Without hvac_action, the time the thermostat was set to heat says nothing about the blower.
        if "hvac_action" not in attrs:
            return None
        if SPA.search(words):
            return "spa"
        # Air through a filter: a fan, cooling or a heat pump. A radiator valve or a boiler has no filter.
        modes = set(attrs.get("hvac_modes") or [])
        if attrs.get("fan_modes") or modes & {"cool", "heat_cool", "fan_only", "dry"}:
            return "hvac"
        return None
    if domain == "humidifier":
        return "dehumidifier" if attrs.get("device_class") == "dehumidifier" else "humidifier"
    if domain == "fan":
        return "purifier" if PURIFIER.search(words) else None
    if domain == "vacuum":
        return "vacuum"
    if domain == "switch":
        p = profile(entity_id, name, attrs, platform)
        if p is None:
            return None
        if p.kind == "dryair":
            return "dehumidifier"
        if p.kind == "air":
            return "humidifier"
        if p.kind == "spa" and re.search(r"heat|chauff|heiz|calent|verwarm", words, re.I):
            return "spa"
    return None


def running(kind: str, entity_id: str, state: str, attrs: dict[str, Any]) -> str | None:
    """What this state wears, or None when it is not running. Climate says heat, cool or fan; others say run."""
    if state in ("unavailable", "unknown", "off"):
        return None
    domain = entity_id.split(".", 1)[0]
    if domain == "climate":
        action = HVAC_RUN.get(str(attrs.get("hvac_action")))
        if kind == "spa":
            return "heat" if action == "heat" else None
        return action
    if domain == "vacuum":
        return "run" if state == "cleaning" else None
    if domain == "humidifier":
        action = attrs.get("action")
        if action is not None:
            return "run" if action in ("drying", "humidifying") else None
    return "run" if state == "on" else None


def run_seconds(kind: str, entity_id: str, rows: list[tuple[float, str, dict[str, Any]]], start: float, end: float) -> tuple[float, dict[str, float], set[str]]:
    """(seconds running in [start, end], seconds per local day, what it did: heat/cool/fan/run)."""
    total = 0.0
    days: dict[str, float] = {}
    did: set[str] = set()
    for i, (t, state, attrs) in enumerate(rows):
        t0 = max(t, start)
        t1 = min(rows[i + 1][0] if i + 1 < len(rows) else end, end)
        if t1 <= t0:
            continue
        what = running(kind, entity_id, state, attrs)
        if what is None:
            continue
        did.add(what)
        total += t1 - t0
        a0 = t0
        while a0 < t1:
            local = dt_util.as_local(dt_util.utc_from_timestamp(a0))
            midnight = local.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
            a1 = min(t1, midnight.timestamp())
            day = local.date().isoformat()
            days[day] = days.get(day, 0) + a1 - a0
            a0 = a1
    return total, days, did


def rate_per_day(daily: dict[str, float], since: float, now: float) -> float | None:
    """Average hours a day lately (the last 14 days, or since the count began). None with under 2 days known."""
    known = min(14.0, (now - since) / 86400)
    if known < 2:
        return None
    today = dt_util.as_local(dt_util.utc_from_timestamp(now)).date()
    days = {(today - timedelta(days=i)).isoformat() for i in range(int(known) + 1)}
    return sum(v for d, v in daily.items() if d in days) / known


def battery_days_left(samples: dict[str, float], now: float) -> float | None:
    """Days until 10 %, from a straight line through the daily lows of the last 45 days. None when it is not falling
    clearly or there is too little to say (under 7 days, under 3 points of drop)."""
    today = dt_util.as_local(dt_util.utc_from_timestamp(now)).date()
    points = []
    for d, v in samples.items():
        try:
            age = (today - datetime.fromisoformat(d).date()).days
        except ValueError:
            continue
        if 0 <= age <= 45:
            points.append((-age, v))
    if len(points) < 7:
        return None
    points.sort()
    # A battery change on the way (a jump up of 15 points or more): only count after it.
    for i in range(len(points) - 1, 0, -1):
        if points[i][1] - points[i - 1][1] >= 15:
            points = points[i:]
            break
    if len(points) < 7 or points[0][1] - points[-1][1] < 3:
        return None
    n = len(points)
    mx = sum(x for x, _ in points) / n
    my = sum(y for _, y in points) / n
    var = sum((x - mx) ** 2 for x, _ in points)
    if var == 0:
        return None
    slope = sum((x - mx) * (y - my) for x, y in points) / var
    if slope >= -0.05:
        return None
    level = points[-1][1]
    return max(0.0, (level - BATTERY_DUE) / -slope)


def state_of(share: float | None, days_left: float | None) -> str:
    if share is not None and share >= 1:
        return "due"
    if (share is not None and share >= SOON_SHARE) or (days_left is not None and days_left <= SOON_DAYS):
        return "soon"
    return "ok"


ORDER = {"due": 0, "soon": 1, "ok": 2}


class HouseCare:
    """Counts real running hours toward each job, keeps the batteries' daily lows, and makes the care list."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self._store: Store[dict[str, Any]] = Store(hass, STORAGE_VERSION, STORAGE_KEY)
        self.data: dict[str, Any] = {"jobs": {}, "batteries": {}, "marks": {}, "last": None}
        self._lock = asyncio.Lock()
        self._stops: list[Any] = []
        self.counted_at = 0.0

    async def async_load(self) -> None:
        self.data = (await self._store.async_load()) or {}
        for k, v in (("jobs", {}), ("batteries", {}), ("marks", {}), ("last", None)):
            self.data.setdefault(k, v)

    def start(self) -> None:
        async def tick(_now: Any = None) -> None:
            try:
                await self.count()
            except Exception:  # noqa: BLE001 - house care must never break anything
                _LOGGER.debug("House care count failed", exc_info=True)

        self._stops = [async_call_later(self.hass, FIRST_LOOK_S, tick), async_track_time_interval(self.hass, tick, EVERY)]

        @callback
        def stop(_event: Event) -> None:
            for s in self._stops:
                s()
            self._stops = []

        self.hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, stop)

    # What there is to look after

    def _registry(self) -> tuple[er.EntityRegistry, dr.DeviceRegistry, ar.AreaRegistry]:
        return er.async_get(self.hass), dr.async_get(self.hass), ar.async_get(self.hass)

    def _where(self, entry: er.RegistryEntry | None) -> tuple[str | None, str | None]:
        """(device name, area name) of an entity."""
        _ents, devs, areas = self._registry()
        if entry is None:
            return None, None
        dev = devs.async_get(entry.device_id) if entry.device_id else None
        area_id = entry.area_id or (dev.area_id if dev else None)
        area = areas.async_get_area(area_id) if area_id else None
        return (dev.name_by_user or dev.name) if dev else None, area.name if area else None

    def runners(self) -> dict[str, str]:
        """{entity_id: kind} of what wears by running."""
        ents, _devs, _areas = self._registry()
        reporting = {e.device_id for e in self._device_parts_entries() if e.device_id}
        out: dict[str, str] = {}
        for s in self.hass.states.async_all(("climate", "humidifier", "fan", "vacuum", "switch")):
            entry = ents.async_get(s.entity_id)
            if entry is not None and (entry.entity_category is not None or entry.hidden_by or entry.disabled_by):
                continue
            kind = run_kind(s.entity_id, s.name, dict(s.attributes), entry.platform if entry else None)
            if kind is None:
                continue
            # A vacuum or purifier that reports its own parts is told by the device, not guessed.
            if kind in ("vacuum", "purifier") and entry is not None and entry.device_id in reporting:
                continue
            out[s.entity_id] = kind
        return out

    def _device_parts_entries(self) -> list[er.RegistryEntry]:
        ents, _devs, _areas = self._registry()
        out = []
        for s in self.hass.states.async_all(("sensor", "binary_sensor")):
            if self._part(s) is None:
                continue
            entry = ents.async_get(s.entity_id)
            if entry is not None:
                out.append(entry)
        return out

    def _part(self, s: State) -> dict[str, Any] | None:
        """What a device says about one of its parts: {thing, state, value?, unit?}, or None when it says nothing."""
        words = f"{s.entity_id.split('.', 1)[1]} {s.name}"
        cls = s.attributes.get("device_class")
        if cls in ("battery", "battery_charging", "temperature", "humidity", "power", "energy", "pm25", "pm10", "aqi"):
            return None
        thing = thing_of(words)
        if thing is None:
            return None
        domain = s.entity_id.split(".", 1)[0]
        value = s.state.lower()
        if value in ("unavailable", "unknown", ""):
            return {"thing": thing, "state": "ok", "quiet": True}
        if domain == "binary_sensor":
            return {"thing": thing, "state": "due" if value == "on" else "ok"}
        unit = s.attributes.get("unit_of_measurement")
        try:
            number = float(s.state)
        except ValueError:
            number = None
        if number is None:
            # An enum: Home Connect says "present" while the salt is nearly empty.
            return {"thing": thing, "state": "due" if value in DUE_STATES else "ok"}
        if unit == "%" and not USED.search(words):
            if not LEFT.search(words) and thing not in ("ink", "toner", "salt", "rinse", "filter", "brush", "water"):
                return None
            state = "due" if number <= 5 else "soon" if number <= 15 else "ok"
            return {"thing": thing, "state": state, "value": round(number), "unit": "%"}
        if unit in TIME_UNITS and LEFT.search(words):
            hours = number * TIME_UNITS[unit]
            seen = max(hours, float(self.data["marks"].get(f"max:{s.entity_id}", 0)))
            self.data["marks"][f"max:{s.entity_id}"] = seen
            state = "due" if hours <= 0 else "soon" if hours <= max(5.0, seen * 0.1) else "ok"
            return {"thing": thing, "state": state, "hours": round(hours, 1)}
        return None

    def _rechargeable(self, entry: er.RegistryEntry | None, words: str, by_device: dict[str, list[str]]) -> bool:
        if entry is not None and entry.platform in RECHARGE_PLATFORMS:
            return True
        if RECHARGE.search(words):
            return True
        if entry is not None and entry.device_id:
            for eid in by_device.get(entry.device_id, []):
                st = self.hass.states.get(eid)
                if eid.split(".", 1)[0] in ("vacuum", "lawn_mower", "device_tracker"):
                    return True
                if st is not None and (st.attributes.get("device_class") == "battery_charging" or re.search(r"charging|battery_state|charger", eid)):
                    return True
        return False

    def batteries(self) -> dict[str, dict[str, Any]]:
        """{entity_id: {value?, low, smoke}} of batteries someone has to change by hand."""
        ents, devs, _areas = self._registry()
        by_device: dict[str, list[str]] = {}
        for e in ents.entities.values():
            if e.device_id:
                by_device.setdefault(e.device_id, []).append(e.entity_id)
        out: dict[str, dict[str, Any]] = {}
        seen_devices: set[str] = set()
        for s in [*self.hass.states.async_all("sensor"), *self.hass.states.async_all("binary_sensor")]:
            if s.attributes.get("device_class") != "battery":
                continue
            entry = ents.async_get(s.entity_id)
            if entry is not None and (entry.hidden_by or entry.disabled_by):
                continue
            dev_name, _area = self._where(entry)
            words = f"{s.entity_id} {s.name} {dev_name or ''}"
            if self._rechargeable(entry, words, by_device):
                continue
            # One battery per device: the number wins over the low flag.
            key_dev = entry.device_id if entry and entry.device_id else s.entity_id
            smoke = bool(SMOKE.search(words))
            if s.entity_id.startswith("sensor."):
                if s.attributes.get("unit_of_measurement") != "%":
                    continue
                try:
                    v = float(s.state)
                except ValueError:
                    continue
                if not 0 <= v <= 100:
                    continue
                seen_devices.add(key_dev)
                out[s.entity_id] = {"value": round(v), "low": v <= BATTERY_SOON, "smoke": smoke, "dev": key_dev}
            else:
                if s.state not in ("on", "off"):
                    continue
                out.setdefault(f"flag:{key_dev}", {"id": s.entity_id, "low": s.state == "on", "smoke": smoke, "dev": key_dev})
        # A flag only when its device has no number.
        return {k: v for k, v in out.items() if not k.startswith("flag:") or v["dev"] not in seen_devices}

    # The count

    async def count(self) -> None:
        async with self._lock:
            try:
                from homeassistant.components.recorder import get_instance, history  # noqa: PLC0415
            except ImportError:
                return
            now = dt_util.utcnow()
            last = self.data.get("last")
            start = dt_util.utc_from_timestamp(last) if isinstance(last, (int, float)) else now - SEED
            start = max(start, now - MAX_WINDOW)
            runners = self.runners()
            jobs = self.data["jobs"]
            for eid, kind in runners.items():
                jobs.setdefault(eid, {"kind": kind, "hours": 0.0, "since": start.timestamp(), "daily": {}, "did": []})
                jobs[eid]["kind"] = kind
            ids = list(runners)
            rows: dict[str, list[Any]] = {}
            if ids:
                recorder = get_instance(self.hass)
                rows = await recorder.async_add_executor_job(
                    lambda: history.get_significant_states(self.hass, start, now, ids, include_start_time_state=True, significant_changes_only=True)
                )
            self.add_counts(runners, rows, start.timestamp(), now.timestamp())
            self.sample_batteries(now.timestamp())
            self.data["last"] = now.timestamp()
            self.counted_at = time.time()
            await self._store.async_save(self.data)

    def add_counts(self, runners: dict[str, str], rows: dict[str, list[Any]], t0: float, t1: float) -> None:
        jobs = self.data["jobs"]
        for eid, kind in runners.items():
            hist = history_rows(rows.get(eid, []), t0)
            if not hist:
                continue
            job = jobs[eid]
            # A job made after a Done counts only from then.
            a = max(t0, float(job.get("since", t0)))
            secs, days, did = run_seconds(kind, eid, hist, a, t1)
            job["hours"] = round(float(job.get("hours", 0)) + secs / 3600, 3)
            daily = job.setdefault("daily", {})
            for d, v in days.items():
                daily[d] = round(daily.get(d, 0) + v / 3600, 3)
            for d in sorted(daily)[:-KEEP_RATE_DAYS]:
                daily.pop(d, None)
            job["did"] = sorted(set(job.get("did", [])) | did)

    def sample_batteries(self, now: float) -> None:
        day = dt_util.as_local(dt_util.utc_from_timestamp(now)).date().isoformat()
        store = self.data["batteries"]
        for eid, b in self.batteries().items():
            if "value" not in b:
                continue
            samples = store.setdefault(eid, {})
            samples[day] = min(samples.get(day, 101), b["value"])
            for d in sorted(samples)[:-KEEP_BATTERY_DAYS]:
                samples.pop(d, None)
        # Forget batteries that are gone.
        live = set(self.batteries())
        for eid in [e for e in store if e not in live]:
            store.pop(eid)

    # The list

    def items(self, now: float | None = None) -> list[dict[str, Any]]:
        now = now or time.time()
        ents, _devs, _areas = self._registry()
        marks = self.data["marks"]
        out: list[dict[str, Any]] = []
        runners = self.runners()
        for eid, job in self.data["jobs"].items():
            if eid not in runners:
                continue
            life = float(job.get("life") or LIFE.get(job["kind"], 300))
            hours = float(job.get("hours", 0))
            rate = rate_per_day(job.get("daily", {}), float(job.get("since", now)), now)
            days_left = (max(0.0, life - hours) / rate) if rate and rate > 0.01 else None
            share = hours / life if life else 0
            dev, area = self._where(ents.async_get(eid))
            out.append({
                "key": f"run:{eid}", "source": "run", "kind": job["kind"], "ids": [eid], "device": dev, "area": area,
                "hours": round(hours), "life": round(life), "share": round(share, 3), "per_day": round(rate, 1) if rate else None,
                "days_left": round(days_left, 1) if days_left is not None else None, "since": job.get("since"),
                "did": job.get("did", []), "state": state_of(share, days_left), "hidden": bool(job.get("hidden")),
                "undo": bool(job.get("undo") and now - job["undo"].get("at", 0) < UNDO_S),
            })
        for s in self.hass.states.async_all(("sensor", "binary_sensor")):
            part = self._part(s)
            if part is None or part.get("quiet"):
                continue
            entry = ents.async_get(s.entity_id)
            if entry is not None and (entry.hidden_by or entry.disabled_by):
                continue
            dev, area = self._where(entry)
            key = f"part:{s.entity_id}"
            mark = marks.get(key) or {}
            state = part["state"]
            # Done on a part the device still reports: quiet for 3 days, then shown again. Fixed: the mark goes.
            if state == "ok":
                marks.pop(key, None)
            elif mark.get("done") and now - mark["done"] < 3 * 86400:
                state = "ok"
            out.append({"key": key, "source": "part", "kind": part["thing"], "ids": [s.entity_id], "device": dev, "area": area,
                        "value": part.get("value"), "unit": part.get("unit"), "hours_left": part.get("hours"), "state": state,
                        "hidden": bool(mark.get("hidden")), "undo": bool(mark.get("done") and now - mark["done"] < UNDO_S)})
        store = self.data["batteries"]
        for eid, b in self.batteries().items():
            key = f"battery:{eid}"
            mark = marks.get(key) or {}
            value = b.get("value")
            days_left = battery_days_left(store.get(eid, {}), now) if value is not None else None
            if value is not None:
                state = "due" if value <= BATTERY_DUE else "soon" if value <= BATTERY_SOON else "ok"
                if state == "ok" and days_left is not None and days_left <= BATTERY_FORECAST_DAYS:
                    state = "soon"
                show = value <= BATTERY_SHOW or state != "ok"
            else:
                state = "due" if b["low"] else "ok"
                show = b["low"]
            # Done: quiet until the level rises (a fresh battery), or for 2 weeks with no level.
            if mark.get("done"):
                risen = value is not None and value >= float(mark.get("value", 100)) + 15
                if risen or state == "ok" and value is None:
                    marks.pop(key, None)
                    mark = {}
                elif now - mark["done"] < 14 * 86400:
                    state, show = "ok", False
            if not show and not mark.get("hidden"):
                continue
            src = b.get("id", eid)
            dev, area = self._where(ents.async_get(src))
            out.append({"key": key, "source": "battery", "kind": "battery", "ids": [src], "device": dev, "area": area,
                        "value": value, "smoke": b["smoke"], "days_left": round(days_left, 1) if days_left is not None else None,
                        "state": state, "hidden": bool(mark.get("hidden")), "undo": bool(mark.get("done") and now - mark["done"] < UNDO_S)})
        out.sort(key=lambda i: (i["hidden"], ORDER[i["state"]], 0 if i.get("smoke") else 1, -(i.get("share") or 0), i.get("days_left") if i.get("days_left") is not None else 9e9))
        return out

    def summary(self) -> dict[str, Any]:
        items = self.items()
        shown = [i for i in items if not i["hidden"]]
        return {
            "ready": True,
            "counted": self.counted_at > 0 or self.data.get("last") is not None,
            "items": items,
            "due": sum(1 for i in shown if i["state"] == "due"),
            "soon": sum(1 for i in shown if i["state"] == "soon"),
            "watching": len(shown),
            "at": time.time(),
        }

    # The taps

    async def done(self, key: str) -> bool:
        now = time.time()
        source, _, eid = key.partition(":")
        if source == "run":
            job = self.data["jobs"].get(eid)
            if job is None:
                return False
            job["undo"] = {"at": now, "hours": job.get("hours", 0), "since": job.get("since"), "daily": dict(job.get("daily", {}))}
            job["hours"], job["since"], job["daily"] = 0.0, now, {}
            job.setdefault("log", []).append(now)
            job["log"] = job["log"][-10:]
        elif source in ("part", "battery"):
            b = self.batteries().get(eid) if source == "battery" else None
            mark = self.data["marks"].setdefault(key, {})
            mark["done"] = now
            if b and b.get("value") is not None:
                mark["value"] = b["value"]
        else:
            return False
        await self._store.async_save(self.data)
        return True

    async def undo(self, key: str) -> bool:
        source, _, eid = key.partition(":")
        if source == "run":
            job = self.data["jobs"].get(eid)
            u = job.get("undo") if job else None
            if not u:
                return False
            job["hours"], job["since"], job["daily"] = u["hours"], u["since"], u["daily"]
            job.pop("undo", None)
            if job.get("log"):
                job["log"].pop()
        else:
            mark = self.data["marks"].get(key)
            if not mark or "done" not in mark:
                return False
            mark.pop("done", None)
            mark.pop("value", None)
        await self._store.async_save(self.data)
        return True

    async def set_life(self, key: str, hours: float) -> bool:
        source, _, eid = key.partition(":")
        job = self.data["jobs"].get(eid) if source == "run" else None
        if job is None:
            return False
        job["life"] = max(5.0, min(20000.0, float(hours)))
        await self._store.async_save(self.data)
        return True

    async def hide(self, key: str, hidden: bool) -> bool:
        source, _, eid = key.partition(":")
        if source == "run":
            job = self.data["jobs"].get(eid)
            if job is None:
                return False
            job["hidden"] = hidden
        else:
            self.data["marks"].setdefault(key, {})["hidden"] = hidden
        await self._store.async_save(self.data)
        return True


def history_rows(states: list[Any], t0: float) -> list[tuple[float, str, dict[str, Any]]]:
    """(time, state, attributes) from the recorder's answer, oldest first."""
    out = []
    for st in states:
        if isinstance(st, State):
            out.append((st.last_changed.timestamp(), st.state, dict(st.attributes)))
        elif isinstance(st, dict):
            lc = st.get("last_changed")
            parsed = dt_util.parse_datetime(lc) if isinstance(lc, str) else None
            out.append((parsed.timestamp() if parsed else t0, st.get("state", ""), st.get("attributes", {})))
    return sorted(out, key=lambda r: r[0])


async def async_setup(hass: HomeAssistant) -> None:
    care = HouseCare(hass)
    await care.async_load()
    hass.data[UPKEEP] = care
    care.start()
    for handler in (ws_list, ws_done, ws_undo, ws_life, ws_hide):
        websocket_api.async_register_command(hass, handler)


# Like Energy this week, this works for every login: wall tablets often use a plain user, and a tap on Done is the
# whole point of the card. Nothing here changes a device.

KEY = vol.All(str, vol.Length(min=4, max=300), vol.Match(r"^(run|part|battery):"))


def _answer(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any], ok: bool = True) -> None:
    care: HouseCare = hass.data[UPKEEP]
    try:
        state = care.summary()
    except Exception:  # noqa: BLE001
        _LOGGER.debug("House care list failed", exc_info=True)
        state = {"ready": False, "items": []}
    connection.send_result(msg["id"], {**state, "ok": ok})


@websocket_api.websocket_command({vol.Required("type"): "hadash/upkeep/list"})
@callback
def ws_list(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    _answer(hass, connection, msg)


@websocket_api.websocket_command({vol.Required("type"): "hadash/upkeep/done", vol.Required("key"): KEY})
@websocket_api.async_response
async def ws_done(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    _answer(hass, connection, msg, await hass.data[UPKEEP].done(msg["key"]))


@websocket_api.websocket_command({vol.Required("type"): "hadash/upkeep/undo", vol.Required("key"): KEY})
@websocket_api.async_response
async def ws_undo(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    _answer(hass, connection, msg, await hass.data[UPKEEP].undo(msg["key"]))


@websocket_api.websocket_command({vol.Required("type"): "hadash/upkeep/life", vol.Required("key"): KEY, vol.Required("hours"): vol.Coerce(float)})
@websocket_api.async_response
async def ws_life(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    _answer(hass, connection, msg, await hass.data[UPKEEP].set_life(msg["key"], msg["hours"]))


@websocket_api.websocket_command({vol.Required("type"): "hadash/upkeep/hide", vol.Required("key"): KEY, vol.Required("hidden"): bool})
@websocket_api.async_response
async def ws_hide(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    _answer(hass, connection, msg, await hass.data[UPKEEP].hide(msg["key"], msg["hidden"]))
