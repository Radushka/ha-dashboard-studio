"""Studio Sense, slow problems: what gets a little worse each day, long before it is out of its normal range.

Three things only, because nothing else that drifts is surely a problem: a fridge or a freezer that gets warmer, a room
that gets damp, and a fridge or a freezer that needs more and more power. Not a pump: a heat pump, a sump and a pool follow
the weather. Each one compares whole days from Home
Assistant's own hourly statistics, so one warm shopping bag or one long shower never counts.
"""

from __future__ import annotations

from datetime import datetime, timedelta
import logging
import re
import statistics as st
from typing import TYPE_CHECKING, Any

from homeassistant.util import dt as dt_util

from . import brain_learn as learn

if TYPE_CHECKING:
    from .brain import Brain

_LOGGER = logging.getLogger(__name__)
DAYS = 21
COLD = re.compile(r"fridge|freezer|refrigerat|r[eé]frig|cong[eé]l|frigo|k[uü]hlschrank|gefrier|nevera|frigor[ií]fico|congelador|koelkast|vriezer", re.I)
OUT = re.compile(r"outdoor|outside|garden|yard|porch|balcon|terra|greenhouse|bathroom|shower|humidor|vivarium|terrarium|aussen|au[sß]en|ext[eé]rieur|exterior|buiten", re.I)
# Damp: a day's average above this is not good for a room, whatever was normal.
DAMP = 62.0


def drift(days: list[float], step: float) -> dict[str, Any] | None:
    """Daily averages, the oldest first. The last three days are all a step above the first week, and the days between
    them were already on the way up. So a jump (a new setting, a moved sensor) is not a slow change."""
    if len(days) < 14:
        return None
    base, middle, last = days[:7], days[7:-3], days[-3:]
    was, mid, now = st.median(base), st.median(middle), st.median(last)
    if min(last) < was + step or max(base) >= min(last) or not was + 0.15 * (now - was) <= mid <= was + 0.9 * (now - was):
        return None
    return {"was": round(was, 1), "value": round(now, 1), "days": [round(x, 2) for x in days[-14:]]}


def watch(brain: Brain) -> dict[str, tuple[str, float]]:
    """entity -> (what, step). step 0: a third more than before."""
    out: dict[str, tuple[str, float]] = {}
    for s in brain.hass.states.async_all("sensor"):
        dc, name = s.attributes.get("device_class"), f"{s.entity_id} {s.name}"
        if s.attributes.get("state_class") is None:
            continue
        if dc == "temperature" and COLD.search(name) and not re.search(r"set.?point|target|soll|consigne", name, re.I):
            out[s.entity_id] = ("warmer", 2 * (1.8 if s.attributes.get("unit_of_measurement") == "°F" else 1))
        elif dc == "humidity" and brain._area_id(s.entity_id) and not OUT.search(f"{name} {brain._area(s.entity_id) or ''}"):
            out[s.entity_id] = ("damp", 8)
        elif dc == "power" and COLD.search(name):
            out[s.entity_id] = ("power", 0)
    return dict(list(out.items())[:60])


async def look(brain: Brain) -> dict[str, dict[str, Any]]:
    """Once a night: entity -> the slow change, for what has one."""
    want = watch(brain)
    if not want:
        return {}
    try:
        from homeassistant.components.recorder import get_instance, statistics  # noqa: PLC0415

        begin = dt_util.start_of_local_day() - timedelta(days=DAYS)
        rows = await get_instance(brain.hass).async_add_executor_job(
            lambda: statistics.statistics_during_period(brain.hass, begin, None, set(want), "hour", None, {"mean"})
        )
    except Exception as err:  # noqa: BLE001 - no statistics: nothing to compare
        _LOGGER.debug("Studio Sense: no statistics (%s)", err)
        return {}
    out = {}
    for eid, (what, step) in want.items():
        days = daily([(float(r["start"]), mean) for r in rows.get(eid, []) if (mean := learn.number(r.get("mean"))) is not None])
        if not days:
            continue
        got = drift(days, step or 0.35 * st.median(days[:7]))
        if got and (what != "damp" or got["value"] >= DAMP) and (what != "power" or got["value"] >= 5):
            out[eid] = {"what": what, **got}
    return out


def daily(rows: list[tuple[float, float]]) -> list[float]:
    """The average of each whole day: one that has at least eighteen hours."""
    by: dict[Any, list[float]] = {}
    for at, mean in rows:
        by.setdefault(datetime.fromtimestamp(at, dt_util.DEFAULT_TIME_ZONE).date(), []).append(mean)
    return [st.fmean(v) for _d, v in sorted(by.items()) if len(v) >= 18]


def thoughts(brain: Brain) -> list[dict[str, Any]]:
    out = []
    for eid, s in brain.slow.items():
        state = brain.hass.states.get(eid)
        if state is None or state.state in ("unavailable", "unknown"):
            continue
        year, week, _day = dt_util.now().isocalendar()
        out.append(brain._thought("slow", eid, f"{year}-{week}", [eid], slow=s["what"], was=s["was"], value=s["value"], days=s["days"],
                                  measure={"damp": "humidity", "power": "power"}.get(s["what"], "temperature")))
    return out
