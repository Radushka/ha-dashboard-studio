"""Dashboard Studio: serves the wall-tablet dashboard and its studio, and keeps the published layout.

The dashboard files come with this integration, so an update through HACS updates every tablet.
The layout lives in Home Assistant's own storage, so it is part of every HA backup.
"""

from __future__ import annotations

import logging

from homeassistant.components import frontend
from homeassistant.components.http import StaticPathConfig
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.const import Platform
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.start import async_at_started

from .alarms import async_setup as async_setup_alarms
from .care import async_setup as async_setup_care
from .family_tablet import async_setup as async_setup_family_tablet
from .family_window import async_setup as async_setup_family_window
from .intercom import async_setup as async_setup_intercom
from .gestures import async_setup as async_setup_gestures
from .energy import async_setup as async_setup_energy
from .upkeep import async_setup as async_setup_upkeep
from .drive import async_setup as async_setup_drive
from .camera_live import async_setup as async_setup_camera_live
from .eufy_live import async_setup as async_setup_eufy_live
from .door_talk import async_setup as async_setup_door_talk
from .notices import async_setup as async_setup_notices
from .nudges import async_setup as async_setup_nudges
from .replay import async_setup as async_setup_replay
from .door_open import async_setup as async_setup_door_open
from .door_tv import async_setup as async_setup_door_tv
from .studio_tv import async_setup as async_setup_studio_tv
from .habits import async_setup as async_setup_habits
from .brain import async_setup as async_setup_brain
from .helper import async_setup_helper
from .safety import async_setup as async_setup_safety
from .sounds_seen import async_setup as async_setup_sounds_seen
from .phones import async_setup as async_setup_phones
from .guest_link import async_setup as async_setup_guest_link
from .tablet_lock import async_setup as async_setup_tablet_lock
from .rental import async_setup as async_setup_rental
from .guest_room import async_setup as async_setup_guest_room
from .brightness import async_register as async_register_brightness
from .tvpair import async_setup as async_setup_tvpair
from .watch import async_setup as async_setup_watch
from .reminders import async_setup as async_setup_reminders
from .timed import async_setup as async_setup_timed
from .holiday_lights import async_setup as async_setup_holiday_lights
from .lived_in import async_setup as async_setup_lived_in
from .guard import async_setup as async_setup_guard
from .vacuum_rooms import async_setup as async_setup_vacuum_rooms
from .camera_moments import async_setup as async_setup_camera_moments
from .remember import async_setup as async_setup_remember
from .where_is import async_setup as async_setup_where_is
from .manual import async_setup as async_setup_manual
from .ahead import async_setup as async_setup_ahead
from .bins import async_setup as async_setup_bins
from .parcels import async_setup as async_setup_parcels
from .family_board import async_setup as async_setup_family_board
from .voice_id import async_setup as async_setup_voice_id
from .assistant import async_register as async_register_assistant
from .autoupdate import AutoUpdater
from .const import AUTO, DOMAIN, DOORSTEP, DRAFT, PANEL, PHOTO_VIEW, PRO, SATELLITES, SPOTS, TVS, URL_BASE, VERSION, WWW
from .doorstep import DoorstepWatch
from .draft import DraftStore
from .ears import async_register as async_register_ears
from .firetv import TvStore
from .layout import LayoutStore
from .news import async_register as async_register_news
from .planes import async_register as async_register_planes
from .radar import async_register as async_register_radar
from .pages import AssetView, FreshPageView
from .hand_model import async_setup_hand_model
from .license import ProManager
from .photos import PhotoView
from .satellite import Satellites
from .satellite import async_register as async_register_satellites
from .send import async_setup as async_setup_send
from .phone_show import async_setup as async_setup_phone_show
from .hello import async_register as async_register_hello
from .throw import async_register as async_register_throw
from .follow import async_setup as async_setup_follow
from .media_move import async_setup as async_setup_media_move
from .spotify import async_setup as async_setup_spotify
from .rooms import async_setup as async_setup_rooms
from .spots import SpotStore
from .voice import async_register as async_register_voice
from .stopping import async_register_stopping
from .websocket import async_register_commands

_LOGGER = logging.getLogger(__name__)
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)
# Wall tablets as Assist satellites (Pro): one device per tablet, with its satellite and its two voice settings.
# Guest mode (free): one switch for the whole house (switch.py).
# Remember this: each memory is a scene in its room (scene.py).
# Guest room: each Guest room screen is a device with a switch, the guest's name and the last day (guest_room_entities.py).
PLATFORMS = [
    Platform.ALARM_CONTROL_PANEL,
    Platform.ASSIST_SATELLITE,
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
    Platform.DATE,
    Platform.MEDIA_PLAYER,
    Platform.NUMBER,
    Platform.SCENE,
    Platform.SELECT,
    Platform.SENSOR,
    Platform.SWITCH,
    Platform.TEXT,
]


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    """Register the files and the websocket commands once, when Home Assistant starts."""
    hass.data[DOMAIN] = LayoutStore(hass)
    await hass.data[DOMAIN].async_load()
    hass.data[DRAFT] = DraftStore(hass)
    await hass.data[DRAFT].async_load()
    # A change by voice that nobody kept at the screen: the administrators' phones can publish it (keep_phone.py).
    from .keep_phone import async_start_keep_phone

    async_start_keep_phone(hass)
    hass.data[PRO] = ProManager(hass)
    await hass.data[PRO].async_load()
    hass.data[PRO].async_start()
    async_register_commands(hass)
    # Restarts and updates: the screens hear that Home Assistant stops, and show a calm picture until it is back.
    async_register_stopping(hass)
    # Auto-update (off until turned on in the studio): a quiet look once a night.
    hass.data[AUTO] = AutoUpdater(hass)
    await hass.data[AUTO].async_load()
    hass.data[AUTO].async_start()
    # Build a screen by talking: the studio's tools for Home Assistant's AI assistants.
    async_register_assistant(hass)
    # Screensaver photos: small copies for the tablets, and where the clock may go on each (off faces).
    hass.data[SPOTS] = SpotStore(hass)
    await hass.data[SPOTS].async_load()
    hass.data[PHOTO_VIEW] = PhotoView()
    hass.http.register_view(hass.data[PHOTO_VIEW])
    # Home on TV: the Fire TVs set up from the studio.
    hass.data[TVS] = TvStore(hass)
    await hass.data[TVS].async_load()
    # News cards: feeds read here, with small copies of their pictures.
    async_register_news(hass)
    async_register_radar(hass)
    # Planes over the home: asked for only while a screen shows them.
    async_register_planes(hass)
    # Talk to the wall: Assist sentences that name a wall screen ("show the front door on the kitchen tablet").
    async_register_voice(hass)
    hass.data[SATELLITES] = Satellites(hass)
    await hass.data[SATELLITES].async_load()
    hass.data[SATELLITES].async_start()
    async_register_satellites(hass)
    # Send to screen (Pro): the Share button on an iPhone or a Mac starts a YouTube video on a wall screen or TV.
    await async_setup_send(hass)
    # The same for the phone's own photos and videos: a show on a wall screen, deleted when it ends (Pro).
    await async_setup_phone_show(hass)
    # Morning hello (Pro): who was greeted today, across all tablets.
    async_register_hello(hass)

    await async_setup_alarms(hass)
    await async_setup_reminders(hass)
    # On for a while: a heater or a pump on for some minutes, turned off here (free).
    await async_setup_timed(hass)
    # Holiday lights with no setup: festive lights on at sunset and off at bedtime, Advent to 6 January (free).
    await async_setup_holiday_lights(hass)
    # Lived-in while away: when everyone is out after dark, the lights follow a real evening of the family (free;
    # the phone's question, shades, the picture of tonight and the summary are Pro).
    await async_setup_lived_in(hass)
    # Guard mode: while the house is empty the tablets keep watch, and the phones hear one calm story (free; the
    # picture in the alert, Look in and voice are Pro).
    await async_setup_guard(hass)
    # Clean this room: which rooms each robot vacuum can clean, for the room pages (free).
    await async_setup_vacuum_rooms(hass)
    # Camera day ribbon: today's moments at each camera, with one picture each (Pro).
    await async_setup_camera_moments(hass)
    # Remember this: the room as it is now becomes a named memory and a scene; its name brings it back.
    await async_setup_remember(hass)
    # Where is it (free): the house remembers where things are; private places go only to the asker's phone.
    await async_setup_where_is(hass)
    # How this home works (free): the home's own manual in plain words, Why on every device, How do I.
    await async_setup_manual(hass)
    # Tomorrow, played: the automations sure to run on a day, for the film of the day ahead (Pro).
    await async_setup_ahead(hass)
    # Family board: stars for chores, and chores that come back each morning.
    await async_setup_family_board(hass)
    # The bins are out: one tap on the bin, and every screen stops reminding the family.
    await async_setup_bins(hass)
    # Parcels on their way: read from the carriers and 17TRACK in Home Assistant, only while a screen asks.
    await async_setup_parcels(hass)
    # Voice ID: the wall knows who is talking (voice_id.py); before the satellites hear anyone.
    await async_setup_voice_id(hass)
    await async_setup_phones(hass)
    # Guest phone link (free): the guest's phone as a small, safe remote while guest mode is on.
    await async_setup_guest_link(hass)
    # Tablet lock (free): one PIN or an administrator's phone before a wall's settings and grown-up taps.
    await async_setup_tablet_lock(hass)
    # Rental mode: a holiday rental's stays, the host's phone, the house between guests (Pro beyond the dates).
    await async_setup_rental(hass)
    # Guest room (free): the guest's message from the guest room's tablet to the host's phones, and the answer back.
    await async_setup_guest_room(hass)
    # Brightness by voice on all screens (free): "brightness 40 on all screens".
    async_register_brightness(hass)
    # Studio TV pairs with a QR code instead of a typed token.
    async_setup_tvpair(hass)
    # Studio Watch: the Apple Watch as ears for the house; it pairs the same way, then asks over plain HTTP.
    async_setup_watch(hass)
    await async_setup_intercom(hass)
    # Hand gestures (Pro): a camera next to a TV, the hand tracker on the Mac, the dashboard of that place answers.
    await async_setup_gestures(hass)
    await async_setup_nudges(hass)
    await async_setup_safety(hass)
    # Sounds you can see: the doorbell, timers and more become light and large words on every screen.
    await async_setup_sounds_seen(hass)
    # Notices (Pro): the home talks first, one calm line on the screen nearest the person.
    await async_setup_notices(hass)
    # Care (family homes): a calm view of a family member's home, with gentle alerts, and a heart both ways.
    await async_setup_care(hass)
    await async_setup_family_window(hass)
    # Family mode: a tablet for the parents' home, linked with a family key, not a login (sending is free; the
    # gentle lines on the family's phones are Pro).
    await async_setup_family_tablet(hass)
    # Eufy live: one owner for each Eufy camera's video, shared by every screen, and an early wake on a ring.
    await async_setup_eufy_live(hass)
    await async_setup_camera_live(hass)
    # Talk at the door (Pro): a tablet's voice comes out of the Eufy doorbell, through the Eufy add-on.
    await async_setup_door_talk(hass)
    # Home replay (Pro): a picture of each ring and parcel of the day, for the wall's short film of the day.
    await async_setup_replay(hass)
    # Doorbell opens Studio TV (an option of the TV card): a ring shows the door camera on an Apple TV that is on.
    await async_setup_door_tv(hass)
    # Doorbell on your phone (free): Open or Ignore on an administrator's phone; a wall's "open the door" only asks.
    await async_setup_door_open(hass)
    # Studio TV (the Apple TV app): each Apple TV says hello, and the Studio picks its screen.
    await async_setup_studio_tv(hass)
    # Energy without a meter (free): each device's use guessed from its on and off times, and one tip a week.
    await async_setup_energy(hass)
    # House care by real use (free): filters, salt and batteries from how long things really ran, not the calendar.
    await async_setup_upkeep(hass)
    # Drive time (free): how long the drive to the next calendar place, or to work, takes now with traffic (Waze).
    await async_setup_drive(hass)
    # Habits: the home learns the family's days and offers ready automations, one tap to accept (one free, Pro for all).
    await async_setup_habits(hass)
    # Studio Sense: one mind for the house. It learns what is normal, tells what is not, asks, and does what it may.
    # On trial (31 Dec 2026): off until it is turned on in a studio opened with ?try=brain.
    await async_setup_brain(hass)
    # Studio Helper: set up and fix Home Assistant by asking, with a preview, a clear yes and Undo (helper.py).
    await async_setup_helper(hass)
    # Doorstep watch: our own package monitor, for cameras with an area marked in the studio. It starts once the
    # cameras are up, and looks only after a person leaves.
    hass.data[DOORSTEP] = DoorstepWatch(hass)

    async def start_doorstep(_hass: HomeAssistant) -> None:
        stop = hass.data[DOORSTEP].async_start()
        hass.bus.async_listen_once("homeassistant_stop", lambda _e: stop())

    async_at_started(hass, start_doorstep)
    # Throw it to the TV (Pro): a card flicked up on a tablet opens on a TV.
    async_register_throw(hass)
    # Move to… (the now-playing player's button) and the picture of a YouTube video for the media cards.
    async_setup_media_move(hass)
    # Room to room (Pro): what you watch or hear comes with you to the next room.
    async_setup_follow(hass)
    async_setup_spotify(hass)
    # Room presence: the tablets tell which rooms have someone in them, even someone who sits still.
    async_setup_rooms(hass)
    # A tablet as a TV's ears (Pro): the tablet next to the TV hears, the TV listens, shows and answers.
    async_register_ears(hass)
    # The hand model for the wall tablets' cameras (Pro), fetched once when a tablet first asks.
    async_setup_hand_model(hass)
    # The pages first, with "no-cache", so a browser never keeps an old studio.html after an update.
    hass.http.register_view(FreshPageView())
    hass.http.register_view(AssetView())
    # Everything else (icons, the wall app, sounds).
    await hass.http.async_register_static_paths([StaticPathConfig(URL_BASE, str(WWW), False)])
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Show the studio in the sidebar, for admins only."""
    frontend.async_register_built_in_panel(
        hass,
        # A custom panel, not an iframe panel: HA then draws no title bar, and the studio's own
        # top bar (with a ☰ button for HA's sidebar on narrow screens) uses the whole height.
        component_name="custom",
        sidebar_title="Dashboard Studio",
        sidebar_icon="mdi:palette-outline",
        frontend_url_path=PANEL,
        config={
            "_panel_custom": {
                "name": "hadash-studio-panel",
                "module_url": f"{URL_BASE}/panel.js?v={VERSION}",
                "embed_iframe": False,
                "trust_external": False,
            }
        },
        require_admin=True,
    )
    # A Home Assistant without Assist (or a change in it) must never stop the dashboards: only the satellites go.
    try:
        await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    except Exception:  # noqa: BLE001
        _LOGGER.warning("Wall tablets as Assist satellites: could not start", exc_info=True)
    # Tablets that connected while Home Assistant was starting become satellites now.
    hass.data[SATELLITES].set_entry(entry)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Remove the sidebar item. The files and the layout stay until Home Assistant restarts."""
    frontend.async_remove_panel(hass, PANEL)
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        hass.data[SATELLITES].set_entry(None)
    return unloaded


async def async_remove_config_entry_device(hass: HomeAssistant, entry: ConfigEntry, device: dr.DeviceEntry) -> bool:
    """A wall tablet may be deleted in Home Assistant; it comes back the next time it is a satellite."""
    for domain, tablet in device.identifiers:
        if domain == DOMAIN:
            hass.data[SATELLITES].forget(tablet)
    return True
