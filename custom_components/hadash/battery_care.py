"""Battery care: a wall tablet that hangs on a charger all day keeps its battery between two levels, by itself.

A tablet at 100 % all day, every day, wears its battery out, and a swollen battery can push the screen out of its
frame. Kiosk apps leave this to an automation the person writes. Here the person only picks the smart plug that
charges the tablet, on the tablet's device in Home Assistant; Dashboard Studio then turns the plug on when the
battery falls to the lower level (30 % unless chosen) and off when it reaches the upper one (80 %).

Careful rules:
1. Only at the two levels. A plug the person turns on or off by hand in between stays as they left it.
2. A tablet that has gone quiet for 10 minutes may have run flat: its plug is turned on, so it can come back.
3. A plug that does not exist, or is unavailable, is left alone.
4. When the plug went on and the tablet still does not charge after 3 minutes, the plug is probably the wrong one:
   the log says so, once.
"""

from __future__ import annotations

import logging
import time
from datetime import timedelta
from typing import TYPE_CHECKING

from homeassistant.const import STATE_OFF, STATE_ON
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.event import async_track_time_interval

if TYPE_CHECKING:
    from .satellite import Satellites, Tablet

_LOGGER = logging.getLogger(__name__)

# A tablet this long out of touch may be flat: its plug goes on.
QUIET_S = 600
# After the plug went on, the tablet should say it charges within this time.
CHARGE_WAIT_S = 180
# The same switch is not sent twice within this time (the plug's state may take a moment to change).
AGAIN_S = 120
CHECK_EVERY = timedelta(minutes=1)


def plug_options(hass: HomeAssistant, tablet_area: str | None = None) -> list[tuple[str, str]]:
    """The switches that can be the charging plug, as (entity id, name): the tablet's own room first, then by name.
    Dashboard Studio's own switches, and settings switches of other devices, are left out."""
    ents = er.async_get(hass)
    devices = dr.async_get(hass)
    found: list[tuple[int, str, str, str]] = []
    for state in hass.states.async_all("switch"):
        entry = ents.async_get(state.entity_id)
        if entry is not None and (entry.platform == "hadash" or entry.entity_category is not None or entry.hidden):
            continue
        area = entry.area_id if entry else None
        if area is None and entry is not None and entry.device_id:
            device = devices.async_get(entry.device_id)
            area = device.area_id if device else None
        name = str(state.attributes.get("friendly_name") or state.entity_id)
        found.append((0 if tablet_area and area == tablet_area else 1, name.casefold(), state.entity_id, name))
    found.sort()
    return [(entity_id, name) for _, _, entity_id, name in found]


class BatteryCare:
    def __init__(self, satellites: Satellites) -> None:
        self.satellites = satellites
        self.hass = satellites.hass
        # Per tablet: the last switch sent ("on" or "off") and when (monotonic seconds).
        self._sent: dict[str, tuple[str, float]] = {}
        # Plugs already named in the log as maybe wrong, so it is said once.
        self._warned: set[tuple[str, str]] = set()

    @callback
    def async_start(self) -> None:
        async_track_time_interval(self.hass, self.check_all, CHECK_EVERY, cancel_on_shutdown=True)

    @callback
    def check_all(self, *_: object) -> None:
        for tablet in list(self.satellites.tablets.values()):
            self.check(tablet)

    @callback
    def check(self, tablet: Tablet) -> None:
        if not tablet.plug or not self.satellites.pro:
            return
        state = self.hass.states.get(tablet.plug)
        if state is None or state.state not in (STATE_ON, STATE_OFF):
            return
        now = time.monotonic()
        want = self.wanted(tablet, state.state == STATE_ON, now)
        if want is None:
            self._look_for_wrong_plug(tablet, state.state == STATE_ON, now)
            return
        last = self._sent.get(tablet.id)
        if last and last[0] == want and now - last[1] < AGAIN_S:
            return
        self._sent[tablet.id] = (want, now)
        _LOGGER.info(
            "Battery care: %s at %s, %s turned %s",
            tablet.name or tablet.id,
            f"{tablet.battery} %" if tablet.battery is not None else "no answer",
            tablet.plug,
            want,
        )
        self.hass.async_create_task(
            self.hass.services.async_call("switch", f"turn_{want}", {"entity_id": tablet.plug}, blocking=False),
            "hadash_battery_care",
        )

    @staticmethod
    def wanted(tablet: Tablet, plug_on: bool, now: float) -> str | None:
        """What the plug should do now: "on", "off", or None to leave it as it is."""
        if not tablet.connected:
            quiet = tablet.gone_at and now - tablet.gone_at >= QUIET_S
            return "on" if quiet and not plug_on else None
        if tablet.battery is None:
            return None
        if tablet.battery <= tablet.care_low and not plug_on:
            return "on"
        if tablet.battery >= tablet.care_high and plug_on:
            return "off"
        return None

    @callback
    def _look_for_wrong_plug(self, tablet: Tablet, plug_on: bool, now: float) -> None:
        last = self._sent.get(tablet.id)
        if not (plug_on and last and last[0] == "on" and tablet.connected and tablet.charging is False):
            return
        if now - last[1] < CHARGE_WAIT_S or (tablet.id, tablet.plug) in self._warned:
            return
        self._warned.add((tablet.id, tablet.plug))
        _LOGGER.warning(
            "Battery care turned on %s, but %s is not charging. Is it the plug that charges this tablet?",
            tablet.plug,
            tablet.name or tablet.id,
        )
