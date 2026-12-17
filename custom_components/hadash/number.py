"""Numbers on each wall tablet's device: its Volume, and battery care's band (the plug goes on at "Charge from" and
off at "Charge up to", see battery_care.py)."""

from __future__ import annotations

from homeassistant.components.number import NumberEntity, NumberMode
from homeassistant.exceptions import HomeAssistantError
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import PERCENTAGE, EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import SATELLITES
from .satellite import Satellites
from .tablet_entity import CareEntity, TabletEntity, each_tablet


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback) -> None:
    satellites: Satellites = hass.data[SATELLITES]
    each_tablet(hass, entry, satellites, lambda t: [Volume(satellites, t), ChargeFrom(satellites, t), ChargeTo(satellites, t)], async_add_entities)


class CareLevel(CareEntity, NumberEntity):
    _attr_entity_category = EntityCategory.CONFIG
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_native_step = 5
    _attr_mode = NumberMode.BOX


class ChargeFrom(CareLevel):
    key = "charge_from"
    _attr_native_min_value = 5
    _attr_native_max_value = 90

    @property
    def native_value(self) -> int:
        return self._tablet.care_low

    async def async_set_native_value(self, value: float) -> None:
        self._satellites.set_care(self._tablet, low=round(value))


class ChargeTo(CareLevel):
    key = "charge_to"
    _attr_native_min_value = 20
    _attr_native_max_value = 100

    @property
    def native_value(self) -> int:
        return self._tablet.care_high

    async def async_set_native_value(self, value: float) -> None:
        self._satellites.set_care(self._tablet, high=round(value))


class Volume(TabletEntity, NumberEntity):
    """How loud the tablet plays, 0 to 100, so an automation can raise it before an announcement and put it back
    after (Martin, 9 Dec 2026). A Fire tablet sets its own media volume. An iPad does not let apps change its
    volume: there it is how loud our app plays its voice, announcements, intercom and chimes, up to the iPad's own
    volume."""

    key = "volume"
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_native_min_value = 0
    _attr_native_max_value = 100
    _attr_native_step = 1
    _attr_mode = NumberMode.SLIDER

    @property
    def native_value(self) -> int | None:
        return self._tablet.volume

    async def async_set_native_value(self, value: float) -> None:
        try:
            if not await self._satellites.reach(self._tablet, "a volume change"):
                return
            self._satellites.set_volume(self._tablet, round(value))
        except ConnectionError as err:
            raise HomeAssistantError(str(err)) from err
