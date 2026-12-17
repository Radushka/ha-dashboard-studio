"""Calendar events and reminders by voice, for every assistant (free).

Home Assistant lets an AI assistant read calendars and to-do lists, but not add an event or set a reminder, so
"put the dentist on Thursday at 3" or "remind me at 6 to call Mom" said to a voice speaker failed. These two tools
fill that gap, with or without the Family board:

1. add_calendar_event: on the person's own calendar when one has their first name in it and can take events
   ("Leo's calendar"), else on the first calendar that can (a Local calendar, Google, CalDAV).
2. add_reminder: our reminders (reminders.py), at a time or when someone gets home. Every wall tablet shows it as
   the paper note and says it; the person's phone gets it when they are away.
"""

from __future__ import annotations

from datetime import datetime, timedelta
import re
import secrets
from typing import Any

import voluptuous as vol

from homeassistant.core import HomeAssistant
from homeassistant.helpers import llm
from homeassistant.util import dt as dt_util

from .const import DOMAIN

CREATE_EVENT = 1
PROMPT = (
    "To put something on a calendar, call add_calendar_event with the start as a local date and time "
    "(\"2026-12-17T17:00\", or a date alone for an all-day event); give person when it is for someone. "
    "To set a reminder (\"remind me at 6 to...\", \"remind me when I get home to...\", \"remind me when Angela gets "
    "home to...\"), call add_reminder. Work out dates from the current date and time. After it is done, say it in "
    "one short sentence."
)

# Calendars about the world, not the family's own plans: never chosen for a new event.
NOT_PLANS = re.compile(r"holiday|feiertag|ferie|festivo|birthday|anniversar|geburtstag|cumple|weather|sport|garbage|waste|trash|recycl|workday", re.I)


def _words(text: str) -> str:
    return " " + re.sub(r"[^a-z0-9]+", " ", text.lower()).strip() + " "


def _first(hass: HomeAssistant, person: str) -> str:
    state = hass.states.get(person)
    return str(state.attributes.get("friendly_name") or state.name).split(" ")[0] if state else ""


def person_named(hass: HomeAssistant, name: str | None) -> str | None:
    """The person.x for a first name ("leo"), or None."""
    if not name:
        return None
    want = _words(name).strip()
    for state in hass.states.async_all("person"):
        if _words(_first(hass, state.entity_id)).strip() == want or state.entity_id == f"person.{want.replace(' ', '_')}":
            return state.entity_id
    return None


def pick_calendar(hass: HomeAssistant, person: str | None) -> str | None:
    """The calendar a new event goes to: the person's own when it can take events, else the first that can."""
    writable = [
        s
        for s in hass.states.async_all("calendar")
        if int(s.attributes.get("supported_features") or 0) & CREATE_EVENT and not NOT_PLANS.search(f"{s.entity_id} {s.name}")
    ]
    if person:
        first = _words(_first(hass, person)).strip()
        own = [s for s in writable if first and f" {first} " in _words(f"{s.entity_id.split('.')[1]} {s.name}")]
        if own:
            return own[0].entity_id
    return writable[0].entity_id if writable else None


def _local(text: str) -> datetime | None:
    when = dt_util.parse_datetime(text)
    if when is None:
        return None
    return when if when.tzinfo else when.replace(tzinfo=dt_util.get_default_time_zone())


def _result(data: dict[str, Any], error: bool) -> Any:
    tool_result = getattr(llm, "ToolResult", None)
    return tool_result(data=data, error=error) if tool_result else data


class AddEventTool(llm.Tool):
    name = "add_calendar_event"
    description = (
        "Add an event to a calendar. summary: what it is. start: local ISO date-time (\"2026-12-17T17:00\") or a "
        "date (\"2026-12-17\") for all day. end (optional, same form; default one hour later, or the same day). "
        "person (optional): the first name it is for; it goes to their own calendar when they have one. "
        "calendar (optional): a calendar entity id to use."
    )
    integration = DOMAIN
    parameters = vol.Schema(
        {
            vol.Required("summary"): str,
            vol.Required("start"): str,
            vol.Optional("end"): str,
            vol.Optional("person"): str,
            vol.Optional("calendar"): str,
        }
    )

    def __init__(self) -> None:
        if hasattr(llm, "ToolAnnotations"):
            self.annotations = llm.ToolAnnotations(read_only=False, destructive=False, idempotent=False, open_world=False)

    async def async_call(self, hass: HomeAssistant, tool_input: llm.ToolInput, llm_context: llm.LLMContext) -> Any:
        args = tool_input.tool_args
        person = person_named(hass, args.get("person"))
        target = args.get("calendar") if str(args.get("calendar") or "").startswith("calendar.") else pick_calendar(hass, person)
        if not target or hass.states.get(target) is None:
            return _result({"error": "No calendar can take new events. A Local calendar in Home Assistant can."}, True)
        summary = str(args["summary"]).strip()
        # On a shared calendar, say whose it is: "Swim class (Leo)".
        first = _first(hass, person) if person else ""
        if first and f" {first.lower()} " not in _words(summary) and f" {first.lower()} " not in _words(f"{target.split('.')[1]} {hass.states.get(target).name}"):
            summary = f"{summary} ({first})"
        start_text, end_text = str(args["start"]), str(args.get("end") or "")
        data: dict[str, Any] = {"summary": summary}
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", start_text):
            start = dt_util.parse_date(start_text)
            end = dt_util.parse_date(end_text) if re.fullmatch(r"\d{4}-\d{2}-\d{2}", end_text) else None
            if start is None:
                return _result({"error": "The start date is not a date."}, True)
            data |= {"start_date": start.isoformat(), "end_date": (end if end and end > start else start + timedelta(days=1)).isoformat()}
        else:
            start = _local(start_text)
            if start is None:
                return _result({"error": "The start is not a date and time."}, True)
            end = _local(end_text) if end_text else None
            if end is None or end <= start:
                end = start + timedelta(hours=1)
            data |= {"start_date_time": start.isoformat(), "end_date_time": end.isoformat()}
        try:
            await hass.services.async_call("calendar", "create_event", {"entity_id": target, **data}, blocking=True)
        except Exception as err:  # noqa: BLE001 - the calendar's own reason goes back to the assistant
            return _result({"error": f"The calendar refused it: {err}"}, True)
        state = hass.states.get(target)
        return _result({"added": True, "calendar": state.name if state else target, **data}, False)


class AddReminderTool(llm.Tool):
    name = "add_reminder"
    description = (
        "Set a reminder. text: what to remember, short (\"call Mom\"). Either at: local ISO date-time "
        "(\"2026-12-10T18:00\"), or when_home: the first name of who must get home first (\"me\" for the speaker). "
        "for_person (optional): the first name it is for; their phone gets it when they are away."
    )
    integration = DOMAIN
    parameters = vol.Schema(
        {vol.Required("text"): str, vol.Optional("at"): str, vol.Optional("when_home"): str, vol.Optional("for_person"): str}
    )

    def __init__(self) -> None:
        if hasattr(llm, "ToolAnnotations"):
            self.annotations = llm.ToolAnnotations(read_only=False, destructive=False, idempotent=False, open_world=False)

    async def async_call(self, hass: HomeAssistant, tool_input: llm.ToolInput, llm_context: llm.LLMContext) -> Any:
        from .reminders import REMINDER_SCHEMA, REMINDERS
        from .satellite import speaker_wait

        store = hass.data.get(REMINDERS)
        if store is None:
            return _result({"error": "Reminders are not ready."}, True)
        args = tool_input.tool_args
        speaker = await speaker_wait(hass, getattr(llm_context, "device_id", None))
        whom = args.get("for_person")
        for_person = (speaker if whom in (None, "", "me") else person_named(hass, whom)) or ""
        text = str(args["text"]).strip()[:200]
        reminder: dict[str, Any] = {"id": f"v{secrets.token_hex(5)}", "text": text, "for": for_person, "tablet": "", "where": "", "everyone": True}
        if args.get("when_home"):
            who = speaker if args["when_home"] in ("me", "I") else person_named(hass, args["when_home"])
            if not who:
                return _result({"error": f"I do not know who {args['when_home']} is in Home Assistant."}, True)
            reminder |= {"kind": "arrive", "person": who}
        else:
            at = _local(str(args.get("at") or ""))
            if at is None:
                return _result({"error": "Say when: a time, or when someone gets home."}, True)
            if at <= dt_util.now() + timedelta(seconds=30):
                return _result({"error": "That time has passed. Ask for another time."}, True)
            reminder |= {"kind": "time", "at": dt_util.as_utc(at).isoformat()}
        try:
            ok = store.add(REMINDER_SCHEMA(reminder))
        except vol.Invalid as err:
            return _result({"error": str(err)}, True)
        if not ok:
            return _result({"error": "There are too many reminders. Cancel some first."}, True)
        return _result({"set": True, "text": text, **({"at": reminder["at"]} if "at" in reminder else {"when_home": _first(hass, reminder["person"])})}, False)


def calendar_tools() -> list[llm.Tool]:
    return [AddEventTool(), AddReminderTool()]
