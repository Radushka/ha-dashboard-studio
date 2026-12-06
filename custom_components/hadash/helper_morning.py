"""Studio Helper's Morning fix list.

Every morning at 7 (and when the person presses Check now), the helper looks for things it can really fix in the
automations and scenes it may change, and gets each fix ready. Nothing changes until an administrator presses
Approve in Dashboard Studio's Changes tab, and every fix has Undo, like any change.

It looks for:
1. A device that is gone from Home Assistant but is still named in an automation or a scene. When the same device
   came back under a new name (light.porch became light.porch_2 after a new pairing), the fix swaps it in.
2. A scene that names a gone device with nothing to swap in: the fix takes that device out of the scene.
3. Two automations that do exactly the same thing: the fix removes the copy.
Things it cannot fix by itself (an automation Home Assistant could not load, a gone device with no clear
replacement in an automation) are listed as notes, so the person can ask about them.

This is no health report: it only lists what it can fix, or what breaks an automation or a scene. It uses no AI,
so it costs nothing to run.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import timedelta
import json
import logging
import re
from typing import Any

from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import async_call_later, async_track_time_change

from .helper import Actor, HelperProblem, HelperStore, _now, entities_in, names_of

_LOGGER = logging.getLogger(__name__)

MORNING_HOUR = 7
STARTUP_DELAY = 600  # seconds after Home Assistant starts: every integration has its devices by then
MAX_FIXES = 12
MAX_NOTES = 8
SYSTEM = Actor("Morning fix list", True, None)
NUMBERED = re.compile(r"^(.*?)(?:_\d+)?$")


def _gone(hass: HomeAssistant, registry: er.EntityRegistry, eid: str) -> bool:
    return hass.states.get(eid) is None and registry.async_get(eid) is None


def replacement(hass: HomeAssistant, eid: str) -> str | None:
    """The one device that is clearly the same one under a new id: light.porch -> light.porch_2 (or back)."""
    domain, obj = eid.split(".", 1)
    stem = NUMBERED.match(obj).group(1)  # type: ignore[union-attr]
    found = [
        s.entity_id for s in hass.states.async_all(domain)
        if s.entity_id != eid and NUMBERED.match(s.entity_id.split(".", 1)[1]).group(1) == stem  # type: ignore[union-attr]
        and s.state not in ("unavailable",)
    ]
    return found[0] if len(found) == 1 else None


def swap(node: Any, old: str, new: str) -> Any:
    """The same setup with one entity id swapped, wherever it is named (lists, "a, b" strings, scene keys)."""
    if isinstance(node, dict):
        return {(new if k == old else k): swap(v, old, new) for k, v in node.items()}
    if isinstance(node, list):
        return [swap(v, old, new) for v in node]
    if isinstance(node, str):
        if node == old:
            return new
        if "," in node and old in [p.strip() for p in node.split(",")]:
            return ", ".join(new if p.strip() == old else p.strip() for p in node.split(","))
    return node


def _same(config: dict[str, Any]) -> str:
    """What an automation does, to find copies: everything but its id, name and description."""
    core = {k: v for k, v in config.items() if k not in ("id", "alias", "description")}
    return json.dumps(core, sort_keys=True, default=str)


async def _valid_automation(hass: HomeAssistant, config: dict[str, Any]) -> bool:
    from homeassistant.components.automation.config import async_validate_config_item

    try:
        await async_validate_config_item(hass, "studio_helper", {k: v for k, v in config.items() if k != "id"})
    except Exception:  # noqa: BLE001 - any refusal means: do not offer it
        return False
    return True


async def find_fixes(hass: HomeAssistant, store: HelperStore) -> tuple[list[dict[str, Any]], list[str]]:
    """The fixes (each ready to become a proposal) and the notes."""
    registry = er.async_get(hass)
    fixes: list[dict[str, Any]] = []
    notes: list[str] = []

    automations: list[dict[str, Any]] = []
    scenes: list[dict[str, Any]] = []
    for kind, into in (("automation", automations), ("scene", scenes)):
        try:
            into.extend(i for i in await hass.async_add_executor_job(store._read, kind) if isinstance(i, dict) and i.get("id"))
        except (HelperProblem, OSError, ValueError) as err:
            notes.append(f"Studio Helper could not read {kind}s: {err}")

    seen: dict[str, dict[str, Any]] = {}
    for auto in automations:
        name = str(auto.get("alias") or "An automation")
        gone = [e for e in entities_in(auto) if _gone(hass, registry, e)]
        if gone:
            new = dict(auto)
            swapped = []
            for eid in gone:
                if (rep := replacement(hass, eid)) is not None:
                    new = swap(new, eid, rep)
                    swapped.append((eid, rep))
            if swapped and await _valid_automation(hass, new):
                fixes.append({
                    "key": f"swap:automation:{auto['id']}:{','.join(f'{a}>{b}' for a, b in swapped)}",
                    "kind": "automation", "op": "edit", "id": auto["id"], "old": auto, "new": new,
                    "summary": f"\"{name}\" uses {', '.join(names_of(hass, [b for _a, b in swapped]))} instead of "
                               f"{', '.join(a for a, _b in swapped)}, which is gone.",
                    "touches": names_of(hass, [b for _a, b in swapped]),
                })
            left = [e for e in gone if e not in dict(swapped)]
            if left:
                notes.append(f"\"{name}\" names {', '.join(left)}, which is gone from Home Assistant.")
        same = _same(auto)
        if same in seen:
            first = seen[same]
            fixes.append({
                "key": f"copy:automation:{auto['id']}",
                "kind": "automation", "op": "remove", "id": auto["id"], "old": auto, "new": None,
                "summary": f"\"{name}\" does exactly what \"{first.get('alias') or 'another automation'}\" does, so the copy goes.",
                "touches": names_of(hass, entities_in(auto)),
            })
        else:
            seen[same] = auto

    for scene in scenes:
        name = str(scene.get("name") or "A scene")
        ents = scene.get("entities")
        if not isinstance(ents, dict):
            continue
        gone = [e for e in ents if isinstance(e, str) and _gone(hass, registry, e)]
        if not gone:
            continue
        new = dict(scene)
        swapped, dropped = [], []
        for eid in gone:
            if (rep := replacement(hass, eid)) is not None and rep not in new["entities"]:
                new = swap(new, eid, rep)
                swapped.append(rep)
            else:
                new = {**new, "entities": {k: v for k, v in new["entities"].items() if k != eid}}
                dropped.append(eid)
        if not new["entities"]:
            fixes.append({
                "key": f"empty:scene:{scene['id']}", "kind": "scene", "op": "remove", "id": scene["id"], "old": scene,
                "new": None, "summary": f"The scene \"{name}\" only had devices that are gone, so it goes.", "touches": [],
            })
            continue
        words = []
        if swapped:
            words.append(f"uses {', '.join(names_of(hass, swapped))} in place of the one that is gone")
        if dropped:
            words.append(f"leaves out {', '.join(dropped)}, which is gone")
        fixes.append({
            "key": f"scene:{scene['id']}:{','.join(sorted(gone))}", "kind": "scene", "op": "edit", "id": scene["id"],
            "old": scene, "new": new, "summary": f"The scene \"{name}\" {' and '.join(words)}.",
            "touches": names_of(hass, swapped),
        })

    for state in hass.states.async_all("automation"):
        if state.state == "unavailable":
            notes.append(f"Home Assistant could not load \"{state.name}\". Ask Studio Helper why.")

    return fixes[:MAX_FIXES], notes[:MAX_NOTES]


async def async_check(hass: HomeAssistant, store: HelperStore, tell: bool = True) -> dict[str, Any]:
    """Runs the check: the old morning proposals go, the new ones wait for Approve."""
    fixes, notes = await find_fixes(hass, store)
    store.proposals = {k: p for k, p in store.proposals.items() if not p.get("morning") or p.get("applied")}
    offered = 0
    for fix in fixes:
        if fix["key"] in store.declined:
            continue
        old = {k: v for k, v in fix["old"].items() if k != "id"}
        new = {k: v for k, v in fix["new"].items() if k != "id"} if fix["new"] else None
        store._remember(SYSTEM, fix["summary"], fix["kind"], fix["op"], new, fix["id"], old, fix["touches"], [], True,
                        morning=fix["key"])
        offered += 1
    store.morning = {"at": _now().isoformat(), "fixes": offered, "notes": notes}
    from homeassistant.components import persistent_notification

    if offered and tell:
        persistent_notification.async_create(
            hass,
            ("Studio Helper has one fix ready" if offered == 1 else f"Studio Helper has {offered} fixes ready")
            + " for your automations and scenes. Approve them in Dashboard Studio: Ask, then Changes.",
            title="Morning fix list",
            notification_id="studio_helper_morning",
        )
    elif not offered:
        persistent_notification.async_dismiss(hass, "studio_helper_morning")
    store._save()
    return store.morning


@callback
def async_start_morning(hass: HomeAssistant, store: HelperStore) -> CALLBACK_TYPE:
    """At 7 every morning, and once quietly a while after Home Assistant starts."""

    async def run(_now_: Any = None, tell: bool = True) -> None:
        try:
            await async_check(hass, store, tell)
        except Exception:  # noqa: BLE001 - a check that fails must never break Home Assistant
            _LOGGER.exception("Studio Helper's morning check failed")

    async def quietly(_now_: Any) -> None:
        await run(tell=False)

    unsubs: list[Callable[[], None]] = [
        async_track_time_change(hass, run, hour=MORNING_HOUR, minute=0, second=0),
        async_call_later(hass, timedelta(seconds=STARTUP_DELAY), quietly),
    ]

    def stop() -> None:
        for unsub in unsubs:
            unsub()

    return stop
