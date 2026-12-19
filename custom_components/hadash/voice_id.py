"""Voice ID: the wall knows who is talking, from the voice alone, inside the home.

Each person teaches their voice once: they say four short sentences to a wall tablet ("Okay Nabu, learn my
voice"). From then on, every time someone talks to a tablet, Home Assistant turns the words' sound into a
voiceprint (512 numbers, voiceprint_net.py) and compares it with the voices it knows. Nothing goes to the cloud,
and no sound is kept: only the voiceprints, in Home Assistant's own storage.

What it is for: personal answers. "What's on my calendar?", "remind me", "find my phone", the person's name in
the answer, and the wall's light in their color. What it is never for: rights. A voice can be copied or played
from a recording, so it never unlocks a door and never makes someone an administrator (speaker_of(rights=True)
leaves it out). Changes still wait for a phone approval, as before.

It gets better by itself: when it is very sure, the new voiceprint joins the person's own (the tablet's room, a
cold, the morning voice), up to LEARNED of them. A person who is away (their phone says so) is less likely, not
ruled out, because phones are sometimes wrong.

The model (CAM++ by 3D-Speaker, Apache 2.0, trained on VoxCeleb, CC BY 4.0) is fetched once from the sherpa-onnx
project, the first time someone teaches a voice: from our copy on lukaps.com, else from GitHub, and checked
against its fingerprint either way.

Stored: {"people": {"person.angela": {"taught": [base64 float16 x 512, ...], "learned": [...], "at": iso,
"heard": int}}}.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import logging
import time
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

import voluptuous as vol
from homeassistant.components import websocket_api
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import STORAGE_VERSION

if TYPE_CHECKING:
    import numpy as np

_LOGGER = logging.getLogger(__name__)

VOICE_ID = "hadash_voice_id"
STORAGE_KEY = "hadash.voice_id"

MODEL = "3dspeaker_speech_campplus_sv_en_voxceleb_16k.onnx"
# Our own copy on lukaps.com first, so the feature never depends on another project's release page; the original
# at sherpa-onnx on GitHub second. Both must match the same fingerprint.
SOURCES = (
    f"https://lukaps.com/software/models/voice/{MODEL}",
    f"https://github.com/k2-fsa/sherpa-onnx/releases/download/speaker-recongition-models/{MODEL}",
)
SHA256 = "98daf9bcf1c8abf3db374fec4c27a5eda7c58705bb3f180d057b085a72a88bb5"
SIZE = 29596979

RATE = 16000
# Sound that is too short says too little about a voice: below this much speech, no guess.
MIN_SPEECH_S = 0.8
# Teaching: each sentence needs this much speech, and the person needs this many good sentences.
TEACH_SPEECH_S = 1.2
TEACH_COUNT = 3
MAX_TAUGHT = 8
# Known: the best match at least SURE alike (cosine), and MARGIN ahead of the next person.
SURE = 0.40
MARGIN = 0.10
# Learns by itself only when very sure; and only a voiceprint that adds something (not almost the same).
LEARN_AT = 0.55
LEARN_MARGIN = 0.20
LEARN_SAME = 0.92
LEARNED = 24
# Phones are sometimes wrong about who is away, so away only lowers the score.
AWAY = 0.08
# At most this much sound is kept for one question (16 kHz, 16 bit): 15 seconds.
MAX_BYTES = 15 * RATE * 2
PEOPLE = 12

_PERSON = vol.All(str, vol.Match(r"^person\.[a-z0-9_]+$"))


def _pack(vec: np.ndarray) -> str:
    import numpy as np  # noqa: PLC0415

    return base64.b64encode(np.asarray(vec, np.float16).tobytes()).decode()


def _unpack(text: str) -> np.ndarray | None:
    import numpy as np  # noqa: PLC0415

    try:
        vec = np.frombuffer(base64.b64decode(text), np.float16).astype(np.float32)
    except (ValueError, TypeError):
        return None
    if vec.shape != (512,):
        return None
    n = float(np.linalg.norm(vec))
    return vec / n if n > 0 else None


def _unit(vec: np.ndarray) -> np.ndarray:
    import numpy as np  # noqa: PLC0415

    n = float(np.linalg.norm(vec))
    return vec / n if n > 0 else vec


def score_of(vec: np.ndarray, taught: list[np.ndarray], learned: list[np.ndarray]) -> float:
    """How alike a voiceprint is to a person: their taught voice as a whole, or the closest of all their
    voiceprints together with the next closest (one odd voiceprint alone does not decide)."""
    import numpy as np  # noqa: PLC0415

    if not taught:
        return -1.0
    center = float(vec @ _unit(np.mean(taught, axis=0)))
    every = sorted((float(vec @ p) for p in [*taught, *learned]), reverse=True)
    near = sum(every[:2]) / len(every[:2])
    return max(center, near)


def decide(scores: dict[str, float], away: set[str]) -> tuple[str, float, float]:
    """(person, score, lead over the next one): person is "" when nobody is clear enough."""
    ranked = sorted(((s - (AWAY if p in away else 0.0), p) for p, s in scores.items()), reverse=True)
    if not ranked:
        return "", 0.0, 0.0
    best, person = ranked[0]
    lead = best - ranked[1][0] if len(ranked) > 1 else best
    if best < SURE or lead < MARGIN:
        return "", best, lead
    return person, best, lead


class VoiceModel:
    """The one copy of the voice model in Home Assistant, fetched the first time it is needed."""

    def __init__(self, hass: HomeAssistant, folder: Path) -> None:
        self._hass = hass
        self.path = folder / MODEL
        self._lock = asyncio.Lock()
        self._graph: Any = None
        self.failed = ""

    def _good(self) -> bool:
        if not self.path.is_file() or self.path.stat().st_size != SIZE:
            return False
        return hashlib.sha256(self.path.read_bytes()).hexdigest() == SHA256

    def _keep(self, data: bytes) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        part = self.path.with_suffix(".part")
        part.write_bytes(data)
        part.replace(self.path)

    def _load(self) -> Any:
        from .voiceprint_net import Graph  # noqa: PLC0415

        return Graph(self.path.read_bytes())

    async def _fetch(self) -> bytes | None:
        """The model from the first source that gives the right bytes; None when none does."""
        problems = []
        for source in SOURCES:
            try:
                async with async_get_clientsession(self._hass).get(source, timeout=180) as r:
                    r.raise_for_status()
                    data = await r.read()
            except Exception as err:  # noqa: BLE001 - any failure: the next source, then the next teaching
                problems.append(f"{source.split('/')[2]}: {err or type(err).__name__}")
                continue
            if len(data) == SIZE and hashlib.sha256(data).hexdigest() == SHA256:
                self.failed = ""
                return data
            problems.append(f"{source.split('/')[2]}: fingerprint")
        self.failed = "; ".join(problems)
        _LOGGER.warning("Could not fetch the voice model: %s", self.failed)
        return None

    @property
    def ready(self) -> bool:
        return self._graph is not None

    async def graph(self, fetch: bool) -> Any:
        """The model, ready to run; fetched first when fetch is True and it is not here yet. None: not here."""
        if self._graph is not None:
            return self._graph
        async with self._lock:
            if self._graph is not None:
                return self._graph
            if not await self._hass.async_add_executor_job(self._good):
                if not fetch:
                    return None
                data = await self._fetch()
                if data is None:
                    return None
                await self._hass.async_add_executor_job(self._keep, data)
                _LOGGER.info("Voice model kept in %s", self.path)
            try:
                self._graph = await self._hass.async_add_executor_job(self._load)
            except Exception as err:  # noqa: BLE001 - a broken file: fetch it again next time
                self.failed = str(err)
                _LOGGER.warning("The voice model could not be read: %s", err)
                await self._hass.async_add_executor_job(self.path.unlink, True)
                return None
            self.failed = ""
            return self._graph


def _print(graph: Any, pcm: bytes) -> tuple[np.ndarray | None, float]:
    """The voiceprint of 16 kHz 16-bit sound, and how many seconds of it had a voice. Runs in the executor."""
    import numpy as np  # noqa: PLC0415

    from .voiceprint_net import SECONDS_PER_FRAME, features, voiceprint  # noqa: PLC0415

    samples = np.frombuffer(pcm[: len(pcm) // 2 * 2], np.int16).astype(np.float32) / 32768.0
    feats = features(samples)
    speech = len(feats) * SECONDS_PER_FRAME
    if speech < MIN_SPEECH_S:
        return None, speech
    return voiceprint(graph, feats), speech


class VoiceId:
    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self.store: Store[dict[str, Any]] = Store(hass, STORAGE_VERSION, STORAGE_KEY)
        self.model = VoiceModel(hass, Path(hass.config.path("hadash", "voice")))
        # person -> {"taught": [vec], "learned": [vec], "at": iso, "heard": int}
        self.people: dict[str, dict[str, Any]] = {}
        # Teaching in progress: (connection, person) -> voiceprints of the good sentences so far.
        self._teaching: dict[tuple[int, str], list[np.ndarray]] = {}
        self._odd: dict[tuple[int, str], int] = {}
        self._listeners: list[Callable[[], None]] = []

    async def async_load(self) -> None:
        data = await self.store.async_load() or {}
        for person, row in (data.get("people") or {}).items():
            taught = [v for v in (_unpack(t) for t in row.get("taught") or []) if v is not None]
            if not taught:
                continue
            learned = [v for v in (_unpack(t) for t in row.get("learned") or []) if v is not None]
            self.people[person] = {"taught": taught, "learned": learned, "at": row.get("at", ""), "heard": int(row.get("heard", 0))}
        if self.people:
            # Read the model now, off the event loop, so the first question after a restart is not slower.
            self.hass.async_create_background_task(self.model.graph(False), "hadash_voice_id_model")

    def _data(self) -> dict[str, Any]:
        return {"people": {p: {"taught": [_pack(v) for v in r["taught"]], "learned": [_pack(v) for v in r["learned"]],
                               "at": r["at"], "heard": r["heard"]} for p, r in self.people.items()}}

    def _changed(self, now: bool = True) -> None:
        if now:
            self.store.async_delay_save(self._data, 1)
        else:
            self.store.async_delay_save(self._data, 120)
        for listener in list(self._listeners):
            listener()

    @callback
    def async_listen(self, listener: Callable[[], None]) -> Callable[[], None]:
        self._listeners.append(listener)
        return lambda: self._listeners.remove(listener) if listener in self._listeners else None

    def status(self) -> dict[str, Any]:
        people = []
        for person, row in self.people.items():
            state = self.hass.states.get(person)
            people.append({"person": person, "name": state.name if state else person, "at": row["at"],
                           "learned": len(row["learned"]), "heard": row["heard"]})
        return {"people": people, "teach": TEACH_COUNT, "ready": self.model.ready, "failed": self.model.failed}

    @property
    def on(self) -> bool:
        return bool(self.people)

    # Teaching

    async def hear_sentence(self, connection: int, person: str, pcm: bytes) -> dict[str, Any]:
        """One sentence of teaching: whether it was good, and how many good ones the person has now."""
        graph = await self.model.graph(True)
        if graph is None:
            return {"ok": False, "why": "model"}
        vec, speech = await self.hass.async_add_executor_job(_print, graph, pcm)
        key = (connection, person)
        if vec is None or speech < TEACH_SPEECH_S:
            return {"ok": False, "why": "short", "good": len(self._teaching.get(key, []))}
        got = self._teaching.setdefault(key, [])
        # A sentence by someone else (a child who joined in, the TV) is far from the others, so it is left out.
        # Twice in a row: the first sentence was the odd one, so teaching starts again from this voice.
        if got:
            import numpy as np  # noqa: PLC0415

            if float(vec @ _unit(np.mean(got, axis=0))) < SURE:
                odd = self._odd.get(key, 0) + 1
                if odd < 2 or len(got) > 1:
                    self._odd[key] = odd
                    return {"ok": False, "why": "different", "good": len(got)}
                got.clear()
        self._odd.pop(key, None)
        got.append(vec)
        return {"ok": True, "good": len(got), "enough": len(got) >= TEACH_COUNT}

    def save(self, connection: int, person: str) -> bool:
        got = self._teaching.pop((connection, person), [])
        self._odd.pop((connection, person), None)
        if len(got) < TEACH_COUNT:
            return False
        if person not in self.people and len(self.people) >= PEOPLE:
            return False
        # Teaching again replaces the taught voice, and starts learning again from it.
        self.people[person] = {"taught": got[-MAX_TAUGHT:], "learned": [], "at": dt_util.utcnow().isoformat(), "heard": 0}
        self._changed()
        return True

    def drop_teaching(self, connection: int) -> None:
        for key in [k for k in self._teaching if k[0] == connection]:
            self._teaching.pop(key, None)
            self._odd.pop(key, None)

    def forget(self, person: str) -> bool:
        if self.people.pop(person, None) is None:
            return False
        self._changed()
        return True

    # Knowing

    def _away(self) -> set[str]:
        out = set()
        for person in self.people:
            state = self.hass.states.get(person)
            if state is not None and state.state not in ("home", "unknown", "unavailable") and state.attributes.get("device_trackers"):
                out.add(person)
        return out

    async def identify(self, pcm: bytes) -> dict[str, Any] | None:
        """Who said this: {"person", "name", "score"}; person "" when nobody is clear. None: no voice ID here."""
        if not self.people:
            return None
        graph = await self.model.graph(False)
        if graph is None:
            return None
        started = time.monotonic()
        vec, speech = await self.hass.async_add_executor_job(_print, graph, pcm)
        if vec is None:
            return {"person": "", "name": "", "score": 0.0, "why": "short"}
        scores = {p: score_of(vec, r["taught"], r["learned"]) for p, r in self.people.items()}
        person, score, lead = decide(scores, self._away())
        _LOGGER.debug("Voice ID: %s (%.2f, lead %.2f, %.1f s of speech, %.0f ms)", person or "nobody", score, lead,
                      speech, (time.monotonic() - started) * 1000)
        if not person:
            return {"person": "", "name": "", "score": round(score, 3)}
        row = self.people[person]
        row["heard"] += 1
        if score >= LEARN_AT and lead >= LEARN_MARGIN and all(float(vec @ p) < LEARN_SAME for p in [*row["taught"], *row["learned"]]):
            row["learned"] = [*row["learned"], vec][-LEARNED:]
        self._changed(now=False)
        state = self.hass.states.get(person)
        name = str(state.attributes.get("friendly_name") or state.name) if state else ""
        return {"person": person, "name": name.split(" ")[0] if name else "", "score": round(score, 3)}


# Websocket


def may_change(hass: HomeAssistant, connection: websocket_api.ActiveConnection, person: str) -> bool:
    """Teach or forget a voice: an administrator may for anyone; anyone else only for their own person (the
    person linked to their Home Assistant user), so nobody can take over another person's voice."""
    user = connection.user
    if user is None:
        return False
    if user.is_admin:
        return True
    state = hass.states.get(person)
    return state is not None and state.attributes.get("user_id") == user.id


def _refuse(connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    connection.send_error(msg["id"], "unauthorized", "Only this person, or an administrator, can change this voice")


@websocket_api.websocket_command({vol.Required("type"): "hadash/voice_id/status"})
@callback
def ws_status(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    connection.send_result(msg["id"], hass.data[VOICE_ID].status())


@websocket_api.websocket_command({vol.Required("type"): "hadash/voice_id/subscribe"})
@callback
def ws_subscribe(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """The known voices now, and again each time one is taught or forgotten (the studio's list)."""
    store: VoiceId = hass.data[VOICE_ID]

    @callback
    def send() -> None:
        connection.send_message(websocket_api.event_message(msg["id"], store.status()))

    connection.subscriptions[msg["id"]] = store.async_listen(send)
    connection.send_result(msg["id"])
    send()


@websocket_api.websocket_command({vol.Required("type"): "hadash/voice_id/sentence", vol.Required("person"): _PERSON})
@websocket_api.async_response
async def ws_sentence(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """One sentence of teaching: the result and a first event give the binary handler ({"handler": n}); the sound
    comes as binary messages, and an empty one ends it. Then one event: {"ok", "good", "enough"} or {"ok": false,
    "why": "short" | "different" | "model"}."""
    store: VoiceId = hass.data[VOICE_ID]
    if hass.states.get(msg["person"]) is None:
        connection.send_error(msg["id"], "not_found", "No such person")
        return
    if not may_change(hass, connection, msg["person"]):
        _refuse(connection, msg)
        return
    sound = bytearray()
    ended = asyncio.Event()

    @callback
    def on_audio(_hass: HomeAssistant, _connection: websocket_api.ActiveConnection, data: bytes) -> None:
        if not data:
            ended.set()
        elif len(sound) < MAX_BYTES:
            sound.extend(data)

    handler, unregister = connection.async_register_binary_handler(on_audio)
    stopped = False

    @callback
    def stop() -> None:
        # Once only: the handler's number can go to another sound after it is free.
        nonlocal stopped
        if not stopped:
            stopped = True
            unregister()
        ended.set()

    connection.subscriptions[msg["id"]] = stop
    connection.send_result(msg["id"], {"handler": handler})
    # The same number as the first event too: a page's subscription sees only events.
    connection.send_message(websocket_api.event_message(msg["id"], {"handler": handler}))
    try:
        await asyncio.wait_for(ended.wait(), 20)
    except TimeoutError:
        pass
    finally:
        connection.subscriptions.pop(msg["id"], None)
        stop()
    if not sound:
        return
    result = await store.hear_sentence(id(connection), msg["person"], bytes(sound))
    connection.send_message(websocket_api.event_message(msg["id"], result))


@websocket_api.websocket_command({vol.Required("type"): "hadash/voice_id/save", vol.Required("person"): _PERSON})
@callback
def ws_save(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    if not may_change(hass, connection, msg["person"]):
        return _refuse(connection, msg)
    connection.send_result(msg["id"], {"saved": hass.data[VOICE_ID].save(id(connection), msg["person"])})


@websocket_api.websocket_command({vol.Required("type"): "hadash/voice_id/cancel"})
@callback
def ws_cancel(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    hass.data[VOICE_ID].drop_teaching(id(connection))
    connection.send_result(msg["id"])


@websocket_api.websocket_command({vol.Required("type"): "hadash/voice_id/forget", vol.Required("person"): _PERSON})
@callback
def ws_forget(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """Forget a voice: the person themselves, or an administrator."""
    if not may_change(hass, connection, msg["person"]):
        return _refuse(connection, msg)
    connection.send_result(msg["id"], {"forgot": hass.data[VOICE_ID].forget(msg["person"])})


async def async_setup(hass: HomeAssistant) -> None:
    store = VoiceId(hass)
    await store.async_load()
    hass.data[VOICE_ID] = store
    for command in (ws_status, ws_subscribe, ws_sentence, ws_save, ws_cancel, ws_forget):
        websocket_api.async_register_command(hass, command)
