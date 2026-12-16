"""Publish from the wall: a change made by voice at a wall tablet goes live from that tablet (Radu, 2026-11-29).

An assistant's change goes to the studio's draft first (draft.py), so a voice mistake never changes every tablet
at once. The tablet that asked shows the change at once on its own screen, with a small bar: Publish or Not now.
A tap, or "publish" or "keep this look" by voice, sends it out: only the screens it changes take it (reach). Undo puts the version before back.

Only a draft that holds nothing but the assistant's changes may be published here (DraftStore.wall_ready). Studio
work in progress is never sent out from a wall. The tablet sends the project with the whole look put on (the
assistant names a look; its wallpaper, fonts and glass come from the renderer's list of looks), and Home Assistant
checks that only look values differ from the draft.
"""

from __future__ import annotations

import copy
from typing import Any

import voluptuous as vol

from homeassistant.components import websocket_api
from homeassistant.core import HomeAssistant, callback

from .const import DOMAIN, DRAFT
from .draft import DraftStore
from .layout import LayoutStore

# The values a tablet may fill in for a look the assistant named (LOOK_KEYS in renderer/src/lib/looks.ts).
LOOK_FILL = ("style", "font", "clockFont", "icons", "accent", "wallpaper", "wallpaperDim", "wallpaperImage", "glass", "menuPanel")
# What every screen takes from the main layout as it is (HOUSE_THEME_KEYS in renderer/src/lib/screens.ts).
HOUSE_FILL = ("moments", "language", "guest", "voiceLanguages", "views", "brightness", "rental", "guard")
# The last publish from a wall, so Undo can put the version before back: {"published": revision, "before": revision}.
UNDO = "hadash_wall_undo"
MAX_LAYOUT = 2_000_000


class WallProblem(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def _without_fill(project: dict[str, Any]) -> dict[str, Any]:
    """The project without the values a tablet fills in for a look, to compare what really changed."""
    out = copy.deepcopy(project)
    theme = out.get("theme") or {}
    for k in LOOK_FILL:
        theme.pop(k, None)
    for screen in out.get("screens") or []:
        layout = screen.get("layout") or {}
        layout.pop("mainTemperature", None)
        st = layout.get("theme") or {}
        for k in (*LOOK_FILL, *HOUSE_FILL):
            st.pop(k, None)
        if not screen.get("ownLook"):
            st.pop("look", None)
            st.pop("lookOption", None)
        if "theme" in layout and not st:
            layout.pop("theme")
    if "theme" in out and not theme:
        out.pop("theme")
    return out


def reach(live: dict[str, Any] | None, draft: dict[str, Any]) -> dict[str, Any]:
    """Which screens a publish of draft changes: {"every": bool, "main": bool, "screens": [names]}.

    A screen with its own layout changes only when its own layout changed (Radu, 2026-12-11: Nabu said a change to
    the kitchen TV went to every tablet). "main" is the main layout, for the tablets without their own screen. The
    house values (language, guest mode...) reach every screen; the house look every screen without its own look.
    """
    a, b = _without_fill(live or {}), _without_fill(draft)
    before = {s["id"]: s for s in a.get("screens") or [] if isinstance(s, dict) and s.get("id")}
    screens = [s for s in b.get("screens") or [] if isinstance(s, dict) and s.get("id")]
    ta, tb = a.get("theme") or {}, b.get("theme") or {}
    house = any(ta.get(k) != tb.get(k) for k in HOUSE_FILL)
    look = any(ta.get(k) != tb.get(k) for k in (*LOOK_FILL, "look", "lookOption"))
    names = []
    for s in screens:
        if before.get(s["id"]) != s or (look and not s.get("ownLook")):
            names.append(str(s.get("name") or s["id"]))
    rest = ({k: v for k, v in a.items() if k != "screens"}, {k: v for k, v in b.items() if k != "screens"})
    main = look or rest[0] != rest[1]
    every = house or (main and len(names) == len(screens))
    return {"every": every, "main": main and not every, "screens": [] if every else names}


def reach_words(r: dict[str, Any]) -> str:
    """The reach in words, for the assistant: "After Publish, only Kitchen TV changes." """
    if r["every"]:
        return "After Publish, every screen changes."
    parts = list(r["screens"])
    if r["main"]:
        parts.append("the tablets without their own screen")
    if not parts:
        return "Publish changes no screen."
    names = parts[0] if len(parts) == 1 else ", ".join(parts[:-1]) + " and " + parts[-1]
    return f"After Publish, only {names} {'changes' if len(parts) == 1 and not r['main'] else 'change'}. The other screens stay as they are."


def same_but_look(sent: dict[str, Any], draft: dict[str, Any]) -> bool:
    """True when the tablet's project is the draft, with only the look's own values filled in."""
    return _without_fill(sent) == _without_fill(draft)


def _guard(hass: HomeAssistant, user: Any) -> LayoutStore:
    if user is None:
        raise WallProblem("unauthorized", "Sign in first.")
    store: LayoutStore = hass.data[DOMAIN]
    if not store.layout:
        raise WallProblem("no_layout", "Nothing was published yet.")
    if store.layout.get("wallChanges") == "off":
        raise WallProblem("locked", "Changes on the wall are turned off in the studio.")
    from .websocket import guest_mode_on  # websocket.py registers these commands

    if guest_mode_on(hass):
        raise WallProblem("guest", "Not while guest mode is on.")
    return store


def pending(hass: HomeAssistant) -> dict[str, Any]:
    """What waits in the draft for a wall: {waiting, ready, note, change, updated, project}.

    waiting: there are changes nobody published yet. ready: a wall may publish them (only the assistant's).
    """
    store: LayoutStore = hass.data[DOMAIN]
    drafts: DraftStore = hass.data[DRAFT]
    revision = int(store.data.get("revision", 0))
    project = drafts.project_for(revision)
    ready = drafts.wall_ready(revision)
    return {
        "waiting": project is not None,
        "ready": ready,
        "note": drafts.data.get("note") if project is not None else None,
        "change": drafts.change,
        "updated": drafts.data.get("wall_at") or drafts.data.get("updated"),
        "revision": revision,
        "project": project if ready else None,
        "reach": reach(store.layout, project) if project is not None else None,
    }


async def async_publish(hass: HomeAssistant, user: Any, project: dict[str, Any], change: int) -> dict[str, Any]:
    """Publishes the assistant's draft, with the look the tablet filled in. Undo then puts the version before back."""
    store = _guard(hass, user)
    drafts: DraftStore = hass.data[DRAFT]
    before = int(store.data.get("revision", 0))
    draft = drafts.project_for(before)
    if draft is None:
        raise WallProblem("nothing", "There is nothing new to publish.")
    if not drafts.wall_ready(before):
        raise WallProblem("studio", "The studio has other changes waiting. Publish them in the studio.")
    if change != drafts.change:
        raise WallProblem("changed", "The change was changed again. Try once more.")
    if len(str(project)) > MAX_LAYOUT or not same_but_look(project, draft):
        raise WallProblem("not_draft", "This is not the change that waits.")
    data = await store.async_publish(project, getattr(user, "name", None))
    drafts.clear()
    hass.data[UNDO] = {"published": data["revision"], "before": before}
    return {"revision": data["revision"], "undo": before}


async def async_undo(hass: HomeAssistant, user: Any, revision: int) -> dict[str, Any]:
    """Puts back the version before a publish from the wall, while nothing newer was published."""
    store = _guard(hass, user)
    last = hass.data.get(UNDO) or {}
    if last.get("published") != revision or int(store.data.get("revision", 0)) != revision:
        raise WallProblem("moved", "Something newer was published since. Undo it in the studio.")
    old = store.version(int(last["before"]))
    if not old or not old.get("layout"):
        raise WallProblem("gone", "The version before is not kept any more.")
    data = await store.async_publish(copy.deepcopy(old["layout"]), getattr(user, "name", None))
    hass.data.pop(UNDO, None)
    return {"revision": data["revision"]}


@websocket_api.websocket_command({vol.Required("type"): "hadash/wall/pending"})
@callback
def ws_wall_pending(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """What waits for this wall to publish. Any signed-in user, as a wall tablet often is not an admin."""
    if connection.user is None:
        connection.send_error(msg["id"], "unauthorized", "Sign in first.")
        return
    connection.send_result(msg["id"], pending(hass))


@websocket_api.websocket_command(
    {vol.Required("type"): "hadash/wall/publish", vol.Required("project"): dict, vol.Required("change"): int}
)
@websocket_api.async_response
async def ws_wall_publish(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """A tap on Publish, or "publish" by voice, at a wall tablet."""
    try:
        result = await async_publish(hass, connection.user, msg["project"], msg["change"])
    except WallProblem as err:
        connection.send_error(msg["id"], err.code, str(err))
        return
    connection.send_result(msg["id"], result)


@websocket_api.websocket_command({vol.Required("type"): "hadash/wall/undo", vol.Required("revision"): int})
@websocket_api.async_response
async def ws_wall_undo(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """Undo, or "undo" by voice, right after a publish from the wall."""
    try:
        result = await async_undo(hass, connection.user, msg["revision"])
    except WallProblem as err:
        connection.send_error(msg["id"], err.code, str(err))
        return
    connection.send_result(msg["id"], result)
