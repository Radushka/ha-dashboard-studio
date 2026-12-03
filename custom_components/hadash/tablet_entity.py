"""What each wall tablet's device shows besides voice: its battery, whether it charges, two buttons (reload the
page, wake the screen), and battery care (the plug that charges it, and the band it keeps the battery in).

The wall apps on the iPad and the Fire tablets read their battery and tell Dashboard Studio (satellite.py,
"hadash/satellite/power"), so no other kiosk app or integration is needed for it.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import Entity

from .assist_satellite import device_info
from .const import PRO
from .satellite import SIGNAL_NEW, Satellites, Tablet, signal_power, signal_seen


class TabletEntity(Entity):
    """One thing on a tablet's device. It is there while the tablet is connected (and on a Pro plan)."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    key = ""

    def __init__(self, satellites: Satellites, tablet: Tablet) -> None:
        self._satellites = satellites
        self._tablet = tablet
        self._attr_unique_id = f"{tablet.id}-{self.key}"
        self._attr_translation_key = self.key
        self._attr_device_info = device_info(tablet)

    @property
    def available(self) -> bool:
        return self._tablet.connected and self._satellites.pro

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        for signal in (signal_seen(self._tablet.id), signal_power(self._tablet.id)):
            self.async_on_remove(async_dispatcher_connect(self.hass, signal, self.async_write_ha_state))
        self.async_on_remove(self.hass.data[PRO].async_listen(lambda *_: self.async_write_ha_state()))


class CareEntity(TabletEntity):
    """A battery care setting: it can be changed while the tablet is away, since the plug keeps working."""

    @property
    def available(self) -> bool:
        return self._satellites.pro


@callback
def each_tablet(
    hass: HomeAssistant,
    entry: ConfigEntry,
    satellites: Satellites,
    make: Callable[[Tablet], list[Any]],
    add: Callable[[list[Any]], None],
) -> None:
    """Adds make(tablet) for each tablet known now, and for each new one."""
    @callback
    def new(tablet: Tablet) -> None:
        add(make(tablet))

    for tablet in list(satellites.tablets.values()):
        new(tablet)
    entry.async_on_unload(async_dispatcher_connect(hass, SIGNAL_NEW, new))
