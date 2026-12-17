"""Remember this: a room as it is now becomes a named memory, and its name brings it back.

"Okay Nabu, remember this as movie night" keeps each light of the room (on or off, brightness and color), the
shades (how far open) and the fans, and the volume of the speakers that are on. Later "Okay Nabu, movie night"
brings the room back, gliding over two seconds, with Undo for a minute. A tap on the Remember tile does the same.

Each memory is also a real Home Assistant scene in its room (scene.py), so it shows on Room cards and the Scenes
card, and works in automations and Apple Home, with no setup.

What is never kept: what plays. Bringing back a song or a video could start media on a device where nobody asked
for it (Radu, 5 Dec 2026: media never moves without the person's own yes). Only the volume comes back, and only on
a speaker that is on.

The home also notices when each memory is used. When one is used at about the same time on two or more days, the
tile offers it again at that time (Pro): "Movie night? You often set it around 8 PM."

Free: three memories, by voice or by tap, Undo, and the scenes. Pro: as many as you like, the offer at the usual
time, and the whole home in one memory ("remember the whole house as goodnight").
"""

from __future__ import annotations

import logging
import math
import re
import secrets
import time
from collections.abc import Callable
from typing import Any

import voluptuous as vol

from homeassistant.components import websocket_api
from homeassistant.core import Context, HomeAssistant, State, callback
from homeassistant.helpers import area_registry as ar, device_registry as dr, entity_registry as er
from homeassistant.helpers.state import async_reproduce_state
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import DOMAIN, PRO, STORAGE_VERSION

_LOGGER = logging.getLogger(__name__)

REMEMBER = "hadash_remember"
STORAGE_KEY = "hadash.remember"
FREE = 3
# How long Undo stays after a memory comes back.
UNDO_S = 60
# The glide, in seconds: lights fade into the memory instead of jumping.
GLIDE = 2
# How many past uses each memory keeps, to find its usual time.
KEEP_USES = 24
MAX_NAME = 40
# What a memory holds. Switches are left out on purpose: a switch can be a pump, a heater or a garage.
DOMAINS = ("light", "cover", "fan", "media_player")
ASLEEP = {"off", "standby", "unavailable", "unknown"}

LIGHT_COLOR = {
    "color_temp": "color_temp_kelvin",
    "hs": "hs_color",
    "rgb": "rgb_color",
    "xy": "xy_color",
    "rgbw": "rgbw_color",
    "rgbww": "rgbww_color",
}
# A name may never start like a command: "turn off", "what is" would take the sentence from Assist.
COMMAND_WORDS = {
    "turn", "switch", "set", "what", "whats", "how", "is", "are", "open", "close", "play", "stop", "pause", "show",
    "lock", "unlock", "cancel", "remember", "forget", "start", "allume", "eteins", "ouvre", "ferme", "schalte", "mach",
    "enciende", "apaga", "abre", "cierra", "zet", "doe", "open", "sluit", "speel", "wat", "hoe", "volume", "louder", "quieter", "clean", "vacuum", "timer", "alarm",
}


def plain(value: str) -> str:
    from .voice import plain as _plain

    return _plain(value)


def kelvin_rgb(k: float) -> tuple[int, int, int]:
    """A white light's color, close enough for a picture (Tanner Helland's curve)."""
    t = max(1000.0, min(40000.0, k)) / 100
    if t <= 66:
        r = 255.0
        g = 99.4708025861 * math.log(t) - 161.1195681661
        b = 0.0 if t <= 19 else 138.5177312231 * math.log(t - 10) - 305.0447927307
    else:
        r = 329.698727446 * ((t - 60) ** -0.1332047592)
        g = 288.1221695283 * ((t - 60) ** -0.0755148492)
        b = 255.0
    return tuple(int(max(0, min(255, v))) for v in (r, g, b))  # type: ignore[return-value]


def _hex(rgb: Any) -> str:
    r, g, b = (int(max(0, min(255, float(v)))) for v in list(rgb)[:3])
    return f"#{r:02x}{g:02x}{b:02x}"


def light_color(attrs: dict[str, Any]) -> str:
    """What a light looks like to the eye, as one color."""
    if attrs.get("rgb_color"):
        return _hex(attrs["rgb_color"])
    if attrs.get("color_temp_kelvin"):
        return _hex(kelvin_rgb(float(attrs["color_temp_kelvin"])))
    if attrs.get("hs_color"):
        import colorsys

        h, s = attrs["hs_color"]
        return _hex(v * 255 for v in colorsys.hsv_to_rgb(float(h) / 360, float(s) / 100, 1))
    # A plain dimmable bulb: warm white.
    return "#ffc98f"


def capture_one(state: State) -> dict[str, Any] | None:
    """One device as it is now, with only what brings it back: never the whole state."""
    domain = state.domain
    a = state.attributes
    if state.state in ("unavailable", "unknown"):
        return None
    if domain == "light":
        if state.state != "on":
            return {"state": "off"}
        out: dict[str, Any] = {"state": "on"}
        if a.get("brightness") is not None:
            out["brightness"] = a["brightness"]
        mode = a.get("color_mode")
        key = LIGHT_COLOR.get(str(mode))
        if key and a.get(key) is not None:
            out["color_mode"] = mode
            out[key] = list(a[key]) if isinstance(a[key], (list, tuple)) else a[key]
        return out
    if domain == "cover":
        if state.state not in ("open", "closed", "opening", "closing"):
            return None
        out = {"state": "open" if state.state in ("open", "opening") else "closed"}
        if a.get("current_position") is not None:
            out["current_position"] = a["current_position"]
        if a.get("current_tilt_position") is not None:
            out["current_tilt_position"] = a["current_tilt_position"]
        return out
    if domain == "fan":
        out = {"state": "on" if state.state == "on" else "off"}
        if state.state == "on" and a.get("percentage") is not None:
            out["percentage"] = a["percentage"]
        return out
    if domain == "media_player":
        # Only the volume, and only of a speaker that is on (see the top of this file).
        if state.state in ASLEEP or a.get("volume_level") is None:
            return None
        return {"volume_level": round(float(a["volume_level"]), 2)}
    return None


class Remember:
    """The home's memories: {id: {name, area, whole, created, uses, devices}}."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self._store: Store[dict[str, Any]] = Store(hass, STORAGE_VERSION, STORAGE_KEY)
        self.memories: dict[str, dict[str, Any]] = {}
        self.last: dict[str, Any] | None = None
        self._listeners: list[Callable[[dict[str, Any]], None]] = []
        # The scene platform adds and removes its entities when a memory comes or goes.
        self.on_change: list[Callable[[], None]] = []

    async def async_load(self) -> None:
        data = await self._store.async_load() or {}
        self.memories = data.get("memories", {}) if isinstance(data, dict) else {}

    def _save(self) -> None:
        self._store.async_delay_save(lambda: {"memories": self.memories}, 1)

    def pro(self) -> bool:
        manager = self.hass.data.get(PRO)
        if manager is None:
            return True
        try:
            return manager.state().get("plan") in ("pro", "trial")
        except Exception:  # noqa: BLE001 - a license problem never loses a memory
            return True

    # ---- What a room holds ----

    def area_of(self, entity_id: str) -> str | None:
        entry = er.async_get(self.hass).async_get(entity_id)
        if entry is None:
            return None
        if entry.area_id:
            return entry.area_id
        device = dr.async_get(self.hass).async_get(entry.device_id) if entry.device_id else None
        return device.area_id if device else None

    def devices(self, area: str | None) -> list[str]:
        """The lights, shades, fans and speakers of a room (or of every room), as the person sees them."""
        reg = er.async_get(self.hass)
        out = []
        for state in self.hass.states.async_all(DOMAINS):
            entry = reg.async_get(state.entity_id)
            if entry is None or entry.disabled_by or entry.hidden_by or entry.entity_category is not None:
                continue
            # A wall tablet's own player is the tablet: its volume is the tablet's business.
            if entry.platform == DOMAIN:
                continue
            # Light groups would fight with their own members.
            if state.domain == "light" and state.attributes.get("entity_id"):
                continue
            where = self.area_of(state.entity_id)
            if (area is None and where) or (area is not None and where == area):
                out.append(state.entity_id)
        return sorted(out)

    def capture(self, area: str | None) -> dict[str, dict[str, Any]]:
        out = {}
        for entity_id in self.devices(area):
            state = self.hass.states.get(entity_id)
            got = capture_one(state) if state is not None else None
            if got is not None:
                out[entity_id] = got
        return out

    # ---- Names ----

    def area_name(self, area: str | None) -> str:
        found = ar.async_get(self.hass).async_get_area(area) if area else None
        return found.name if found else ""

    def find(self, said: str, area: str | None = None) -> dict[str, Any] | None:
        """The memory with this name: in the talker's room first, then the whole home, then anywhere."""
        words = plain(said)
        words = re.sub(r"^(the|le|la|les|l|der|die|das|el|los|las) ", "", words)
        named = [m for m in self.memories.values() if plain(m["name"]) in (words, plain(said))]
        if not named:
            return None
        named.sort(key=lambda m: (m.get("area") != area, not m.get("whole"), -m["created"]))
        return named[0]

    @staticmethod
    def clean_name(name: str) -> str:
        name = re.sub(r"[\[\](){}<>|#;]", " ", name or "")
        name = " ".join(name.split()).strip(" .,!?:")[:MAX_NAME]
        return name[:1].upper() + name[1:]

    @staticmethod
    def name_ok(name: str) -> bool:
        words = plain(name).split()
        return 0 < len(words) <= 5 and words[0] not in COMMAND_WORDS

    def auto_name(self, area: str | None, language: str | None = None) -> str:
        """No name said: the part of the day, then a number if it is taken ("Evening", "Evening 2")."""
        hour = dt_util.now().hour
        part = "morning" if 5 <= hour < 12 else "afternoon" if 12 <= hour < 17 else "evening" if 17 <= hour < 22 else "night"
        base = say(part, language)
        taken = {plain(m["name"]) for m in self.memories.values() if m.get("area") == area}
        name, n = base, 2
        while plain(name) in taken:
            name, n = f"{base} {n}", n + 1
        return name

    # ---- Save, bring back, undo, forget ----

    def save(self, area: str | None, name: str = "", *, language: str | None = None) -> dict[str, Any]:
        """{"ok": True, "id", "updated"} or {"ok": False, "reason": "pro" | "empty" | "name" | "room"}."""
        whole = area is None
        if whole and not self.pro():
            return {"ok": False, "reason": "pro"}
        if not whole and ar.async_get(self.hass).async_get_area(area) is None:
            return {"ok": False, "reason": "room"}
        name = self.clean_name(name) or self.auto_name(area, language)
        if not self.name_ok(name):
            return {"ok": False, "reason": "name"}
        devices = self.capture(area)
        if not any(k.split(".")[0] != "media_player" for k in devices):
            return {"ok": False, "reason": "empty"}
        same = next((m for m in self.memories.values() if plain(m["name"]) == plain(name) and m.get("area") == area), None)
        if same is None and not self.pro() and len(self.memories) >= FREE:
            return {"ok": False, "reason": "pro"}
        now = time.time()
        if same is not None:
            same.update(devices=devices, name=name, uses=[*same.get("uses", []), now][-KEEP_USES:])
            memory = same
        else:
            memory = {
                "id": secrets.token_hex(4), "name": name, "area": area, "whole": whole,
                "created": now, "uses": [now], "devices": devices,
            }
            self.memories[memory["id"]] = memory
        self._changed()
        return {"ok": True, "id": memory["id"], "name": name, "updated": same is not None}

    async def recall(self, memory_id: str, context: Context | None = None) -> bool:
        memory = self.memories.get(memory_id)
        if memory is None:
            return False
        devices: dict[str, dict[str, Any]] = memory["devices"]
        before = {}
        for entity_id in devices:
            state = self.hass.states.get(entity_id)
            got = capture_one(state) if state is not None else None
            if got is not None:
                before[entity_id] = got
        await self._apply(devices, context)
        memory["uses"] = [*memory.get("uses", []), time.time()][-KEEP_USES:]
        self.last = {"id": memory_id, "at": time.time(), "before": before}
        self._changed()
        return True

    async def _apply(self, devices: dict[str, dict[str, Any]], context: Context | None) -> None:
        states, volumes = [], {}
        for entity_id, want in devices.items():
            if entity_id.startswith("media_player."):
                volumes[entity_id] = want.get("volume_level")
                continue
            if self.hass.states.get(entity_id) is None:
                continue
            attrs = {k: v for k, v in want.items() if k != "state"}
            states.append(State(entity_id, want["state"], attrs))
        if states:
            await async_reproduce_state(self.hass, states, context=context, reproduce_options={"transition": GLIDE})
        for entity_id, level in volumes.items():
            state = self.hass.states.get(entity_id)
            # A speaker that is off stays off: the volume waits, nothing starts.
            if level is None or state is None or state.state in ASLEEP:
                continue
            try:
                await self.hass.services.async_call(
                    "media_player", "volume_set", {"entity_id": entity_id, "volume_level": level}, blocking=True, context=context
                )
            except Exception:  # noqa: BLE001 - one speaker never stops the room
                _LOGGER.debug("Remember this: could not set the volume of %s", entity_id, exc_info=True)

    async def undo(self) -> bool:
        last = self.last
        if not last or time.time() - last["at"] > UNDO_S:
            return False
        self.last = None
        await self._apply(last["before"], None)
        self._tell()
        return True

    def forget(self, memory_id: str) -> bool:
        if self.memories.pop(memory_id, None) is None:
            return False
        if self.last and self.last["id"] == memory_id:
            self.last = None
        self._changed()
        return True

    def rename(self, memory_id: str, name: str) -> dict[str, Any]:
        memory = self.memories.get(memory_id)
        name = self.clean_name(name)
        if memory is None:
            return {"ok": False, "reason": "gone"}
        if not self.name_ok(name):
            return {"ok": False, "reason": "name"}
        memory["name"] = name
        self._changed()
        return {"ok": True, "id": memory_id, "name": name}

    def _changed(self) -> None:
        self._save()
        for change in list(self.on_change):
            change()
        self._tell()

    # ---- What the tiles see ----

    def usual(self, memory: dict[str, Any]) -> dict[str, Any] | None:
        """The time a memory is often used, when two or more uses on the same kind of day fall close together."""
        uses = [dt_util.as_local(dt_util.utc_from_timestamp(u)) for u in memory.get("uses", [])]
        best: dict[str, Any] | None = None
        for kind in ("weekdays", "weekends"):
            mins = sorted(u.hour * 60 + u.minute for u in uses if (u.weekday() >= 5) == (kind == "weekends"))
            for m in mins:
                near = [x for x in mins if abs(x - m) <= 45]
                days = {u.date() for u in uses if (u.weekday() >= 5) == (kind == "weekends") and abs(u.hour * 60 + u.minute - m) <= 45}
                if len(days) >= 2 and (best is None or len(days) > best["n"]):
                    best = {"minute": sorted(near)[len(near) // 2], "days": kind, "n": len(days)}
        if best is not None:
            # Both kinds of day at about the same time: every day.
            other = "weekends" if best["days"] == "weekdays" else "weekdays"
            if any(abs(u.hour * 60 + u.minute - best["minute"]) <= 45 for u in uses if (u.weekday() >= 5) == (other == "weekends")):
                best["days"] = "all"
        return best

    def _print(self, devices: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
        """The light print: the color and brightness of each light that is on, brightest first."""
        lights = [(k, v) for k, v in devices.items() if k.startswith("light.") and v.get("state") == "on"]
        out = [{"c": light_color(v), "b": round(min(1.0, max(0.12, float(v.get("brightness", 255)) / 255)), 2)} for _, v in lights]
        out.sort(key=lambda x: -x["b"])
        return out[:6]

    def _show(self, m: dict[str, Any], pro: bool) -> dict[str, Any]:
        devices: dict[str, dict[str, Any]] = m["devices"]
        lights = [v for k, v in devices.items() if k.startswith("light.")]
        covers = [v for k, v in devices.items() if k.startswith("cover.")]
        positions = [v.get("current_position", 100 if v["state"] == "open" else 0) for v in covers]
        out = {
            "id": m["id"], "name": m["name"], "area": m.get("area"), "whole": bool(m.get("whole")),
            "created": m["created"], "used": max(m.get("uses") or [m["created"]]),
            "print": self._print(devices),
            "lights": len(lights), "lit": sum(1 for v in lights if v["state"] == "on"),
            "shades": round(sum(positions) / len(positions)) if positions else None,
            "speakers": sum(1 for k in devices if k.startswith("media_player.")),
            # The lights as they will be, so a tile can tell when the room is already like this.
            "match": {k: v["state"] for k, v in devices.items() if k.startswith("light.")},
        }
        if pro:
            out["usual"] = self.usual(m)
        return out

    def state(self) -> dict[str, Any]:
        pro = self.pro()
        last = None
        if self.last and time.time() - self.last["at"] < UNDO_S and self.last["id"] in self.memories:
            last = {"id": self.last["id"], "at": self.last["at"], "name": self.memories[self.last["id"]]["name"]}
        memories = sorted(self.memories.values(), key=lambda m: m["created"])
        return {
            "memories": [self._show(m, pro) for m in memories],
            "last": last,
            "pro": pro,
            "free_left": None if pro else max(0, FREE - len(self.memories)),
        }

    def _tell(self) -> None:
        s = self.state()
        for listener in list(self._listeners):
            listener(s)


# ---- Voice ----

# "remember this as movie night", "remember the kitchen as dinner", "remember the whole house as goodnight".
SENTENCES = {
    "save": [
        "remember {what} as {name}",
        "(retiens|memorise|mémorise|enregistre) {what} (comme|sous le nom) {name}",
        "(merk dir|merke dir|speichere) {what} als {name}",
        "(recuerda|guarda|memoriza) {what} como {name}",
        "(onthoud|bewaar) {what} als {name}",
    ],
    "save_here": [
        "remember (this|this room|the room|it|that|this light|this lighting|this moment)",
        "(retiens|memorise|mémorise) (ça|ca|cette ambiance|cette pièce|cette piece)",
        "(merk dir|merke dir) (das|diesen raum|dieses licht|diese stimmung)",
        "(recuerda|memoriza) (esto|esta habitación|esta habitacion|este ambiente)",
        "onthoud (dit|deze kamer|dit licht|deze sfeer)",
    ],
    "back": [
        "(bring back|recall|restore) [the] {name}",
        "(remets|rétablis|retablis) {name}",
        "(stell|stelle) {name} wieder her",
        "(vuelve a poner|restaura) {name}",
        "(breng|zet) {name} terug",
        "herstel {name}",
    ],
    "forget": [
        "forget [the] [scene|memory] {name}",
        "oublie {name}",
        "vergiss {name}",
        "olvida {name}",
        "vergeet {name}",
    ],
}
# Said as "what": the talker's room.
HERE = {
    "this", "this room", "the room", "it", "that", "here", "this light", "this lighting", "this moment",
    "ca", "cette ambiance", "cette piece", "ici", "das", "diesen raum", "dieses licht", "hier",
    "esto", "esta habitacion", "este ambiente", "aqui",
    "dit", "deze kamer", "de kamer", "het", "dat", "dit licht", "deze sfeer", "dit moment",
}
WHOLE = {
    "the whole house", "the house", "the whole home", "the home", "everything", "the whole place", "all of it",
    "toute la maison", "la maison", "tout", "das ganze haus", "das haus", "alles", "toda la casa", "la casa", "todo",
    "het hele huis", "hele huis", "het huis",
}
# A memory's own name, said alone or with a few words around it, brings it back.
BACK_FORMS = ["{n}", "{n} please", "[it's|it is|time for] {n}", "(set|start|turn on) [the] {n}"]

TEXT = {
    "saved": {
        "en": "I'll remember this as {name}. Say {name} to bring it back.",
        "fr": "Je retiens cette ambiance : {name}. Dites {name} pour la retrouver.",
        "de": "Ich merke mir das als {name}. Sag {name}, um es zurückzuholen.",
        "es": "Lo recordaré como {name}. Di {name} para volver a ponerlo.",
        "nl": "Ik onthoud dit als {name}. Zeg {name} om het terug te brengen.",
    },
    "updated": {
        "en": "I updated {name} to this.",
        "fr": "J'ai mis à jour {name}.",
        "de": "Ich habe {name} aktualisiert.",
        "es": "He actualizado {name}.",
        "nl": "Ik heb {name} bijgewerkt.",
    },
    "back": {
        "en": "{name}.",
        "fr": "{name}.",
        "de": "{name}.",
        "es": "{name}.",
        "nl": "{name}.",
    },
    "forgot": {
        "en": "I forgot {name}.",
        "fr": "J'ai oublié {name}.",
        "de": "Ich habe {name} vergessen.",
        "es": "He olvidado {name}.",
        "nl": "Ik ben {name} vergeten.",
    },
    "unknown": {
        "en": "I don't remember anything called {name}.",
        "fr": "Je ne connais rien qui s'appelle {name}.",
        "de": "Ich kenne nichts namens {name}.",
        "es": "No recuerdo nada llamado {name}.",
        "nl": "Ik herinner me niets dat {name} heet.",
    },
    "which_room": {
        "en": "Which room? Say, for example: remember the living room as movie night.",
        "fr": "Quelle pièce ? Dites par exemple : retiens le salon comme soirée film.",
        "de": "Welcher Raum? Sag zum Beispiel: merk dir das Wohnzimmer als Filmabend.",
        "es": "¿Qué habitación? Di por ejemplo: recuerda el salón como noche de cine.",
        "nl": "Welke kamer? Zeg bijvoorbeeld: onthoud de woonkamer als filmavond.",
    },
    "empty": {
        "en": "There are no lights or shades in this room to remember.",
        "fr": "Il n'y a ni lumière ni store à retenir dans cette pièce.",
        "de": "In diesem Raum gibt es kein Licht und keine Rollos zum Merken.",
        "es": "No hay luces ni persianas que recordar en esta habitación.",
        "nl": "Er zijn geen lampen of zonwering in deze kamer om te onthouden.",
    },
    "pro": {
        "en": "Three memories are free. Dashboard Studio Pro remembers as many as you like, and the whole home at once.",
        "fr": "Trois souvenirs sont gratuits. Dashboard Studio Pro en retient autant que vous voulez, et toute la maison d'un coup.",
        "de": "Drei Erinnerungen sind gratis. Dashboard Studio Pro merkt sich so viele du willst, auch das ganze Zuhause.",
        "es": "Tres recuerdos son gratis. Dashboard Studio Pro recuerda todos los que quieras, y toda la casa a la vez.",
        "nl": "Drie herinneringen zijn gratis. Dashboard Studio Pro onthoudt er zoveel als je wilt, en het hele huis tegelijk.",
    },
    "name": {
        "en": "Please choose another name. A name can't start like a command.",
        "fr": "Choisissez un autre nom. Un nom ne peut pas commencer comme une commande.",
        "de": "Bitte wähle einen anderen Namen. Ein Name darf nicht wie ein Befehl beginnen.",
        "es": "Elige otro nombre. Un nombre no puede empezar como una orden.",
        "nl": "Kies een andere naam. Een naam mag niet beginnen als een opdracht.",
    },
    "morning": {"en": "Morning", "fr": "Matin", "de": "Morgen", "es": "Mañana", "nl": "Ochtend"},
    "afternoon": {"en": "Afternoon", "fr": "Après-midi", "de": "Nachmittag", "es": "Tarde", "nl": "Middag"},
    "evening": {"en": "Evening", "fr": "Soirée", "de": "Abend", "es": "Noche", "nl": "Avond"},
    "night": {"en": "Night", "fr": "Nuit", "de": "Nacht", "es": "Madrugada", "nl": "Nacht"},
}


def say(key: str, language: str | None, **args: str) -> str:
    lang = (language or "en").split("-")[0].lower()
    return TEXT[key].get(lang, TEXT[key]["en"]).format(**args)


def find_area(hass: HomeAssistant, said: str) -> str | None:
    """The area whose name or alias was said, with or without "the": "the kitchen", "la cuisine"."""
    words = plain(said)
    bare = re.sub(r"^(the|le|la|les|l|der|die|das|dem|den|el|los|las|im|in) ", "", words)
    for area in ar.async_get(hass).async_list_areas():
        names = {plain(n) for n in [area.name, *(area.aliases or [])]}
        if words in names or bare in names:
            return area.id
    return None


async def async_voice_save(hass: HomeAssistant, what: str, name: str, device_id: str | None, language: str | None) -> str:
    remember: Remember = hass.data[REMEMBER]
    said = plain(what)
    if said in WHOLE:
        area = None
    elif said in HERE or not said:
        from .room_sound import area_of_device

        area = area_of_device(hass, device_id)
        if area is None:
            return say("which_room", language)
    else:
        area = find_area(hass, what)
        if area is None:
            return say("which_room", language)
    result = remember.save(area, name, language=language)
    if not result["ok"]:
        return say(result["reason"] if result["reason"] in TEXT else "empty", language)
    return say("updated" if result["updated"] else "saved", language, name=result["name"])


async def async_voice_back(hass: HomeAssistant, name: str, device_id: str | None, language: str | None) -> str:
    from .room_sound import area_of_device

    remember: Remember = hass.data[REMEMBER]
    memory = remember.find(name, area_of_device(hass, device_id))
    if memory is None:
        return say("unknown", language, name=name)
    await remember.recall(memory["id"])
    return say("back", language, name=memory["name"])


async def async_voice_forget(hass: HomeAssistant, name: str, language: str | None) -> str:
    remember: Remember = hass.data[REMEMBER]
    memory = remember.find(name)
    if memory is None:
        return say("unknown", language, name=name)
    remember.forget(memory["id"])
    return say("forgot", language, name=memory["name"])


def _register(manager: Any, sentences: list[str], call: Any) -> Callable[[], None] | None:
    try:
        from homeassistant.components.conversation.trigger import TriggerDetails
    except ImportError:
        TriggerDetails = None
    out = manager.register_trigger(TriggerDetails(sentences, call)) if TriggerDetails is not None else manager.register_trigger(sentences, call)
    return out if callable(out) else None


def name_sentences(name: str) -> list[str]:
    """The sentences that say a memory's own name: "movie night", "movie night please", "it's movie night"."""
    spoken = " ".join(re.sub(r"[^\w' ]+", " ", name.lower()).split())
    words = sorted({w for w in (spoken, plain(name)) if w})
    if not words:
        return []
    n = words[0] if len(words) == 1 else "(" + "|".join(words) + ")"
    return [form.replace("{n}", n) for form in BACK_FORMS]


@callback
def async_register_voice(hass: HomeAssistant) -> None:
    """The fixed sentences, and one sentence group per memory name, kept in step as memories come and go."""
    try:
        from homeassistant.components.conversation.agent_manager import get_agent_manager
    except ImportError:
        return
    remember: Remember = hass.data[REMEMBER]

    def slot(result: Any, key: str) -> str:
        entity = result.entities.get(key)
        return str(entity.text if entity is not None else "").strip()

    async def save(user_input: Any, result: Any) -> str | None:
        return await async_voice_save(hass, slot(result, "what"), slot(result, "name"), getattr(user_input, "device_id", None), user_input.language)

    async def save_here(user_input: Any, result: Any) -> str | None:
        return await async_voice_save(hass, "this", "", getattr(user_input, "device_id", None), user_input.language)

    async def back(user_input: Any, result: Any) -> str | None:
        return await async_voice_back(hass, slot(result, "name"), getattr(user_input, "device_id", None), user_input.language)

    async def forget(user_input: Any, result: Any) -> str | None:
        return await async_voice_forget(hass, slot(result, "name"), user_input.language)

    try:
        manager = get_agent_manager(hass)
        for key, call in (("save", save), ("save_here", save_here), ("back", back), ("forget", forget)):
            _register(manager, SENTENCES[key], call)
    except Exception:  # noqa: BLE001
        _LOGGER.warning("Remember this: could not add the Assist sentences", exc_info=True)
        return

    named: dict[str, Callable[[], None] | None] = {}

    def by_name(name: str) -> Any:
        async def run(user_input: Any, result: Any) -> str | None:
            return await async_voice_back(hass, name, getattr(user_input, "device_id", None), user_input.language)

        return run

    @callback
    def sync() -> None:
        want = {plain(m["name"]) for m in remember.memories.values() if plain(m["name"])}
        for n in [n for n in named if n not in want]:
            stop = named.pop(n)
            if stop is not None:
                stop()
        for n in want - set(named):
            try:
                named[n] = _register(manager, name_sentences(n), by_name(n))
            except Exception:  # noqa: BLE001
                _LOGGER.debug("Remember this: could not add the sentence for %s", n, exc_info=True)

    remember.on_change.append(sync)
    sync()


# ---- Set up and the tiles ----


async def async_setup(hass: HomeAssistant) -> None:
    remember = hass.data[REMEMBER] = Remember(hass)
    await remember.async_load()
    for command in (ws_subscribe, ws_save, ws_recall, ws_undo, ws_forget, ws_rename):
        websocket_api.async_register_command(hass, command)
    async_register_voice(hass)

    # The plan can change (a trial ends): the tiles learn it.
    manager = hass.data.get(PRO)
    if manager is not None and hasattr(manager, "async_listen"):
        manager.async_listen(lambda *_: remember._tell())


# Like the layout, these work for non-admin logins: wall tablets often use a plain user.


@websocket_api.websocket_command({vol.Required("type"): "hadash/remember/subscribe"})
@callback
def ws_subscribe(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    remember: Remember = hass.data[REMEMBER]

    @callback
    def forward(state: dict[str, Any]) -> None:
        connection.send_message(websocket_api.event_message(msg["id"], state))

    remember._listeners.append(forward)

    @callback
    def unsub() -> None:
        if forward in remember._listeners:
            remember._listeners.remove(forward)

    connection.subscriptions[msg["id"]] = unsub
    connection.send_result(msg["id"])
    forward(remember.state())


ID = vol.All(str, vol.Length(min=1, max=40))
NAME = vol.All(str, vol.Length(max=80))


@websocket_api.websocket_command(
    {vol.Required("type"): "hadash/remember/save", vol.Optional("area"): vol.Any(None, str), vol.Optional("name", default=""): NAME}
)
@callback
def ws_save(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """A tap on "Remember this": the room (or, with no area, the whole home) as it is now."""
    connection.send_result(msg["id"], hass.data[REMEMBER].save(msg.get("area") or None, msg["name"]))


@websocket_api.websocket_command({vol.Required("type"): "hadash/remember/recall", vol.Required("memory"): ID})
@websocket_api.async_response
async def ws_recall(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    ok = await hass.data[REMEMBER].recall(msg["memory"], connection.context(msg))
    connection.send_result(msg["id"], {"ok": ok})


@websocket_api.websocket_command({vol.Required("type"): "hadash/remember/undo"})
@websocket_api.async_response
async def ws_undo(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    connection.send_result(msg["id"], {"ok": await hass.data[REMEMBER].undo()})


@websocket_api.websocket_command({vol.Required("type"): "hadash/remember/forget", vol.Required("memory"): ID})
@callback
def ws_forget(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    connection.send_result(msg["id"], {"ok": hass.data[REMEMBER].forget(msg["memory"])})


@websocket_api.websocket_command({vol.Required("type"): "hadash/remember/rename", vol.Required("memory"): ID, vol.Required("name"): NAME})
@callback
def ws_rename(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    connection.send_result(msg["id"], hass.data[REMEMBER].rename(msg["memory"], msg["name"]))
