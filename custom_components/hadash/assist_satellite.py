"""The Assist satellite entity of each wall tablet (satellite.py has the tablets and the websocket side)."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncIterable, Callable
from typing import Any

import voluptuous as vol
from homeassistant.components.assist_pipeline import (
    PipelineEvent,
    PipelineEventType,
    PipelineStage,
    async_get_pipelines,
)
from homeassistant.components.assist_satellite import (
    AssistSatelliteAnnouncement,
    AssistSatelliteConfiguration,
    AssistSatelliteEntity,
    AssistSatelliteEntityFeature,
)
from homeassistant.components.assist_satellite.entity import AssistSatelliteState
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import config_validation as cv, entity_registry as er
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback, async_get_current_platform

from .const import DOMAIN, PRO, SATELLITES
from .satellite import SIGNAL_NEW, VOICE_WAIT_S, Satellites, Tablet, signal_seen

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback) -> None:
    satellites: Satellites = hass.data[SATELLITES]

    @callback
    def add(tablet: Tablet) -> None:
        async_add_entities([WallSatellite(satellites, tablet)])

    for tablet in list(satellites.tablets.values()):
        add(tablet)
    entry.async_on_unload(async_dispatcher_connect(hass, SIGNAL_NEW, add))

    # hadash.announce: Home Assistant's announce, with a volume for this one message. The tablet plays it at that
    # volume and goes back to its own volume after, so no automation has to put it back (Martin, 9 Dec 2026).
    async_get_current_platform().async_register_entity_service(
        "announce",
        {
            vol.Optional("message", default=""): cv.string,
            vol.Optional("media_id"): cv.string,
            vol.Optional("preannounce", default=True): cv.boolean,
            vol.Optional("volume"): vol.All(vol.Coerce(int), vol.Range(min=0, max=100)),
        },
        "async_announce_at",
    )


def device_info(tablet: Tablet) -> DeviceInfo:
    return DeviceInfo(identifiers={(DOMAIN, tablet.id)})


class WallSatellite(AssistSatelliteEntity):
    """A wall tablet: Home Assistant hears it, and it plays what Home Assistant says."""

    _attr_has_entity_name = True
    _attr_name = None

    def __init__(self, satellites: Satellites, tablet: Tablet) -> None:
        self._satellites = satellites
        self._tablet = tablet
        self._attr_unique_id = f"{tablet.id}-assist_satellite"
        self._attr_device_info = device_info(tablet)
        # The run that listens now: where its events go, and the number its sound comes with.
        self._send: Callable[[dict[str, Any]], None] | None = None
        self._pipeline: str | None = None
        self._handler = 0
        # The volume for the next announcement only (hadash.announce), 0 to 100.
        self._volume_once: int | None = None
        # Voice ID (voice_id.py): the sound of this question, and the events held back while its voice is worked out.
        self._heard: bytearray | None = None
        self._held: list[dict[str, Any]] | None = None

    @property
    def available(self) -> bool:
        return self._tablet.connected and self._satellites.pro

    @property
    def supported_features(self) -> AssistSatelliteEntityFeature:
        # Any tablet can speak. Only a tablet with a microphone that works (our wall app, or https) can listen.
        features = AssistSatelliteEntityFeature.ANNOUNCE
        if self._tablet.listen:
            features |= AssistSatelliteEntityFeature.START_CONVERSATION
        return features

    def _select(self, key: str) -> str | None:
        return er.async_get(self.hass).async_get_entity_id(Platform.SELECT, DOMAIN, f"{self._tablet.id}-{key}")

    @property
    def pipeline_entity_id(self) -> str | None:
        return self._select("pipeline")

    @property
    def vad_sensitivity_entity_id(self) -> str | None:
        return self._select("vad_sensitivity")

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self._tablet.satellite = self
        self.async_on_remove(async_dispatcher_connect(self.hass, signal_seen(self._tablet.id), self.async_write_ha_state))
        self.async_on_remove(self.hass.data[PRO].async_listen(lambda *_: self.async_write_ha_state()))

    async def async_will_remove_from_hass(self) -> None:
        if self._tablet.satellite is self:
            self._tablet.satellite = None
        await super().async_will_remove_from_hass()

    @callback
    def async_get_configuration(self) -> AssistSatelliteConfiguration:
        # The wake word is chosen for each screen in the studio, not here.
        raise NotImplementedError

    async def async_set_configuration(self, config: AssistSatelliteConfiguration) -> None:
        raise NotImplementedError

    # Listening

    async def run(
        self,
        stream: AsyncIterable[bytes],
        send: Callable[[dict[str, Any]], None],
        handler: int,
        phrase: str | None,
        level: float | None,
        answer: bool,
        pipeline: str | None = None,
        heard: bytearray | None = None,
    ) -> None:
        """One question from the tablet: its sound goes through Home Assistant's pipeline, the events go back.
        heard: the sound as it comes, for Voice ID; None when the voice is not to be known."""
        if phrase and not await self._satellites.claim(self._tablet, phrase, level):
            # Another tablet heard the word more clearly, so it is closer: this one stops quietly.
            send({"type": "error", "data": {"code": "duplicate_wake_up_detected", "message": "Another tablet answers"}})
            return
        self._send, self._handler = send, handler
        self._heard, self._held = heard, None
        # Another language's assistant, when its own wake word was heard; it must still exist.
        self._pipeline = pipeline if pipeline and any(p.id == pipeline for p in async_get_pipelines(self.hass)) else None
        try:
            await self.async_accept_pipeline_from_satellite(
                stream,
                start_stage=PipelineStage.STT,
                # Only the words: the tablet tries its own wall commands first, then asks Assist with its device.
                # A conversation Home Assistant started is answered by Home Assistant.
                end_stage=PipelineStage.TTS if answer else PipelineStage.STT,
                wake_word_phrase=phrase,
            )
        finally:
            if self._send is send:
                self._send = None
                self._pipeline = None
                self._heard = None

    def _resolve_pipeline(self) -> str | None:
        """The assistant of this question: another language's one, or the tablet's own setting."""
        return self._pipeline or super()._resolve_pipeline()

    @callback
    def on_pipeline_event(self, event: PipelineEvent) -> None:
        send = self._send
        if send is None:
            return
        data = dict(event.data or {})
        if event.type is PipelineEventType.RUN_START:
            data["runner_data"] = {"stt_binary_handler_id": self._handler}
            # A question from an automation: the tablet shows the words it heard and leaves the rest to it.
            data["question"] = self._ask_question_future is not None
        message = {"type": str(event.type), "data": data, "timestamp": event.timestamp}
        if self._held is not None:
            # The voice is still worked out: everything after the words waits, in order.
            self._held.append(message)
            return
        if event.type is PipelineEventType.STT_END and self._heard and (data.get("stt_output") or {}).get("text"):
            self._know_voice(send, message, bytes(self._heard))
            return
        send(message)

    @callback
    def _know_voice(self, send: Callable[[dict[str, Any]], None], words: dict[str, Any], sound: bytes) -> None:
        """Who said the words, before the tablet gets them: so "remind me" and "find my phone" are for that person."""
        from .voice_id import VOICE_ID  # noqa: PLC0415

        store = self.hass.data.get(VOICE_ID)
        if store is None:
            send(words)
            return
        self._heard = None
        self._held = held = [words]
        tablet = self._tablet
        pending: asyncio.Future[None] = self.hass.loop.create_future()
        tablet.voice_pending = pending

        async def work() -> None:
            who = None
            try:
                who = await asyncio.wait_for(store.identify(sound), VOICE_WAIT_S)
            except TimeoutError:
                _LOGGER.debug("Voice ID took too long on %s", self.entity_id)
            except Exception:  # noqa: BLE001 - the question goes on without it
                _LOGGER.exception("Voice ID failed on %s", self.entity_id)
            if who is not None:
                tablet.voice, tablet.voice_at = who["person"], time.monotonic()
                held[0]["data"]["voice_id"] = who
            else:
                # Not known in time (or no model): nobody by voice, so the tablet's own guess counts.
                tablet.voice, tablet.voice_at = "", 0.0
            if not pending.done():
                pending.set_result(None)
            if self._held is held:
                self._held = None
            for message in held:
                send(message)

        self.hass.async_create_task(work(), f"{DOMAIN}_voice_id")

    @callback
    def connection_lost(self) -> None:
        self._send = None
        self._set_state(AssistSatelliteState.IDLE)

    @callback
    def tablet_state(self, state: str) -> None:
        """The tablet works out an answer or speaks it. Done: back to idle, as after a spoken answer."""
        if state == "processing":
            self._set_state(AssistSatelliteState.PROCESSING)
        elif state == "responding":
            self._set_state(AssistSatelliteState.RESPONDING)
        else:
            self.tts_response_finished()

    # Speaking

    def _play(self, announcement: AssistSatelliteAnnouncement, listen: bool) -> dict[str, Any]:
        play = {
            "action": "announce",
            "url": announcement.media_id,
            "pre": announcement.preannounce_media_id or "",
            "message": announcement.message,
            "listen": listen,
            "question": listen and self._ask_question_future is not None,
        }
        volume, self._volume_once = self._volume_once, None
        if volume is not None:
            play["volume"] = volume
        return play

    async def async_announce_at(self, message: str = "", media_id: str | None = None, preannounce: bool = True, volume: int | None = None) -> None:
        """hadash.announce: says the message (or plays media_id) on this tablet, at this volume for this message only."""
        self._volume_once = volume
        try:
            await self.async_internal_announce(message, media_id, preannounce)
        finally:
            self._volume_once = None

    async def async_announce(self, announcement: AssistSatelliteAnnouncement) -> None:
        await self._satellites.play(self._tablet, self._play(announcement, False))

    async def async_start_conversation(self, start_announcement: AssistSatelliteAnnouncement) -> None:
        # The tablet plays the first sentence, then listens; its words come back through run().
        await self._satellites.play(self._tablet, self._play(start_announcement, True))
