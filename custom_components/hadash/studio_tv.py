"""The Studio's list of screens on the wall: Studio TV on Apple TVs, and the wall app on tablets and Fire TVs.

Each Apple TV with Studio TV says hello when the app opens ("hadash/studiotv/hello", a subscription): its own id "tv"
(made on the TV once), its name ("Living Room", the Apple TV's name) and its model. Home Assistant keeps them in
.storage/hadash.studio_tvs with the room (from the name, as the wall tablets) and the screen picked for it.

The wall app (Android and Fire tablets, Fire TV, iPad) says hello the same way with kind "wall" and the screen it
shows now: a tablet picks its own screen once, and the Studio can change it later.

The Studio lists them ("hadash/studiotv/list") and picks a screen for one ("hadash/studiotv/set"). The TV hears the
choice at once on its hello subscription and shows that screen; a screen picked on the TV itself is sent the same
way, so both always agree. "" means the TV chooses by itself (a screen set to Apple TV, else one named TV).
"""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any

import voluptuous as vol

from homeassistant.components import websocket_api
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import area_registry as ar, device_registry as dr
from homeassistant.helpers.storage import Store

from .const import DOMAIN
from .satellite import room_of

KEY = "hadash_studio_tvs"
STORAGE_KEY = "hadash.studio_tvs"
TV_ID = vol.All(str, vol.Length(min=8, max=64))
NAME = vol.All(str, vol.Length(max=60))
# Seen within this long: shown as on in the Studio (a TV that sleeps closes its link).
ONLINE = 120


class StudioTvs:
    """The Apple TVs with Studio TV, their rooms and screens, and the ones connected now."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self._store: Store[dict[str, Any]] = Store(hass, 1, STORAGE_KEY)
        self.tvs: dict[str, dict[str, Any]] = {}
        self._links: dict[str, dict[int, Callable[[dict[str, Any]], None]]] = {}
        # Each connected Apple TV's websocket, for the talk typed or dictated on it (Ask): its screen commands go there.
        self._connections: dict[str, int] = {}
        self._next = 0

    async def async_load(self) -> None:
        data = await self._store.async_load() or {}
        self.tvs = {k: v for k, v in (data.get("tvs") or {}).items() if isinstance(v, dict)}

    def _save(self) -> None:
        self._store.async_delay_save(lambda: {"tvs": self.tvs}, 2)

    @callback
    def hello(self, tv_id: str, name: str, model: str, send: Callable[[dict[str, Any]], None], kind: str = "appletv",
              screen: str | None = None, address: str = "", connection: int = 0) -> Callable[[], None]:
        tv = self.tvs.setdefault(tv_id, {"screen": ""})
        tv["kind"] = kind
        if screen is not None:
            # A wall tablet tells which screen it shows: that is the truth for it.
            tv["screen"] = screen
        default = "Apple TV" if kind == "appletv" else "Tablet"
        tv["name"] = name or tv.get("name") or default
        tv["model"] = model or tv.get("model") or default
        if "room" not in tv:
            tv["room"] = room_of(self.hass, tv["name"]) or ""
        if not tv["room"] and kind == "appletv" and address:
            # tvOS names every Apple TV "Apple TV": its room comes from Home Assistant's Apple TV player at its address.
            from .ears import entity_area  # noqa: PLC0415
            from .media_move import apple_tv_at  # noqa: PLC0415

            atv = apple_tv_at(self.hass, address.removeprefix("ip:"))
            tv["room"] = (entity_area(self.hass, atv) if atv else None) or ""
        tv["seen"] = time.time()
        self._save()
        self._next += 1
        link = self._next
        self._links.setdefault(tv_id, {})[link] = send
        device = self._device(tv_id, tv) if kind == "appletv" else None
        if connection:
            self._connections[tv_id] = connection
        send({"screen": tv.get("screen", ""), **({"device_id": device} if device else {})})

        @callback
        def leave() -> None:
            self._links.get(tv_id, {}).pop(link, None)
            if not self._links.get(tv_id):
                self._connections.pop(tv_id, None)
            if tv_id in self.tvs:
                self.tvs[tv_id]["seen"] = time.time()
                self._save()

        return leave

    @callback
    def set_screen(self, tv_id: str, screen: str) -> bool:
        tv = self.tvs.get(tv_id)
        if tv is None:
            return False
        tv["screen"] = screen
        self._save()
        for send in list(self._links.get(tv_id, {}).values()):
            send({"screen": screen})
        return True

    @callback
    def tell(self, tv_id: str, event: dict[str, Any]) -> bool:
        """Sends something to a TV that is connected now (Move to… opens a video there). False when it is not."""
        links = list(self._links.get(tv_id, {}).values())
        for send in links:
            send(event)
        return bool(links)

    def _device(self, tv_id: str, tv: dict[str, Any]) -> str | None:
        """The Apple TV's device in Home Assistant: Assist runs with it when someone asks on the TV, so the
        assistant knows which screen they look at (assistant.shown_screen)."""
        entry = next(iter(self.hass.config_entries.async_entries(DOMAIN)), None)
        if entry is None:
            return None
        area = tv.get("room") or None
        device = dr.async_get(self.hass).async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={(DOMAIN, tv_id)},
            name="Studio TV",
            manufacturer="Lukaps",
            model="Studio TV on Apple TV",
            suggested_area=(a.name if area and (a := ar.async_get(self.hass).async_get_area(area)) else None),
        )
        return device.id

    def connection_of_device(self, device_id: str) -> int | None:
        """The websocket of the connected Apple TV with this device."""
        device = dr.async_get(self.hass).async_get(device_id)
        if device is None:
            return None
        tv_id = next((i for d, i in device.identifiers if d == DOMAIN and i in self.tvs), None)
        return self._connections.get(tv_id) if tv_id else None

    def connected(self, tv_id: str) -> bool:
        return bool(self._links.get(tv_id))

    @callback
    def listing(self) -> list[dict[str, Any]]:
        now = time.time()
        areas = ar.async_get(self.hass)
        out = []
        for tv_id, tv in self.tvs.items():
            online = bool(self._links.get(tv_id)) or now - float(tv.get("seen", 0)) < ONLINE
            room = a.name if (a := areas.async_get_area(tv.get("room") or "")) else ""
            if not room and tv.get("screen"):
                # tvOS tells apps only "Apple TV" as the device's name, so an Apple TV's room comes from the screen
                # picked for it (the screen's room, else the screen's name).
                room = self._screen_room(str(tv["screen"]))
            out.append({"id": tv_id, "kind": tv.get("kind", "appletv"), "name": tv.get("name", ""), "model": tv.get("model", ""), "room": room,
                        "screen": tv.get("screen", ""), "on": online})
        return sorted(out, key=lambda x: x["name"].lower())

    def _screen_room(self, screen: str) -> str:
        from .follow import FOLLOW  # noqa: PLC0415

        follow = self.hass.data.get(FOLLOW)
        area = follow.area_of(screen) if follow else None
        if area and (a := ar.async_get(self.hass).async_get_area(area)):
            return a.name
        layout = self.hass.data[DOMAIN].layout or {}
        return next((str(x.get("name") or "") for x in layout.get("screens") or [] if isinstance(x, dict) and x.get("id") == screen), "")

    @callback
    def forget(self, tv_id: str) -> None:
        if self.tvs.pop(tv_id, None) is not None:
            self._save()


def studio_tvs(hass: HomeAssistant) -> StudioTvs:
    return hass.data[KEY]


async def async_setup(hass: HomeAssistant) -> None:
    hass.data[KEY] = StudioTvs(hass)
    await hass.data[KEY].async_load()
    for cmd in (ws_hello, ws_list, ws_set, ws_forget):
        websocket_api.async_register_command(hass, cmd)


# The TV signs in with the person's own Home Assistant login, as the wall tablets do (not always an admin).
@websocket_api.websocket_command(
    {vol.Required("type"): "hadash/studiotv/hello", vol.Required("tv"): TV_ID, vol.Optional("name", default=""): NAME,
     vol.Optional("model", default=""): NAME, vol.Optional("kind", default="appletv"): vol.In(["appletv", "wall"]),
     vol.Optional("screen"): vol.All(str, vol.Length(max=64)), vol.Optional("address", default=""): NAME}
)
@callback
def ws_hello(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    @callback
    def send(event: dict[str, Any]) -> None:
        connection.send_message(websocket_api.event_message(msg["id"], event))

    connection.send_result(msg["id"])
    connection.subscriptions[msg["id"]] = studio_tvs(hass).hello(msg["tv"], msg["name"], msg["model"], send, msg["kind"],
                                                                  msg.get("screen"), msg["address"], id(connection))


@websocket_api.websocket_command({vol.Required("type"): "hadash/studiotv/list"})
@callback
def ws_list(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    connection.send_result(msg["id"], {"tvs": studio_tvs(hass).listing()})


@websocket_api.websocket_command(
    {vol.Required("type"): "hadash/studiotv/set", vol.Required("tv"): TV_ID, vol.Required("screen"): vol.All(str, vol.Length(max=64))}
)
@callback
def ws_set(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    if not studio_tvs(hass).set_screen(msg["tv"], msg["screen"]):
        connection.send_error(msg["id"], "not_found", "No Apple TV with this id")
        return
    connection.send_result(msg["id"])


@websocket_api.websocket_command({vol.Required("type"): "hadash/studiotv/forget", vol.Required("tv"): TV_ID})
@websocket_api.require_admin
@callback
def ws_forget(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    studio_tvs(hass).forget(msg["tv"])
    connection.send_result(msg["id"])
