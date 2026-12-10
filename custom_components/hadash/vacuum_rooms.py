"""Clean this room (free): which rooms each robot vacuum can clean on its own.

Home Assistant (2026.x) lets a vacuum clean an area: the person matches the robot's map rooms to the home's areas
once, in the vacuum's settings, and the action vacuum.clean_area does the rest. That match sits in the entity
registry, which a wall tablet with a plain login cannot read; this tells the tablets which areas each vacuum knows,
so a room's page can offer "Clean this room" only where it works.
"""

from __future__ import annotations

from typing import Any

import voluptuous as vol

from homeassistant.components import websocket_api
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er

CLEAN_AREA = 16384


def vacuum_areas(hass: HomeAssistant) -> dict[str, list[str]]:
    """{vacuum entity_id: [area ids it can clean]} for the vacuums that can clean an area and have their rooms matched."""
    out: dict[str, list[str]] = {}
    reg = er.async_get(hass)
    for entry in reg.entities.values():
        if entry.domain != "vacuum" or entry.disabled_by:
            continue
        state = hass.states.get(entry.entity_id)
        if state is None or not int(state.attributes.get("supported_features") or 0) & CLEAN_AREA:
            continue
        mapping = (entry.options.get("vacuum") or {}).get("area_mapping") or {}
        areas = [area for area, segments in mapping.items() if segments]
        if areas:
            out[entry.entity_id] = areas
    return out


async def async_setup(hass: HomeAssistant) -> None:
    websocket_api.async_register_command(hass, ws_areas)


# Like the layout, this works for non-admin logins: wall tablets often use a plain user.
@websocket_api.websocket_command({vol.Required("type"): "hadash/vacuum/areas"})
@callback
def ws_areas(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    connection.send_result(msg["id"], {"vacuums": vacuum_areas(hass)})
