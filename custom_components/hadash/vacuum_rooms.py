"""Clean this room (free): which rooms each robot vacuum can clean on its own, and how to send it there.

Two ways a robot knows the home's rooms:

1. Home Assistant (2026.x) lets a vacuum clean an area: the person matches the robot's map rooms to the home's areas
   once, in the vacuum's settings, and the action vacuum.clean_area does the rest. That match sits in the entity
   registry, which a wall tablet with a plain login cannot read; this tells the tablets which areas each vacuum knows.
2. A Roomba knows its rooms only by number, and their names live in the iRobot cloud, which Home Assistant does not
   reach. So we learn them: when someone cleans one room from the iRobot app, the robot reports the command it got
   (its map and the room's number). We keep it, and a wall asks once "Which room was that?". After that, the room's
   page and "clean the kitchen" send the robot the same command. If the Roomba integration changes inside, nothing
   is learned and nothing breaks: the button only shows where it works.
"""

from __future__ import annotations

import copy
import logging
import time
from typing import Any

import voluptuous as vol

from homeassistant.components import websocket_api
from homeassistant.const import EVENT_STATE_CHANGED
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import area_registry as ar, entity_registry as er
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.storage import Store

from .const import STORAGE_VERSION

_LOGGER = logging.getLogger(__name__)

CLEAN_AREA = 16384
ROOMS = "hadash_vacuum_rooms"
STORAGE_KEY = "hadash.vacuum_rooms"
# Not one of the home's rooms (a hallway with no area, a spot under the table): never asked again.
NOT_A_ROOM = "-"
# A room just cleaned is asked about for this long; later it waits until the robot cleans it again.
ASK_FOR = 3 * 3600
# The robot reports its command a moment after it starts.
LOOK_AGAIN = (2, 8, 20)


def roomba_client(hass: HomeAssistant, entity_id: str) -> Any:
    """The Roomba integration's own connection to this robot, or None (another brand, or the integration changed)."""
    entry = er.async_get(hass).async_get(entity_id)
    if entry is None or entry.platform != "roomba" or not entry.config_entry_id:
        return None
    config = hass.config_entries.async_get_entry(entry.config_entry_id)
    data = getattr(config, "runtime_data", None) if config is not None else None
    return getattr(data, "roomba", None)


def one_room(reported: dict[str, Any]) -> tuple[str, dict[str, Any]] | None:
    """(key, command) when the robot's last command cleaned exactly one room or zone of a saved map."""
    cmd = reported.get("lastCommand") or {}
    regions = cmd.get("regions") or []
    if cmd.get("command") not in ("start", "clean") or not cmd.get("pmap_id") or len(regions) != 1:
        return None
    region = regions[0]
    if not isinstance(region, dict) or region.get("region_id") in (None, ""):
        return None
    kind = str(region.get("type") or "rid")
    command: dict[str, Any] = {"pmap_id": cmd["pmap_id"], "regions": [copy.deepcopy(region)], "ordered": 1}
    if cmd.get("user_pmapv_id"):
        command["user_pmapv_id"] = cmd["user_pmapv_id"]
    return f"{cmd['pmap_id']}:{kind}:{region['region_id']}", command


class VacuumRooms:
    """The rooms learned from each Roomba: {vacuum: {key: {"command", "area", "at"}}}."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self._store: Store[dict[str, Any]] = Store(hass, STORAGE_VERSION, STORAGE_KEY)
        self.rooms: dict[str, dict[str, dict[str, Any]]] = {}

    async def async_load(self) -> None:
        data = await self._store.async_load() or {}
        self.rooms = data.get("rooms", {}) if isinstance(data, dict) else {}

    def _save(self) -> None:
        self._store.async_delay_save(lambda: {"rooms": self.rooms}, 1)

    @callback
    def look(self, entity_id: str) -> None:
        """Keep the room the robot was just sent to, if it was one room."""
        client = roomba_client(self.hass, entity_id)
        try:
            reported = client.master_state.get("state", {}).get("reported", {}) if client is not None else {}
            found = one_room(reported)
        except Exception:  # noqa: BLE001
            _LOGGER.debug("Clean this room: could not read the Roomba's last command", exc_info=True)
            return
        if found is None:
            return
        key, command = found
        rooms = self.rooms.setdefault(entity_id, {})
        room = rooms.get(key)
        if room is None:
            rooms[key] = {"command": command, "area": "", "at": time.time()}
        elif not room["area"]:
            room["at"] = time.time()
        else:
            return
        self._save()

    def learned(self, entity_id: str) -> list[str]:
        return [r["area"] for r in self.rooms.get(entity_id, {}).values() if r["area"] and r["area"] != NOT_A_ROOM]

    def asks(self) -> list[dict[str, str]]:
        """Rooms cleaned lately that nobody named yet, newest first."""
        now = time.time()
        out = [
            (r["at"], {"vacuum": vacuum, "key": key})
            for vacuum, rooms in self.rooms.items()
            for key, r in rooms.items()
            if not r["area"] and now - r["at"] < ASK_FOR and self.hass.states.get(vacuum) is not None
        ]
        return [a for _, a in sorted(out, key=lambda x: -x[0])]

    def name(self, entity_id: str, key: str, area: str) -> bool:
        room = self.rooms.get(entity_id, {}).get(key)
        if room is None:
            return False
        if area != NOT_A_ROOM:
            # One room per area: a newer answer moves the area.
            for other in self.rooms[entity_id].values():
                if other is not room and other["area"] == area:
                    other["area"] = ""
                    other["at"] = 0
        room["area"] = area
        self._save()
        return True

    def command(self, entity_id: str, area: str) -> dict[str, Any] | None:
        for room in self.rooms.get(entity_id, {}).values():
            if room["area"] == area:
                return copy.deepcopy(room["command"])
        return None


def vacuum_areas(hass: HomeAssistant) -> dict[str, list[str]]:
    """{vacuum entity_id: [area ids it can clean]}: Home Assistant's room match, then rooms learned from a Roomba."""
    out: dict[str, list[str]] = {}
    reg = er.async_get(hass)
    rooms: VacuumRooms | None = hass.data.get(ROOMS)
    for entry in reg.entities.values():
        if entry.domain != "vacuum" or entry.disabled_by:
            continue
        state = hass.states.get(entry.entity_id)
        if state is None:
            continue
        areas: list[str] = []
        if int(state.attributes.get("supported_features") or 0) & CLEAN_AREA:
            mapping = (entry.options.get("vacuum") or {}).get("area_mapping") or {}
            areas = [area for area, segments in mapping.items() if segments]
        if rooms is not None:
            areas += [a for a in rooms.learned(entry.entity_id) if a not in areas]
        if areas:
            out[entry.entity_id] = areas
    return out


async def async_clean(hass: HomeAssistant, entity_id: str, area: str) -> None:
    """Send the robot to one room, the way it knows that room."""
    rooms: VacuumRooms | None = hass.data.get(ROOMS)
    command = rooms.command(entity_id, area) if rooms is not None else None
    if command is not None:
        await hass.services.async_call(
            "vacuum", "send_command", {"entity_id": entity_id, "command": "start", "params": command}, blocking=True
        )
        return
    if area not in vacuum_areas(hass).get(entity_id, []):
        raise HomeAssistantError(f"{entity_id} does not know the area {area}")
    await hass.services.async_call(
        "vacuum", "clean_area", {"entity_id": entity_id, "cleaning_area_id": [area]}, blocking=True
    )


async def async_setup(hass: HomeAssistant) -> None:
    rooms = hass.data[ROOMS] = VacuumRooms(hass)
    await rooms.async_load()
    websocket_api.async_register_command(hass, ws_areas)
    websocket_api.async_register_command(hass, ws_name)
    websocket_api.async_register_command(hass, ws_clean)

    @callback
    def changed(event: Event) -> None:
        entity_id: str = event.data["entity_id"]
        new = event.data.get("new_state")
        old = event.data.get("old_state")
        if not entity_id.startswith("vacuum.") or new is None or new.state != "cleaning":
            return
        if old is not None and old.state == "cleaning":
            return
        if er.async_get(hass).async_get(entity_id) is None or roomba_client(hass, entity_id) is None:
            return
        rooms.look(entity_id)

        @callback
        def again(_now: Any) -> None:
            rooms.look(entity_id)

        for delay in LOOK_AGAIN:
            async_call_later(hass, delay, again)

    hass.bus.async_listen(EVENT_STATE_CHANGED, changed)


# Like the layout, these work for non-admin logins: wall tablets often use a plain user.
@websocket_api.websocket_command({vol.Required("type"): "hadash/vacuum/areas"})
@callback
def ws_areas(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    rooms: VacuumRooms | None = hass.data.get(ROOMS)
    connection.send_result(msg["id"], {"vacuums": vacuum_areas(hass), "ask": rooms.asks() if rooms is not None else []})


@websocket_api.websocket_command(
    {
        vol.Required("type"): "hadash/vacuum/name",
        vol.Required("entity_id"): str,
        vol.Required("key"): str,
        vol.Required("area_id"): str,
    }
)
@callback
def ws_name(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """The person said which room the robot just cleaned (or that it was not one of the home's rooms)."""
    area = msg["area_id"]
    if area != NOT_A_ROOM and ar.async_get(hass).async_get_area(area) is None:
        connection.send_error(msg["id"], "not_found", "No such room")
        return
    rooms: VacuumRooms = hass.data[ROOMS]
    if not rooms.name(msg["entity_id"], msg["key"], area):
        connection.send_error(msg["id"], "not_found", "The robot did not clean that room lately")
        return
    connection.send_result(msg["id"], {"vacuums": vacuum_areas(hass), "ask": rooms.asks()})


@websocket_api.websocket_command(
    {vol.Required("type"): "hadash/vacuum/clean", vol.Required("entity_id"): str, vol.Required("area_id"): str}
)
@websocket_api.async_response
async def ws_clean(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    try:
        await async_clean(hass, msg["entity_id"], msg["area_id"])
    except HomeAssistantError as err:
        connection.send_error(msg["id"], "failed", str(err))
        return
    connection.send_result(msg["id"], {})


# Clean a room by voice, from any Assist device: "clean the kitchen", "nettoie la cuisine".
SENTENCES = [
    "(clean|vacuum|hoover) [the] {where}",
    "(nettoie|nettoyer|aspire|aspirer) [le |la |les |l']{where}",
    "(sauge|saug|putze|putz|reinige) [den |die |das |im |in der ]{where}",
    "(limpia|aspira) [el |la |los |las ]{where}",
    "stofzuig [de |het ]{where}",
    "maak [de |het ]{where} schoon",
    "stofzuig [in] [de |het ]{where}",
]

# "clean the house": the whole home, as the robot's own start.
WHOLE = {"house", "home", "whole house", "everything", "maison", "toute la maison", "haus", "ganze haus", "casa", "toda la casa", "huis", "het huis", "het hele huis", "hele huis", "alles"}

TEXT = {
    "on_its_way": {
        "en": "The {robot} is on its way to the {room}.",
        "fr": "{robot} part nettoyer : {room}.",
        "de": "{robot} ist unterwegs: {room}.",
        "es": "{robot} va a limpiar: {room}.",
        "nl": "{robot} is onderweg naar {room}.",
    },
    "whole": {
        "en": "The {robot} is cleaning the whole home.",
        "fr": "{robot} nettoie toute la maison.",
        "de": "{robot} reinigt das ganze Zuhause.",
        "es": "{robot} limpia toda la casa.",
        "nl": "{robot} maakt het hele huis schoon.",
    },
    "unknown": {
        "en": "I don't know that room yet. Clean it once from the robot's own app, then tell the wall which room it was.",
        "fr": "Je ne connais pas encore cette pièce. Nettoyez-la une fois depuis l'app du robot, puis dites à l'écran laquelle c'était.",
        "de": "Diesen Raum kenne ich noch nicht. Reinige ihn einmal über die App des Roboters und sag dann am Wanddisplay, welcher Raum es war.",
        "es": "Aún no conozco esa habitación. Límpiala una vez desde la app del robot y luego dile a la pantalla cuál era.",
        "nl": "Ik ken die kamer nog niet. Maak hem één keer schoon vanuit de eigen app van de robot, en vertel de wand dan welke kamer het was.",
    },
    "no_robot": {
        "en": "There is no robot vacuum in this home.",
        "fr": "Il n'y a pas de robot aspirateur dans cette maison.",
        "de": "In diesem Zuhause gibt es keinen Saugroboter.",
        "es": "No hay robot aspirador en esta casa.",
        "nl": "Er is geen robotstofzuiger in dit huis.",
    },
}


def say(key: str, language: str | None, **args: str) -> str:
    lang = (language or "en").split("-")[0].lower()
    return TEXT[key].get(lang, TEXT[key]["en"]).format(**args)


def _plain(value: str) -> str:
    from .voice import plain

    return plain(value)


def find_area(hass: HomeAssistant, said: str, areas: list[str]) -> str | None:
    """The area among these whose name or alias was said: "the kitchen", "kitchen floor" does not count."""
    words = _plain(said)
    reg = ar.async_get(hass)
    for area_id in areas:
        area = reg.async_get_area(area_id)
        if area is None:
            continue
        if words in {_plain(n) for n in [area.name, *(area.aliases or [])]}:
            return area_id
    return None


async def async_voice(hass: HomeAssistant, said: str, language: str | None) -> str:
    vacuums = [s for s in hass.states.async_all("vacuum") if s.state != "unavailable"]
    if not vacuums:
        return say("no_robot", language)
    known = vacuum_areas(hass)
    for vacuum, areas in known.items():
        area_id = find_area(hass, said, areas)
        if area_id is None:
            continue
        await async_clean(hass, vacuum, area_id)
        state = hass.states.get(vacuum)
        area = ar.async_get(hass).async_get_area(area_id)
        robot = state.name if state is not None else vacuum
        return say("on_its_way", language, robot=robot, room=area.name if area else area_id)
    words = _plain(said)
    robot = next((s for s in vacuums if _plain(s.name) == words), None)
    if words in WHOLE or robot is not None or (len(vacuums) == 1 and words in {"robot", "roomba", "vacuum", "floor", "floors"}):
        robot = robot or vacuums[0]
        await hass.services.async_call("vacuum", "start", {"entity_id": robot.entity_id}, blocking=True)
        return say("whole", language, robot=robot.name)
    return say("unknown", language)
