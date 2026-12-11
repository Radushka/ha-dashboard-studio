"""Each "Remember this" memory as a real Home Assistant scene, in its room (see remember.py).

So a memory shows on Room cards and the Scenes card, works in automations and scripts, and reaches Apple Home
through the HomeKit bridge, with no setup. Turning the scene on is the same as saying its name: the room glides
back, and Undo stays for a minute on the Remember tile.
"""

from __future__ import annotations

from typing import Any

from homeassistant.components.scene import Scene
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .remember import REMEMBER, Remember


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback) -> None:
    remember: Remember | None = hass.data.get(REMEMBER)
    if remember is None:
        return
    shown: dict[str, MemoryScene] = {}

    @callback
    def sync() -> None:
        new = [MemoryScene(remember, m["id"]) for m in remember.memories.values() if m["id"] not in shown]
        for scene in new:
            shown[scene.memory_id] = scene
        if new:
            async_add_entities(new)
        reg = er.async_get(hass)
        for memory_id in [k for k in shown if k not in remember.memories]:
            scene = shown.pop(memory_id)
            if scene.entity_id and reg.async_get(scene.entity_id):
                reg.async_remove(scene.entity_id)
            elif scene.hass is not None:
                hass.async_create_task(scene.async_remove())
        for scene in shown.values():
            if scene.hass is not None and scene.entity_id:
                scene.async_write_ha_state()

    remember.on_change.append(sync)
    entry.async_on_unload(lambda: remember.on_change.remove(sync) if sync in remember.on_change else None)
    sync()


class MemoryScene(Scene):
    """One memory. Its name is the memory's own name; renamed in the tile, it follows."""

    _attr_should_poll = False
    _attr_icon = "mdi:heart-box-outline"

    def __init__(self, remember: Remember, memory_id: str) -> None:
        self._remember = remember
        self.memory_id = memory_id
        self._attr_unique_id = f"remember_{memory_id}"

    @property
    def name(self) -> str | None:
        memory = self._remember.memories.get(self.memory_id)
        return memory["name"] if memory else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        memory = self._remember.memories.get(self.memory_id) or {}
        return {"remembered_by": "Dashboard Studio", "entity_id": sorted(memory.get("devices", {}))}

    async def async_added_to_hass(self) -> None:
        # The memory's room, once: the person may move the scene to another room later, and that stays.
        memory = self._remember.memories.get(self.memory_id) or {}
        area = memory.get("area")
        reg = er.async_get(self.hass)
        entry = reg.async_get(self.entity_id)
        if area and entry is not None and not entry.area_id and not (entry.options.get("hadash") or {}).get("placed"):
            reg.async_update_entity(self.entity_id, area_id=area)
            reg.async_update_entity_options(self.entity_id, "hadash", {"placed": True})

    async def async_activate(self, **kwargs: Any) -> None:
        await self._remember.recall(self.memory_id, self._context)
