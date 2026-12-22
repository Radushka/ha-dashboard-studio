"""The last day of the stay of each Guest room screen, as a Home Assistant date entity (guest_room_entities.py).
That day at checkout time the host's phone asks if the guest has left (guest_room.py)."""

from __future__ import annotations

from datetime import date
from typing import Any

from homeassistant.components.date import DateEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .guest_room import _day
from .guest_room_entities import GuestRoomEntity, add_guest_rooms


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback) -> None:
    add_guest_rooms(hass, entry, async_add_entities, LastDay)


class LastDay(GuestRoomEntity, DateEntity):
    """Unknown when no last day is set: the phones then never ask."""

    key = "last_day"
    _attr_name = "Last day"
    _attr_icon = "mdi:calendar-end"

    @property
    def native_value(self) -> date | None:
        return _day(self.room.get("lastDay"))

    async def async_set_value(self, value: date) -> None:
        day = value.isoformat()

        def set_day(room: dict[str, Any]) -> bool:
            if room.get("lastDay") == day:
                return False
            room["lastDay"] = day
            return True

        await self._change(set_day)
