"""Guard mode as Home Assistant's own alarm panel: alarm_control_panel.dashboard_studio_guard_mode.

Automations, the Home Assistant app and other alarm tools see Guard mode the usual way: disarmed, arming (it waits
until everyone has left), armed away, and triggered while a story is open. Arm away turns it on. Disarm needs the
tablet PIN when one is set, else an administrator, so nobody turns it off by voice or from a wall without the PIN.
"""

from __future__ import annotations

from typing import Any

from homeassistant.components.alarm_control_panel import (
    AlarmControlPanelEntity,
    AlarmControlPanelEntityFeature,
    AlarmControlPanelState,
    CodeFormat,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .guard import GUARD, Guard
from .tablet_lock import KEY as LOCK_KEY

STATES = {
    "disarmed": AlarmControlPanelState.DISARMED,
    "arming": AlarmControlPanelState.ARMING,
    "armed_away": AlarmControlPanelState.ARMED_AWAY,
    "triggered": AlarmControlPanelState.TRIGGERED,
}


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback) -> None:
    if GUARD in hass.data:
        async_add_entities([GuardPanel(hass, hass.data[GUARD])])


class GuardPanel(AlarmControlPanelEntity):
    _attr_has_entity_name = False
    _attr_name = "Dashboard Studio guard mode"
    _attr_unique_id = "guard_mode"
    _attr_should_poll = False
    _attr_icon = "mdi:shield-home-outline"
    _attr_supported_features = AlarmControlPanelEntityFeature.ARM_AWAY
    _attr_code_arm_required = False

    def __init__(self, hass: HomeAssistant, guard: Guard) -> None:
        self.hass = hass
        self.guard = guard

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(self.guard.listen(self.async_write_ha_state))

    def _lock(self) -> Any:
        return self.hass.data.get(LOCK_KEY)

    @property
    def alarm_state(self) -> AlarmControlPanelState:
        return STATES[self.guard.panel_state()]

    @property
    def code_format(self) -> CodeFormat | None:
        lock = self._lock()
        return CodeFormat.NUMBER if lock is not None and lock.has_pin else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        story = self.guard.story
        return {
            "set_up": self.guard.cfg["on"],
            "story": [f"{x.text}" for x in story.lines] if story and story.title else [],
        }

    async def async_alarm_arm_away(self, code: str | None = None) -> None:
        r = self.guard.arm("panel", "Home Assistant")
        if r.get("error") == "off":
            raise HomeAssistantError("Guard mode is off in Dashboard Studio. Turn it on in the studio first.")
        if r.get("error"):
            raise HomeAssistantError("Guard mode has no tablets or sensors to watch with yet.")

    async def async_alarm_disarm(self, code: str | None = None) -> None:
        lock = self._lock()
        if lock is not None and lock.has_pin:
            if not lock.check(code or "", "alarm_panel", always=True).get("ok"):
                raise HomeAssistantError("That PIN is not right.")
        else:
            user = await self.hass.auth.async_get_user(self._context.user_id) if self._context and self._context.user_id else None
            if user is not None and not user.is_admin:
                raise HomeAssistantError("Only an administrator can turn Guard mode off.")
        self.guard.disarm("panel", "Home Assistant")
