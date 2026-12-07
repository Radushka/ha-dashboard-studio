"""Our own weather radar, for homes with no radar camera in Home Assistant (Canada and the US for now).

Canada and the northern US: Environment and Climate Change Canada's MSC GeoMet (WMS, a picture every 6 minutes).
The rest of the contiguous US: NOAA/NWS's opengeo base reflectivity (WMS, about every 2 minutes). Both are free for
any use and need no key. The home's place in Home Assistant picks the source; elsewhere there is no radar and the
weather page has no radar section, as before.

Home Assistant fetches the pictures, never the screens: one small map around the home, about a dozen frames over the
last two hours, each frame fetched once and kept in memory. It fetches only while a screen asks for the radar (the
weather page is open): no screen, no traffic. The screens get the frames' real times and signed addresses.
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict
import json
from pathlib import Path
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import logging
import math
import random
import re
import time
from typing import Any
import xml.etree.ElementTree as ET

from aiohttp import ClientTimeout, web
import voluptuous as vol

from homeassistant.components import websocket_api
from homeassistant.components.http import KEY_AUTHENTICATED, HomeAssistantView
from homeassistant.components.http.auth import async_sign_path
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .const import VERSION

_LOGGER = logging.getLogger(__name__)

RADAR = "hadash_radar"
FRAME_URL = "/api/hadash/radar/frame"
SIGN_FOR = timedelta(minutes=15)
HEADERS = {"User-Agent": f"DashboardStudio/{VERSION} (Home Assistant; +https://lukaps.com/dashboardstudio/)"}
# How many frames, and at least how far apart: about the last two hours.
FRAMES = 12
STEP = timedelta(minutes=10)
# A new look at the source's times at most this often (plus a few random seconds, so homes do not all ask at once).
CHECK_EVERY = 300
# The map: this many degrees of latitude up and down from home (about 180 km), at this size.
HALF_LAT = 1.6
WIDTH, HEIGHT = 720, 540
WAIT = ClientTimeout(total=20)
# The map under the rain: coastlines, lakes and borders from Natural Earth (public domain), made by
# tools/radar-basemap.py for Canada and the contiguous US.
MAP_FILE = Path(__file__).parent / "radar_map.json"
MAP_CREDIT = "Map: Natural Earth"


@dataclass(frozen=True)
class Source:
    key: str
    url: str
    layer: str
    style: str
    credit: str


ECCC = Source("eccc", "https://geo.weather.gc.ca/geomet", "RADAR_1KM_RRAI", "", "Data Source: Environment and Climate Change Canada")
NOAA = Source(
    "noaa", "https://opengeo.ncep.noaa.gov/geoserver/conus/conus_bref_qcd/ows", "conus_bref_qcd", "radar_reflectivity", "Data: NOAA/NWS"
)
# Snow instead of rain in the cold months, where Canada's radar tells them apart.
ECCC_SNOW = Source("eccc", ECCC.url, "RADAR_1KM_RSNO", "", ECCC.credit)


# The US–Canada border east of the 49th parallel, roughly (longitude, latitude), west to east: the Great Lakes, the
# St. Lawrence and Maine. Near it either radar sees the home well, so roughly is enough.
BORDER = [
    (-95.15, 49.0), (-89.6, 48.0), (-88.4, 48.3), (-84.8, 46.9), (-84.1, 46.5), (-83.0, 45.4), (-82.45, 43.0),
    (-81.0, 42.2), (-79.4, 42.6), (-79.05, 43.3), (-76.4, 43.6), (-76.0, 44.2), (-74.7, 45.0), (-71.5, 45.0),
    (-71.0, 45.3), (-70.2, 45.9), (-69.2, 47.4), (-68.2, 47.35), (-67.8, 47.05), (-67.8, 45.6), (-67.0, 44.8), (-66.9, 44.8),
]


def _border(lon: float) -> float:
    """The border's latitude at this longitude: north of it is Canada."""
    if lon <= BORDER[0][0]:
        return 49.0
    for (x0, y0), (x1, y1) in zip(BORDER, BORDER[1:]):
        if x0 <= lon <= x1:
            return y0 + (y1 - y0) * (lon - x0) / (x1 - x0)
    return BORDER[-1][1]


def source_for(lat: float | None, lon: float | None, month: int = 7) -> Source | None:
    """The radar that covers this place: NOAA in the contiguous US, Canada's elsewhere in its reach, else none."""
    if lat is None or lon is None:
        return None
    # The contiguous US (Canada's own radars also reach into the northern states, but NOAA's are the closer ones).
    if 24.4 <= lat <= 49.0 and -125.0 <= lon <= -66.9 and lat < _border(lon):
        return NOAA
    # Canada's radars, and the edge of the US they see (Alaska is outside both).
    if 41.6 <= lat <= 70.0 and -141.0 <= lon <= -52.0:
        return ECCC_SNOW if month in (12, 1, 2, 3) else ECCC
    return None


def _when(text: str) -> datetime | None:
    try:
        return datetime.fromisoformat(text.strip().replace("Z", "+00:00")).astimezone(timezone.utc)
    except ValueError:
        return None


def _period(text: str) -> timedelta | None:
    m = re.fullmatch(r"PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?", text.strip())
    if not m or not any(m.groups()):
        return None
    h, mi, s = (int(x or 0) for x in m.groups())
    return timedelta(hours=h, minutes=mi, seconds=s)


def parse_times(dimension: str) -> list[datetime]:
    """The times a WMS layer has, from its time dimension: "start/end/PT6M" ranges or a list of times, or both."""
    out: list[datetime] = []
    for part in dimension.split(","):
        bits = part.strip().split("/")
        if len(bits) == 3:
            start, end, step = _when(bits[0]), _when(bits[1]), _period(bits[2])
            if start and end and step and end >= start:
                n = min(int((end - start) / step), 2000)
                out.extend(end - step * i for i in range(n, -1, -1))
        elif len(bits) == 1 and (t := _when(bits[0])):
            out.append(t)
    return sorted(set(out))


def pick(times: list[datetime], count: int = FRAMES, step: timedelta = STEP) -> list[datetime]:
    """The latest time and the ones before it, at least [step] apart, oldest first."""
    chosen: list[datetime] = []
    for t in reversed(times):
        if not chosen or chosen[-1] - t >= step:
            chosen.append(t)
        if len(chosen) == count:
            break
    return list(reversed(chosen))


def layer_dimension(xml: str, layer: str) -> str | None:
    """The time dimension of [layer] in a WMS GetCapabilities answer."""
    try:
        root = ET.fromstring(xml)
    except ET.ParseError:
        return None
    for el in root.iter():
        if not el.tag.endswith("Layer"):
            continue
        name = next((c.text for c in el if c.tag.endswith("Name")), None)
        if name != layer:
            continue
        for c in el:
            if (c.tag.endswith("Dimension") or c.tag.endswith("Extent")) and c.get("name") == "time" and c.text:
                return c.text
    return None


def area(lat: float, lon: float) -> tuple[float, float, float, float]:
    """The map around home (south, west, north, east): square on the ground, the picture's shape."""
    half_lon = HALF_LAT * (WIDTH / HEIGHT) / max(0.2, math.cos(math.radians(lat)))
    return (lat - HALF_LAT, lon - half_lon, lat + HALF_LAT, lon + half_lon)


def map_paths(data: dict[str, Any], box: tuple[float, float, float, float]) -> dict[str, str]:
    """The map in the frames' own pixels (SVG path data, 0 to WIDTH by 0 to HEIGHT), only what shows in [box]."""
    south, west, north, east = box
    sx, sy = WIDTH / (east - west), HEIGHT / (north - south)
    # A little room past the edges, so a line leaves the picture instead of stopping at its edge.
    mx, my = (east - west) * 0.05, (north - south) * 0.05

    def path(lines: list[list[list[float]]], closed: bool) -> str:
        out: list[str] = []
        for line in lines:
            xs, ys = [p[0] for p in line], [p[1] for p in line]
            if max(xs) < west - mx or min(xs) > east + mx or max(ys) < south - my or min(ys) > north + my:
                continue
            pts = [f"{(x - west) * sx:.1f} {(north - y) * sy:.1f}" for x, y in line]
            out.append("M" + "L".join(pts) + ("Z" if closed else ""))
        return "".join(out)

    def cut(ring: list[list[float]]) -> list[list[float]]:
        """A sea ring cut to the picture and its margin (Sutherland–Hodgman), so the paths stay short."""
        out = ring
        for axis, v, low in ((0, west - mx, True), (0, east + mx, False), (1, south - my, True), (1, north + my, False)):
            if not out:
                break
            src, out = out, []
            for i, cur in enumerate(src):
                prev = src[i - 1]
                inside_cur, inside_prev = (cur[axis] >= v) == low, (prev[axis] >= v) == low
                if inside_cur != inside_prev:
                    t = (v - prev[axis]) / (cur[axis] - prev[axis])
                    out.append([prev[0] + t * (cur[0] - prev[0]), prev[1] + t * (cur[1] - prev[1])])
                if inside_cur:
                    out.append(cur)
        return out

    ocean = [r for r in (cut(r) for r in data.get("ocean", [])) if len(r) >= 3]
    return {
        "ocean": path(ocean, True),
        "coast": path(data.get("coast", []), False),
        "lakes": path(data.get("lakes", []), True),
        "borders": path(data.get("borders", []), False),
    }


class Radar:
    """The frames of one home's radar, fetched while someone looks."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self.frames: OrderedDict[str, bytes] = OrderedDict()
        self.times: list[datetime] = []
        self.source: Source | None = None
        self._checked = 0.0
        self._lock = asyncio.Lock()
        self._jitter = random.uniform(0, 60)
        self._map: dict[str, Any] | None = None
        self._paths: tuple[tuple[float, float, float, float], dict[str, str]] | None = None

    async def _map_for(self, box: tuple[float, float, float, float]) -> dict[str, str] | None:
        """The map's paths for this area, read from the file once and kept while the home stays where it is."""
        if self._paths and self._paths[0] == box:
            return self._paths[1]
        if self._map is None:
            try:
                self._map = await self.hass.async_add_executor_job(lambda: json.loads(MAP_FILE.read_text()))
            except (OSError, ValueError) as err:
                _LOGGER.debug("Radar: no map: %r", err)
                self._map = {}
        if not self._map:
            return None
        paths = map_paths(self._map, box)
        self._paths = (box, paths)
        return paths

    def _place(self) -> tuple[float, float]:
        return float(self.hass.config.latitude), float(self.hass.config.longitude)

    async def async_frames(self) -> dict[str, Any] | None:
        """The frames to show now (each with its time and a signed address), or None where there is no radar."""
        lat, lon = self._place()
        source = source_for(lat, lon, datetime.now(timezone.utc).month)
        if source is None:
            return None
        async with self._lock:
            if source != self.source:
                self.source, self.times, self._checked = source, [], 0.0
                self.frames.clear()
            if time.monotonic() - self._checked > CHECK_EVERY + self._jitter or not self.times:
                self._checked = time.monotonic()
                try:
                    await self._refresh(source, lat, lon)
                except Exception as err:  # noqa: BLE001
                    _LOGGER.debug("Radar: %s did not answer: %r", source.key, err)
        shown = [t for t in self.times if t.isoformat() in self.frames]
        if not shown:
            return {"source": source.key, "credit": source.credit, "frames": []}
        south, west, north, east = area(lat, lon)
        paths = await self._map_for((south, west, north, east))
        return {
            "source": source.key,
            "credit": source.credit + (f" · {MAP_CREDIT}" if paths else ""),
            "map": paths,
            "home": {"lat": lat, "lon": lon},
            "area": {"south": south, "west": west, "north": north, "east": east},
            "size": {"width": WIDTH, "height": HEIGHT},
            "frames": [
                {"time": t.isoformat(), "url": async_sign_path(self.hass, f"{FRAME_URL}?t={t.strftime('%Y%m%dT%H%M%SZ')}", SIGN_FOR)}
                for t in shown
            ],
        }

    async def _refresh(self, source: Source, lat: float, lon: float) -> None:
        session = async_get_clientsession(self.hass)
        params = {"service": "WMS", "version": "1.3.0", "request": "GetCapabilities"}
        if source.key == "eccc":
            params["layer"] = source.layer
        async with session.get(source.url, params=params, headers=HEADERS, timeout=WAIT) as r:
            r.raise_for_status()
            xml = await r.text()
        dimension = layer_dimension(xml, source.layer)
        times = pick(parse_times(dimension or ""))
        if not times:
            return
        self.times = times
        south, west, north, east = area(lat, lon)
        for t in times:
            key = t.isoformat()
            if key in self.frames:
                continue
            query = {
                "service": "WMS", "version": "1.3.0", "request": "GetMap", "layers": source.layer, "styles": source.style,
                # WMS 1.3.0 with EPSG:4326 takes latitude first.
                "crs": "EPSG:4326", "bbox": f"{south},{west},{north},{east}", "width": str(WIDTH), "height": str(HEIGHT),
                "format": "image/png", "transparent": "true", "time": t.strftime("%Y-%m-%dT%H:%M:%SZ"),
            }
            async with session.get(source.url, params=query, headers=HEADERS, timeout=WAIT) as r:
                if r.status != 200 or not r.headers.get("Content-Type", "").startswith("image/"):
                    continue
                self.frames[key] = await r.read()
        # Only the frames still shown stay.
        for key in [k for k in self.frames if k not in {t.isoformat() for t in times}]:
            self.frames.pop(key)

    def frame(self, stamp: str) -> bytes | None:
        try:
            t = datetime.strptime(stamp, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
        except ValueError:
            return None
        return self.frames.get(t.isoformat())


class RadarFrameView(HomeAssistantView):
    """One radar frame (a transparent picture of the rain). The address comes signed from hadash/radar."""

    url = FRAME_URL
    name = "api:hadash:radar"
    # Checked in get(), like the photos: an old signature is refused quietly instead of counting as a failed login.
    requires_auth = False

    async def get(self, request: web.Request) -> web.Response:
        if not request[KEY_AUTHENTICATED]:
            return web.Response(status=403)
        radar: Radar = request.app["hass"].data[RADAR]
        data = radar.frame(request.query.get("t", ""))
        if data is None:
            return web.Response(status=404)
        return web.Response(body=data, content_type="image/png", headers={"Cache-Control": "private, max-age=86400"})


@websocket_api.websocket_command({vol.Required("type"): "hadash/radar"})
@websocket_api.async_response
async def ws_radar(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """The radar around home: its frames with their real times, or null where no free radar covers the home."""
    connection.send_result(msg["id"], await hass.data[RADAR].async_frames())


def async_register(hass: HomeAssistant) -> None:
    hass.data[RADAR] = Radar(hass)
    hass.http.register_view(RadarFrameView())
    websocket_api.async_register_command(hass, ws_radar)
