"""Ask the cameras (Pro): the home's own AI reads each moment's picture, so anyone can ask about the day.

The camera day ribbon (camera_moments.py) keeps one small picture for each person, car, animal, parcel or doorbell
ring. When the administrator turns "Read the pictures" on, the AI that Home Assistant already has (its AI Task, any
provider that takes pictures) writes a few plain words for each one: "A delivery driver leaves a box at the door".
Then:

1. Ask by voice, at a wall, a speaker or the watch: "Did the mail come?", "When did the dog go out?", "Who came to the
   door this afternoon?" The assistant reads the day's moments (tool camera_moments) and answers with the time, and
   the wall that asked shows the moment's picture (tool show_camera_moment).
2. Without being asked: a parcel or a delivery puts one waiting note on the walls ("A parcel came at 2:14, at the
   Front door"), so nobody has to watch the cameras for it.

The AI never names a person from a picture, and the pictures go only to the AI the home chose. Off by default.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
import logging
import re
from typing import Any

import voluptuous as vol

from homeassistant.core import HomeAssistant
from homeassistant.helpers import llm
from homeassistant.util import dt as dt_util

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

# The AI reads at most this many pictures a day in all, one at a time: a busy street must not run up a bill.
READ_PER_DAY = 150
GENERATE_DATA = 1
SUPPORT_ATTACHMENTS = 2
LANGUAGES = {"fr": "French", "de": "German", "es": "Spanish", "nl": "Dutch", "it": "Italian", "pt": "Portuguese"}
# A parcel or a letter: worth a note on the walls. In every language the words may come back in.
DELIVERY = re.compile(
    r"\b(parcel|package|box|delivery|deliver\w*|courier|mail\w*|letter|postman|postal|"
    r"colis|paquet|livr\w*|courrier|facteur|lettre|"
    r"paket|lieferung|liefer\w*|post\w*|brief|"
    r"paquete|caja|entrega|repartidor|correo|carta|cartero|"
    r"pakket|bezorg\w*|brievenbus)\b",
    re.I,
)

PROMPT = (
    "The home's cameras keep today's and yesterday's moments (a person, a car, an animal, a parcel, the doorbell), "
    "each with a few words about its picture. When someone asks what happened outside or at a camera, who came, "
    "whether a parcel or the mail came, or when the dog or a car came or went, call camera_moments. Answer in one "
    "short sentence with the time and the camera, then call show_camera_moment with that moment's id so the screen "
    "shows its picture. Never name a person you only see in a picture. If nothing fits, say so plainly."
)


def ai_entity(hass: HomeAssistant) -> str | None:
    """The AI Task that can read a picture: Home Assistant's chosen one when it can, else the first that can."""
    def can(entity_id: str | None) -> bool:
        state = hass.states.get(entity_id) if entity_id else None
        features = int(state.attributes.get("supported_features") or 0) if state else 0
        return bool(features & GENERATE_DATA and features & SUPPORT_ATTACHMENTS)

    try:
        from homeassistant.components.ai_task.const import DATA_PREFERENCES  # noqa: PLC0415

        chosen = getattr(hass.data.get(DATA_PREFERENCES), "gen_data_entity_id", None)
    except ImportError:
        chosen = None
    if can(chosen):
        return chosen
    return next((s.entity_id for s in hass.states.async_all("ai_task") if can(s.entity_id)), None)


def ai_name(hass: HomeAssistant) -> str | None:
    entity = ai_entity(hass)
    state = hass.states.get(entity) if entity else None
    return str(state.name) if state else None


def camera_name(hass: HomeAssistant, camera: str) -> str:
    state = hass.states.get(camera)
    return str(state.name) if state else camera.split(".", 1)[-1].replace("_", " ").capitalize()


def instructions(hass: HomeAssistant, camera: str, kind: str) -> str:
    language = LANGUAGES.get((hass.config.language or "en").split("-")[0], "English")
    seen = {"doorbell": "the doorbell rang", "package": "it saw a parcel", "motion": "it saw movement"}.get(kind, f"it saw a {kind}")
    return (
        f"This picture is from the camera \"{camera_name(hass, camera)}\", taken when {seen}. In at most 12 plain "
        "words, say what happens, like \"A delivery driver leaves a box at the door\" or \"The dog walks across the "
        "yard\". Say only what you see. Never say who a person is, and never guess a name. If the picture shows "
        f"nothing, answer \"Nothing to see\". Write in {language}, with no quotes and no full stop."
    )


def tidy(text: Any) -> str:
    words = re.sub(r"\s+", " ", str(text or "")).strip().strip("\"'“”").rstrip(".")
    return words[:120]


async def read_picture(hass: HomeAssistant, entity_id: str, path: Any, prompt: str) -> str:
    """The AI's few words about one saved picture.

    The AI Task service takes media-source pictures only, and ours are kept in /config/hadash, so the picture goes
    to the task the way the service would hand it over.
    """
    from homeassistant.components import conversation  # noqa: PLC0415
    from homeassistant.components.ai_task.const import DATA_COMPONENT  # noqa: PLC0415
    from homeassistant.components.ai_task.task import GenDataTask  # noqa: PLC0415
    from homeassistant.helpers.chat_session import async_get_chat_session  # noqa: PLC0415

    entity = hass.data[DATA_COMPONENT].get_entity(entity_id)
    if entity is None:
        raise LookupError(entity_id)
    attachment = conversation.Attachment(media_content_id="media-source://hadash/moment", mime_type="image/jpeg", path=path)
    with async_get_chat_session(hass) as session:
        result = await entity.internal_async_generate_data(
            session, GenDataTask(name="Dashboard Studio camera moment", instructions=prompt, attachments=[attachment])
        )
    return tidy(result.data)


class Reader:
    """Reads the moments' pictures one at a time, and tells the walls about a delivery."""

    def __init__(self, hass: HomeAssistant, moments: Any) -> None:
        self.hass = hass
        self.moments = moments
        self._lock = asyncio.Lock()
        self._day = ""
        self._count = 0

    def _room_today(self) -> bool:
        today = dt_util.now().date().isoformat()
        if today != self._day:
            self._day, self._count = today, 0
        return self._count < READ_PER_DAY

    async def read(self, moment: dict[str, Any]) -> None:
        entity = ai_entity(self.hass)
        if not entity or not self._room_today():
            return
        async with self._lock:
            self._count += 1
            path = self.moments._path(moment)  # noqa: SLF001
            try:
                async with asyncio.timeout(60):
                    words = tidy(await read_picture(self.hass, entity, path, instructions(self.hass, moment["camera"], moment["kind"])))
            except Exception:  # noqa: BLE001 - the moment stays, without words
                _LOGGER.debug("Ask the cameras: the AI could not read %s", moment["id"], exc_info=True)
                return
        if not words or re.fullmatch(r"nothing to see|rien a voir|rien à voir|nichts zu sehen|nada que ver|niets te zien", words, re.I):
            return
        moment["words"] = words
        self.moments.changed_moment(moment)
        self._tell_walls(moment)

    def _tell_walls(self, moment: dict[str, Any]) -> None:
        if moment["kind"] not in ("package", "person", "doorbell", "vehicle", "motion") or not DELIVERY.search(moment["words"]):
            return
        from .notices import NOTICES  # noqa: PLC0415

        notices = self.hass.data.get(NOTICES)
        if notices is None:
            return
        at = dt_util.as_local(datetime.fromisoformat(moment["at"]))
        # One note a day per camera: the driver who rings and then leaves the box is one delivery.
        notices.add_note(
            {
                "id": f"delivery_{moment['camera']}_{at.date().isoformat()}",
                "title": camera_name(self.hass, moment["camera"]),
                "message": f"{moment['words']} · {at.strftime('%H:%M')}",
                "minutes": 12 * 60,
            }
        )


# ---------- The assistant's two tools


def guests_here(hass: HomeAssistant) -> bool:
    """Guest mode is on, or a rental stay runs: cameras are hidden from guests, by voice too."""
    from homeassistant.helpers import entity_registry as er  # noqa: PLC0415

    eid = er.async_get(hass).async_get_entity_id("switch", DOMAIN, "guest_mode")
    state = hass.states.get(eid) if eid else None
    if state is not None and state.state == "on":
        return True
    from .rental import RENTAL  # noqa: PLC0415

    rental = hass.data.get(RENTAL)
    try:
        stay = rental.stay() if rental is not None else None
    except Exception:  # noqa: BLE001
        return False
    return bool(stay) and bool(stay.get("in"))


def _cameras_in(node: Any, found: set[str]) -> bool:
    """Collects the cameras a screen's layout names. True when it has a Cameras button for every camera."""
    every = False
    if isinstance(node, dict):
        if node.get("type") == "cameras" and not node.get("entities"):
            every = True
        for value in node.values():
            every = _cameras_in(value, found) or every
    elif isinstance(node, list):
        for value in node:
            every = _cameras_in(value, found) or every
    elif isinstance(node, str) and node.startswith("camera."):
        found.add(node)
    return every


def screen_cameras(hass: HomeAssistant, device_id: str | None) -> set[str] | None:
    """The cameras the asking screen can show, or None when it may show every camera (a speaker, a phone)."""
    from .assistant import _layout_screens, shown_screen  # noqa: PLC0415

    shown = shown_screen(hass, device_id)
    if shown is None:
        return None
    layout = next((lay for sid, _name, lay in _layout_screens(hass) if sid == shown[0]), None)
    if layout is None:
        return None
    if shown[0] == "":
        # The main screen's layout is the whole project: leave out the other screens it holds.
        layout = {k: v for k, v in layout.items() if k != "screens"}
    found: set[str] = set()
    return None if _cameras_in(layout, found) else found


def moments_for(hass: HomeAssistant, day: str, camera: str | None, device_id: str | None = None) -> dict[str, Any]:
    from .camera_moments import MOMENTS  # noqa: PLC0415

    store = hass.data.get(MOMENTS)
    if store is None or not store.pro():
        return {"error": "The camera day ribbon is part of Dashboard Studio Pro."}
    if guests_here(hass):
        return {"error": "The cameras are hidden while guests are here."}
    # A wall answers only about the cameras it shows, as its Cameras page does.
    allowed = screen_cameras(hass, device_id)
    when = dt_util.now().date() - (timedelta(days=1) if day == "yesterday" else timedelta())
    want = (camera or "").strip().lower()
    out = []
    for m in store.day(when):
        if allowed is not None and m["camera"] not in allowed:
            continue
        name = camera_name(hass, m["camera"])
        if want and want not in name.lower() and want not in m["camera"]:
            continue
        local = dt_util.as_local(datetime.fromisoformat(m["at"]))
        out.append(
            {"id": m["id"], "time": local.strftime("%H:%M"), "camera": name, "kind": m["kind"],
             "what": m.get("words") or "", "picture": "picture" in m}
        )
    hint = None if store.reading else "The pictures are not read yet: the words are empty. An administrator can turn on Read the pictures on the Cameras page."
    return {"day": when.isoformat(), "now": dt_util.now().strftime("%H:%M"), "moments": out[-120:], **({"note": hint} if hint else {})}


class CameraMomentsTool(llm.Tool):
    name = "camera_moments"
    description = (
        "Today's (or yesterday's) moments at the home's cameras, oldest first: time, camera, kind (person, vehicle, "
        "animal, package, doorbell, motion) and what the picture shows. day: today or yesterday. camera (optional): "
        "part of a camera's name."
    )
    integration = DOMAIN
    parameters = vol.Schema({vol.Optional("day", default="today"): vol.In(["today", "yesterday"]), vol.Optional("camera"): str})

    def __init__(self) -> None:
        if hasattr(llm, "ToolAnnotations"):
            self.annotations = llm.ToolAnnotations(read_only=True, destructive=False, idempotent=True, open_world=False)

    async def async_call(self, hass: HomeAssistant, tool_input: llm.ToolInput, llm_context: llm.LLMContext) -> Any:
        from .assistant import _Tool  # noqa: PLC0415

        args = tool_input.tool_args
        data = moments_for(hass, args.get("day", "today"), args.get("camera"), getattr(llm_context, "device_id", None))
        return _Tool._result(data, "error" in data)  # noqa: SLF001


async def show_moment(hass: HomeAssistant, device_id: str | None, moment_id: str) -> dict[str, Any]:
    from .assistant import shown_screen  # noqa: PLC0415
    from .camera_moments import MOMENTS  # noqa: PLC0415
    from .send import SEND  # noqa: PLC0415
    from .voice import VOICE  # noqa: PLC0415

    store = hass.data.get(MOMENTS)
    moment = next((m for m in (store.moments if store else []) if m["id"] == moment_id), None)
    if moment is None:
        return {"error": "There is no moment with that id."}
    if guests_here(hass):
        return {"error": "The cameras are hidden while guests are here."}
    allowed = screen_cameras(hass, device_id)
    if allowed is not None and moment["camera"] not in allowed:
        return {"error": "This screen does not show that camera."}
    shown = shown_screen(hass, device_id)
    voice, sender = hass.data.get(VOICE), hass.data.get(SEND)
    walls = [w for w in voice.walls.values() if shown and w.connection == shown[1]] if voice else []
    if not walls or sender is None:
        return {"result": "This device has no screen. Just say the answer."}
    said = await sender._deliver_command(voice, walls, {"action": "moment", "id": moment_id, "camera": moment["camera"]})  # noqa: SLF001
    return {"result": said or "The screen did not answer."}


class ShowMomentTool(llm.Tool):
    name = "show_camera_moment"
    description = "Show one camera moment's picture on the screen the person talks to. id: the moment's id from camera_moments."
    integration = DOMAIN
    parameters = vol.Schema({vol.Required("id"): str})

    def __init__(self) -> None:
        if hasattr(llm, "ToolAnnotations"):
            self.annotations = llm.ToolAnnotations(read_only=True, destructive=False, idempotent=True, open_world=False)

    async def async_call(self, hass: HomeAssistant, tool_input: llm.ToolInput, llm_context: llm.LLMContext) -> Any:
        from .assistant import _Tool  # noqa: PLC0415

        data = await show_moment(hass, getattr(llm_context, "device_id", None), str(tool_input.tool_args["id"]))
        return _Tool._result(data, "error" in data)  # noqa: SLF001


def camera_tools(hass: HomeAssistant) -> list[llm.Tool]:
    """Only where the ribbon works (Pro and a camera with sensors): an assistant should not offer what is not there."""
    from .camera_moments import MOMENTS  # noqa: PLC0415

    store = hass.data.get(MOMENTS)
    if store is None or not store.pro() or not store.has_sensors():
        return []
    return [CameraMomentsTool(), ShowMomentTool()]
