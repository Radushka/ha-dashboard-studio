"""Studio Sense, what is normal: plain arithmetic over the home's own three weeks of history (see brain.py).

Nothing here knows Home Assistant, so every number the family sees as proof can be tested on its own.
"""

from __future__ import annotations

from datetime import datetime, timedelta
import math
import statistics
from typing import Any

# Off and on again within two minutes is one run: a scene, a restart or a bulb that lost the network for a moment.
GAP_S = 120
# A restart or a lost connection this short says nothing about the thing itself.
LOST_S = 30 * 60
LOST = ("unavailable", "unknown")
# Before something counts as known: this many runs, on this many different days.
MIN_RUNS, MIN_DAYS = 5, 4
# On more than this share of the time is "always on": nothing to notice.
ALWAYS = 0.6
# A night counts from the history only when it covers it, and "usually" is nine nights of ten.
MIN_NIGHTS, NIGHTLY = 8, 0.9
STRIP = 14

Run = tuple[float, float | None]


def number(v: Any) -> float | None:
    """A value as a number. A sensor may say "nan" or "inf", and one of those must not stop the rest."""
    try:
        n = float(v)
    except (TypeError, ValueError, OverflowError):
        return None
    return n if math.isfinite(n) else None


def runs(rows: list[tuple[float, str]], active: frozenset[str]) -> list[Run]:
    """When it was on (or open, or unlocked), as (from, to). A run that has not ended has to = None.

    Home Assistant writes the same state again after each restart, so only a real change starts or ends a run."""
    out: list[Run] = []
    start: float | None = None
    rows = sorted(rows)
    lost: float | None = None
    for i, (at, state) in enumerate(rows):
        if state in LOST:
            lost = at if lost is None else lost
            back = next((t for t, s in rows[i + 1 :] if s not in LOST), None)
            if back is None or back - lost <= LOST_S:
                continue
        else:
            lost = None
        if state in active:
            if start is None:
                if out and out[-1][1] is not None and at - out[-1][1] <= GAP_S:
                    start = out.pop()[0]
                else:
                    start = at
        elif start is not None:
            out.append((start, at))
            start = None
    if start is not None:
        out.append((start, None))
    return out


def share(spans: list[Run], start: float, end: float) -> float:
    """The part of [start, end] that the runs cover, 0 to 1."""
    if end <= start:
        return 0.0
    total = sum(max(0.0, min(end, b if b is not None else end) - max(start, a)) for a, b in spans)
    return min(1.0, total / (end - start))


def normal(spans: list[Run], start: float, end: float) -> dict[str, float] | None:
    """How long it is usually on: the middle run, and the longest one. None when the history cannot say."""
    done = [(a, b - a) for a, b in spans if b is not None]
    if len(done) < MIN_RUNS or len({int(a // 86400) for a, _ in done}) < MIN_DAYS or share(spans, start, end) > ALWAYS:
        return None
    lengths = sorted(n for _, n in done)
    return {
        "usual": statistics.median(lengths),
        # The longest but one decides, so one forgotten evening does not become the new normal.
        "high": lengths[-2],
        "longest": lengths[-1],
        "runs": len(lengths),
    }


def limit(norm: dict[str, float], floor: float, taught: float = 0) -> float:
    """From this many seconds on, it is longer than normal for this home."""
    return max(floor, 1.25 * norm["high"], 3 * norm["usual"], taught)


def on_at(spans: list[Run], at: float) -> bool:
    return any(a <= at and (b is None or at < b) for a, b in spans)


def _weekly(seen: list[bool]) -> bool:
    """On at this time on this day of the week, in half of the weeks or more: a late Friday is normal on a Friday.
    seen: off or not, yesterday first."""
    same = seen[6::7]
    return len(same) >= 2 and sum(same) <= len(same) / 2


def nights(spans: list[Run], first: float, now: datetime, days: int) -> dict[str, Any] | None:
    """At this clock time on the last nights: how often it was already off (or closed, or locked).

    None unless that is so on nine nights of ten. strip: the last two weeks, the oldest first."""
    seen: list[bool] = []
    for i in range(1, days + 1):
        at = (now - timedelta(days=i)).timestamp()
        if at < first:
            break
        seen.append(not on_at(spans, at))
    if len(seen) < MIN_NIGHTS or sum(seen) / len(seen) < NIGHTLY or _weekly(seen):
        return None
    return {"seen": sum(seen), "of": len(seen), "strip": list(reversed(seen[:STRIP]))}


def away_spans(people: list[list[tuple[float, str]]], start: float, end: float) -> list[Run]:
    """When nobody was home. A person whose place is not known counts as home."""
    marks = {start, end}
    homes: list[list[Run]] = []
    for rows in people:
        rows = sorted(rows)
        home = runs([(start, "home"), *[(at, "home" if s in ("home", "unknown", "unavailable") else "away") for at, s in rows if at > start]], frozenset({"home"}))
        homes.append(home)
        for a, b in home:
            marks.update(x for x in (a, b) if x is not None and start < x < end)
    if not homes:
        return []
    cuts = sorted(marks)
    out: list[Run] = []
    for a, b in zip(cuts, cuts[1:]):
        if any(on_at(h, (a + b) / 2) for h in homes):
            continue
        if out and out[-1][1] == a:
            out[-1] = (out[-1][0], b)
        else:
            out.append((a, b))
    return out


def on_while(spans: list[Run], when: list[Run]) -> float | None:
    """The part of [when] that this was on. None when [when] is under five hours: too little to say."""
    total = sum((b or a) - a for a, b in when)
    if total < 5 * 3600:
        return None
    return sum(share(spans, a, b) * (b - a) for a, b in when if b is not None) / total


def reach(rows: list[tuple[float, float]], widest: float, margin: float) -> dict[str, float] | None:
    """The lowest and highest of a reading's hours. None when it moves too much to have a normal (outside, a shower)."""
    if len(rows) < 100:
        return None
    low, high = min(r[0] for r in rows), max(r[1] for r in rows)
    if high - low > widest:
        return None
    room = max(margin, 0.35 * (high - low))
    return {"low": low, "high": high, "under": low - room, "over": high + room}


def off_share(spans: list[Run], first: float, at: datetime, days: int) -> dict[str, Any] | None:
    """On the last nights at this clock time: how often it was off (or closed, or locked). None when the history is short."""
    seen = [not on_at(spans, t) for i in range(1, days + 1) if (t := (at - timedelta(days=i)).timestamp()) >= first]
    return {"seen": sum(seen), "of": len(seen), "strip": list(reversed(seen[:STRIP]))} if len(seen) >= MIN_NIGHTS and not _weekly(seen) else None


# Bedtime: minutes after noon, so that 11 PM and half past midnight are close to each other.
BED_DEFAULT, BED_FROM, BED_TO = 10.5 * 60, 9 * 60, 14.5 * 60
# Up again in the night: a few lights after 2 AM, more than an hour after the house went dark.
UP_AGAIN, UP_LIGHTS, UP_FROM = 60, 3, 14 * 60


def bedtime(offs: list[datetime]) -> float:
    """When this home goes to bed: the middle of each evening's last light that a person turned off, between 8 PM and
    4 AM. In minutes after noon. Half past ten until there are eight such evenings."""
    evenings: dict[Any, list[int]] = {}
    for at in offs:
        d = at - timedelta(hours=12)
        m = d.hour * 60 + d.minute
        if 8 * 60 <= m <= 16 * 60:
            evenings.setdefault(d.date(), []).append(m)
    if len(evenings) < MIN_NIGHTS:
        return float(BED_DEFAULT)
    return float(min(BED_TO, max(BED_FROM, statistics.median(_last_light(sorted(e)) for e in evenings.values()))))


def _last_light(offs: list[int]) -> int:
    """The last light of the evening, without the light of somebody who got up again."""
    end = len(offs)
    for i in range(len(offs) - 1, 0, -1):
        if end - i > UP_LIGHTS or offs[i] < UP_FROM:
            break
        if offs[i] - offs[i - 1] > UP_AGAIN:
            end = i
    return offs[end - 1]


def strictness(wrong: list[float], now: float) -> float:
    """Each "this is normal" of the last month makes it a little harder to speak up about that kind of thing."""
    return 1 + 0.15 * min(5, sum(1 for t in wrong if now - t < 30 * 86400))
