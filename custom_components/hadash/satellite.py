"""Wall tablets as Assist satellites (Pro).

Each wall tablet that talks becomes a device in Home Assistant, with an Assist satellite entity and the two usual
settings (which assistant, how long a pause ends a sentence). Home Assistant then knows which tablet and which room
is talking, automations can make a tablet speak ("assist_satellite.announce") or ask a question
("assist_satellite.ask_question"), and the tablets show up with the other voice devices.

How a tablet talks to us, over the same websocket as everything else:
1. "hadash/satellite/subscribe": the tablet says who it is. It gets its device id, and later the things to play.
2. "hadash/satellite/run": the tablet heard the wake word (or a tap) and sends its sound. The sound goes to the
   satellite entity, which runs Home Assistant's own pipeline; its events go back to the tablet. Home Assistant
   gives the wake word phrase its usual 2 second rule, so when two tablets hear "Okay Nabu" only the first acts.
3. "hadash/satellite/done": an announcement has played. "hadash/satellite/state": what the tablet does between runs.

The wake word itself is still heard on the tablet (our wall app); nothing leaves it before that.
"""

from __future__ import annotations

import asyncio
import collections
import itertools
import logging
import time
from collections import deque
from collections.abc import AsyncGenerator, Callable
from typing import TYPE_CHECKING, Any

import voluptuous as vol
from homeassistant.components import websocket_api
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers import area_registry as ar, device_registry as dr
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .battery_care import BatteryCare
from .const import DOMAIN, PRO, SATELLITES, SATELLITES_STORAGE_KEY, VERSION

if TYPE_CHECKING:
    from .assist_satellite import WallSatellite

_LOGGER = logging.getLogger(__name__)

# A new tablet: the platforms add its entities.
SIGNAL_NEW = f"{DOMAIN}_satellite_new"
# A tablet came or went: its entities show it.
SIGNAL_SEEN = f"{DOMAIN}_satellite_seen_{{}}"
# The longest an announcement may play before Home Assistant moves on.
PLAY_LIMIT = 180.0
# When one tablet hears the wake word, how long the others have to say they heard it too. The sound is kept
# meanwhile, so no word is lost; the answer only comes this much later.
CONTEST_WINDOW = 0.5
# After a winner, the same word from another tablet is the same wake-up (Home Assistant's own rule is 2 s).
CONTEST_COOLDOWN = 2.0
MANUFACTURER = "Lukaps"
# Battery care's band, when the person did not choose one: the plug goes on at 30 % and off at 80 %.
CARE_LOW = 30
CARE_HIGH = 80
# A new battery reading, or a tablet's plug or band changed: its entities show it.
SIGNAL_POWER = f"{DOMAIN}_satellite_power_{{}}"


# Wi-Fi signal words, in dBm: "strong" at -60 and above, "weak" below -70 (video and cameras start to stall there),
# "fair" between. A wall app reads the signal every 30 seconds and sends the average every 10 minutes (renderer
# satellite.svelte.ts), so the chart has 6 points an hour and Home Assistant's database stays small.
WIFI_STRONG = -60
WIFI_WEAK = -70
# A day of readings (10 minutes apart), for the "weak all day" notice.
WIFI_KEEP_S = 86400.0


def wifi_word(network: str | None, signal: int | None) -> str | None:
    """The plain word for a tablet's connection: strong, fair, weak, wired, or connected (an iPad, which cannot
    read its Wi-Fi signal). None: not known yet."""
    if network == "wired":
        return "wired"
    if network != "wifi":
        return None
    if signal is None:
        return "connected"
    return "strong" if signal >= WIFI_STRONG else "fair" if signal >= WIFI_WEAK else "weak"


def signal_seen(tablet: str) -> str:
    return SIGNAL_SEEN.format(tablet)


def signal_power(tablet: str) -> str:
    return SIGNAL_POWER.format(tablet)


# How many heard wake words are kept, for all tablets together.
HEARD_KEPT = 500


# A drop the page alone tells of is written when shorter than this: a longer one may be a Home Assistant restart,
# which shows by itself. A drop Home Assistant saw while it ran is always written, however long (15 Dec 2026: the
# Bedroom tablet was away 4.5 minutes in a home network outage with no line).
SHORT_DROP_S = 60

# A tablet that went away shows as unavailable only after this many seconds. A Fire TV behind YouTube loses its link
# for 0.2 s each time its app wakes the page (Kitchen Fire TV, Dec 2026, every 4 minutes all night): that is no reason
# to make its entities and automations flicker. The drop line in the log still says so.
AWAY_GRACE_S = 10


def _drop_words(drop: dict[str, Any]) -> str:
    """One tablet in the drop line: its name, the page's reason and what Home Assistant saw, and how long."""
    why = "; ".join(w for w in (drop["why"], f"Home Assistant saw {drop['seen']}" if drop["seen"] else "") if w)
    away = drop["seconds"]
    return f"{drop['name']} ({why}, back after {f'{round(away / 60)} min' if away >= 120 else f'{away} s'})"


class Tablet:
    """One wall tablet: what it told us, and how to reach it while it is connected."""

    def __init__(self, tablet_id: str, name: str, model: str, listen: bool) -> None:
        self.id = tablet_id
        self.name = name
        self.model = model
        self.listen = listen
        # The tablet got its room once (or the person chose one): never again, so a room taken away stays away.
        self.placed = False
        self.send: Callable[[dict[str, Any]], None] | None = None
        self.satellite: WallSatellite | None = None
        # Who is probably talking to the tablet (a person entity), and when the tablet said so.
        self.person = ""
        self.person_at = 0.0
        # Who the voice says is talking (voice_id.py), when, and while it is still worked out: the future.
        # "" with a time: the voice was heard, and it was nobody the wall knows clearly.
        self.voice = ""
        self.voice_at = 0.0
        self.voice_pending: asyncio.Future[None] | None = None
        # The video that plays on the tablet now (its title), said by the page. Empty: none.
        self.watching = ""
        # The websocket the tablet's page uses now, so the screen it shows can be found (see screen_of_device).
        self.connection = 0
        # Its battery, as the wall app says it (0 to 100; None: not known), and whether it charges.
        self.battery: int | None = None
        self.charging: bool | None = None
        # How it reaches the network ("wifi", "wired"; None: not said yet), its Wi-Fi signal in dBm (None: the
        # tablet cannot tell, as on an iPad), and the last day of readings as (time.time(), dBm).
        self.network: str | None = None
        self.signal: int | None = None
        self.signals: deque[tuple[float, int]] = deque(maxlen=200)
        # Its volume, 0 to 100, as the page says it (None: not said yet). On a Fire tablet it is the tablet's own media
        # volume; an iPad does not let apps change its volume, so there it is how loud our app plays its own sounds.
        self.volume: int | None = None
        # Battery care (see battery_care.py): the plug that charges it, and the band it keeps the battery in.
        self.plug = ""
        self.care_low = CARE_LOW
        self.care_high = CARE_HIGH
        # When the tablet went quiet (monotonic seconds); 0 while it is connected. And how, as Home Assistant saw it:
        # its connection closed, its page ended the link, or satellites were off for a moment.
        self.gone_at = 0.0
        self.gone_how = ""
        # Shows the tablet as away once the grace time is over (see AWAY_GRACE_S).
        self.away_timer: Callable[[], None] | None = None
        # Set while connected: something for the tablet during the grace time waits on it (Satellites.reach).
        self.back = asyncio.Event()

    @property
    def connected(self) -> bool:
        return self.send is not None

    @property
    def shown(self) -> bool:
        """Available in Home Assistant: connected, or away for less than AWAY_GRACE_S while Home Assistant runs."""
        return self.connected or bool(self.gone_how and time.monotonic() - self.gone_at < AWAY_GRACE_S)

    def weak_all_day(self, now: float | None = None) -> bool:
        """The Wi-Fi signal was weak through the last day: at least 12 hours of readings, and most of them weak."""
        now = time.time() if now is None else now
        recent = [(at, dbm) for at, dbm in self.signals if now - at <= WIFI_KEEP_S]
        day = [dbm for _, dbm in recent]
        if len(day) < 36 or now - min(at for at, _ in recent) < 12 * 3600:
            return False
        return sorted(day)[len(day) // 2] < WIFI_WEAK


class Contest:
    """Tablets that heard the same wake word at about the same time. The clearest one, the closest, answers."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.claims: list[tuple[float, int, str]] = []
        self.winner: asyncio.Future[str] = hass.loop.create_future()
        self.decided_at: float | None = None

    def decide(self, now: float) -> None:
        if self.winner.done():
            return
        # The highest level wins; at the same level, the first one.
        _level, _order, tablet = max(self.claims, key=lambda c: (c[0], -c[1]))
        self.decided_at = now
        self.winner.set_result(tablet)


class Satellites:
    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self.entry: ConfigEntry | None = None
        self.tablets: dict[str, Tablet] = {}
        self.played: dict[int, asyncio.Future[None]] = {}
        self._ids = itertools.count(1)
        self.contests: dict[str, Contest] = {}
        # The last wake words the tablets heard, taken or ignored, with their numbers: for tuning careful mode.
        self.heard: collections.deque[dict[str, Any]] = collections.deque(maxlen=HEARD_KEPT)
        # Tablets waiting to become satellites: told when the plan changes or Dashboard Studio has started.
        self._listeners: set[Callable[[], None]] = set()
        self._wanted: bool | None = None
        # Short drops waiting for their log line: the tablet's name, how Home Assistant saw it go, the page's own
        # reason (it tells once it is back, hadash/satellite/drop), and how long it was away.
        self._drops: list[dict[str, Any]] = []
        self._drops_flush: Callable[[], None] | None = None
        self._store: Store[dict[str, Any]] = Store(hass, 1, SATELLITES_STORAGE_KEY)
        self.care = BatteryCare(self)
        hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, self._stop)

    @callback
    def _stop(self, _event: Event) -> None:
        """Home Assistant stops: drops still waiting for their line are written now."""
        if self._drops_flush is not None:
            self._drops_flush()
            self._write_drops()
        for tablet in self.tablets.values():
            if tablet.away_timer is not None:
                tablet.away_timer()
                tablet.away_timer = None

    async def async_load(self) -> None:
        data = await self._store.async_load() or {}
        for tid, t in (data.get("tablets") or {}).items():
            tablet = self.tablets[tid] = Tablet(tid, t.get("name") or "", t.get("model") or "", bool(t.get("listen")))
            tablet.placed = bool(t.get("placed"))
            tablet.plug = t.get("plug") or ""
            tablet.care_low = int(t.get("care_low") or CARE_LOW)
            tablet.care_high = int(t.get("care_high") or CARE_HIGH)
            # Not connected yet: battery care counts the quiet time from now.
            tablet.gone_at = time.monotonic()

    @callback
    def _save(self) -> None:
        self._store.async_delay_save(
            lambda: {
                "tablets": {
                    t.id: {
                        "name": t.name,
                        "model": t.model,
                        "listen": t.listen,
                        "placed": t.placed,
                        "plug": t.plug,
                        "care_low": t.care_low,
                        "care_high": t.care_high,
                    }
                    for t in self.tablets.values()
                }
            },
            1,
        )

    @callback
    def async_start(self) -> None:
        self.hass.data[PRO].async_listen(lambda *_: self.changed())
        self.care.async_start()

    @callback
    def async_listen(self, listener: Callable[[], None]) -> Callable[[], None]:
        self._listeners.add(listener)
        return lambda: self._listeners.discard(listener)

    @callback
    def changed(self) -> None:
        # Every joined tablet is dropped when satellites stop being wanted (the plan, or Dashboard Studio reloading):
        # one line says so, so drops of all tablets at once have a cause in the log (15 Dec 2026).
        wanted = self.hass.data[PRO].pro_now() and self.entry is not None
        joined = sum(1 for t in self.tablets.values() if t.connected)
        if self._wanted is True and not wanted and joined:
            _LOGGER.info(
                "Wall tablets: satellites off for now (%s); %d tablet(s) join again when they are back",
                "Dashboard Studio is reloading" if self.entry is None else "plan is free", joined,
            )
        self._wanted = wanted
        for listener in list(self._listeners):
            listener()

    @callback
    def set_entry(self, entry: ConfigEntry | None) -> None:
        self.entry = entry
        self.changed()

    @callback
    def dropped(self, name: str, why: str, seconds: int) -> None:
        """The page's own reason for a short drop, once it is back. It fills in the drop Home Assistant saw itself,
        or adds one (a page that knows of a drop Home Assistant did not see go)."""
        for drop in self._drops:
            if drop["name"] == name and drop["seen"] and not drop["why"]:
                drop["why"] = why
                return
        if seconds >= SHORT_DROP_S:
            return
        self._add_drop({"name": name, "seen": "", "why": why, "seconds": seconds})

    @callback
    def _came_back(self, tablet: Tablet, seconds: int) -> None:
        """A tablet joined again after it went away while Home Assistant ran. Home Assistant writes this itself, so a drop
        is in the log even when the page cannot say why (Bedroom tablet, 15 Dec 2026: a page that loaded again had
        forgotten its reason)."""
        self._add_drop({"name": tablet.name or tablet.id[:24], "seen": tablet.gone_how or "it went away", "why": "", "seconds": seconds})

    def _add_drop(self, drop: dict[str, Any]) -> None:
        """The drops within 15 seconds make one line, so "all four tablets dropped together" reads as one event with
        each tablet's reason."""
        self._drops.append(drop)
        if self._drops_flush is None:

            self._drops_flush = async_call_later(self.hass, 15, callback(lambda _now: self._write_drops()))

    @callback
    def _write_drops(self) -> None:
        drops, self._drops, self._drops_flush = self._drops, [], None
        if drops:
            _LOGGER.warning("Wall tablets lost Home Assistant and joined again: %s", "; ".join(map(_drop_words, drops[:12])))

    @property
    def pro(self) -> bool:
        return self.hass.data[PRO].state()["plan"] != "free"

    @callback
    def device_id(self, tablet: Tablet) -> str | None:
        """The tablet's device, made the first time it is seen."""
        if self.entry is None:
            return None
        device = dr.async_get(self.hass).async_get_or_create(
            config_entry_id=self.entry.entry_id,
            identifiers={(DOMAIN, tablet.id)},
            name=tablet.name or "Wall tablet",
            manufacturer=MANUFACTURER,
            model=f"Dashboard Studio Wall · {tablet.model}" if tablet.model else "Dashboard Studio Wall",
            sw_version=VERSION,
        )
        if not tablet.placed:
            self._place(tablet, device)
        return device.id

    @callback
    def _place(self, tablet: Tablet, device: dr.DeviceEntry) -> None:
        """Puts the tablet in its room, once, so Assist knows where it is talking from.

        Home Assistant tells the assistant the room of the device that hears ("You are in the Kitchen"), and
        "turn on the lights" then means the lights there. The room comes from the screen's name, such as
        Kitchen, or Kitchen TV. A room the person set or took away in Home Assistant stays as they left it.
        """
        tablet.placed = True
        self._save()
        if device.area_id:
            return
        if area := room_of(self.hass, tablet.name):
            dr.async_get(self.hass).async_update_device(device.id, area_id=area)

    @callback
    def connect(self, tablet_id: str, name: str, model: str, listen: bool, send: Callable[[dict[str, Any]], None]) -> Tablet:
        tablet = self.tablets.get(tablet_id)
        if tablet is None:
            # The same screen name on a tablet that is not here: most likely the same iPad or tablet, whose app lost
            # its tablet id (its web storage was cleared). The old device then stays "unavailable" with no reason
            # (Martin, 14 Dec 2026). One line in the log says so.
            twins = [t for t in self.tablets.values() if name and t.name == name and not t.connected]
            if twins:
                _LOGGER.warning(
                    "Wall tablet %s: joined as a new device. An older device with this name is not connected and stays "
                    "unavailable; if it is the same tablet, that older device can be deleted",
                    name,
                )
            tablet = self.tablets[tablet_id] = Tablet(tablet_id, name, model, listen)
            self._save()
            if self.entry is not None:
                # The device first, with its name: the entities then get ids after it (sensor.kitchen_battery,
                # not sensor.dashboard_studio_battery), and a second tablet does not end in "_2".
                self.device_id(tablet)
                async_dispatcher_send(self.hass, SIGNAL_NEW, tablet)
        elif (tablet.model, tablet.listen) != (model, listen):
            tablet.model, tablet.listen = model, listen
            self._save()
        # The name follows the screen the tablet shows; a name given in Home Assistant stays (name_by_user).
        if name and tablet.name != name:
            tablet.name = name
            self._save()
        tablet.send = send
        # Only a tablet that went away while Home Assistant ran (not one waiting since a restart).
        if tablet.gone_how:
            self._came_back(tablet, round(time.monotonic() - tablet.gone_at))
        tablet.gone_at = 0.0
        tablet.gone_how = ""
        tablet.back.set()
        if tablet.away_timer is not None:
            tablet.away_timer()
            tablet.away_timer = None
        async_dispatcher_send(self.hass, signal_seen(tablet.id))
        return tablet

    @callback
    def disconnect(self, tablet: Tablet, send: Callable[[dict[str, Any]], None], how: str = "it went away") -> None:
        # A tablet that reconnected already has a new connection; only the one that went away ends.
        if tablet.send is not send:
            return
        tablet.watching = ""
        tablet.send = None
        tablet.gone_at = time.monotonic()
        tablet.gone_how = how
        tablet.back.clear()
        if tablet.satellite is not None:
            tablet.satellite.connection_lost()
        async_dispatcher_send(self.hass, signal_seen(tablet.id))
        if tablet.away_timer is not None:
            tablet.away_timer()

        @callback
        def away(_now: Any) -> None:
            tablet.away_timer = None
            async_dispatcher_send(self.hass, signal_seen(tablet.id))

        if not self.hass.is_stopping and self.tablets.get(tablet.id) is tablet:
            tablet.away_timer = async_call_later(self.hass, AWAY_GRACE_S + 0.5, away)
        for future in list(self.played.values()):
            if not future.done():
                future.set_result(None)

    @callback
    def forget(self, tablet_id: str) -> None:
        """The device was deleted in Home Assistant."""
        if (tablet := self.tablets.pop(tablet_id, None)) is not None:
            if tablet.away_timer is not None:
                tablet.away_timer()
                tablet.away_timer = None
            self._save()

    @callback
    def power(self, tablet: Tablet, battery: int, charging: bool) -> None:
        """The tablet's battery, as its wall app reads it. -1: the app cannot tell."""
        level = battery if 0 <= battery <= 100 else None
        if (tablet.battery, tablet.charging) == (level, charging):
            return
        tablet.battery, tablet.charging = level, charging
        async_dispatcher_send(self.hass, signal_power(tablet.id))
        self.care.check(tablet)

    @callback
    def wifi(self, tablet: Tablet, network: str, signal: int | None) -> None:
        """How the tablet reaches the network, and its Wi-Fi signal: its Wi-Fi sensors and the weak-signal notice."""
        tablet.network = network if network in ("wifi", "wired") else None
        tablet.signal = signal if tablet.network == "wifi" and signal is not None and -100 <= signal < 0 else None
        if tablet.signal is not None:
            tablet.signals.append((time.time(), tablet.signal))
        async_dispatcher_send(self.hass, signal_power(tablet.id))

    @callback
    def set_care(self, tablet: Tablet, *, plug: str | None = None, low: int | None = None, high: int | None = None) -> None:
        """Battery care's plug or band, chosen on the tablet's device in Home Assistant."""
        if plug is not None:
            tablet.plug = plug
        if low is not None:
            tablet.care_low = low
        if high is not None:
            tablet.care_high = high
        # The band always leaves room to charge: "from" stays at least 10 below "up to".
        if tablet.care_high - tablet.care_low < 10:
            if low is not None:
                tablet.care_high = min(100, tablet.care_low + 10)
            else:
                tablet.care_low = max(5, tablet.care_high - 10)
        self._save()
        async_dispatcher_send(self.hass, signal_power(tablet.id))
        self.care.check(tablet)

    async def reach(self, tablet: Tablet, what: str) -> bool:
        """Whether the tablet can be told something now. In the grace time after a drop (it still shows as available)
        it waits for the tablet to come back, as it nearly always does within a second. Still away when the time is
        over: one line in the log, and False, so the caller skips it quietly, as Home Assistant skips an unavailable
        entity: an automation goes on. A tablet that is away and shows so raises ConnectionError, as before."""
        if tablet.send is not None:
            return True
        if not tablet.shown:
            raise ConnectionError(f"{tablet.name or tablet.id} is not connected")
        left = AWAY_GRACE_S - (time.monotonic() - tablet.gone_at)
        try:
            async with asyncio.timeout(max(0.0, left)):
                await tablet.back.wait()
        except TimeoutError:
            pass
        if tablet.send is not None:
            return True
        _LOGGER.warning("Wall tablet %s: away for a moment, %s skipped", tablet.name or tablet.id[:24], what)
        return False

    @callback
    def set_volume(self, tablet: Tablet, level: int) -> None:
        """Sets the tablet's volume (the Volume number on its device, for example before an announcement)."""
        if tablet.send is None:
            raise ConnectionError(f"{tablet.name or tablet.id} is not connected")
        tablet.send({"action": "volume", "level": max(0, min(100, int(level)))})
        # Shown at once; the tablet says the level it really took a moment later.
        self.volume(tablet, level)

    @callback
    def volume(self, tablet: Tablet, level: int) -> None:
        """The tablet's volume, as it says it (it also changes with the tablet's own buttons)."""
        level = max(0, min(100, int(level)))
        if tablet.volume == level:
            return
        tablet.volume = level
        async_dispatcher_send(self.hass, signal_power(tablet.id))

    @callback
    def command(self, tablet: Tablet, action: str) -> None:
        """Tells the tablet to do something now: "reload" its page, or "wake" its screen."""
        if tablet.send is None:
            raise ConnectionError(f"{tablet.name or tablet.id} is not connected")
        tablet.send({"action": action})

    async def play(self, tablet: Tablet, command: dict[str, Any]) -> None:
        """Sends something to play, and waits until the tablet has played it."""
        if not await self.reach(tablet, "a message"):
            return
        if tablet.send is None:
            raise ConnectionError(f"{tablet.name or tablet.id} is not connected")
        request = next(self._ids)
        future: asyncio.Future[None] = self.hass.loop.create_future()
        self.played[request] = future
        try:
            tablet.send({**command, "request": request})
            async with asyncio.timeout(PLAY_LIMIT):
                await future
        except TimeoutError:
            _LOGGER.debug("%s did not say when it finished playing", tablet.name)
        finally:
            self.played.pop(request, None)

    async def claim(self, tablet: Tablet, phrase: str, level: float | None) -> bool:
        """Whether this tablet should answer the wake word it heard.

        Tablets close to each other often both hear it. Each one says how clearly it heard the word (in dB above
        its room's own sound); the others have half a second to say the same, and the clearest one answers. A tablet with an older wall app
        sends no level: it goes ahead, and Home Assistant's own rule (the first one wins) still applies.
        """
        if level is None:
            return True
        rivals = [t for t in self.tablets.values() if t is not tablet and t.connected and t.listen and t.satellite]
        key = phrase.casefold()
        now = self.hass.loop.time()
        contest = self.contests.get(key)
        if contest is not None and contest.decided_at is not None:
            if now - contest.decided_at < CONTEST_COOLDOWN and contest.winner.result() != tablet.id:
                return False
            contest = None
        if contest is None:
            if not rivals:
                return True
            contest = self.contests[key] = Contest(self.hass)
            self.hass.loop.call_later(CONTEST_WINDOW, lambda: contest.decide(self.hass.loop.time()))
        contest.claims.append((level, len(contest.claims), tablet.id))
        winner = await contest.winner
        if len(contest.claims) > 1:
            _LOGGER.debug("Wake word %s: %s answers (%s)", phrase, winner, contest.claims)
        return winner == tablet.id

    @callback
    def done(self, request: int) -> None:
        future = self.played.get(request)
        if future and not future.done():
            future.set_result(None)


@callback
def async_register(hass: HomeAssistant) -> None:
    websocket_api.async_register_command(hass, ws_subscribe)
    websocket_api.async_register_command(hass, ws_run)
    websocket_api.async_register_command(hass, ws_done)
    websocket_api.async_register_command(hass, ws_state)
    websocket_api.async_register_command(hass, ws_watching)
    websocket_api.async_register_command(hass, ws_power)
    websocket_api.async_register_command(hass, ws_wifi)
    websocket_api.async_register_command(hass, ws_volume)
    websocket_api.async_register_command(hass, ws_ping)
    websocket_api.async_register_command(hass, ws_trouble)
    websocket_api.async_register_command(hass, ws_drop)
    websocket_api.async_register_command(hass, ws_heard)
    websocket_api.async_register_command(hass, ws_heard_list)


# A guess of who talks is good for one conversation, not for the rest of the evening.
PERSON_FRESH_S = 300
# The voice of the last question: for that question and its follow-ups, not for the next person who walks up.
VOICE_FRESH_S = 90
# How long a question waits for its voice to be worked out (it takes about a tenth of a second).
VOICE_WAIT_S = 1.5


@callback
def speaker_of(hass: HomeAssistant, device_id: str | None, *, rights: bool = False) -> str | None:
    """The person probably talking to the tablet with this device: their voice (voice_id.py), or the tablet's
    guess a moment ago (Follow me, the only person home). rights=True is for anything that decides what someone
    may do: a voice can be copied, so it never counts there."""
    tablet = tablet_of(hass, device_id)
    if tablet is None:
        return None
    now = time.monotonic()
    if not rights and tablet.voice_at and now - tablet.voice_at < VOICE_FRESH_S:
        if tablet.voice:
            return tablet.voice
    if tablet.person and now - tablet.person_at < PERSON_FRESH_S:
        return tablet.person
    return None


async def speaker_wait(hass: HomeAssistant, device_id: str | None) -> str | None:
    """speaker_of, after the voice of the question that is being answered is known (at most VOICE_WAIT_S)."""
    tablet = tablet_of(hass, device_id)
    pending = tablet.voice_pending if tablet else None
    if pending is not None and not pending.done():
        try:
            await asyncio.wait_for(asyncio.shield(pending), VOICE_WAIT_S)
        except TimeoutError:
            pass
    return speaker_of(hass, device_id)


@callback
def room_of(hass: HomeAssistant, name: str) -> str | None:
    """The area a tablet's name points to: "Fire HD 8 (Kitchen)" or "Kitchen TV" is in the Kitchen."""
    if not name:
        return None
    inner = name[name.rfind("(") + 1 : name.rfind(")")] if name.endswith(")") and "(" in name else name
    areas = ar.async_get(hass).async_list_areas()
    text = inner.strip().casefold()
    if exact := next((a for a in areas if a.name.casefold() == text), None):
        return exact.id
    # A room's name as whole words inside the name; the longest wins ("Kitchen Dining" over "Kitchen").
    spaced = lambda t: f" {''.join(c if c.isalnum() else ' ' for c in t.casefold()).strip()} "  # noqa: E731
    inside = [a for a in areas if spaced(a.name) in spaced(text)]
    return max(inside, key=lambda a: len(a.name)).id if inside else None


@callback
def tablet_of(hass: HomeAssistant, device_id: str | None) -> Tablet | None:
    """The wall tablet with this device, if the conversation comes from one."""
    satellites: Satellites | None = hass.data.get(SATELLITES)
    if not satellites or not device_id or satellites.entry is None:
        return None
    return next((t for t in satellites.tablets.values() if satellites.device_id(t) == device_id), None)


def _tablet(hass: HomeAssistant, tablet_id: str) -> Tablet | None:
    satellites: Satellites | None = hass.data.get(SATELLITES)
    return satellites.tablets.get(tablet_id) if satellites else None


@websocket_api.websocket_command(
    {
        vol.Required("type"): "hadash/satellite/subscribe",
        vol.Required("tablet"): vol.All(str, vol.Length(min=8, max=64)),
        vol.Optional("name", default=""): vol.All(str, vol.Length(max=60)),
        vol.Optional("model", default=""): vol.All(str, vol.Length(max=60)),
        vol.Optional("listen", default=False): bool,
    }
)
@callback
def ws_subscribe(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """A wall tablet becomes a satellite. Works for non-admin logins, like the layout."""
    satellites: Satellites = hass.data[SATELLITES]

    @callback
    def send(command: dict[str, Any]) -> None:
        connection.send_message(websocket_api.event_message(msg["id"], command))

    connection.send_result(msg["id"])
    tablet: Tablet | None = None

    @callback
    def update(*_: Any) -> None:
        """Becomes a satellite as soon as it may: on a Pro plan, once Dashboard Studio has started.

        After a restart, tablets reconnect while Home Assistant is still starting, before the satellites are
        ready. Their request waits here instead of being turned down, so they never stay without a satellite.
        """
        nonlocal tablet
        ready = satellites.pro and satellites.entry is not None
        if ready and tablet is None:
            tablet = satellites.connect(msg["tablet"], msg["name"].strip(), msg["model"].strip(), msg["listen"], send)
            tablet.connection = id(connection)
            send({"action": "ready", "device_id": satellites.device_id(tablet)})
        elif not ready and tablet is not None:
            satellites.disconnect(tablet, send, "satellites were off for a moment")
            tablet = None
            send({"action": "off"})
        elif not ready:
            # A free plan, or still starting: the tablet talks to Assist as before until then.
            send({"action": "off"})

    stop_watching = satellites.async_listen(update)

    @callback
    def gone() -> None:
        stop_watching()
        if tablet is not None:
            # Home Assistant ends every subscription of a connection that closed while they are still listed; a page
            # that ends this one itself (it unsubscribes) has taken it off the list first.
            how = "its connection closed" if msg["id"] in connection.subscriptions else "its page ended the link"
            satellites.disconnect(tablet, send, how)

    connection.subscriptions[msg["id"]] = gone
    update()


@websocket_api.websocket_command(
    {
        vol.Required("type"): "hadash/satellite/run",
        vol.Required("tablet"): str,
        vol.Optional("wake_word_phrase"): vol.All(str, vol.Length(min=1, max=60)),
        # How clearly the tablet heard the wake word: dB above the room's own sound (wall app 0.5.8 and newer).
        vol.Optional("wake_level"): vol.All(vol.Coerce(float), vol.Range(min=0, max=120)),
        # True: Home Assistant also answers (a conversation it started). False: only the words come back,
        # and the tablet decides: its own wall commands first, then Assist.
        vol.Optional("answer", default=False): bool,
        # Who is probably talking: the person in front of the tablet (Follow me), or the only person at home.
        vol.Optional("person"): vol.Any("", vol.All(str, vol.Match(r"^person\.[a-z0-9_]+$"))),
        # Another of Home Assistant's voice assistants (its pipeline id), for another language: a second wake
        # word ("Hey Jarvis") talks with a Russian one. Without it, the tablet's own assistant setting.
        vol.Optional("pipeline"): vol.All(str, vol.Length(min=1, max=64)),
        # False: do not try to know the voice (guest mode).
        vol.Optional("voice_id", default=True): bool,
    }
)
@websocket_api.async_response
async def ws_run(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """The tablet's sound, as binary messages, through its satellite entity into Home Assistant's pipeline."""
    tablet = _tablet(hass, msg["tablet"])
    satellite = tablet.satellite if tablet else None
    if satellite is None or not satellite.available:
        connection.send_error(msg["id"], "not_found", "This tablet is not a satellite")
        return
    from .ears import EARS  # noqa: PLC0415

    if (ears := hass.data.get(EARS)) is not None:
        ears.own_talk(tablet.id)
    if "person" in msg:
        tablet.person, tablet.person_at = msg["person"], time.monotonic()
    # A new question: the last one's voice never counts for it (guest mode, or a voice not worked out in time).
    tablet.voice, tablet.voice_at = "", 0.0

    audio: asyncio.Queue[bytes] = asyncio.Queue()
    # The sound Home Assistant heard, for Voice ID (voice_id.py): only while it is answered, never stored.
    # Not in guest mode, and only when someone taught the wall their voice.
    from .voice_id import MAX_BYTES, VOICE_ID  # noqa: PLC0415

    voice_id = hass.data.get(VOICE_ID)
    heard: bytearray | None = bytearray() if msg["voice_id"] and voice_id is not None and voice_id.on else None

    @callback
    def on_audio(_hass: HomeAssistant, _connection: websocket_api.ActiveConnection, data: bytes) -> None:
        audio.put_nowait(data)

    handler, unregister = connection.async_register_binary_handler(on_audio)

    async def stream() -> AsyncGenerator[bytes]:
        # An empty message ends the sound.
        while chunk := await audio.get():
            if heard is not None and len(heard) < MAX_BYTES:
                heard.extend(chunk)
            yield chunk

    @callback
    def send(event: dict[str, Any]) -> None:
        connection.send_message(websocket_api.event_message(msg["id"], event))

    # The result first: the run starts at once, and its first events must not come before it.
    connection.send_result(msg["id"])
    task = hass.async_create_task(
        satellite.run(
            stream(), send, handler, msg.get("wake_word_phrase"), msg.get("wake_level"), msg["answer"], msg.get("pipeline"), heard
        ),
        f"{DOMAIN}_satellite_run",
    )

    @callback
    def cancel() -> None:
        task.cancel()
        audio.put_nowait(b"")

    connection.subscriptions[msg["id"]] = cancel
    try:
        await task
    except asyncio.CancelledError:
        pass
    except Exception as err:  # noqa: BLE001
        _LOGGER.warning("Assist on %s stopped: %s", satellite.entity_id, err)
        send({"type": "error", "data": {"code": "satellite", "message": str(err)}})
    finally:
        unregister()
        if connection.subscriptions.get(msg["id"]) is cancel:
            connection.subscriptions.pop(msg["id"], None)


@websocket_api.websocket_command({vol.Required("type"): "hadash/satellite/done", vol.Required("request"): int})
@callback
def ws_done(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """An announcement, or a conversation's first sentence, has played."""
    satellites: Satellites = hass.data[SATELLITES]
    satellites.done(msg["request"])
    connection.send_result(msg["id"])


@websocket_api.websocket_command(
    {
        vol.Required("type"): "hadash/satellite/state",
        vol.Required("tablet"): str,
        vol.Required("state"): vol.In(["idle", "processing", "responding"]),
    }
)
@callback
def ws_state(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """What the tablet does after the words: works out the answer, speaks it, or is done."""
    tablet = _tablet(hass, msg["tablet"])
    if tablet and tablet.satellite:
        tablet.satellite.tablet_state(msg["state"])
    connection.send_result(msg["id"])


@websocket_api.websocket_command(
    {
        vol.Required("type"): "hadash/satellite/watching",
        vol.Required("tablet"): str,
        vol.Optional("title", default=""): vol.All(str, vol.Length(max=200)),
    }
)
@callback
def ws_watching(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """A video plays on the tablet (its title), or no longer (empty). The assistant then keeps its answers short."""
    tablet = _tablet(hass, msg["tablet"])
    if tablet:
        tablet.watching = msg["title"].strip()
    connection.send_result(msg["id"])


@websocket_api.websocket_command(
    {
        vol.Required("type"): "hadash/satellite/power",
        vol.Required("tablet"): str,
        vol.Required("battery"): vol.All(vol.Coerce(int), vol.Range(min=-1, max=100)),
        vol.Required("charging"): bool,
    }
)
@callback
def ws_power(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """The tablet's battery and whether it charges: its Battery and Charging sensors, and battery care."""
    satellites: Satellites = hass.data[SATELLITES]
    tablet = _tablet(hass, msg["tablet"])
    if tablet and tablet.connected:
        satellites.power(tablet, msg["battery"], msg["charging"])
    connection.send_result(msg["id"])


@websocket_api.websocket_command(
    {
        vol.Required("type"): "hadash/satellite/wifi",
        vol.Required("tablet"): str,
        vol.Required("network"): vol.In(("wifi", "wired", "none")),
        vol.Optional("signal"): vol.Any(None, vol.All(vol.Coerce(int), vol.Range(min=-120, max=0))),
    }
)
@callback
def ws_wifi(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """The tablet's Wi-Fi signal (10-minute average) and how it is connected: its Wi-Fi sensors."""
    satellites: Satellites = hass.data[SATELLITES]
    tablet = _tablet(hass, msg["tablet"])
    if tablet and tablet.connected:
        satellites.wifi(tablet, msg["network"], msg.get("signal"))
    connection.send_result(msg["id"])


@websocket_api.websocket_command({vol.Required("type"): "hadash/satellite/ping", vol.Required("tablet"): str})
@callback
def ws_ping(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """Whether Home Assistant knows this tablet on this very connection. The page asks now and then: when the answer
    is no while the page thinks it is joined (after a Home Assistant restart, Martin 9 Dec 2026), it joins again."""
    tablet = _tablet(hass, msg["tablet"])
    joined = bool(tablet and tablet.connected and tablet.connection == id(connection))
    # wanted: this Home Assistant makes wall tablets satellites now (Pro, Dashboard Studio started). A wall page that
    # stays not joined while wanted reloads itself (lib/wallWatch, Martin 10 Dec 2026: iPads after a restart).
    satellites: Satellites = hass.data[SATELLITES]
    connection.send_result(msg["id"], {"joined": joined, "wanted": satellites.pro and satellites.entry is not None})


@websocket_api.websocket_command(
    {
        vol.Required("type"): "hadash/satellite/trouble",
        vol.Required("tablet"): str,
        vol.Optional("name", default=""): str,
        vol.Required("what"): str,
    }
)
@callback
def ws_trouble(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """A wall page that could not join by itself says so, once, before and after it reloads: one line in the log,
    so a tablet that stays "unavailable" leaves a trace that a customer can send us."""
    tablet = _tablet(hass, msg["tablet"])
    name = (tablet.name if tablet else "") or msg["name"].strip()[:60] or msg["tablet"][:24]
    _LOGGER.warning("Wall tablet %s: %s", name, msg["what"].strip()[:300])
    connection.send_result(msg["id"])


@websocket_api.websocket_command(
    {
        vol.Required("type"): "hadash/satellite/drop",
        vol.Required("tablet"): str,
        vol.Required("why"): str,
        vol.Required("seconds"): vol.All(vol.Coerce(int), vol.Range(min=0, max=86400)),
    }
)
@callback
def ws_drop(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """A tablet back after a drop says why it went away (its page's view). It joins the drop Home Assistant saw itself;
    one Home Assistant did not see is written only when shorter than a minute (a longer one may be a restart)."""
    satellites: Satellites = hass.data[SATELLITES]
    tablet = _tablet(hass, msg["tablet"])
    satellites.dropped((tablet.name if tablet else "") or msg["tablet"][:24], msg["why"].strip()[:80], msg["seconds"])
    connection.send_result(msg["id"])


@websocket_api.websocket_command(
    {
        vol.Required("type"): "hadash/satellite/volume",
        vol.Required("tablet"): str,
        vol.Required("volume"): vol.All(vol.Coerce(int), vol.Range(min=0, max=100)),
    }
)
@callback
def ws_volume(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """The tablet's volume, 0 to 100: its Volume number."""
    satellites: Satellites = hass.data[SATELLITES]
    tablet = _tablet(hass, msg["tablet"])
    if tablet and tablet.connected:
        satellites.volume(tablet, msg["volume"])
    connection.send_result(msg["id"])


@websocket_api.websocket_command(
    {
        vol.Required("type"): "hadash/satellite/heard",
        vol.Required("tablet"): str,
        vol.Required("heard"): {vol.Extra: vol.Any(str, bool, int, float)},
    }
)
@callback
def ws_heard(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """A tablet heard a wake word, and took it or ignored it (a TV plays): kept with its numbers, for tuning."""
    satellites: Satellites = hass.data[SATELLITES]
    tablet = _tablet(hass, msg["tablet"])
    heard = {k: v for k, v in list(msg["heard"].items())[:16] if not isinstance(v, str) or len(v) <= 60}
    satellites.heard.append({"at": dt_util.now().isoformat(timespec="seconds"), "tablet": tablet.name if tablet else msg["tablet"][:60], **heard})
    _LOGGER.debug("Wake word on %s: %s", tablet.name if tablet else "?", heard)
    connection.send_result(msg["id"])


@websocket_api.require_admin
@websocket_api.websocket_command({vol.Required("type"): "hadash/satellite/heard/list"})
@callback
def ws_heard_list(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """The wake words the tablets heard since Home Assistant started, the oldest first."""
    satellites: Satellites = hass.data[SATELLITES]
    connection.send_result(msg["id"], {"heard": list(satellites.heard)})
