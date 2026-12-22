"""Studio Helper: set up and fix Home Assistant by asking, with a plain preview, a clear yes and an Undo.

Version 0.1 works through the AI the person already set up in Home Assistant (the studio's Ask box, or any chat
with an agent that may use "Dashboard Studio"). It is for administrators only.

1. Read: the automations, and the home's recent problems from Home Assistant's log.
2. Explain: "why did the porch light stay on?" from the logbook: what changed, when, and what made it change (a
   person, an automation by its name, a script).
3. One kind of change: a new automation. The AI proposes it first (home_propose_automation). We check it the way
   Home Assistant does, make sure every device is real, and refuse what the helper never does: unlock a door, open a
   garage door or a gate, or disarm an alarm. The proposal changes nothing. Only after the person answers yes in a
   new message does home_apply put it in automations.yaml, with a copy of the file kept first.
4. Changes: every applied change is listed in the studio with Undo, for 30 days. "Undo that" works too.

Free: one change a month (an undone change gives it back). Pro and the trial: as many as the person wants.
Reading and explaining are free for everyone.

0.3 adds: helpers (toggles, numbers, timers, weekly schedules...), template sensors in Studio Helper's own package
file (helper_package.py), rooms and names (helper_rooms.py), and the Morning fix list (helper_morning.py).

Loop guard: an automation the helper made that runs more than 20 times in an hour is turned off, and the
Changes list says so.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import datetime, timedelta
import logging
from pathlib import Path
import re
import time
from typing import Any
import uuid

import voluptuous as vol

from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import llm
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import PRO, STORAGE_VERSION

_LOGGER = logging.getLogger(__name__)

HELPER = "hadash_helper"
HELPER_STORAGE_KEY = "hadash.helper"
BACKUP_DIR = ".hadash_helper_backups"
KEEP_DAYS = 30
PROPOSAL_MINUTES = 60
FREE_CHANGES_A_MONTH = 1
LOOP_LIMIT = 20
LOOP_SECONDS = 3600
MAX_EXPLAIN = 30
MAX_PROBLEMS = 15
# "Try it first": a new automation first runs quietly. Its triggers and conditions are real, but in place of its
# actions it only fires this event, so the Changes list (and the wall) can say "Last night at 11:40, this would have
# turned on the porch light." One tap makes it real: the real actions are written then.
TRIAL_EVENT = "hadash_helper_trial"
KEEP_WOULD = 5


def quiet(config: dict[str, Any], change_id: str) -> dict[str, Any]:
    """The automation as it tries it first: the same triggers and conditions, and only a note in place of actions."""
    out = {k: v for k, v in config.items() if k not in ("action", "actions")}
    out["actions"] = [{"event": TRIAL_EVENT, "event_data": {"change": change_id}}]
    out["description"] = f"{config.get('description') or ''} Trying it first: it does nothing yet.".strip()
    return out

PROMPT = """You are also Studio Helper. You help the person set up and fix their Home Assistant, in plain words.
1. To explain why something happened ("why did the porch light stay on?"), call home_explain with the device's
   name. Answer in one short paragraph: what happened, when, and what caused it (a person, or an automation by its
   name). Never show entity ids, YAML or code unless the person asks for them.
2. For "is something wrong?" or errors, call home_problems and explain the one or two that matter most.
3. When the person asks for something to happen automatically ("when X, do Y", "every night at 11", "after
   sunset"), that is an automation: never do the action now with a device tool. Find the real entity ids first
   (dashboard_find_devices, home_automations); never guess an id. Then call home_propose_automation.
4. To change an existing automation (also one you just made: "make that 50%", "change it to 7 AM"), read it with
   home_automations, copy its whole setup, change ONLY what the person asked, and call home_propose_automation
   with that and replace set to its name. Never write a new automation for a change. To delete one,
   home_propose_removal.
5. A scene ("movie time: lights dim, TV on") is home_propose_scene. Give every device a state, such as
   {"light.hall": {"state": "on", "brightness": 77}} (brightness is 0 to 255).
6. A summary says what the home will do after the change, in plain words, such as "The hall light turns on at
   50% when the front door opens." Never start it with "Proposing" or "I will".
   Each proposal changes nothing. Show its one-sentence summary and ask "Shall I do it?" Call home_apply only
   when the person's next message clearly says yes. If they want it different, propose again.
7. A helper is a toggle, number, dropdown, text, date and time, button, timer, counter or weekly schedule that
   automations can use ("a guest mode switch", "a 10 minute timer", "school days 7 to 8 AM"). Read the existing
   ones with home_helpers, then call home_propose_helper. When a new automation needs a helper that does not
   exist yet, propose the helper first; after it is done, propose the automation with the helper's entity id.
8. A value worked out from other devices ("how many lights are on", "someone is home") is a template sensor:
   home_propose_template. Studio Helper keeps these in its own package file.
9. To rename devices or move them to rooms ("put the lamps in the den", "give the plugs nice names"), read
   home_rooms, then call home_propose_rooms with all of them at once. Names are short and plain, such as
   "Desk lamp", never brand or model names.
10. You cannot add integrations, edit other YAML files or restart Home Assistant. For those, explain the steps in a
   few short sentences.
11. After home_apply, say in one sentence that it is done, and that Undo is in Dashboard Studio's Changes list,
   or they can say "undo that". For "undo that", call home_undo.
12. Never make automations or scenes that unlock doors, open garage doors or gates, or disarm an alarm."""

WALL_PROMPT = """At this wall tablet you are also Studio Helper, for small things by voice: explain why something
happened (home_explain), and make new automations or scenes (home_propose_automation, home_propose_scene). Find
real entity ids first. Say the proposal's summary in one short sentence and ask "Shall I do it?". When the result
says it was sent for a yes, say only that it waits for a yes from an administrator's phone. Never call home_apply
here: at a wall tablet, only an administrator's phone or Dashboard Studio approves. Keep every answer to one or two
short sentences."""

# What an automation from the helper may never do (it may still lock a door or close a garage door).
NEVER_SERVICES = {
    "lock.unlock": "unlock a door",
    "lock.open": "open a lock",
    "alarm_control_panel.alarm_disarm": "disarm an alarm",
}
OPENING_SERVICES = {"cover.open_cover", "cover.toggle", "cover.set_cover_position", "cover.open_cover_tilt",
                    "homeassistant.turn_on", "homeassistant.toggle"}
GUARDED_COVERS = {"garage", "gate"}
ENTITY_ID = re.compile(r"^[a-z_]+\.[a-z0-9_]+$")


class HelperProblem(HomeAssistantError):
    """A plain reason for the AI, which it can fix or pass on."""


def _now() -> datetime:
    return dt_util.utcnow()


# ---------- What an automation touches, and whether it is allowed ----------


def _ids(value: Any) -> list[str]:
    if isinstance(value, str):
        return [v.strip() for v in value.split(",") if v.strip()]
    if isinstance(value, list):
        return [v for v in value if isinstance(v, str)]
    return []


def entities_in(config: Any) -> list[str]:
    """Every entity id an automation names, in order, once."""
    found: list[str] = []

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                if key == "entity_id":
                    found.extend(i for i in _ids(value) if ENTITY_ID.match(i))
                else:
                    walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(config)
    return list(dict.fromkeys(found))


def service_calls(actions: Any) -> list[tuple[str, dict[str, Any]]]:
    """The service calls in an automation's actions, also inside choose, if, repeat and parallel."""
    calls: list[tuple[str, dict[str, Any]]] = []

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            name = node.get("action") if isinstance(node.get("action"), str) else node.get("service")
            if isinstance(name, str) and "." in name:
                calls.append((name.strip().lower(), node))
            for value in node.values():
                if isinstance(value, (dict, list)):
                    walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(actions)
    return calls


def _call_targets(call: dict[str, Any]) -> tuple[list[str], bool]:
    """The entity ids a call names, and whether it also aims at areas, devices, floors or labels."""
    ids = _ids(call.get("entity_id"))
    wide = False
    for part in ("target", "data"):
        block = call.get(part)
        if isinstance(block, dict):
            ids += _ids(block.get("entity_id"))
            wide = wide or any(block.get(k) for k in ("area_id", "device_id", "floor_id", "label_id"))
    return ids, wide


def _actions_of(config: dict[str, Any]) -> Any:
    return config.get("actions", config.get("action"))


def check_safe(hass: HomeAssistant, config: dict[str, Any]) -> None:
    """Refuses what the helper never writes. Raises HelperProblem with a plain reason."""
    for name, call in service_calls(_actions_of(config)):
        if name in NEVER_SERVICES:
            raise HelperProblem(
                f"Studio Helper never writes automations that {NEVER_SERVICES[name]}. Tell the person this is for "
                "their safety, and that they can make it themselves in Settings, Automations."
            )
        if name not in OPENING_SERVICES:
            continue
        ids, wide = _call_targets(call)
        if name.startswith("cover.") and wide:
            raise HelperProblem("Name the covers one by one (entity_id), not by area or device, so we can check them.")
        for eid in ids:
            domain = eid.split(".", 1)[0]
            state = hass.states.get(eid)
            dclass = state.attributes.get("device_class") if state else None
            if domain == "cover" and dclass in GUARDED_COVERS:
                raise HelperProblem(
                    "Studio Helper never writes automations that open a garage door or a gate. Closing is fine."
                )
            if name.startswith("homeassistant.") and domain in ("lock", "alarm_control_panel"):
                raise HelperProblem("Studio Helper never writes automations that unlock doors or change an alarm.")


def check_known(hass: HomeAssistant, config: dict[str, Any], already: set[str] | None = None) -> list[str]:
    """Every entity and service must exist. Returns the entity ids; raises with the unknown ones. already: ids the
    old version of an automation named, which may stay even when the device is gone."""
    ids = entities_in(config)
    registry = er.async_get(hass)
    unknown = [i for i in ids if i not in (already or set()) and hass.states.get(i) is None and registry.async_get(i) is None]
    if unknown:
        raise HelperProblem(
            f"These are not in Home Assistant: {', '.join(unknown)}. Find the real ids with dashboard_find_devices."
        )
    missing = sorted({n for n, _ in service_calls(_actions_of(config)) if not hass.services.has_service(*n.split(".", 1))})
    if missing:
        raise HelperProblem(f"Home Assistant has no action named {', '.join(missing)}.")
    return ids


def hass_state_is(hass: HomeAssistant, name: str, domain: str) -> bool:
    return name.startswith(f"{domain}.") and hass.states.get(name) is not None


def names_of(hass: HomeAssistant, ids: list[str]) -> list[str]:
    out = []
    for eid in ids:
        state = hass.states.get(eid)
        out.append(str(state.name) if state else eid)
    return out


# ---------- The store: proposals, changes, the loop guard ----------


# What the helper can change: the file it lives in, how Home Assistant reloads it, and how its entity is found.
KINDS: dict[str, dict[str, str]] = {
    "automation": {"file": "automations.yaml", "domain": "automation", "platform": "automation", "word": "automation"},
    "scene": {"file": "scenes.yaml", "domain": "scene", "platform": "homeassistant", "word": "scene"},
    # Studio Helper's own package file (helper_package.py): YAML-only things, such as template sensors.
    "template": {"file": "packages/studio_helper.yaml", "domain": "template", "platform": "template", "word": "template sensor"},
}
# Helpers live in Home Assistant's own storage (Settings, Devices, Helpers), not in a file.
HELPER_TYPES: dict[str, str] = {
    "input_boolean": "toggle",
    "input_number": "number",
    "input_select": "dropdown",
    "input_text": "text",
    "input_datetime": "date and time",
    "input_button": "button",
    "timer": "timer",
    "counter": "counter",
    "schedule": "weekly schedule",
}
WALL_PROPOSAL_HOURS = 24


class Actor:
    """Who asks: an administrator (in the studio, an app, or recognised at a wall tablet), or someone at a tablet."""

    def __init__(self, name: str | None, admin: bool, wall: str | None, device: str | None = None) -> None:
        self.name = name
        self.admin = admin
        self.wall = wall  # the tablet's name when the person talks to a wall tablet
        self.device = device  # that tablet's device, so it can show the ask for a yes at once


def wall_name(hass: HomeAssistant, device_id: str | None) -> str | None:
    """The wall tablet's name when the conversation comes from one."""
    from .satellite import tablet_of

    tablet = tablet_of(hass, device_id)
    return tablet.name if tablet else None


def wall_speaker(hass: HomeAssistant, device_id: str | None) -> str | None:
    """Who may act here: never from the voice alone (a voice can be copied), see voice_id.py."""
    from .satellite import speaker_of

    return speaker_of(hass, device_id, rights=True)


async def actor_of(hass: HomeAssistant, llm_context: llm.LLMContext) -> Actor | None:
    """An admin user; or, at a wall tablet with Pro, the person recognised there (an admin only if their
    person is linked to an admin user). None: nobody the helper may work for."""
    user_id = llm_context.context.user_id if llm_context.context else None
    user = await hass.auth.async_get_user(user_id) if user_id else None
    device_id = getattr(llm_context, "device_id", None)
    wall = wall_name(hass, device_id)
    if user is not None and user.is_admin:
        return Actor(user.name, True, wall, device_id)
    if wall is None:
        return None
    store: HelperStore | None = hass.data.get(HELPER)
    if store is None or store.plan() == "free":
        return None
    person = wall_speaker(hass, device_id)
    state = hass.states.get(person) if person else None
    if state is not None:
        linked = await hass.auth.async_get_user(state.attributes.get("user_id")) if state.attributes.get("user_id") else None
        return Actor(state.name, bool(linked and linked.is_admin), wall, device_id)
    return Actor(None, False, wall, device_id)


PARTS = {"triggers": "when it starts", "trigger": "when it starts", "conditions": "the conditions",
         "condition": "the conditions", "actions": "what it does", "action": "what it does", "mode": "how often it may run",
         "alias": "the name", "entities": "the devices and their states", "icon": "the icon",
         "options": "the choices", "duration": "the time", "min": "the lowest value", "max": "the highest value",
         "step": "the step", "initial": "the start value", "minimum": "the lowest value", "maximum": "the highest value"}


def _what_differs(old: dict[str, Any] | None, new: dict[str, Any] | None) -> list[str]:
    """Which parts an edit changes, in words: so the person sees that more changed than they asked for."""
    old, new = old or {}, new or {}
    out = []
    for key in dict.fromkeys([*old, *new]):
        if key in ("id", "description") or old.get(key) == new.get(key):
            continue
        word = PARTS.get(key, key)
        if key not in new:
            word = f"{word} (removed)"
        if word not in out:
            out.append(word)
    return out


def check_scene(hass: HomeAssistant, scene: dict[str, Any]) -> list[str]:
    """A scene: a name and the states it sets. Never an unlocked door, an open garage door or gate, or an
    alarm that is off. Returns the entity ids."""
    if not isinstance(scene.get("name"), str) or not scene["name"].strip():
        raise HelperProblem("A scene needs a name.")
    entities = scene.get("entities")
    if not isinstance(entities, dict) or not entities:
        raise HelperProblem("A scene needs entities: a map of entity id to its state, such as {\"light.hall\": \"on\"}.")
    registry = er.async_get(hass)
    unknown = [e for e in entities if not ENTITY_ID.match(str(e)) or (hass.states.get(e) is None and registry.async_get(e) is None)]
    if unknown:
        raise HelperProblem(f"These are not in Home Assistant: {', '.join(map(str, unknown))}. Find the real ids first.")
    for eid, want in list(entities.items()):
        if isinstance(want, dict) and want.get("state") in (None, ""):
            # "Bed Light at 30%": a brightness or a color means on.
            if eid.split(".", 1)[0] in ("light", "fan", "switch", "media_player") and len(want) > 0:
                want = entities[eid] = {**want, "state": "on"}
            else:
                raise HelperProblem(f"Say the state for {eid}, such as on or off.")
        if want is None or (not isinstance(want, (dict, str, bool, int, float))):
            raise HelperProblem(f"Say the state for {eid}, such as on or off.")
        target = want.get("state") if isinstance(want, dict) else want
        domain = eid.split(".", 1)[0]
        state = hass.states.get(eid)
        dclass = state.attributes.get("device_class") if state else None
        if domain == "lock" and str(target) != "locked":
            raise HelperProblem("Studio Helper never makes scenes that unlock a door. Locking is fine.")
        if domain == "alarm_control_panel":
            raise HelperProblem("Studio Helper never makes scenes that change an alarm.")
        if domain == "cover" and dclass in GUARDED_COVERS and str(target) != "closed":
            raise HelperProblem("Studio Helper never makes scenes that open a garage door or a gate. Closing is fine.")
    return list(entities)


def helper_collection(hass: HomeAssistant, domain: str) -> Any:
    """The storage of one helper type: the same one Settings, Devices, Helpers changes. Home Assistant keeps it
    behind its "<type>/list" websocket command."""
    if domain not in HELPER_TYPES:
        raise HelperProblem(f"Studio Helper makes these helpers: {', '.join(HELPER_TYPES)}.")
    handler = (hass.data.get("websocket_api") or {}).get(f"{domain}/list")
    coll = getattr(getattr(handler[0], "__self__", None), "storage_collection", None) if handler else None
    if coll is None or not hasattr(coll, "async_create_item"):
        raise HelperProblem(f"The {HELPER_TYPES[domain]} helper is not set up in this Home Assistant.")
    return coll


async def check_helper(hass: HomeAssistant, domain: str, setup: dict[str, Any]) -> dict[str, Any]:
    """The helper's setup the way Home Assistant checks it, or a plain reason it is not accepted."""
    coll = helper_collection(hass, domain)
    data = {k: v for k, v in setup.items() if k not in ("id", "type")}
    if not isinstance(data.get("name"), str) or not data["name"].strip():
        raise HelperProblem("A helper needs a name.")
    try:
        process = getattr(coll, "_process_create_data", None)
        if process is not None:
            await process(dict(data))
    except (vol.Invalid, ValueError, HomeAssistantError) as err:
        raise HelperProblem(f"Home Assistant does not accept this {HELPER_TYPES[domain]}: {err}") from err
    return data


def helper_entity(hass: HomeAssistant, domain: str, item_id: str) -> str | None:
    return er.async_get(hass).async_get_entity_id(domain, domain, item_id)


def helpers(hass: HomeAssistant, name: str | None) -> dict[str, Any]:
    """The helpers (toggles, numbers, timers, schedules...), or one helper's whole setup."""
    registry = er.async_get(hass)
    found = []
    for domain, word in HELPER_TYPES.items():
        try:
            coll = helper_collection(hass, domain)
        except HelperProblem:
            coll = None
        for state in hass.states.async_all(domain):
            entry = registry.async_get(state.entity_id)
            item_id = entry.unique_id if entry else None
            editable = bool(coll is not None and item_id in coll.data)
            found.append({"entity_id": state.entity_id, "name": state.name, "type": domain, "kind": word, "state": state.state,
                          "editable": editable, "_setup": dict(coll.data[item_id]) if editable else None})
    if name:
        want = set(_find_entity(hass, name))
        match = next((h for h in found if h["entity_id"] in want or h["entity_id"] == name), None)
        if match is None:
            return {"error": f"No helper matches {name}."}
        setup = match.pop("_setup")
        if setup:
            setup.pop("id", None)
            match["setup"] = setup
        else:
            match["note"] = "It comes from YAML or an integration, so Studio Helper cannot change it."
        return match
    for h in found:
        h.pop("_setup")
    return {"helpers": found[:80], "count": len(found)}


class HelperStore:
    """Proposals (in memory) and the changes made (kept 30 days, each with Undo)."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self._store: Store[dict[str, Any]] = Store(hass, STORAGE_VERSION, HELPER_STORAGE_KEY)
        self.changes: list[dict[str, Any]] = []
        self.proposals: dict[str, dict[str, Any]] = {}
        self._listeners: set[Callable[[dict[str, Any]], None]] = set()
        self._file_lock = asyncio.Lock()
        self._runs: dict[str, list[float]] = {}
        self.declined: list[str] = []
        self.morning: dict[str, Any] | None = None

    async def async_load(self) -> None:
        data = await self._store.async_load() or {}
        self.changes = [c for c in data.get("changes", []) if self._fresh(c)]
        self.declined = list(data.get("declined", []))

    @staticmethod
    def _fresh(change: dict[str, Any]) -> bool:
        at = dt_util.parse_datetime(change.get("at") or "")
        return bool(at and _now() - at < timedelta(days=KEEP_DAYS))

    def _save(self) -> None:
        self._store.async_delay_save(lambda: {"changes": self.changes, "declined": self.declined}, 1)
        data = self.public()
        for listener in list(self._listeners):
            listener(data)

    @callback
    def async_listen(self, listener: Callable[[dict[str, Any]], None]) -> Callable[[], None]:
        self._listeners.add(listener)
        return lambda: self._listeners.discard(listener)

    def plan(self) -> str:
        pro = self.hass.data.get(PRO)
        return pro.state()["plan"] if pro else "free"

    def used_this_month(self) -> int:
        now = dt_util.now()
        n = 0
        for c in self.changes:
            at = dt_util.parse_datetime(c.get("at") or "")
            if at and not c.get("undone"):
                local = dt_util.as_local(at)
                n += local.year == now.year and local.month == now.month
        return n

    def free_left(self) -> int | None:
        """How many changes are left this month on the free plan; None means no limit."""
        if self.plan() != "free":
            return None
        return max(FREE_CHANGES_A_MONTH - self.used_this_month(), 0)

    def _live_proposals(self) -> list[dict[str, Any]]:
        now = time.time()
        self.proposals = {
            k: p for k, p in self.proposals.items()
            if now - p["created"] < (WALL_PROPOSAL_HOURS * 3600 if p["needs_approval"] else PROPOSAL_MINUTES * 60)
        }
        return [p for p in self.proposals.values() if not p.get("applied")]

    def public(self) -> dict[str, Any]:
        self.changes = [c for c in self.changes if self._fresh(c)]
        pending = [
            {"id": p["id"], "summary": p["summary"], "touches": p["touches"], "at": p["at"], "op": p["op"], "kind": p["kind"],
             "needs_approval": p["needs_approval"], "from": p.get("wall"), "by": p.get("by"), "morning": bool(p.get("morning"))}
            for p in self._live_proposals()
        ]
        return {"changes": list(reversed(self.changes)), "pending": pending, "plan": self.plan(), "free_left": self.free_left(),
                "morning": self.morning}

    # --- proposals ---

    def _chat_turns(self) -> int | None:
        """How many messages the person has written in the current chat, when Home Assistant tells us."""
        try:
            from homeassistant.components.conversation.chat_log import UserContent, current_chat_log
        except ImportError:  # pragma: no cover - older Home Assistant
            return None
        chat = current_chat_log.get()
        if chat is None:
            return None
        return sum(isinstance(c, UserContent) for c in chat.content)

    def _helper_item(self, name: str) -> tuple[str, str, dict[str, Any]]:
        """(type, item id, its setup) of a helper made in Settings (or by Studio Helper)."""
        registry = er.async_get(self.hass)
        matches = [m for m in ([name] if self.hass.states.get(name) else _find_entity(self.hass, name))
                   if m.split(".", 1)[0] in HELPER_TYPES]
        if not matches:
            raise HelperProblem(f"No helper matches {name}.")
        domain = matches[0].split(".", 1)[0]
        entry = registry.async_get(matches[0])
        coll = helper_collection(self.hass, domain)
        if entry is None or entry.unique_id not in coll.data:
            raise HelperProblem(
                f"\"{self.hass.states.get(matches[0]).name}\" comes from YAML or an integration, so Studio Helper cannot "
                "change it. Explain how to change it there."
            )
        return domain, entry.unique_id, dict(coll.data[entry.unique_id])

    async def _item(self, kind: str, name: str) -> tuple[str, dict[str, Any]] | None:
        """(entity id, its setup) of an existing automation or scene, when it lives in its file with an id."""
        if kind == "template":
            from . import helper_package as pkg

            ours = {i["id"] for i in await self.hass.async_add_executor_job(pkg.read_items, self.hass)}
            registry = er.async_get(self.hass)
            for eid in [name] if self.hass.states.get(name) else _find_entity(self.hass, name):
                entry = registry.async_get(eid)
                if entry and entry.platform == "template" and entry.unique_id in ours:
                    return eid, {"id": entry.unique_id}
            raise HelperProblem(
                f"No template sensor in Studio Helper's own file matches {name}. Studio Helper only changes the ones it made."
            )
        domain = KINDS[kind]["domain"]
        matches = [name] if hass_state_is(self.hass, name, domain) else [m for m in _find_entity(self.hass, name) if m.startswith(f"{domain}.")]
        if not matches:
            raise HelperProblem(f"No {KINDS[kind]['word']} matches {name}.")
        state = self.hass.states.get(matches[0])
        item_id = state.attributes.get("id") if state else None
        if not item_id:
            raise HelperProblem(
                f"\"{state.name if state else name}\" is not in {KINDS[kind]['file']} (it may come from YAML packages or an "
                "integration), so Studio Helper cannot change it. Explain how to change it in Settings."
            )
        return matches[0], {"id": item_id}

    def trial_of(self, item_id: str | None) -> dict[str, Any] | None:
        """The change of an automation that still tries it first."""
        return next((c for c in self.changes if item_id and c.get("trial") and not c.get("undone") and c.get("item_id") == item_id), None)

    async def async_propose(
        self, actor: Actor, summary: str, kind: str, op: str, config: dict[str, Any] | None, target: str | None = None,
        try_first: bool = False, would: str | None = None,
    ) -> dict[str, Any]:
        summary = " ".join(str(summary or "").split())
        if not summary:
            raise HelperProblem("Add summary: one plain sentence for the person about what the home will do, then propose again.")
        if op != "remove" and kind != "rooms" and not isinstance(config, dict):
            raise HelperProblem(f"Add the whole {KINDS.get(kind, {}).get('word', kind)} setup, then propose again.")
        if actor.wall and op != "new":
            raise HelperProblem("At a wall tablet, Studio Helper only makes new things. Changing or removing is for the studio.")
        target_id = old = None
        ids: list[str] = []
        if kind == "helper":
            return await self._propose_helper(actor, summary, op, config, target)
        if kind == "rooms":
            from .helper_rooms import check_moves

            if actor.wall or not actor.admin:
                raise HelperProblem("Rooms and names are changed in Dashboard Studio by an administrator.")
            moves, before, lines = check_moves(self.hass, (config or {}).get("moves"))
            return self._remember(actor, summary, "rooms", "edit", {"moves": moves}, None, {"before": before},
                                  [m["name"] or names_of(self.hass, [m["entity_id"]])[0] for m in moves], lines, False)
        if target:
            _eid, found = await self._item(kind, target)
            target_id = found["id"]
            current = await self.hass.async_add_executor_job(self._read, kind)
            old = next((dict(i) for i in current if isinstance(i, dict) and i.get("id") == target_id), None)
            if old is None:
                raise HelperProblem(f"That {KINDS[kind]['word']} is not in {KINDS[kind]['file']}, so Studio Helper cannot change it.")
            if (trial := self.trial_of(target_id)) is not None:
                # Still trying it first: the change is to what it will really do.
                old = {k: v for k, v in (trial.get("new") or {}).items() if k != "id"}
        if op == "remove":
            ids = entities_in(old) if kind == "automation" else list((old or {}).get("entities") or {})
            new = None
        elif kind == "template":
            from . import helper_package as pkg

            if await self.hass.async_add_executor_job(pkg.packages_style, self.hass) is None:
                raise HelperProblem(pkg.needs_packages())
            new = await pkg.check_template(self.hass, dict(config or {}))
            if old and old.get("type") != new["type"]:
                raise HelperProblem("A template sensor keeps its type. Propose removing it and making a new one instead.")
            differs = _what_differs(old, new) if op == "edit" else []
            p = self._remember(actor, summary, kind, op, new, target_id, old, [new["name"]], differs, bool(actor.wall))
            p["now"] = pkg.preview(self.hass, new["state"])
            return p
        else:
            new = dict(config or {})
            new.pop("id", None)
            if kind == "automation":
                new.setdefault("alias", (old or {}).get("alias") or summary[:80])
                new.setdefault("description", f"{summary} (made by Studio Helper)")
                check_safe(self.hass, new)
                ids = check_known(self.hass, new, set(entities_in(old)) if old else set())
                from homeassistant.components.automation.config import async_validate_config_item

                try:
                    await async_validate_config_item(self.hass, "studio_helper", new)
                except (vol.Invalid, HomeAssistantError) as err:
                    raise HelperProblem(f"Home Assistant does not accept this automation: {err}") from err
            else:
                ids = check_scene(self.hass, new)
                try:
                    from homeassistant.components.homeassistant.scene import STATES_SCHEMA

                    STATES_SCHEMA(new["entities"])
                except ImportError:  # pragma: no cover
                    pass
                except vol.Invalid as err:
                    raise HelperProblem(f"Home Assistant does not accept this scene: {err}") from err
        differs = _what_differs(old, new) if op == "edit" else []
        # At a wall tablet, everything waits for an administrator's phone (or the studio): the wall never guesses
        # who is in front of it.
        needs_approval = bool(actor.wall)
        p = self._remember(actor, summary, kind, op, new, target_id, old, names_of(self.hass, ids), differs, needs_approval)
        if kind == "automation" and op == "new" and try_first:
            p["try_first"] = True
            p["would"] = " ".join(str(would or "").split())[:160] or None
        return p

    async def _propose_helper(
        self, actor: Actor, summary: str, op: str, config: dict[str, Any] | None, target: str | None
    ) -> dict[str, Any]:
        if actor.wall or not actor.admin:
            raise HelperProblem("Helpers are made in Dashboard Studio by an administrator, not at a wall tablet.")
        old = target_id = None
        domain = (config or {}).get("type")
        if isinstance(domain, dict):  # {"type": {"type": "input_boolean"}}
            domain = domain.get("type")
        if domain is not None and not isinstance(domain, str):
            raise HelperProblem(f"type is one word, such as input_boolean or timer: one of {', '.join(HELPER_TYPES)}.")
        if target:
            domain_found, target_id, old = self._helper_item(target)
            if domain and domain != domain_found:
                raise HelperProblem("A helper keeps its type. To change the type, propose removing it and making a new one.")
            domain = domain_found
            old = {"type": domain, **{k: v for k, v in old.items() if k != "id"}}
        if op == "remove":
            new = None
            touches = [str(old.get("name"))] if old else []
        else:
            if domain not in HELPER_TYPES:
                raise HelperProblem(f"Say the helper's type: one of {', '.join(HELPER_TYPES)}.")
            data = await check_helper(self.hass, domain, dict(config or {}))
            new = {"type": domain, **data}
            touches = [data["name"]]
        differs = _what_differs(old, new) if op == "edit" else []
        return self._remember(actor, summary, "helper", op, new, target_id, old, touches, differs, False)

    def _remember(
        self, actor: Actor, summary: str, kind: str, op: str, new: dict[str, Any] | None, target_id: str | None,
        old: dict[str, Any] | None, touches: list[str], differs: list[str], needs_approval: bool,
        morning: str | None = None,
    ) -> dict[str, Any]:
        live = self._live_proposals()
        if needs_approval and not morning:
            # A correction or a repeat at the wall replaces the item that still waits, so one ask leaves one item.
            for p in live:
                if self._same_ask(p, actor, kind, op, target_id, touches):
                    self._drop_waiting(p["id"])
        pid = uuid.uuid4().hex[:8]
        self.proposals[pid] = {
            "id": pid,
            "summary": summary,
            "kind": kind,
            "op": op,
            "config": new,
            "target_id": target_id,
            "old": old,
            "touches": touches,
            "differs": differs,
            "created": time.time(),
            "at": _now().isoformat(),
            "turns": self._chat_turns(),
            "needs_approval": needs_approval,
            "wall": actor.wall,
            "by": actor.name,
            "morning": morning,
        }
        if needs_approval and not morning:
            from homeassistant.components import persistent_notification

            persistent_notification.async_create(
                self.hass,
                f"{actor.name or 'Someone'} asked at {actor.wall}: {summary}\n\n"
                "Approve it on your phone, or in Dashboard Studio: Ask, then Changes.",
                title="Studio Helper waits for your yes",
                notification_id=f"studio_helper_{pid}",
            )
            from .helper_phone import async_ask_phones

            self.hass.async_create_task(async_ask_phones(self.hass, self.proposals[pid]))
            # The tablet that heard the ask shows it at once: a grown-up types the PIN there, or asks a phone.
            from .satellite import tablet_of

            tablet = tablet_of(self.hass, actor.device)
            if tablet is not None and tablet.send is not None:
                tablet.send({"action": "approve", "proposal": pid, "summary": summary})
        self._save()
        return self.proposals[pid]

    @staticmethod
    def _same_ask(p: dict[str, Any], actor: Actor, kind: str, op: str, target_id: str | None, touches: list[str]) -> bool:
        if not p.get("needs_approval") or p.get("morning") or p.get("wall") != actor.wall or p.get("by") != actor.name:
            return False
        if p.get("kind") != kind or p.get("op") != op or p.get("target_id") != target_id:
            return False
        # A new automation has no target yet: it is the same ask when it works the same things.
        return target_id is not None or not touches or bool(set(p.get("touches") or []) & set(touches))

    def _drop_waiting(self, proposal_id: str) -> None:
        """Take away a waiting item that a newer version of the same ask replaces: its notice and phone asks too."""
        if self.proposals.pop(proposal_id, None) is None:
            return
        from homeassistant.components import persistent_notification

        from .helper_phone import _clear_phones

        persistent_notification.async_dismiss(self.hass, f"studio_helper_{proposal_id}")
        self.hass.async_create_task(_clear_phones(self.hass, proposal_id))

    def dismiss(self, proposal_id: str) -> None:
        if (p := self.proposals.pop(proposal_id, None)) is not None:
            from homeassistant.components import persistent_notification

            persistent_notification.async_dismiss(self.hass, f"studio_helper_{proposal_id}")
            if p.get("morning"):
                # No means no: the morning check does not offer the same fix again.
                self.declined = [*self.declined[-199:], p["morning"]]
                self._morning_done()
            self._save()

    def _morning_done(self) -> None:
        if not any(p.get("morning") for p in self._live_proposals()):
            from homeassistant.components import persistent_notification

            persistent_notification.async_dismiss(self.hass, "studio_helper_morning")

    # --- the files ---

    def _path(self, kind: str) -> Path:
        if kind == "template":
            from .helper_package import package_path

            return package_path(self.hass)
        return Path(self.hass.config.path(KINDS[kind]["file"]))

    def _read(self, kind: str) -> list[dict[str, Any]]:
        from homeassistant.util.yaml import load_yaml

        if kind == "template":
            from .helper_package import read_items

            return read_items(self.hass)

        path = self._path(kind)
        if not path.exists():
            return []
        data = load_yaml(str(path))
        if data is None:
            return []
        if not isinstance(data, list):
            raise HelperProblem(f"{KINDS[kind]['file']} is not a list, so the helper leaves it alone.")
        return data

    def _write(self, kind: str, data: list[dict[str, Any]]) -> None:
        from homeassistant.util.file import write_utf8_file_atomic
        from homeassistant.util.yaml import dump

        if kind == "template":
            from .helper_package import write_items

            write_items(self.hass, data)
            return
        write_utf8_file_atomic(str(self._path(kind)), dump(data) if data else "[]\n")

    def _backup(self, kind: str, change_id: str) -> str | None:
        path = self._path(kind)
        if not path.exists():
            return None
        folder = Path(self.hass.config.path(BACKUP_DIR))
        folder.mkdir(exist_ok=True)
        # Old copies go after 30 days, like the changes.
        cutoff = time.time() - KEEP_DAYS * 86400
        for old in folder.glob("*.yaml"):
            if old.stat().st_mtime < cutoff:
                old.unlink(missing_ok=True)
        copy = folder / f"{KINDS[kind]['domain']}s-{change_id}.yaml"
        copy.write_bytes(path.read_bytes())
        return str(copy.relative_to(self.hass.config.config_dir))

    async def _reload(self, kind: str) -> None:
        if kind == "template":
            from .helper_package import reload

            await reload(self.hass)
            return
        await self.hass.services.async_call(KINDS[kind]["domain"], "reload", blocking=True)

    def _entity_of(self, kind: str, item_id: str) -> str | None:
        if kind == "template":
            from .helper_package import entity_of

            return entity_of(self.hass, item_id)
        k = KINDS[kind]
        return er.async_get(self.hass).async_get_entity_id(k["domain"], k["platform"], item_id)

    def _forget(self, kind: str, item_id: str) -> None:
        """Like Home Assistant's own delete: no "unavailable" entity is left behind."""
        if entity_id := self._entity_of(kind, item_id):
            er.async_get(self.hass).async_remove(entity_id)

    def _included(self, kind: str) -> bool:
        if kind == "template":
            from .helper_package import packages_style

            return packages_style(self.hass) is not None
        path = Path(self.hass.config.path("configuration.yaml"))
        return path.exists() and KINDS[kind]["file"] in path.read_text(encoding="utf-8", errors="ignore")

    @staticmethod
    def _put(items: list[Any], item_id: str, item: dict[str, Any] | None, index: int | None = None) -> list[Any]:
        """The list with the item of that id replaced (or removed when item is None, or added when missing: at
        index when given, else at the end)."""
        out = [i for i in items if not (isinstance(i, dict) and i.get("id") == item_id)]
        if item is None:
            return out
        at = next((n for n, i in enumerate(items) if isinstance(i, dict) and i.get("id") == item_id), None)
        if at is None:
            at = min(index, len(out)) if index is not None else len(out)
        return [*out[:at], {"id": item_id, **{k: v for k, v in item.items() if k != "id"}}, *out[at:]]

    async def _change_file(
        self, kind: str, item_id: str, item: dict[str, Any] | None, change_id: str, index: int | None = None
    ) -> str | None:
        """Writes one item (or removes it), reloads, and checks Home Assistant took it; else puts the file back."""
        async with self._file_lock:
            current = await self.hass.async_add_executor_job(self._read, kind)
            backup = await self.hass.async_add_executor_job(self._backup, kind, change_id)
            existed = await self.hass.async_add_executor_job(lambda: self._path(kind).exists())
            await self.hass.async_add_executor_job(self._write, kind, self._put(current, item_id, item, index))
            await self._reload(kind)
            if item is None:
                self._forget(kind, item_id)
            elif self._entity_of(kind, item_id) is None:
                # 2: put it back exactly: a file that was not there before is not left behind.
                if existed:
                    await self.hass.async_add_executor_job(self._write, kind, current)
                else:
                    await self.hass.async_add_executor_job(lambda: self._path(kind).unlink(missing_ok=True))
                await self._reload(kind)
                self._forget(kind, item_id)
                included = await self.hass.async_add_executor_job(self._included, kind)
                raise HelperProblem(
                    "Home Assistant did not load it, so nothing was changed. "
                    + (f"Its configuration.yaml does not include {KINDS[kind]['file']}; tell the person how to add "
                       f"\"{KINDS[kind]['domain']}: !include {KINDS[kind]['file']}\"." if not included else
                       "Check the states and the setup, then propose again.")
                )
        return backup

    async def _change_helper(self, domain: str, item_id: str | None, item: dict[str, Any] | None) -> str | None:
        """Makes, changes or removes one helper in Home Assistant's storage. Returns the item id it has now."""
        coll = helper_collection(self.hass, domain)
        data = {k: v for k, v in (item or {}).items() if k not in ("id", "type")}
        try:
            if item is None:
                if item_id in coll.data:
                    await coll.async_delete_item(item_id)
                return item_id
            if item_id and item_id in coll.data:
                await coll.async_update_item(item_id, data)
                return item_id
            created = await coll.async_create_item(data)
            return created["id"]
        except (vol.Invalid, ValueError, HomeAssistantError) as err:
            raise HelperProblem(f"Home Assistant did not take it, so nothing was changed: {err}") from err

    async def async_apply(self, proposal_id: str, actor: Actor | None, approved: bool = False) -> dict[str, Any]:
        """actor None with approved=True: an administrator pressed Approve in the studio."""
        proposal = next((p for p in self._live_proposals() if p["id"] == proposal_id), None)
        if proposal is None:
            raise HelperProblem("That proposal is gone (or already done). Propose it again.")
        if not approved:
            if actor is None or (proposal["needs_approval"] and not actor.admin) or (proposal["needs_approval"] and actor.wall):
                raise HelperProblem(
                    "This one waits for an administrator's yes on their phone or in Dashboard Studio. Tell the person "
                    "that, in one short sentence."
                )
            before = proposal.get("turns")
            now_turns = self._chat_turns()
            if before is not None and now_turns is not None and now_turns <= before:
                raise HelperProblem(
                    "Wait for the person's answer. Show them the summary and ask if you should do it; apply it only "
                    "after they say yes."
                )
        if self.free_left() == 0:
            if approved:
                raise HelperProblem("The free plan's change for this month is used. Pro makes as many as you want.")
            raise HelperProblem(
                "The free plan includes one change a month, and it is used. Tell the person that Dashboard Studio Pro "
                "makes as many as they want, or that the next free change comes next month. Explaining stays free."
            )
        kind, op = proposal["kind"], proposal["op"]
        change_id = uuid.uuid4().hex[:10]
        index = backup = entity_id = None
        if kind == "helper":
            domain = (proposal["config"] or proposal["old"])["type"]
            item_id = await self._change_helper(domain, proposal["target_id"], proposal["config"])
            entity_id = helper_entity(self.hass, domain, item_id) if op != "remove" else None
        elif kind == "rooms":
            from .helper_rooms import apply_moves

            item_id = None
            proposal["old"] = {**proposal["old"], "made": apply_moves(self.hass, proposal["config"]["moves"])}
        else:
            item_id = proposal["target_id"] or f"studio_helper_{change_id}"
            if op == "remove":
                current = await self.hass.async_add_executor_job(self._read, kind)
                index = next((n for n, i in enumerate(current) if isinstance(i, dict) and i.get("id") == item_id), None)
            written = proposal["config"]
            trial_of = self.trial_of(item_id) if kind == "automation" and op == "edit" else None
            if proposal.get("try_first"):
                written = quiet(written, change_id)
            elif trial_of is not None:
                # A change while it still tries it first: it keeps trying, with the new actions kept for later.
                written = quiet(written, trial_of["id"])
            backup = await self._change_file(kind, item_id, written, change_id)
            if trial_of is not None:
                trial_of["new"] = proposal["config"]
            entity_id = self._entity_of(kind, item_id) if op != "remove" else None
        proposal["applied"] = True
        from homeassistant.components import persistent_notification

        persistent_notification.async_dismiss(self.hass, f"studio_helper_{proposal_id}")
        if proposal.get("morning"):
            self._morning_done()
        change = {
            "id": change_id,
            "kind": kind,
            "op": op,
            "summary": proposal["summary"],
            "touches": proposal["touches"],
            "item_id": item_id,
            # The old field name, for changes saved by 0.1.
            "automation_id": item_id if kind == "automation" else None,
            "old": proposal["old"],
            "new": proposal["config"],
            "index": index,
            "entity_id": entity_id,
            "backup": backup,
            "by": (actor.name if actor else None) or proposal.get("by"),
            "from": proposal.get("wall") or ("Morning fix list" if proposal.get("morning") else None),
            "at": _now().isoformat(),
            "undone": None,
            "note": None,
        }
        if proposal.get("try_first"):
            change.update({"trial": True, "would": [], "would_text": proposal.get("would")})
        if kind == "automation" and op == "edit" and (t := self.trial_of(item_id)) is not None:
            change["trial_of"] = t["id"]
        self.changes.append(change)
        self._save()
        return change

    async def async_undo(self, change_id: str | None) -> dict[str, Any]:
        live = [c for c in self.changes if not c.get("undone")]
        change = next((c for c in live if c["id"] == change_id), None) if change_id else (live[-1] if live else None)
        if change is None:
            raise HelperProblem("There is no change to undo.")
        kind = change.get("kind", "automation")
        item_id = change.get("item_id") or change.get("automation_id")
        op = change.get("op", "new")
        if kind == "rooms":
            from .helper_rooms import undo_moves

            old = change.get("old") or {}
            undo_moves(self.hass, old.get("before") or [], old.get("made") or [])
            change["undone"] = _now().isoformat()
            self._save()
            return change
        if kind == "helper":
            domain = (change.get("new") or change.get("old"))["type"]
            coll = helper_collection(self.hass, domain)
            if op == "new" and item_id not in coll.data:
                change["note"] = "It was already removed in Home Assistant."
            elif op == "edit" and item_id not in coll.data:
                change["note"] = "It was removed in Home Assistant since, so there was nothing to put back."
            else:
                # A removed helper comes back with its old setup (and so, by its name, its old entity id).
                await self._change_helper(domain, item_id if op != "remove" else None, None if op == "new" else change.get("old"))
            change["undone"] = _now().isoformat()
            self._save()
            return change
        kind = kind if kind in KINDS else "automation"
        if op == "new":
            current = await self.hass.async_add_executor_job(self._read, kind)
            if not any(isinstance(i, dict) and i.get("id") == item_id for i in current):
                change["note"] = "It was already removed in Home Assistant."
                self._forget(kind, item_id)
            else:
                await self._change_file(kind, item_id, None, f"undo-{change['id']}")
        elif change.get("trial_of") and (t := self.trial_of(item_id)) is not None and t["id"] == change["trial_of"]:
            # It still tries it first: the old actions come back as the ones kept for later.
            t["new"] = change.get("old")
            await self._change_file(kind, item_id, quiet(change.get("old") or {}, t["id"]), f"undo-{change['id']}")
        else:
            # A change or a removal: the old setup comes back, just as it was, where it was.
            await self._change_file(kind, item_id, change.get("old"), f"undo-{change['id']}", change.get("index"))
        change["undone"] = _now().isoformat()
        self._save()
        return change

    # --- try it first ---

    async def async_make_real(self, change_id: str) -> dict[str, Any]:
        """One tap: the automation that tried it first now really does it."""
        change = next((c for c in self.changes if c["id"] == change_id and c.get("trial") and not c.get("undone")), None)
        if change is None:
            raise HelperProblem("That is not trying it first any more.")
        item_id = change["item_id"]
        current = await self.hass.async_add_executor_job(self._read, "automation")
        if not any(isinstance(i, dict) and i.get("id") == item_id for i in current):
            change["trial"] = False
            change["note"] = "It was removed in Home Assistant."
            self._save()
            raise HelperProblem("It was removed in Home Assistant, so there is nothing to make real.")
        await self._change_file("automation", item_id, change["new"], f"real-{change_id}")
        change["trial"] = False
        change["real_at"] = _now().isoformat()
        self._save()
        return change

    @callback
    def async_start_trials(self) -> Callable[[], None]:
        @callback
        def would(event: Event) -> None:
            change = next((c for c in self.changes if c["id"] == event.data.get("change") and c.get("trial") and not c.get("undone")), None)
            if change is None:
                return
            change["would"] = [*change.get("would", []), _now().isoformat()][-KEEP_WOULD:]
            self._save()

        return self.hass.bus.async_listen(TRIAL_EVENT, would)

    # --- the loop guard ---

    @callback
    def async_start_guard(self) -> Callable[[], None]:
        @callback
        def triggered(event: Event) -> None:
            entity_id = event.data.get("entity_id")
            change = next((c for c in self.changes if c.get("entity_id") == entity_id and not c.get("undone")), None)
            if change is None:
                return
            now = time.time()
            runs = [t for t in self._runs.get(entity_id, []) if now - t < LOOP_SECONDS] + [now]
            self._runs[entity_id] = runs
            if len(runs) > LOOP_LIMIT and not change.get("stopped"):
                change["stopped"] = _now().isoformat()
                change["note"] = f"It ran {len(runs)} times in an hour, so Studio Helper turned it off."
                _LOGGER.warning("Studio Helper turned off %s: it ran %s times in an hour", entity_id, len(runs))
                self.hass.async_create_task(
                    self.hass.services.async_call("automation", "turn_off", {"entity_id": entity_id})
                )
                self._save()

        return self.hass.bus.async_listen("automation_triggered", triggered)


# ---------- Explaining ----------


def _find_entity(hass: HomeAssistant, name: str) -> list[str]:
    """Entity ids a name means: an id, or the words of its name ("porch light")."""
    want = " ".join(re.findall(r"\w+", name.lower()))
    ranked: list[tuple[int, str]] = []
    for state in hass.states.async_all():
        label = " ".join(re.findall(r"\w+", str(state.name).lower()))
        eid = state.entity_id
        if eid == name or label == want:
            ranked.append((0, eid))
        elif want and want in label:
            ranked.append((1, eid))
        elif want and all(w in label or w in eid for w in want.split()):
            ranked.append((2, eid))
    ranked.sort()
    return [eid for _r, eid in ranked]


async def explain(hass: HomeAssistant, name: str, hours: float, only: Callable[[str], bool] | None = None) -> dict[str, Any]:
    """What happened to a device, newest first, and what caused each change. only: which devices may be told."""
    matches = [m for m in _find_entity(hass, name) if only is None or only(m)]
    if not matches:
        return {"error": f"No device matches {name}, or it is private. Try another name."}
    eid = matches[0]
    try:
        from homeassistant.components.logbook.helpers import async_determine_event_types
        from homeassistant.components.logbook.processor import EventProcessor
        from homeassistant.components.recorder import get_instance
    except ImportError:
        return {"error": "Home Assistant's logbook or recorder is off, so there is no history to explain."}
    if "logbook" not in hass.config.components:
        return {"error": "Home Assistant's logbook is off, so there is no history to explain."}
    end = _now()
    start = end - timedelta(hours=min(max(hours, 0.5), 24 * 7))
    processor = EventProcessor(hass, async_determine_event_types(hass, [eid], None), [eid], None, None, True, True)
    rows = await get_instance(hass).async_add_executor_job(processor.get_events, start, end)
    users = {u.id: u.name for u in await hass.auth.async_get_users()}
    events = []
    for row in reversed(rows[-MAX_EXPLAIN:]):
        when = row.get("when")
        at = dt_util.as_local(dt_util.utc_from_timestamp(when)) if isinstance(when, (int, float)) else None
        cause = None
        # The logbook fills in the user of the parent context too, so an automation a person started
        # carries their id: look for the automation or script first.
        if row.get("context_event_type") == "automation_triggered":
            cause = f"the automation \"{row.get('context_name')}\""
            from .manual import automation_config, describe

            said = describe(hass, automation_config(hass, str(row.get("context_entity_id") or ""))).get("text")
            if said:
                cause += f". It works like this: {said}"
            elif row.get("context_source"):
                cause += f", because {row['context_source']}"
        elif row.get("context_event_type") == "script_started":
            cause = f"the script \"{row.get('context_name')}\""
        elif row.get("context_user_id"):
            cause = f"{users.get(row['context_user_id'], 'a person')} (by hand or in an app)"
        elif row.get("context_domain"):
            cause = f"{row.get('context_name') or row.get('context_domain')}"
        events.append({
            "at": at.strftime("%a %H:%M") if at else None,
            "what": row.get("message") or row.get("state"),
            "caused_by": cause or "the device itself or an integration",
        })
    state = hass.states.get(eid)
    out: dict[str, Any] = {"device": state.name if state else eid, "now": state.state if state else None, "events": events}
    if len(matches) > 1:
        out["others"] = names_of(hass, matches[1:5])
    if not events:
        out["note"] = "Nothing happened to it in that time."
    return out


def problems(hass: HomeAssistant) -> dict[str, Any]:
    """The newest warnings and errors in Home Assistant's log, in short."""
    handler = hass.data.get("system_log")
    records = handler.records.to_list() if handler is not None and hasattr(handler, "records") else []
    out = []
    for r in records:
        if r.get("level") not in ("WARNING", "ERROR", "CRITICAL"):
            continue
        message = " ".join(str(m) for m in (r.get("message") or [])[:1])
        out.append({
            "level": str(r.get("level")).lower(),
            "from": r.get("name"),
            "message": message[:300],
            "times": r.get("count"),
            "last": dt_util.as_local(dt_util.utc_from_timestamp(r["timestamp"])).strftime("%a %H:%M") if r.get("timestamp") else None,
        })
        if len(out) >= MAX_PROBLEMS:
            break
    return {"problems": out} if out else {"problems": [], "note": "No warnings or errors in the log since Home Assistant started."}


def automations(hass: HomeAssistant, text: str | None, automation: str | None) -> dict[str, Any]:
    """The automations, or one automation's whole setup, with the home manual's plain sentence for each."""
    from .manual import describe

    component = hass.data.get("automation")
    if automation:
        matches = [automation] if hass.states.get(automation) else [m for m in _find_entity(hass, automation) if m.startswith("automation.")]
        if not matches:
            return {"error": f"No automation matches {automation}."}
        entity = component.get_entity(matches[0]) if component is not None else None
        state = hass.states.get(matches[0])
        config = getattr(entity, "raw_config", None)
        store = hass.data.get(HELPER)
        trial = store.trial_of(state.attributes.get("id") if state else None) if store else None
        out = {"entity_id": matches[0], "name": state.name if state else matches[0], "on": bool(state and state.state == "on")}
        if trial is not None:
            config = trial.get("new")
            out["trying_it_first"] = "It runs quietly: it only notes what it would do until the person makes it real."
        return {**out, "says": describe(hass, config)["text"], "config": config}
    want = (text or "").lower()
    out = []
    for state in hass.states.async_all("automation"):
        if want and want not in str(state.name).lower() and want not in state.entity_id:
            continue
        last = state.attributes.get("last_triggered")
        out.append({"entity_id": state.entity_id, "name": state.name, "on": state.state == "on",
                    "says": describe(hass, getattr(component.get_entity(state.entity_id), "raw_config", None) if component is not None else None)["text"],
                    "last_ran": dt_util.as_local(last).strftime("%a %d %b %H:%M") if isinstance(last, datetime) else None})
    return {"automations": out[:60], "count": len(out)}


# ---------- The tools ----------


class _HelperTool(llm.Tool):
    """A Studio Helper tool. admin_only tools refuse anyone but an administrator; the others also work for the
    person at a wall tablet (Pro), with what they may see and do limited (see Actor)."""

    integration = "hadash"
    read_only = True
    admin_only = True

    def __init__(self) -> None:
        if hasattr(llm, "ToolAnnotations"):
            self.annotations = llm.ToolAnnotations(
                read_only=self.read_only, destructive=False, idempotent=self.read_only, open_world=False
            )

    async def async_call(self, hass: HomeAssistant, tool_input: llm.ToolInput, llm_context: llm.LLMContext) -> Any:
        actor = await actor_of(hass, llm_context)
        if actor is None or (self.admin_only and not actor.admin):
            return _result({"error": "Only a Home Assistant administrator can do this with Studio Helper."}, True)
        try:
            data = await self.run(hass, tool_input.tool_args, actor, llm_context)
        except HelperProblem as err:
            return _result({"error": str(err)}, True)
        except (KeyError, TypeError, ValueError, AttributeError, vol.Invalid) as err:
            # A setup in a shape we did not expect: a plain error the AI can fix, never a broken chat.
            _LOGGER.debug("Studio Helper: %s got input it could not use: %r", self.name, err)
            return _result({"error": f"That input has the wrong shape ({err}). Check the tool's description and try again."}, True)
        return _result(data, "error" in data)

    async def run(self, hass: HomeAssistant, args: dict[str, Any], actor: Actor, llm_context: llm.LLMContext) -> dict[str, Any]:
        raise NotImplementedError


def _result(data: dict[str, Any], error: bool) -> Any:
    tool_result = getattr(llm, "ToolResult", None)
    return tool_result(data=data, error=error) if tool_result else data


class ExplainTool(_HelperTool):
    name = "home_explain"
    admin_only = False
    description = (
        "Why something happened: the recent changes of one device (a light, a door, a switch) with the time and "
        "what caused each one (a person, an automation by name, a script). name: the device as the person said it. "
        "hours: how far back, 24 when left out."
    )
    parameters = vol.Schema({vol.Required("name"): str, vol.Optional("hours", default=24): vol.Coerce(float)})

    async def run(self, hass, args, actor, llm_context):
        only = None
        if not actor.admin:
            from .assistant import _allowed

            only = lambda eid: _allowed(hass, getattr(llm_context, "assistant", None), eid)  # noqa: E731
        return await explain(hass, args["name"], args.get("hours", 24), only)


class FindTool(_HelperTool):
    name = "home_find"
    admin_only = False
    description = "Find devices by name (\"hall light\", \"front door\"): their entity ids, names and states."
    parameters = vol.Schema({vol.Required("name"): str})

    async def run(self, hass, args, actor, llm_context):
        from .assistant import _allowed

        found = [e for e in _find_entity(hass, args["name"])
                 if actor.admin or _allowed(hass, getattr(llm_context, "assistant", None), e)][:12]
        if not found:
            return {"error": f"No device matches {args['name']}, or it is private."}
        return {"devices": [{"entity_id": e, "name": hass.states.get(e).name, "state": hass.states.get(e).state} for e in found]}


class ProblemsTool(_HelperTool):
    name = "home_problems"
    description = "The newest warnings and errors in Home Assistant's log, to find what is wrong."
    parameters = vol.Schema({})

    async def run(self, hass, args, actor, llm_context):
        return problems(hass)


class AutomationsTool(_HelperTool):
    name = "home_automations"
    description = (
        "The home's automations with on or off and when each last ran. text (optional) keeps those whose name has "
        "it. automation (optional): one automation's name or entity id, to read its whole setup."
    )
    parameters = vol.Schema({vol.Optional("text"): str, vol.Optional("automation"): str})

    async def run(self, hass, args, actor, llm_context):
        return automations(hass, args.get("text"), args.get("automation"))


def _proposed(store: HelperStore, p: dict[str, Any]) -> dict[str, Any]:
    out = {"proposal": p["id"], "summary": p["summary"], "touches": p["touches"]}
    if "now" in p:
        out["value_now"] = p["now"]
        out["check"] = ("Check value_now against what the person expects (such as how many lights are on now). If it "
                        "is wrong, fix the template and propose again. Tell the person the value it shows now.")
    if p.get("differs"):
        out["also_changes"] = p["differs"]
        out["tell"] = "Name each part in also_changes that the person did not ask to change, before asking for a yes."
    if p.get("try_first"):
        out["tries_it_first"] = ("Tell the person that it first runs quietly for a few days and changes nothing; Dashboard "
                                 "Studio then says when it would have run, and one tap makes it real. To make it real at "
                                 "once, propose again with try_first false.")
    if p["needs_approval"]:
        out["status"] = ("sent to the administrators' phones for a yes; this tablet also shows it, where an "
                         "administrator can type the tablet PIN. Nothing changes until an administrator approves it. Say "
                         "that in one short sentence.")
    else:
        out["status"] = "waiting for the person's yes"
    left = store.free_left()
    if left is not None:
        out["free_plan"] = f"{left} free change left this month."
    return out


class ProposeTool(_HelperTool):
    name = "home_propose_automation"
    read_only = False
    admin_only = False
    description = (
        "Propose a new automation, or a changed version of an existing one. It changes nothing yet. summary: one "
        "plain sentence for the person, in their language. automation: the whole automation (alias, triggers, "
        "conditions, actions) with real entity ids. replace (optional): the name of the existing automation this "
        "replaces; read it first with home_automations and keep what the person did not ask to change. A new one "
        "tries it first (try_first, true unless the person wants it real at once): it runs quietly for a few days and "
        "only notes when it would have run. would: what it does, in the past tense, for that note, such as "
        "\"turned on the porch light\"."
    )
    parameters = vol.Schema({
        vol.Required("summary"): str, vol.Required("automation"): dict, vol.Optional("replace"): str,
        vol.Optional("try_first", default=True): bool, vol.Optional("would"): str,
    })

    async def run(self, hass, args, actor, llm_context):
        store: HelperStore = hass.data[HELPER]
        op = "edit" if args.get("replace") else "new"
        return _proposed(store, await store.async_propose(
            actor, args.get("summary", ""), "automation", op, args.get("automation"), args.get("replace"),
            try_first=bool(args.get("try_first", True)), would=args.get("would"),
        ))


class ProposeRemovalTool(_HelperTool):
    name = "home_propose_removal"
    read_only = False
    description = (
        "Propose to delete an automation, a scene, a helper or a template sensor. It changes nothing yet. what: "
        "\"automation\", \"scene\", \"helper\" or \"template\". "
        "name: its name. summary: one plain sentence for the person."
    )
    parameters = vol.Schema({vol.Required("what"): vol.In([*KINDS, "helper"]), vol.Required("name"): str, vol.Required("summary"): str})

    async def run(self, hass, args, actor, llm_context):
        store: HelperStore = hass.data[HELPER]
        return _proposed(store, await store.async_propose(actor, args.get("summary", ""), args["what"], "remove", None, args["name"]))


class ProposeSceneTool(_HelperTool):
    name = "home_propose_scene"
    read_only = False
    admin_only = False
    description = (
        "Propose a new scene (or a changed version of an existing one). It changes nothing yet. summary: one plain "
        "sentence. scene: {name, icon (optional), entities: {entity_id: state, or {state, brightness, color_temp_kelvin, "
        "...}}} with real entity ids. replace (optional): the name of the existing scene this replaces."
    )
    parameters = vol.Schema({vol.Required("summary"): str, vol.Required("scene"): dict, vol.Optional("replace"): str})

    async def run(self, hass, args, actor, llm_context):
        store: HelperStore = hass.data[HELPER]
        op = "edit" if args.get("replace") else "new"
        return _proposed(store, await store.async_propose(actor, args.get("summary", ""), "scene", op, args.get("scene"), args.get("replace")))


class HelpersTool(_HelperTool):
    name = "home_helpers"
    description = (
        "The home's helpers: toggles, numbers, dropdowns, texts, dates and times, buttons, timers, counters and weekly "
        "schedules, with their state. name (optional): one helper's name, to read its whole setup."
    )
    parameters = vol.Schema({vol.Optional("name"): str})

    async def run(self, hass, args, actor, llm_context):
        return helpers(hass, args.get("name"))


class ProposeHelperTool(_HelperTool):
    name = "home_propose_helper"
    read_only = False
    description = (
        "Propose a new helper, or a changed version of one. It changes nothing yet. summary: one plain sentence. "
        "helper: {type, name, icon (optional), and the type's settings}. type is one of: input_boolean (a toggle), "
        "input_number (min, max, step, mode slider or box, unit_of_measurement), input_select (options: a list), "
        "input_text (min, max, mode text or password), input_datetime (has_date, has_time), input_button, timer "
        "(duration such as \"00:10:00\", restore), counter (initial, step, minimum, maximum), schedule (monday to "
        "sunday: lists of {from: \"07:00:00\", to: \"09:00:00\"}). replace (optional): the name of the helper this "
        "replaces; read it first with home_helpers and keep what the person did not ask to change."
    )
    parameters = vol.Schema({vol.Required("summary"): str, vol.Required("helper"): dict, vol.Optional("replace"): str})

    async def run(self, hass, args, actor, llm_context):
        store: HelperStore = hass.data[HELPER]
        op = "edit" if args.get("replace") else "new"
        return _proposed(store, await store.async_propose(actor, args.get("summary", ""), "helper", op, args.get("helper"), args.get("replace")))


class ProposeTemplateTool(_HelperTool):
    name = "home_propose_template"
    read_only = False
    description = (
        "Propose a new template sensor (a value worked out from other devices), or a changed version of one Studio "
        "Helper made. It goes in Studio Helper's own package file. It changes nothing yet. summary: one plain "
        "sentence. template: {type: sensor or binary_sensor, name, state: a Jinja template with real entity ids "
        "(to count lights that are on: \"{{ states.light | selectattr('state', 'eq', 'on') | list | count }}\"), "
        "unit_of_measurement, device_class, icon (all optional)}. replace (optional): the name of the template sensor "
        "this replaces."
    )
    parameters = vol.Schema({vol.Required("summary"): str, vol.Required("template"): dict, vol.Optional("replace"): str})

    async def run(self, hass, args, actor, llm_context):
        store: HelperStore = hass.data[HELPER]
        op = "edit" if args.get("replace") else "new"
        return _proposed(store, await store.async_propose(actor, args.get("summary", ""), "template", op, args.get("template"), args.get("replace")))


class RoomsTool(_HelperTool):
    name = "home_rooms"
    description = (
        "The rooms (areas) with the devices in each, and the devices in no room. room (optional): only that room."
    )
    parameters = vol.Schema({vol.Optional("room"): str})

    async def run(self, hass, args, actor, llm_context):
        from .helper_rooms import rooms

        return rooms(hass, args.get("room"))


class ProposeRoomsTool(_HelperTool):
    name = "home_propose_rooms"
    read_only = False
    description = (
        "Propose new names for devices and moves to rooms, many at once, as one change with Undo. It changes nothing "
        "yet. summary: one plain sentence. moves: [{entity_id, name (optional), room (optional)}]. A room that does "
        "not exist yet is made. The entity id never changes, so nothing breaks."
    )
    parameters = vol.Schema({vol.Required("summary"): str, vol.Required("moves"): list})

    async def run(self, hass, args, actor, llm_context):
        store: HelperStore = hass.data[HELPER]
        p = await store.async_propose(actor, args.get("summary", ""), "rooms", "edit", {"moves": args["moves"]})
        out = _proposed(store, p)
        out.pop("tell", None)
        out["changes"] = out.pop("also_changes", [])
        out["tell_changes"] = "Read the changes to the person as a short list before asking for a yes."
        return out


class ApplyTool(_HelperTool):
    name = "home_apply"
    read_only = False
    admin_only = False
    description = "Do a proposed change, only after the person clearly said yes to it. proposal: its id."
    parameters = vol.Schema({vol.Required("proposal"): str})

    async def run(self, hass, args, actor, llm_context):
        store: HelperStore = hass.data[HELPER]
        change = await store.async_apply(args["proposal"], actor)
        return {"done": change["summary"], "undo": "in Dashboard Studio's Changes list, or by saying \"undo that\""}


class UndoTool(_HelperTool):
    name = "home_undo"
    read_only = False
    description = "Undo a change Studio Helper made. change (optional): its id; without it, the newest change."
    parameters = vol.Schema({vol.Optional("change"): str})

    async def run(self, hass, args, actor, llm_context):
        store: HelperStore = hass.data[HELPER]
        change = await store.async_undo(args.get("change"))
        return {"undone": change["summary"], "note": change.get("note")}


def helper_tools(admin: bool = True) -> list[llm.Tool]:
    tools: list[llm.Tool] = [FindTool(), ExplainTool(), ProblemsTool(), AutomationsTool(), ProposeTool(), ProposeRemovalTool(),
                             ProposeSceneTool(), HelpersTool(), ProposeHelperTool(), ProposeTemplateTool(), RoomsTool(), ProposeRoomsTool(), ApplyTool(), UndoTool()]
    return tools if admin else [t for t in tools if not t.admin_only]


async def async_setup_helper(hass: HomeAssistant) -> None:
    store = HelperStore(hass)
    await store.async_load()
    hass.data[HELPER] = store
    stop_guard = store.async_start_guard()
    stop_trials = store.async_start_trials()

    def stop() -> None:
        stop_guard()
        stop_trials()

    from .helper_morning import async_start_morning

    stop_morning = async_start_morning(hass, store)
    from . import helper_phone

    helper_phone.async_register(hass)
    stop_phone = helper_phone.async_start_phone(hass, store)

    def stop_all(_e: Event) -> None:
        stop()
        stop_morning()
        stop_phone()

    hass.bus.async_listen_once("homeassistant_stop", stop_all)
