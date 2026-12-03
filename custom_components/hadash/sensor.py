"""The battery of each wall tablet, as its wall app reads it (see tablet_entity.py)."""

from __future__ import annotations

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorStateClass
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import PERCENTAGE
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import SATELLITES
from .satellite import Satellites
from .tablet_entity import TabletEntity, each_tablet


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback) -> None:
    satellites: Satellites = hass.data[SATELLITES]
    each_tablet(hass, entry, satellites, lambda t: [TabletBattery(satellites, t)], async_add_entities)


class TabletBattery(TabletEntity, SensorEntity):
    key = "battery"
    _attr_device_class = SensorDeviceClass.BATTERY
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = PERCENTAGE

    @property
    def available(self) -> bool:
        return super().available and self._tablet.battery is not None

    @property
    def native_value(self) -> int | None:
        return self._tablet.battery
