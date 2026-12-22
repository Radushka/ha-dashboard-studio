"""Studio Helper at the wall, child-proof: the wall never decides who is an administrator.

Everything asked at a wall tablet waits for a yes. The yes comes from an administrator's phone: a notification
from the Home Assistant app with Approve and No. Home Assistant tells us which user's phone pressed the button
(the phone's own sign-in), so only an administrator's phone can say yes. Approve in Dashboard Studio still works.

The wall tile (the "changes" card) shows what waits and what changed today, in plain sentences, and can ask the
phones again. It cannot approve or undo anything.
"""

from __future__ import annotations

from collections.abc import Callable
import logging
import time
from typing import Any

import voluptuous as vol

from homeassistant.components import websocket_api
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.util import dt as dt_util
from homeassistant.util import slugify

from .helper import HELPER, Actor, HelperProblem, HelperStore

_LOGGER = logging.getLogger(__name__)

YES = "HADASH_HELPER_YES_"
NO = "HADASH_HELPER_NO_"
ASK_AGAIN_SECONDS = 60
TODAY_MAX = 6


# A Fire tablet with the Home Assistant app signed in as an administrator hangs on a wall: anyone there could press
# Approve or Open on it. Amazon makes no phones, so its maker (or its model, KF...) says so for sure. Nothing is
# guessed from names: a personal iPad, or a phone with any name, still gets every message (15 Dec 2026).


def is_wall_device(data: dict[str, Any]) -> bool:
    """True for a Fire tablet (made by Amazon), which is a wall screen and never a person's phone."""
    model = str(data.get("model") or "")
    maker = str(data.get("manufacturer") or "")
    return maker.strip().lower() == "amazon" or model.strip().upper().startswith("KF")


async def admin_phones(hass: HomeAssistant) -> list[tuple[str, str]]:
    """(user id, notify service) of every phone (or computer) with the Home Assistant app signed in as an
    administrator. Fire tablets never count, even when they are signed in as an administrator."""
    out: list[tuple[str, str]] = []
    for entry in hass.config_entries.async_entries("mobile_app"):
        user_id, name = entry.data.get("user_id"), entry.data.get("device_name")
        if not user_id or not name or is_wall_device(entry.data):
            continue
        user = await hass.auth.async_get_user(user_id)
        service = f"mobile_app_{slugify(name)}"
        if user is not None and user.is_active and user.is_admin and hass.services.has_service("notify", service):
            out.append((user_id, service))
    return out


async def async_ask_phones(hass: HomeAssistant, proposal: dict[str, Any]) -> int:
    """Sends the proposal to the administrators' phones with Approve and No. Returns how many phones."""
    phones = await admin_phones(hass)
    where = proposal.get("wall")
    who = proposal.get("by")
    asked = f"{who} asked at {where}" if who and where else f"Asked at {where}" if where else "Studio Helper asks"
    for _user, service in phones:
        try:
            await hass.services.async_call(
                "notify",
                service,
                {
                    "title": "Studio Helper waits for your yes",
                    "message": f"{asked}: {proposal['summary']}",
                    "data": {
                        "tag": f"studio_helper_{proposal['id']}",
                        # A plain tap opens the change with Approve and No (iPhone: url, Android: clickAction). The
                        # buttons on the message itself show only on a long press on iPhone.
                        "url": f"/hadash/index.html?approve={proposal['id']}",
                        "clickAction": f"/hadash/index.html?approve={proposal['id']}",
                        "actions": [
                            {"action": f"{YES}{proposal['id']}", "title": "Approve"},
                            {"action": f"{NO}{proposal['id']}", "title": "No"},
                        ],
                    },
                },
                blocking=False,
            )
        except Exception:  # noqa: BLE001 - one phone that fails must not stop the others
            _LOGGER.warning("Studio Helper could not reach %s", service)
    proposal["phoned"] = time.time()
    proposal["phones"] = len(phones)
    return len(phones)


async def _clear_phones(hass: HomeAssistant, proposal_id: str) -> None:
    for _user, service in await admin_phones(hass):
        try:
            await hass.services.async_call(
                "notify", service, {"message": "clear_notification", "data": {"tag": f"studio_helper_{proposal_id}"}},
                blocking=False,
            )
        except Exception:  # noqa: BLE001
            pass


@callback
def async_start_phone(hass: HomeAssistant, store: HelperStore) -> Callable[[], None]:
    """Listens for Approve and No pressed on a phone."""

    async def pressed(event: Event) -> None:
        action = str(event.data.get("action") or "")
        if not action.startswith((YES, NO)):
            return
        proposal_id = action[len(YES):] if action.startswith(YES) else action[len(NO):]
        user = await hass.auth.async_get_user(event.context.user_id) if event.context.user_id else None
        if user is None or not user.is_admin:
            _LOGGER.warning("Studio Helper: a phone that is not an administrator's answered a proposal; ignored")
            return
        if action.startswith(NO):
            store.dismiss(proposal_id)
        else:
            try:
                await store.async_apply(proposal_id, Actor(user.name, True, None), approved=True)
            except HelperProblem as err:
                from homeassistant.components import persistent_notification

                persistent_notification.async_create(
                    hass, f"Studio Helper could not do it: {err}", title="Studio Helper", notification_id=f"studio_helper_{proposal_id}"
                )
        await _clear_phones(hass, proposal_id)

    return hass.bus.async_listen("mobile_app_notification_action", pressed)


# ---------- The wall tile ----------


def wall_view(store: HelperStore) -> dict[str, Any]:
    """Plain sentences only: what waits for a yes, and what changed today. No ids that could undo anything."""
    data = store.public()
    today = dt_util.now().date()
    changes = []
    for c in data["changes"]:
        at = dt_util.parse_datetime(c.get("at") or "")
        if at and dt_util.as_local(at).date() == today and not c.get("undone"):
            changes.append({"summary": c["summary"], "at": c["at"], "kind": c.get("kind"), "op": c.get("op")})
    pending = [
        {"id": p["id"], "summary": p["summary"], "at": p["at"], "from": p.get("from"), "morning": p.get("morning", False)}
        for p in data["pending"] if p["needs_approval"]
    ]
    # Try it first: an administrator already said yes to these, so the wall may make one real (never undo it).
    trying = [
        {"id": c["id"], "summary": c["summary"], "would_text": c.get("would_text"), "last": c["would"][-1]}
        for c in data["changes"] if c.get("trial") and not c.get("undone") and c.get("would")
    ]
    lock = store.hass.data.get("hadash_tablet_lock")
    return {"pending": pending, "today": changes[:TODAY_MAX], "trying": trying[:TODAY_MAX],
            "pin": bool(lock is not None and lock.has_pin)}


@websocket_api.websocket_command({vol.Required("type"): "hadash/helper/wall/subscribe"})
@callback
def ws_wall_subscribe(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    store: HelperStore | None = hass.data.get(HELPER)
    if store is None:
        connection.send_error(msg["id"], "not_ready", "Studio Helper is not ready")
        return

    @callback
    def forward(_data: dict[str, Any]) -> None:
        connection.send_message(websocket_api.event_message(msg["id"], wall_view(store)))

    connection.subscriptions[msg["id"]] = store.async_listen(forward)
    connection.send_result(msg["id"])
    forward({})


@websocket_api.websocket_command({vol.Required("type"): "hadash/helper/wall/ask", vol.Required("proposal"): str})
@websocket_api.async_response
async def ws_wall_ask(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """Ask the administrators' phones (again). Anyone at the wall may ask; only a phone can say yes."""
    store: HelperStore = hass.data[HELPER]
    proposal = next((p for p in store._live_proposals() if p["id"] == msg["proposal"] and p["needs_approval"]), None)
    if proposal is None:
        connection.send_error(msg["id"], "not_found", "That is no longer waiting")
        return
    if time.time() - proposal.get("phoned", 0) < ASK_AGAIN_SECONDS:
        connection.send_result(msg["id"], {"phones": proposal.get("phones", 0), "again": False})
        return
    phones = await async_ask_phones(hass, proposal)
    connection.send_result(msg["id"], {"phones": phones, "again": True})


@websocket_api.websocket_command({vol.Required("type"): "hadash/helper/wall/real", vol.Required("change"): str})
@websocket_api.async_response
async def ws_wall_real(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """One tap at the wall: an automation an administrator approved to try first now really does it."""
    store: HelperStore = hass.data[HELPER]
    try:
        await store.async_make_real(msg["change"])
    except HelperProblem as err:
        connection.send_error(msg["id"], "cannot_make_real", str(err))
        return
    connection.send_result(msg["id"])


@websocket_api.websocket_command(
    {vol.Required("type"): "hadash/helper/wall/approve", vol.Required("proposal"): str, vol.Required("pin"): str}
)
@websocket_api.async_response
async def ws_wall_approve(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """An administrator at the wall types the tablet PIN: the change is approved there, with no trip to the studio.
    Home Assistant checks the PIN (the same wrong-try wait as the tablet lock). Without a PIN, only a phone says yes."""
    from .tablet_lock import KEY as LOCK

    store: HelperStore = hass.data[HELPER]
    proposal = next((p for p in store._live_proposals() if p["id"] == msg["proposal"] and p["needs_approval"]), None)
    if proposal is None:
        connection.send_error(msg["id"], "not_found", "That is no longer waiting")
        return
    lock = hass.data.get(LOCK)
    if lock is None or not lock.has_pin:
        connection.send_error(msg["id"], "no_pin", "This home has no tablet PIN")
        return
    checked = lock.check(msg["pin"], f"helper {proposal.get('wall') or ''}", always=True)
    if not checked.get("ok"):
        connection.send_result(msg["id"], checked)
        return
    try:
        await store.async_apply(proposal["id"], Actor(f"PIN at {proposal.get('wall') or 'a tablet'}", True, None), approved=True)
    except HelperProblem as err:
        connection.send_error(msg["id"], "cannot_apply", str(err))
        return
    connection.send_result(msg["id"], {"ok": True})


def async_register(hass: HomeAssistant) -> None:
    websocket_api.async_register_command(hass, ws_wall_subscribe)
    websocket_api.async_register_command(hass, ws_wall_ask)
    websocket_api.async_register_command(hass, ws_wall_real)
    websocket_api.async_register_command(hass, ws_wall_approve)
