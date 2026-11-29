"""Doorbell opens Studio TV: when someone rings, an Apple TV that is on shows the door camera live.

An option of the TV card ("Doorbell opens Studio TV", off unless it is turned on), for a TV card whose player is an
Apple TV in Home Assistant (the apple_tv integration). On a ring (the same rule as Home replay and the tablets'
doorbell moment), Home Assistant asks that Apple TV to open studiotv://camera?entity=<the door camera>: Studio TV
comes up with the camera live, and Menu on the remote goes back to what was on.

An Apple TV that is off or asleep is left alone: a ring never wakes a TV or a projector.
"""

from __future__ import annotations

import logging
import time
from typing import Any
from urllib.parse import quote

from homeassistant.const import EVENT_STATE_CHANGED
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers import entity_registry as er

from .const import DOMAIN
from .replay import REPLAY, moment_of

_LOGGER = logging.getLogger(__name__)

DOOR_TV = "hadash_door_tv"
# One visit rings once for the TV, however many times the button is pressed.
SAME_VISIT = 60
ASLEEP = {"off", "standby", "unavailable", "unknown"}


def door_tvs(layout: dict[str, Any] | None) -> list[str]:
    """The Apple TVs that open the door camera: TV cards with doorTV on, on any screen of the published layout."""
    out: list[str] = []
    if not isinstance(layout, dict):
        return out
    layouts = [layout] + [s.get("layout") for s in layout.get("screens") or [] if isinstance(s, dict)]
    for lay in layouts:
        for w in (lay or {}).get("widgets") or []:
            if not isinstance(w, dict) or w.get("type") != "tv" or w.get("doorTV") is not True:
                continue
            entity = str(w.get("entity", ""))
            if entity.startswith("media_player.") and entity not in out:
                out.append(entity)
    return out


def studio_tv_link(camera: str) -> str:
    """The link that opens a camera live in Studio TV."""
    return f"studiotv://camera?entity={quote(camera, safe='._')}"


class DoorTV:
    """Opens the door camera on the chosen Apple TVs when someone rings."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self._last: dict[str, float] = {}

    @callback
    def async_start(self) -> None:
        self.hass.bus.async_listen(EVENT_STATE_CHANGED, self._changed)

    def is_apple_tv(self, entity_id: str) -> bool:
        entry = er.async_get(self.hass).async_get(entity_id)
        return entry is not None and entry.platform == "apple_tv"

    def awake(self, entity_id: str) -> bool:
        state = self.hass.states.get(entity_id)
        return state is not None and state.state not in ASLEEP

    @callback
    def _changed(self, event: Event) -> None:
        entity_id: str = event.data["entity_id"]
        if not entity_id.startswith(("event.", "binary_sensor.")):
            return
        if moment_of(event.data.get("old_state"), event.data.get("new_state")) != "ring":
            return
        store = self.hass.data.get(DOMAIN)
        tvs = door_tvs(store.layout if store else None)
        if not tvs:
            return
        now = time.time()
        if now - self._last.get(entity_id, 0) < SAME_VISIT:
            return
        self._last[entity_id] = now
        replay = self.hass.data.get(REPLAY)
        camera = replay.camera_for(entity_id) if replay else None
        if not camera:
            return
        for tv in tvs:
            if not self.is_apple_tv(tv) or not self.awake(tv):
                continue
            self.hass.async_create_task(self._open(tv, camera))

    async def _open(self, tv: str, camera: str) -> None:
        try:
            await self.hass.services.async_call(
                "media_player",
                "play_media",
                {"entity_id": tv, "media_content_type": "app", "media_content_id": studio_tv_link(camera)},
                blocking=True,
            )
        except Exception as err:  # noqa: BLE001 (an Apple TV that does not answer is not an error of ours)
            _LOGGER.debug("Doorbell opens Studio TV: %s did not open %s: %s", tv, camera, err)


async def async_setup(hass: HomeAssistant) -> None:
    hass.data[DOOR_TV] = DoorTV(hass)
    hass.data[DOOR_TV].async_start()
