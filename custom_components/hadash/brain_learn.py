"""Studio Sense, what is normal: plain arithmetic over the home's own three weeks of history (see brain.py).

Nothing here knows Home Assistant, so every number the family sees as proof can be tested on its own.
"""

from __future__ import annotations

from datetime import datetime, timedelta
import statistics
from typing import Any

# Off and on again within two minutes is one run: a scene, a restart or a bulb that lost the network for a moment.
GAP_S = 120
# Before something counts as known: this many runs, on this many different days.
MIN_RUNS, MIN_DAYS = 5, 4
# On more than this share of the time is "always on": nothing to notice.
ALWAYS = 0.6
# A night counts from the history only when it covers it, and "usually" is nine nights of ten.
MIN_NIGHTS, NIGHTLY = 8, 0.9
STRIP = 14

Run = tuple[float, float | None]


def runs(rows: list[tuple[float, str]], active: frozenset[str]) -> list[Run]:
    """When it was on (or open, or unlocked), as (from, to). A run that has not ended has to = None.

    Home Assistant writes the same state again after each restart, so only a real change starts or ends a run."""
    out: list[Run] = []
    start: float | None = None
    for at, state in sorted(rows):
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


def nights(spans: list[Run], first: float, now: datetime, days: int) -> dict[str, Any] | None:
    """At this clock time on the last nights: how often it was already off (or closed, or locked).

    None unless that is so on nine nights of ten. strip: the last two weeks, the oldest first."""
    seen: list[bool] = []
    for i in range(1, days + 1):
        at = (now - timedelta(days=i)).timestamp()
        if at < first:
            break
        seen.append(not on_at(spans, at))
    if len(seen) < MIN_NIGHTS or sum(seen) / len(seen) < NIGHTLY:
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
