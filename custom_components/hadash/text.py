"""The guest's name of each Guest room screen, as a Home Assistant text entity (guest_room_entities.py)."""

from __future__ import annotations

from typing import Any

from homeassistant.components.text import TextEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .guest_room_entities import GuestRoomEntity, add_guest_rooms


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback) -> None:
    add_guest_rooms(hass, entry, async_add_entities, GuestName)


class GuestName(GuestRoomEntity, TextEntity):
    """Empty: the date line says just "Welcome"."""

    key = "name"
    _attr_name = "Guest name"
    _attr_icon = "mdi:account-heart-outline"
    _attr_native_max = 40

    @property
    def native_value(self) -> str:
        return str(self.room.get("name") or "")

    async def async_set_value(self, value: str) -> None:
        name = value.strip()[:40]

        def set_name(room: dict[str, Any]) -> bool:
            if (room.get("name") or "") == name:
                return False
            if name:
                room["name"] = name
            else:
                room.pop("name", None)
            return True

        await self._change(set_name)
