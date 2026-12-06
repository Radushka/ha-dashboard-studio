"""Move to…: what plays on one player goes on on another, when the person asks (the now-playing player's button).

No new way of moving things: Room to room (follow.py) moves what plays when a person changes rooms; Move to… is the
same moves, asked for by the person on one player, with the target picked by name instead of by room:
1. Spotify: Spotify Connect goes on on another of its speakers (spotify.play_on, as Room to room's move_to).
2. Speakers that Home Assistant can group (Sonos and others with group_members): follow.join_then_leave, the same
   join and leave as Room to room's music.
3. A YouTube video on a Fire TV (Dashboard Studio's own Fire TV player knows only the title and the channel): the
   video is found on YouTube by its title and goes to a screen with Follow.deliver, the same command Room to room
   sends (the screen's tablet or TV plays it in the watch view; a Fire TV set up with Add a Fire TV is woken, as the
   person asked). Then the first TV pauses. It goes on at the same second: Dashboard Studio's Fire TV player reads
   where the video is from Android's media session (tvremote.where).
4. The same video to an Apple TV (new, Radu 29 Nov 2026): the Apple TV is woken when it sleeps (in the Living Room
   that starts the projector and lowers the screen, as the TV button does), then YouTube opens the video there.
Only what the person picks: nothing is woken by itself, and the doorbell never wakes an Apple TV (door_tv.py).

Also here, for the media cards: "hadash/media/picture" finds the picture of a YouTube video that Home Assistant has
no picture for (a browser cannot ask YouTube itself).
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from typing import Any
from urllib.parse import urlencode

import voluptuous as vol

from homeassistant.components import websocket_api
from homeassistant.core import HomeAssistant, State
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.aiohttp_client import async_get_clientsession

_LOGGER = logging.getLogger(__name__)

# YouTube answers a program's own user agent with a page without results: ask as a web browser does.
BROWSER = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Safari/605.1.15"
VIDEO_ID = re.compile(r'"videoId":"([A-Za-z0-9_-]{11})"')
LENGTH = re.compile(r'"lengthText":\{.{0,300}?"simpleText":"(\d+(?::\d\d){1,2})"', re.S)
_found: dict[str, dict[str, Any] | None] = {}


def first_video(page: str) -> str | None:
    """The first video id on a YouTube search page."""
    m = VIDEO_ID.search(page)
    return m.group(1) if m else None


SERIES_WORDS = {"official", "video", "full", "episode", "live", "stand", "up", "standup", "comedy", "special", "the", "and", "of", "in"}


def _words(text: str) -> set[str]:
    return {w for w in re.findall(r"\w+", text.lower()) if len(w) > 1}


def search_query(title: str, channel: str | None) -> str:
    """Words only: YouTube finds nothing for a title full of quotes and symbols ("⚡️RASHKIN: … Iran "HITS" …")."""
    return " ".join(re.findall(r"\w+", f"{title} {channel or ''}"))


def video_cards(page: str) -> list[dict[str, Any]]:
    """The videos of a YouTube search page: [{id, title, channel, duration (s) or None, live}]."""
    out: list[dict[str, Any]] = []
    starts = [m.start() for m in re.finditer(r'"videoRenderer":\{"videoId"', page)]
    for i, start in enumerate(starts[:12]):
        card = page[start : starts[i + 1] if i + 1 < len(starts) else start + 40000]
        vid = first_video(card)
        if not vid:
            continue
        title = re.search(r'"title":\{"runs":\[\{"text":"((?:[^"\\]|\\.)*)"', card)
        owner = re.search(r'"ownerText":\{"runs":\[\{"text":"((?:[^"\\]|\\.)*)"', card)
        m = LENGTH.search(card)
        seconds = None
        if m:
            seconds = 0
            for part in m.group(1).split(":"):
                seconds = seconds * 60 + int(part)
        out.append({
            "id": vid,
            "title": title.group(1) if title else "",
            "channel": owner.group(1) if owner else "",
            "duration": seconds,
            "live": m is None and ("BADGE_STYLE_TYPE_LIVE_NOW" in card or '"LIVE"' in card),
        })
    return out


def best_card(cards: list[dict[str, Any]], title: str, channel: str | None) -> dict[str, Any] | None:
    """The card that is this video: most of the title's words, the same channel helps. None when no card is
    close enough: a wrong picture is worse than none (the app's mark shows then)."""
    ch = _words(channel or "")
    # The words that tell this video apart: not the channel's name, not the words of a series' common tail
    # ("| Max Amini | Stand-up Comedy" matched another video of the same series, 6 Dec 2026).
    want = _words(title) - ch - SERIES_WORDS
    if not want:
        want = _words(title)
    best, best_score = None, 0.0
    for c in cards:
        overlap = len(want & _words(c["title"])) / max(1, len(want))
        same_channel = bool(ch) and bool(ch & _words(c["channel"]))
        score = overlap + (0.3 if same_channel else 0)
        if (overlap >= 0.6 or (overlap >= 0.35 and same_channel)) and score > best_score:
            best, best_score = c, score
    return best


def first_video_info(page: str, title: str = "", channel: str | None = None) -> dict[str, Any] | None:
    """{id, duration, live} of the video on a search page that matches this title (and channel)."""
    cards = video_cards(page)
    card = best_card(cards, title, channel) if title else (cards[0] if cards else None)
    return {"id": card["id"], "duration": card["duration"], "live": card["live"]} if card else None


def picture_of(video_id: str) -> str:
    return f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg"


async def find_video(hass: HomeAssistant, title: str, channel: str | None = None) -> str | None:
    """The id of the YouTube video with this title (and channel), the best match of a search; kept once found."""
    info = await video_info(hass, title, channel)
    return info["id"] if info else None


async def video_info(hass: HomeAssistant, title: str, channel: str | None = None) -> dict[str, Any] | None:
    """{id, duration, live} of the YouTube video with this title (and channel), from one search; kept once found."""
    key = f"{title}|{channel or ''}"
    if key in _found:
        return _found[key]
    query = urlencode({"search_query": search_query(title, channel)})
    try:
        async with asyncio.timeout(10):
            resp = await async_get_clientsession(hass).get(f"https://www.youtube.com/results?{query}", headers={"User-Agent": BROWSER})
            page = await resp.text()
    except Exception as err:  # noqa: BLE001 (no network, YouTube slow: no picture, nothing more)
        _LOGGER.debug("No YouTube answer for %s: %s", title, err)
        return None
    _found[key] = first_video_info(page, title, channel)
    return _found[key]


def is_youtube(state: State) -> bool:
    return "youtube" in str(state.attributes.get("app_name") or state.attributes.get("app_id") or "").lower() and bool(
        state.attributes.get("media_title")
    )


def _platform(hass: HomeAssistant, entity_id: str) -> str:
    entry = er.async_get(hass).async_get(entity_id)
    return entry.platform if entry else ""


def targets(hass: HomeAssistant, entity_id: str) -> list[dict[str, str]]:
    """Where what plays on this player can go: [{id, name, how}], only places that can really take it."""
    from .spotify import is_spotify  # noqa: PLC0415

    state = hass.states.get(entity_id)
    if state is None or state.state not in ("playing", "paused"):
        return []
    if is_spotify(hass, entity_id):
        now = state.attributes.get("source")
        return [{"id": f"spotify:{s}", "name": s, "how": "spotify"} for s in state.attributes.get("source_list") or [] if s and s != now]
    if "group_members" in state.attributes:
        platform = _platform(hass, entity_id)
        out = []
        for other in hass.states.async_all("media_player"):
            if other.entity_id == entity_id or "group_members" not in other.attributes or other.state == "unavailable":
                continue
            if _platform(hass, other.entity_id) == platform:
                out.append({"id": other.entity_id, "name": str(other.attributes.get("friendly_name") or other.entity_id), "how": "group"})
        return out
    if is_youtube(state):
        return _video_places(hass, state)
    return []


def _video_places(hass: HomeAssistant, state: State) -> list[dict[str, str]]:
    """Where a video can go, each named by its room and what it is ("Living Room · Apple TV", "Kitchen · Tablet"),
    so a room's wall screen and its Apple TV never read the same. Only places that can be reached now."""
    from .const import TVS  # noqa: PLC0415
    from .send import SEND  # noqa: PLC0415
    from .studio_tv import KEY as STUDIO_TVS  # noqa: PLC0415

    sender = hass.data.get(SEND)
    studio = hass.data.get(STUDIO_TVS)
    walls = [t for t in (studio.listing() if studio else []) if t.get("kind") == "wall"]
    firetv_screens = {tv.get("screen") for tv in (getattr(hass.data.get(TVS), "tvs", {}) or {}).values()}
    own_host = state.attributes.get("firetv_host")
    own_screen = ((getattr(hass.data.get(TVS), "tvs", {}) or {}).get(own_host) or {}).get("screen") if own_host else None
    out: list[dict[str, str]] = []
    for s in sender.screens() if sender else []:
        if not (s.get("on") or s.get("tv")) or s["id"] == own_screen:
            continue
        models = [str(w.get("model") or "") for w in walls if w.get("screen") == s["id"]]
        kind = "Fire TV" if s["id"] in firetv_screens else device_kind(models[0] if models else "")
        out.append({"id": f"screen:{s['id']}", "name": s["name"], "how": "screen", "kind": kind})
    for atv in hass.states.async_all("media_player"):
        if _platform(hass, atv.entity_id) != "apple_tv" or atv.entity_id == state.entity_id:
            continue
        if atv.state == "unavailable":
            continue  # Home Assistant's link to it is lost: it cannot be reached now.
        out.append({"id": f"appletv:{atv.entity_id}", "name": _room_name(hass, atv), "how": "appletv", "kind": "Apple TV"})
    # Apple TVs with Studio TV but no Home Assistant Apple TV link (the Bedroom one): Studio TV opens the video itself.
    for tv in studio.listing() if studio else []:
        if tv.get("kind") == "appletv" and studio.connected(tv["id"]):
            room = tv.get("room") or tv.get("name") or "Apple TV"
            if not any(o["how"] == "appletv" and _plain(o["name"]) == _plain(room) for o in out):
                out.append({"id": f"studiotv:{tv['id']}", "name": room, "how": "studiotv", "kind": "Apple TV"})
    return out


def apple_tv_at(hass: HomeAssistant, address: str) -> str | None:
    """The Apple TV player of the Home Assistant Apple TV entry at this IP address. Studio TV tells its own address,
    since tvOS gives apps only "Apple TV" as the name (two Apple TVs on at once could not tell which is here)."""
    for entry in hass.config_entries.async_entries("apple_tv"):
        if str(entry.data.get("address") or "") != address:
            continue
        for e in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id):
            if e.domain == "media_player":
                return e.entity_id
    return None


def device_kind(model: str) -> str:
    """What a wall device is, short, as the screens list and Move to… name it: "Fire TV", "Fire tablet", "iPad",
    "Tablet" (another Android), "Browser" (nothing known). The same rule as the Studio's (lib/deviceKind.ts)."""
    m = model.lower()
    if not m:
        return "Browser"
    if "fire tv" in m or m.startswith("aft"):
        return "Fire TV"
    if m.startswith(("fire", "kf")):
        return "Fire tablet"
    if "ipad" in m:
        return "iPad"
    return "Tablet"


def _room_name(hass: HomeAssistant, s: State) -> str:
    """A player's room name (its area), else its own name."""
    from homeassistant.helpers import area_registry as ar  # noqa: PLC0415
    from .follow import FOLLOW  # noqa: PLC0415

    follow = hass.data.get(FOLLOW)
    area = follow.entity_area(s.entity_id) if follow else None
    if area and (a := ar.async_get(hass).async_get_area(area)):
        return a.name
    return str(s.attributes.get("friendly_name") or s.entity_id)


async def _wall_lets_go(hass: HomeAssistant, state: State, to_name: str) -> bool:
    """The video played in our wall app on a Fire TV: its page lets go the way Room to room's does ("Now in …",
    with Bring back), since a remote key does not reach YouTube's player inside the page. True when it did."""
    from .const import TVS  # noqa: PLC0415
    from .follow import FOLLOW  # noqa: PLC0415

    host = state.attributes.get("firetv_host")
    follow = hass.data.get(FOLLOW)
    if not host or follow is None or not state.attributes.get("media_content_id"):
        return False
    screen = (hass.data[TVS].tvs.get(host) or {}).get("screen")
    walls = follow._walls(screen) if screen is not None else []
    for wall in walls:
        wall.send({"action": "follow_gone", "to": to_name, "kind": "video"})
    return bool(walls)


def _plain(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", text.lower())


def here_target(hass: HomeAssistant, entity_id: str, screen: str | None = None, tv_name: str | None = None) -> dict[str, str] | None:
    """Move here: the one place among this player's targets that is "here", the way Room to room picks it ("Continue
    here", "bring it here"): on Studio TV this Apple TV (named tv_name), or a speaker in its room for music; on a
    wall, a speaker or TV in the wall's room (Follow.speaker_for), else the wall itself for a video. None when the
    player is here already, or here cannot take it."""
    from .follow import FOLLOW  # noqa: PLC0415
    from .spotify import is_spotify, sources_by_area  # noqa: PLC0415

    state = hass.states.get(entity_id)
    follow = hass.data.get(FOLLOW)
    found = targets(hass, entity_id)
    if state is None or follow is None or not found:
        return None
    ids = {t["id"]: t for t in found}
    area: str | None = None
    if tv_name:
        want = _plain(tv_name)
        atv = apple_tv_at(hass, tv_name[3:]) if tv_name.startswith("ip:") else next(
            (s.entity_id for s in hass.states.async_all("media_player") if _platform(hass, s.entity_id) == "apple_tv"
             and want and _plain(str(s.attributes.get("friendly_name") or "")) == want), None)
        if atv == entity_id:
            return None
        if atv and (t := ids.get(f"appletv:{atv}")):
            return t
        area = follow.entity_area(atv) if atv else None
    elif screen is not None:
        area = follow.area_of(screen)
    if area and follow.entity_area(entity_id) == area and not tv_name:
        return None  # it plays in this room already
    if area:
        if is_spotify(hass, entity_id) and (source := sources_by_area(hass, state).get(area)):
            if t := ids.get(f"spotify:{source}"):
                return t
        if (speaker := follow.speaker_for(area, state)) and (t := ids.get(speaker)):
            return t
    if screen is not None:
        return ids.get(f"screen:{screen}")
    return None


async def move(hass: HomeAssistant, entity_id: str, target: str) -> dict[str, Any]:
    state = hass.states.get(entity_id)
    chosen = next((t for t in targets(hass, entity_id) if t["id"] == target), None)
    if state is None or chosen is None:
        return {"ok": False}
    if target.startswith("spotify:"):
        from .spotify import play_on  # noqa: PLC0415

        await play_on(hass, state, target[8:])
        return {"ok": True}
    if target.startswith(("screen:", "appletv:", "studiotv:")):
        title = str(state.attributes.get("media_title"))
        channel = state.attributes.get("media_artist")
        # A video the player names itself (our wall app's watch view) needs no search.
        known = state.attributes.get("media_content_id")
        vid = known if isinstance(known, str) and re.fullmatch(r"[\w-]{11}", known) else await find_video(hass, title, channel)
        if not vid:
            return {"ok": False}
        if target.startswith("screen:"):
            from .follow import FOLLOW  # noqa: PLC0415

            came = str(state.attributes.get("friendly_name") or entity_id)
            command = {"action": "video", "id": vid, "title": title, "author": channel or "", "start": live_second(state), "came": came}
            said = await hass.data[FOLLOW].deliver(target[7:], command, wake=True, came=came, to_name=chosen["name"])
        elif target.startswith("studiotv:"):
            from .studio_tv import KEY as STUDIO_TVS  # noqa: PLC0415

            # Studio TV opens it in YouTube itself (no Home Assistant link to that Apple TV), at the same second.
            ok = hass.data[STUDIO_TVS].tell(target[9:], {"open": youtube_link(vid, live_second(state)), "start": live_second(state)})
            said = {"ok": ok}
        else:
            said = await open_on_apple_tv(hass, target[8:], vid, live_second(state))
        if said.get("ok"):
            if not await _wall_lets_go(hass, state, chosen["name"]):
                await hass.services.async_call("media_player", "media_pause", {"entity_id": entity_id}, blocking=False)
        return said
    from .follow import join_then_leave  # noqa: PLC0415

    await join_then_leave(hass, state, target, leave=True)
    return {"ok": True}


# How the Apple TV's YouTube app takes a video (tried on Radu's Living Room Apple TV, 29 Nov 2026).
def youtube_link(video_id: str, start: int = 0) -> str:
    return f"youtube://watch/{video_id}" + (f"?t={start}" if start > 0 else "")


def live_second(state: State) -> int:
    """Where the video is now, in whole seconds, from the player's media_position (a Fire TV with Dashboard
    Studio's player reads it from Android's media session); 0 when the player does not tell."""
    pos = state.attributes.get("media_position")
    if not isinstance(pos, (int, float)):
        return 0
    at = state.attributes.get("media_position_updated_at")
    if state.state == "playing" and at is not None:
        from homeassistant.util import dt as dt_util  # noqa: PLC0415

        when = at if hasattr(at, "timestamp") else dt_util.parse_datetime(str(at))
        if when is not None:
            pos += max(0.0, dt_util.utcnow().timestamp() - when.timestamp())
    return max(0, int(pos))


async def open_on_apple_tv(hass: HomeAssistant, atv: str, video_id: str, start: int = 0) -> dict[str, Any]:
    """Wakes the Apple TV when it sleeps (the person picked it), then opens the video in YouTube there."""
    if (s := hass.states.get(atv)) is not None and s.state in ("off", "standby"):
        await hass.services.async_call("media_player", "turn_on", {"entity_id": atv}, blocking=True)
        for _ in range(20):
            await asyncio.sleep(0.5)
            if (s := hass.states.get(atv)) is not None and s.state not in ("off", "standby"):
                break
    link = youtube_link(video_id, start)
    await hass.services.async_call("media_player", "play_media", {"entity_id": atv, "media_content_type": "app", "media_content_id": link}, blocking=True)
    # YouTube starting cold on the Apple TV opens its home and drops the link (Radu's first try, 6 Dec 2026): when the
    # video does not play within a few seconds, the link is sent once more, to the app that is open now.
    if not await _plays_soon(hass, atv, 8.0):
        await hass.services.async_call("media_player", "play_media", {"entity_id": atv, "media_content_type": "app", "media_content_id": link}, blocking=True)
    if start > 0:
        await seek_when_playing(hass, atv, start)
    return {"ok": True}


async def _plays_soon(hass: HomeAssistant, atv: str, seconds: float) -> bool:
    for _ in range(int(seconds * 2)):
        await asyncio.sleep(0.5)
        s = hass.states.get(atv)
        if s is not None and s.state == "playing" and s.attributes.get("media_title"):
            return True
    return False


async def seek_when_playing(hass: HomeAssistant, atv: str, start: int) -> None:
    """The Apple TV's YouTube ignores a start time in the link (tried on Radu's Living Room Apple TV, 29 Nov 2026:
    t=, start= and both, in youtube:// links, all opened where the YouTube account left off, or at 0:00 without an
    account). So once the video plays, the Apple TV is asked to go to that second (media_seek, which it takes)."""
    began = time.monotonic()
    for _ in range(30):
        await asyncio.sleep(0.5)
        s = hass.states.get(atv)
        if s is not None and s.state == "playing" and s.attributes.get("media_title"):
            break
    else:
        return
    if not int((s.attributes.get("supported_features") or 0)) & 2:  # MediaPlayerEntityFeature.SEEK
        return
    await hass.services.async_call(
        "media_player", "media_seek", {"entity_id": atv, "seek_position": start + int(time.monotonic() - began)}, blocking=False
    )


@websocket_api.websocket_command({vol.Required("type"): "hadash/media/picture", vol.Required("title"): str, vol.Optional("channel"): str})
@websocket_api.async_response
async def ws_picture(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    info = await video_info(hass, msg["title"][:200], (msg.get("channel") or "")[:100] or None)
    connection.send_result(msg["id"], {
        "picture": picture_of(info["id"]) if info else None,
        "duration": info["duration"] if info else None,
        "live": bool(info and info["live"]),
    })


@websocket_api.websocket_command(
    {vol.Required("type"): "hadash/media/move_targets", vol.Required("entity_id"): str, vol.Optional("screen"): str, vol.Optional("tv"): str}
)
@websocket_api.async_response
async def ws_targets(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """The places this player's content can go, and "here" (for Move here) when the screen or TV is named."""
    here = here_target(hass, msg["entity_id"], msg.get("screen"), msg.get("tv")) if ("screen" in msg or "tv" in msg) else None
    connection.send_result(msg["id"], {"targets": targets(hass, msg["entity_id"]), "here": here})


@websocket_api.websocket_command(
    {vol.Required("type"): "hadash/media/move", vol.Required("entity_id"): str, vol.Required("target"): str}
)
@websocket_api.async_response
async def ws_move(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    connection.send_result(msg["id"], await move(hass, msg["entity_id"], msg["target"]))


def async_setup(hass: HomeAssistant) -> None:
    for cmd in (ws_picture, ws_targets, ws_move):
        websocket_api.async_register_command(hass, cmd)
