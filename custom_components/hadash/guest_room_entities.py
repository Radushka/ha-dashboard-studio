"""Guest room in Home Assistant: each screen set up for Guest room gets its own device with three entities, so the
Home Assistant app, any card and any automation can run the stay without the studio or the tablet:

- switch "<screen> Guest room": Guest room on or off on that screen.
- text "<screen> Guest room Guest name": the name in "Welcome, Sophie".
- date "<screen> Guest room Last day": the last day of the stay (guest_room.py asks the host that day).

They read and write the published layout (screens[].layout.guestRoom), so the studio, the tablet and these
entities always agree. A screen appears here once Guest room was set up for it in the studio.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import Entity

from .const import DOMAIN
from .guest_room import GUEST_ROOM, GuestRoom

BY = "Home Assistant"


def add_guest_rooms(hass: HomeAssistant, entry: ConfigEntry, add: Callable[[list[Any]], None], make: Callable[[GuestRoom, str, str], Any]) -> None:
    """Add one entity per Guest room screen now, and for new ones on each publish."""
    rooms: GuestRoom | None = hass.data.get(GUEST_ROOM)
    if rooms is None:
        return
    seen: set[str] = set()

    @callback
    def check(_data: Any = None) -> None:
        new = [x for x in rooms.rooms() if x["id"] not in seen]
        seen.update(x["id"] for x in new)
        if new:
            add([make(rooms, x["id"], x["name"]) for x in new])

    check()
    entry.async_on_unload(hass.data[DOMAIN].async_listen(check))


class GuestRoomEntity(Entity):
    _attr_has_entity_name = True
    _attr_should_poll = False
    key = ""

    def __init__(self, rooms: GuestRoom, screen_id: str, screen_name: str) -> None:
        self._rooms = rooms
        self._screen = screen_id
        self._attr_unique_id = f"guest_room_{screen_id}_{self.key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, f"guest_room_{screen_id}")},
            name=f"{screen_name} Guest room",
            manufacturer="Dashboard Studio",
            model="Guest room",
        )

    @property
    def room(self) -> dict[str, Any]:
        return self._rooms.room_of(self._screen) or {}

    @property
    def available(self) -> bool:
        # The screen was removed, or Guest room was taken off it in the studio.
        return self._rooms.room_of(self._screen) is not None

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(self.hass.data[DOMAIN].async_listen(lambda _data: self.async_write_ha_state()))

    async def _change(self, fn: Callable[[dict[str, Any]], bool]) -> None:
        await self._rooms.change(self._screen, fn, BY)
