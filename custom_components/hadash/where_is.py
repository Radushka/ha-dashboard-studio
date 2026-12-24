"""Where is it? The house remembers where things are, and anyone in the family can ask (free).

"Okay Nabu, the Christmas lights are in the garage, on the top shelf." Months later: "Okay Nabu, where are the
Christmas lights?" The wall answers aloud: "The Christmas lights are in the garage, on the top shelf. Radu told me
3 months ago." It needs no smart device at all.

Private things (passports, spare keys, money, medicine) are kept apart:
1. The wall never says or shows their place. It suggests "private" by itself for words like passport, key or money,
   and anyone can say "only for me" or "keep it private" at the end.
2. When someone asks, Voice ID (voice_id.py) says who talks, and the place goes to THAT person's phone: "I sent it
   to your phone, Radu." The voice only chooses the phone; the phone is the lock. A copied voice gets nothing,
   because the answer goes to the real person's pocket (our rule: a voice alone never gives rights).
3. An unknown voice hears "I cannot help with that", and the person who told the wall gets a note on their phone.
4. "Only for me": only that person's voice, and only to that person's phone.

Guests (guest mode, a rental stay, a Guest room tablet) get no answers and cannot change the list.

Sentences: en, fr, de, es, nl. Tell: "the X is/are in|on|under|behind|next to Y", "I put the X in Y". Ask: "where is
the X", "where did I put the X" (only for things the house knows, so other questions still reach Assist). Forget:
"forget where the X is".
"""

from __future__ import annotations

import difflib
import logging
import re
import secrets
import time
from collections.abc import Callable
from typing import Any

import voluptuous as vol

from homeassistant.components import websocket_api
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import STORAGE_VERSION

_LOGGER = logging.getLogger(__name__)

WHERE = "hadash_where_is"
STORAGE_KEY = "hadash.where_is"
MAX_THINGS = 500
MAX_TEXT = 120
# One note per thing to its owner for unknown askers, at most this often.
NOTE_EVERY_S = 600

# Words that make a thing private by themselves (the person can still say "for everyone").
PRIVATE_WORDS = {
    # en
    "passport", "passports", "key", "keys", "spare key", "money", "cash", "medicine", "medicines", "medication",
    "pills", "jewelry", "jewellery", "jewels", "ring", "rings", "gold", "will", "documents", "papers",
    "birth certificate", "certificate", "password", "passwords", "safe", "gun", "pistol", "rifle", "ammo",
    "credit card", "bank card", "cards", "checkbook", "chequebook", "savings", "deed", "ids", "id card",
    # fr
    "passeport", "passeports", "cle", "cles", "clef", "clefs", "argent", "especes", "medicament", "medicaments",
    "bijoux", "bague", "or", "testament", "papiers", "carte bancaire", "mot de passe", "coffre", "coffre fort",
    # de
    "pass", "reisepass", "schlussel", "schluessel", "geld", "bargeld", "medikamente", "tabletten", "schmuck",
    "dokumente", "papiere", "passwort", "tresor", "waffe",
    # es
    "pasaporte", "pasaportes", "llave", "llaves", "dinero", "efectivo", "medicina", "medicinas", "medicamentos",
    "joyas", "anillo", "testamento", "documentos", "contrasena", "caja fuerte", "arma",
    # nl
    "paspoort", "paspoorten", "sleutel", "sleutels", "contant", "medicijnen", "pillen", "sieraden",
    "documenten", "papieren", "wachtwoord", "kluis", "wapen",
}

# Said at the end of the place: who may know.
ONLY_ME = re.compile(
    r"[,.;]?\s*(?:and\s+|et\s+|und\s+|y\s+|en\s+)?(?:(?:it is |it's |this is )?(?:only|just) for me|"
    r"(?:seulement|juste|uniquement) pour moi|nur fur mich|nur für mich|solo para mi|solo para mí|sólo para mí|"
    r"alleen voor mij)\s*[.!]?$",
    re.I,
)
PRIVATE = re.compile(
    r"[,.;]?\s*(?:and\s+|et\s+|und\s+|y\s+|en\s+)?(?:keep (?:it|that|this) (?:private|secret)|(?:it is |it's )?(?:private|secret)|"
    r"(?:c'est |c est )?(?:prive|privé|secret)|garde(?:-le| le)? secret|(?:das ist )?privat|geheim|(?:es )?privado|secreto|"
    r"(?:het is )?(?:prive|privé|geheim))\s*[.!]?$",
    re.I,
)
EVERYONE = re.compile(
    r"[,.;]?\s*(?:and\s+)?(?:(?:it is |it's )?(?:for everyone|not private|not secret)|pour tout le monde|pas prive|pas privé|"
    r"fur alle|für alle|nicht privat|para todos|no es privado|voor iedereen|niet prive|niet privé)\s*[.!]?$",
    re.I,
)

# Words a thing's name may start with, left out when names are matched: "my keys" is "keys".
LEAD = {
    "the", "my", "our", "his", "her", "their", "your", "a", "an", "some",
    "le", "la", "les", "l", "mon", "ma", "mes", "notre", "nos", "ton", "ta", "tes", "un", "une", "des",
    "der", "die", "das", "den", "dem", "mein", "meine", "meinen", "unser", "unsere", "ein", "eine",
    "el", "los", "las", "mi", "mis", "nuestro", "nuestra", "nuestros", "nuestras", "tu", "tus",
    "de", "het", "mijn", "onze", "ons", "jouw", "een",
}
# A place must not be a state: "the heating is on low" is not a place.
# A thing's name may not start like a question or a command.
NOT_A_THING = {
    "what", "whats", "who", "which", "where", "how", "why", "when", "there", "it", "this", "that", "everything",
    "nothing", "someone", "anyone", "everyone", "somebody", "anybody", "everybody", "nobody", "time", "weather",
    "temperature", "timer", "alarm", "calendar", "light", "lights", "tv", "television", "music", "volume", "door", "garage door",
    "que", "qui", "quoi", "was", "wer", "wie", "wo", "quien", "como", "wat", "waar",
}
STATE_WORDS = {"on", "off", "low", "high", "max", "min", "mute", "open", "closed", "full", "empty", "auto", "pause"}

# ---- Sentences ----
# Each language: the prepositions and the telling forms. {p} is any preposition; the answer says "in", "on" or
# "under" as it was said (prep_of).
# The article is required when telling: a sentence that starts with a free word ("what is on my calendar") must
# never be taken from Assist. All matching sentence triggers win over Assist's own intents, so they must be narrow.
ART = {
    "en": "(the|my|our|his|her|their)",
    "fr": "(le |la |les |l'|mon |ma |mes |notre |nos )",
    "de": "(der|die|das|den|mein|meine|meinen|unser|unsere)",
    "es": "(el|la|los|las|mi|mis|nuestro|nuestra|nuestros|nuestras)",
    "nl": "(de|het|mijn|onze|ons)",
}
PREPS = {
    "en": ["in", "on", "under", "behind", "inside", "next to", "beside", "above", "below", "at", "on top of", "in front of", "between"],
    "fr": ["dans", "sur", "sous", "derrière", "derriere", "à côté de", "a cote de", "au", "aux", "à", "a", "en haut de", "devant", "entre", "chez"],
    "de": ["in", "im", "auf", "unter", "hinter", "neben", "bei", "beim", "über", "ueber", "vor", "zwischen", "oben auf"],
    "es": ["en", "sobre", "debajo de", "detrás de", "detras de", "junto a", "al lado de", "dentro de", "encima de", "delante de", "entre"],
    "nl": ["in", "op", "onder", "achter", "naast", "bij", "boven", "voor", "tussen", "bovenop"],
}
TELL = {
    "en": [
        "{a} {what} (is|are|is kept|are kept|is now|are now|is stored|are stored) {p} {where}",
        "(I|we) (put|left|placed|keep|hid|stored|moved) {a} {what} {p} {where}",
        "remember [that] {a} {what} (is|are) {p} {where}",
    ],
    "fr": [
        "{a}{what} (est|sont|se trouve|se trouvent|est rangé|sont rangés) {p} {where}",
        "(j'ai|on a) (mis|rangé|range|laissé|laisse|caché|cache) {a}{what} {p} {where}",
        "(retiens|souviens-toi) que {a}{what} (est|sont) {p} {where}",
    ],
    "de": [
        "{a} {what} (ist|sind|liegt|liegen|steht|stehen|hängt|hängen) {p} {where}",
        "(ich habe|wir haben) {a} {what} {p} {where} (gelegt|gestellt|versteckt|verstaut)",
        "merk dir [dass] {a} {what} {p} {where} (ist|sind|liegt|liegen)",
    ],
    "es": [
        "{a} {what} (está|esta|están|estan|se guarda|se guardan) {p} {where}",
        "(puse|guardé|guarde|dejé|deje|escondí|escondi) {a} {what} {p} {where}",
        "recuerda que {a} {what} (está|esta|están|estan) {p} {where}",
    ],
    "nl": [
        "{a} {what} (is|zijn|ligt|liggen|staat|staan|hangt|hangen) {p} {where}",
        "(ik heb|we hebben) {a} {what} {p} {where} (gelegd|gezet|verstopt|opgeborgen)",
        "onthoud dat {a} {what} {p} {where} (is|zijn|ligt|liggen)",
    ],
}
# Asking is registered once per known thing ({n} = its names), never with a free word: "where is the nearest
# pharmacy" must still reach Assist or the AI, and only the house's own things answer here.
ASK = [
    "where (is|are|'s) [the|my|our|his|her|their] {n}",
    "where did (I|we|you|someone) put [the|my|our] {n}",
    "(do you know|tell me|remind me) where [the|my|our] {n} (is|are)",
    "(where can I|where do I|where do we) find [the|my|our] {n}",
    "(où|ou) (est|sont|se trouve|se trouvent) [le |la |les |l'|mon |ma |mes |notre |nos ]{n}",
    "(où|ou) (j'ai|ai-je|on a|est-ce que j'ai) (mis|rangé|range) [le |la |les |l'|mon |ma |mes ]{n}",
    "wo (ist|sind|liegt|liegen) [der|die|das|mein|meine|unser|unsere] {n}",
    "wo habe ich [den|die|das|meinen|meine|mein] {n} (hingelegt|gelassen|hin)",
    "(dónde|donde) (está|esta|están|estan) [el|la|los|las|mi|mis|nuestro|nuestra] {n}",
    "(dónde|donde) (puse|guardé|guarde|dejé|deje) [el|la|los|las|mi|mis] {n}",
    "waar (is|zijn|ligt|liggen|staat|staan) [de|het|mijn|onze|ons] {n}",
    "waar heb ik [de|het|mijn] {n} (gelaten|gelegd|neergelegd)",
]
FORGET = [
    "forget where [the|my|our] {what} (is|are)",
    "oublie (où|ou) (est|sont) [le |la |les |l'|mon |ma |mes ]{what}",
    "vergiss wo [der|die|das|mein|meine] {what} (ist|sind|liegt|liegen)",
    "olvida (dónde|donde) (está|esta|están|estan) [el|la|los|las|mi|mis] {what}",
    "vergeet waar [de|het|mijn] {what} (is|zijn|ligt|liggen)",
]
PLURAL = re.compile(r"\b(are|sont|se trouvent|sind|liegen|stehen|hängen|están|estan|se guardan|zijn|liggen|staan|hangen)\b", re.I)

TEXT: dict[str, dict[str, str]] = {
    "is": {"en": "{what} is {where}.", "fr": "{what} : {where}.", "de": "{what}: {where}.", "es": "{what}: {where}.", "nl": "{what}: {where}."},
    "are": {"en": "{what} are {where}.", "fr": "{what} : {where}.", "de": "{what}: {where}.", "es": "{what}: {where}.", "nl": "{what}: {where}."},
    "told": {"en": "{who} told me {when}.", "fr": "{who} me l'a dit {when}.", "de": "{who} hat es mir {when} gesagt.", "es": "{who} me lo dijo {when}.", "nl": "{who} vertelde het me {when}."},
    "told_me": {"en": "I was told {when}.", "fr": "On me l'a dit {when}.", "de": "Das wurde mir {when} gesagt.", "es": "Me lo dijeron {when}.", "nl": "Dat hoorde ik {when}."},
    "today": {"en": "today", "fr": "aujourd'hui", "de": "heute", "es": "hoy", "nl": "vandaag"},
    "yesterday": {"en": "yesterday", "fr": "hier", "de": "gestern", "es": "ayer", "nl": "gisteren"},
    "days": {"en": "{n} days ago", "fr": "il y a {n} jours", "de": "vor {n} Tagen", "es": "hace {n} días", "nl": "{n} dagen geleden"},
    "weeks": {"en": "{n} weeks ago", "fr": "il y a {n} semaines", "de": "vor {n} Wochen", "es": "hace {n} semanas", "nl": "{n} weken geleden"},
    "months": {"en": "{n} months ago", "fr": "il y a {n} mois", "de": "vor {n} Monaten", "es": "hace {n} meses", "nl": "{n} maanden geleden"},
    "month": {"en": "a month ago", "fr": "il y a un mois", "de": "vor einem Monat", "es": "hace un mes", "nl": "een maand geleden"},
    "year": {"en": "over a year ago", "fr": "il y a plus d'un an", "de": "vor über einem Jahr", "es": "hace más de un año", "nl": "meer dan een jaar geleden"},
    "saved": {"en": "Got it. {line}", "fr": "C'est noté. {line}", "de": "Alles klar. {line}", "es": "Entendido. {line}", "nl": "Begrepen. {line}"},
    "moved": {"en": "Got it, I changed it. {line}", "fr": "C'est noté, j'ai changé. {line}", "de": "Alles klar, geändert. {line}", "es": "Entendido, lo cambié. {line}", "nl": "Begrepen, ik heb het aangepast. {line}"},
    "saved_private": {
        "en": "Got it. I keep where {what} {verb} private. When you ask, I send it to your phone.",
        "fr": "C'est noté. Je garde l'endroit de {what} privé. Quand vous demandez, je l'envoie sur votre téléphone.",
        "de": "Alles klar. Wo {what} {verb}, bleibt privat. Wenn du fragst, schicke ich es an dein Handy.",
        "es": "Entendido. Guardo en privado dónde {verb} {what}. Cuando preguntes, lo envío a tu teléfono.",
        "nl": "Begrepen. Waar {what} {verb}, houd ik privé. Als je het vraagt, stuur ik het naar je telefoon.",
    },
    "saved_only": {
        "en": "Got it, only for you, {name}. When you ask, I send it to your phone.",
        "fr": "C'est noté, seulement pour vous, {name}. Quand vous demandez, je l'envoie sur votre téléphone.",
        "de": "Alles klar, nur für dich, {name}. Wenn du fragst, schicke ich es an dein Handy.",
        "es": "Entendido, solo para ti, {name}. Cuando preguntes, lo envío a tu teléfono.",
        "nl": "Begrepen, alleen voor jou, {name}. Als je het vraagt, stuur ik het naar je telefoon.",
    },
    "only_unknown": {
        "en": "Got it. I do not know your voice yet, so I keep it private for the family.",
        "fr": "C'est noté. Je ne connais pas encore votre voix, donc je le garde privé pour la famille.",
        "de": "Alles klar. Ich kenne deine Stimme noch nicht, also bleibt es privat für die Familie.",
        "es": "Entendido. Todavía no conozco tu voz, así que lo guardo en privado para la familia.",
        "nl": "Begrepen. Ik ken je stem nog niet, dus ik houd het privé voor het gezin.",
    },
    "sent": {
        "en": "I sent it to your phone, {name}.",
        "fr": "Je l'ai envoyé sur votre téléphone, {name}.",
        "de": "Ich habe es an dein Handy geschickt, {name}.",
        "es": "Lo envié a tu teléfono, {name}.",
        "nl": "Ik heb het naar je telefoon gestuurd, {name}.",
    },
    "sent_other": {
        "en": "I sent the private one to your phone, {name}.",
        "fr": "J'ai envoyé l'autre, qui est privé, sur votre téléphone, {name}.",
        "de": "Das Private habe ich an dein Handy geschickt, {name}.",
        "es": "El privado lo envié a tu teléfono, {name}.",
        "nl": "Het privé deel heb ik naar je telefoon gestuurd, {name}.",
    },
    "no_phone": {
        "en": "I know, but it is private and you have no phone in Home Assistant for me to send it to.",
        "fr": "Je sais, mais c'est privé et vous n'avez pas de téléphone dans Home Assistant où l'envoyer.",
        "de": "Ich weiß es, aber es ist privat, und du hast kein Handy in Home Assistant, an das ich es schicken kann.",
        "es": "Lo sé, pero es privado y no tienes un teléfono en Home Assistant para enviarlo.",
        "nl": "Ik weet het, maar het is privé en je hebt geen telefoon in Home Assistant om het naartoe te sturen.",
    },
    "cannot": {"en": "I cannot help with that.", "fr": "Je ne peux pas vous aider avec ça.", "de": "Dabei kann ich nicht helfen.", "es": "No puedo ayudarte con eso.", "nl": "Daar kan ik niet mee helpen."},
    "guests": {
        "en": "I only keep things for the family.",
        "fr": "Je ne garde ces choses que pour la famille.",
        "de": "Das merke ich mir nur für die Familie.",
        "es": "Solo guardo estas cosas para la familia.",
        "nl": "Dat onthoud ik alleen voor het gezin.",
    },
    "unknown": {
        "en": "I do not know where {what} {verb} yet. When you put it away, tell me, for example: {what} {verb} in the drawer.",
        "fr": "Je ne sais pas encore où {verb} {what}. Quand vous le rangez, dites-le-moi.",
        "de": "Ich weiß noch nicht, wo {what} {verb}. Wenn du es wegräumst, sag es mir.",
        "es": "Todavía no sé dónde {verb} {what}. Cuando lo guardes, dímelo.",
        "nl": "Ik weet nog niet waar {what} {verb}. Als je het opbergt, vertel het me.",
    },
    "forgot": {"en": "Okay, I forgot where {what} {verb}.", "fr": "D'accord, j'ai oublié {what}.", "de": "Okay, {what} habe ich vergessen.", "es": "Vale, olvidé {what}.", "nl": "Oké, {what} ben ik vergeten."},
    "full": {"en": "I already keep 500 things. Ask me to forget some first.", "fr": "Je garde déjà 500 choses.", "de": "Ich merke mir schon 500 Dinge.", "es": "Ya guardo 500 cosas.", "nl": "Ik onthoud al 500 dingen."},
    "phone_title": {"en": "Where is it", "fr": "Où est-ce", "de": "Wo ist es", "es": "Dónde está", "nl": "Waar is het"},
    "note": {
        "en": "Someone asked {wall} where {what} {verb}. I did not say.",
        "fr": "Quelqu'un a demandé à {wall} où {verb} {what}. Je n'ai rien dit.",
        "de": "Jemand hat {wall} gefragt, wo {what} {verb}. Ich habe es nicht gesagt.",
        "es": "Alguien preguntó a {wall} dónde {verb} {what}. No lo dije.",
        "nl": "Iemand vroeg {wall} waar {what} {verb}. Ik heb het niet gezegd.",
    },
    "a_wall": {"en": "a voice assistant", "fr": "un assistant vocal", "de": "einen Sprachassistenten", "es": "un asistente de voz", "nl": "een spraakassistent"},
    "v_is": {"en": "is", "fr": "est", "de": "ist", "es": "está", "nl": "is"},
    "v_are": {"en": "are", "fr": "sont", "de": "sind", "es": "están", "nl": "zijn"},
}


def lang_of(language: str | None) -> str:
    return (language or "en").split("-")[0].lower()


def say(key: str, language: str | None, **args: Any) -> str:
    return TEXT[key].get(lang_of(language), TEXT[key]["en"]).format(**args)


def plain(value: str) -> str:
    from .voice import plain as _plain

    return _plain(value)


def _one(word: str) -> str:
    """A rough singular, good enough to match "passport" with "passports" and "boxes" with "box"."""
    if len(word) > 4 and word.endswith("es") and word[-3] in "sxz":
        return word[:-2]
    if len(word) > 3 and word.endswith("s") and not word.endswith("ss"):
        return word[:-1]
    return word


def key_of(what: str) -> str:
    """The name of a thing, for matching: plain words, no "the/my", each word singular."""
    words = plain(what).split()
    while words and words[0] in LEAD:
        words = words[1:]
    # Only the last word: "Christmas lights" is "christmas light", not "christma light".
    return " ".join([*words[:-1], _one(words[-1])]) if words else ""


def tidy(what: str) -> str:
    """The name as the person said it, without "the/my": "my passports" -> "passports"."""
    words = " ".join(str(what).strip().strip(".,!?").split())
    parts = words.split(" ")
    while len(parts) > 1 and plain(parts[0]) in LEAD:
        parts = parts[1:]
    out = " ".join(parts)
    # French "l'": "l'aspirateur" -> "aspirateur".
    out = re.sub(r"^(l'|l’)", "", out, flags=re.I)
    return out[:MAX_TEXT]


def private_by_words(what: str) -> bool:
    key = plain(what)
    one = key_of(what)
    words = set(key.split()) | set(one.split())
    return any(w in PRIVATE_WORDS for w in words) or key in PRIVATE_WORDS or one in PRIVATE_WORDS or any(
        p in key for p in PRIVATE_WORDS if " " in p
    )


def split_place(where: str) -> tuple[str, str | None]:
    """The place and who may know: (place, "only" | "private" | "everyone" | None)."""
    where = " ".join(str(where).split()).strip()
    for pattern, flag in ((ONLY_ME, "only"), (EVERYONE, "everyone"), (PRIVATE, "private")):
        m = pattern.search(where)
        if m and m.start() > 0:
            return where[: m.start()].strip().rstrip(",;."), flag
    return where.rstrip(".!"), None


def the_name(what: str, language: str | None) -> str:
    """ "passports" -> "the passports" in English; the other languages say the name as it was told."""
    if lang_of(language) == "en":
        return f"the {what}"
    return what


def ago(at: str | None, language: str | None) -> str | None:
    when = dt_util.parse_datetime(at) if at else None
    if when is None:
        return None
    days = (dt_util.now().date() - dt_util.as_local(when).date()).days
    if days <= 0:
        return say("today", language)
    if days == 1:
        return say("yesterday", language)
    if days < 14:
        return say("days", language, n=days)
    if days < 30:
        return say("weeks", language, n=days // 7)
    if days < 60:
        return say("month", language)
    if days < 365:
        return say("months", language, n=days // 30)
    return say("year", language)


def first_name(hass: HomeAssistant, person: str | None) -> str:
    state = hass.states.get(person) if person else None
    name = str(state.attributes.get("friendly_name") or "") if state else ""
    return name.split()[0] if name else ""


class WhereIs:
    """The things of the house: {id: {what, key, where, many, private, only, by, at, lang}}."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self._store: Store[dict[str, Any]] = Store(hass, STORAGE_VERSION, STORAGE_KEY)
        self.things: dict[str, dict[str, Any]] = {}
        self._listeners: list[Callable[[dict[str, Any]], None]] = []
        self._noted: dict[str, float] = {}
        # The voice sentences follow the list (one "where is" sentence group per thing).
        self.on_change: list[Callable[[], None]] = []

    async def async_load(self) -> None:
        data = await self._store.async_load() or {}
        self.things = data.get("things", {}) if isinstance(data, dict) else {}

    def _save(self) -> None:
        self._store.async_delay_save(lambda: {"things": self.things}, 1)
        for change in list(self.on_change):
            change()
        state = self.state()
        for listener in list(self._listeners):
            listener(state)

    def find(self, what: str) -> list[dict[str, Any]]:
        """The things this name means: the same name first, else names that hold its words, else a close spelling."""
        key = key_of(what)
        if not key:
            return []
        exact = [t for t in self.things.values() if t["key"] == key]
        if exact:
            return exact
        words = set(key.split())
        holding = [t for t in self.things.values() if words <= set(t["key"].split()) or set(t["key"].split()) <= words]
        if holding:
            return sorted(holding, key=lambda t: t["at"], reverse=True)[:3]
        keys = {t["key"]: t for t in self.things.values()}
        close = difflib.get_close_matches(key, list(keys), n=1, cutoff=0.8)
        return [keys[close[0]]] if close else []

    def tell(self, what: str, where: str, *, many: bool, private: bool | None, only: str | None, by: str | None, language: str | None) -> dict[str, Any]:
        """Keep (or move) one thing. private None: keep what the thing was, or decide by its words."""
        name = tidy(what)
        key = key_of(name)
        if not key or not where:
            return {"ok": False, "reason": "empty"}
        old = next((t for t in self.things.values() if t["key"] == key), None)
        if old is None and len(self.things) >= MAX_THINGS:
            return {"ok": False, "reason": "full"}
        if private is None:
            private = old["private"] if old is not None else private_by_words(name)
        if only:
            private = True
        thing = old or {"id": secrets.token_hex(4)}
        thing.update(
            {
                "what": name,
                "key": key,
                "where": where[:MAX_TEXT],
                "many": many,
                "private": bool(private),
                "only": only or (old.get("only") if old is not None and private else None),
                "by": by,
                "at": dt_util.utcnow().isoformat(),
                "lang": lang_of(language),
            }
        )
        self.things[thing["id"]] = thing
        self._save()
        return {"ok": True, "moved": old is not None, "thing": thing}

    def forget(self, thing_id: str) -> bool:
        if self.things.pop(thing_id, None) is None:
            return False
        self._save()
        return True

    def may_note(self, thing_id: str) -> bool:
        now = time.monotonic()
        if now - self._noted.get(thing_id, -NOTE_EVERY_S) < NOTE_EVERY_S:
            return False
        self._noted[thing_id] = now
        return True

    @staticmethod
    def public(thing: dict[str, Any]) -> dict[str, Any]:
        """A thing for a screen: the place of a private thing never leaves Home Assistant."""
        out = {k: thing.get(k) for k in ("id", "what", "many", "private", "only", "by", "at")}
        out["where"] = None if thing.get("private") else thing.get("where")
        return out

    def state(self) -> dict[str, Any]:
        things = sorted(self.things.values(), key=lambda t: t["what"].lower())
        return {"things": [self.public(t) for t in things]}


# ---- Who asks ----


async def heard_voice(hass: HomeAssistant, device_id: str | None) -> str | None:
    """The person whose voice Voice ID knew in this question, on a wall tablet; never a guess."""
    from .satellite import VOICE_FRESH_S, speaker_wait, tablet_of  # noqa: PLC0415

    tablet = tablet_of(hass, device_id)
    if tablet is None:
        return None
    await speaker_wait(hass, device_id)
    if tablet.voice and tablet.voice_at and time.monotonic() - tablet.voice_at < VOICE_FRESH_S:
        return tablet.voice
    return None


def person_of_user(hass: HomeAssistant, user_id: str | None) -> str | None:
    """The person of a signed-in Home Assistant user (the Assist button in the app on their own phone)."""
    if not user_id:
        return None
    for state in hass.states.async_all("person"):
        if state.attributes.get("user_id") == user_id:
            return state.entity_id
    return None


async def asker_of(hass: HomeAssistant, device_id: str | None, user_id: str | None) -> str | None:
    """Who asks: their voice on a wall tablet, or their own login in the app. A wall's login never counts: walls
    are often signed in as an administrator, and anyone can walk up to a wall."""
    from .satellite import tablet_of  # noqa: PLC0415

    if device_id and tablet_of(hass, device_id) is not None:
        return await heard_voice(hass, device_id)
    if device_id:
        # A voice speaker (Voice PE and others): nobody is known.
        return None
    return person_of_user(hass, user_id)


def guests_at(hass: HomeAssistant, device_id: str | None) -> bool:
    """Guests are here (guest mode, a rental stay), or the question comes from a Guest room tablet."""
    from .camera_ask import guests_here  # noqa: PLC0415

    if guests_here(hass):
        return True
    from .guest_room import GUEST_ROOM  # noqa: PLC0415

    room = hass.data.get(GUEST_ROOM)
    if room is None or not device_id:
        return False
    try:
        from .assistant import shown_screen  # noqa: PLC0415

        shown = shown_screen(hass, device_id)
        settings = room.room_of(shown[0]) if shown else None
    except Exception:  # noqa: BLE001 - no screen known: not a Guest room
        return False
    return bool(settings) and bool(settings.get("on"))


def wall_name(hass: HomeAssistant, device_id: str | None, language: str | None) -> str:
    from .satellite import tablet_of  # noqa: PLC0415

    tablet = tablet_of(hass, device_id)
    return f"the {tablet.name} wall" if tablet is not None and lang_of(language) == "en" else (tablet.name if tablet else say("a_wall", language))


async def send_to_phones(hass: HomeAssistant, person: str, title: str, message: str) -> bool:
    from .phones import phones_of  # noqa: PLC0415

    phones = phones_of(hass, person)
    for phone in phones:
        try:
            await hass.services.async_call("notify", phone["service"], {"title": title, "message": message}, blocking=True)
        except Exception:  # noqa: BLE001 - one phone never stops the others
            _LOGGER.debug("Where is it: could not reach %s", phone["service"], exc_info=True)
    return bool(phones)


async def owners_of(hass: HomeAssistant, thing: dict[str, Any]) -> list[str]:
    """Who hears that someone unknown asked: the person who told the wall, else the administrators."""
    if thing.get("only"):
        return [thing["only"]]
    if thing.get("by"):
        return [thing["by"]]
    out = []
    for state in hass.states.async_all("person"):
        user_id = state.attributes.get("user_id")
        user = await hass.auth.async_get_user(user_id) if user_id else None
        if user is not None and user.is_admin:
            out.append(state.entity_id)
    return out


def line_of(thing: dict[str, Any], language: str | None) -> str:
    what = the_name(thing["what"], language)
    return say("are" if thing.get("many") else "is", language, what=what[:1].upper() + what[1:], where=thing["where"])


def verb(thing_or_many: Any, language: str | None) -> str:
    many = thing_or_many.get("many") if isinstance(thing_or_many, dict) else bool(thing_or_many)
    return say("v_are" if many else "v_is", language)


# ---- Voice ----


async def async_voice_tell(
    hass: HomeAssistant,
    what: str,
    prep: str,
    where: str,
    *,
    text: str = "",
    device_id: str | None = None,
    user_id: str | None = None,
    language: str | None = None,
) -> str | None:
    store: WhereIs = hass.data[WHERE]
    place, flag = split_place(where)
    name = tidy(what)
    if not place or plain(place) in STATE_WORDS or not key_of(name) or plain(name) in NOT_A_THING or plain(name).split()[0] in NOT_A_THING:
        return None
    teller = await asker_of(hass, device_id, user_id)
    if teller is None and guests_at(hass, device_id):
        return say("guests", language)
    many = bool(PLURAL.search(text)) if text else plain(tidy(what)).endswith("s")
    private = {"private": True, "everyone": False, "only": True}.get(flag or "", None)
    only = teller if flag == "only" else None
    full_place = f"{prep} {place}".strip()
    result = store.tell(what, full_place, many=many, private=private, only=only, by=teller, language=language)
    if not result["ok"]:
        return say("full", language) if result["reason"] == "full" else None
    thing = result["thing"]
    if flag == "only" and teller is None:
        return say("only_unknown", language)
    if thing["only"]:
        return say("saved_only", language, name=first_name(hass, thing["only"]))
    if thing["private"]:
        return say("saved_private", language, what=the_name(thing["what"], language), verb=verb(thing, language))
    return say("moved" if result["moved"] else "saved", language, line=line_of(thing, language))


async def async_voice_ask(
    hass: HomeAssistant, what: str, *, device_id: str | None = None, user_id: str | None = None, language: str | None = None
) -> str:
    store: WhereIs = hass.data[WHERE]
    found = store.find(what)
    asker = await asker_of(hass, device_id, user_id)
    guests = guests_at(hass, device_id)
    if guests and asker is None:
        return say("cannot", language)
    if not found:
        name = tidy(what)
        return say("unknown", language, what=the_name(name, language), verb=verb(plain(name).endswith("s"), language))

    aloud = [t for t in found if not t["private"]]
    secret = [t for t in found if t["private"]]
    parts = [line_of(t, language) for t in aloud]
    # Only the newest one says who told the wall and when: a list of three must stay short.
    if len(aloud) == 1:
        when = ago(aloud[0].get("at"), language)
        who = first_name(hass, aloud[0].get("by"))
        if when:
            parts.append(say("told", language, who=who, when=when) if who else say("told_me", language, when=when))
    if secret:
        mine = [t for t in secret if asker is not None and (not t.get("only") or t["only"] == asker)]
        refused = [t for t in secret if t not in mine]
        if mine:
            message = " ".join(line_of(t, language) for t in mine)
            if await send_to_phones(hass, asker, say("phone_title", language), message):  # type: ignore[arg-type]
                parts.append(say("sent_other" if aloud else "sent", language, name=first_name(hass, asker)))
            else:
                parts.append(say("no_phone", language))
        if refused:
            for t in refused:
                if store.may_note(t["id"]):
                    note = say("note", language, wall=wall_name(hass, device_id, language), what=the_name(t["what"], language), verb=verb(t, language))
                    for owner in await owners_of(hass, t):
                        if owner != asker:
                            await send_to_phones(hass, owner, say("phone_title", language), note)
            if not aloud and not mine:
                return say("cannot", language)
    return " ".join(parts)


async def async_voice_forget(hass: HomeAssistant, what: str, *, device_id: str | None = None, user_id: str | None = None, language: str | None = None) -> str:
    store: WhereIs = hass.data[WHERE]
    found = store.find(what)
    asker = await asker_of(hass, device_id, user_id)
    if asker is None and guests_at(hass, device_id):
        return say("guests", language)
    name = tidy(what)
    exact = [t for t in found if t["key"] == key_of(name)] or found[:1]
    if not exact:
        return say("unknown", language, what=the_name(name, language), verb=verb(plain(name).endswith("s"), language))
    thing = exact[0]
    # A private thing is forgotten only by someone the wall knows: a stranger must not wipe the family's memory.
    if thing["private"] and (asker is None or (thing.get("only") and thing["only"] != asker)):
        return say("cannot", language)
    store.forget(thing["id"])
    return say("forgot", language, what=the_name(thing["what"], language), verb=verb(thing, language))


def ask_names(what: str) -> list[str]:
    """How a thing can be said: as told (with accents), plain, and singular or plural."""
    spoken = " ".join(re.sub(r"[^\w' ]+", " ", tidy(what).lower()).split())
    names = {spoken, plain(spoken), key_of(spoken)}
    one = key_of(spoken)
    names.add(one + "s" if not one.endswith("s") else one)
    return sorted(n for n in names if n and not re.search(r"[\[\](){}<>|]", n))


def ask_sentences(what: str) -> list[str]:
    names = ask_names(what)
    n = names[0] if len(names) == 1 else "(" + "|".join(names) + ")"
    return [form.replace("{n}", n) for form in ASK]


def tell_sentences() -> list[str]:
    """One sentence group for every language: the preposition is found again in what was said (prep_of)."""
    out = []
    for language, forms in TELL.items():
        preps = "(" + "|".join(sorted(set(PREPS[language]), key=len, reverse=True)) + ")"
        out += [form.replace("{a}", ART[language]).replace("{p}", preps) for form in forms]
    return out


ALL_PREPS = sorted({p for preps in PREPS.values() for p in preps}, key=len, reverse=True)


def prep_of(text: str, where: str) -> str:
    """The preposition said just before the place: "on the top shelf" -> "on", "à côté de la porte" -> "à côté de"."""
    low = " ".join(str(text).lower().split())
    at = low.rfind(" ".join(where.lower().split())) if where else -1
    before = (low[:at] if at >= 0 else low).rstrip()
    for prep in ALL_PREPS:
        if before == prep or before.endswith(" " + prep) or before.endswith("'" + prep):
            return prep
    return ""


def _register(manager: Any, sentences: list[str], call: Any) -> Any:
    from .remember import _register as register  # noqa: PLC0415

    return register(manager, sentences, call)


@callback
def async_register_voice(hass: HomeAssistant) -> None:
    try:
        from homeassistant.components.conversation.agent_manager import get_agent_manager
    except ImportError:
        return

    def slot(result: Any, key: str) -> str:
        entity = result.entities.get(key)
        return str(entity.text if entity is not None else "").strip()

    def who(user_input: Any) -> dict[str, Any]:
        context = getattr(user_input, "context", None)
        return {
            "device_id": getattr(user_input, "device_id", None),
            "user_id": getattr(context, "user_id", None) if context is not None else None,
            "language": getattr(user_input, "language", None),
        }

    async def tell(user_input: Any, result: Any) -> str | None:
        text = str(getattr(user_input, "text", ""))
        where = slot(result, "where")
        return await async_voice_tell(hass, slot(result, "what"), prep_of(text, where), where, text=text, **who(user_input))

    async def forget(user_input: Any, result: Any) -> str | None:
        return await async_voice_forget(hass, slot(result, "what"), **who(user_input))

    try:
        manager = get_agent_manager(hass)
        _register(manager, FORGET, forget)
        _register(manager, tell_sentences(), tell)
    except Exception:  # noqa: BLE001
        _LOGGER.warning("Where is it: could not add the Assist sentences", exc_info=True)
        return

    store: WhereIs = hass.data[WHERE]
    named: dict[str, Any] = {}

    def asker(name: str) -> Any:
        async def run(user_input: Any, result: Any) -> str | None:
            return await async_voice_ask(hass, name, **who(user_input))

        return run

    @callback
    def sync() -> None:
        want = {t["key"]: t["what"] for t in store.things.values() if t.get("key")}
        for key in [k for k in named if k not in want]:
            stop = named.pop(key)
            if callable(stop):
                stop()
        for key in set(want) - set(named):
            try:
                named[key] = _register(manager, ask_sentences(want[key]), asker(want[key]))
            except Exception:  # noqa: BLE001
                _LOGGER.debug("Where is it: could not add the sentence for %s", key, exc_info=True)

    store.on_change.append(sync)
    sync()


# ---- Set up and the screens ----


async def async_setup(hass: HomeAssistant) -> None:
    store = hass.data[WHERE] = WhereIs(hass)
    await store.async_load()
    for command in (ws_subscribe, ws_save, ws_forget):
        websocket_api.async_register_command(hass, command)
    async_register_voice(hass)


@websocket_api.websocket_command({vol.Required("type"): "hadash/where/subscribe"})
@callback
def ws_subscribe(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """The list, for a screen: private places are never sent, whoever is signed in (walls are often admins)."""
    store: WhereIs = hass.data[WHERE]

    @callback
    def forward(state: dict[str, Any]) -> None:
        connection.send_message(websocket_api.event_message(msg["id"], state))

    store._listeners.append(forward)

    @callback
    def unsub() -> None:
        if forward in store._listeners:
            store._listeners.remove(forward)

    connection.subscriptions[msg["id"]] = unsub
    connection.send_result(msg["id"])
    forward(store.state())


TEXT_FIELD = vol.All(str, vol.Length(min=1, max=MAX_TEXT))


@websocket_api.websocket_command(
    {
        vol.Required("type"): "hadash/where/save",
        vol.Required("what"): TEXT_FIELD,
        vol.Required("where"): TEXT_FIELD,
        vol.Optional("private"): bool,
    }
)
@websocket_api.require_admin
@callback
def ws_save(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    result = hass.data[WHERE].tell(
        msg["what"], msg["where"], many=plain(msg["what"]).endswith("s"), private=msg.get("private"), only=None,
        by=person_of_user(hass, connection.user.id if connection.user else None), language=hass.config.language,
    )
    connection.send_result(msg["id"], {"ok": result["ok"], "thing": WhereIs.public(result["thing"]) if result["ok"] else None})


@websocket_api.websocket_command({vol.Required("type"): "hadash/where/forget", vol.Required("thing"): vol.All(str, vol.Length(min=1, max=20))})
@websocket_api.require_admin
@callback
def ws_forget(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    connection.send_result(msg["id"], {"ok": hass.data[WHERE].forget(msg["thing"])})
