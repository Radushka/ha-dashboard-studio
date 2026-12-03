"""The two voice settings of each wall tablet, as with other Assist devices: which assistant, and how long a pause
ends a sentence. Home Assistant's own select entities, so they look and work the same as everywhere else.
Also battery care's "Charging plug": the smart plug that charges the tablet (see battery_care.py)."""

from __future__ import annotations

from homeassistant.components.assist_pipeline.select import (
    AssistPipelineSelect,
    VadSensitivitySelect,
)
from homeassistant.components.select import SelectEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .assist_satellite import device_info
from .battery_care import plug_options
from .const import DOMAIN, SATELLITES
from .satellite import SIGNAL_NEW, Satellites, Tablet
from .tablet_entity import CareEntity

# The choice "no plug": battery care is off.
NO_PLUG = "none"


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback) -> None:
    satellites: Satellites = hass.data[SATELLITES]

    @callback
    def add(tablet: Tablet) -> None:
        pipeline = AssistPipelineSelect(hass, DOMAIN, tablet.id)
        pause = VadSensitivitySelect(hass, tablet.id)
        for select in (pipeline, pause):
            select._attr_device_info = device_info(tablet)
            select._attr_has_entity_name = True
        async_add_entities([pipeline, pause, ChargingPlug(satellites, tablet)])

    for tablet in list(satellites.tablets.values()):
        add(tablet)
    entry.async_on_unload(async_dispatcher_connect(hass, SIGNAL_NEW, add))


class ChargingPlug(CareEntity, SelectEntity):
    """The switch that charges the tablet. Its room's switches come first; "None" turns battery care off."""

    key = "charging_plug"
    _attr_entity_category = EntityCategory.CONFIG

    def _choices(self) -> list[tuple[str, str]]:
        device_id = self._satellites.device_id(self._tablet)
        device = dr.async_get(self.hass).async_get(device_id) if device_id else None
        found = plug_options(self.hass, device.area_id if device else None)
        # Two switches with the same name: the entity id tells them apart.
        seen: dict[str, int] = {}
        for _, name in found:
            seen[name] = seen.get(name, 0) + 1
        choices = [(e, f"{n} ({e})" if seen[n] > 1 else n) for e, n in found]
        if self._tablet.plug and all(e != self._tablet.plug for e, _ in choices):
            # A chosen plug that is gone or renamed stays visible, so the choice is not lost without a word.
            choices.insert(0, (self._tablet.plug, self._tablet.plug))
        return choices

    @property
    def options(self) -> list[str]:
        return [NO_PLUG, *(name for _, name in self._choices())]

    @property
    def current_option(self) -> str:
        if not self._tablet.plug:
            return NO_PLUG
        return next((name for e, name in self._choices() if e == self._tablet.plug), self._tablet.plug)

    async def async_select_option(self, option: str) -> None:
        plug = "" if option == NO_PLUG else next((e for e, name in self._choices() if name == option), "")
        self._satellites.set_care(self._tablet, plug=plug)
