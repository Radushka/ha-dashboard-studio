"""Studio Watch: the Apple Watch as ears for the house.

Raise the wrist, tap (or press the Action button, or double tap), say "lights off". The watch records the words and
sends them here once, over plain HTTP: watchOS lets an app use only HTTP, not a websocket, unless it streams audio
all day. Home Assistant turns the sound into words, asks the assistant, and answers in one of three places:

- the wall screen in the room where the person is, out loud (Pro): the house answers where you stand;
- the watch, out loud, with Home Assistant's own voice (the assistant's sound file);
- the watch, words only (quiet).

It knows the room (Pro): the room the person picked on the watch, else the room where the screens and motion
sensors saw them last (rooms.py), else nothing. The question then goes in with that room's wall tablet as its
device, so "lights off" means that room's lights, and "show the front door" opens on the wall beside you.
Away from home, or with no screen in that room, the watch answers itself.

Pro, as voice on the wall tablets: a home without Pro can pair the watch, and the watch then says that talking to the
house comes with Pro (the ask answers 402).

GET  /api/hadash/watch/home            the person's name, the rooms, the room now, the look's colors, Pro.
POST /api/hadash/watch/ask?room=&conversation_id=&answer=wall|watch|quiet
     body: the sound as WAV (16 kHz, 16 bit, mono), or JSON {"text": "…"} for typed or dictated words.
     answer: {heard, reply, conversation_id, follow, room, spoke, audio, kind}.

The watch pairs like Studio TV (tvpair.py, kind "watch"): a QR code on the watch, a yes on the phone.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
import logging
import time
from typing import Any

from aiohttp import web

from homeassistant.auth.models import User
from homeassistant.components.http import HomeAssistantView
from homeassistant.core import Context, HomeAssistant, callback
from homeassistant.helpers import area_registry as ar, device_registry as dr
from homeassistant.util import dt as dt_util

from .const import DOMAIN, PRO, SATELLITES, VERSION

_LOGGER = logging.getLogger(__name__)

PATH = "/api/hadash/watch"
# Twelve seconds of 16 kHz, 16-bit mono sound is 384 KB; a little more for the header and a slower talker.
MAX_SOUND = 640 * 1024
MAX_TEXT = 400
ANSWERS = ("wall", "watch", "quiet")
# The wall says the answer by itself; the watch does not wait for it to finish.
SAY_TIMEOUT = 30
RUN_TIMEOUT = 45

_HEADERS = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}


def _json(data: dict[str, Any], status: int = 200) -> web.Response:
    return web.json_response(data, status=status, headers=_HEADERS)


def _pro(hass: HomeAssistant) -> bool:
    pro = hass.data.get(PRO)
    return bool(pro) and pro.state()["plan"] != "free"


# ---- The sound ----


def pcm_of(body: bytes) -> bytes | None:
    """The 16 kHz mono 16-bit samples inside a WAV file (its "data" chunk), or the body itself when it has no header.

    The watch's recorder may put other chunks (such as FLLR) before the sound, so the chunks are walked, not skipped
    by a fixed 44 bytes. None: a WAV of another kind (stereo, 8 bit, another rate), which the assistant would hear as
    noise.
    """
    if body[:4] != b"RIFF" or body[8:12] != b"WAVE":
        return body if len(body) % 2 == 0 else body[:-1]
    at, fmt_ok = 12, False
    while at + 8 <= len(body):
        name, size = body[at : at + 4], int.from_bytes(body[at + 4 : at + 8], "little")
        start = at + 8
        if name == b"fmt ":
            fmt = body[start : start + size]
            if len(fmt) < 16:
                return None
            channels = int.from_bytes(fmt[2:4], "little")
            rate = int.from_bytes(fmt[4:8], "little")
            bits = int.from_bytes(fmt[14:16], "little")
            fmt_ok = (channels, rate, bits) == (1, 16000, 16)
            if not fmt_ok:
                return None
        elif name == b"data":
            if not fmt_ok:
                return None
            # A recorder stopped early can leave the size too big (or 0xFFFFFFFF): take what is there.
            data = body[start : start + size] if size and start + size <= len(body) else body[start:]
            return data if len(data) % 2 == 0 else data[:-1]
        at = start + size + (size & 1)
    return None


# ---- Who and where ----


@callback
def person_of(hass: HomeAssistant, user: User) -> Any:
    """The person entity of the signed-in user (person.radu), or None."""
    return next((p for p in hass.states.async_all("person") if p.attributes.get("user_id") == user.id), None)


def _first_name(hass: HomeAssistant, user: User) -> str:
    person = person_of(hass, user)
    name = (person.attributes.get("friendly_name") if person else None) or user.name or ""
    return name.split(" ")[0] if name else ""


# A sign this new is "someone is here now"; a room whose newest sign is this much older is likely empty.
FRESH_S = 120
STALE_GAP_S = 300


@callback
def room_now(hass: HomeAssistant, user: User) -> tuple[str | None, str]:
    """(area id, how) of the room the person is in now: where a screen or a sensor saw them last.

    how: "you" (a screen knows it is this person), "only" (the only room with someone in it),
    "fresh" (the one room with a sign in the last two minutes, the others much older), "guess" (several
    rooms have someone and none knows it is this person: the newest one, shown but never used to answer out loud
    or to aim the question), "away" (the person is out), "" (not known). Free homes get (None, "") and the watch answers itself.
    """
    if not _pro(hass):
        return None, ""
    from .presence import is_home  # noqa: PLC0415
    from .rooms import ROOMS  # noqa: PLC0415

    person = person_of(hass, user)
    if person is not None and not is_home(hass, person):
        return None, "away"
    rooms = hass.data.get(ROOMS)
    if rooms is None:
        return None, ""
    on = [r for r in rooms.state.values() if r.on]
    if person is not None and (mine := [r for r in on if person.entity_id in r.who]):
        return max(mine, key=lambda r: _last_sign(rooms, r.area)).area, "you"
    if not on:
        return None, ""
    if len(on) == 1:
        return on[0].area, "only"
    # Someone just moved in one room, and the others only have old signs (an Ecobee stays "occupied" long after
    # people leave): the fresh room is sure enough.
    signs = sorted(((_last_sign(rooms, r.area), r.area) for r in on), reverse=True)
    now = time.monotonic()
    if now - signs[0][0] <= FRESH_S and signs[0][0] - signs[1][0] >= STALE_GAP_S:
        return signs[0][1], "fresh"
    return signs[0][1], "guess"


def _last_sign(rooms: Any, area: str) -> float:
    """The newest sign of someone in the room: a screen's look, touch or voice, or when a motion sensor came on.

    A sensor that is on counts from the moment it turned on, not as "now", and a motion sensor that went off
    counts until the moment it went off: one that stays on for hours (or one whose "on"
    means nobody, such as a zone named "no presence") must not win over a room where someone just moved.
    """
    newest = max((s.sign_at for name, s in rooms.screens.items() if rooms.area_of(name) == area), default=-1e9)
    now, wall_now = time.monotonic(), dt_util.utcnow()
    for x in rooms.sensors(area):
        ago = max(0.0, (wall_now - x.last_changed).total_seconds())
        if x.state == "on":
            # On: someone was there when it came on (an occupancy sensor such as an Ecobee then stays on long after).
            newest = max(newest, now - ago)
        elif x.state == "off" and x.attributes.get("device_class") == "motion":
            # A motion sensor that just went off saw someone until that moment.
            newest = max(newest, now - ago)
    return newest


@callback
def wall_in(hass: HomeAssistant, area: str | None) -> Any:
    """The wall tablet in this room that can speak now (connected, with its voice), or None."""
    satellites = hass.data.get(SATELLITES)
    if not area or satellites is None or satellites.entry is None:
        return None
    devices = dr.async_get(hass)
    for tablet in satellites.tablets.values():
        if not tablet.connected or tablet.satellite is None or not tablet.satellite.available:
            continue
        device = devices.async_get(satellites.device_id(tablet) or "")
        if device is not None and device.area_id == area:
            return tablet
    return None


def _rooms(hass: HomeAssistant) -> list[dict[str, str]]:
    return sorted(({"id": a.id, "name": a.name} for a in ar.async_get(hass).async_list_areas()), key=lambda a: a["name"].casefold())


def _room(hass: HomeAssistant, area: str | None) -> dict[str, str] | None:
    found = ar.async_get(hass).async_get_area(area) if area else None
    return {"id": found.id, "name": found.name} if found else None


def _look(hass: HomeAssistant) -> dict[str, Any]:
    """The published look's colors, so the watch wears the same look as the walls."""
    layout = hass.data[DOMAIN].layout if DOMAIN in hass.data else None
    theme = (layout or {}).get("theme") or {}
    wallpaper = theme.get("wallpaper") if isinstance(theme.get("wallpaper"), list) else None
    return {
        "look": theme.get("look") or "aurora",
        "accent": theme.get("accent") or "#ff9f0a",
        "wallpaper": [str(c) for c in wallpaper[:4]] if wallpaper and len(wallpaper) >= 4 else None,
        "font": theme.get("font") or "",
    }


# ---- Asking ----


def _speech(result: dict[str, Any]) -> str:
    speech = ((result.get("response") or {}).get("speech") or {})
    return str((speech.get("plain") or {}).get("speech") or (speech.get("ssml") or {}).get("speech") or "").strip()


async def ask(
    hass: HomeAssistant,
    user: User,
    *,
    pcm: bytes | None,
    text: str | None,
    area: str | None,
    conversation_id: str | None,
    answer: str,
) -> dict[str, Any]:
    """Runs one question through Home Assistant's assistant, from the room's wall when there is one."""
    from homeassistant.components import assist_pipeline, conversation, stt  # noqa: PLC0415
    from homeassistant.components.assist_pipeline import PipelineEvent, PipelineEventType, PipelineStage  # noqa: PLC0415

    pro = _pro(hass)
    wall = wall_in(hass, area) if pro else None
    satellites = hass.data.get(SATELLITES)
    device_id = satellites.device_id(wall) if wall is not None and satellites is not None else None
    context = Context(user_id=user.id)
    # The wall answers out loud; the watch then only shows the words.
    wants_sound = answer == "watch" or (answer == "wall" and wall is None)
    out: dict[str, Any] = {"heard": "", "reply": "", "conversation_id": conversation_id, "follow": False, "kind": "", "audio": None}
    failed: list[str] = []

    @callback
    def on_event(event: PipelineEvent) -> None:
        data = event.data or {}
        if event.type is PipelineEventType.STT_END:
            out["heard"] = str((data.get("stt_output") or {}).get("text") or "").strip()
        elif event.type is PipelineEventType.INTENT_END:
            result = data.get("intent_output") or {}
            out["reply"] = _speech(result)
            out["conversation_id"] = result.get("conversation_id") or out["conversation_id"]
            out["follow"] = bool(result.get("continue_conversation"))
            out["kind"] = str((result.get("response") or {}).get("response_type") or "")
        elif event.type is PipelineEventType.TTS_END:
            url = (data.get("tts_output") or {}).get("url")
            out["audio"] = str(url) if url else None
        elif event.type is PipelineEventType.ERROR:
            failed.append(str(data.get("code") or "error"))

    if pcm is not None:
        pipeline = assist_pipeline.async_get_pipeline(hass, None)

        async def stream() -> AsyncGenerator[bytes]:
            # In pieces of 100 ms, as a satellite would send them; the pipeline's voice detector reads them so.
            for at in range(0, len(pcm), 3200):
                yield pcm[at : at + 3200]

        await asyncio.wait_for(
            assist_pipeline.async_pipeline_from_audio_stream(
                hass,
                context=context,
                event_callback=on_event,
                stt_metadata=stt.SpeechMetadata(
                    language=pipeline.stt_language or pipeline.language,
                    format=stt.AudioFormats.WAV,
                    codec=stt.AudioCodecs.PCM,
                    bit_rate=stt.AudioBitRates.BITRATE_16,
                    sample_rate=stt.AudioSampleRates.SAMPLERATE_16000,
                    channel=stt.AudioChannels.CHANNEL_MONO,
                ),
                stt_stream=stream(),
                conversation_id=conversation_id,
                device_id=device_id,
                start_stage=PipelineStage.STT,
                end_stage=PipelineStage.TTS if wants_sound else PipelineStage.INTENT,
            ),
            RUN_TIMEOUT,
        )
    else:
        out["heard"] = text or ""
        try:
            pipeline = assist_pipeline.async_get_pipeline(hass, None)
        except Exception:  # noqa: BLE001
            # No voice assistant set up: the default conversation agent still answers typed words.
            pipeline = None
        result = await conversation.async_converse(
            hass,
            out["heard"],
            conversation_id,
            context,
            language=pipeline.conversation_language if pipeline else None,
            agent_id=pipeline.conversation_engine if pipeline else None,
            device_id=device_id,
        )
        data = result.as_dict()
        out["reply"] = _speech(data)
        out["conversation_id"] = data.get("conversation_id") or conversation_id
        out["follow"] = bool(data.get("continue_conversation"))
        out["kind"] = str((data.get("response") or {}).get("response_type") or "")
        if wants_sound and out["reply"]:
            out["audio"] = await _sound_of(hass, out["reply"])

    out["room"] = _room(hass, area)
    out["spoke"] = "none"
    if not out["heard"] and not out["reply"]:
        out["error"] = failed[0] if failed else "nothing_heard"
        return out
    if wall is not None and answer == "wall" and out["reply"]:
        hass.async_create_background_task(_say_on(wall, out["reply"]), f"{DOMAIN}_watch_say")
        out["spoke"] = "wall"
        out["wall"] = wall.name
    elif out["audio"]:
        out["spoke"] = "watch"
    return out


async def _sound_of(hass: HomeAssistant, message: str) -> str | None:
    """The assistant's voice saying message, as a link the watch can play (Home Assistant's TTS proxy)."""
    from homeassistant.components import assist_pipeline, tts  # noqa: PLC0415

    try:
        pipeline = assist_pipeline.async_get_pipeline(hass, None)
    except Exception:  # noqa: BLE001
        return None
    if not pipeline.tts_engine:
        return None
    try:
        stream = tts.async_create_stream(hass, pipeline.tts_engine, pipeline.tts_language, pipeline.tts_options)
        stream.async_set_message(message)
        return stream.url
    except Exception as err:  # noqa: BLE001
        _LOGGER.debug("No voice for the watch's answer: %s", err)
        return None


async def _say_on(tablet: Any, message: str) -> None:
    try:
        await asyncio.wait_for(tablet.satellite.async_announce_at(message=message, preannounce=False), SAY_TIMEOUT)
    except Exception as err:  # noqa: BLE001
        _LOGGER.debug("The wall %s did not say the watch's answer: %s", tablet.name, err)


# ---- The views ----


class WatchHomeView(HomeAssistantView):
    """GET /api/hadash/watch/home: what the watch shows before the first word."""

    url = f"{PATH}/home"
    name = "hadash:watch:home"

    async def get(self, request: web.Request) -> web.Response:
        hass: HomeAssistant = request.app["hass"]
        user: User = request["hass_user"]
        area, how = room_now(hass, user)
        # A guess is not shown as the room: the watch and the iPhone then answer themselves.
        if how == "guess":
            area = None
        wall = wall_in(hass, area) if area else None
        return _json(
            {
                "name": _first_name(hass, user),
                "pro": _pro(hass),
                "rooms": _rooms(hass),
                "here": _room(hass, area),
                "how": how,
                "wall": wall.name if wall else None,
                "look": _look(hass),
                "version": VERSION,
            }
        )


class WatchAskView(HomeAssistantView):
    """POST /api/hadash/watch/ask: one question from the wrist, its answer back."""

    url = f"{PATH}/ask"
    name = "hadash:watch:ask"

    async def post(self, request: web.Request) -> web.Response:
        hass: HomeAssistant = request.app["hass"]
        user: User = request["hass_user"]
        if not _pro(hass):
            # Voice is Pro on the walls, and so on the wrist.
            return _json({"error": "pro"}, 402)
        if (request.content_length or 0) > MAX_SOUND:
            return _json({"error": "too_long"}, 413)
        body = await request.read()
        if len(body) > MAX_SOUND:
            return _json({"error": "too_long"}, 413)
        pcm: bytes | None = None
        text: str | None = None
        if request.content_type == "application/json":
            try:
                text = " ".join(str((await request.json()).get("text") or "").split())[:MAX_TEXT]
            except (ValueError, AttributeError):
                text = ""
            if not text:
                return _json({"error": "nothing_heard"}, 400)
        else:
            pcm = pcm_of(body)
            if pcm is None:
                return _json({"error": "sound_format"}, 415)
            # Less than a quarter second: a tap, not a question.
            if len(pcm) < 8000:
                return _json({"error": "nothing_heard"}, 400)
        answer = request.query.get("answer", "wall")
        answer = answer if answer in ANSWERS else "wall"
        picked = request.query.get("room") or ""
        if picked and ar.async_get(hass).async_get_area(picked) is None:
            picked = ""
        if picked:
            area, how = picked, "picked"
        else:
            area, how = room_now(hass, user)
        # Several rooms have someone and none knows it is you: no wall speaks and no room is assumed, so "lights
        # off" never turns off the wrong room. The answer comes on the phone or the watch.
        asked_in = None if how == "guess" else area
        conversation_id = (request.query.get("conversation_id") or "")[:100] or None
        try:
            out = await ask(hass, user, pcm=pcm, text=text, area=asked_in, conversation_id=conversation_id, answer=answer)
        except TimeoutError:
            return _json({"error": "timeout"}, 504)
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Studio Watch question stopped: %s", err)
            return _json({"error": "assistant"}, 502)
        out["how"] = how
        return _json(out)


def async_setup(hass: HomeAssistant) -> None:
    hass.http.register_view(WatchHomeView())
    hass.http.register_view(WatchAskView())
