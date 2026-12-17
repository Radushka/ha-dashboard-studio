"""Two buttons on each wall tablet's device: reload its page, and wake its screen (see tablet_entity.py)."""

from __future__ import annotations

from homeassistant.components.button import ButtonEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import SATELLITES
from .satellite import Satellites
from .tablet_entity import TabletEntity, each_tablet


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback) -> None:
    satellites: Satellites = hass.data[SATELLITES]
    each_tablet(hass, entry, satellites, lambda t: [ReloadButton(satellites, t), WakeButton(satellites, t)], async_add_entities)


class TabletButton(TabletEntity, ButtonEntity):
    action = ""

    async def async_press(self) -> None:
        try:
            if not await self._satellites.reach(self._tablet, f"the {self.action} button"):
                return
            self._satellites.command(self._tablet, self.action)
        except ConnectionError as err:
            raise HomeAssistantError(str(err)) from err


class ReloadButton(TabletButton):
    """Loads the dashboard again, as a fresh start: the same as pulling down to refresh."""

    key = "reload"
    action = "reload"


class WakeButton(TabletButton):
    """Wakes a resting or dark screen and ends the screensaver, as if someone walked up."""

    key = "wake"
    action = "wake"
