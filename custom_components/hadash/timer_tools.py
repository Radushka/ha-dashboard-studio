"""Timers on every screen, for every assistant (free): "cancel the timer on the Kitchen TV" said to the kitchen tablet.

A wall timer lives on the screen that set it (renderer lib/timer.svelte.ts), and the voice speakers keep theirs in
Home Assistant's timer lists. So Nabu at one tablet, or at a speaker, did not know the pasta timer that counted down
on the Kitchen TV, and said it could not change it. The tool screen_timers asks each screen for its timers (the page
answers the voice command "timers"), and then the screen that has the timer does the change ("timer"). Every screen
also shows the speakers' timers, so those can be changed too.
"""

from __future__ import annotations

import asyncio
import json
import re
from typing import Any

import voluptuous as vol

from homeassistant.core import HomeAssistant
from homeassistant.helpers import llm

from .const import DOMAIN

ASK_WAIT = 2.5
ACTIONS = ["list", "cancel", "add", "subtract", "set", "pause", "resume"]
PROMPT = (
    "Timers can run on any screen of the home (each tablet and TV keeps its own) and on the voice speakers. To "
    "know or change one (how long is left, cancel, add a minute, take time off, set a new time, pause, resume), "
    "call screen_timers. Never say you cannot see or change a timer before you called it. Leave name and screen "
    "out when the person does not say them: with one timer in the home, that one is used. Answer in one short "
    "sentence."
)


def _plain(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(text).lower()).strip()


def _spoken(seconds: int) -> str:
    if seconds < 60:
        return f"{seconds} s"
    minutes, rest = divmod(seconds, 60)
    if minutes < 60:
        return f"{minutes} min {rest} s" if rest and minutes < 10 else f"{round(seconds / 60)} min"
    hours, minutes = divmod(round(seconds / 60), 60)
    return f"{hours} h {minutes} min" if minutes else f"{hours} h"


def _label(wall: Any) -> str:
    names = [n for n in getattr(wall, "names", []) if n]
    return names[0] if names else (getattr(wall, "screen", "") or "Home")


async def _ask(voice: Any, wall: Any, command: dict[str, Any]) -> str | None:
    """One screen's answer to a command (the page sends hadash/voice/answer), or None when it did not answer."""
    request = next(voice._ids)  # noqa: SLF001
    answer: asyncio.Future[str] = voice.hass.loop.create_future()
    voice.answers[request] = answer
    try:
        wall.send({**command, "request": request})
        async with asyncio.timeout(ASK_WAIT):
            return await answer
    except Exception:  # noqa: BLE001 - a page that is gone, or one that took too long
        return None
    finally:
        voice.answers.pop(request, None)


def _walls(voice: Any) -> list[Any]:
    """One wall per page: a page can listen for more than one screen name."""
    seen: set[int] = set()
    walls = []
    for wall in list(voice.walls.values()):
        key = wall.connection or id(wall)
        if key in seen:
            continue
        seen.add(key)
        walls.append(wall)
    return walls


async def gather_timers(hass: HomeAssistant) -> list[dict[str, Any]]:
    """Every running timer of the home: each screen's own, and the speakers' once (every screen shows those)."""
    from .voice import VOICE

    voice = hass.data.get(VOICE)
    if voice is None:
        return []
    walls = _walls(voice)
    answers = await asyncio.gather(*(_ask(voice, wall, {"action": "timers"}) for wall in walls))
    found: dict[str, dict[str, Any]] = {}
    for wall, answer in zip(walls, answers, strict=True):
        try:
            items = json.loads(answer) if answer else []
        except ValueError:
            continue  # an older page answers "I could not find that on this screen."
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict) or not item.get("id"):
                continue
            key = str(item["id"])
            speaker = item.get("speaker")
            if key in found:
                found[key]["walls"].append(wall)
                continue
            found[key] = {
                "id": key,
                "name": str(item.get("name") or ""),
                "left": int(item.get("left") or 0),
                "total": int(item.get("total") or 0),
                "paused": bool(item.get("paused")),
                "ringing": bool(item.get("ringing")),
                "screen": "" if speaker else _label(wall),
                "speaker": _speaker_room(hass, str(speaker)) if speaker else "",
                "walls": [wall],
            }
    return sorted(found.values(), key=lambda x: x["left"])


def _speaker_room(hass: HomeAssistant, entity_id: str) -> str:
    state = hass.states.get(entity_id)
    return str(state.name) if state else entity_id.split(".", 1)[-1].replace("_", " ")


def described(timer: dict[str, Any]) -> dict[str, Any]:
    """A timer as the assistant reads it."""
    out: dict[str, Any] = {"name": timer["name"] or "timer", "left": _spoken(timer["left"])}
    if timer["screen"]:
        out["screen"] = timer["screen"]
    if timer["speaker"]:
        out["speaker"] = timer["speaker"]
    if timer["paused"]:
        out["paused"] = True
    if timer["ringing"]:
        out["ringing"] = "time is up, it rings now"
    return out


def pick(timers: list[dict[str, Any]], name: str | None, screen: str | None, minutes_set: float | None = None) -> list[dict[str, Any]]:
    """The timers the person means: by name, by the screen or speaker it is on, or the one that rings."""
    found = timers
    if screen:
        where = _plain(screen)
        words = set(where.split()) - {"the", "on", "tv", "tablet", "screen", "speaker"}
        def on(timer: dict[str, Any]) -> bool:
            place = _plain(timer["screen"] or timer["speaker"])
            if where == place or where in place or place in where:
                return True
            return bool(words) and words <= set(place.split())
        found = [t for t in found if on(t)] or ([t for t in found if t["screen"] and "tv" in _plain(t["screen"]).split()] if "tv" in where.split() else [])
    if name and _plain(name) not in ("", "timer", "the timer", "my timer"):
        want = _plain(name)
        named = [t for t in found if _plain(t["name"]) == want] or [t for t in found if want and want in _plain(t["name"])]
        # "the kitchen timer" can also be the timer on the kitchen screen or speaker.
        found = named or [t for t in found if want in _plain(t["screen"] or t["speaker"])]
    if len(found) > 1 and minutes_set:
        sized = [t for t in found if abs(t["total"] / 60 - minutes_set) < 0.5]
        found = sized or found
    if len(found) > 1:
        ringing = [t for t in found if t["ringing"]]
        found = ringing if len(ringing) == 1 else found
    return found


async def screen_timers(
    hass: HomeAssistant, action: str, name: str | None, screen: str | None, minutes: float | None, sized: float | None = None
) -> dict[str, Any]:
    timers = await gather_timers(hass)
    if action == "list":
        if not timers:
            return {"result": "No timer is running anywhere in the home."}
        chosen = pick(timers, name, screen) if (name or screen) else timers
        return {"timers": [described(t) for t in chosen or timers]}
    if not timers:
        return {"error": "No timer is running anywhere in the home."}
    chosen = pick(timers, name, screen, sized)
    if not chosen:
        return {"error": "No timer like that is running.", "timers": [described(t) for t in timers]}
    if len(chosen) > 1:
        return {"error": "Which timer? Ask the person.", "timers": [described(t) for t in chosen]}
    if action in ("add", "subtract") and not minutes:
        return {"error": "Say how much time."}
    timer = chosen[0]
    from .voice import VOICE

    voice = hass.data.get(VOICE)
    command = {"action": "timer", "do": action, "id": timer["id"], "minutes": minutes or 0}
    for wall in timer["walls"]:
        said = await _ask(voice, wall, command) if voice else None
        if said:
            return {"result": said, "timer": described(timer)}
    return {"error": "The screen with that timer did not answer.", "timer": described(timer)}


class ScreenTimersTool(llm.Tool):
    """For everyone (timers are free), from any tablet, TV or voice speaker."""

    name = "screen_timers"
    description = (
        "Timers on every screen of the home and on the voice speakers. action: list (what runs and how long is "
        "left), cancel (also stops one that rings), add (minutes more), subtract (minutes off), set (minutes: "
        "the new time left), pause, resume. name: the timer's name (pasta, oven); screen: the screen or speaker "
        "it is on (Kitchen TV). total_minutes: what the timer was set for, when the person says \"the 10 minute "
        "timer\". With several timers and no way to tell, the answer lists them: ask which one."
    )
    integration = DOMAIN
    parameters = vol.Schema(
        {
            vol.Required("action"): vol.In(ACTIONS),
            vol.Optional("name"): str,
            vol.Optional("screen"): str,
            vol.Optional("minutes"): vol.All(vol.Coerce(float), vol.Range(min=0, max=24 * 60)),
            vol.Optional("total_minutes"): vol.All(vol.Coerce(float), vol.Range(min=0, max=24 * 60)),
        }
    )

    def __init__(self) -> None:
        if hasattr(llm, "ToolAnnotations"):
            self.annotations = llm.ToolAnnotations(read_only=False, destructive=False, idempotent=False, open_world=False)

    async def async_call(self, hass: HomeAssistant, tool_input: llm.ToolInput, llm_context: llm.LLMContext) -> Any:
        args = tool_input.tool_args
        data = await screen_timers(hass, args["action"], args.get("name"), args.get("screen"), args.get("minutes"), args.get("total_minutes"))
        tool_result = getattr(llm, "ToolResult", None)
        return tool_result(data=data, error="error" in data) if tool_result else data
