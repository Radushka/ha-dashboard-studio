"""Studio settings by name, for Build by talking.

The person says a setting the way the Studio shows it ("turn off Morning hello", "make the text bigger").
Every place that Find a setting knows (renderer/src/studio/find.ts) is listed here with the same name, so an
assistant can always say where a setting lives. The simple ones (switches, sizes and short choices) can also be
changed here. A test keeps this list and find.ts the same.

Where a value goes:
1. "house": the main layout, for every screen (Moments, Language, the feels-like number).
2. "look": the look; the main layout, or the screen itself when it wears its own look.
3. "screen": the screen that was named ("" is the main layout).
"""

from __future__ import annotations

import difflib
import re
import unicodedata
from dataclasses import dataclass, field
from typing import Any

WAKE_WORDS = {
    "okay_nabu": "Okay Nabu",
    "hey_jarvis": "Hey Jarvis",
    "hey_mycroft": "Hey Mycroft",
    "okay_computer": "Okay Computer",
    "hey_home_assistant": "Hey Home Assistant",
    "slushai_dom": "Слушай, дом",
    "privet_dom": "Привет, дом",
    "computer": "Computer",
    "jarvis": "Jarvis",
    "off": "Off",
}
LANGUAGES = {"auto": "Automatic", "en": "English", "fr": "Français", "de": "Deutsch", "es": "Español", "nl": "Nederlands"}


TABLET_SECTIONS = {"Screen: {name}", "Guest room", "Screensaver", "Brightness", "Rest and wake", "Back to the main screen", "Follow me", "Talk to the wall"}
HOUSE_SECTIONS = {"Guest mode", "Guard mode", "Rental mode", "Family mode", "Tablet lock", "Changes on the wall", "Moments", "Home moments",
                  "Room to room", "Room presence", "Family homes", "Language", "Home model", "Light sliders"}


@dataclass(frozen=True)
class Setting:
    name: str
    tab: str
    section: str
    words: str = ""
    # Only for the settings that can be changed by talking:
    path: tuple[str, ...] = ()
    scope: str = "screen"
    kind: str = ""  # "switch", "size", "number", "choice", "color"
    default: Any = None
    # A switch stored the other way around ("Show the top" is header.hidden).
    invert: bool = False
    # A switch that is on unless it is false (voice.cards), so "on" removes the value.
    on_unless_false: bool = False
    low: float = 0
    high: float = 0
    choices: dict[str, str] = field(default_factory=dict)
    # It needs another setting first (Screensaver's options need a screensaver).
    needs: tuple[str, ...] = ()
    pro: str = ""
    # A short line for the assistant about this setting.
    note: str = ""

    @property
    def where(self) -> str:
        # The Studio's Look tab holds only the look; this tablet's settings are in Screen and the whole house's in House
        # (renderer/src/studio/find.ts tabOf, 18 Dec 2026).
        kind = self.tab
        if kind == "look" and self.section in TABLET_SECTIONS:
            kind = "tablet"
        elif kind in ("look", "home") and self.section in HOUSE_SECTIONS:
            kind = "house"
        tab = {"look": "Look", "screen": "Cards", "menu": "Menu", "tablet": "Screen", "house": "House"}[kind]
        parts = [tab] + ([self.section] if self.section != self.name else []) + [self.name]
        return " › ".join(parts)

    @property
    def changeable(self) -> bool:
        return bool(self.path)


def _s(name: str, section: str, words: str = "", tab: str = "look", **more: Any) -> Setting:
    return Setting(name=name, tab=tab, section=section, words=words, **more)


def _moment(name: str, key: str, section: str, words: str) -> Setting:
    return _s(name, section, words, path=("theme", "moments", key), scope="house", kind="switch", default=False, pro="moments")


def _voice(name: str, key: str, words: str) -> Setting:
    return _s(name, "Talk to the wall", words, path=("voice", key), kind="switch", default=True, on_unless_false=True, pro="voice")


def _saver(name: str, key: str, words: str, default: bool = True, pro: str = "") -> Setting:
    return _s(name, "Screensaver", words, path=("screensaver", key), kind="switch", default=default,
              on_unless_false=default, needs=("screensaver",), pro=pro)


def _size(name: str, section: str, key: str, words: str, low: float, high: float, default: float = 1, scope: str = "screen") -> Setting:
    path = (key,) if key == "textScale" else ("theme", key)
    return _s(name, section, words, path=path, scope=scope, kind="size", default=default, low=low, high=high)


SETTINGS: list[Setting] = [
    # Look tab
    _s("Look", "Look", "theme looks skin style glass monochrome paper daylight clay midnight bold pill panel neon lantern pearl lucky",
       note="Change it with dashboard_set_screen_look."),
    _s("Own look", "Look for {name}", "own look house look child room different screen", note="Change it with dashboard_set_screen_look."),
    _s("Address for this tablet", "Screen: {name}", "url link fully kiosk start page copy ip"),
    _s("Copy from this screen to another screen", "Screen: {name}", "copy duplicate sizes everything"),
    _s("Calendars shown only as Busy here", "Screen: {name}", "calendar private privacy busy hide hidden event titles details shared kitchen guests work",
       note="privateCalendars on this screen's layout: calendar entity ids that this screen shows only as Busy, at their times and colors. Use dashboard_save_screen."),
    _s("Guest room", "Guest room", "guest room bedroom visitor stay friend family visiting one tablet ipad welcome lock only this room",
       path=("guestRoom", "on"), kind="switch", default=False,
       note="One screen becomes a guest's (a guest bedroom's tablet) until it is turned off: the guest uses only the cards on that screen, "
            "the private and whole-house cards are hidden there, the menu keeps the weather, it does not listen for the wake word. The intercom stays; a call into that room opens only with a tap. "
            "Other screens do not change (unlike Guest mode). Turning it on in the Studio also adds a Wi-Fi tile (card type wifi). "
            "Once set up, the screen is also a Home Assistant device \"<screen> Guest room\" with a switch (on/off), a text (guest name) and a date (last day), for cards and automations."),
    _s("Who the guest can reach", "Guest room", "message host call reach phone contact help ask on my way",
       note="guestRoom.host on that screen's layout: the name on the Message the host tile (card type reach). The message goes to the "
            "administrators' phones; one tap answers On my way, In 10 minutes or I will call you, and the answer shows on the tablet."),
    _s("Ready messages", "Guest room", "message quick ready words towels come by call own text host",
       note="guestRoom.ready on that screen's layout: up to 4 one-tap messages in the owner's words; empty = the four built-in ones."),
    _s("Last day of the stay", "Guest room", "stay end checkout leave left date departure turn off guest room ask phone",
       note="guestRoom.lastDay (YYYY-MM-DD) and guestRoom.checkout (HH:MM, default 11:00). That day at checkout the administrators' phones ask "
            "\"Has <guest> left?\" with \"Yes, turn Guest room off\" or \"Staying another day\". Without an answer nothing changes."),
    _s("Guest's name", "Guest room", "guest name welcome hello greeting visitor",
       note="guestRoom.name on that screen's layout: the date line says \"Welcome, <name>\". Use dashboard_save_screen."),
    _s("Kids mode", "Kids mode", "kids kid child children toddler nursery bedroom pictures routine day morning evening sleep light ok to wake clock get up bedtime night light stars cannot read",
       path=("kids", "on"), kind="switch", default=False,
       note="One screen becomes a child's (the tablet in a child's room) until it is turned off: the day in pictures for a child who cannot read, "
            "a sleep light from bedtime, and the sun with \"You can get up\" at get-up time. The child's screen covers the cards and the menu; "
            "the wake word, the doorbell and the house notices are off there; an emergency still shows. Other screens do not change."),
    _s("Bedtime", "Kids mode", "kids bed bedtime sleep time night light moon evening",
       note="kids.bed on that screen's layout, HH:MM (default 19:30). Use dashboard_save_screen."),
    _s("Get-up time", "Kids mode", "kids wake get up morning ok to wake sun green light weekend saturday sunday",
       note="kids.up on that screen's layout, HH:MM (default 07:00); kids.weekendUp for Saturday and Sunday. Use dashboard_save_screen."),
    _s("Morning pictures", "Kids mode", "kids steps pictures routine breakfast teeth dressed shoes school bag potty hair chart stars",
       note="kids.morning on that screen's layout: up to 6 of potty, breakfast, teeth, dress, hair, shoes, bag. Empty = breakfast, teeth, dress, shoes."),
    _s("Evening pictures", "Kids mode", "kids steps pictures routine dinner bath pajamas teeth story potty bedtime chart stars",
       note="kids.evening on that screen's layout: up to 6 of dinner, bath, pajamas, potty, teeth, story. Empty = bath, pajamas, teeth, story."),
    _s("Age", "Kids mode", "kids age years old toddler preschool school child range pictures clock time",
       note="kids.age on that screen's layout: 2-4, 5-7 or 8-10 (optional). It only picks the starting pictures (when kids.morning / kids.evening are empty) "
            "and shows the clock time from 5 years on. It never changes kids.bed or kids.up."),
    _s("Child's birthday", "Kids mode", "kids birthday born date of birth age grows follows automatic set and forget years happy birthday",
       note="kids.born on that screen's layout, YYYY-MM-DD (optional). The age then follows by itself (2-4, 5-7 from the 5th birthday, 8-10 from the 8th) and wins over kids.age; "
            "own pictures stay. On the birthday the screen says Happy birthday."),
    _s("Word of the day", "Kids mode", "kids word of the day words learn learning picture letter read reading vocabulary",
       "One picture word each day on a child's tablet; a touch says it aloud."),
    _s("A second language to learn", "Kids mode", "kids second language learn learning foreign bilingual english french german spanish dutch word of the day",
       "The word of the day on a child's tablet also shows and says its word in a second language."),
    _s("Fall asleep sky", "Kids mode", "kids fall asleep sky stars starry planets twinkle calm breathe breathing bedtime sleep",
       path=("kids", "sky"), kind="switch", default=True, on_unless_false=True,
       note="For 20 minutes from bedtime the child's screen shows slow warm stars that go out one by one, two planets and one star to breathe with; then the night light."),
    _s("At night", "Kids mode", "kids night light glow dark screen moon stars sleep",
       note="kids.night on that screen's layout: glow (default, a soft night light) or dark. A touch shows the moon and one star per hour still to sleep. "
            "kids.name is the child's first name for the greeting."),
    _s("Top of the screen", "Top of the screen", "header top bar clock date temperature weather"),
    _s("Show the top", "Top of the screen", "header hide", path=("header", "hidden"), kind="switch", default=True, invert=True),
    _s("Placement", "Top of the screen", "header align left center right", path=("header", "align"), kind="choice", default="split",
       choices={"split": "Split", "left": "Left", "center": "Center"}),
    _s("Clock", "Top of the screen", "time 12 24 hours clock size"),
    _s("Date", "Top of the screen", "day month weekday"),
    _s("Next 12 hours across the top", "Top of the screen", "weather hourly forecast rain snow sun hours line bar across top next 12 hours storm umbrella",
       path=("header", "hours"), kind="switch", default=False,
       note="One thin line of color for the coming hours across the whole top, with one sentence such as \"Rain from 3 PM\". The same line is also a line tile, card type hours."),
    _s("Feels like", "Top of the screen", "feels like actual temperature apparent large number", path=("mainTemperature",), scope="house",
       kind="choice", default="actual", choices={"actual": "Actual", "feels_like": "Feels like"}),
    _s("Show the weather in words (\"Partly cloudy\")", "Top of the screen", "condition cloudy sunny", path=("header", "condition"),
       kind="switch", default=True, on_unless_false=True),
    _s("Holidays", "Top of the screen", "holiday holidays seasonal christmas halloween easter thanksgiving hanukkah valentine pumpkin festive season fun",
       path=("header", "holiday", "on"), kind="switch", default=False),
    _s("Room to room", "Room to room", "follow me move video music camera next room walk handoff continue here bring it here",
       path=("roomToRoom",), scope="house", kind="choice", default="ask", choices={"ask": "Ask first", "off": "Off"},
       pro="follow", note="What you watch is offered on the screen of the next room. It moves only after a tap or \"bring it here\"."),
    _s("Room presence", "Room presence", "presence occupancy occupied who is in the room people sitting still motion sensor where is everyone camera faces",
       path=("roomPresence",), scope="house", kind="choice", default="on", choices={"on": "On", "off": "Off"},
       note="Each tablet tells Home Assistant that someone is in its room, also someone who sits still. Only a number leaves the tablet."),
    _s("Allow changes on the wall", "Changes on the wall", "arrange move resize hide cards wall tablet lock edit change screen on the tablet hold clock guest",
       path=("wallChanges",), scope="house", kind="choice", default="on", choices={"on": "On", "off": "Off"},
       note="On: a tablet's screen can be arranged on the wall (hold the clock for 3 seconds). Never in guest mode."),
    _s("Light sliders", "Light sliders", "dim dimming dimmer slider stutter steps delay pause upb insteon x10 slow lights follow finger smooth",
       path=("dimming", "mode"), scope="house", kind="choice", default="auto",
       choices={"auto": "Automatic", "live": "Follow my finger", "settle": "After a pause", "release": "When I let go"},
       note="Automatic: UPB, Insteon and X10 lights get one level once the finger rests; the other lights follow the finger."),
    _s("Areas to leave out", "Areas to leave out",
       "area areas room rooms leave out skip ignore exclude hide hidden admin server garage sensors which thermostat player wrong device",
       note="Home Assistant areas the dashboard never uses by itself: no room card, not in room lists, their devices never picked automatically. Set in the studio's House tab."),
    _s("Devices to leave out", "Devices to leave out",
       "device devices entity entities leave out skip ignore exclude hide hidden double doubles duplicate twice same music assistant player tv speaker thermostat smart plug wrong side menu media page",
       note="Single devices the dashboard hides as if hidden in Home Assistant, such as a second Music Assistant player for one TV. Home Assistant keeps them. Set in the studio's House tab."),
    _s("Family homes", "Family homes", "care family parents mom dad grandma elderly aging check on routine quiet morning wellbeing heart share code link another home", pro="care"),
    _s("Follow me", "Follow me", "face person who in front recognition each person screen"),
    _size("Text size", "Text", "textScale", "font size bigger smaller larger", 0.7, 1.8),
    _size("Room names", "Text", "roomName", "room name size", 0.6, 2),
    _s("Light tiles (all rooms)", "Light tiles (all rooms)", "light tiles buttons lamps"),
    _size("Tile height", "Light tiles (all rooms)", "tile", "light tile tall", 0.6, 2),
    _s("Tile corners", "Light tiles (all rooms)", "light tile round radius", path=("theme", "tileRadius"), kind="number", default=18, low=0, high=32),
    _s("Tiles per row", "Light tiles (all rooms)", "light tile columns", path=("theme", "tileColumns"), kind="number", default=2, low=1, high=4),
    _size("Scene buttons", "Sizes", "scenes", "scene size", 0.6, 1.8),
    _size("Side menu", "Sizes", "menu", "menu size", 0.6, 1.6),
    _size("Space between cards", "Sizes", "gap", "gap spacing margin", 0.3, 2.5),
    _size("Space inside cards", "Sizes", "pad", "padding spacing", 0.3, 2.5),
    _s("Card corners", "Sizes", "round radius corners", path=("theme", "radius"), kind="number", default=28, low=0, high=48),
    _s("Back to the main screen", "Back to the main screen", "timeout close view return home idle", path=("viewClose",), kind="choice",
       default="60", choices={"30": "30 s", "60": "1 min", "120": "2 min", "300": "5 min", "0": "Never"}),
    _s("Screensaver", "Screensaver", "saver idle clock photos slideshow picture frame cards cycle rotate turns full screen", path=("screensaver",), kind="choice", default="off",
       choices={"off": "Off", "clock": "Clock"}, note="Photos and Cards need photos or cards chosen in the Studio, so only Off and Clock can be set here."),
    _s("Cards take turns", "Screensaver", "saver cards cycle rotate turns full screen weather news cameras idle kiosk"),
    _saver("Someone at a camera comes first", "personFirst", "saver cards camera person front doorbell", pro="moments"),
    _s("When someone is at a camera", "Screensaver", "saver camera person driveway front door doorbell full screen someone there watch photos clock", pro="moments"),
    _s("Clock style", "Screensaver", "saver clock face", pro="clocks"),
    _saver("Slow drift", "drift", "saver zoom pan ken burns"),
    _saver("On this day", "memories", "memories years ago saver photos", default=False, pro="moments"),
    _saver("Place and date", "captions", "caption location saver photos"),
    _saver("Night mode", "night", "saver dim warm evening"),
    _s("Clock font", "Screensaver", "saver clock font typeface serif rounded thin nightstand bedside"),
    _s("Clock size", "Screensaver", "saver clock size smaller bigger larger nightstand bedside", path=("screensaver", "clockSize"),
       kind="size", default=1, low=0.5, high=1.6, needs=("screensaver",)),
    _s("The clock at night", "Screensaver", "saver clock night red gray grey dim warm color colour bedroom nightstand bedside",
       path=("screensaver", "nightClock"), kind="choice", default="warm", needs=("screensaver",),
       choices={"warm": "Warm", "dim": "Quiet gray", "red": "Red"},
       note="After sunset: warm candle white (default), a quiet gray, or deep red for a bedroom."),
    _s("Night color starts", "Screensaver", "saver clock night red gray time start 10pm bedtime sunset bedroom"),
    _saver("Collage", "collage", "saver four photos"),
    _s("Home Assistant Media", "Screensaver", "synology photos immich album folder media"),
    _s("Apple Shared Album", "Screensaver", "apple icloud iphone mac photos shared album iphoto public website"),
    _saver("Next event and weather", "info", "saver calendar event forecast"),
    _saver("Headlines", "news", "saver news", default=False, pro="news"),
    _s("Tonight's sky", "Screensaver", "saver stars planets moon meteors night astronomy", pro="moments"),
    _saver("Home replay in the evening", "replay", "home replay day story what happened today film evening saver doorbell", pro="replay"),
    _s("Year story in December", "Screensaver", "year story december recap unwrapped wrapped review saver", pro="moments"),
    _s("Show now on the tablets", "Screensaver", "test saver try"),
    _s("Brightness", "Brightness", "brightness bright dim dimmer dark backlight screen level percent light tv picture",
       path=("theme", "brightness", "level"), scope="house", kind="size", default=0.8, low=0.01, high=1,
       note="The everyday brightness of every screen (1% to 100%; below 10% is a nightstand level). Wall tablets and iPads set their backlight; a TV darkens "
            "its picture. Rest and wake dims from it. A screen may have its own in the Studio's Screen tab."),
    _s("Adjust to the room", "Brightness", "room light lux sensor ambient auto automatic camera illuminance",
       path=("theme", "brightness", "room"), scope="house", kind="switch", default=False,
       note="Darker in a dark room, up to the brightness level in a bright one. The light comes from the screen itself "
            "(iPad camera, tablet light sensor) or a light sensor picked in the Studio."),
    _s("Rest and wake", "Rest and wake", "sleep screen off dark backlight motion wake presence power", path=("rest",), kind="switch", default=False),
    _s("Sleep at night", "Rest and wake", "night dark bedtime off", path=("rest", "night"), kind="switch", default=True,
       on_unless_false=True, needs=("rest",)),
    _s("Dim to", "Rest and wake", "dim dimmer dimming brightness bright level low light backlight percent night soft glow",
       path=("rest", "dim"), kind="size", default=0, low=0, high=0.6, needs=("rest",),
       note="0: the screen goes dark when it rests. 1% to 60%: it dims to this share of full brightness instead, and the dashboard stays readable."),
    _s("Go dark at night", "Rest and wake", "bedroom night dark dim", path=("rest", "darkAtNight"), kind="switch", default=False, needs=("rest",),
       note="Only with Dim to above 0: dim in the day, fully dark in the night hours."),
    _s("Sleep in the day when nobody is near", "Rest and wake", "away idle nobody"),
    _s("The screen's own camera sees someone", "Rest and wake", "camera motion wake front", path=("rest", "camera"), kind="switch",
       default=True, on_unless_false=True, needs=("rest",)),
    _s("Wake when", "Rest and wake", "motion sensor presence occupancy mmwave"),
    _s("Set up Fully Kiosk for this", "Rest and wake", "fully kiosk javascript visual motion"),
    _s("Talk to the wall", "Talk to the wall", "voice assist assistant microphone speech talk", pro="voice"),
    _s("Wake word", "Talk to the wall", "okay nabu hey jarvis mycroft computer hotword listen russian слушай привет дом", path=("voice", "wake"),
       kind="choice", default="okay_nabu", choices=WAKE_WORDS, pro="voice"),
    _s("More languages", "Talk to the wall", "language languages russian second wake word assistant pipeline bilingual translate", pro="voice"),
    _s("Listen with", "Talk to the wall", "tv ears microphone tablet satellite", pro="voice"),
    _s("Look while talking", "Talk to the wall", "iris eclipse aurora horizon orb classic voice look animation", path=("voice", "look"),
       kind="choice", default="iris", choices={"iris": "Iris", "eclipse": "Eclipse", "aurora": "Aurora", "horizon": "Horizon", "orb": "Orb", "simple": "Simple"}),
    _voice("Show answers as cards", "cards", "voice answer card"),
    _voice("Wall commands", "commands", "voice commands timer show me"),
    _voice("Keep listening after an answer", "followOn", "follow up conversation continue"),
    _voice("Speak up when it matters", "speakUp", "proactive announce reminder garage rain"),
    _s("Look and say", "Talk to the wall", "wake word camera face false wake tv look", path=("voice", "lookFirst"),
       kind="switch", default=False, pro="voice"),
    _s("Night voice", "Talk to the wall", "quiet soft whisper night volume", path=("voice", "night"), kind="switch", default=True, on_unless_false=True),
    _s("Who is talking", "Talk to the wall", "voice id recognize recognition speaker identify who learn my voice voiceprint personal family",
       pro="voice", note="Each person says \"learn my voice\" to a wall tablet once. The voices are kept in Home Assistant, for the whole home."),
    _s("Voice check", "Talk to the wall", "voice assist expose entities what can voice use rooms names"),
    _s("Sounds", "Talk to the wall", "chime beep sound", path=("voice", "sounds"), kind="switch", default=True, on_unless_false=True),
    _s("Language", "Language", "language langue sprache idioma english french german spanish", path=("theme", "language"), scope="house",
       kind="choice", default="auto", choices=LANGUAGES),
    _s("Moments", "Moments", "moments animation effects", pro="moments"),
    _moment("Weather on the glass", "weather", "Moments", "rain drops snow frost fog storm"),
    _moment("Behind the cards", "weatherBehind", "Moments", "weather rain snow drops behind cards side menu sidebar clear readable under"),
    _s("Snow and rain pile up", "Moments", "snow pile drift accumulation depth rain pool puddle level bottom melt",
       path=("theme", "moments", "weatherPile"), scope="house", kind="switch", default=True, on_unless_false=True, pro="moments"),
    _moment("Welcome home", "welcome", "Moments", "arrive greeting name"),
    _moment("Night path", "night", "Moments", "night walk dim path"),
    _moment("Morning hello", "hello", "Moments", "morning greeting briefing day ahead good morning hello"),
    _s("Doorbell moment", "Moments", "doorbell ring door camera"),
    _s("Doorbell on your phone", "Moments", "doorbell phone notification open unlock door lock visitor buzz",
       path=("theme", "moments", "doorPhone"), scope="house", kind="switch", default=False,
       note="A ring asks the administrators' phones: Open (within 2 minutes) or Ignore."),
    _s("Home moments", "Home moments", "proactive assistant nudge suggest remind leaving night rain"),
    _moment("Leaving home", "leave", "Home moments", "leave door exit lock umbrella"),
    _s("This screen is by the door", "Home moments", "front door entrance exit", path=("door",), kind="switch", default=False),
    _moment("Good night", "goodnight", "Home moments", "bed sleep close up lock night"),
    _moment("Weather change", "rainwatch", "Home moments", "rain frost window awning"),
    _s("While you were out", "Home moments", "cameras away out empty house night person parcel package visitor came by while you were out timeline",
       path=("theme", "moments", "cameraOut"), scope="house", kind="switch", default=True, on_unless_false=True,
       note="When someone walks up after the house was empty, or in the morning, one line says what the cameras saw meanwhile."),
    _s("Birthday morning", "Home moments", "birthday happy birthday name glow color calendar cake anniversaire geburtstag cumpleanos verjaardag",
       path=("theme", "moments", "birthday"), scope="house", kind="switch", default=True, on_unless_false=True,
       note="A birthday in the calendars that names a person of the home greets them in their color in the morning."),
    _s("Special days", "Home moments", "holiday holidays christmas merry christmas new year happy new year easter thanksgiving warm light greeting festive noel weihnachten navidad kerstmis",
       path=("theme", "moments", "special"), scope="house", kind="switch", default=True, on_unless_false=True,
       note="On a holiday the light turns a little warmer and the clock's day line wishes it, like Merry Christmas."),
    _moment("Needs you soon", "soon", "Home moments", "soon urgent fridge freezer door left open cold rain window minutes"),
    _s("Emergencies", "Home moments", "emergency smoke fire carbon monoxide co gas leak water alarm test testing silent"),
    _s("Sounds you can see", "Home moments", "deaf hard of hearing hearing loss hear sound sounds light flash blink visual alert doorbell timer call accessibility sourd malentendant gehörlos schwerhörig sordo doof slechthorend",
       note="For people who do not hear well: the doorbell, timers, a call and more become light and large words on the screens. It is turned on in the Studio's Home moments. It does not replace a certified alarm."),
    _s("Habits the home learned", "Home moments", "habits learn learned routine suggest suggestion automation idea hunch pattern lights off bedtime sunset porch every night tile card",
       note="The ideas and the habits that are on are in the Studio's Home moments, and on the Habits card."),
    _s("When everyone has left", "Home moments", "away empty house auto lock lights off garage"),
    _s("Guest mode", "Guest mode", "guest babysitter visitors cleaner hide private"),
    _s("Wi-Fi for guests", "Guest mode", "wifi wireless password qr code network"),
    _s("A note for guests", "Guest mode", "guest note message"),
    _s("Turn on by itself", "Guest mode", "guest calendar automatic"),
    _s("Who to call", "Guest mode", "babysitter sitter phone numbers call emergency parents"),
    _s("Phone remote for guests", "Guest mode", "guest phone link remote babysitter sitter share qr"),
    _s("Rental mode", "Rental mode", "rental holiday vacation airbnb vrbo host guests welcome stay"),
    _s("This stay", "Rental mode", "guest name arrives leaves checkout time dates booking"),
    _s("Wi-Fi for rental guests", "Rental mode", "wifi wireless password qr code network rental"),
    _s("Host to call", "Rental mode", "host phone call number rental"),
    _s("House guide", "Rental mode", "house rules guide how it works quiet hours trash parking instructions"),
    _s("Local picks", "Rental mode", "local places restaurants bakery things to do recommendations"),
    _s("Booking calendar", "Rental mode", "airbnb vrbo booking calendar ical link remote calendar reservations automatic name phone", pro="rental"),
    _s("Between guests", "Rental mode", "reset after checkout lights off heat down cleaning cleaner ready host phone arrived left", pro="rental"),
    _s("Checkout list", "Rental mode", "checkout check out tasks list dishes towels windows lights leave"),
    # Family mode lives in Home Assistant (family_tablet.py), never in a layout, so it is not changed by talking.
    _s("Family mode", "Family mode", "family parents grandparents mom dad elderly older tablet far away notes photos"),
    _s("A new family tablet", "Family mode", "set up tablet parents link qr code key"),
    _s("Reminders with a Done button", "Family mode", "pills medicine reminder done parents"),
    _s("Their town, for their weather", "Family mode", "parents town city weather"),
    _s("Forget this tablet", "Family mode", "lost stolen tablet key stop remove family"),
    _s("Hello light", "Family mode", "hello light glow lamp friendship lamp touch lamp thinking of you mom is up morning wake parents warm", pro="care"),
    # The PIN lives in Home Assistant (tablet_lock.py), never in a layout, so it is not changed by talking.
    _s("Tablet lock", "Tablet lock", "kiosk lock pin code children kids child guests leave exit settings grown-ups"),
    _s("Little hands", "Tablet lock", "kids children door unlock alarm garage grown-up"),
    # Guard mode (guard.py): turned on only in the studio, on purpose; the tablets that watch are ticked there too.
    _s("Guard mode", "Guard mode", "guard security away watch camera intruder burglar break in alarm look in empty house",
       note="While everyone is out, ticked tablets keep watch and the phones get one calm alert. It is turned on only in the Studio."),
    _s("Start when everyone leaves", "Guard mode", "auto automatic away leave empty", path=("theme", "guard", "auto"), scope="house",
       kind="switch", default=True, on_unless_false=True),
    _s("We have pets", "Guard mode", "pets dog cat animal motion sensor false alarm", path=("theme", "guard", "pets"), scope="house",
       kind="switch", default=False),
    _s("Tablets that keep watch", "Guard mode", "which tablets cameras rooms bedroom bathroom tick"),
    _s("Style", "Style", "minimal colorful color neutral", path=("theme", "style"), scope="look", kind="choice", default="color",
       choices={"color": "Colorful", "minimal": "Minimal"}),
    _s("Fonts and icons", "Fonts and icons", "font typeface typography"),
    _s("Clock and big numbers", "Fonts and icons", "clock font numbers digits"),
    _s("Icons", "Fonts and icons", "icon style thin bold"),
    _s("Moving icons", "Fonts and icons", "animation motion moving alive still fan steam"),
    _size("Glass strength", "Glass", "glass", "blur frosted transparency glass", 0, 2.5, scope="look"),
    _s("Side menu panel", "Glass", "menu background panel"),
    _s("Accent", "Colors", "accent color tint highlight", path=("theme", "accent"), scope="look", kind="color", default="#ff9f0a"),
    _s("Wallpaper", "Colors", "background wallpaper photo image picture own"),
    _s("Wallpaper darkness", "Colors", "dim dark background", path=("theme", "wallpaperDim"), scope="look", kind="size", default=0.35, low=0, high=0.9),
    _s("Mood mirror", "Colors", "lights color wallpaper mood", path=("theme", "mood"), scope="look", kind="choice", default="off",
       choices={"off": "Off", "house": "Lights in the whole house"}, note="One room's lights can be chosen in the Studio."),
    # Cards tab
    _s("Living dashboard", "Living dashboard", "living one picture arrange itself moment sky", tab="screen", pro="living"),
    _s("People under the house", "Living dashboard", "living people family person", tab="screen"),
    _s("Scene buttons by the temperature", "Living dashboard", "living scenes scene buttons", tab="screen"),
    _s("See a moment in the preview", "Living dashboard", "living preview morning evening storm music door", tab="screen"),
    _s("Grid", "Grid", "grid columns rows layout free arrange automatic position", tab="screen", note="Change it with dashboard_save_screen."),
    _s("＋ Add a card…", "Cards", "add new card widget", tab="screen", note="Add cards with dashboard_save_screen."),
    _s("Drive time", "Cards", "drive driving car commute traffic travel time leave by when to leave waze route road appointment work calendar place tile usual drive any time now live every day weekdays",
       tab="screen", note="Add a card of type drive with dashboard_save_screen. Its own settings: calendars, the usual drive (place, name, an optional be there by time, optional days) and the minutes to get to the car. With no be there by time, the tile shows the drive there now, at any moment."),
    _s("Parcels", "Cards", "parcel package delivery shipment tracking number track 17track carrier post courier amazon ups fedex dhl canada post purolator box door mail gift surprise card tile", tab="screen", note="Add a card of type parcels with dashboard_save_screen. It needs 17TRACK or a carrier's integration in Home Assistant."),
    _s("Energy this week", "Cards", "energy power electricity kwh bill cost money save saving tip meter estimate guess usage consumption where it goes card tile", tab="screen"),
    _s("Remember this", "Cards", "remember scene memory snapshot save room mood moment lights colors movie night dinner reading cozy bring back voice light print card tile", tab="screen"),
    _s("Video only", "Cards", "youtube video only full whole fill card picture no title clean big", tab="screen", note="The video card's look."),
    _s("Morning routine", "Cards", "morning routine kids school steps wake breakfast teeth leave time to go jacket umbrella spoken voice schedule", tab="screen", pro="routine"),
    _s("Room glow: the room as one picture of its light", "Cards", "room glow light picture dim whole room", tab="screen", note="The room card's glow."),
    _s("Show this card", "Cards", "conditional only when hide visibility", tab="screen", note="A card's showWhen; use dashboard_save_screen."),
    _s("In guest mode", "Cards", "guest hide card", tab="screen", note="A card's guest value; use dashboard_save_screen."),
    _s("Help for guests", "Cards", "guest rental help how it works steps instructions question mark", tab="screen", note="A card's help value; use dashboard_save_screen."),
    _s("Coming up", "Cards", "coming up soon due bins garbage recycling reminder upcoming calendar to-do todo battery batteries checkup line tile",
       tab="screen", note="A line tile, card type comingup (its settings in soon). Place it with dashboard_save_screen."),
    _s("Next 12 hours", "Cards", "weather hourly forecast rain snow sun hours line bar tile next 12 hours storm umbrella band",
       tab="screen", note="A line tile, card type hours (optional entity: a weather entity; else the forecast card's weather). Place it with dashboard_save_screen; band \"top\" or \"bottom\" runs it across the whole width."),
    _s("News line", "Cards", "news line ticker headlines bottom crawl feed scroll tile",
       tab="screen", note="A line tile, card type newsline (seconds per headline in seconds). Place it with dashboard_save_screen; band \"top\" or \"bottom\" runs it across the whole width above the clock or under the cards."),
    _s("News line across the top", "Cards", "news line ticker band top bottom full width across coming up line tile", tab="screen",
       note="A line tile's band: \"top\" (above the clock) or \"bottom\" (under the cards), across the whole width. Coming up can be a band too."),
    _s("Videos that play by themselves", "Cards", "youtube video autoplay auto play channel muted quiet", tab="screen",
       note="A Videos card's autoplay value (true): the newest video plays on the card with no sound while the screen is awake."),
    _s("Photo frame", "Cards", "photo frame apple icloud iphone mac shared album iphoto media synology immich uploads on this day", tab="screen",
       note="A photo card's source: photos (uploads), media {id, title} or album {url, title} (an Apple Shared Album link with Public Website on); memories for On this day."),
    _s("Style, rules and gestures", "Cards", "tint rules long press double tap gestures card style font color", tab="screen",
       note="A card's style and rules; use dashboard_save_screen."),
    _s("Show the current temperature line", "Cards", "forecast now line", tab="screen", note="The forecast card's current value."),
    _s("Hours ahead", "Cards", "forecast hours", tab="screen", note="The forecast card's hours value."),
    _s("Live video", "Cards", "camera stream live always tap", tab="screen", note="The camera card's live value."),
    _s("Follow the action", "Cards", "camera follow action motion person dynamic switch automatic several cameras one tile turn doorbell who is there", tab="screen",
       note="A camera card's follow value: a list of more cameras. The card shows its entity while all is quiet, and turns to the one that sees a person or whose doorbell rings. followMotion: the ones of them that also count other movement."),
    _s("TV pauses for the doorbell", "Cards", "tv television netflix doorbell pause resume remote", tab="screen", pro="tvdoor",
       note="The TV card's doorPause value (true or false). A TV card is type tv with entity (a TV's media player, or firetv:<address>) and optional sound (the player for the volume)."),
    _s("Music card styles", "Cards", "turntable sleeve record vinyl music player living cover canvas spotify video", tab="screen", pro="music", note="The media card's music value."),
    _s("Hours of history", "Cards", "graph history chart", tab="screen", note="The graph card's hours value."),
    _s("Smart card", "Cards", "smart house checks outdoors", tab="screen", note="The smart card's topic value."),
    _s("Warning colors", "Cards", "gauge amber red levels", tab="screen", note="The gauge card's levels value."),
    _s("Tank", "Cards", "tank oil heating fuel propane gas water level pellets cistern days left order", tab="screen", note="A tank card (type tank) for a level sensor."),
    _s("Fridge and freezer", "Cards", "fridge refrigerator freezer temperature door open cold kitchen", tab="screen", note="A fridge card (type fridge) for a fridge or freezer temperature sensor."),
    _s("Plant", "Cards", "plant soil moisture water watering thirsty garden flower", tab="screen", note="A plant card (type plant) for a soil moisture sensor."),
    _s("Electric car", "Cards", "car ev electric vehicle battery charging range plugged tesla", tab="screen", note="A car card (type car) for an electric car's battery sensor."),
    _s("Looks from", "Cards", "home model corner angle view", tab="screen"),
    _s("Use its own light tile style", "Cards", "room tiles", tab="screen"),
    _s("Top of the card", "Cards", "room scenes recent chosen", tab="screen"),
    _s("Next to the name", "Cards", "room badges humidity motion temperature open", tab="screen"),
    _s("Show the \"All off\" button", "Cards", "room all off", tab="screen", note="The room card's hideAllOff value."),
    _s("Lights on the card", "Cards", "room lights hide exclude", tab="screen", note="The room card's exclude list."),
    # Menu and Home tabs
    _s("Side of the screen", "Side menu", "menu left right side", tab="menu", path=("menuSide",), kind="choice", default="left",
       choices={"left": "Left", "right": "Right"}),
    _s("Side menu", "Buttons", "menu buttons views navigation", tab="menu", note="The menu list; use dashboard_save_screen."),
    _s("Menu buttons for guests", "Buttons", "guest guests guest room guest mode show to guests hide menu button cameras flights wifi visitor", tab="menu",
       note="Each menu item's guest: \"show\" keeps it for guests (guest mode and a Guest room screen), \"hide\" takes it away. "
            "Usual: a Guest room screen keeps only Weather; guest mode hides Family, Checkup, Network and Cameras. Cameras stay off until the host shows them."),
    _s("Guide button", "Buttons", "guide manual how this home works how it works explain why automation automations plain words guest sitter babysitter nanny parents handover new owners sell rent print help", tab="menu",
       note="A menu item of type manual: How this home works, the home's own manual in plain words (rooms, what to use, what happens by itself, notes), with guides for a guest, a sitter and new owners (Pro) that print."),
    _s("Rooms button", "Buttons", "rooms floors home menu button areas plan", tab="menu",
       note="A menu item of type rooms: it opens the floors and rooms page on the floor where the lights are on."),
    _s("Custom button", "Buttons", "custom button page pages popup pop up subview sub view tab my own cards icon mdi live line menu button second climate thermostat", tab="menu",
       note="A menu item of type page: page is the id of a screen with page true. opens is view (a full subview), popup or here (in place of the cards); older items use popup true. icon is one of ours or mdi:name with iconPath (the SVG path). show is an entity whose state the button shows. Climate, media, weather and page buttons can be added more than once."),
    _s("Calendar opens on the month", "Buttons", "calendar month wall calendar paper page list days week view open start", tab="menu",
       path=("theme", "views", "calendar", "month"), scope="house", kind="switch", default=False,
       note="The calendar page opens on the month, like a paper wall calendar, instead of the list of days. Every screen."),
    _s("More pages", "Buttons", "more pages extra page swipe subview sub view after weather cameras climate media room strip", tab="menu",
       note="theme.views.<view>.pages: ids of screens with page true that follow a full view (weather, thermostat, media, room, cameras, status...). A swipe goes through the view, its pages, then the next menu view."),
    _s("Home model", "Home model", "home model floor plan rooms 3d house", tab="home", pro="home"),
]

# Words that say what to do, not which setting.
FILLER = {"turn", "on", "off", "set", "the", "a", "an", "to", "please", "setting", "settings", "switch", "enable", "disable",
          "make", "change", "in", "dashboard", "studio", "of", "my", "it", "show", "hide", "stop", "start", "can", "you"}


def fold(text: str) -> str:
    """Lower case, without accents and quotes."""
    text = unicodedata.normalize("NFD", text)
    return "".join(c for c in text if unicodedata.category(c) != "Mn").lower().replace('"', "")


def _words(text: str) -> list[str]:
    return [w for w in re.split(r"[^\w]+", fold(text)) if w]


def score(query: str, s: Setting) -> float:
    """Like the Studio's Find a setting: every word must be found; the visible name counts most."""
    words = [w for w in _words(query) if w not in FILLER] or _words(query)
    if not words:
        return 0
    name = fold(s.name)
    name_words = _words(s.name)
    more = _words(f"{s.words} {s.section}")
    total = 0.0
    for w in words:
        if name.startswith(w):
            total += 100
        elif w in name_words or any(n.startswith(w) for n in name_words):
            total += 70
        elif w in name:
            total += 40
        elif any(m.startswith(w) for m in more):
            total += 25
        elif len(w) > 3 and any(difflib.SequenceMatcher(None, w, m).ratio() > 0.84 for m in name_words):
            total += 20  # a small typo in the name: "mornig"
        elif len(w) > 3 and any(difflib.SequenceMatcher(None, w, m).ratio() > 0.84 for m in more):
            total += 15  # a small typo in the other words
        else:
            return 0
    return total - len(name) / 100


def find(query: str, limit: int = 5) -> list[Setting]:
    found = sorted(((score(query, s), i, s) for i, s in enumerate(SETTINGS)), key=lambda x: (-x[0], x[1]))
    return [s for sc, _, s in found if sc > 0][:limit]


def closest(query: str, limit: int = 3) -> list[str]:
    """Names that are near what was said, for "Did you mean…?"."""
    names = {fold(s.name): s.name for s in SETTINGS}
    near = difflib.get_close_matches(fold(query), list(names), n=limit, cutoff=0.45)
    return [names[n] for n in near]


def by_name(name: str) -> Setting | None:
    want = fold(name).strip()
    for s in SETTINGS:
        if fold(s.name) == want:
            return s
    hits = find(name, 1)
    return hits[0] if hits else None


# ---------- Values ----------


def _get(doc: dict[str, Any], path: tuple[str, ...]) -> Any:
    for key in path:
        if not isinstance(doc, dict) or key not in doc:
            return None
        doc = doc[key]
    return doc


def read(s: Setting, layout: dict[str, Any]) -> Any:
    """The value now, the way the Studio shows it."""
    raw = _get(layout, s.path)
    if s.kind == "switch":
        if s.needs and _get(layout, s.needs) is None:
            return "off (needs " + " and ".join(by_path(n) for n in s.needs) + " first)"
        if s.path == ("rest",):
            return "on" if raw is not None else "off"
        if s.invert:
            return "off" if raw is True else "on"
        if s.on_unless_false:
            return "off" if raw is False else "on"
        return "on" if raw else "off"
    if s.path == ("screensaver",):
        if not raw:
            return "Off"
        kind = "Studio Sense" if raw.get("sense") else "Cards" if "cards" in raw else "Photos" if "photos" in raw or "media" in raw or "album" in raw else "Clock"
        return f"{kind}, after {raw.get('minutes', 5)} min"
    if raw is None:
        raw = s.default
    if s.kind == "choice":
        return s.choices.get(str(raw), str(raw))
    if s.kind == "size":
        return f"{round(float(raw) * 100)}%"
    return raw


def by_path(path: str) -> str:
    return next((s.name for s in SETTINGS if s.path == (path,)), path)


class SettingProblem(ValueError):
    """A value that does not fit; the message says what fits."""


def parse(s: Setting, value: Any) -> Any:
    """What the person said, as the value to store. None means "back to the default"."""
    text = fold(str(value)).strip()
    if s.kind == "switch":
        if isinstance(value, bool):
            on = value
        elif text in {"on", "yes", "true", "1", "enable", "enabled", "show"}:
            on = True
        elif text in {"off", "no", "false", "0", "disable", "disabled", "hide"}:
            on = False
        else:
            raise SettingProblem(f'{s.name} is a switch: say "on" or "off".')
        return on
    if s.kind == "choice":
        for key, label in s.choices.items():
            if text in {fold(key), fold(label), fold(key).replace("_", " ")}:
                return key
        if s.path == ("viewClose",) and (m := re.fullmatch(r"(\d+)\s*(s|sec|seconds?|m|min|minutes?)?", text)):
            seconds = int(m[1]) * (60 if m[2] and m[2].startswith("m") else 1)
            if str(seconds) in s.choices:
                return str(seconds)
        raise SettingProblem(f"{s.name} can be: {', '.join(s.choices.values())}.")
    if s.kind == "color":
        if text in {"reset", "default"}:
            return None
        if re.fullmatch(r"#[0-9a-f]{6}", text):
            return text
        raise SettingProblem(f'{s.name} is a color, such as "#ff9f0a".')
    if text in {"reset", "default", "normal"}:
        return None
    m = re.fullmatch(r"(-?\d+(?:\.\d+)?)\s*(%|px)?", text)
    if not m:
        raise SettingProblem(f"{s.name} needs a number.")
    n = float(m[1])
    if s.kind == "size" and (m[2] == "%" or n > 3):
        n = n / 100
    if not s.low <= n <= s.high:
        shown = (lambda v: f"{round(v * 100)}%") if s.kind == "size" else (lambda v: f"{v:g}")
        raise SettingProblem(f"{s.name} goes from {shown(s.low)} to {shown(s.high)}.")
    return int(n) if s.kind == "number" else round(n, 2)


def write(s: Setting, layout: dict[str, Any], value: Any) -> None:
    """Puts the parsed value in the layout the way the Studio does: a default value is removed, not stored."""
    if s.path == ("screensaver",):
        if value == "off":
            layout.pop("screensaver", None)
        else:
            old = layout.get("screensaver") or {}
            layout["screensaver"] = {"minutes": old.get("minutes", 5)}
        return
    if s.path == ("rest",):
        if value:
            layout.setdefault("rest", {})
        else:
            layout.pop("rest", None)
        return
    if s.needs and _get(layout, s.needs) is None:
        raise SettingProblem(f"Turn on {' and '.join(by_path(n) for n in s.needs)} first.")
    if s.kind == "switch":
        if s.invert:
            value = not value
            store = True if value else None
        elif s.on_unless_false:
            store = None if value else False
        else:
            store = True if value else None
    elif s.kind == "choice":
        store = None if value == s.default else value
        if s.path == ("viewClose",) and store is not None:
            store = int(store)
    else:
        store = value
    parents = s.path[:-1]
    doc = layout
    chain = []
    for key in parents:
        chain.append((doc, key))
        doc = doc.setdefault(key, {})
    if store is None:
        doc.pop(s.path[-1], None)
    else:
        doc[s.path[-1]] = store
    # Empty objects go away, as in the Studio.
    for parent, key in reversed(chain):
        if parent.get(key) == {}:
            parent.pop(key)
