"""Studio Helper: rooms and names. Rename devices, move them to rooms, and tidy names, as one change with Undo.

Only the name people see and the room change. The entity id never changes, so no automation, script or
dashboard breaks. A room that does not exist yet is made; Undo removes it again when nothing else uses it.
"""

from __future__ import annotations

from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from .helper import HelperProblem

MAX_MOVES = 40


def _area_named(hass: HomeAssistant, name: str) -> ar.AreaEntry | None:
    areas = ar.async_get(hass)
    want = name.strip().lower()
    return next((a for a in areas.async_list_areas() if a.name.lower() == want or a.id == name), None)


def room_of(hass: HomeAssistant, entry: er.RegistryEntry) -> str | None:
    area_id = entry.area_id
    if area_id is None and entry.device_id and (device := dr.async_get(hass).async_get(entry.device_id)):
        area_id = device.area_id
    area = ar.async_get(hass).async_get_area(area_id) if area_id else None
    return area.name if area else None


def rooms(hass: HomeAssistant, room: str | None) -> dict[str, Any]:
    """The rooms with their devices, and the devices in no room. room (optional): only that room."""
    registry = er.async_get(hass)
    out: dict[str, list[dict[str, Any]]] = {}
    for entry in registry.entities.values():
        if entry.disabled_by or entry.hidden_by or entry.entity_category:
            continue
        state = hass.states.get(entry.entity_id)
        if state is None:
            continue
        where = room_of(hass, entry) or "No room"
        if room and where.lower() != room.lower():
            continue
        out.setdefault(where, []).append({"entity_id": entry.entity_id, "name": state.name})
    if room and not out:
        return {"error": f"No room called {room}, or nothing is in it.",
                "rooms": [a.name for a in ar.async_get(hass).async_list_areas()]}
    return {"rooms": {k: v[:60] for k, v in sorted(out.items())},
            "all_rooms": [a.name for a in ar.async_get(hass).async_list_areas()]}


def check_moves(hass: HomeAssistant, moves: Any) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str]]:
    """(the moves, cleaned; how each device is now; plain lines of what changes). Raises HelperProblem."""
    if not isinstance(moves, list) or not moves:
        raise HelperProblem("Give a list of devices: [{entity_id, name (optional), room (optional)}].")
    if len(moves) > MAX_MOVES:
        raise HelperProblem(f"At most {MAX_MOVES} devices at once. Split it in parts.")
    registry = er.async_get(hass)
    clean, old, lines = [], [], []
    for move in moves:
        eid = move.get("entity_id") if isinstance(move, dict) else None
        entry = registry.async_get(eid) if isinstance(eid, str) else None
        if entry is None:
            if isinstance(eid, str) and hass.states.get(eid) is not None:
                raise HelperProblem(f"{eid} cannot be renamed or moved: it has no unique id in Home Assistant.")
            raise HelperProblem(f"{eid} does not exist. Find the real id with home_rooms or home_find.")
        state = hass.states.get(eid)
        shown = state.name if state else (entry.name or entry.original_name or eid)
        name = move.get("name")
        room = move.get("room")
        if name is not None and (not isinstance(name, str) or not name.strip()):
            raise HelperProblem(f"Give {shown} a real name.")
        if name is None and room is None:
            continue
        if room is not None and (not isinstance(room, str) or not room.strip()):
            raise HelperProblem("A room needs a name.")
        clean.append({"entity_id": eid, "name": name.strip() if name else None, "room": room.strip() if room else None})
        device = _main_device(hass, entry)
        old.append({"entity_id": eid, "name": entry.name, "area_id": entry.area_id,
                    "device_id": device.id if device else None, "device_name": device.name_by_user if device else None})
        parts = []
        if name and name.strip() != shown:
            parts.append(f"{shown} is called {name.strip()}")
        if room and (room_of(hass, entry) or "").lower() != room.strip().lower():
            new_room = "" if _area_named(hass, room) else " (a new room)"
            parts.append(f"{name.strip() if name else shown} moves to {room.strip()}{new_room}")
        lines.extend(parts)
    if not lines:
        raise HelperProblem("Nothing changes: the names and rooms are already like that.")
    return clean, old, lines


def _main_device(hass: HomeAssistant, entry: er.RegistryEntry) -> dr.DeviceEntry | None:
    """The device, when this entity is its main one: its name is the device's name ("Bed Light"), so a new name
    goes on the device. Naming the entity instead would show "Bed Light Reading lamp"."""
    if not entry.device_id or not entry.has_entity_name or entry.original_name:
        return None
    return dr.async_get(hass).async_get(entry.device_id)


def _entity_name(hass: HomeAssistant, entry: er.RegistryEntry, name: str) -> str:
    """An entity whose name is shown after its device's name gets only the part after it."""
    device = dr.async_get(hass).async_get(entry.device_id) if entry.device_id and entry.has_entity_name else None
    prefix = (device.name_by_user or device.name or "") if device else ""
    if prefix and name.lower().startswith(prefix.lower() + " "):
        return name[len(prefix) + 1:]
    return name


def apply_moves(hass: HomeAssistant, moves: list[dict[str, Any]]) -> list[str]:
    """Does the moves. Returns the ids of the rooms it had to make."""
    registry = er.async_get(hass)
    areas = ar.async_get(hass)
    made: list[str] = []
    for move in moves:
        changes: dict[str, Any] = {}
        entry = registry.async_get(move["entity_id"])
        if entry is None:
            continue
        if move.get("name"):
            if (device := _main_device(hass, entry)) is not None:
                dr.async_get(hass).async_update_device(device.id, name_by_user=move["name"])
            else:
                changes["name"] = _entity_name(hass, entry, move["name"])
        if move.get("room"):
            area = _area_named(hass, move["room"])
            if area is None:
                area = areas.async_create(move["room"])
                made.append(area.id)
            changes["area_id"] = area.id
        if changes:
            registry.async_update_entity(move["entity_id"], **changes)
    return made


def undo_moves(hass: HomeAssistant, old: list[dict[str, Any]], made: list[str]) -> None:
    registry = er.async_get(hass)
    areas = ar.async_get(hass)
    for item in old:
        if registry.async_get(item["entity_id"]):
            area_id = item.get("area_id")
            if area_id and areas.async_get_area(area_id) is None:
                area_id = None
            registry.async_update_entity(item["entity_id"], name=item.get("name"), area_id=area_id)
        if item.get("device_id") and (device := dr.async_get(hass).async_get(item["device_id"])):
            dr.async_get(hass).async_update_device(device.id, name_by_user=item.get("device_name"))
    devices = dr.async_get(hass)
    for area_id in made:
        used = bool(er.async_entries_for_area(registry, area_id) or dr.async_entries_for_area(devices, area_id))
        if not used and areas.async_get_area(area_id):
            areas.async_delete(area_id)
