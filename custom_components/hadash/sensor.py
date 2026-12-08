"""The battery and Wi-Fi of each wall tablet, as its wall app reads them (see tablet_entity.py).

Wi-Fi is two sensors: "Wi-Fi signal" in dBm, for charts (one reading every 10 minutes, a 10-minute average), and
"Wi-Fi", the same in plain words (strong, fair, weak, wired). An iPad cannot read its Wi-Fi signal (Apple does not
let apps), so it gets only "Wi-Fi", which says "connected"."""

from __future__ import annotations

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorStateClass
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import PERCENTAGE, SIGNAL_STRENGTH_DECIBELS_MILLIWATT
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import SATELLITES
from .satellite import Satellites, Tablet, wifi_word
from .tablet_entity import TabletEntity, each_tablet


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback) -> None:
    satellites: Satellites = hass.data[SATELLITES]
    each_tablet(hass, entry, satellites, lambda t: make(satellites, t), async_add_entities)


def make(satellites: Satellites, tablet: Tablet) -> list[SensorEntity]:
    out: list[SensorEntity] = [TabletBattery(satellites, tablet), TabletWifi(satellites, tablet)]
    # An iPad has no signal to show: no sensor that would stay unavailable for ever.
    if not tablet.model.lower().startswith("ipad"):
        out.append(TabletWifiSignal(satellites, tablet))
    return out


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


class TabletWifiSignal(TabletEntity, SensorEntity):
    key = "wifi_signal"
    _attr_device_class = SensorDeviceClass.SIGNAL_STRENGTH
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = SIGNAL_STRENGTH_DECIBELS_MILLIWATT
    _attr_icon = "mdi:wifi"

    @property
    def available(self) -> bool:
        return super().available and self._tablet.signal is not None

    @property
    def native_value(self) -> int | None:
        return self._tablet.signal


WIFI_ICONS = {"strong": "mdi:wifi-strength-4", "fair": "mdi:wifi-strength-2", "weak": "mdi:wifi-strength-1-alert", "wired": "mdi:ethernet", "connected": "mdi:wifi"}


class TabletWifi(TabletEntity, SensorEntity):
    key = "wifi"
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = list(WIFI_ICONS)

    @property
    def available(self) -> bool:
        return super().available and self.native_value is not None

    @property
    def native_value(self) -> str | None:
        return wifi_word(self._tablet.network, self._tablet.signal)

    @property
    def icon(self) -> str:
        return WIFI_ICONS.get(self.native_value or "", "mdi:wifi")
