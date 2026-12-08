"""Keep it from your phone: a change made by voice that nobody kept goes to the administrators' phones (Radu, 7 Dec 2026).

A change asked for by voice shows on the screen that asked for two minutes (wall_publish.py). When nobody says
"keep it" or "publish" in that time, the screen quietly goes back, and the change waits in the studio's draft.
Then every administrator's phone gets one notification from the Home Assistant app: "Keep the new change?" with
Publish and Not now. Home Assistant tells us which user's phone pressed the button, so only an administrator's
phone can publish. Not now leaves the change in the studio's draft, where Publish still works.

Only a draft that holds nothing but the assistant's changes goes out this way (DraftStore.wall_ready), the same
rule as at a wall. A new look that a screen has not filled in yet (its wallpaper, fonts and glass) waits for the
studio, as only a screen knows a look's full values.
"""

from __future__ import annotations

from collections.abc import Callable
import logging
from typing import Any

from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import CALLBACK_TYPE, Event, HomeAssistant, callback
from homeassistant.helpers.event import async_call_later

from .const import DOMAIN, DRAFT
from .draft import DraftStore
from .layout import LayoutStore

_LOGGER = logging.getLogger(__name__)

YES = "HADASH_KEEP_YES_"
NO = "HADASH_KEEP_NO_"
TAG = "dashboard_studio_keep"
# The screen tries a change on for 2 minutes (TRY_MS in renderer/src/lib/wallPublish.svelte.ts), then a little more.
ASK_AFTER = 135


def look_is_live(project: dict[str, Any], live: dict[str, Any]) -> bool:
    """True when the draft keeps the live look on every screen, so it can go out without a screen filling it in."""
    def looks(doc: dict[str, Any]) -> list[Any]:
        out = [(doc.get("theme") or {}).get("look")]
        for screen in doc.get("screens") or []:
            if isinstance(screen, dict):
                layout = screen.get("layout") if isinstance(screen.get("layout"), dict) else screen
                out.append(((layout or {}).get("theme") or {}).get("look"))
        return out

    return looks(project) == looks(live)


async def _say(hass: HomeAssistant, title: str, message: str, actions: list[dict[str, str]] | None = None) -> int:
    from .helper_phone import admin_phones

    phones = await admin_phones(hass)
    for _user, service in phones:
        data: dict[str, Any] = {"tag": TAG}
        if actions:
            data["actions"] = actions
        try:
            await hass.services.async_call("notify", service, {"title": title, "message": message, "data": data}, blocking=False)
        except Exception:  # noqa: BLE001 - one phone that fails must not stop the others
            _LOGGER.warning("Dashboard Studio could not reach %s", service)
    return len(phones)


async def _clear(hass: HomeAssistant) -> None:
    from .helper_phone import admin_phones

    for _user, service in await admin_phones(hass):
        try:
            await hass.services.async_call("notify", service, {"message": "clear_notification", "data": {"tag": TAG}}, blocking=False)
        except Exception:  # noqa: BLE001
            pass


async def async_publish_from_phone(hass: HomeAssistant, user: Any, change: int) -> str:
    """Publishes the assistant's draft for an administrator's phone. Returns the words for the phone."""
    from .wall_publish import UNDO, WallProblem, _guard

    try:
        store = _guard(hass, user)
    except WallProblem as err:
        return str(err)
    drafts: DraftStore = hass.data[DRAFT]
    before = int(store.data.get("revision", 0))
    project = drafts.project_for(before)
    if project is None:
        return "It was published already, or something newer came."
    if not drafts.wall_ready(before) or drafts.change != change:
        return "The change was changed again. Publish it in the studio."
    if not look_is_live(project, store.layout or {}):
        return "A new look waits. Publish it in the studio, or say keep it at a screen."
    data = await store.async_publish(project, getattr(user, "name", None))
    drafts.clear()
    hass.data[UNDO] = {"published": data["revision"], "before": before}
    return ""


@callback
def async_start_keep_phone(hass: HomeAssistant) -> Callable[[], None]:
    """Asks the phones when a change by voice was not kept, and listens for Publish and Not now."""
    drafts: DraftStore = hass.data[DRAFT]
    store: LayoutStore = hass.data[DOMAIN]
    later: dict[str, CALLBACK_TYPE | None] = {"cancel": None}

    async def ask(change: int) -> None:
        revision = int(store.data.get("revision", 0))
        if drafts.change != change or not drafts.wall_ready(revision):
            return  # Kept at the screen, changed again, or the studio took it over.
        note = drafts.data.get("note") or "A change asked for by voice."
        await _say(
            hass,
            "Keep the new change?",
            f"{note} It is not on your screens yet.",
            [{"action": f"{YES}{change}", "title": "Publish"}, {"action": f"{NO}{change}", "title": "Not now"}],
        )

    @callback
    def changed(public: dict[str, Any]) -> None:
        if later["cancel"]:
            later["cancel"]()
            later["cancel"] = None
        if not drafts.data.get("wall"):
            return
        change = int(public.get("change") or 0)

        @callback
        def fire(_now: Any) -> None:
            later["cancel"] = None
            hass.async_create_task(ask(change))

        later["cancel"] = async_call_later(hass, ASK_AFTER, fire)

    async def pressed(event: Event) -> None:
        action = str(event.data.get("action") or "")
        if not action.startswith((YES, NO)):
            return
        user = await hass.auth.async_get_user(event.context.user_id) if event.context.user_id else None
        if user is None or not user.is_admin:
            _LOGGER.warning("Dashboard Studio: a phone that is not an administrator's answered Keep; ignored")
            return
        await _clear(hass)
        if action.startswith(NO):
            return
        try:
            change = int(action[len(YES):])
        except ValueError:
            return
        problem = await async_publish_from_phone(hass, user, change)
        if problem:
            await _say(hass, "Not published", problem)

    stop_draft = drafts.async_listen(changed)
    stop_bus = hass.bus.async_listen("mobile_app_notification_action", pressed)

    @callback
    def stop(_event: Event | None = None) -> None:
        stop_draft()
        stop_bus()
        if later["cancel"]:
            later["cancel"]()
            later["cancel"] = None

    # A waiting question must not outlive Home Assistant (and the tests' check for lingering timers).
    hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, stop)
    return stop
