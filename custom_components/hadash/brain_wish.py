"""Studio Sense, taught with a sentence: "Tell me if the garage is open after 10", "Never ask about the hallway light".

The wall understands the sentence (renderer/src/lib/teachWords.ts). This finds the things it is about, keeps the wish, and
says each minute which wishes are true now. A wish is only ever a sentence on the wall: it does nothing by itself, and
what it may turn off or lock still waits for a yes.
"""

from __future__ import annotations

from datetime import datetime
import time
from typing import TYPE_CHECKING, Any

import voluptuous as vol

from homeassistant.core import State

from . import brain_learn as learn

if TYPE_CHECKING:
    from .brain import Brain

MAX_WISHES = 30
# A wish about more things than this was not understood.
MAX_THINGS = 12
# A door that only just opened, a home that only just emptied.
HOLD_S = 60
AWAY_S = 5 * 60
READ_HOLD_S = 10 * 60
KINDS = {"on": ("light", "switch", "fan"), "open": ("door", "window", "garage"), "unlocked": ("lock",)}

# The plain words for a kind of thing, as people say them (voice.plain: no accents).
WORDS: dict[str, frozenset[str]] = {
    "light": frozenset("light lights lamp lamps lumiere lumieres lampe lampes licht lichter lampen luz luces lampara lamparas lampje lampjes".split()),
    "fan": frozenset("fan fans ventilateur ventilateurs ventilator ventilatoren ventilador ventiladores".split()),
    "switch": frozenset("switch plug outlet prise steckdose enchufe stopcontact".split()),
    "door": frozenset("door doors porte portes tur turen tuer puerta puertas deur deuren".split()),
    "window": frozenset("window windows fenetre fenetres fenster ventana ventanas raam ramen".split()),
    "garage": frozenset("garage garages door gate garagentor tor garaje porton porte garagedeur poort deur puerta".split()),
    "lock": frozenset("lock locks door doors serrure porte portes schloss tur turen cerradura puerta puertas slot deur deuren".split()),
}
ANY = frozenset("anything everything something any all quelque chose tout tous toutes alles etwas irgendwas irgendein algo todo todos todas iets".split())
FILL = frozenset(
    "the a an in of at my our on to that this le la les l un une du de des d dans au aux mon ma mes notre nos der die das dem den des ein eine einen im am "
    "mein meine unser unsere el los las una en mi mis nuestro nuestra del het een mijn onze ons van op".split()
)

WISH = vol.Schema(
    {
        vol.Required("do"): vol.In(("tell", "never", "again")),
        vol.Required("what"): vol.All(str, vol.Length(min=1, max=120)),
        vol.Optional("state"): vol.In(tuple(KINDS)),
        # Minutes after midnight, seconds, and the two ends of a reading.
        vol.Optional("at"): vol.All(vol.Coerce(int), vol.Range(0, 1439)),
        vol.Optional("long"): vol.All(vol.Coerce(int), vol.Range(60, 7 * 86400)),
        vol.Optional("away"): bool,
        vol.Optional("low"): vol.Coerce(float),
        vol.Optional("high"): vol.Coerce(float),
        vol.Optional("measure"): vol.In(("temperature", "humidity")),
    }
)


def _tokens(text: str) -> list[str]:
    from .voice import plain

    return [w for w in plain(text).split() if w not in FILL]


def _fits(word: str, names: list[str], kind: str) -> bool:
    """A word of the sentence is in the thing's own name, in its room's name, or says what kind of thing it is."""
    if word in names or word in WORDS.get(kind, ()) or word in ANY:
        return True
    # "Flur" and "Flurlampe", "hall" and "hallway".
    if len(word) == 4 and any(n.startswith(word) for n in names):
        return True
    # "Wohnzimmerlampe", "kitchens": a long word that holds the other one.
    return len(word) >= 5 and any(len(n) >= 4 and (word.startswith(n) or n.startswith(word)) for n in names)


def find_things(brain: Brain, what: str, kinds: tuple[str, ...] | None) -> list[str]:
    """The things a sentence is about. Every word of it must fit, so a wrong guess is not kept as a wish."""
    words = _tokens(what)
    if not words:
        return []
    found: list[tuple[int, str]] = []
    for eid, kind in brain._watched().items():
        if kinds is not None and kind not in kinds:
            continue
        name = str((brain.hass.states.get(eid) or eid).name) if brain.hass.states.get(eid) else eid
        own = _tokens(name)
        if all(_fits(w, [*own, *_tokens(brain._area(eid) or "")], kind) for w in words):
            found.append((sum(w in own for w in words), eid))
    if not found:
        return []
    # "The lights", "any window": all of them, also when one has that word in its name.
    plain_words = ANY | (frozenset().union(*WORDS.values()) - {"garage", "garages"})
    if all(w in plain_words for w in words):
        return [e for _n, e in found]
    # "Hall light" is that light when one has that name, and not every light of the hall.
    best = max(n for n, _e in found)
    whole = [e for n, e in found if n == len(words)]
    out = whole if whole else [e for n, e in found if n == best or not best]
    return out if len(out) <= MAX_THINGS else []


def find_reading(brain: Brain, what: str, measure: str) -> str | None:
    from .brain_why import _sensor
    from .manual import find_area

    words = _tokens(what)
    own: list[tuple[int, str]] = []
    for s in brain.hass.states.async_all("sensor"):
        if s.attributes.get("device_class") == measure and _number(s) is not None:
            names = _tokens(str(s.name))
            if words and all(w in names for w in words):
                own.append((len(names), s.entity_id))
    area = find_area(brain.hass, what)
    room = _sensor(brain, area, measure) if area else None
    # The fridge has its own thermometer; a room has the one that stands for it.
    return room.entity_id if room is not None else min(own)[1] if own else None


def _number(s: State | None) -> float | None:
    return learn.number(s.state) if s is not None else None


def teach(brain: Brain, ask: dict[str, Any]) -> dict[str, Any] | None:
    """Keeps the wish. None: nothing in this home fits these words."""
    low, high = ask.get("low"), ask.get("high")
    if ask["do"] == "tell" and (low is not None or high is not None):
        eid = find_reading(brain, ask["what"], ask.get("measure", "temperature"))
        ids = [eid] if eid else []
    else:
        ids = find_things(brain, ask["what"], KINDS[ask["state"]] if ask["do"] == "tell" and ask.get("state") else None)
    if not ids:
        return None
    if ask["do"] == "again":
        before = len(brain.wishes)
        kept = []
        for w in brain.wishes:
            if w["do"] == "never":
                w = {**w, "ids": [e for e in w["ids"] if e not in ids]}
            if w["ids"]:
                kept.append(w)
        brain.wishes = kept
        # What an answer put to rest is awake again too.
        for matter, rec in brain.trust.items():
            if any(x in matter for x in ids) or any(f"area:{brain._area_id(x)}" in matter for x in ids if brain._area_id(x)):
                rec.pop("rest", None)
        for x in ids:
            brain.taught.pop(x, None)
        return {"do": "again", "things": [brain.thing(e) for e in ids], "changed": before != len(kept)}
    wish = {k: v for k, v in ask.items() if k != "what" and v is not None}
    wish["ids"] = ids
    # The same wish said again replaces the first.
    brain.wishes = [w for w in brain.wishes if not (w["do"] == wish["do"] and set(w["ids"]) == set(ids) and w.get("state") == wish.get("state"))]
    brain.wishes = [*brain.wishes, {"id": str(max([int(time.time() * 1000), *(int(w["id"]) + 1 for w in brain.wishes)])), **wish}][-MAX_WISHES:]
    return shown(brain, brain.wishes[-1])


def shown(brain: Brain, w: dict[str, Any]) -> dict[str, Any]:
    return {**{k: v for k, v in w.items() if k != "ids"}, "things": [brain.thing(e) for e in w["ids"]]}


def never(brain: Brain) -> set[str]:
    return {e for w in brain.wishes if w["do"] == "never" for e in w["ids"]}


def in_window(now: datetime, at: int) -> bool:
    """After that hour: an evening hour lasts until 5 AM, an hour of the day for six hours."""
    m = now.hour * 60 + now.minute
    end = 5 * 60 if at >= 17 * 60 or at < 5 * 60 else min(at + 6 * 60, 1440)
    return at <= m < end if at < end else m >= at or m < end


def true_now(brain: Brain, now: datetime) -> list[dict[str, Any]]:
    t = now.timestamp()
    out = []
    for w in brain.wishes:
        if w["do"] != "tell":
            continue
        if w.get("low") is not None or w.get("high") is not None:
            eid = w["ids"][0]
            value = _number(brain.hass.states.get(eid))
            under = value is not None and w.get("low") is not None and value < w["low"]
            over = value is not None and w.get("high") is not None and value > w["high"]
            if not (under or over):
                brain._wished.pop(w["id"], None)
                continue
            since = brain._wished.setdefault(w["id"], t)
            if t - since >= READ_HOLD_S:
                out.append(brain._thought("wish", w["id"], str(now.date()), [eid], wish=w["id"], value=round(value, 1), measure=w.get("measure", "temperature"), up=over, since=since))  # type: ignore[arg-type]
            continue
        if w.get("at") is not None and not in_window(now, w["at"]):
            continue
        gone = brain.everyone_out()
        if w.get("away") and (gone is None or t - gone < AWAY_S):
            continue
        active = [(e, k, s) for e, k, s in brain._active() if e in w["ids"] and t - s >= max(HOLD_S, w.get("long") or 0)]
        if not active:
            continue
        active.sort(key=lambda x: x[2])
        kinds = {k for _e, k, _s in active}
        th = brain._thought(
            "wish", w["id"], brain._evening(now) if w.get("at") is not None else float(gone or 0) if w.get("away") else active[0][2], [e for e, _k, _s in active],
            wish=w["id"], since=active[0][2], what=active[0][1], at=w.get("at"), away=bool(w.get("away")),
            action="lock" if kinds == {"lock"} else "off" if kinds <= {"light", "fan", "switch"} else None,
        )
        for x, (_e, kind, _s) in zip(th["things"], active):
            x["w"] = "light" if kind == "switch" else kind
        out.append(th)
    return out
