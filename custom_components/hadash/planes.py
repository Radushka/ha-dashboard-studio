"""Planes over your home: what flies near the home now, and where it goes.

The positions and the routes come from adsb.lol (open data, ODbL 1.0; free, no key, 500 requests a day for each internet
address). Airline names (airlines.json) come from the Virtual Radar Server standing data (CC0).

Home Assistant asks, never the screens, once for the whole home, and only while a screen shows the planes. The service
gets a place rounded to a tenth of a degree (up to about 8 km away), never the home's own. Between two requests the
screens move each plane on by its speed and heading, so one request every few minutes is enough for a tile.

Everything here is quiet on purpose: with no answer, a full day's requests or a broken reply, the sky is just empty.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
from pathlib import Path
import time
from typing import Any

from aiohttp import ClientTimeout
import voluptuous as vol

from homeassistant.components import websocket_api
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .const import VERSION
from .radar import RADAR, area

_LOGGER = logging.getLogger(__name__)

PLANES = "hadash_planes"
API = "https://api.adsb.lol"
CREDIT = "Data: adsb.lol (ODbL)"
HEADERS = {"User-Agent": f"DashboardStudio/{VERSION} (Home Assistant; +https://lukaps.com/dashboardstudio/)"}
WAIT = ClientTimeout(total=15)
AIRLINES_FILE = Path(__file__).parent / "airlines.json"

# How far around the (rounded) home the service is asked, in nautical miles, and how far a plane is kept, in km.
RADIUS_NM = 90
KEEP_KM = 170
# The service allows 500 requests a day, counted from midnight UTC. We stop before that.
DAY = 86400
BUDGET = 440
# Extra requests that may be used early in the day, so an evening of looking is not slowed down.
AHEAD = 150
# Seconds between two looks: the open page; a tile with a plane on its way; a tile under a quiet sky; saving requests.
OPEN, NEAR, QUIET, SAVING = 45, 90, 240, 420
# A plane is this many seconds from passing over: worth a route and a closer look.
SOON = 720
# A route is asked again after half a day; a flight nobody knows after two hours.
ROUTE_FOR, UNKNOWN_FOR = 12 * 3600, 2 * 3600
# After this long with no new answer the old planes are gone.
STALE = 900
# The service's own allowance, which it tells with every answer (x-ratelimit-remaining).
ALLOWED = 500
# The wide planes with two aisles, by the start of their type.
WIDE = ("A306", "A310", "A33", "A34", "A35", "A38", "B74", "B76", "B77", "B78", "MD11", "IL96")
KM_PER_NM = 1.852
FT = 0.0003048


def flat(lat: float, lon: float, home: tuple[float, float]) -> tuple[float, float]:
    """Kilometres east and north of home. Flat is close enough for the sky one can see."""
    return (
        ((lon - home[1] + 540) % 360 - 180) * 111.32 * math.cos(math.radians(home[0])),
        (lat - home[0]) * 110.57,
    )


def near_km(height: float) -> float:
    """How close on the ground a plane must be to feel overhead: high ones are seen from farther away."""
    return max(5.0, min(18.0, height * 1.7))


def closest(plane: dict[str, Any], home: tuple[float, float], within: float = SOON) -> tuple[float, float]:
    """The closest this plane comes to home if it flies straight on: (km, seconds from its position)."""
    x, y = flat(plane["lat"], plane["lon"], home)
    if plane["speed"] is None or plane["track"] is None:
        return math.hypot(x, y), 0.0
    v = plane["speed"] / 3600
    vx, vy = v * math.sin(math.radians(plane["track"])), v * math.cos(math.radians(plane["track"]))
    s = max(0.0, min(within, -(x * vx + y * vy) / (v * v))) if v else 0.0
    return math.hypot(x + vx * s, y + vy * s), s


def comes_over(plane: dict[str, Any], home: tuple[float, float]) -> bool:
    return closest(plane, home)[0] <= near_km(plane["height"])


def _number(value: Any) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) else None


def read_planes(data: Any, home: tuple[float, float]) -> list[dict[str, Any]]:
    """The planes in the air near home, from the service's answer, nearest first. Heights in km, speeds in km/h."""
    out: list[dict[str, Any]] = []
    aircraft = data.get("ac") if isinstance(data, dict) else None
    for a in aircraft if isinstance(aircraft, list) else []:
        if not isinstance(a, dict):
            continue
        lat, lon, age = _number(a.get("lat")), _number(a.get("lon")), _number(a.get("seen_pos")) or 0.0
        height = _number(a.get("alt_baro")) if a.get("alt_baro") is not None else _number(a.get("alt_geom"))
        # On the ground ("ground"), a car at the airport (category C), or not heard for a while.
        if not a.get("hex") or lat is None or lon is None or height is None or height < 100 or age > 90 or str(a.get("category", "")).startswith("C"):
            continue
        x, y = flat(lat, lon, home)
        if math.hypot(x, y) > KEEP_KM:
            continue
        flags = a.get("dbFlags") if isinstance(a.get("dbFlags"), int) else 0
        speed, climb = _number(a.get("gs")), _number(a.get("baro_rate"))
        out.append({
            "id": str(a["hex"]),
            "flight": str(a.get("flight") or "").strip() or None,
            "type": str(a.get("t") or "").strip() or None,
            "model": str(a.get("desc") or "").strip() or None,
            "lat": lat, "lon": lon, "age": round(age, 1),
            "height": round(height * FT, 2),
            "speed": round(speed * KM_PER_NM) if speed is not None else None,
            "track": _number(a.get("track")),
            # Metres a second, up or down.
            "climb": round(climb * 0.00508, 1) if climb is not None else None,
            # What it is, as it says itself: A1 and A2 small, A3 to A5 large, A7 a helicopter. Some 777s say A3.
            "kind": "heavy" if str(a.get("t") or "").startswith(WIDE)
            else {"A1": "small", "A2": "small", "A5": "heavy", "A7": "helicopter"}.get(str(a.get("category"))),
            "military": bool(flags & 1),
            # The owner asked not to be shown (LADD), or flies under a private address (PIA): a plane, with no name.
            "private": bool(flags & 12),
        })
    return sorted(out, key=lambda p: math.hypot(*flat(p["lat"], p["lon"], home)))


def read_routes(data: Any) -> dict[str, dict[str, Any] | None]:
    """Each flight's stops, from the service's answer; None for a flight it does not know."""
    out: dict[str, dict[str, Any] | None] = {}
    for r in data if isinstance(data, list) else []:
        if not isinstance(r, dict) or not r.get("callsign"):
            continue
        stops = []
        for s in r.get("_airports") or []:
            lat, lon = (_number(s.get("lat")), _number(s.get("lon"))) if isinstance(s, dict) else (None, None)
            if lat is None or lon is None:
                stops = []
                break
            stops.append({"city": str(s.get("location") or s.get("name") or "").strip(), "code": s.get("iata") or s.get("icao"),
                          "country": s.get("countryiso2"), "lat": lat, "lon": lon})
        out[str(r["callsign"])] = {"stops": stops} if len(stops) >= 2 and all(s["city"] for s in stops) else None
    return out


def _bearing(a: tuple[float, float], b: tuple[float, float]) -> tuple[float, float]:
    """The way from a to b: (degrees from north, km), along the great circle."""
    la, lb, d = math.radians(a[0]), math.radians(b[0]), math.radians(b[1] - a[1])
    way = math.degrees(math.atan2(math.sin(d) * math.cos(lb), math.cos(la) * math.sin(lb) - math.sin(la) * math.cos(lb) * math.cos(d))) % 360
    h = math.sin((lb - la) / 2) ** 2 + math.cos(la) * math.cos(lb) * math.sin(d / 2) ** 2
    return way, 12742 * math.asin(math.sqrt(min(1.0, h)))


def leg(plane: dict[str, Any], stops: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The part of the route this plane flies now, or None when the route does not fit where it is and where it heads.

    The route lists are made by hand, and a flight number is used for more than one leg, so a wrong one is common. A route
    fits when the plane is not far off the line, and heads to its end; close to either airport it may turn any way."""
    here = (plane["lat"], plane["lon"])
    best: tuple[float, dict[str, Any]] | None = None
    for a, b in zip(stops, stops[1:]):
        start, end = (a["lat"], a["lon"]), (b["lat"], b["lon"])
        whole, done, left = _bearing(start, end)[1], _bearing(start, here)[1], _bearing(here, end)[1]
        if whole < 20:
            continue
        # How much longer the way is through this place than straight on.
        detour = done + left - whole
        if detour > max(80.0, whole * 0.12):
            continue
        off = 0.0
        if plane["track"] is not None and done > 80 and left > 80:
            off = abs((plane["track"] - _bearing(here, end)[0] + 180) % 360 - 180)
            if off > 60:
                continue
        # Climbing away from its end, or coming down far from it: that is another flight.
        climb, height = plane["climb"] or 0, plane["height"]
        if height < 4 and ((climb < -3 and left > 250 and done < 80) or (climb > 3 and done > 250 and left < 80)):
            continue
        # Low means close to an airport of its own: low and far from both is another flight.
        if height < 3 and done > 150 and left > 150:
            continue
        score = detour + off
        if best is None or score < best[0]:
            best = (score, {"from": a, "to": b, "km": round(whole), "left": round(left)})
    return best[1] if best else None


class Planes:
    """The planes over one home, asked for while someone looks."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self.planes: list[dict[str, Any]] = []
        self.routes: dict[str, tuple[float, dict[str, Any] | None]] = {}
        self.airlines: dict[str, str] | None = None
        # When the planes were heard, and when the service may be asked again (time.monotonic).
        self._at: float | None = None
        self._tried: float | None = None
        self._blocked_until: float | None = None
        self._day = 0
        self._used = 0
        self._lock = asyncio.Lock()

    def _home(self) -> tuple[float, float]:
        return float(self.hass.config.latitude), float(self.hass.config.longitude)

    def _left(self) -> int:
        """Requests left today. The service counts days from midnight UTC."""
        day = int(time.time() // DAY)
        if day != self._day:
            self._day, self._used = day, 0
        return BUDGET - self._used

    def _pause(self, want: str) -> float:
        """Seconds to leave between two looks now."""
        left = self._left()
        if left <= 0:
            return DAY - time.time() % DAY
        if self._used > BUDGET * (time.time() % DAY) / DAY + AHEAD:
            return SAVING
        if want == "view":
            return OPEN
        return NEAR if any(comes_over(p, self._home()) for p in self.planes) else QUIET

    async def async_sky(self, want: str) -> dict[str, Any]:
        async with self._lock:
            now = time.monotonic()
            blocked = self._blocked_until is not None and now < self._blocked_until
            if not blocked and self._left() > 0 and (self._tried is None or now - self._tried >= self._pause(want) - 1):
                self._tried = now
                try:
                    await self._look()
                except Exception as err:  # noqa: BLE001
                    _LOGGER.debug("Planes: no answer: %r", err)
                now = time.monotonic()
            # The page shows every plane's way; a tile's first look may have asked only for the ones that come over.
            if want == "view" and self._at is not None and now - self._at < STALE:
                await self._ask_routes(self.planes)
            since = now - self._at if self._at is not None else STALE
            home = self._home()
            wait = self._pause(want) - (now - (self._tried if self._tried is not None else now))
            if self._blocked_until is not None and now < self._blocked_until:
                wait = max(wait, self._blocked_until - now)
            return {
                "home": {"lat": home[0], "lon": home[1]},
                "planes": [self._full(p, since) for p in self.planes] if since < STALE else [],
                "next": round(max(15.0, min(1800.0, wait)), 1),
                "credit": CREDIT,
            }

    async def _look(self) -> None:
        home = self._home()
        # Never the home's own place: a tenth of a degree is up to about 8 km away, and the circle is large enough for it.
        data = await self._get(f"/v2/point/{round(home[0], 1)}/{round(home[1], 1)}/{RADIUS_NM}")
        if data is None:
            return
        self.planes = read_planes(data, home)
        self._at = time.monotonic()
        await self._ask_routes([p for p in self.planes if comes_over(p, home)])

    async def _ask_routes(self, planes: list[dict[str, Any]]) -> None:
        """The ways of these flights that are not known yet, all in one request."""
        now = time.monotonic()
        self.routes = {k: v for k, v in self.routes.items() if now < v[0]}
        ask = {p["flight"]: p for p in planes if self._named(p) and p["flight"] not in self.routes}
        blocked = self._blocked_until is not None and now < self._blocked_until
        if not ask or blocked or self._left() <= 0:
            return
        some = dict(list(ask.items())[:100])
        body = {"planes": [{"callsign": c, "lat": round(p["lat"], 2), "lng": round(p["lon"], 2)} for c, p in some.items()]}
        try:
            found = read_routes(await self._get("/api/0/routeset", body))
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Planes: no routes: %r", err)
            # Not again at every look.
            for c in some:
                self.routes[c] = (now + 300, None)
            return
        for c in some:
            route = found.get(c)
            self.routes[c] = (now + (ROUTE_FOR if route else UNKNOWN_FOR), route)

    async def _get(self, path: str, body: dict[str, Any] | None = None) -> Any:
        session = async_get_clientsession(self.hass)
        self._left()
        self._used += 1
        ask = session.post(API + path, json=body, headers=HEADERS, timeout=WAIT) if body else session.get(API + path, headers=HEADERS, timeout=WAIT)
        async with ask as r:
            if r.status == 429:
                try:
                    pause = float(r.headers.get("Retry-After") or r.headers.get("x-ratelimit-reset") or "")
                except ValueError:
                    pause = 3600.0
                self._blocked_until = time.monotonic() + max(60.0, min(DAY, pause))
                return None
            r.raise_for_status()
            # Home Assistant may have started again today, or something else at home asks too: the service's count is the true one.
            left = r.headers.get("x-ratelimit-remaining", "")
            if left.isdigit():
                self._used = max(self._used, ALLOWED - int(left))
            return await r.json(content_type=None)

    @staticmethod
    def _named(p: dict[str, Any]) -> bool:
        """An airline's flight ("ACA123"), not a private plane's registration ("CGABC")."""
        f = p["flight"] or ""
        return not p["private"] and not p["military"] and len(f) > 3 and f[:3].isalpha() and f[3].isdigit()

    def _full(self, p: dict[str, Any], since: float) -> dict[str, Any]:
        out = {**p, "age": round(p["age"] + since, 1)}
        named = self._named(p)
        if not named:
            # A small plane's name is its registration, which leads to a person: it stays here.
            out["flight"] = None
        else:
            out["airline"] = (self.airlines or {}).get(p["flight"][:3])
            known = self.routes.get(p["flight"])
            if known and known[1] and (way := leg(p, known[1]["stops"])):
                out["way"] = way
        return out

    async def async_names(self) -> None:
        if self.airlines is None:
            try:
                self.airlines = await self.hass.async_add_executor_job(lambda: json.loads(AIRLINES_FILE.read_text(encoding="utf-8")))
            except (OSError, ValueError) as err:
                _LOGGER.debug("Planes: no airline names: %r", err)
                self.airlines = {}


@websocket_api.websocket_command({vol.Required("type"): "hadash/planes", vol.Optional("want", default="tile"): vol.In(["tile", "view"])})
@websocket_api.async_response
async def ws_planes(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """The planes near home, each with its age, and when it is worth asking again."""
    planes: Planes = hass.data[PLANES]
    await planes.async_names()
    connection.send_result(msg["id"], await planes.async_sky(msg["want"]))


@websocket_api.websocket_command({vol.Required("type"): "hadash/planes/map"})
@websocket_api.async_response
async def ws_planes_map(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """The shores, lakes and borders around home, as our radar draws them; null where that map does not reach (radar.py)."""
    paths = await hass.data[RADAR]._map_for(area(float(hass.config.latitude), float(hass.config.longitude)))  # noqa: SLF001
    connection.send_result(msg["id"], paths if paths and any(paths.values()) else None)


def async_register(hass: HomeAssistant) -> None:
    hass.data[PLANES] = Planes(hass)
    websocket_api.async_register_command(hass, ws_planes_map)
    websocket_api.async_register_command(hass, ws_planes)
