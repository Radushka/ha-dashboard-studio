"""The spoken words for "what are my notifications?" when an Assist device asks (the HA Voice speaker, a phone).

A wall tablet answers with its own words (renderer lib/notices.svelte.ts noticeText), in its own language. These
are the same sentences for devices that have no screen, in English, French, German, Spanish and Dutch.
"""

from __future__ import annotations

from typing import Any

from homeassistant.util import dt as dt_util

W: dict[str, dict[str, str]] = {
    "door": {"en": "{name} is still unlocked.", "fr": "{name} est toujours déverrouillée.", "de": "{name} ist noch aufgeschlossen.", "es": "{name} sigue sin llave.", "nl": "{name} is nog niet op slot."},
    "garage": {"en": "{name} has been open for {time}.", "fr": "{name} est ouverte depuis {time}.", "de": "{name} ist seit {time} offen.", "es": "{name} lleva {time} abierta.", "nl": "{name} staat al {time} open."},
    "rain": {"en": "Rain starts at about {at}, and {name} is open.", "fr": "La pluie arrive vers {at}, et {name} est ouvert.", "de": "Gegen {at} fängt es an zu regnen, und {name} ist offen.", "es": "Empieza a llover hacia {at}, y {name} está abierto.", "nl": "Rond {at} begint het te regenen, en {name} is open."},
    "package": {"en": "A package is waiting at {name}.", "fr": "Un colis attend à {name}.", "de": "Ein Paket wartet bei {name}.", "es": "Un paquete espera en {name}.", "nl": "Er wacht een pakket bij {name}."},
    "done": {"en": "{name} is done.", "fr": "{name} a terminé.", "de": "{name} ist fertig.", "es": "{name} ha terminado.", "nl": "{name} is klaar."},
    "chirp": {"en": "A smoke alarm near {name} is chirping. It likely needs a new battery.", "fr": "Un détecteur de fumée près de {name} bipe. Sa pile est sans doute faible.", "de": "Ein Rauchmelder bei {name} piept. Er braucht wohl eine neue Batterie.", "es": "Un detector de humo cerca de {name} pita. Seguramente necesita pila nueva.", "nl": "Een rookmelder bij {name} piept. Waarschijnlijk heeft hij een nieuwe batterij nodig."},
    "power": {"en": "Cheaper power starts soon. Start {name} then.", "fr": "L'électricité moins chère commence bientôt. Lancez {name} à ce moment-là.", "de": "Bald gibt es günstigeren Strom. Starte dann {name}.", "es": "Pronto empieza la luz más barata. Pon {name} entonces.", "nl": "Straks begint goedkopere stroom. Start dan {name}."},
    "battery": {"en": "{name} needs a new battery.", "fr": "{name} a besoin d'une nouvelle pile.", "de": "{name} braucht eine neue Batterie.", "es": "{name} necesita una pila nueva.", "nl": "{name} heeft een nieuwe batterij nodig."},
    "battery_more": {"en": "{name} and {n} more need new batteries.", "fr": "{name} et {n} autres ont besoin de nouvelles piles.", "de": "{name} und {n} weitere brauchen neue Batterien.", "es": "{name} y {n} más necesitan pilas nuevas.", "nl": "{name} en nog {n} hebben nieuwe batterijen nodig."},
    "wifi": {"en": "The {name} tablet had weak Wi-Fi all day.", "fr": "La tablette {name} a eu un Wi-Fi faible toute la journée.", "de": "Das Tablet {name} hatte den ganzen Tag schwaches WLAN.", "es": "La tableta {name} tuvo wifi débil todo el día.", "nl": "De tablet {name} had de hele dag zwakke wifi."},
    "update": {"en": "{name} has an update.", "fr": "{name} a une mise à jour.", "de": "Für {name} gibt es ein Update.", "es": "{name} tiene una actualización.", "nl": "{name} heeft een update."},
    "update_more": {"en": "{name} and {n} more have updates.", "fr": "{name} et {n} autres ont des mises à jour.", "de": "Für {name} und {n} weitere gibt es Updates.", "es": "{name} y {n} más tienen actualizaciones.", "nl": "{name} en nog {n} hebben updates."},
    "storm": {"en": "A thunderstorm may come at about {at}.", "fr": "Un orage peut arriver vers {at}.", "de": "Gegen {at} kann ein Gewitter kommen.", "es": "Puede llegar una tormenta hacia {at}.", "nl": "Rond {at} kan er onweer komen."},
    "wind": {"en": "Strong wind is coming at about {at}.", "fr": "Un vent fort arrive vers {at}.", "de": "Gegen {at} kommt starker Wind.", "es": "Hacia {at} llega viento fuerte.", "nl": "Rond {at} komt er harde wind."},
    "snow": {"en": "Snow starts at about {at}.", "fr": "La neige commence vers {at}.", "de": "Gegen {at} fängt es an zu schneien.", "es": "Empieza a nevar hacia {at}.", "nl": "Rond {at} begint het te sneeuwen."},
    "frost": {"en": "Frost is likely tonight.", "fr": "Du gel est probable cette nuit.", "de": "Heute Nacht gibt es wohl Frost.", "es": "Esta noche probablemente hiele.", "nl": "Vannacht vriest het waarschijnlijk."},
    "colder": {"en": "Tomorrow will be about {n} degrees colder.", "fr": "Demain, il fera environ {n} degrés de moins.", "de": "Morgen wird es etwa {n} Grad kälter.", "es": "Mañana hará unos {n} grados menos.", "nl": "Morgen wordt het ongeveer {n} graden kouder."},
    "warmer": {"en": "Tomorrow will be about {n} degrees warmer.", "fr": "Demain, il fera environ {n} degrés de plus.", "de": "Morgen wird es etwa {n} Grad wärmer.", "es": "Mañana hará unos {n} grados más.", "nl": "Morgen wordt het ongeveer {n} graden warmer."},
    "hot": {"en": "Tomorrow will be very hot.", "fr": "Demain, il fera très chaud.", "de": "Morgen wird es sehr heiß.", "es": "Mañana hará mucho calor.", "nl": "Morgen wordt het erg heet."},
    "reminder": {"en": "Reminder: {text}", "fr": "Rappel : {text}", "de": "Erinnerung: {text}", "es": "Recordatorio: {text}", "nl": "Herinnering: {text}"},
    "todo": {"en": "{text} was due at {at}.", "fr": "{text} était prévu à {at}.", "de": "{text} war um {at} fällig.", "es": "{text} era para {at}.", "nl": "{text} was gepland om {at}."},
    "away": {"en": "While you were out, {what}.", "fr": "Pendant votre absence, {what}.", "de": "Während du weg warst: {what}.", "es": "Mientras no estabas, {what}.", "nl": "Terwijl je weg was, {what}."},
    "rang1": {"en": "the doorbell rang", "fr": "on a sonné à la porte", "de": "es hat geklingelt", "es": "sonó el timbre", "nl": "de deurbel ging"},
    "rang2": {"en": "the doorbell rang twice", "fr": "on a sonné deux fois", "de": "es hat zweimal geklingelt", "es": "el timbre sonó dos veces", "nl": "de deurbel ging twee keer"},
    "rang": {"en": "the doorbell rang {n} times", "fr": "on a sonné {n} fois", "de": "es hat {n} Mal geklingelt", "es": "el timbre sonó {n} veces", "nl": "de deurbel ging {n} keer"},
    "came": {"en": "a package came", "fr": "un colis est arrivé", "de": "ein Paket kam an", "es": "llegó un paquete", "nl": "er kwam een pakket"},
    "opened": {"en": "{name} opened", "fr": "{name} s'est ouverte", "de": "{name} ging auf", "es": "se abrió {name}", "nl": "{name} ging open"},
    # Studio Sense (brain.py).
    "b_long": {"en": "{name} has been on or open for {time}, longer than usual.", "fr": "{name} est allumé ou ouvert depuis {time}, plus longtemps que d'habitude.", "de": "{name} ist seit {time} an oder offen, länger als sonst.", "es": "{name} lleva {time} encendido o abierto, más de lo normal.", "nl": "{name} is al {time} aan of open, langer dan normaal."},
    "b_late": {"en": "{name} is usually off or closed by now.", "fr": "D'habitude, {name} est déjà éteint ou fermé à cette heure.", "de": "{name} ist um diese Zeit sonst schon aus oder zu.", "es": "A esta hora {name} suele estar apagado o cerrado.", "nl": "{name} is op dit tijdstip meestal al uit of dicht."},
    "b_empty": {"en": "Nobody is home, and {name} is on.", "fr": "Il n'y a personne à la maison, et {name} est allumé.", "de": "Niemand ist zu Hause, und {name} ist an.", "es": "No hay nadie en casa, y {name} está encendido.", "nl": "Er is niemand thuis, en {name} is aan."},
    "b_night": {"en": "Before you sleep: {name}.", "fr": "Avant de dormir : {name}.", "de": "Vor dem Schlafen: {name}.", "es": "Antes de dormir: {name}.", "nl": "Voor het slapen: {name}."},
    "b_wish": {"en": "You asked me to tell you about {name}.", "fr": "Vous m'avez demandé de vous prévenir pour {name}.", "de": "Du wolltest Bescheid wissen: {name}.", "es": "Me pediste que te avisara sobre {name}.", "nl": "Je vroeg mij om iets te zeggen over {name}."},
    "b_warmer": {"en": "{name} is slowly getting warmer. It is at {n} degrees now.", "fr": "{name} se réchauffe peu à peu. C'est à {n} degrés maintenant.", "de": "{name} wird langsam wärmer. Jetzt sind es {n} Grad.", "es": "{name} se calienta poco a poco. Ahora está a {n} grados.", "nl": "{name} wordt langzaam warmer. Het is nu {n} graden."},
    "b_damp": {"en": "{name} is slowly rising. It is at {n} percent now.", "fr": "{name} monte peu à peu. C'est à {n} pour cent maintenant.", "de": "{name} steigt langsam. Jetzt sind es {n} Prozent.", "es": "{name} sube poco a poco. Ahora está al {n} por ciento.", "nl": "{name} stijgt langzaam. Het is nu {n} procent."},
    "b_power": {"en": "{name} uses more power than before.", "fr": "{name} consomme plus qu'avant.", "de": "{name} braucht mehr Strom als vorher.", "es": "{name} gasta más electricidad que antes.", "nl": "{name} verbruikt meer stroom dan eerst."},
    "b_heating": {"en": "The heating is running, and {name} is open.", "fr": "Le chauffage tourne, et {name} est ouvert.", "de": "Die Heizung läuft, und {name} ist offen.", "es": "La calefacción está en marcha, y {name} está abierto.", "nl": "De verwarming staat aan, en {name} is open."},
    "b_cooling": {"en": "The cooling is running, and {name} is open.", "fr": "La climatisation tourne, et {name} est ouvert.", "de": "Die Klimaanlage läuft, und {name} ist offen.", "es": "El aire acondicionado está en marcha, y {name} está abierto.", "nl": "De airco staat aan, en {name} is open."},
    "b_range": {"en": "{name} is at {n}, which is not normal.", "fr": "{name} est à {n}, ce n'est pas normal.", "de": "{name} zeigt {n}, das ist nicht normal.", "es": "{name} marca {n}, y no es lo normal.", "nl": "{name} staat op {n}, dat is niet normaal."},
    "and": {"en": "and", "fr": "et", "de": "und", "es": "y", "nl": "en"},
    "minutes": {"en": "{n} minutes", "fr": "{n} minutes", "de": "{n} Minuten", "es": "{n} minutos", "nl": "{n} minuten"},
    "hour": {"en": "about an hour", "fr": "environ une heure", "de": "etwa einer Stunde", "es": "casi una hora", "nl": "ongeveer een uur"},
    "hours": {"en": "about {n} hours", "fr": "environ {n} heures", "de": "etwa {n} Stunden", "es": "unas {n} horas", "nl": "ongeveer {n} uur"},
    # The reply around the notes.
    "none": {"en": "Nothing is waiting for you.", "fr": "Rien ne vous attend.", "de": "Gerade wartet nichts auf dich.", "es": "No hay nada esperándote.", "nl": "Er wacht niets op je."},
    "one": {"en": "One thing.", "fr": "Une chose.", "de": "Eine Sache.", "es": "Una cosa.", "nl": "Eén ding."},
    "many": {"en": "{n} things.", "fr": "{n} choses.", "de": "{n} Sachen.", "es": "{n} cosas.", "nl": "{n} dingen."},
    "cleared": {"en": "Done. The list is clear.", "fr": "C'est fait. La liste est vide.", "de": "Erledigt. Die Liste ist leer.", "es": "Hecho. La lista está vacía.", "nl": "Klaar. De lijst is leeg."},
    "pro": {"en": "Notifications by voice are part of Dashboard Studio Pro.", "fr": "Les notifications à la voix font partie de Dashboard Studio Pro.", "de": "Benachrichtigungen per Sprache gehören zu Dashboard Studio Pro.", "es": "Las notificaciones por voz son parte de Dashboard Studio Pro.", "nl": "Meldingen met je stem horen bij Dashboard Studio Pro."},
}


def lang(language: str | None) -> str:
    code = (language or "en").split("-")[0].split("_")[0].lower()
    return code if code in ("en", "fr", "de", "es", "nl") else "en"


def w(key: str, language: str, **args: Any) -> str:
    text = W[key].get(language) or W[key]["en"]
    return text.format(**{k: v for k, v in args.items()})


def _hour(at: str | None, language: str) -> str:
    when = dt_util.parse_datetime(at) if at else None
    if when is None:
        return "?"
    when = dt_util.as_local(when)
    if language == "en":
        h = when.hour % 12 or 12
        return f"{h} {'AM' if when.hour < 12 else 'PM'}"
    if language == "fr":
        return f"{when.hour} h"
    if language == "de":
        return f"{when.hour} Uhr"
    return f"las {when.hour}"


def _hour_min(at: str | None, language: str) -> str:
    when = dt_util.parse_datetime(at) if at else None
    if when is None:
        return "?"
    when = dt_util.as_local(when)
    if language == "en":
        h = when.hour % 12 or 12
        return f"{h}:{when.minute:02d} {'AM' if when.hour < 12 else 'PM'}" if when.minute else f"{h} {'AM' if when.hour < 12 else 'PM'}"
    return f"{when.hour}:{when.minute:02d}" if language != "es" else f"las {when.hour}:{when.minute:02d}"


def _join(parts: list[str], language: str) -> str:
    if len(parts) <= 1:
        return "".join(parts)
    return f"{', '.join(parts[:-1])} {w('and', language)} {parts[-1]}"


def _since(minutes: int, language: str) -> str:
    if minutes < 55:
        return w("minutes", language, n=max(5, round(minutes / 5) * 5))
    hours = round(minutes / 60)
    return w("hour", language) if hours <= 1 else w("hours", language, n=hours)


def say(n: dict[str, Any], language: str) -> str:
    """One notice as one spoken sentence."""
    kind = n["kind"]
    things = n.get("things") or []
    name = things[0]["name"] if things else ""
    more = len(things) - 1
    if kind == "brain":
        th = n["thought"]
        if th["kind"] == "look":
            return str(th["say"])
        key = f"b_{th['doing']}" if th["kind"] == "against" else f"b_{th['slow']}" if th["kind"] == "slow" else f"b_{th['kind']}"
        some = _join([x["name"] for x in things[:3]], language)
        return w(key, language, name=some, time=_since(int((dt_util.utcnow().timestamp() - float(th.get("since") or 0)) // 60), language), n=th.get("value"))
    if kind == "note":
        return str(n.get("text") or "")
    if kind == "reminder":
        text = str(n.get("text") or "").rstrip(" .")
        return w("todo", language, text=text, at=_hour_min(n.get("at"), language)) if n.get("todo") else w("reminder", language, text=text) + "."
    if kind == "weather":
        return w(n["type"], language, at=_hour(n.get("at"), language), n=n.get("degrees", 0))
    if kind == "away":
        parts: list[str] = []
        rang = int(n.get("rang") or 0)
        if rang == 1:
            parts.append(w("rang1", language))
        elif rang == 2:
            parts.append(w("rang2", language))
        elif rang > 2:
            parts.append(w("rang", language, n=rang))
        if n.get("packages"):
            parts.append(w("came", language))
        parts += [w("opened", language, name=x["name"]) for x in things[:2]]
        return w("away", language, what=_join(parts, language))
    if kind == "garage":
        return w("garage", language, name=name, time=_since(int(n.get("minutes") or 30), language))
    if kind == "rain":
        return w("rain", language, name=_join([x["name"] for x in things[:3]], language), at=_hour(n.get("at"), language))
    if kind == "battery":
        return w("battery", language, name=name) if more <= 0 else w("battery_more", language, name=name, n=more)
    if kind == "update":
        return w("update", language, name=name) if more <= 0 else w("update_more", language, name=name, n=more)
    if kind == "power":
        return w("power", language, name=name)
    if kind in W:
        return w(kind, language, name=name)
    return ""


def reply(found: list[dict[str, Any]], language: str | None) -> str:
    """The whole answer: how many, then each one, the most important first."""
    code = lang(language)
    if not found:
        return w("none", code)
    head = w("one", code) if len(found) == 1 else w("many", code, n=len(found))
    return " ".join([head, *[s for n in found if (s := say(n, code))]])


