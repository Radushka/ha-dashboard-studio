"""Build a screen by talking: Dashboard Studio's tools for an AI assistant (Pro).

The tools are offered to Home Assistant as an LLM API named "Dashboard Studio". Any assistant that may use it
can then read the screens, find devices and change the layout:
1. Claude or another AI app, through Home Assistant's MCP Server integration.
2. An AI conversation agent set up in Home Assistant (Anthropic, OpenAI, Google and others), for example from
   the studio's Ask box.

An assistant never changes what the tablets show. It changes the studio's draft (see draft.py); the person sees
it in the studio preview, can undo it, and presses Publish when they like it. Every change is checked first, and
a mistake comes back as a clear message, so the assistant can fix it on its own.
"""

from __future__ import annotations

import asyncio
import copy
import json
import re
import time
from typing import Any

import voluptuous as vol

from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import llm

from .const import DOMAIN, DRAFT, NEWS, PRO, WWW
from .draft import DraftStore
from .layout import LayoutStore
from .tvremote import VOICE_ACTIONS as TV_ACTIONS
from . import settings as studio_settings
from .wall_publish import reach, reach_words

API_ID = DOMAIN
API_NAME = "Dashboard Studio"
# A whole project is a few hundred kilobytes at most. This stops a runaway answer from filling the disk.
MAX_PROJECT = 2_000_000
MAX_SCREENS = 12
MAX_CARDS = 80

# Cards that show one device, with the kinds of device that suit them.
SINGLE: dict[str, tuple[str, ...]] = {
    "light": ("light",),
    "climate": ("climate",),
    "media": ("media_player",),
    "tv": ("media_player",),
    "camera": ("camera",),
    "graph": ("sensor",),
    "forecast": ("weather",),
    "device": ("switch", "input_boolean", "fan", "lock", "vacuum", "script", "button", "input_button", "sensor",
               "binary_sensor", "automation", "siren", "humidifier", "cover", "valve", "water_heater"),
    "todo": ("todo",),
    "gauge": ("sensor",),
    # One thing in plain words (lib/homeItems.ts): a tank level, a fridge temperature, soil moisture, a car battery.
    "tank": ("sensor",),
    "fridge": ("sensor",),
    "plant": ("sensor",),
    "car": ("sensor",),
    "alarm": ("alarm_control_panel",),
}
OPTIONAL_ENTITY = {"energy": ("sensor",)}
HOUSE = ("scenes", "doors", "shades", "family", "air", "calendar", "timer", "logbook", "smart", "home", "note",
         "photo", "webpage", "network", "custom", "lights", "energyuse", "upkeep", "parcels", "intercom", "drive", "hacard", "wifi", "reach")
TYPES = {"room", *SINGLE, *OPTIONAL_ENTITY, *HOUSE}
MENU_TYPES = {"page", "climate", "media", "weather", "status", "shades", "family", "scenes", "voice", "video", "news", "checkup", "network", "cameras", "tv", "rooms"}
LOOKS = {
    "aurora": ("classic", "northern", "sunset", "slate"),
    "monochrome": ("black", "graphite"),
    "paper": ("ivory", "white"),
    "daylight": ("sky",),
    "clay": ("sand", "stone"),
    "midnight": ("amber", "red"),
    "bold": ("bright", "soft"),
    "pill": ("dark",),
    "panel": ("classic",),
    "lucky8": ("gold", "words"),
    "neon": ("tubes", "words"),
    "lantern": ("warm", "color"),
    "pearl": ("pearl",),
}
# Theme values that make up a look (the same list as LOOK_THEME_KEYS in renderer/src/lib/screens.ts).
LOOK_THEME_KEYS = ("style", "font", "clockFont", "icons", "accent", "wallpaper", "wallpaperDim", "wallpaperImage",
                   "glass", "menuPanel", "look", "lookOption")
COLOR = re.compile(r"^#[0-9a-fA-F]{6}$")

PROMPT = """You can design the user's wall tablet dashboards in Dashboard Studio.
Rules:
1. Start with dashboard_overview. Call dashboard_card_types once before you add cards you have not used yet.
2. Use dashboard_find_devices to get real entity ids and area names. Never guess an entity id.
3. Change a screen with dashboard_get_screen, then dashboard_save_screen with the whole new layout of that
   screen. Keep everything you were not asked to change exactly as it is.
4. Your changes go to the studio's draft. The user sees them in the studio preview at once and can undo them.
   The tablets change only when the user publishes: Publish in the studio, or at a wall tablet the Publish
   button or saying "publish". Never say that the tablets changed.
5. If a save is refused, read the reasons, fix the layout and save again.
6. Good design: few cards, each with room to breathe. Group a room's lights in one room card. Put the
   thermostat, weather and media in the side menu when the screen is small (Fire 7 is 1024 x 600).
7. After a change, tell the user in one or two short sentences what you changed. When the user talks at a wall
   tablet, say that this tablet shows it now and that they can say "publish" to send it out. Publish changes
   only the screens the change is for: the save result says which ones ("next"). Name those screens. Never say
   that it goes to every tablet or all tablets unless "next" says every screen changes.
   Otherwise say that they can press Publish in the studio, or Undo.
8. Dashboard Studio has its own settings too, such as Morning hello, Screensaver, Rest and wake, Text size,
   Wake word or Language. When the user names something that is not a card or a device, or says it is a
   setting, call dashboard_find_setting before you say it does not exist, then dashboard_change_setting.
   Use the setting's real name in your answer. When nothing fits, offer the closest names it gives you.
9. When the user asks which looks there are, never read the whole list, the ids or the options. Answer in
   two or three short sentences with these groups and the names people see:
   light and calm: Paper, Daylight, Clay and Pearl. Dark for the evening: Midnight, Monochrome and Lantern.
   Colorful: Glass, Bold and Pill. Playful: Neon, Lucky 8 and Panel.
   Then name the one look you would try here and why, in a few words (the time of day, the room), and offer
   to put it on. Give a look's options only when the user asks about that one look.
10. Charts by voice: "show me..." opens the chart with dashboard_show_chart (see the chart rules below). When they
   say keep it, or ask to add a chart ("add the heating under it" to a card that is there): put a graph card on the screen the person looks at, with a big size (w 6 to 8, h 4 or
   more, or w 12 in a one-row screen), or change the graph card that is there when they say the chart or it.
   Map their words to chart settings: this week = hours 168, today or last 24 hours = 24, this month = 720;
   against or next to = also; minus, warmer than or the difference = combine "difference"; total or together =
   combine "sum"; a light, door, the heating or a mode under it = lanes; bars, area or a line = kind; share, split or where it goes = kind "donut" with the parts in also; per week, each month, this year =
   group, with hours 2160 or 8760 for months; coldest or lowest = pick "low", warmest or highest = pick "high"; progress toward
   a goal, batteries or "today against a normal day" = kind "rings" (goals when they name one); when in the day,
   which hours or around the clock = kind "clock". Ask only
   when no sensor fits. The same words fit dashboard_show_chart's settings."""

CARD_TYPES = """Card types. Every card has type, x, y, w, h (grid cells, starting at 1) and an optional name.
With grid.auto true (the default), cards flow left to right in list order and wrap; x and y are then only an
order hint, and w and h are the size. With grid.auto false, x and y place the card, and cards must not overlap.
grid.columns is usually 12. grid.rows is how many rows fill the screen height.

Cards about one device ("entity" is required, of the kinds given):
- light: one light (light). climate: a thermostat dial (climate). media: a player (media_player);
  music: "record" (a turntable), "sleeve" (the record slides out of its cover), "notes" (big song title)
  or "living" (the cover moves softly and its colors glow);
  without it, the classic player card.
- tv: a TV and whatever app plays on it, with a big pause and a touch pad remote (media_player of a TV, or
  "firetv:<address>" for a Fire TV set up with Add a Fire TV); sound: the player for the volume (a sound bar);
  doorPause: true pauses the TV when someone rings the doorbell (Pro).
- camera: a camera (camera); live: "tap" | "always" | "never". One tile for several cameras: follow: [more cameras];
  it shows entity while all is quiet and turns to the one that sees a person or whose doorbell rings. followMotion:
  those of follow that also count other movement (trees and cars too; only when the user asks).
- graph: a chart of a sensor (sensor); hours: 6, 24 (default), 48, 168 (a week), 720 (a month), 2160 (3 months)
  or 8760 (a year).
  Optional chart: {kind: "line" | "area" | "bars" | "donut" (donut = each sensor's share of the whole: the main
  sensor and chart.also in the same unit, now, or their use in the time shown for meters; rings = one ring for the
  main sensor and each of chart.also, filled toward its goal: goals: [numbers] in the same order, else 100 for %,
  a normal day for meters, or the highest value in the time shown; clock = a day clock, the last 24 hours around
  a clock face with one petal per hour, for when a meter used the most or when a room was warmest); ghost: false hides yesterday's faint line or bar marks (last
  week or last month for longer times) and the day clock's normal-day lines; also: up to 3 more sensors (a sensor in another unit gets its own scale); combine:
  "sum" | "average" | "difference" makes one line from the sensors in the main sensor's unit (difference = the
  main sensor minus the others, such as inside minus outside); lanes: up to 4 on/off rows under the chart (light,
  switch, binary_sensor such as a door or window, climate, cover, lock, media_player, person, input_select);
  comfort: {min, max} shades the comfortable range (temperature and humidity get one by themselves), false hides
  it; color: "look" | "value" (by value = blue when low, green when comfortable, red when high); daily: false
  hides the day low-to-high ribbon on a week or month; marks: false hides home events (open windows in the same
  room, people coming home); future: false hides the forecast that carries an outdoor temperature on past now
  (on by itself for 48 hours or less); group: "day" | "week" | "month" shows one bar for each, from the long-term
  statistics (use it for 3 months or a year; meters show their use in each); pick: "average" (default) | "low" |
  "high" for each period, with group}. Energy, water and gas meters show the use per hour or per day as bars by
  themselves. Leave out what the user did not ask for: the defaults are good. Give it w 6 and h 4 or more.
  gauge: a ring (sensor); min, max, levels: {warn, alert, high}.
- forecast: weather (weather); hours ahead, current: false hides the current conditions.
- device: a switch, plug, fan, lock, vacuum, script, button, sensor value, automation, siren, humidifier or cover.
- todo: a to-do list (todo). alarm: an alarm keypad (alarm_control_panel).
- energy: home energy use; entity is an optional power sensor.
- energyuse: energy without a meter, no entity: the week's one plain tip and where the energy goes, guessed
  from each device's on and off times.
- parcels: parcels on their way, no entity: read from 17TRACK or the carriers' integrations in Home Assistant; a tap
  opens the page where a number is said, typed or pasted from a phone.
- upkeep: house care, no entity: the furnace filter by real heating hours, parts the devices report (dishwasher
  salt, vacuum filter) and batteries to change, with a Done tap.
- drive: drive time, no entity: in the hour before, when to leave for the next calendar event with a place
  (or the drive to work), how long the drive is and the traffic in words. Quiet the rest of the day, or, with a
  usual drive that has no "be there by" time, the drive there now at any moment.

Room card: type "room", area (an area id or name), optional scenes (scene ids, in order), sceneCount (3),
exclude (entity ids to leave out), hideScenes, hideAllOff, temperature (a sensor). It shows the room's lights as
tiles, its scenes and an All off button. This is the main card of most screens; give it w 4 and h 1 on a
12-column grid with rows 1 for three rooms side by side.

Whole-house cards (optional "entities" limits them to those ids; without it they show all of their kind):
- scenes, doors (garage doors, locks, open windows), shades (covers), family (person), air (air quality and UV),
  calendar (calendar), logbook (recent events), timer (a kitchen timer, no devices), network (Home Radar).
- smart: what matters right now in the house (topic: "house" or "outdoors").
- home: the home as a small 3D model, rooms glow in the color of their lights.
- note: text (a line starting with "- " is a list item, **bold**). webpage: url. photo: uploaded photos only.

Optional on any card: style {accent, tint, tintStrength 0-1, glass "clear"|"frosted"|"solid"|"none", radius,
text}, showWhen {entity, state, not}, rules [{entity, is "on"|"off"|"above"|"below"|"equals"|"not", value,
tint, accent, pulse, dim, hide, chime "bell"|"knock"|"soon"}]. chime plays once on that tablet when the rule starts
to match (not 10 PM to 7 AM); a rule with only a chime does not change the look.
Colors are "#rrggbb".

Side menu: layout.menu is a list of {type, entity, label, name}. type is climate (entity), media (entity),
weather (entity, a weather.* entity), status, shades, family, scenes, voice, video (all videos of the Videos cards), news (all stories of the News cards), checkup, network (the home network from Home Radar) or cameras
(every camera on one page; entities limits it to those camera.* entities). menuSide: "left" or "right".
What a tap does: any card can have actions {tap, hold, double}, each {do, ...}: toggle, run or open {entity},
screen {screen: a screen id, or "main"}, service {service: "light.turn_on", entity}, room {area}, or (tap only)
nothing. "tap" is "When tapped": it runs instead of opening the card's full view (for example
{"tap": {"do": "room", "area": "Kitchen"}} opens the kitchen's room page). Buttons and sliders on the card keep
their own action. Leave tap out to keep our full view.

Header: headerEntity (usually an outdoor temperature) and header {hidden, align "split"|"left"|"center"}.

House look (in the main layout, screen ""): theme.look and theme.lookOption.
Looks (id, the name people see, then its options): aurora (Glass: classic, northern, sunset, slate),
monochrome (Monochrome: black, graphite), paper (Paper: ivory, white), daylight (Daylight: sky),
clay (Clay: sand, stone), midnight (Midnight: amber, red), bold (Bold: bright, soft), pill (Pill: dark),
panel (Panel: classic), lucky8 (Lucky 8, red lacquer and gold: gold, words), neon (Neon: tubes, words),
lantern (Lantern: warm, color), pearl (Pearl: pearl). In the words option lights show as glowing names, not tiles. theme.accent is the accent color.
Every screen wears the house look, unless it has its own look (own_look in dashboard_overview). To give one
screen its own look (for example a child's room), or to put it back on the house look, use
dashboard_set_screen_look. A screen's own theme can always change sizes such as textScale.

Screens: the main layout (screen "") is for every tablet without its own layout. dashboard_add_screen makes a
tablet its own layout; that tablet then opens /hadash/index.html?screen=<id>."""


class AssistantProblem(HomeAssistantError):
    """A request the assistant can fix. The message says how."""


# ---------- Reading the house ----------


def _areas(hass: HomeAssistant) -> dict[str, str]:
    return {a.id: a.name for a in ar.async_get(hass).async_list_areas()}


def _entity_area(hass: HomeAssistant, entity_id: str) -> str | None:
    entry = er.async_get(hass).async_get(entity_id)
    if entry is None:
        return None
    if entry.area_id:
        return entry.area_id
    if entry.device_id and (device := dr.async_get(hass).async_get(entry.device_id)):
        return device.area_id
    return None


def find_devices(hass: HomeAssistant, domain: str | None, area: str | None, text: str | None, limit: int) -> dict[str, Any]:
    areas = _areas(hass)
    want_area = None
    if area:
        want_area = next((i for i, n in areas.items() if area.lower() in (i.lower(), n.lower())), None)
        if want_area is None:
            raise AssistantProblem(f"There is no area '{area}'. Areas: {', '.join(sorted(areas.values()))}.")
    registry = er.async_get(hass)
    out = []
    for state in sorted(hass.states.async_all(), key=lambda s: s.entity_id):
        if domain and state.domain != domain:
            continue
        entry = registry.async_get(state.entity_id)
        if entry and (entry.hidden_by or entry.disabled_by):
            continue
        name = str(state.attributes.get("friendly_name") or state.entity_id)
        if text and text.lower() not in name.lower() and text.lower() not in state.entity_id:
            continue
        where = _entity_area(hass, state.entity_id)
        if want_area and where != want_area:
            continue
        item: dict[str, Any] = {"entity_id": state.entity_id, "name": name, "state": state.state}
        if where:
            item["area"] = areas.get(where, where)
        if dc := state.attributes.get("device_class"):
            item["device_class"] = dc
        if unit := state.attributes.get("unit_of_measurement"):
            item["unit"] = unit
        out.append(item)
    more = max(0, len(out) - limit)
    return {"devices": out[:limit], "more": more, "areas": sorted(areas.values())}


# ---------- The project ----------


def _default_project() -> dict[str, Any]:
    try:
        return json.loads((WWW / "dashboard.json").read_text())
    except (OSError, ValueError):
        return {"title": "Home", "grid": {"columns": 12, "rows": 1, "auto": True}, "widgets": []}


def working_project(hass: HomeAssistant) -> tuple[dict[str, Any], int]:
    """What the person sees in the studio: the draft when it is up to date, else the live layout."""
    store: LayoutStore = hass.data[DOMAIN]
    drafts: DraftStore = hass.data[DRAFT]
    revision = int(store.data.get("revision", 0))
    project = drafts.project_for(revision)
    if project is None:
        project = copy.deepcopy(store.layout) if store.layout else _default_project()
    return project, revision


def screen_of(project: dict[str, Any], screen: str) -> dict[str, Any]:
    if not screen:
        return project
    for s in project.get("screens") or []:
        if s.get("id") == screen:
            return s["layout"]
    ids = ", ".join(['"" (main)'] + [f'"{s.get("id")}" ({s.get("name")})' for s in project.get("screens") or []])
    raise AssistantProblem(f"There is no screen '{screen}'. Screens: {ids}.")


def _card_label(hass: HomeAssistant, w: dict[str, Any]) -> str:
    if w.get("name"):
        return str(w["name"])
    if w.get("type") == "room":
        return str(w.get("area"))
    if (e := w.get("entity")) and (state := hass.states.get(e)):
        return str(state.attributes.get("friendly_name") or e)
    return str(w.get("type"))


def overview(hass: HomeAssistant) -> dict[str, Any]:
    project, revision = working_project(hass)
    drafts: DraftStore = hass.data[DRAFT]

    def describe(layout: dict[str, Any]) -> dict[str, Any]:
        return {
            "grid": layout.get("grid"),
            "cards": [
                {"index": i, "type": w.get("type"), "label": _card_label(hass, w), "x": w.get("x"), "y": w.get("y"),
                 "w": w.get("w"), "h": w.get("h")}
                for i, w in enumerate(layout.get("widgets") or [])
            ],
            "menu": [m.get("type") for m in layout.get("menu") or [] if not m.get("hidden")],
        }

    theme = project.get("theme") or {}
    return {
        "look": {"look": theme.get("look", "aurora"), "option": theme.get("lookOption")},
        "unpublished_changes": drafts.project_for(revision) is not None,
        "screens": [{"screen": "", "name": "Main layout (every other tablet)", **describe(project)}]
        + [
            {"screen": s.get("id"), "name": s.get("name"), "device": s.get("device"), **describe(s.get("layout") or {}),
             **({"own_look": {"look": ((s.get("layout") or {}).get("theme") or {}).get("look", "aurora"),
                              "option": ((s.get("layout") or {}).get("theme") or {}).get("lookOption")}}
                if s.get("ownLook") else {})}
            for s in project.get("screens") or []
        ],
    }


# ---------- Checking a layout ----------


def _int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


ACTION_GESTURES = ("tap", "hold", "double")
ACTION_KINDS = {"toggle": "entity", "run": "entity", "open": "entity", "screen": "screen", "service": "service", "room": "area", "nothing": None}


def _action_problems(actions: Any, known: Any, area_names: Any, areas: dict[str, str]) -> list[str]:
    """actions {tap, hold, double}: each one {do, ...}. "tap" runs instead of opening the card's full view."""
    if not isinstance(actions, dict) or not set(actions) <= set(ACTION_GESTURES):
        return ["actions must be an object with tap, hold or double."]
    out = []
    for g, a in actions.items():
        if not isinstance(a, dict) or a.get("do") not in ACTION_KINDS:
            out.append(f"actions.{g}.do must be one of: {', '.join(ACTION_KINDS)}.")
            continue
        if a["do"] == "nothing" and g != "tap":
            out.append(f"actions.{g}: nothing is only for tap. Leave {g} out instead.")
        need = ACTION_KINDS[a["do"]]
        value = a.get(need) if need else None
        if need == "entity" and not known(value):
            out.append(f"actions.{g}.entity {value!r} does not exist. Find one with dashboard_find_devices.")
        elif need == "area" and (not isinstance(value, str) or value.lower() not in area_names):
            out.append(f"actions.{g}.area {value!r} does not exist. Areas: {', '.join(sorted(areas.values()))}.")
        elif need in ("screen", "service") and (not isinstance(value, str) or not value):
            out.append(f"actions.{g}.{need} is missing.")
    return out


def check_layout(hass: HomeAssistant, layout: Any, main: bool, own_look: bool = False) -> tuple[list[str], list[str]]:
    """Problems that block the save, and warnings that do not. Written for the assistant to act on."""
    errors: list[str] = []
    warnings: list[str] = []
    if not isinstance(layout, dict):
        return ["The layout must be a JSON object."], []
    grid = layout.get("grid")
    if not isinstance(grid, dict) or not _int(grid.get("columns")) or not _int(grid.get("rows")):
        errors.append("grid must be {columns, rows} with whole numbers, such as {columns: 12, rows: 1, auto: true}.")
        grid = {"columns": 12, "rows": 1, "auto": True}
    elif not 1 <= grid["columns"] <= 24 or not 1 <= grid["rows"] <= 24:
        errors.append("grid.columns and grid.rows must be between 1 and 24.")
    widgets = layout.get("widgets")
    if not isinstance(widgets, list):
        return errors + ["widgets must be a list of cards."], warnings
    if len(widgets) > MAX_CARDS:
        errors.append(f"A screen can hold at most {MAX_CARDS} cards.")
    areas = _areas(hass)
    area_names = {n.lower() for n in areas.values()} | {i.lower() for i in areas}
    auto = grid.get("auto", True) is not False
    free = bool(grid.get("free"))
    cells: dict[tuple[int, int], int] = {}

    def known(entity: Any) -> bool:
        return isinstance(entity, str) and hass.states.get(entity) is not None

    for i, w in enumerate(widgets):
        where = f"Card {i}"
        if not isinstance(w, dict):
            errors.append(f"{where} must be a JSON object.")
            continue
        kind = w.get("type")
        where = f"Card {i} ({kind})"
        if kind not in TYPES:
            errors.append(f"{where}: unknown type. Use one of: {', '.join(sorted(TYPES))}.")
            continue
        if not all(_int(w.get(k)) and w[k] >= 1 for k in ("x", "y", "w", "h")):
            errors.append(f"{where}: x, y, w and h must be whole numbers from 1.")
            continue
        if not auto and not free:
            if w["x"] + w["w"] - 1 > grid["columns"] or w["y"] + w["h"] - 1 > grid["rows"]:
                errors.append(f"{where}: it goes past the grid ({grid['columns']} columns, {grid['rows']} rows).")
            for x in range(w["x"], w["x"] + w["w"]):
                for y in range(w["y"], w["y"] + w["h"]):
                    if (x, y) in cells:
                        errors.append(f"{where}: it overlaps card {cells[(x, y)]}. Move one of them.")
                        break
                    cells[(x, y)] = i
                else:
                    continue
                break
        elif w["w"] > grid["columns"]:
            errors.append(f"{where}: w is wider than the grid ({grid['columns']} columns).")
        entity = w.get("entity")
        # A Fire TV set up with "Add a Fire TV" works through Dashboard Studio itself: "firetv:<address>".
        if kind == "tv" and isinstance(entity, str) and entity.startswith("firetv:"):
            pass
        elif kind in SINGLE or (kind in OPTIONAL_ENTITY and entity):
            domains = SINGLE.get(kind) or OPTIONAL_ENTITY[kind]
            if not known(entity):
                errors.append(f"{where}: entity {entity!r} does not exist. Find one with dashboard_find_devices.")
            elif entity.split(".")[0] not in domains:
                errors.append(f"{where}: entity must be one of these kinds: {', '.join(domains)}.")
        if kind == "room":
            if not isinstance(w.get("area"), str) or w["area"].lower() not in area_names:
                errors.append(f"{where}: area {w.get('area')!r} does not exist. Areas: {', '.join(sorted(areas.values()))}.")
        if "actions" in w:
            errors.extend(f"{where}: {p}" for p in _action_problems(w["actions"], known, area_names, areas))
        for key in ("entities", "scenes", "exclude", "follow", "followMotion"):
            ids = w.get(key)
            if ids is None:
                continue
            if not isinstance(ids, list):
                errors.append(f"{where}: {key} must be a list of entity ids.")
                continue
            missing = [e for e in ids if not known(e)]
            if missing:
                warnings.append(f"{where}: these {key} do not exist and will not show: {', '.join(map(str, missing))}.")
        if kind == "graph":
            errors += [f"{where}: {p}" for p in check_chart(w, known)]
        style = w.get("style") or {}
        for key in ("accent", "tint"):
            if key in style and not (isinstance(style[key], str) and COLOR.match(style[key])):
                errors.append(f"{where}: style.{key} must be a color like #ff9f0a.")
        if kind == "webpage" and not str(w.get("url", "")).startswith(("http://", "https://", "/")):
            errors.append(f"{where}: url must start with https://.")

    for i, m in enumerate(layout.get("menu") or []):
        if not isinstance(m, dict) or m.get("type") not in MENU_TYPES:
            errors.append(f"Menu item {i}: type must be one of {', '.join(sorted(MENU_TYPES))}.")
        elif m["type"] in ("climate", "media", "weather") and not known(m.get("entity")):
            errors.append(f"Menu item {i} ({m['type']}): entity {m.get('entity')!r} does not exist.")
        elif m["type"] == "page" and not (isinstance(m.get("page"), str) and m["page"]):
            errors.append(f"Menu item {i} (page): page must be the id of a screen with page true.")
    if layout.get("headerEntity") and not known(layout["headerEntity"]):
        errors.append(f"headerEntity {layout['headerEntity']!r} does not exist.")

    theme = layout.get("theme") or {}
    if not isinstance(theme, dict):
        errors.append("theme must be a JSON object.")
        theme = {}
    if (main or own_look) and "look" in theme:
        look, option = theme.get("look"), theme.get("lookOption")
        if look not in LOOKS:
            errors.append(f"theme.look must be one of: {', '.join(LOOKS)}.")
        elif option is not None and option not in LOOKS[look]:
            errors.append(f"theme.lookOption for {look} must be one of: {', '.join(LOOKS[look])}.")
    if "accent" in theme and not (isinstance(theme["accent"], str) and COLOR.match(theme["accent"])):
        errors.append("theme.accent must be a color like #ff9f0a.")
    if not main and "screens" in layout:
        errors.append("A screen's layout cannot hold screens of its own.")
    return errors, warnings


# Every setting of the Charts tile (ChartOptions in renderer/src/lib/chart.ts). A test keeps the two the same,
# so a new chart setting is never one the assistant does not know.
CHART_KEYS = ("kind", "ghost", "marks", "comfort", "color", "daily", "also", "lanes", "combine", "future", "group", "pick", "goals")
CHART_KINDS = ("line", "area", "bars", "donut", "rings", "clock")
CHART_HOURS = (6, 24, 48, 168, 720, 2160, 8760)
LANE_DOMAINS = ("binary_sensor", "light", "switch", "fan", "climate", "input_boolean", "input_select", "select", "cover",
                "lock", "media_player", "person", "alarm_control_panel", "vacuum", "humidifier", "water_heater",
                "device_tracker", "sensor")


def check_chart(w: dict[str, Any], known) -> list[str]:
    """The Charts tile's own settings (renderer/src/lib/chart.ts), as clear messages."""
    out: list[str] = []
    hours = w.get("hours")
    if hours is not None and not (isinstance(hours, int) and not isinstance(hours, bool) and 1 <= hours <= 8760):
        out.append(f"hours must be a whole number from 1 to 8760; the studio offers {', '.join(map(str, CHART_HOURS))}.")
    chart = w.get("chart")
    if chart is None:
        return out
    if not isinstance(chart, dict):
        return out + ["chart must be a JSON object."]
    unknown = set(chart) - set(CHART_KEYS)
    if unknown:
        out.append(f"chart has unknown settings: {', '.join(sorted(unknown))}.")
    if "kind" in chart and chart["kind"] not in CHART_KINDS:
        out.append(f"chart.kind must be one of: {', '.join(CHART_KINDS)}.")
    for key in ("ghost", "marks", "daily", "future"):
        if key in chart and chart[key] is not False:
            out.append(f"chart.{key} is on by itself: leave it out, or set false to hide it.")
    if "color" in chart and chart["color"] not in ("look", "value"):
        out.append('chart.color must be "look" or "value".')
    comfort = chart.get("comfort")
    if comfort is not None and comfort is not False:
        ok = isinstance(comfort, dict) and all(isinstance(comfort.get(k), (int, float)) for k in ("min", "max"))
        if not ok or comfort["min"] >= comfort["max"]:
            out.append("chart.comfort must be false or {min, max} with min below max.")
    for key, most, domains in (("also", 3, ("sensor",)), ("lanes", 4, LANE_DOMAINS)):
        ids = chart.get(key)
        if ids is None:
            continue
        if not isinstance(ids, list) or not all(isinstance(e, str) for e in ids):
            out.append(f"chart.{key} must be a list of entity ids.")
            continue
        if len(ids) > most:
            out.append(f"chart.{key} holds at most {most}.")
        for e in ids:
            if not known(e):
                out.append(f"chart.{key}: {e!r} does not exist. Find it with dashboard_find_devices.")
            elif e.split(".")[0] not in domains:
                out.append(f"chart.{key}: {e} must be one of these kinds: {', '.join(domains)}.")
    goals = chart.get("goals")
    if goals is not None and (not isinstance(goals, list) or len(goals) > 4
                              or not all(isinstance(g, (int, float)) and not isinstance(g, bool) and g > 0 for g in goals)):
        out.append("chart.goals must be a list of up to 4 numbers above 0, main sensor first.")
    if "group" in chart and chart["group"] not in ("day", "week", "month"):
        out.append('chart.group must be "day", "week" or "month".')
    if "pick" in chart:
        if chart["pick"] not in ("average", "low", "high"):
            out.append('chart.pick must be "average", "low" or "high".')
        elif "group" not in chart:
            out.append("chart.pick works with chart.group.")
    if "combine" in chart:
        if chart["combine"] not in ("sum", "average", "difference"):
            out.append('chart.combine must be "sum", "average" or "difference".')
        elif not chart.get("also"):
            out.append("chart.combine needs at least one sensor in chart.also, in the same unit.")
    return out


def _slug(name: str, taken: list[str]) -> str:
    base = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "screen"
    slug, n = base, 2
    while slug in taken:
        slug, n = f"{base}-{n}", n + 1
    return slug


# ---------- Saving ----------


def _pro_or_raise(hass: HomeAssistant) -> None:
    if hass.data[PRO].state()["plan"] == "free":
        raise AssistantProblem(
            "Building screens by talking is part of Dashboard Studio Pro. Tell the user they can buy Pro or enter "
            "their license in the studio (Dashboard Studio in the Home Assistant sidebar)."
        )


def _unnumbered(problem: str) -> str:
    return re.sub(r"^(Card|Menu item) \d+ ", r"\1 ", problem)


def _next(hass: HomeAssistant, project: dict[str, Any]) -> str:
    """What to tell the person after a change: where it shows now, and which screens a Publish changes."""
    store: LayoutStore = hass.data[DOMAIN]
    return ("The studio preview shows it now, and so does the wall tablet that asked. "
            + reach_words(reach(store.layout, project)) + " Use these words; never say every tablet unless they say so.")


def save_screen(hass: HomeAssistant, screen: str, layout: dict[str, Any], summary: str) -> dict[str, Any]:
    _pro_or_raise(hass)
    project, revision = working_project(hass)
    target = screen_of(project, screen)
    main = not screen
    own = any(s.get("id") == screen and s.get("ownLook") for s in project.get("screens") or []) if screen else False
    layout = copy.deepcopy(layout)
    if main:
        # The main layout keeps its screens. They are changed one by one, with their own screen id.
        layout.pop("screens", None)
    errors, warnings = check_layout(hass, layout, main, own)
    # Problems that were in the layout already (a device the person removed from HA, say) do not block the
    # assistant's change; they come back as warnings. Card numbers are left out, since cards may move.
    before, _ = check_layout(hass, target, main, own)
    known = {_unnumbered(e) for e in before}
    warnings += [f"Already in the layout before: {e}" for e in errors if _unnumbered(e) in known]
    errors = [e for e in errors if _unnumbered(e) not in known]
    if errors:
        return {"saved": False, "problems": errors, "warnings": warnings}
    if main:
        screens = project.get("screens")
        project = layout
        if screens:
            project["screens"] = screens
    else:
        target.clear()
        target.update(layout)
    if len(json.dumps(project)) > MAX_PROJECT:
        raise AssistantProblem("The layout is too large to save.")
    hass.data[DRAFT].save_from_assistant(project, revision, summary.strip()[:300])
    return {"saved": True, "warnings": warnings, "next": _next(hass, project)}


def add_screen(hass: HomeAssistant, name: str, width: int, height: int, copy_from: str | None) -> dict[str, Any]:
    _pro_or_raise(hass)
    project, revision = working_project(hass)
    screens = project.setdefault("screens", [])
    if len(screens) >= MAX_SCREENS:
        raise AssistantProblem(f"There can be at most {MAX_SCREENS} screens.")
    if copy_from is not None:
        source = copy.deepcopy(screen_of(project, copy_from))
    else:
        source = {"title": name, "grid": {"columns": 12, "rows": 1, "auto": True}, "widgets": []}
    source.pop("screens", None)
    source.pop("sizes", None)
    sid = _slug(name, [s.get("id") for s in screens])
    screens.append({"id": sid, "name": name, "device": {"name": name, "w": width, "h": height, "lite": width <= 1280}, "layout": source})
    hass.data[DRAFT].save_from_assistant(project, revision, f"Added the screen {name}.")
    return {"screen": sid, "address": f"/hadash/index.html?screen={sid}"}


def set_screen_look(hass: HomeAssistant, screen: str, look: str, option: str | None) -> dict[str, Any]:
    """Gives one screen its own look, or ("house") puts it back on the house look. Screen "" sets the house look."""
    _pro_or_raise(hass)
    project, revision = working_project(hass)
    layout = screen_of(project, screen)
    entry = next((s for s in project.get("screens") or [] if s.get("id") == screen), None)
    if look == "house":
        if entry is None:
            raise AssistantProblem('The main layout is the house look. Name a look to change it.')
        entry.pop("ownLook", None)
        theme = layout.setdefault("theme", {})
        house = project.get("theme") or {}
        for k in LOOK_THEME_KEYS:
            if k in house:
                theme[k] = copy.deepcopy(house[k])
            else:
                theme.pop(k, None)
        summary = f"{entry.get('name')} wears the house look again."
    else:
        if look not in LOOKS:
            raise AssistantProblem(f"look must be house or one of: {', '.join(LOOKS)}.")
        if option is not None and option not in LOOKS[look]:
            raise AssistantProblem(f"option for {look} must be one of: {', '.join(LOOKS[look])}.")
        theme = layout.setdefault("theme", {})
        # The studio puts on every value of the look (wallpaper, fonts, glass) when it sees the new name.
        for k in LOOK_THEME_KEYS:
            theme.pop(k, None)
        theme["look"] = look
        if option is not None:
            theme["lookOption"] = option
        if entry is not None:
            entry["ownLook"] = True
        summary = f"{entry.get('name') if entry else 'The house'} now wears the look {look}."
    hass.data[DRAFT].save_from_assistant(project, revision, summary)
    return {"saved": True, "next": _next(hass, project)}


# ---------- Studio settings by name ----------


def _setting_layout(project: dict[str, Any], screen: str, scope: str) -> dict[str, Any]:
    """Where a setting lives: the main layout for the whole house, the screen for its own values."""
    if scope == "house" or not screen:
        return project
    entry = next((s for s in project.get("screens") or [] if s.get("id") == screen), None)
    if scope == "look" and not (entry and entry.get("ownLook")):
        return project
    return screen_of(project, screen)


def _describe_setting(s: studio_settings.Setting, layout: dict[str, Any] | None) -> dict[str, Any]:
    out: dict[str, Any] = {"name": s.name, "where": s.where, "can_change": s.changeable}
    if s.changeable and layout is not None:
        out["value"] = studio_settings.read(s, layout)
        out["for"] = {"house": "every screen", "look": "the look", "screen": "this screen"}[s.scope]
        if s.kind == "switch":
            out["values"] = "on or off"
        elif s.kind == "choice":
            out["values"] = list(s.choices.values())
        elif s.kind == "size":
            out["values"] = f"{round(s.low * 100)}% to {round(s.high * 100)}%"
        elif s.kind == "number":
            out["values"] = f"{s.low:g} to {s.high:g}"
        elif s.kind == "color":
            out["values"] = "#rrggbb"
    if s.note:
        out["note"] = s.note
    elif not s.changeable:
        out["note"] = f"Tell the user to open it in the studio: {s.where}."
    return out


def find_setting(hass: HomeAssistant, text: str, screen: str) -> dict[str, Any]:
    project, _ = working_project(hass)
    screen_of(project, screen)  # an unknown screen is a clear problem
    found = studio_settings.find(text)
    if not found:
        near = studio_settings.closest(text)
        return {
            "settings": [],
            "did_you_mean": near,
            "next": "No setting has that name. Offer the names in did_you_mean, or ask what it should do."
            if near else "No setting has that name. Ask the user what it should do.",
        }
    return {"settings": [_describe_setting(s, _setting_layout(project, screen, s.scope)) for s in found]}


def change_setting(hass: HomeAssistant, name: str, value: Any, screen: str) -> dict[str, Any]:
    _pro_or_raise(hass)
    s = studio_settings.by_name(name)
    if s is None:
        near = studio_settings.closest(name)
        raise AssistantProblem(f"No setting is called {name}." + (f" Did you mean: {', '.join(near)}?" if near else ""))
    if not s.changeable:
        raise AssistantProblem(f"{s.name} cannot be changed by talking. {s.note or 'Tell the user to open it in the studio: ' + s.where + '.'}")
    project, revision = working_project(hass)
    screen_of(project, screen)
    layout = _setting_layout(project, screen, s.scope)
    try:
        parsed = studio_settings.parse(s, value)
        before = studio_settings.read(s, layout)
        studio_settings.write(s, layout, parsed)
    except studio_settings.SettingProblem as err:
        raise AssistantProblem(str(err)) from err
    now = studio_settings.read(s, layout)
    if now == before:
        return {"saved": False, "name": s.name, "value": now, "where": s.where, "next": f"{s.name} was already {now}. Nothing changed."}
    summary = f"{s.name} is now {now}."
    hass.data[DRAFT].save_from_assistant(project, revision, summary, spot=s.name)
    return {
        "saved": True, "name": s.name, "value": now, "where": s.where,
        "next": "The studio opens this setting and shows it now. " + reach_words(reach(hass.data[DOMAIN].layout, project)),
    }


# ---------- The LLM API ----------


class _Tool(llm.Tool):
    """A Dashboard Studio tool. It runs only for an admin, since it changes the dashboards."""

    integration = DOMAIN
    read_only = True

    def __init__(self) -> None:
        if hasattr(llm, "ToolAnnotations"):
            self.annotations = llm.ToolAnnotations(
                read_only=self.read_only, destructive=False, idempotent=self.read_only, open_world=False
            )

    async def async_call(self, hass: HomeAssistant, tool_input: llm.ToolInput, llm_context: llm.LLMContext) -> Any:
        user_id = llm_context.context.user_id if llm_context.context else None
        user = await hass.auth.async_get_user(user_id) if user_id else None
        if user is None or not user.is_admin:
            return self._result({"error": "Only a Home Assistant administrator can change Dashboard Studio."}, True)
        try:
            data = self.run(hass, tool_input.tool_args)
        except AssistantProblem as err:
            return self._result({"error": str(err)}, True)
        return self._result(data, False)

    @staticmethod
    def _result(data: dict[str, Any], error: bool) -> Any:
        tool_result = getattr(llm, "ToolResult", None)
        return tool_result(data=data, error=error) if tool_result else data

    def run(self, hass: HomeAssistant, args: dict[str, Any]) -> dict[str, Any]:
        raise NotImplementedError


class OverviewTool(_Tool):
    name = "dashboard_overview"
    description = "List the Dashboard Studio screens, their cards and the look. Call this first."

    def run(self, hass, args):
        return overview(hass)


class CardTypesTool(_Tool):
    name = "dashboard_card_types"
    description = "The card types, their settings, the side menu and the looks, with how to place cards."

    def run(self, hass, args):
        return {"guide": CARD_TYPES}


class FindDevicesTool(_Tool):
    name = "dashboard_find_devices"
    description = "Find devices (entities) for cards, by kind (domain such as light, sensor, camera), area or words in the name."
    parameters = vol.Schema(
        {
            vol.Optional("domain"): str,
            vol.Optional("area"): str,
            vol.Optional("text"): str,
            vol.Optional("limit", default=60): vol.All(int, vol.Range(min=1, max=300)),
        }
    )

    def run(self, hass, args):
        return find_devices(hass, args.get("domain"), args.get("area"), args.get("text"), args.get("limit", 60))


class GetScreenTool(_Tool):
    name = "dashboard_get_screen"
    description = 'The whole layout of one screen as JSON. screen "" is the main layout.'
    parameters = vol.Schema({vol.Optional("screen", default=""): str})

    def run(self, hass, args):
        project, _ = working_project(hass)
        layout = copy.deepcopy(screen_of(project, args.get("screen", "")))
        layout.pop("screens", None)
        return {"screen": args.get("screen", ""), "layout": layout}


class SaveScreenTool(_Tool):
    name = "dashboard_save_screen"
    description = (
        "Replace the whole layout of one screen (as from dashboard_get_screen, with your changes) in the studio's "
        "draft. summary is one short sentence for the user about what changed."
    )
    read_only = False
    parameters = vol.Schema(
        {vol.Optional("screen", default=""): str, vol.Required("layout"): dict, vol.Required("summary"): str}
    )

    def run(self, hass, args):
        return save_screen(hass, args.get("screen", ""), args["layout"], args["summary"])


class AddScreenTool(_Tool):
    name = "dashboard_add_screen"
    description = (
        "Give one tablet a layout of its own. width and height are the tablet's screen in pixels (Fire HD 10 is "
        '1280 x 800, Fire 7 is 1024 x 600). copy_from is a screen to start from ("" is the main layout); '
        "without it the screen starts empty."
    )
    read_only = False
    parameters = vol.Schema(
        {
            vol.Required("name"): str,
            vol.Optional("width", default=1280): vol.All(int, vol.Range(min=320, max=3840)),
            vol.Optional("height", default=800): vol.All(int, vol.Range(min=320, max=2160)),
            vol.Optional("copy_from"): str,
        }
    )

    def run(self, hass, args):
        return add_screen(hass, args["name"], args.get("width", 1280), args.get("height", 800), args.get("copy_from"))


class SetScreenLookTool(_Tool):
    name = "dashboard_set_screen_look"
    description = (
        'Set the look of one screen. screen "" sets the house look, which every screen without its own look wears. '
        'For another screen, a look name gives that screen its own look (for example a child\'s room), and look '
        '"house" puts it back on the house look. option is one of the look\'s options.'
    )
    read_only = False
    parameters = vol.Schema(
        {vol.Optional("screen", default=""): str, vol.Required("look"): str, vol.Optional("option"): str}
    )

    def run(self, hass, args):
        return set_screen_look(hass, args.get("screen", ""), args["look"], args.get("option"))


class FindSettingTool(_Tool):
    name = "dashboard_find_setting"
    description = (
        "Find Dashboard Studio's own settings by the name the user says (Morning hello, Screensaver, Text size, "
        "Wake word, Rest and wake…): where each is in the studio, its value now, and what it can be. "
        'screen is the screen whose values to read ("" is the main layout).'
    )
    parameters = vol.Schema({vol.Required("text"): str, vol.Optional("screen", default=""): str})

    def run(self, hass, args):
        return find_setting(hass, args["text"], args.get("screen", ""))


class ChangeSettingTool(_Tool):
    name = "dashboard_change_setting"
    description = (
        "Change one Dashboard Studio setting by its name from dashboard_find_setting. value is on or off for a "
        'switch, one of the choices, a size such as "120%", a number or a color. "default" puts it back. '
        'screen is the screen to change ("" is the main layout); house settings change every screen.'
    )
    read_only = False
    parameters = vol.Schema(
        {vol.Required("name"): str, vol.Required("value"): vol.Any(str, bool, int, float), vol.Optional("screen", default=""): str}
    )

    def run(self, hass, args):
        return change_setting(hass, args["name"], args["value"], args.get("screen", ""))


# ---------- News, for anyone who asks (a voice speaker has no user)

MAX_NEWS = 20
NEWS_PROMPT = (
    "When the person asks for the news, headlines or what is happening, call news_headlines. It reads the news "
    "sources the person chose for spoken news in Dashboard Studio. Read only a few headlines aloud, in a short, "
    "natural way, and name the source. Offer more or a summary of one story when it fits. Always say the news in "
    "the language the person speaks, or the one they ask for: translate every story written in another language."
)
LANGUAGE_NAMES = {"en": "English", "fr": "French", "de": "German", "es": "Spanish", "nl": "Dutch", "ru": "Russian", "uk": "Ukrainian",
                  "it": "Italian", "pt": "Portuguese", "nl": "Dutch", "pl": "Polish", "ro": "Romanian"}


def _age(published: float | None, now: float) -> str:
    if not published:
        return ""
    minutes = max(0, int((now - published) / 60))
    if minutes < 60:
        return f"{minutes} min ago"
    if minutes < 48 * 60:
        return f"{minutes // 60} h ago"
    return f"{minutes // 1440} days ago"


async def news_headlines(
    hass: HomeAssistant, topic: str | None, limit: int, language: str | None = None
) -> dict[str, Any]:
    """The newest stories of the sources marked "Spoken news" in the studio, newest first.

    topic keeps only stories that mention it. language is the one to say them in: a source in another language
    is translated by the assistant. The News card on the screen never changes.
    """
    from .news import language_code, spoken_feeds

    store = hass.data.get(NEWS)
    lang = language_code(language) or "en"
    urls = spoken_feeds(hass)
    if store is None or not urls:
        return {"stories": [], "note": "No news sources are chosen for spoken news. The person can add a News card in Dashboard Studio and mark its sources for spoken news."}
    words = [w for w in re.findall(r"\w+", (topic or "").lower()) if len(w) > 2]
    feeds = await asyncio.gather(*(store.async_feed(u) for u in urls[:30]))
    result = _stories(feeds, words, limit)
    if result["stories"]:
        name = LANGUAGE_NAMES.get(lang, lang)
        result["language"] = lang
        result["note"] = (
            f"Say every story in {name}. Translate the ones written in another language, in your own words. "
            "Keep the names of people, places and sources as they are."
        )
    return result


def _stories(feeds: list[Any], words: list[str], limit: int) -> dict[str, Any]:
    now = time.time()
    stories: list[dict[str, Any]] = []
    sources: list[str] = []
    for f in feeds:
        d = f.data or {}
        # Videos cards use feeds too (YouTube): those are not news to read aloud.
        if d.get("kind") == "video" or not d.get("items"):
            continue
        source = d.get("title") or f.url
        sources.append(source)
        for item in d.get("items", []):
            text = f"{item.get('title', '')} {item.get('summary', '')}".lower()
            if words and not any(w in text for w in words):
                continue
            stories.append({
                "source": source,
                "title": item.get("title", ""),
                "summary": _cut_text(item.get("summary", ""), 240),
                "published": item.get("published") or 0,
            })
    stories.sort(key=lambda s: s["published"], reverse=True)
    out = [{**s, "published": _age(s["published"], now)} for s in stories[:limit]]
    result: dict[str, Any] = {"sources": sources, "stories": out}
    if not out:
        result["note"] = "No stories about that right now." if words else "The feeds have no stories right now."
    return result


def _cut_text(text: str, limit: int) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= limit else text[: limit - 1].rsplit(" ", 1)[0] + "…"


class NewsTool(llm.Tool):
    """The headlines of the News cards. Free, read only, and for anyone: a voice speaker talks without a user."""

    name = "news_headlines"
    description = (
        "The latest news headlines from the sources the person chose for spoken news in Dashboard Studio, newest "
        "first, with source, short summary and age. topic (optional) keeps only stories that mention it. language "
        "(optional, a code such as ru, fr or de) is the language to say the news in: the person's own, or the one "
        "they ask for."
    )
    integration = DOMAIN
    parameters = vol.Schema(
        {
            vol.Optional("topic"): str,
            vol.Optional("limit", default=8): vol.All(int, vol.Range(min=1, max=MAX_NEWS)),
            vol.Optional("language"): str,
        }
    )

    def __init__(self) -> None:
        if hasattr(llm, "ToolAnnotations"):
            self.annotations = llm.ToolAnnotations(read_only=True, destructive=False, idempotent=True, open_world=True)

    async def async_call(self, hass: HomeAssistant, tool_input: llm.ToolInput, llm_context: llm.LLMContext) -> Any:
        args = tool_input.tool_args
        # The language asked for, else the one the person speaks (the voice assistant's language).
        language = args.get("language") or getattr(llm_context, "language", None)
        data = await news_headlines(hass, args.get("topic"), args.get("limit", 8), language)
        return _Tool._result(data, False)


# ---------- The weather forecast, for anyone (Home Assistant's Assist only knows the weather right now)

WEATHER_PROMPT = (
    "For the weather later today, tomorrow or this week, call weather_forecast. Answer in one or two short "
    "sentences: the conditions, the high and low, and rain or snow when it is likely."
)


def _forecast_entity(hass: HomeAssistant, entity: str | None) -> str | None:
    """The weather the person means: the one named, the one on the dashboards, or the first one."""
    ids = hass.states.async_entity_ids("weather")
    if entity:
        if entity in ids:
            return entity
        want = entity.lower()
        for eid in ids:
            state = hass.states.get(eid)
            name = str(state.attributes.get("friendly_name", "")) if state else ""
            if want in eid or (name and want in name.lower()):
                return eid
    store = hass.data.get(DOMAIN)
    layout = json.dumps(getattr(store, "data", {}).get("layout") or {}) if store is not None else ""
    for eid in ids:
        if f'"{eid}"' in layout:
            return eid
    return ids[0] if ids else None


async def weather_forecast(hass: HomeAssistant, entity: str | None, kind: str) -> dict[str, Any]:
    eid = _forecast_entity(hass, entity)
    if eid is None:
        return {"error": "There is no weather in Home Assistant. The person can add one, for example Met.no."}
    state = hass.states.get(eid)
    attrs = state.attributes if state else {}
    now = {
        "condition": state.state if state else None,
        "temperature": attrs.get("temperature"),
        "humidity": attrs.get("humidity"),
        "wind_speed": attrs.get("wind_speed"),
    }
    units = {"temperature": attrs.get("temperature_unit"), "wind_speed": attrs.get("wind_speed_unit"),
             "precipitation": attrs.get("precipitation_unit")}
    keep = ("datetime", "condition", "temperature", "templow", "precipitation_probability", "precipitation",
            "wind_speed", "is_daytime")
    try:
        response = await hass.services.async_call(
            "weather", "get_forecasts", {"entity_id": eid, "type": kind}, blocking=True, return_response=True
        )
        items = ((response or {}).get(eid) or {}).get("forecast") or []
    except Exception as err:  # noqa: BLE001 - a weather that has no such forecast type
        return {"weather": eid, "now": now, "units": units, "forecast": [], "note": f"No {kind} forecast: {err}"}
    limit = 24 if kind == "hourly" else 14
    forecast = [{k: f[k] for k in keep if f.get(k) is not None} for f in items[:limit]]
    return {"weather": eid, "name": attrs.get("friendly_name", eid), "now": now, "units": units, "type": kind,
            "forecast": forecast}


class WeatherTool(llm.Tool):
    """The forecast, read only and for anyone. Assist's own weather intent only tells the weather right now."""

    name = "weather_forecast"
    description = (
        "The weather forecast: daily (the next days, with high and low) or hourly (the next 24 hours), plus the "
        "weather now. weather (optional) is a weather entity id or name; without it, the one on the dashboards."
    )
    integration = DOMAIN
    parameters = vol.Schema(
        {vol.Optional("weather"): str, vol.Optional("type", default="daily"): vol.In(["daily", "hourly", "twice_daily"])}
    )

    def __init__(self) -> None:
        if hasattr(llm, "ToolAnnotations"):
            self.annotations = llm.ToolAnnotations(read_only=True, destructive=False, idempotent=True, open_world=False)

    async def async_call(self, hass: HomeAssistant, tool_input: llm.ToolInput, llm_context: llm.LLMContext) -> Any:
        args = tool_input.tool_args
        return _Tool._result(await weather_forecast(hass, args.get("weather"), args.get("type", "daily")), False)


# ---------- History: what a device did earlier ("how cold was it last night?", "when did the door open?")

HISTORY_PROMPT = (
    "For temperatures, air quality, energy or batteries now, call home_readings. "
    "For the past (earlier today, last night, this week), call entity_history with the device's name. Readings "
    "are open; private devices (doors, locks, people, cameras) only when the person shares them with Assist."
)
MAX_HOURS = 24 * 7


def _exposed(hass: HomeAssistant, assistant: str | None, entity_id: str) -> bool:
    try:
        from homeassistant.components.homeassistant.exposed_entities import async_should_expose
    except ImportError:  # pragma: no cover - every Home Assistant with Assist has it
        return False
    return async_should_expose(hass, assistant or "conversation", entity_id)


# Readings that say nothing private about the people at home: the weather, the air, energy, batteries.
# They are open to the AI even when nobody shared them. Doors, locks, cameras, motion, presence and anything
# else stay behind the person's own Expose choices.
SAFE_DOMAINS = {"weather", "sun"}
SAFE_CLASSES = {
    "temperature", "humidity", "pressure", "atmospheric_pressure", "illuminance", "irradiance",
    "pm1", "pm10", "pm25", "co2", "carbon_dioxide", "aqi", "volatile_organic_compounds",
    "volatile_organic_compounds_parts", "nitrogen_dioxide", "ozone", "sulphur_dioxide",
    "wind_speed", "wind_direction", "precipitation", "precipitation_intensity", "uv_index",
    "energy", "power", "gas", "water", "battery", "voltage", "current", "power_factor", "apparent_power",
    "reactive_power", "energy_storage", "volume_storage", "moisture",
}


# The words people use for a kind of reading.
KIND_WORDS = {
    "co2": {"carbon_dioxide", "co2"},
    "air": {"carbon_dioxide", "co2", "pm1", "pm10", "pm25", "aqi", "volatile_organic_compounds", "nitrogen_dioxide", "ozone"},
    "air_quality": {"carbon_dioxide", "co2", "pm1", "pm10", "pm25", "aqi", "volatile_organic_compounds", "nitrogen_dioxide", "ozone"},
    "pm25": {"pm25"},
    "voc": {"volatile_organic_compounds"},
    "temp": {"temperature"},
    "electricity": {"energy", "power"},
    "rain": {"precipitation"},
    "wind": {"wind_speed", "wind_direction"},
    "light": {"illuminance"},
}


def _safe(hass: HomeAssistant, entity_id: str) -> bool:
    domain = entity_id.split(".", 1)[0]
    if domain in SAFE_DOMAINS:
        return True
    if domain != "sensor":
        return False
    state = hass.states.get(entity_id)
    return bool(state and state.attributes.get("device_class") in SAFE_CLASSES)


def _allowed(hass: HomeAssistant, assistant: str | None, entity_id: str) -> bool:
    return _safe(hass, entity_id) or _exposed(hass, assistant, entity_id)


def _find_exposed(hass: HomeAssistant, assistant: str | None, name: str) -> list[str]:
    """The shared devices a name means: an entity id, or words of its name ("living room temperature")."""
    want = " ".join(re.findall(r"\w+", name.lower()))
    found: list[tuple[int, str]] = []
    for state in hass.states.async_all():
        eid = state.entity_id
        if not _allowed(hass, assistant, eid):
            continue
        label = " ".join(re.findall(r"\w+", str(state.attributes.get("friendly_name", "")).lower()))
        if eid == name or label == want:
            found.append((0, eid))
        elif want and want in label:
            found.append((1, eid))
        elif want and all(w in label or w in eid for w in want.split()):
            found.append((2, eid))
    found.sort()
    return [eid for _rank, eid in found]


async def entity_history(hass: HomeAssistant, assistant: str | None, name: str, hours: float) -> dict[str, Any]:
    from datetime import timedelta

    from homeassistant.util import dt as dt_util

    matches = _find_exposed(hass, assistant, name)
    if not matches:
        return {"error": f"No device matches {name}, or it is private. The person can share it with Assist in Settings, Voice assistants, Expose."}
    eid = matches[0]
    try:
        from homeassistant.components.recorder import get_instance, history
    except ImportError:
        return {"error": "Home Assistant does not record history (the Recorder is off)."}
    end = dt_util.utcnow()
    start = end - timedelta(hours=min(max(hours, 0.1), MAX_HOURS))
    states = await get_instance(hass).async_add_executor_job(
        lambda: history.state_changes_during_period(hass, start, end, eid, no_attributes=True)
    )
    rows = [st for st in states.get(eid, []) if st.state not in ("unknown", "unavailable")]
    state = hass.states.get(eid)
    unit = state.attributes.get("unit_of_measurement") if state else None
    out: dict[str, Any] = {"entity": eid, "name": state.name if state else eid, "hours": round((end - start).total_seconds() / 3600, 1),
                           "now": state.state if state else None, "unit": unit}
    if len(matches) > 1:
        out["others"] = matches[1:6]
    if not rows:
        out["note"] = "Nothing recorded in that time. Home Assistant may not record this device."
        return out
    local = lambda st: dt_util.as_local(st.last_changed).strftime("%a %H:%M")  # noqa: E731
    numbers = []
    for st in rows:
        try:
            numbers.append((float(st.state), st))
        except ValueError:
            numbers = []
            break
    if numbers:
        low = min(numbers, key=lambda x: x[0])
        high = max(numbers, key=lambda x: x[0])
        out.update(low={"value": low[0], "at": local(low[1])}, high={"value": high[0], "at": local(high[1])},
                   average=round(sum(v for v, _ in numbers) / len(numbers), 1), first=numbers[0][0])
        return out
    # On and off, open and closed: each change with its time, newest first.
    out["changes"] = [{"state": st.state, "at": local(st)} for st in reversed(rows[-30:])]
    return out


def home_readings(hass: HomeAssistant, assistant: str | None, kind: str | None, area: str | None) -> dict[str, Any]:
    """The readings now: temperatures, air, energy, batteries. Safe ones always, others when shared."""
    from homeassistant.helpers import area_registry as ar
    from homeassistant.helpers import device_registry as dr
    from homeassistant.helpers import entity_registry as er

    ents, devs, areas = er.async_get(hass), dr.async_get(hass), ar.async_get(hass)

    def area_of(eid: str) -> str:
        entry = ents.async_get(eid)
        area_id = entry.area_id if entry else None
        if not area_id and entry and entry.device_id:
            device = devs.async_get(entry.device_id)
            area_id = device.area_id if device else None
        found = areas.async_get_area(area_id) if area_id else None
        return found.name if found else ""

    want_kind = (kind or "").lower().replace(" ", "_").replace(".", "")
    kinds = KIND_WORDS.get(want_kind, {want_kind} if want_kind else set())
    want_area = (area or "").lower()
    rows = []
    for state in hass.states.async_all("sensor"):
        dc = state.attributes.get("device_class")
        if dc not in SAFE_CLASSES or state.state in ("unknown", "unavailable"):
            continue
        if kinds and not any(k in str(dc) for k in kinds):
            continue
        where = area_of(state.entity_id)
        if want_area and want_area not in where.lower() and want_area not in state.name.lower():
            continue
        rows.append({"name": state.name, "kind": dc, "value": state.state,
                     "unit": state.attributes.get("unit_of_measurement"), "area": where})
    rows.sort(key=lambda r: (r["area"] == "", r["area"], r["kind"], r["name"]))
    out: dict[str, Any] = {"readings": rows[:60], "more": max(0, len(rows) - 60)}
    # Energy without a meter: the week's guess, when asked about energy (never who was away).
    from .energy import ENERGY  # noqa: PLC0415

    guess = getattr(hass.data.get(ENERGY), "state", None)
    if guess and guess.get("ready") and (not kinds or kinds & {"energy", "power"}):
        def label(g: dict[str, Any]) -> str:
            if g["kind"] == "lights":
                return f"{g['area']} lights" if g.get("area") else "Lights"
            if g["kind"] == "climate":
                return "Heating and cooling"
            s = hass.states.get(g["ids"][0]) if g.get("ids") else None
            return s.name if s else g["ids"][0]

        out["energy_last_7_days_estimate"] = {
            "about_kwh": round(guess["kwh"]), "about_cost": round(guess["cost"]) if guess.get("cost") else None,
            "currency": guess.get("currency"), "used_most": [label(g) for g in guess.get("groups", [])[:3]],
            "note": "A guess from each device's on and off times, not a meter. Say 'about'.",
        }
    return out


class ReadingsTool(llm.Tool):
    """Readings that are not private, open to anyone: the person does not need to share each one first."""

    name = "home_readings"
    description = (
        "The readings at home now: temperature, humidity, air quality (CO2, PM2.5), energy and power, batteries, "
        "rain and wind. kind (optional) is one of these, such as temperature, co2, power or battery. area "
        "(optional) is a room."
    )
    integration = DOMAIN
    parameters = vol.Schema({vol.Optional("kind"): str, vol.Optional("area"): str})

    def __init__(self) -> None:
        if hasattr(llm, "ToolAnnotations"):
            self.annotations = llm.ToolAnnotations(read_only=True, destructive=False, idempotent=True, open_world=False)

    async def async_call(self, hass: HomeAssistant, tool_input: llm.ToolInput, llm_context: llm.LLMContext) -> Any:
        args = tool_input.tool_args
        return _Tool._result(home_readings(hass, llm_context.assistant, args.get("kind"), args.get("area")), False)


class HistoryTool(llm.Tool):
    """What a shared device did earlier. Read only; only devices shared with Assist."""

    name = "entity_history"
    description = (
        "The history of one device (readings such as temperature or energy, or a device the person shares with "
        "Assist): for numbers (temperature, energy…) the low, "
        "high and average with times; for others (doors, lights, people) each change with its time. name is the "
        "device's name or entity id. hours is how far back, at most 168."
    )
    integration = DOMAIN
    parameters = vol.Schema({vol.Required("name"): str, vol.Optional("hours", default=24): vol.Coerce(float)})

    def __init__(self) -> None:
        if hasattr(llm, "ToolAnnotations"):
            self.annotations = llm.ToolAnnotations(read_only=True, destructive=False, idempotent=True, open_world=False)

    async def async_call(self, hass: HomeAssistant, tool_input: llm.ToolInput, llm_context: llm.LLMContext) -> Any:
        args = tool_input.tool_args
        data = await entity_history(hass, llm_context.assistant, args["name"], args.get("hours", 24))
        return _Tool._result(data, False)


# ---------- Chart design mode: "show me..." opens a chart over the screen; "keep it" puts it on the screen

SHOW_CHART_PROMPT = """Charts to look at ("show me the kitchen temperature this week", "chart inside against outside"):
call dashboard_show_chart. The screen that asked opens the chart full size over the dashboard, and nothing on the
dashboard changes. Follow-ups change that chart ("make it bars", "add outside", "last month"): call
dashboard_show_chart again with all its settings and the change. Answer in one short sentence, such as: Here it is.
Say keep it to put it on this screen. Only when the user then says keep it, add it or save it does the chart go on
the dashboard: put a graph card with the same settings on the screen they look at (dashboard_save_screen), and say
it is on this screen now. Saying "add a chart" or "put a chart on the screen" adds it straight away."""


def show_chart(hass: HomeAssistant, args: dict[str, Any]) -> dict[str, Any]:
    """Checks a chart to show over the screen, the same way as a graph card. Changes nothing."""
    entity = str(args.get("entity") or "")
    if hass.states.get(entity) is None:
        return {"error": f"{entity!r} does not exist. Name a real sensor."}
    card: dict[str, Any] = {"type": "graph", "entity": entity, "hours": args.get("hours", 24)}
    if args.get("name"):
        card["name"] = str(args["name"])
    if isinstance(args.get("chart"), dict) and args["chart"]:
        card["chart"] = args["chart"]
    problems = check_chart(card, lambda e: hass.states.get(str(e)) is not None)
    if problems:
        return {"error": " ".join(problems)}
    return {"chart_card": card, "next": "The screen shows this chart now. The dashboard is unchanged until they say keep it."}


class ShowChartTool(llm.Tool):
    """Shows a chart over the screen that asked (chart design mode). Read only, so every person may use it."""

    name = "dashboard_show_chart"
    description = (
        "Show a chart full size over the screen the person talks to, without changing the dashboard. entity is the "
        "main sensor, hours how far back (6, 24, 48, 168, 720, 2160 or 8760), name a short title, chart the Charts "
        "tile settings (kind, also, lanes, combine, group, pick, goals, ghost, comfort, color, daily, future, marks)."
    )
    integration = DOMAIN
    parameters = vol.Schema(
        {
            vol.Required("entity"): str,
            vol.Optional("hours", default=24): vol.All(vol.Coerce(int), vol.Range(min=1, max=8760)),
            vol.Optional("name"): str,
            vol.Optional("chart"): dict,
        }
    )

    def __init__(self) -> None:
        if hasattr(llm, "ToolAnnotations"):
            self.annotations = llm.ToolAnnotations(read_only=True, destructive=False, idempotent=True, open_world=False)

    async def async_call(self, hass: HomeAssistant, tool_input: llm.ToolInput, llm_context: llm.LLMContext) -> Any:
        data = show_chart(hass, tool_input.tool_args)
        return _Tool._result(data, "error" in data)


# ---------- The day at a glance, by voice ("Anything I should know?"), the same answers as the Today card

BRIEFING_PROMPT = (
    "When someone asks what they should know, what their day looks like, or whether they need an umbrella or a "
    "jacket, call day_briefing. Answer in two or three short sentences, most useful first: rain or snow with "
    "the times, what to wear, the high and low, the next events, and anything left open."
)
OPEN_CLASSES = {"door", "garage_door", "window", "opening"}


def screen_private_calendars(hass: HomeAssistant, device_id: str | None) -> set[str]:
    """The calendars the asking screen shows only as Busy (its layout's privateCalendars). A speaker or a phone: none."""
    shown = shown_screen(hass, device_id)
    if shown is None:
        return set()
    layout = next((lay for sid, _name, lay in _layout_screens(hass) if sid == shown[0]), None)
    return {str(c) for c in (layout or {}).get("privateCalendars") or []}


async def day_briefing(hass: HomeAssistant, assistant: str | None, device_id: str | None = None) -> dict[str, Any]:
    """The weather now and for the rest of the day, today's events, and what is open (only shared doors).
    A calendar the asking screen keeps private gives only "Busy" and the time, as that screen shows it."""
    from homeassistant.util import dt as dt_util

    now = dt_util.now()
    out: dict[str, Any] = {"now": now.strftime("%A %H:%M")}
    eid = _forecast_entity(hass, None)
    if eid:
        state = hass.states.get(eid)
        attrs = state.attributes if state else {}
        out["weather_now"] = {"condition": state.state if state else None, "temperature": attrs.get("temperature"),
                              "feels_like": attrs.get("apparent_temperature"), "unit": attrs.get("temperature_unit")}
        daily = await weather_forecast(hass, eid, "daily")
        today = next(iter(daily.get("forecast") or []), None)
        if today:
            out["today"] = {k: today.get(k) for k in ("condition", "temperature", "templow", "precipitation_probability")}
        hourly = await weather_forecast(hass, eid, "hourly")
        rain = [f["datetime"] for f in (hourly.get("forecast") or [])[:16]
                if (f.get("precipitation_probability") or 0) >= 50 or (f.get("precipitation") or 0) >= 0.3]
        temps = [f["temperature"] for f in (hourly.get("forecast") or [])[:16] if f.get("temperature") is not None]
        out["next_hours"] = {"rain_hours": rain, "coldest": min(temps) if temps else None,
                             "warmest": max(temps) if temps else None}
    # Today's events from every calendar.
    calendars = hass.states.async_entity_ids("calendar")
    if calendars:
        end = now.replace(hour=23, minute=59, second=59)
        try:
            resp = await hass.services.async_call(
                "calendar", "get_events",
                {"entity_id": calendars, "start_date_time": now.isoformat(), "end_date_time": end.isoformat()},
                blocking=True, return_response=True,
            )
            private = screen_private_calendars(hass, device_id)
            # Bins that are out already are not said again (bins.py).
            bins = hass.data.get("hadash_bins")
            events = [
                {"what": "Busy", "start": e.get("start"), "calendar": "private"} if cal in private
                else {"what": e.get("summary"), "start": e.get("start"), "calendar": cal}
                for cal, data in (resp or {}).items() for e in (data or {}).get("events", [])
                if not (bins and bins.is_out(max(str(e.get("start") or "")[:10], now.date().isoformat()), str(e.get("summary") or "")))
            ]
            out["events_today"] = sorted(events, key=lambda e: str(e["start"]))[:8]
        except Exception:  # noqa: BLE001 - a calendar that does not answer
            pass
    # Open doors and windows, and unlocked locks: private, so only the ones shared with Assist.
    left_open = []
    for state in hass.states.async_all(("binary_sensor", "cover", "lock")):
        dc = state.attributes.get("device_class")
        is_open = (state.domain == "binary_sensor" and dc in OPEN_CLASSES and state.state == "on") or (
            state.domain == "cover" and dc in {"garage", "door", "gate", "window"} and state.state == "open") or (
            state.domain == "lock" and state.state in {"unlocked", "open"})
        if is_open and _exposed(hass, assistant, state.entity_id):
            left_open.append(state.name)
    out["left_open"] = left_open[:10]
    return out


class BriefingTool(llm.Tool):
    """The day at a glance, read only and for anyone; doors and locks only when shared with Assist."""

    name = "day_briefing"
    description = (
        "What to know today: the weather now and how it feels, today's high and low, rain in the next hours, "
        "today's calendar events, and doors, windows or locks left open."
    )
    integration = DOMAIN
    parameters = vol.Schema({})

    def __init__(self) -> None:
        if hasattr(llm, "ToolAnnotations"):
            self.annotations = llm.ToolAnnotations(read_only=True, destructive=False, idempotent=True, open_world=False)

    async def async_call(self, hass: HomeAssistant, tool_input: llm.ToolInput, llm_context: llm.LLMContext) -> Any:
        return _Tool._result(await day_briefing(hass, llm_context.assistant, llm_context.device_id), False)


async def _is_admin(hass: HomeAssistant, llm_context: llm.LLMContext) -> bool:
    user_id = llm_context.context.user_id if llm_context.context else None
    user = await hass.auth.async_get_user(user_id) if user_id else None
    return bool(user and user.is_admin)


SPEAKER_PROMPT = (
    "The person talking to this wall tablet is probably {name}. When they say my or me (my calendar, my phone, "
    "remind me), they mean {name}'s. Use their first name now and then, never in every answer. If something "
    "they ask clearly belongs to someone else, ask who is talking."
)


TABLET_PROMPT = (
    "You are talking through the wall tablet {name}{where}. When the person says here or this room, they mean "
    "{room}."
)


def _tablet_prompt(hass: HomeAssistant, llm_context: llm.LLMContext) -> str | None:
    from .satellite import tablet_of

    device_id = getattr(llm_context, "device_id", None)
    tablet = tablet_of(hass, device_id)
    if tablet is None:
        return None
    device = dr.async_get(hass).async_get(device_id) if device_id else None
    area = ar.async_get(hass).async_get_area(device.area_id) if device and device.area_id else None
    name = (device.name_by_user or device.name) if device else tablet.name
    if area is None:
        return f"You are talking through the wall tablet {name}."
    return TABLET_PROMPT.format(name=name, where=f", in the {area.name}", room=f"the {area.name}")


SCREEN_PROMPT = (
    'The screen the person looks at shows the Dashboard Studio screen "{name}". {cards}{menu}When the person '
    "says on the screen, on the dashboard, this card, or names something they can see, they mean what this screen "
    "shows. While you listen and answer, your voice look may cover the whole screen: the cards are still there "
    "behind it."
)
EARS_PROMPT = (
    "The person talks to the tablet {tablet} next to this TV, but they look at the TV. Everything they see is on "
    "the TV's screen, not on the tablet's."
)
MAX_PROMPT_CARDS = 40


def _shown_label(hass: HomeAssistant, item: dict[str, Any]) -> str:
    """One card or menu item as the person sees it, with its devices and what they show now."""
    label = str(item.get("name") or item.get("label") or "")
    if item.get("type") == "room":
        label = label or str(item.get("area") or "")
    entities = [item["entity"]] if isinstance(item.get("entity"), str) else []
    entities += [e for e in item.get("entities") or [] if isinstance(e, str)][:4]
    shown = []
    for entity_id in entities[:4]:
        state = hass.states.get(entity_id)
        if state is None:
            continue
        label = label or str(state.attributes.get("friendly_name") or entity_id)
        unit = state.attributes.get("unit_of_measurement")
        shown.append(f"{entity_id} is {state.state}{' ' + unit if unit else ''}")
    kind = str(item.get("type") or "card")
    text = f"{label[:60]} ({kind} card)" if label else f"a {kind} card"
    return f"{text}: {', '.join(shown)}" if shown else text


def screen_prompt(hass: HomeAssistant, screen: str) -> str:
    """What one screen shows, from the published layout (what the tablets show, not the studio's draft)."""
    store: LayoutStore = hass.data[DOMAIN]
    project = store.layout or _default_project()
    entry = next((x for x in project.get("screens") or [] if x.get("id") == screen), None) if screen else None
    layout = (entry.get("layout") or {}) if entry else project
    name = str((entry.get("name") or screen) if entry else project.get("title") or "Home")
    widgets = sorted(
        (w for w in layout.get("widgets") or [] if isinstance(w, dict) and not w.get("hidden")),
        key=lambda w: (w.get("y") or 0, w.get("x") or 0),
    )
    cards = [_shown_label(hass, w) for w in widgets[:MAX_PROMPT_CARDS]]
    menu = [
        _shown_label(hass, m)
        for m in [*(layout.get("menu") or []), *(layout.get("menuSide") or [])]
        if isinstance(m, dict) and not m.get("hidden")
    ]
    return SCREEN_PROMPT.format(
        name=name,
        cards=f"Its cards, from the top: {'; '.join(cards)}. " if cards else "",
        menu=f"Its menu: {'; '.join(menu)}. " if menu else "",
    )


def shown_screen(hass: HomeAssistant, device_id: str | None) -> tuple[str, int] | None:
    """The screen a wall tablet or TV shows now (its id, "" for the main one), and its page's websocket."""
    from .satellite import tablet_of
    from .voice import VOICE

    from .ears import EARS
    from .studio_tv import KEY as STUDIO_TVS

    # Studio TV asked on the TV itself (Ask): the screen its page shows.
    studio = hass.data.get(STUDIO_TVS)
    if studio is not None and device_id and (asked := studio.connection_of_device(device_id)):
        voice = hass.data.get(VOICE)
        shown = next((w for w in reversed(list(voice.walls.values())) if w.connection == asked), None) if voice else None
        return (shown.screen, asked) if shown else None
    tablet = tablet_of(hass, device_id)
    if tablet is None:
        return None
    # The tablet heard the wake word for a TV that runs the talk itself (Studio TV): the TV's screen.
    ears = hass.data.get(EARS)
    talking = ears.talking_tv(tablet.id) if ears else None
    if talking is not None and talking.connection:
        return talking.screen, talking.connection
    if not tablet.connected or not tablet.connection:
        return None
    voice = hass.data.get(VOICE)
    wall = next((w for w in reversed(list(voice.walls.values())) if w.connection == tablet.connection), None) if voice else None
    if wall is not None:
        return wall.screen, tablet.connection
    # A TV that listens with a tablet also said which screen it shows (an older page may have lost the other way
    # after a Home Assistant restart).
    tv = next((tv for (c, _t), tv in ears.by_connection.items() if c == tablet.connection), None) if ears else None
    return (tv.screen, tablet.connection) if tv else None


def _screen_prompt(hass: HomeAssistant, llm_context: llm.LLMContext) -> str | None:
    """The screen the person looks at while they talk, and for a TV, the tablet that hears for it."""
    from .ears import EARS
    from .satellite import tablet_of

    device_id = getattr(llm_context, "device_id", None)
    shown = shown_screen(hass, device_id)
    if shown is None:
        return None
    screen, connection = shown
    prompt = screen_prompt(hass, screen)
    ears = hass.data.get(EARS)
    # Asked on Studio TV itself (typed or dictated with the remote): no tablet in between.
    if ears is not None and tablet_of(hass, device_id) is not None:
        # A TV whose microphone is a tablet: say so, so the tablet's own screen is not mistaken for the TV's.
        heard_by = next((t for (c, t), tv in ears.by_connection.items() if c == connection and tv.visible), None)
        side = ears.tablets.get(heard_by) if heard_by else None
        if side is not None:
            prompt = f"{EARS_PROMPT.format(tablet=side.name or 'near the TV')}\n\n{prompt}"
    return prompt


# ---------- Videos: play one from a Videos card, on the screen the person looks at (Pro, like Send to screen)

VIDEO_PROMPT = (
    "When the person asks to play or watch a video, a channel or something from the Videos card: "
    "1. By its place (the first, third or last video, the featured, main or top video): call play_video with "
    "number only. 1 is the big video at the top (the featured, main or top video), 2 the first row under it, and "
    "so on, so the third video is number 3. The screen itself then plays what it shows at that place now. "
    "2. By its name, channel or topic: call screen_videos now, pick the video they mean (the newest one of a "
    "channel when they name only the channel), then call play_video with its id. "
    "The card changes during the day: never use a video id or a list from earlier in the talk. "
    "It plays on the screen they look at, unless they name another screen. Say only "
    "a few words about it, since the video starts at once."
)
MAX_VIDEOS = 30


def _layout_screens(hass: HomeAssistant) -> list[tuple[str, str, dict[str, Any]]]:
    """Every screen of the published layout: (id, name, layout). The main one first, with id ""."""
    store: LayoutStore = hass.data[DOMAIN]
    project = store.layout or _default_project()
    found = [("", str(project.get("title") or "Home"), project)]
    for s in project.get("screens") or []:
        if isinstance(s, dict) and s.get("id"):
            found.append((str(s["id"]), str(s.get("name") or s["id"]), s.get("layout") or {}))
    return found


# The same as the Videos card (renderer/src/lib/news.svelte.ts, mergeStories): each channel gives a share of
# the list, so the numbers the assistant uses are the places the person sees on the card.
PER_FEED = 6
MAX_STORIES = 24


def _video_cards(layout: dict[str, Any]) -> list[tuple[str, list[str]]]:
    """The Videos cards of one screen, from the top: (name, feed addresses)."""
    cards = []
    widgets = sorted(
        (w for w in layout.get("widgets") or [] if isinstance(w, dict) and w.get("type") == "video" and not w.get("hidden")),
        key=lambda w: (w.get("y") or 0, w.get("x") or 0),
    )
    for w in widgets:
        urls = [f["url"] for f in w.get("feeds") or [] if isinstance(f, dict) and isinstance(f.get("url"), str)]
        if urls:
            cards.append((str(w.get("name") or "Videos"), list(dict.fromkeys(urls))))
    return cards


async def screen_videos(hass: HomeAssistant, device_id: str | None, topic: str | None, limit: int) -> dict[str, Any]:
    """The videos of the Videos cards on the screen the person looks at, in the card's order (newest first), each
    with its place on the card. When that screen has no Videos card, the ones of every screen."""
    from .send import video_from

    store = hass.data.get(NEWS)
    screens = _layout_screens(hass)
    shown = shown_screen(hass, device_id)
    here = next((s for s in screens if shown and s[0] == shown[0]), None)
    cards = _video_cards(here[2]) if here else []
    if not cards:
        cards = [c for s in screens for c in _video_cards(s[2])]
    if store is None or not cards:
        return {"videos": [], "note": "There is no Videos card. The person can add one in Dashboard Studio."}
    words = [w for w in re.findall(r"\w+", (topic or "").lower()) if len(w) > 2]
    now = time.time()
    videos: list[dict[str, Any]] = []
    for name, urls in cards[:4]:
        feeds = await asyncio.gather(*(store.async_feed(u) for u in urls[:30]))
        per = max(PER_FEED, -(-MAX_STORIES // max(1, len(urls))))
        merged: list[dict[str, Any]] = []
        for f in feeds:
            d = f.data or {}
            channel = str(d.get("title") or "YouTube")
            mine = []
            for item in d.get("items") or []:
                found = video_from(str(item.get("link") or ""))
                # Shorts are not on the Videos card either.
                if found and "/shorts/" not in str(item.get("link")):
                    mine.append({"id": found["id"], "title": str(item.get("title") or ""), "channel": channel,
                                 "published": item.get("published") or 0})
            merged += mine[:per]
        merged.sort(key=lambda v: v["published"], reverse=True)
        for number, v in enumerate(merged[:MAX_STORIES], 1):
            if words and not any(w in f"{v['title']} {v['channel']}".lower() for w in words):
                continue
            videos.append({"card": name, "number": number, **v, "published": _age(v["published"], now)})
    result: dict[str, Any] = {"screen": here[1] if here else None, "videos": videos[:limit]}
    if not videos:
        result["note"] = "No video about that right now." if words else "The channels have no videos right now."
    return result


async def play_video(
    hass: HomeAssistant, device_id: str | None, video_id: str | None, screen: str | None,
    number: int | None = None, card: str | None = None,
) -> dict[str, Any]:
    """Plays a YouTube video on a screen: the one named, else the one the person looks at. By its place on the
    Videos card (number), the screen itself plays what it shows there now, so it is never an older list."""
    from .send import SEND, VIDEO_ID
    from .voice import VOICE

    screens = _layout_screens(hass)
    shown = shown_screen(hass, device_id)
    sender = hass.data.get(SEND)
    if sender is None:
        return {"error": "Playing videos is not ready yet."}
    if number is not None:
        voice = hass.data.get(VOICE)
        walls = [w for w in voice.walls.values() if shown and w.connection == shown[1]] if voice else []
        if walls and not screen:
            command: dict[str, Any] = {"action": "video_place", "number": number}
            if card:
                command["card"] = card
            said = await sender._deliver_command(voice, walls, command)  # noqa: SLF001
            if said:
                return {"result": said}
        # No screen answered (an older page, or another screen was named): the list is read now, and that video plays.
        listed = await screen_videos(hass, device_id, None, MAX_VIDEOS)
        found = next((v for v in listed["videos"] if v["number"] == number and (not card or v["card"].lower() == card.lower())), None)
        if found is None:
            return {"error": f"The Videos card has no video number {number}."}
        video_id = found["id"]
    if not VIDEO_ID.match(video_id or ""):
        return {"error": "Use a video id from screen_videos, or a number."}
    if screen:
        where = screen
    elif shown is not None:
        where = next((name for sid, name, _ in screens if sid == shown[0]), "")
    else:
        where = ""
    said = await sender.send(where, f"https://www.youtube.com/watch?v={video_id}")
    return {"result": said}


NOW_PROMPT = (
    "Short memory of this screen, so that short follow-ups make sense (\"send it\", \"the other one\", \"do that "
    "again\", \"and the bedroom?\", \"what did I just ask?\"). {doing}{recent}Use it only when the person's words "
    "follow on from it: never bring up older talk by yourself, and a new question is just a new question."
)
MAX_NOW_WORDS = 160


def _ago(seconds: float) -> str:
    minutes = round(seconds / 60)
    return "just now" if minutes < 1 else "1 minute ago" if minutes == 1 else f"{minutes} minutes ago"


def now_prompt(hass: HomeAssistant, connection: int | None) -> str | None:
    """What a screen is doing now and what was said there lately (voice.py ws_now), for the next answer."""
    from .voice import VOICE

    voice = hass.data.get(VOICE)
    found = voice.now.get(connection) if voice and connection else None
    fresh = found.fresh() if found else None
    if fresh is None:
        return None
    now = time.time()
    doing = f"Now: {' '.join(fresh.doing)} " if fresh.doing else ""
    turns = [
        f'{_ago(now - at)} the person said "{heard[:MAX_NOW_WORDS]}"'
        + (f' and the answer was "{answer[:MAX_NOW_WORDS]}"' if answer else "")
        for at, heard, answer in fresh.turns
    ]
    recent = f"Said here before, oldest first: {'; '.join(turns)}. " if turns else ""
    return NOW_PROMPT.format(doing=doing, recent=recent)


def _now_prompt(hass: HomeAssistant, llm_context: llm.LLMContext) -> str | None:
    shown = shown_screen(hass, getattr(llm_context, "device_id", None))
    return now_prompt(hass, shown[1]) if shown else None


WATCHING_PROMPT = (
    'A video plays on this screen now: "{title}". Keep every answer to one short sentence, so the video can go '
    "on; give more only when the person asks for it. To work the video (pause, resume, stop, next, previous, "
    "skip, louder, quieter, full screen, autoplay, captions), call video_control and say nothing more than a word or two."
)
VIDEO_ACTIONS = ["pause", "resume", "stop", "next", "previous", "restart", "skip", "louder", "quieter", "mute", "unmute",
                 "full_screen", "exit_full_screen", "autoplay_on", "autoplay_off", "captions_on", "captions_off"]


def _watching_prompt(hass: HomeAssistant, llm_context: llm.LLMContext) -> str | None:
    from .satellite import tablet_of

    tablet = tablet_of(hass, getattr(llm_context, "device_id", None))
    if tablet is None or not tablet.connected or not tablet.watching:
        return None
    return WATCHING_PROMPT.format(title=tablet.watching.replace('"', "'"))


async def video_control(hass: HomeAssistant, device_id: str | None, action: str, seconds: int | None) -> dict[str, Any]:
    """Works the video on the screen the person looks at: the page does it and says how it went."""
    from .send import SEND
    from .voice import VOICE

    shown = shown_screen(hass, device_id)
    voice = hass.data.get(VOICE)
    sender = hass.data.get(SEND)
    walls = [w for w in voice.walls.values() if shown and w.connection == shown[1]] if voice else []
    if not walls or sender is None:
        return {"error": "This device shows no screen that can play a video."}
    command: dict[str, Any] = {"action": "player", "do": action}
    if action == "skip":
        command["seconds"] = seconds if seconds else 30
    said = await sender._deliver_command(voice, walls, command)  # noqa: SLF001
    return {"result": said or "The screen did not answer."}


class VideoControlTool(llm.Tool):
    """Pause, skip and the like, for any language and freer words. The wall understands the usual sentences itself."""

    name = "video_control"
    description = (
        "Work the video that plays on the screen the person looks at. action: pause, resume (also continues the "
        "last video where it stopped), stop (closes it and remembers the place), next, previous, restart, skip "
        "(seconds: forward, or negative to go back; 30 when left out), louder, quieter, mute, unmute, "
        "full_screen, exit_full_screen, autoplay_on, autoplay_off (whether the next video starts by itself), "
        "captions_on, captions_off (subtitles on the picture)."
    )
    integration = DOMAIN
    parameters = vol.Schema(
        {
            vol.Required("action"): vol.In(VIDEO_ACTIONS),
            vol.Optional("seconds"): vol.All(vol.Coerce(int), vol.Range(min=-10800, max=10800)),
        }
    )

    def __init__(self) -> None:
        if hasattr(llm, "ToolAnnotations"):
            self.annotations = llm.ToolAnnotations(read_only=False, destructive=False, idempotent=False, open_world=False)

    async def async_call(self, hass: HomeAssistant, tool_input: llm.ToolInput, llm_context: llm.LLMContext) -> Any:
        args = tool_input.tool_args
        data = await video_control(hass, getattr(llm_context, "device_id", None), args["action"], args.get("seconds"))
        return _Tool._result(data, "error" in data)


# ---------- Open what the screen shows: a card, a side menu button, a page; or close the page that is open

OPEN_PROMPT = (
    "To open something the person can see on their screen (a card, a side menu button such as Media, Family, "
    "Cameras or TV remote, a room, the weather, the calendar), or to close the page that is open (close, go back), "
    "call open_on_screen with the name as the screen shows it, in the screen's language. It does what a tap does. "
    "Never say you cannot open something before you tried it. Answer with a word or two."
)


async def open_on_screen(hass: HomeAssistant, device_id: str | None, what: str | None, close: bool) -> dict[str, Any]:
    """Opens a thing on the screen the person looks at, by the name it shows, as a tap would (the page finds it)."""
    from .send import SEND
    from .voice import VOICE

    shown = shown_screen(hass, device_id)
    voice = hass.data.get(VOICE)
    sender = hass.data.get(SEND)
    walls = [w for w in voice.walls.values() if shown and w.connection == shown[1]] if voice else []
    if not walls or sender is None:
        return {"error": "This device shows no Dashboard Studio screen."}
    if not close and not (what or "").strip():
        return {"error": "Say what to open."}
    command: dict[str, Any] = {"action": "close"} if close else {"action": "open", "what": str(what).strip()[:80]}
    said = await sender._deliver_command(voice, walls, command)  # noqa: SLF001
    return {"result": said or "The screen did not answer."}


class OpenOnScreenTool(llm.Tool):
    """For words the wall does not know itself ("bring up my tunes"), and for every language."""

    name = "open_on_screen"
    description = (
        "Open a card, a side menu button or a page on the screen the person looks at, by the name it shows "
        "(what: Media, Family, Cameras, TV remote, Kitchen, Weather...). close: true closes the page that is open "
        "(close, go back). If the name is not found, the answer lists what the screen has: pick the one they mean "
        "and call again."
    )
    integration = DOMAIN
    parameters = vol.Schema({vol.Optional("what"): str, vol.Optional("close", default=False): bool})

    def __init__(self) -> None:
        if hasattr(llm, "ToolAnnotations"):
            self.annotations = llm.ToolAnnotations(read_only=False, destructive=False, idempotent=True, open_world=False)

    async def async_call(self, hass: HomeAssistant, tool_input: llm.ToolInput, llm_context: llm.LLMContext) -> Any:
        args = tool_input.tool_args
        data = await open_on_screen(hass, getattr(llm_context, "device_id", None), args.get("what"), bool(args.get("close")))
        return _Tool._result(data, "error" in data)


TV_PROMPT = (
    "The TV itself and its apps (Netflix, YouTube, Apple TV, Prime Video...) are worked with tv_control: pause, "
    "resume, skip (seconds, negative to go back), louder, quieter, volume (level 0 to 100), mute, unmute, turn_on, "
    "turn_off, home, back, show_remote (opens the TV's touch pad remote on the tablet the person talks to), "
    "watch (what: a channel like CNN, an app like Fibe TV or Prime Video, 'news', a saved TV phrase, or left out "
    "for the last channel; for 'let's watch CNN', 'put on some news', 'turn on the TV where I was'). "
    "Use video_control only for a video in the dashboard's own player. Leave tv out unless the person names a TV; "
    "then the TV tile of their screen, or the TV that plays, is used. A volume word without a TV name (louder, "
    "quieter, volume 30, mute) also goes to tv_control with tv left out: it changes the music or speaker that plays "
    "in the person's room, and the TV only when nothing else plays there. Answer with a word or two."
)


VOLUME_ACTIONS = ("louder", "quieter", "volume", "mute", "unmute")


async def tv_control(
    hass: HomeAssistant, device_id: str | None, action: str, tv: str | None, seconds: int | None, level: int | None = None,
    what: str | None = None,
) -> dict[str, Any]:
    """Works a TV (any app on it): the TV named, else the TV tile on the screen the person looks at, else the one that plays.
    The volume goes first to what plays in the person's room (music on the kitchen Bose), when no TV is named."""
    from .room_sound import area_of_device, change, name_of, playing_here
    from .tvremote import pick_tv, tv_choices, tv_do

    if action in VOLUME_ACTIONS and not tv:
        players = playing_here(hass, area_of_device(hass, device_id), device_id)
        if players:
            if action == "volume" and level is None:
                return {"error": "Say a volume from 0 to 100."}
            try:
                await change(hass, players, action, level)
            except HomeAssistantError as err:
                return {"error": f"The speaker did not take it: {err}", "player": name_of(hass, players)}
            return {"result": "Done.", "player": name_of(hass, players)}

    screens = _layout_screens(hass)
    shown = shown_screen(hass, device_id)
    here_layout = next((s[2] for s in screens if shown and s[0] == shown[0]), None)
    here = [str(w.get("entity")) for w in (here_layout or {}).get("widgets") or [] if isinstance(w, dict) and w.get("type") == "tv"]
    layouts = [s[2] for s in screens]
    choices = tv_choices(hass, [here_layout, *layouts] if here_layout else layouts)
    if not choices:
        return {"error": "There is no TV in Home Assistant or on a TV tile."}
    near = _tvs_near(hass, device_id)
    if action == "watch":
        # A new channel changes what a TV shows: only the TV named, on this screen, or in this room. Never one
        # that plays somewhere else in the house.
        chosen = _watch_tv(hass, choices, here, tv, near)
    else:
        chosen = pick_tv(hass, choices, here, tv, near)
    if chosen is None:
        return {"error": "Which TV?", "tvs": [c["name"] for c in choices]}
    if action == "show_remote":
        return await _show_remote(hass, device_id, chosen)
    if action == "watch":
        from .tvwatch import watch

        return {**await watch(hass, chosen, what), "tv": chosen["name"]}
    try:
        said = await tv_do(hass, chosen, action, seconds, level)
    except ValueError as err:
        return {"error": str(err), "tv": chosen["name"]}
    except HomeAssistantError as err:
        return {"error": f"The TV did not take it: {err}", "tv": chosen["name"]}
    return {"result": said, "tv": chosen["name"]}


def _watch_tv(
    hass: HomeAssistant, choices: list[dict[str, Any]], here: list[str], name: str | None, near: list[str]
) -> dict[str, Any] | None:
    from .tvremote import pick_tv

    if name:
        named = pick_tv(hass, choices, [], name, [])
        return named if named and named["name"] and all(
            w in named["name"].lower() for w in re.findall(r"\w+", name.lower()) if w not in ("tv", "the", "television")
        ) else None
    shown = [c for c in choices if c["id"] in here]
    if len(shown) == 1:
        return shown[0]
    close = [c for c in choices if c["id"] in near or c.get("player") in near]
    if len(close) == 1:
        return close[0]
    return choices[0] if len(choices) == 1 else None


def _tvs_near(hass: HomeAssistant, device_id: str | None) -> list[str]:
    """The TVs in the same room as the tablet or speaker the person talks to."""
    from homeassistant.helpers import device_registry as dr, entity_registry as er

    device = dr.async_get(hass).async_get(device_id) if device_id else None
    if device is None or not device.area_id:
        return []
    devices = dr.async_get(hass)
    near = []
    for entry in er.async_get(hass).entities.values():
        if entry.domain != "media_player":
            continue
        area = entry.area_id or (getattr(devices.async_get(entry.device_id), "area_id", None) if entry.device_id else None)
        if area == device.area_id:
            near.append(entry.entity_id)
    return near


async def _show_remote(hass: HomeAssistant, device_id: str | None, chosen: dict[str, Any]) -> dict[str, Any]:
    """Opens the TV's remote on the screen the person looks at; the page says how it went."""
    from .send import SEND
    from .voice import VOICE

    shown = shown_screen(hass, device_id)
    voice = hass.data.get(VOICE)
    sender = hass.data.get(SEND)
    walls = [w for w in voice.walls.values() if shown and w.connection == shown[1]] if voice else []
    if not walls or sender is None:
        return {"error": "This device shows no screen to open the remote on.", "tv": chosen["name"]}
    command = {"action": "tv_remote", "entity": chosen["id"], "sound": chosen.get("sound")}
    said = await sender._deliver_command(voice, walls, command)  # noqa: SLF001
    return {"result": said or "The screen did not answer.", "tv": chosen["name"]}


class TvControlTool(llm.Tool):
    """Pause, skip and volume for any app on a TV, in any language. For everyone, like the other video tools."""

    name = "tv_control"
    description = (
        "Work a TV and whatever app plays on it (Netflix, YouTube, Apple TV, Prime Video...). action: pause, resume, "
        "skip (seconds: forward, or negative to go back; 30 when left out), louder, quieter, volume (level: 0 to "
        "100), mute, unmute, turn_on, turn_off, home (the TV's home screen), back, show_remote (opens the TV's touch "
        "pad remote on the screen the person talks to), watch (what: a channel such as CNN or CP24, an app such as "
        "Fibe TV or Prime Video, 'news', or left out for the last channel). tv (optional): the TV's name when the "
        "person names one. "
        "Without tv, the volume actions change what plays in the person's room (music on a speaker), else the TV."
    )
    integration = DOMAIN
    parameters = vol.Schema(
        {
            vol.Required("action"): vol.In(TV_ACTIONS),
            vol.Optional("tv"): str,
            vol.Optional("seconds"): vol.All(vol.Coerce(int), vol.Range(min=-10800, max=10800)),
            vol.Optional("level"): vol.All(vol.Coerce(int), vol.Range(min=0, max=100)),
            vol.Optional("what"): vol.All(str, vol.Length(max=80)),
        }
    )

    def __init__(self) -> None:
        if hasattr(llm, "ToolAnnotations"):
            self.annotations = llm.ToolAnnotations(read_only=False, destructive=False, idempotent=False, open_world=False)

    async def async_call(self, hass: HomeAssistant, tool_input: llm.ToolInput, llm_context: llm.LLMContext) -> Any:
        args = tool_input.tool_args
        data = await tv_control(
            hass, getattr(llm_context, "device_id", None), args["action"], args.get("tv"), args.get("seconds"), args.get("level"),
            args.get("what"),
        )
        return _Tool._result(data, "error" in data)


MUSIC_PROMPT = (
    "Music from Spotify (play my dinner playlist, play some Miles Davis, put on music in the kitchen) goes to "
    "play_music: what is the name of a playlist, album or artist from the person's Spotify library, as they said "
    "it; leave it out to go on with what played last. room only when the person names a room; without it, the "
    "music plays in the room of the device they talk to. Pause, skip and volume of music stay with tv_control "
    "and the music controls. Answer with a word or two."
)


async def play_music(hass: HomeAssistant, device_id: str | None, what: str | None, room: str | None) -> dict[str, Any]:
    """Plays from the Spotify library in the person's room (spotify.py). Pro."""
    from .room_sound import area_of_device
    from .spotify import play_music as spotify_play

    return await spotify_play(hass, area_of_device(hass, device_id), what, room)


async def tv_phrases(hass: HomeAssistant, action: str, phrase: str | None, channel: str | None, name: str | None) -> dict[str, Any]:
    """Saved TV phrases: say the phrase, and the TV in the room plays the newest video of a YouTube channel."""
    from .tvwatch import channel_page, memory

    mem = await memory(hass)
    if action == "add":
        if not phrase or not channel_page(channel or ""):
            return {"error": "Give a phrase and a YouTube channel link, such as https://www.youtube.com/@name."}
        mem.add_phrase(phrase, channel or "", name or "")
        return {"result": "Saved.", "phrases": mem.phrases}
    if action == "remove":
        return {"result": "Removed." if phrase and mem.remove_phrase(phrase) else "There was no such phrase.", "phrases": mem.phrases}
    return {"phrases": mem.phrases}


class TvPhrasesTool(llm.Tool):
    """For an admin: the saved TV phrases."""

    name = "tv_phrases"
    description = (
        "Saved TV phrases: when someone says the phrase, the TV in their room plays the newest video of a YouTube "
        "channel (\"Новости на русском\" = the newest video of a news channel). action: list, add (phrase, channel: "
        "the channel's YouTube link, name: what to call it), remove (phrase). Save one entry per phrase; several "
        "phrases may share a channel."
    )
    integration = DOMAIN
    parameters = vol.Schema(
        {
            vol.Required("action"): vol.In(["list", "add", "remove"]),
            vol.Optional("phrase"): vol.All(str, vol.Length(max=80)),
            vol.Optional("channel"): vol.All(str, vol.Length(max=200)),
            vol.Optional("name"): vol.All(str, vol.Length(max=60)),
        }
    )

    async def async_call(self, hass: HomeAssistant, tool_input: llm.ToolInput, llm_context: llm.LLMContext) -> Any:
        if not await _is_admin(hass, llm_context):
            return {"error": "Only an admin can change the saved phrases."}
        a = tool_input.tool_args
        data = await tv_phrases(hass, a["action"], a.get("phrase"), a.get("channel"), a.get("name"))
        return _Tool._result(data, "error" in data)


class MusicTool(llm.Tool):
    """Spotify by voice: a playlist, album or artist by its name, in the room of the person (Pro)."""

    name = "play_music"
    description = (
        "Play music from the person's Spotify library in their room. what (optional): the name of a playlist, "
        "album or artist as the person said it (\"dinner jazz\", \"Miles Davis\"); without it, what played last "
        "goes on. room (optional): a room the person names (\"in the kitchen\")."
    )
    integration = DOMAIN
    parameters = vol.Schema({vol.Optional("what"): str, vol.Optional("room"): str})

    def __init__(self) -> None:
        if hasattr(llm, "ToolAnnotations"):
            self.annotations = llm.ToolAnnotations(read_only=False, destructive=False, idempotent=False, open_world=True)

    async def async_call(self, hass: HomeAssistant, tool_input: llm.ToolInput, llm_context: llm.LLMContext) -> Any:
        args = tool_input.tool_args
        data = await play_music(hass, getattr(llm_context, "device_id", None), args.get("what"), args.get("room"))
        return _Tool._result(data, "error" in data)


class VideosTool(llm.Tool):
    """The videos of the Videos cards, to play one by voice. Read only, and for anyone (a tablet has no admin)."""

    name = "screen_videos"
    description = (
        "The videos on the Videos card of the screen the person looks at, in the card's order, with their number "
        "on the card (1 is the big one at the top), title, channel and age. topic (optional) keeps only videos "
        "whose title or channel mentions it; leave it out when the person asks by number."
    )
    integration = DOMAIN
    parameters = vol.Schema(
        {vol.Optional("topic"): str, vol.Optional("limit", default=12): vol.All(int, vol.Range(min=1, max=MAX_VIDEOS))}
    )

    def __init__(self) -> None:
        if hasattr(llm, "ToolAnnotations"):
            self.annotations = llm.ToolAnnotations(read_only=True, destructive=False, idempotent=True, open_world=True)

    async def async_call(self, hass: HomeAssistant, tool_input: llm.ToolInput, llm_context: llm.LLMContext) -> Any:
        args = tool_input.tool_args
        data = await screen_videos(hass, getattr(llm_context, "device_id", None), args.get("topic"), args.get("limit", 12))
        return _Tool._result(data, False)


class PlayVideoTool(llm.Tool):
    """Plays a video in the dashboard's own player, never in another app. Like Send to screen."""

    name = "play_video"
    description = (
        "Play a YouTube video in the dashboard. Give number (the video's place on the Videos card, 1 is the big "
        "one at the top) when the person names a place, or video_id from a screen_videos call made just now. "
        "card (optional) is the Videos card's name when the screen has more than one. screen (optional) is the "
        "name of another screen to play it on; without it, it plays on the screen the person looks at."
    )
    integration = DOMAIN
    parameters = vol.Schema(
        {
            vol.Optional("video_id"): str,
            vol.Optional("number"): vol.All(vol.Coerce(int), vol.Range(min=1, max=MAX_STORIES)),
            vol.Optional("card"): str,
            vol.Optional("screen"): str,
        }
    )

    def __init__(self) -> None:
        if hasattr(llm, "ToolAnnotations"):
            self.annotations = llm.ToolAnnotations(read_only=False, destructive=False, idempotent=True, open_world=True)

    async def async_call(self, hass: HomeAssistant, tool_input: llm.ToolInput, llm_context: llm.LLMContext) -> Any:
        args = tool_input.tool_args
        if not args.get("video_id") and args.get("number") is None:
            return _Tool._result({"error": "Give a number or a video_id."}, True)
        data = await play_video(
            hass, getattr(llm_context, "device_id", None), args.get("video_id"), args.get("screen"), args.get("number"), args.get("card")
        )
        return _Tool._result(data, "error" in data)


async def _speaker_name(hass: HomeAssistant, llm_context: llm.LLMContext) -> str | None:
    from .satellite import speaker_wait

    person = await speaker_wait(hass, getattr(llm_context, "device_id", None))
    state = hass.states.get(person) if person else None
    if state is None:
        return None
    return str(state.attributes.get("friendly_name") or state.name).split(" ")[0] or None


class DashboardStudioAPI(llm.API):
    """The tools, offered to every assistant the person allows to use "Dashboard Studio".

    Not admin-only as a whole: Home Assistant would then refuse the whole assistant for a voice speaker or a
    tablet, which talk without an admin, and the person would get no answer at all. Instead, everyone gets the
    news, and only an admin also gets the tools that change the dashboards (each one checks again).
    """

    def __init__(self, hass: HomeAssistant) -> None:
        super().__init__(hass=hass, id=API_ID, name=API_NAME)

    async def async_get_api_instance(self, llm_context: llm.LLMContext) -> llm.APIInstance:
        tools: list[llm.Tool] = [NewsTool(), WeatherTool(), ReadingsTool(), HistoryTool(), BriefingTool(),
                                 VideosTool(), PlayVideoTool(), VideoControlTool(), TvControlTool(), OpenOnScreenTool(),
                                 ShowChartTool()]
        prompt = f"{SHOW_CHART_PROMPT}\n\n{NEWS_PROMPT}\n\n{WEATHER_PROMPT}\n\n{HISTORY_PROMPT}\n\n{BRIEFING_PROMPT}\n\n{VIDEO_PROMPT}\n\n{TV_PROMPT}\n\n{OPEN_PROMPT}"
        # Saved TV phrases ("Новости на русском" = a channel's newest video), tvwatch.py.
        from .tvwatch import memory as watch_memory, phrases_prompt

        await watch_memory(self.hass)
        if phrases := phrases_prompt(self.hass):
            prompt = f"{prompt}\n\n{phrases}"
        # Calendar events and reminders by voice, for everyone (calendar_tools.py): Home Assistant only reads them.
        from .calendar_tools import PROMPT as CALENDAR_PROMPT, calendar_tools

        tools += calendar_tools()
        prompt = f"{prompt}\n\n{CALENDAR_PROMPT}"
        # Ask the cameras (Pro): "did the mail come?", answered from the day's camera moments (camera_ask.py).
        from .camera_ask import PROMPT as CAMERA_PROMPT, camera_tools

        if seen := camera_tools(self.hass):
            tools += seen
            prompt = f"{prompt}\n\n{CAMERA_PROMPT}"
        # Timers on every screen and speaker, for everyone (timer_tools.py): "cancel the timer on the Kitchen TV".
        from .timer_tools import PROMPT as TIMERS_PROMPT, ScreenTimersTool

        tools.append(ScreenTimersTool())
        prompt = f"{prompt}\n\n{TIMERS_PROMPT}"
        # The time in another place, for everyone (world_time.py): "what is the time in Moldova?".
        from .world_time import TimeInPlaceTool, prompt as world_time_prompt

        tools.append(TimeInPlaceTool())
        prompt = f"{prompt}\n\n{world_time_prompt(self.hass)}"
        # Spotify by voice, only where Home Assistant has Spotify (spotify.py).
        from .spotify import spotify_players

        if spotify_players(self.hass):
            tools.append(MusicTool())
            prompt = f"{prompt}\n\n{MUSIC_PROMPT}"
        # Who is talking to a wall tablet: the person in front of it, or the only person at home.
        if where := _tablet_prompt(self.hass, llm_context):
            prompt = f"{prompt}\n\n{where}"
        if shown := _screen_prompt(self.hass, llm_context):
            prompt = f"{prompt}\n\n{shown}"
        if watching := _watching_prompt(self.hass, llm_context):
            prompt = f"{prompt}\n\n{watching}"
        if remembered := _now_prompt(self.hass, llm_context):
            prompt = f"{prompt}\n\n{remembered}"
        speaker = await _speaker_name(self.hass, llm_context)
        if speaker:
            prompt = f"{prompt}\n\n{SPEAKER_PROMPT.format(name=speaker)}"
        if await _is_admin(self.hass, llm_context):
            tools += [OverviewTool(), CardTypesTool(), FindDevicesTool(), GetScreenTool(), SaveScreenTool(),
                      AddScreenTool(), SetScreenLookTool(), FindSettingTool(), ChangeSettingTool(), TvPhrasesTool()]
            prompt = f"{PROMPT}\n\n{prompt}"
            # Studio Helper (helper.py): explain the home and make new automations, with a preview, a yes and Undo.
            from .helper import HELPER, PROMPT as HELPER_PROMPT, helper_tools

            if HELPER in self.hass.data:
                tools += helper_tools()
                prompt = f"{prompt}\n\n{HELPER_PROMPT}"
        else:
            # At a wall tablet (Pro), Studio Helper by voice: explain, and propose new things (helper.py).
            from . import helper as studio_helper

            store = self.hass.data.get(studio_helper.HELPER)
            if store is not None and store.plan() != "free" and studio_helper.wall_name(self.hass, getattr(llm_context, "device_id", None)):
                tools += studio_helper.helper_tools(admin=False)
                prompt = f"{prompt}\n\n{studio_helper.WALL_PROMPT}"
        return llm.APIInstance(api=self, api_prompt=prompt, llm_context=llm_context, tools=tools)


@callback
def async_register(hass: HomeAssistant) -> None:
    """Offers the tools to Home Assistant's assistants. Registered once, when Home Assistant starts."""
    try:
        llm.async_register_api(hass, DashboardStudioAPI(hass))
    except HomeAssistantError:
        # Already there, after a reload.
        pass


# ---------- The studio's Ask box ----------


def conversation_agents(hass: HomeAssistant) -> list[dict[str, Any]]:
    """AI conversation agents, and whether each may use Dashboard Studio (its "Control Home Assistant" choice).

    The setting lives on the agent's config subentry (Anthropic, OpenAI, Google and others since 2025.7), or on
    the config entry's options for older integrations.
    """
    registry = er.async_get(hass)
    out = []
    for state in hass.states.async_all("conversation"):
        entry = registry.async_get(state.entity_id)
        if entry is None or entry.config_entry_id is None:
            continue
        config = hass.config_entries.async_get_entry(entry.config_entry_id)
        if config is None:
            continue
        settings: Any = None
        sub_id = getattr(entry, "config_subentry_id", None)
        if sub_id and (sub := config.subentries.get(sub_id)):
            settings = sub.data.get("llm_hass_api")
        if settings is None:
            settings = config.options.get("llm_hass_api")
        apis = [settings] if isinstance(settings, str) else list(settings or [])
        out.append(
            {
                "entity_id": state.entity_id,
                "name": str(state.attributes.get("friendly_name") or state.entity_id),
                "integration": config.domain,
                "ready": API_ID in apis,
            }
        )
    return sorted(out, key=lambda a: (not a["ready"], a["name"].lower()))
