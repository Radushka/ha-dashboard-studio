"""Battery care's band on each wall tablet's device: the plug goes on at "Charge from" and off at "Charge up to"
(see battery_care.py)."""

from __future__ import annotations

from homeassistant.components.number import NumberEntity, NumberMode
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import PERCENTAGE, EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import SATELLITES
from .satellite import Satellites
from .tablet_entity import CareEntity, each_tablet


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback) -> None:
    satellites: Satellites = hass.data[SATELLITES]
    each_tablet(hass, entry, satellites, lambda t: [ChargeFrom(satellites, t), ChargeTo(satellites, t)], async_add_entities)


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
