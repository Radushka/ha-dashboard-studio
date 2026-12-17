"""Spotify in the home (Radu, 2026-11-28): rooms, the library, and "play my dinner playlist".

Home Assistant's own Spotify integration gives one player for the Spotify account. Its source_list holds the
speakers Spotify can play on (Spotify Connect), by their own names ("Outdoors", "Kitchen Echo Flex"). Here they
become rooms:
1. A speaker with the same name as a Home Assistant player (the Bose "Outdoors") is in that player's room.
2. Else a speaker whose name starts with a room's name ("Kitchen Echo Flex") is in that room.

Used by voice (play_music, Pro) and by Room to room (follow.py, Pro): Spotify moves the music to the speaker of
the new room with one select_source, across brands. The free parts (Play in, the record shelf) are in the
renderer (lib/spotify.ts), with the same rules.
"""

from __future__ import annotations

from difflib import SequenceMatcher
import re
import time
import unicodedata
from typing import Any

import voluptuous as vol

from homeassistant.components import websocket_api
from homeassistant.core import HomeAssistant, State, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import area_registry as ar, device_registry as dr, entity_registry as er

from .const import PRO

ACTIVE = ("playing", "paused", "buffering")
LIBRARY_S = 600.0
# The parts of the library that voice can play, and the words people use for them.
KINDS = {
    "current_user_playlists": "playlist",
    "current_user_saved_albums": "album",
    "current_user_followed_artists": "artist",
    "current_user_recently_played": "recent",
    "current_user_top_tracks": "song",
}
_cache: dict[str, tuple[float, list[dict[str, Any]]]] = {}

TEXT = {
    "pro": {
        "en": "Playing music by voice is part of Dashboard Studio Pro.",
        "fr": "Lancer de la musique à la voix fait partie de Dashboard Studio Pro.",
        "de": "Musik per Sprache starten gehört zu Dashboard Studio Pro.",
        "es": "Poner música con la voz es parte de Dashboard Studio Pro.",
        "nl": "Muziek afspelen met je stem hoort bij Dashboard Studio Pro.",
    },
}


def norm(value: Any) -> str:
    """'Kitchen Echo Flex!' and 'kitchen echo flex' are the same name."""
    text = unicodedata.normalize("NFKD", str(value or "")).encode("ascii", "ignore").decode().lower()
    text = re.sub(r"['’`]", "", text)
    return re.sub(r"[^a-z0-9]+", " ", text).strip()


def _platform(hass: HomeAssistant, entity_id: str) -> str:
    entry = er.async_get(hass).async_get(entity_id)
    return entry.platform if entry else ""


def is_spotify(hass: HomeAssistant, entity_id: str) -> bool:
    return _platform(hass, entity_id) == "spotify"


def spotify_players(hass: HomeAssistant) -> list[State]:
    return [s for s in hass.states.async_all("media_player") if s.state != "unavailable" and is_spotify(hass, s.entity_id)]


def entity_area(hass: HomeAssistant, entity_id: str) -> str | None:
    entry = er.async_get(hass).async_get(entity_id)
    if entry is None:
        return None
    if entry.area_id:
        return entry.area_id
    device = dr.async_get(hass).async_get(entry.device_id) if entry.device_id else None
    return device.area_id if device else None


def same_song(a: Any, b: Any) -> bool:
    """The Bose says "Eric Clapton - Layla - Acoustic Live" where Spotify says "Layla - Acoustic Live"."""
    x, y = norm(a), norm(b)
    if not x or not y:
        return False
    return x == y or (len(x) > 3 and f" {x} " in f" {y} ") or (len(y) > 3 and f" {y} " in f" {x} ")


def _names_meet(a: str, b: str) -> bool:
    """'bose speakers' and 'bose speakers l r', or 'bedroom echo dot' and 'old bedroom echo dot': one name holds
    the other as whole words. Spotify and Home Assistant often name one speaker a little differently."""
    if not a or not b:
        return False
    return a == b or f" {a} " in f" {b} " or f" {b} " in f" {a} "


def player_for_source(hass: HomeAssistant, source: str) -> State | None:
    """The Home Assistant player that is this Spotify speaker: the same name (or one name inside the other),
    from another integration. An exact name wins, then a player that is reachable."""
    want = norm(source)
    if not want:
        return None
    found: list[tuple[int, State]] = []
    for s in hass.states.async_all("media_player"):
        if is_spotify(hass, s.entity_id):
            continue
        name = norm(s.attributes.get("friendly_name") or s.name)
        if _names_meet(want, name):
            found.append(((0 if name == want else 2) + (1 if s.state == "unavailable" else 0), s))
    return min(found, key=lambda x: x[0])[1] if found else None


def source_area(hass: HomeAssistant, source: str) -> str | None:
    """The room of a Spotify speaker, or None when nothing says."""
    if (player := player_for_source(hass, source)) and (area := entity_area(hass, player.entity_id)):
        return area
    name = norm(source)
    best: tuple[int, str] | None = None
    for area in ar.async_get(hass).async_list_areas():
        a = norm(area.name)
        if a and (name == a or name.startswith(f"{a} ")) and (best is None or len(a) > best[0]):
            best = (len(a), area.id)
    return best[1] if best else None


def sources_by_area(hass: HomeAssistant, sp: State) -> dict[str, str]:
    """Each room's Spotify speaker (the first one listed, when a room has two)."""
    out: dict[str, str] = {}
    for source in sp.attributes.get("source_list") or []:
        if isinstance(source, str) and (area := source_area(hass, source)) and area not in out:
            out[area] = source
    return out


def where_now(hass: HomeAssistant, sp: State) -> str | None:
    """The room Spotify plays in now."""
    source = sp.attributes.get("source")
    return source_area(hass, source) if isinstance(source, str) and source else None


def _entity(hass: HomeAssistant, entity_id: str) -> Any:
    component = hass.data.get("media_player")
    return component.get_entity(entity_id) if component else None


async def library(hass: HomeAssistant, entity_id: str) -> list[dict[str, Any]]:
    """The playable parts of the library: playlists, albums, artists, recent and top songs. Kept ten minutes."""
    kept = _cache.get(entity_id)
    if kept and time.monotonic() - kept[0] < LIBRARY_S:
        return kept[1]
    ent = _entity(hass, entity_id)
    if ent is None:
        return []
    root = await ent.async_browse_media()
    items: list[dict[str, Any]] = []
    for folder in root.children or []:
        kind = next((k for key, k in KINDS.items() if key in f"{folder.media_content_id} {folder.media_content_type}"), None)
        if kind is None:
            continue
        try:
            opened = await ent.async_browse_media(folder.media_content_type, folder.media_content_id)
        except (HomeAssistantError, ValueError, KeyError):
            continue
        for child in opened.children or []:
            if child.can_play:
                items.append({"title": child.title, "id": child.media_content_id, "type": child.media_content_type, "kind": kind})
    _cache[entity_id] = (time.monotonic(), items)
    return items


def best_match(items: list[dict[str, Any]], words: str) -> dict[str, Any] | None:
    """The library item the person named: its whole name in the words, or the words in its name, else the closest."""
    want = norm(words)
    for filler in ("my ", "the ", "some ", "playlist ", "album "):
        want = want.removeprefix(filler)
    want = re.sub(r"\b(playlist|album|songs?|music)\b", "", want).strip()
    if not want:
        return None
    scored: list[tuple[float, int, dict[str, Any]]] = []
    order = {"playlist": 0, "album": 1, "artist": 2, "song": 3, "recent": 4}
    for it in items:
        name = norm(it["title"])
        if not name:
            continue
        if name == want:
            score = 1.0
        elif want in name or name in want:
            score = 0.9
        else:
            score = SequenceMatcher(None, want, name).ratio()
        scored.append((score, -order.get(it["kind"], 9), it))
    if not scored:
        return None
    scored.sort(key=lambda x: (x[0], x[1]), reverse=True)
    return scored[0][2] if scored[0][0] >= 0.72 else None


async def move_to(hass: HomeAssistant, sp: State, area: str) -> bool:
    """Spotify goes on in this room's speaker. False when the room has none."""
    source = sources_by_area(hass, sp).get(area)
    if not source:
        return False
    await play_on(hass, sp, source)
    return True


async def play_on(hass: HomeAssistant, sp: State, source: str) -> None:
    """Spotify Connect: the music goes on on this speaker (Room to room by room, Move to… by speaker)."""
    if sp.attributes.get("source") != source:
        await hass.services.async_call("media_player", "select_source", {"entity_id": sp.entity_id, "source": source}, blocking=True)


# ---- The record shelf and playing from it, also when nothing plays ----
# Home Assistant's Spotify player offers only "pick a speaker" while nothing plays (supported_features 2048), so
# its media browser and play_media are refused then (Radu's home, 28 Nov 2026). The entity itself can still do
# both, so the shelf asks it directly, and keeps the last good shelf for when Spotify does not answer.

_shelves: dict[str, list[dict[str, Any]]] = {}
SHELF_ORDER = {"playlist": 0, "album": 1, "recent": 2}  # a recent song alone plays one song and stops


async def shelf(hass: HomeAssistant, entity_id: str, max_items: int = 12) -> list[dict[str, Any]]:
    """Covers for the shelf: playlists first, then saved albums, then songs played lately. Each title once."""
    if not is_spotify(hass, entity_id):
        return []
    ent = _entity(hass, entity_id)
    if ent is None:
        return _shelves.get(entity_id, [])
    try:
        root = await ent.async_browse_media()
        folders = []
        for folder in root.children or []:
            key = f"{folder.media_content_id} {folder.media_content_type}"
            kind = "recent" if "recently_played" in key else "playlist" if "current_user_playlists" in key else "album" if "saved_albums" in key else None
            if kind:
                folders.append((SHELF_ORDER[kind], kind, folder))
        out: list[dict[str, Any]] = []
        seen: set[str] = set()
        for _, kind, folder in sorted(folders, key=lambda f: f[0]):
            opened = await ent.async_browse_media(folder.media_content_type, folder.media_content_id)
            for child in opened.children or []:
                key = norm(child.title)
                if not child.can_play or not key or key in seen:
                    continue
                seen.add(key)
                out.append({"title": child.title, "id": child.media_content_id, "type": child.media_content_type, "art": child.thumbnail, "kind": kind})
        out = out[:max_items]
    except Exception:  # noqa: BLE001 - Spotify's own errors vary; the last good shelf is better than none
        return _shelves.get(entity_id, [])
    if out:
        _shelves[entity_id] = out
    return out or _shelves.get(entity_id, [])


async def play_item(hass: HomeAssistant, entity_id: str, media_id: str | None, media_type: str | None, source: str | None) -> None:
    """Plays a shelf item (or goes on with what played last) on this speaker, also when nothing plays now.
    Spotify first moves to the speaker. When that fails while nothing plays, it plays where Spotify chooses and
    then moves once it plays."""
    ent = _entity(hass, entity_id)
    if ent is None or not is_spotify(hass, entity_id):
        raise HomeAssistantError("That is not a Spotify player.")
    moved = False
    if source:
        try:
            await ent.async_select_source(source)
            moved = True
        except Exception:  # noqa: BLE001 - nothing to move yet; tried again below
            moved = False
    if media_id and media_type:
        await ent.async_play_media(media_type, media_id)
    else:
        await ent.async_media_play()
    if source and not moved:
        await ent.async_select_source(source)


def _text(hass: HomeAssistant, key: str) -> str:
    lang = (hass.config.language or "en").split("-")[0].lower()
    return TEXT[key].get(lang, TEXT[key]["en"])


async def play_music(hass: HomeAssistant, area: str | None, what: str | None, room: str | None = None) -> dict[str, Any]:
    """Voice: play a playlist, album or artist from the Spotify library by its name, in the person's room.
    Without a name, what played last goes on again."""
    if hass.data[PRO].state()["plan"] == "free":
        return {"error": _text(hass, "pro")}
    players = spotify_players(hass)
    if not players:
        return {"error": "There is no Spotify in Home Assistant. Add the Spotify integration first."}
    sp = next((p for p in players if p.state in ACTIVE), players[0])
    if room:
        named = next((a for a in ar.async_get(hass).async_list_areas() if norm(a.name) == norm(room)), None)
        area = named.id if named else area
    room_name = ar.async_get(hass).async_get_area(area).name if area and ar.async_get(hass).async_get_area(area) else ""
    item: dict[str, Any] | None = None
    if what and what.strip():
        try:
            items = await library(hass, sp.entity_id)
        except HomeAssistantError as err:
            return {"error": f"Spotify did not answer: {err}"}
        item = best_match(items, what)
        if item is None:
            playlists = [i["title"] for i in items if i["kind"] == "playlist"][:12]
            return {"error": "I did not find that in the Spotify library.", "playlists": playlists}
    source = sources_by_area(hass, sp).get(area) if area else None
    moved = bool(source)
    try:
        await play_item(hass, sp.entity_id, item["id"] if item else None, item["type"] if item else None, source)
    except HomeAssistantError as err:
        return {"error": f"Spotify did not take it: {err}"}
    except Exception as err:  # noqa: BLE001 - Spotify's own errors
        return {"error": f"Spotify did not take it: {err}"}
    out: dict[str, Any] = {"result": "Playing.", "what": item["title"] if item else "what played last"}
    if moved and room_name:
        out["room"] = room_name
    elif area and not moved:
        out["note"] = f"No Spotify speaker in {room_name or 'this room'}; it plays where Spotify played last."
    return out


# ---- For the walls ----


@websocket_api.websocket_command({vol.Required("type"): "hadash/spotify/shelf", vol.Required("entity_id"): str})
@websocket_api.async_response
async def ws_shelf(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    connection.send_result(msg["id"], {"items": await shelf(hass, msg["entity_id"])})


@websocket_api.websocket_command(
    {
        vol.Required("type"): "hadash/spotify/play",
        vol.Required("entity_id"): str,
        vol.Optional("media_id"): vol.All(str, vol.Length(max=300)),
        vol.Optional("media_type"): vol.All(str, vol.Length(max=80)),
        vol.Optional("source"): vol.All(str, vol.Length(max=120)),
    }
)
@websocket_api.async_response
async def ws_play(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    try:
        await play_item(hass, msg["entity_id"], msg.get("media_id"), msg.get("media_type"), msg.get("source"))
    except Exception as err:  # noqa: BLE001 - said to the wall, which shows it
        connection.send_error(msg["id"], "spotify", str(err))
        return
    connection.send_result(msg["id"], {"ok": True})


@callback
def async_setup(hass: HomeAssistant) -> None:
    for command in (ws_shelf, ws_play):
        websocket_api.async_register_command(hass, command)
