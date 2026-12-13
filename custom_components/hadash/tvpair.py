"""Studio TV pairing with a QR code: no token typing on an Apple TV.

1. The TV (not signed in) asks POST /api/hadash/tv/pair/start. Home Assistant answers with a short code that the
   TV shows as text and as a QR code, and a long secret only the TV knows (the poll key).
2. The QR opens /api/hadash/tv/pair?code=… on a phone. The page signs the phone in to Home Assistant the usual way
   (it already is when the Home Assistant app or browser was used before) and asks "Show your home on this TV?".
3. On yes, Home Assistant makes a long-lived token for the person who said yes, named "Studio TV …", that they can
   see and delete in their profile like any other.
4. The TV asks POST /api/hadash/tv/pair/poll with its poll key every two seconds and gets the token once.

What keeps it safe:
- The code ends 5 minutes after it was made, works once, and the token is handed out once, only for the poll key
  (the code alone, which anyone in the room can read off the screen, never gets the token).
- start and poll answer only on the home network (a private or loopback address, not through Home Assistant Link).
- start: at most START_MAX codes per address in WINDOW seconds, and at most PENDING_MAX waiting at once.
  poll: at most POLL_MAX asks for one code. Wrong codes on the phone: WRONG_MAX in WINDOW closes the door to that
  address for WINDOW seconds.
- Saying yes needs a Home Assistant sign-in (HTTP with a bearer token, or the studio's websocket).
"""

from __future__ import annotations

from collections import deque
from datetime import timedelta
from ipaddress import ip_address
import hmac
import logging
import secrets
import time
from pathlib import Path
from typing import Any

from aiohttp import web
import voluptuous as vol

from homeassistant.auth.models import TOKEN_TYPE_LONG_LIVED_ACCESS_TOKEN, User
from homeassistant.components import websocket_api
from homeassistant.components.http import HomeAssistantView
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.network import is_cloud_connection
from homeassistant.util import dt as dt_util
from homeassistant.util.network import is_local

_LOGGER = logging.getLogger(__name__)

PAIRS = "hadash_tv_pair"
PATH = "/api/hadash/tv/pair"
EVENT_PAIRED = "hadash_tv_paired"

TTL = 300
# Letters that cannot be mixed up when read off a TV across the room (no 0/O, 1/I/L).
ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
CODE_LEN = 8
WINDOW = 600
START_MAX = 10
PENDING_MAX = 20
POLL_MAX = 200
WRONG_MAX = 10
TOKEN_DAYS = 3650

PAGE = Path(__file__).parent / "tv_pair_page.html"

_HEADERS = {
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "X-Robots-Tag": "noindex, nofollow",
}
_PAGE_HEADERS = {
    **_HEADERS,
    "Content-Security-Policy": "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; connect-src 'self'; img-src 'self' data:; base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
}


def clean_code(text: Any) -> str:
    """What the person typed or the QR carried, as the code: upper case, no spaces or dashes."""
    return "".join(ch for ch in str(text or "").upper() if ch.isalnum())[:CODE_LEN]


def tv_name(text: Any, kind: str = "tv") -> str:
    """The TV's own name ("Living Room"), or the watch's ("Radu's Apple Watch"), kept short and plain."""
    name = " ".join(str(text or "").split())[:40]
    return "".join(ch for ch in name if ch.isprintable()) or ("Apple Watch" if kind == "watch" else "Apple TV")


# What pairs this way: Studio TV on an Apple TV, and Studio Watch on an Apple Watch (the same steps, its own words).
KINDS = {
    "tv": {"app": "Studio TV", "icon": "mdi:television"},
    "watch": {"app": "Studio Watch", "icon": "mdi:watch"},
}


class TvPairs:
    """The codes waiting for a yes. Kept in memory only: a restart ends them, the TV just asks again."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self.pairs: dict[str, dict[str, Any]] = {}
        self._starts: dict[str, deque[float]] = {}
        self._wrong: dict[str, deque[float]] = {}

    # ---- Counting ----

    @staticmethod
    def _count(book: dict[str, deque[float]], ip: str, limit: int, add: bool) -> bool:
        """True when ip already reached limit in WINDOW; with add, this time counts too."""
        q = book.get(ip)
        cut = time.monotonic() - WINDOW
        while q and q[0] < cut:
            q.popleft()
        if q is not None and len(q) >= limit:
            return True
        if add:
            if len(book) > 1000:
                book.clear()
            book.setdefault(ip, deque()).append(time.monotonic())
        return False

    def _sweep(self) -> None:
        now = time.monotonic()
        for code in [c for c, p in self.pairs.items() if p["ends"] <= now]:
            del self.pairs[code]

    # ---- The TV's side ----

    def start(self, ip: str, name: str, kind: str = "tv") -> dict[str, Any] | None:
        """A new code, or None when this address asked too often (or too many wait)."""
        self._sweep()
        if len(self.pairs) >= PENDING_MAX or self._count(self._starts, ip, START_MAX, True):
            return None
        code = "".join(secrets.choice(ALPHABET) for _ in range(CODE_LEN))
        while code in self.pairs:
            code = "".join(secrets.choice(ALPHABET) for _ in range(CODE_LEN))
        pair = {"code": code, "poll": secrets.token_urlsafe(32), "name": name, "ends": time.monotonic() + TTL, "polls": 0, "token": None, "by": None, "kind": kind if kind in KINDS else "tv"}
        self.pairs[code] = pair
        return pair

    def poll(self, key: str) -> tuple[str, dict[str, Any] | None]:
        """("waiting"|"done"|"ended"|"busy", pair). The token goes out once: the pair is let go with it."""
        self._sweep()
        for code, pair in self.pairs.items():
            if hmac.compare_digest(key.encode(), pair["poll"].encode()):
                pair["polls"] += 1
                if pair["token"]:
                    del self.pairs[code]
                    return "done", pair
                if pair["polls"] > POLL_MAX:
                    del self.pairs[code]
                    return "busy", None
                return "waiting", pair
        return "ended", None

    # ---- The phone's side ----

    def blocked(self, ip: str) -> bool:
        return self._count(self._wrong, ip, WRONG_MAX, False)

    def find(self, code: str, ip: str) -> dict[str, Any] | None:
        """The waiting pair for a code. A wrong or ended code counts against the address."""
        self._sweep()
        pair = self.pairs.get(clean_code(code))
        if pair is None or pair["token"]:
            self._count(self._wrong, ip, WRONG_MAX, True)
            return None
        return pair

    async def approve(self, code: str, user: User, ip: str) -> dict[str, Any] | None:
        """Makes the TV's token for the person who said yes. None when the code is wrong, ended or used."""
        pair = self.find(code, ip)
        if pair is None:
            return None
        # Long-lived tokens need a name of their own for each person.
        stamp = dt_util.now().strftime("%Y-%m-%d %H:%M:%S")
        kind = KINDS[pair["kind"]]
        refresh = await self.hass.auth.async_create_refresh_token(
            user,
            client_name=f"{kind['app']} {pair['name']} ({stamp})",
            client_icon=kind["icon"],
            token_type=TOKEN_TYPE_LONG_LIVED_ACCESS_TOKEN,
            access_token_expiration=timedelta(days=TOKEN_DAYS),
        )
        pair["token"] = self.hass.auth.async_create_access_token(refresh)
        pair["by"] = user.name
        # One use: the code cannot be said yes to again, even before the TV picks the token up.
        self.hass.bus.async_fire(EVENT_PAIRED, {"name": pair["name"], "user_id": user.id, "kind": pair["kind"]})
        _LOGGER.info("%s %s paired by %s", kind["app"], pair["name"], user.name)
        return pair


def qr_rows(text: str) -> list[str] | None:
    """The QR code of text as rows of "1" (dark) and "0" (light), without the quiet edge. None if it cannot be made.

    PyQRCode is the same library (and version) as Home Assistant's own HomeKit Bridge pairing code.
    """
    try:
        import pyqrcode  # noqa: PLC0415

        return ["".join("1" if dot else "0" for dot in row) for row in pyqrcode.create(text, error="M").code]
    except Exception as err:  # noqa: BLE001
        _LOGGER.debug("No QR code for the watch: %s", err)
        return None


def _ip(request: web.Request) -> str:
    return str(request.remote or "?")


def at_home(hass: HomeAssistant, request: web.Request) -> bool:
    """Only a TV on the home network may ask for a code or its token (never through Home Assistant Link)."""
    try:
        local = is_local(ip_address(request.remote or ""))
    except ValueError:
        return False
    return local and not is_cloud_connection(hass)


async def phone_origin(hass: HomeAssistant, request: web.Request, origin: str) -> str:
    """Where the phone opens a watch's QR code. The phone's camera often cannot open homeassistant.local, and it
    may be off the home Wi-Fi: the https address away from home works everywhere, else the house's number address."""
    from .websocket import secure_url  # noqa: PLC0415

    if away := secure_url(hass):
        return away.rstrip("/")
    host = (request.host or "").rsplit(":", 1)[0].strip("[]")
    try:
        ip_address(host)
        return origin
    except ValueError:
        pass
    try:
        from homeassistant.components.network import async_get_source_ip  # noqa: PLC0415

        ip = await async_get_source_ip(hass)
    except Exception:  # noqa: BLE001 - no network component: keep the address the watch used
        return origin
    port = request.url.port or getattr(getattr(hass, "http", None), "server_port", None) or 8123
    return f"{request.url.scheme}://{ip}:{port}" if ip else origin


def _json(data: dict[str, Any], status: int = 200) -> web.Response:
    return web.json_response(data, status=status, headers=_HEADERS)


class TvPairStartView(HomeAssistantView):
    """POST /api/hadash/tv/pair/start {name, kind}: {code, poll, url, expires_in}. kind "watch" for Studio Watch."""

    url = f"{PATH}/start"
    name = "hadash:tv:pair:start"
    requires_auth = False

    async def post(self, request: web.Request) -> web.Response:
        hass = request.app["hass"]
        if not at_home(hass, request):
            return _json({"error": "home only"}, 403)
        if (request.content_length or 0) > 1000:
            return _json({"error": "bad"}, 400)
        try:
            body = await request.json()
        except ValueError:
            body = {}
        pairs: TvPairs = hass.data[PAIRS]
        body = body if isinstance(body, dict) else {}
        kind = body.get("kind") if body.get("kind") in KINDS else "tv"
        pair = pairs.start(_ip(request), tv_name(body.get("name"), kind), kind)
        if pair is None:
            return _json({"error": "wait"}, 429)
        # The phone opens the address the TV used: it is on the same home network.
        origin = f"{request.url.scheme}://{request.host}"
        if kind == "watch":
            origin = await phone_origin(hass, request, origin)
        url = f"{origin}{PATH}?code={pair['code']}"
        made = {"code": pair["code"], "poll": pair["poll"], "url": url, "expires_in": TTL}
        if kind == "watch" and (qr := qr_rows(url)):
            # A watch cannot draw a QR code by itself (no Core Image there): it draws these rows of dark and light.
            made["qr"] = qr
        return _json(made)


class TvPairPollView(HomeAssistantView):
    """POST /api/hadash/tv/pair/poll {poll}: 202 while waiting, 200 {token, by, away} once, 410 when it ended.

    away is the https address away from home (Home Assistant Link or the house's own), for a watch that talks to
    the house from the street too; the TV stays at home and leaves it.
    """

    url = f"{PATH}/poll"
    name = "hadash:tv:pair:poll"
    requires_auth = False

    async def post(self, request: web.Request) -> web.Response:
        hass = request.app["hass"]
        if not at_home(hass, request):
            return _json({"error": "home only"}, 403)
        if (request.content_length or 0) > 1000:
            return _json({"error": "bad"}, 400)
        try:
            body = await request.json()
            key = str(body.get("poll") or "")
        except (ValueError, AttributeError):
            key = ""
        if not key:
            return _json({"error": "bad"}, 400)
        state, pair = hass.data[PAIRS].poll(key)
        if state == "done":
            from .websocket import secure_url  # noqa: PLC0415

            return _json({"token": pair["token"], "by": pair["by"], "away": secure_url(hass)})
        if state == "waiting":
            return _json({"waiting": True}, 202)
        if state == "busy":
            return _json({"error": "wait"}, 429)
        return _json({"error": "ended"}, 410)


class TvPairPageView(HomeAssistantView):
    """GET /api/hadash/tv/pair?code=…: the phone's page. It holds nothing of the house."""

    url = PATH
    name = "hadash:tv:pair"
    requires_auth = False

    async def get(self, request: web.Request) -> web.StreamResponse:
        hass = request.app["hass"]
        text = await hass.async_add_executor_job(PAGE.read_text)
        return web.Response(text=text, content_type="text/html", headers=_PAGE_HEADERS)


class TvPairApproveView(HomeAssistantView):
    """POST /api/hadash/tv/pair/approve {code}, signed in: the phone's yes. GET ?code= tells the TV's name first."""

    url = f"{PATH}/approve"
    name = "hadash:tv:pair:approve"
    requires_auth = True

    def _refused(self, request: web.Request) -> web.Response | None:
        if request.app["hass"].data[PAIRS].blocked(_ip(request)):
            return _json({"error": "wait"}, 429)
        return None

    async def get(self, request: web.Request) -> web.Response:
        if (refused := self._refused(request)) is not None:
            return refused
        pair = request.app["hass"].data[PAIRS].find(request.query.get("code", ""), _ip(request))
        if pair is None:
            return _json({"error": "ended"}, 410)
        return _json({"name": pair["name"], "kind": pair["kind"], "expires_in": max(0, round(pair["ends"] - time.monotonic()))})

    async def post(self, request: web.Request) -> web.Response:
        if (refused := self._refused(request)) is not None:
            return refused
        user: User = request["hass_user"]
        if user.system_generated or not user.is_active:
            return _json({"error": "not allowed"}, 403)
        try:
            body = await request.json()
            code = str(body.get("code") or "")
        except (ValueError, AttributeError):
            code = ""
        pair = await request.app["hass"].data[PAIRS].approve(code, user, _ip(request))
        if pair is None:
            return _json({"error": "ended"}, 410)
        return _json({"ok": True, "name": pair["name"], "kind": pair["kind"]})


@websocket_api.websocket_command({vol.Required("type"): "hadash/tv/pair/check", vol.Required("code"): str})
@callback
def ws_tv_pair_check(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """{name, expires_in} of a waiting code, for the studio's "Pair a TV" box."""
    pairs: TvPairs = hass.data[PAIRS]
    who = f"ws:{connection.user.id if connection.user else '?'}"
    if pairs.blocked(who):
        connection.send_error(msg["id"], "wait", "Too many wrong codes. Wait a few minutes.")
        return
    pair = pairs.find(msg["code"], who)
    if pair is None:
        connection.send_error(msg["id"], "ended", "That code is wrong or ended. The TV shows a new one.")
        return
    connection.send_result(msg["id"], {"name": pair["name"], "kind": pair["kind"], "expires_in": max(0, round(pair["ends"] - time.monotonic()))})


@websocket_api.websocket_command({vol.Required("type"): "hadash/tv/pair/approve", vol.Required("code"): str})
@websocket_api.async_response
async def ws_tv_pair_approve(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """The studio's yes for a code typed from the TV screen. The token belongs to the person signed in."""
    pairs: TvPairs = hass.data[PAIRS]
    user = connection.user
    who = f"ws:{user.id if user else '?'}"
    if user is None or user.system_generated:
        connection.send_error(msg["id"], "unauthorized", "Sign in as a person to pair a TV.")
        return
    if pairs.blocked(who):
        connection.send_error(msg["id"], "wait", "Too many wrong codes. Wait a few minutes.")
        return
    pair = await pairs.approve(msg["code"], user, who)
    if pair is None:
        connection.send_error(msg["id"], "ended", "That code is wrong or ended. The TV shows a new one.")
        return
    connection.send_result(msg["id"], {"name": pair["name"], "kind": pair["kind"]})


def async_setup(hass: HomeAssistant) -> None:
    hass.data[PAIRS] = TvPairs(hass)
    hass.http.register_view(TvPairStartView())
    hass.http.register_view(TvPairPollView())
    hass.http.register_view(TvPairPageView())
    hass.http.register_view(TvPairApproveView())
    websocket_api.async_register_command(hass, ws_tv_pair_check)
    websocket_api.async_register_command(hass, ws_tv_pair_approve)
