"""Screen brightness by voice on every screen (free): "brightness 40 on all screens", "darker everywhere".

The setting itself lives in the layout (theme.brightness for the house, brightness for one screen) and is published
like any other. This part only carries a level said by voice from one screen to all the others: wall tablets, iPads
and Studio TV. The last one is kept in memory, so a screen that starts later still shows it. A restart forgets it,
and every screen goes back to the Studio's setting. share None: back to the Studio's setting.
"""

from __future__ import annotations

import time
from typing import Any

import voluptuous as vol

from homeassistant.components import websocket_api
from homeassistant.core import HomeAssistant, callback

EVENT = "hadash_brightness"
KEY = "hadash_brightness_said"


def _share(v: Any) -> float | None:
    if v is None:
        return None
    return round(max(0.01, min(1.0, float(v))), 2)


@websocket_api.websocket_command(
    {vol.Required("type"): "hadash/brightness/set", vol.Optional("share"): vol.Any(None, vol.Coerce(float))}
)
@callback
def ws_set(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """One screen heard "... on all screens": every screen takes the level at once."""
    said = {"share": _share(msg.get("share")), "at": int(time.time() * 1000)}
    hass.data[KEY] = said
    hass.bus.async_fire(EVENT, said)
    connection.send_result(msg["id"], said)


@websocket_api.websocket_command({vol.Required("type"): "hadash/brightness/subscribe"})
@callback
def ws_subscribe(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """The last level said for all screens (when there is one), then each new one as it is said (live)."""

    @callback
    def forward(event: Any) -> None:
        connection.send_message(websocket_api.event_message(msg["id"], {**event.data, "live": True}))

    connection.subscriptions[msg["id"]] = hass.bus.async_listen(EVENT, forward)
    connection.send_result(msg["id"])
    last = hass.data.get(KEY)
    if last:
        connection.send_message(websocket_api.event_message(msg["id"], {**last, "live": False}))


@callback
def async_register(hass: HomeAssistant) -> None:
    websocket_api.async_register_command(hass, ws_set)
    websocket_api.async_register_command(hass, ws_subscribe)
