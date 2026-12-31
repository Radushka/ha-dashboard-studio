"""Emergency and Soon moments: the wall when something matters now.

Emergency (on by default, free): a smoke, carbon monoxide, gas or water leak sensor turns on. Home Assistant keeps
one shared emergency, so every tablet shows it at once, even when no tablet is awake: it tells every phone, and for
smoke, carbon monoxide and gas it turns the lights on, so people can see their way out. It never unlocks a door or
opens the garage. It ends on every tablet when someone touches "I see it" (or says it). When the sensor clears, the
tablets say so and stop the alarm.

The wall hears alarms (free, on by default): a tablet that listens hears the beep pattern of a smoke or carbon
monoxide alarm, even one that is not smart (renderer lib/wake/alarmEar.ts, the Android app's AlarmEar.kt). It
sends one word ("smoke", "co"), and the emergency starts as if a sensor had turned on, in the tablet's room. When
the beeping has stopped for 30 seconds, the tablet says "quiet" and the emergency turns clear. A low battery chirp
("chirp") is no emergency: it becomes a calm notice in the day (notices.py).

Test the alarms together (free): "I am testing the alarms" starts ten minutes in which an alarm ticks its room on every
tablet instead of starting the emergency. The house stays safe while it runs: a water leak is an emergency as always;
a sensor that stays on for longer than a test does, and an alarm that keeps sounding, become the real emergency; and
every tablet has "This is real". It ends by itself, says which alarms stayed silent, and never survives a restart.

Soon (the tablets notice it, renderer lib/nudgeRules.ts): something that matters within minutes, such as rain in a
few minutes with windows open, or the fridge door left open. A tablet asks here before each round: one tablet shows
it, again every 5 minutes, at most 3 times; then Home Assistant tells the phones once instead.
"""

from __future__ import annotations

from datetime import timedelta
import logging
import time
from typing import Any

import voluptuous as vol

from homeassistant.components import websocket_api
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers import area_registry as ar, entity_registry as er
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.storage import Store

from .const import STORAGE_VERSION
from .reminders import phone_services

_LOGGER = logging.getLogger(__name__)

SAFETY = "hadash_safety"
STORAGE_KEY = "hadash.safety"
EVENT_EMERGENCY = "hadash_emergency"
# Device class of the sensor: the kind of emergency.
KINDS = {"smoke": "smoke", "carbon_monoxide": "co", "gas": "gas", "moisture": "leak"}
# Lights on for these (seeing the way out); a water leak does not need them.
LIGHTS_FOR = ("smoke", "co", "gas")
# These can be tested together; a water leak is always real.
TEST_KINDS = ("smoke", "co", "gas")
# Right after Home Assistant starts, sensors come back from "unknown": only a real change counts then.
START_S = 120
SOON_EVERY_S = 5 * 60
SOON_ROUNDS = 3
SOON_REST_S = 3600

# After "I see it", a heard alarm in the same room waits this long: it may still beep while people deal with it.
HEARD_REST_S = 10 * 60

# Test the alarms together: how long it runs, and how long one alarm may sound before it is taken as real.
TEST_S = 10 * 60
TEST_SENSOR_S = 2 * 60
TEST_HEARD_S = 4 * 60
TEST_LOOK_S = 5
# The result stays on the tablets this long, unless someone closes it.
TEST_RESULT_S = 30 * 60

SETTINGS_SCHEMA = vol.Schema({vol.Required("on"): bool, vol.Optional("lights", default=True): bool, vol.Optional("heard", default=True): bool})

WORDS = {
    # The phone message: kind -> "{what} in {where}." / "{what}.".
    "en": {"smoke": "Smoke", "co": "Carbon monoxide", "gas": "Gas", "leak": "Water leak", "in": "{what} in {where}.", "alone": "{what}.", "heard": "A wall tablet heard the alarm."},
    "fr": {"smoke": "Fumée", "co": "Monoxyde de carbone", "gas": "Gaz", "leak": "Fuite d'eau", "in": "{what} : {where}.", "alone": "{what}.", "heard": "Une tablette murale a entendu l'alarme."},
    "de": {"smoke": "Rauch", "co": "Kohlenmonoxid", "gas": "Gas", "leak": "Wasserleck", "in": "{what}: {where}.", "alone": "{what}.", "heard": "Ein Wandtablet hat den Alarm gehört."},
    "es": {"smoke": "Humo", "co": "Monóxido de carbono", "gas": "Gas", "leak": "Fuga de agua", "in": "{what} en {where}.", "alone": "{what}.", "heard": "Una tableta de pared oyó la alarma."},
    "nl": {"smoke": "Rook", "co": "Koolmonoxide", "gas": "Gas", "leak": "Waterlek", "in": "{what} in {where}.", "alone": "{what}.", "heard": "Een wandtablet hoorde het alarm."},
}

TEST_WORDS = {
    # What a voice speaker says to "I am testing the alarms".
    "en": {"started": "Go ahead. For ten minutes the tablets tick off each alarm.", "sounding": "An alarm is on already, so I cannot start a test.", "guests": "The alarm test is for the people who live here."},
    "fr": {"started": "Allez-y. Pendant dix minutes, les tablettes cochent chaque alarme.", "sounding": "Une alarme est déjà active, je ne peux pas lancer de test.", "guests": "Le test des alarmes est réservé aux habitants de la maison."},
    "de": {"started": "Los geht's. Zehn Minuten lang haken die Tablets jeden Melder ab.", "sounding": "Ein Alarm ist schon aktiv, ich kann keinen Test starten.", "guests": "Der Test der Melder ist für die Bewohner des Hauses."},
    "es": {"started": "Adelante. Durante diez minutos, las tabletas marcan cada alarma.", "sounding": "Ya hay una alarma activa, no puedo empezar una prueba.", "guests": "La prueba de las alarmas es para quienes viven aquí."},
    "nl": {"started": "Ga je gang. Tien minuten lang vinken de tablets elk alarm af.", "sounding": "Er gaat al een alarm af, dus ik kan geen test starten.", "guests": "De test van de alarmen is voor de bewoners van dit huis."},
}


class Safety:
    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self._store: Store[dict[str, Any]] = Store(hass, STORAGE_VERSION, STORAGE_KEY)
        self.settings: dict[str, Any] = {"on": True, "lights": True, "heard": True}
        # Heard alarms: "heard:<screen>" -> rest until (after "I see it").
        self._heard_rest: dict[str, float] = {}
        self.emergency: dict[str, Any] | None = None
        # Test the alarms together: the test on the tablets now, and what sounds in it ("binary_sensor.x" or
        # "heard:<screen>": (kind, since)).
        self.test: dict[str, Any] | None = None
        self._sounding: dict[str, tuple[str, float]] = {}
        self._test_timer: Any = None
        self.soons: dict[str, dict[str, float]] = {}
        self._listeners: list[Any] = []
        self._unsubs: list[Any] = []
        self._started = time.time()

    async def async_load(self) -> None:
        data = await self._store.async_load() or {}
        self.settings = {**self.settings, **data.get("settings", {})}

    def state(self) -> dict[str, Any]:
        test = None
        if self.test:
            test = {
                **{k: v for k, v in self.test.items() if k != "rows"},
                "left": max(0, round(self.test["until"] - time.time())),
                "sounding": bool(self._sounding),
                "rows": [{k: v for k, v in r.items() if k != "ids"} for r in self.test["rows"]],
            }
        return {"settings": self.settings, "emergency": self.emergency, "test": test}

    def _tell(self) -> None:
        for listener in list(self._listeners):
            listener(self.state())

    def set_settings(self, settings: dict[str, Any]) -> None:
        self.settings = settings
        self._store.async_delay_save(lambda: {"settings": self.settings}, 2)
        self._tell()

    # Emergency.

    def start(self) -> None:
        @callback
        def sensors_only(data: Any) -> bool:
            new = data.get("new_state")
            return str(data["entity_id"]).startswith("binary_sensor.") and new is not None and new.attributes.get("device_class") in KINDS

        @callback
        def changed(event: Event) -> None:
            old, new = event.data.get("old_state"), event.data["new_state"]
            was = old.state if old else None
            if self.testing and KINDS[new.attributes["device_class"]] in TEST_KINDS:
                self._test_sensor(new.entity_id, new.state)
                return
            if new.state == "on" and was != "on":
                if was in (None, "unknown", "unavailable") and time.time() - self._started < START_S:
                    return
                self.hass.async_create_task(self.raise_for(new.entity_id))
            elif new.state == "off" and self.emergency and self.emergency["entity_id"] == new.entity_id and not self.emergency.get("clear"):
                self.emergency = {**self.emergency, "clear": True}
                self._tell()

        self._unsubs.append(self.hass.bus.async_listen("state_changed", changed, event_filter=sensors_only))

        @callback
        def stop(_event: Event) -> None:
            for u in self._unsubs:
                u()
            self._unsubs = []
            self._test_stop_timer()

        # Kept out of _unsubs: a one-time listener removes itself when it runs, and removing it again logs an error.
        self.hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, stop)

    def _where(self, entity_id: str) -> str:
        entry = er.async_get(self.hass).async_get(entity_id)
        area_id = entry.area_id if entry else None
        if entry and not area_id and entry.device_id:
            from homeassistant.helpers import device_registry as dr

            device = dr.async_get(self.hass).async_get(entry.device_id)
            area_id = device.area_id if device else None
        area = ar.async_get(self.hass).async_get_area(area_id) if area_id else None
        return area.name if area else ""

    async def raise_for(self, entity_id: str) -> None:
        if not self.settings.get("on"):
            return
        s = self.hass.states.get(entity_id)
        if s is None:
            return
        kind = KINDS[s.attributes.get("device_class")]
        # The same sensor again while its emergency is on screen: nothing new.
        if self.emergency and self.emergency["entity_id"] == entity_id and not self.emergency.get("clear") and not self.emergency.get("seen"):
            return
        await self._raise(kind, entity_id, str(s.attributes.get("friendly_name") or entity_id), self._where(entity_id))

    async def _raise(self, kind: str, entity_id: str, name: str, where: str, **extra: Any) -> None:
        # A real emergency ends a test at once.
        self._test_clear()
        self.emergency = {"id": f"{entity_id}:{int(time.time())}", "kind": kind, "entity_id": entity_id, "name": name, "where": where, "since": time.time(), **extra}
        self._tell()
        self.hass.bus.async_fire(EVENT_EMERGENCY, {"kind": kind, "entity_id": entity_id, "where": where, **extra})
        lit = False
        if kind in LIGHTS_FOR and self.settings.get("lights"):
            lights = [x.entity_id for x in self.hass.states.async_all("light") if x.state == "off"]
            if lights:
                try:
                    await self.hass.services.async_call("light", "turn_on", {"entity_id": lights, "brightness_pct": 100}, blocking=False)
                    lit = True
                except Exception:  # noqa: BLE001 - the alarm still goes out
                    _LOGGER.warning("Emergency: could not turn the lights on")
        told = await self._phones(self.text(kind, where, heard=bool(extra.get("heard"))), critical=True)
        # The tablets say what was done, only when it was.
        if self.emergency and self.emergency["entity_id"] == entity_id and (told or lit):
            self.emergency = {**self.emergency, "phones": told, "lights": lit}
            self._tell()

    # The wall hears alarms.

    def _screen_where(self, screen: str) -> str:
        from .follow import FOLLOW

        follow = self.hass.data.get(FOLLOW)
        area_id = follow.area_of(screen) if follow else None
        area = ar.async_get(self.hass).async_get_area(area_id) if area_id else None
        return area.name if area else ""

    async def heard(self, kind: str, screen: str) -> None:
        """A tablet heard an alarm's pattern ("smoke", "co"), a low battery chirp ("chirp"), or that it stopped ("quiet")."""
        key = f"heard:{screen}"
        where = self._screen_where(screen)
        if self.testing:
            self._test_heard(kind, key, where)
            return
        if kind == "quiet":
            if self.emergency and self.emergency["entity_id"] == key and not self.emergency.get("clear"):
                self.emergency = {**self.emergency, "clear": True}
                self._tell()
            return
        if not self.settings.get("on") or not self.settings.get("heard", True):
            return
        if kind == "chirp":
            from .notices import NOTICES

            notices = self.hass.data.get(NOTICES)
            if notices is not None:
                notices.chirp(screen, where)
            return
        if kind not in ("smoke", "co"):
            return
        # Any emergency on screen already says it (and the tablets' own alarm sound must not raise another).
        if self.emergency and not self.emergency.get("clear"):
            return
        if time.time() < self._heard_rest.get(key, 0):
            return
        _LOGGER.info("Emergency: %s heard by screen %s (%s)", kind, screen, where or "no room")
        await self._raise(kind, key, "", where, heard=True)

    # Test the alarms together.

    @property
    def testing(self) -> bool:
        return self.test is not None and not self.test.get("ended")

    def test_start(self) -> str | None:
        """Starts the ten minutes. Returns why not: "emergency", or "sounding" (an alarm is on already)."""
        if self.testing:
            return None
        if self.emergency and not self.emergency.get("clear"):
            return "emergency"
        rows: dict[str, dict[str, Any]] = {}
        registry = er.async_get(self.hass)
        for s in self.hass.states.async_all("binary_sensor"):
            kind = KINDS.get(s.attributes.get("device_class"))
            if kind not in TEST_KINDS:
                continue
            if s.state == "on":
                return "sounding"
            entry = registry.async_get(s.entity_id)
            # A smoke and carbon monoxide alarm is one alarm on the wall.
            key = (entry.device_id if entry else None) or s.entity_id
            row = rows.setdefault(key, {"key": key, "kind": kind, "room": self._where(s.entity_id), "name": self._alarm_name(s), "ok": False, "off": True, "ids": []})
            row["ids"].append(s.entity_id)
            if s.state not in ("unavailable", "unknown"):
                row["off"] = False
        if self.emergency:
            self.emergency = None
        now = time.time()
        self._sounding = {}
        self.test = {"id": f"test:{int(now)}", "since": now, "until": now + TEST_S, "heard": [],
                     "rows": sorted(rows.values(), key=lambda r: ((r["room"] or "\uffff").lower(), r["name"].lower()))}
        self._test_stop_timer()
        self._test_timer = async_track_time_interval(self.hass, self._test_look, timedelta(seconds=TEST_LOOK_S))
        self._tell()
        return None

    def test_voice(self, language: str | None) -> str:
        from .camera_ask import guests_here

        words = TEST_WORDS.get((language or self.hass.config.language or "en")[:2].lower(), TEST_WORDS["en"])
        if guests_here(self.hass):
            return words["guests"]
        return words["sounding" if self.test_start() else "started"]

    def _alarm_name(self, state: Any) -> str:
        from homeassistant.helpers import device_registry as dr

        entry = er.async_get(self.hass).async_get(state.entity_id)
        device = dr.async_get(self.hass).async_get(entry.device_id) if entry and entry.device_id else None
        return str((device and (device.name_by_user or device.name)) or state.attributes.get("friendly_name") or state.entity_id)

    def _test_sensor(self, entity_id: str, state: str) -> None:
        if not self.test:
            return
        row = next((r for r in self.test["rows"] if entity_id in r["ids"]), None)
        if state == "on":
            s = self.hass.states.get(entity_id)
            kind = KINDS[s.attributes["device_class"]] if s else "smoke"
            self._sounding.setdefault(entity_id, (kind, time.time()))
            if row is None:
                # An alarm that joined Home Assistant during the test.
                row = {"key": entity_id, "kind": kind, "room": self._where(entity_id), "name": self._alarm_name(s) if s else entity_id, "ids": [entity_id]}
                self.test["rows"].append(row)
            row.update(ok=True, off=False)
        else:
            # Gone while it sounds (a fire takes it out): it still counts as sounding, and becomes real.
            if state == "off":
                self._sounding.pop(entity_id, None)
            if row and not row["ok"]:
                row["off"] = all((x := self.hass.states.get(i)) is None or x.state in ("unavailable", "unknown") for i in row["ids"])
        self._tell()

    def _test_heard(self, kind: str, key: str, where: str) -> None:
        """A tablet heard an alarm: it says so by the tablet's room. It never ticks a smart alarm, because the sound may
        come from the next room."""
        if not self.test or kind == "chirp":
            return
        if kind == "quiet":
            self._sounding.pop(key, None)
        else:
            self._sounding.setdefault(key, (kind, time.time()))
            if where not in self.test["heard"]:
                self.test["heard"] = [*self.test["heard"], where]
        self._tell()

    @callback
    def _test_look(self, _now: Any = None) -> None:
        """Every few seconds: an alarm that sounds for too long is real, and the test ends when its time is over."""
        if not self.test:
            self._test_stop_timer()
            return
        now = time.time()
        if self.test.get("ended"):
            if now - self.test["ended"] > TEST_RESULT_S:
                self._test_clear()
                self._tell()
            return
        for key, (_kind, since) in self._sounding.items():
            if now - since > (TEST_HEARD_S if key.startswith("heard:") else TEST_SENSOR_S):
                self._test_real(key)
                return
        # The end waits for an alarm that still sounds: it stops, or it turns out to be real.
        if now >= self.test["until"] and not self._sounding:
            self.test = {**self.test, "ended": now}
            self._tell()

    def _test_real(self, key: str | None) -> None:
        """The real emergency, from this alarm; None: someone said so and nothing sounds."""
        kind = self._sounding[key][0] if key else "smoke"
        heard = bool(key and key.startswith("heard:"))
        where = "" if not key else self._screen_where(key.removeprefix("heard:")) if heard else self._where(key)
        s = self.hass.states.get(key) if key and not heard else None
        name = str(s.attributes.get("friendly_name") or key) if s else ""
        _LOGGER.info("Emergency during an alarm test: %s", key or "someone said it is real")
        self._test_clear()
        self.hass.async_create_task(self._raise(kind, key or "said", name, where, **({"heard": True} if heard else {})))

    def test_real(self) -> None:
        """ "This is real" on a tablet: the alarm that sounds longest, else smoke, with no room (nobody said where)."""
        if self.emergency and not self.emergency.get("clear"):
            return
        key = min(self._sounding, key=lambda k: (k.startswith("heard:"), self._sounding[k][1]), default=None) if self.testing else None
        self._test_real(key)

    def test_done(self) -> None:
        """Someone is done: the result shows (once nothing sounds any more). With the result on screen: it closes."""
        if not self.test:
            return
        if self.test.get("ended"):
            self._test_clear()
        else:
            self.test["until"] = time.time()
            self._test_look()
        self._tell()

    def _test_clear(self) -> None:
        self.test = None
        self._sounding = {}
        self._test_stop_timer()

    def _test_stop_timer(self) -> None:
        if self._test_timer:
            self._test_timer()
            self._test_timer = None

    def text(self, kind: str, where: str, heard: bool = False) -> str:
        lang = (self.hass.config.language or "en")[:2]
        w = WORDS.get(lang, WORDS["en"])
        out = w["in"].format(what=w[kind], where=where) if where else w["alone"].format(what=w[kind])
        return f"{out} {w['heard']}" if heard else out

    async def _phones(self, text: str, critical: bool = False) -> int:
        services: list[str] = []
        for p in self.hass.states.async_all("person"):
            for s in phone_services(self.hass, p.entity_id):
                if s not in services:
                    services.append(s)
        # Critical: it sounds through a phone's silent mode (iPhone critical alert, Android alarm channel).
        data = {"push": {"sound": {"name": "default", "critical": 1, "volume": 1.0}}, "ttl": 0, "priority": "high", "channel": "alarm_stream"} if critical else {}
        told = 0
        for s in services:
            try:
                await self.hass.services.async_call("notify", s, {"title": "Dashboard Studio", "message": text, **({"data": data} if data else {})}, blocking=True)
                told += 1
            except Exception:  # noqa: BLE001
                _LOGGER.warning("Emergency: could not tell %s", s)
        return told

    def seen(self, emergency_id: str) -> None:
        """Someone touched "I see it": the alarm ends on every tablet."""
        if self.emergency and self.emergency["id"] == emergency_id:
            if self.emergency.get("heard"):
                self._heard_rest[self.emergency["entity_id"]] = time.time() + HEARD_REST_S
            self.emergency = None
            self._tell()

    # Soon.

    def soon(self, key: str) -> str:
        """A tablet asks before a round of a Soon moment: "show", "wait", or "phones" (Home Assistant told them)."""
        now = time.time()
        self.soons = {k: v for k, v in self.soons.items() if now - v["last"] < 2 * 3600}
        s = self.soons.setdefault(key, {"rounds": 0, "last": 0.0, "rest": 0.0})
        if now < s["rest"] or now - s["last"] < SOON_EVERY_S:
            return "wait"
        s["last"] = now
        if s["rounds"] >= SOON_ROUNDS:
            s["rest"] = now + SOON_REST_S
            return "phones"
        s["rounds"] += 1
        return "show"

    def soon_answered(self, key: str) -> None:
        """Someone answered: the moment rests for an hour."""
        now = time.time()
        self.soons[key] = {"rounds": 0, "last": now, "rest": now + SOON_REST_S}


async def async_setup(hass: HomeAssistant) -> None:
    safety = Safety(hass)
    await safety.async_load()
    hass.data[SAFETY] = safety
    safety.start()
    for command in (ws_subscribe, ws_seen, ws_settings, ws_soon, ws_soon_answered, ws_heard, ws_test):
        websocket_api.async_register_command(hass, command)


# Wall tablets often use a plain (non-admin) user: they may follow, answer and ask. Only the Studio's settings
# need an admin.


@websocket_api.websocket_command({vol.Required("type"): "hadash/safety/subscribe"})
@callback
def ws_subscribe(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    safety: Safety = hass.data[SAFETY]

    @callback
    def forward(state: dict[str, Any]) -> None:
        connection.send_message(websocket_api.event_message(msg["id"], state))

    safety._listeners.append(forward)

    @callback
    def unsub() -> None:
        if forward in safety._listeners:
            safety._listeners.remove(forward)

    connection.subscriptions[msg["id"]] = unsub
    connection.send_result(msg["id"])
    forward(safety.state())


@websocket_api.websocket_command({vol.Required("type"): "hadash/safety/seen", vol.Required("emergency"): str})
@callback
def ws_seen(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    hass.data[SAFETY].seen(msg["emergency"])
    connection.send_result(msg["id"])


@websocket_api.websocket_command({vol.Required("type"): "hadash/safety/settings", vol.Required("settings"): SETTINGS_SCHEMA})
@websocket_api.require_admin
@callback
def ws_settings(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    hass.data[SAFETY].set_settings(msg["settings"])
    connection.send_result(msg["id"], hass.data[SAFETY].state())


@websocket_api.websocket_command(
    {vol.Required("type"): "hadash/safety/soon", vol.Required("key"): vol.All(str, vol.Length(min=1, max=200)), vol.Required("text"): vol.All(str, vol.Length(min=1, max=300))}
)
@websocket_api.async_response
async def ws_soon(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    safety: Safety = hass.data[SAFETY]
    what = safety.soon(msg["key"])
    if what == "phones":
        await safety._phones(msg["text"])
    connection.send_result(msg["id"], {"do": what})


@websocket_api.websocket_command({vol.Required("type"): "hadash/safety/soon_answered", vol.Required("key"): vol.All(str, vol.Length(min=1, max=200))})
@callback
def ws_soon_answered(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    hass.data[SAFETY].soon_answered(msg["key"])
    connection.send_result(msg["id"])


@websocket_api.websocket_command(
    {vol.Required("type"): "hadash/safety/heard", vol.Required("kind"): vol.In(("smoke", "co", "chirp", "quiet")), vol.Required("screen"): vol.All(str, vol.Length(max=200))}
)
@websocket_api.async_response
async def ws_heard(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    await hass.data[SAFETY].heard(msg["kind"], msg["screen"])
    connection.send_result(msg["id"])


@websocket_api.websocket_command(
    {vol.Required("type"): "hadash/safety/test", vol.Required("do"): vol.In(("start", "done", "real"))}
)
@callback
def ws_test(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """Test the alarms together. A guest cannot start a test, but anyone can say that it is real."""
    safety: Safety = hass.data[SAFETY]
    if msg["do"] == "real":
        safety.test_real()
    elif msg["do"] == "done":
        safety.test_done()
    else:
        from .camera_ask import guests_here

        why = "guests" if guests_here(hass) else safety.test_start()
        if why:
            connection.send_error(msg["id"], why, "The alarm test cannot start now.")
            return
    connection.send_result(msg["id"])
