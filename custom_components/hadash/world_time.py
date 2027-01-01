"""The time in another place, for every assistant (free): "what is the time in Moldova?".

Home Assistant tells the assistant only the time on the home's own clock, without saying which time zone that is, so
the assistant answered with the local time or had to guess the difference. The assistant knows which time zone a
place has, in any language; this tool gives the exact time and date there, with summer time already in it.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

import voluptuous as vol

from homeassistant.core import HomeAssistant
from homeassistant.helpers import llm
from homeassistant.util import dt as dt_util

from .const import DOMAIN

MAX_ZONES = 6


def prompt(hass: HomeAssistant) -> str:
    return (
        f"The home's clock runs on the time zone {hass.config.time_zone}: every time you are given is in that zone. For "
        "the time or date in any other place (a city, a country, a person who lives there), always call "
        "time_in_place with the IANA time zone of that place, and answer with the time there, never with the home's "
        "time. Say the day too when it is another day there. For a country with several time zones, use the capital's "
        "and name the city."
    )


def _apart(there: datetime, here: datetime) -> str:
    """How far the clocks are apart: "7 h ahead of home"."""
    minutes = round(((there.utcoffset() or timedelta()) - (here.utcoffset() or timedelta())).total_seconds() / 60)
    if not minutes:
        return "the same time as home"
    hours, rest = divmod(abs(minutes), 60)
    span = " ".join(p for p in (f"{hours} h" if hours else "", f"{rest} min" if rest else "") if p)
    return f"{span} {'ahead of' if minutes > 0 else 'behind'} home"


async def time_in(zones: list[str]) -> dict[str, Any]:
    here = dt_util.now()
    places, unknown = [], []
    for name in zones[:MAX_ZONES]:
        try:
            zone = await dt_util.async_get_time_zone(name.strip())
        except (ValueError, OSError):  # "../x", a folder's name
            zone = None
        if zone is None:
            unknown.append(name)
            continue
        there = here.astimezone(zone)
        days = (there.date() - here.date()).days
        places.append(
            {
                "time_zone": name.strip(),
                "time": there.strftime("%H:%M"),
                "date": there.strftime("%A %Y-%m-%d"),
                "day": "the same day as home" if not days else "a later day than at home" if days > 0 else "an earlier day than at home",
                "difference": _apart(there, here),
            }
        )
    out: dict[str, Any] = {"places": places, "home": {"time": here.strftime("%H:%M"), "date": here.strftime("%A %Y-%m-%d")}}
    if unknown:
        out["unknown"] = f"Not an IANA time zone: {', '.join(unknown)}. Try again with one like Europe/Chisinau."
    return out


class TimeInPlaceTool(llm.Tool):
    name = "time_in_place"
    description = (
        "The time and date now in another city or country. time_zones: the IANA time zone of each place, such as "
        '["Europe/Chisinau"] for Moldova or ["Asia/Tokyo"] for Japan.'
    )
    integration = DOMAIN
    parameters = vol.Schema({vol.Required("time_zones"): vol.All([str], vol.Length(min=1))})

    def __init__(self) -> None:
        if hasattr(llm, "ToolAnnotations"):
            self.annotations = llm.ToolAnnotations(read_only=True, destructive=False, idempotent=True, open_world=False)

    async def async_call(self, hass: HomeAssistant, tool_input: llm.ToolInput, llm_context: llm.LLMContext) -> Any:
        from .calendar_tools import _result

        data = await time_in(tool_input.tool_args["time_zones"])
        return _result(data, not data["places"])
