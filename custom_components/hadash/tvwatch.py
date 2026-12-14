"""'Let's watch CNN', 'put on some news': a channel or an app on a Fire TV, by voice, through any of our ears.

A plain television with a Fire TV stick becomes one you can talk to. The Fire TV opens the app, and for live TV it
tunes Bell's Fibe TV app straight to the channel with Fibe's own link (fonsetv://watchOnDevice/channel/<code>).
Fibe tells Android only the show's name, never the channel, so the home remembers what it tuned itself: the last
channel on each TV, and the last news channel, so 'some news' means your news.

Only the TV that was named, or the one in the room of the ear the person spoke to, is changed. Nothing moves to
another screen.
"""

from __future__ import annotations

import re
import shlex
import time
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store

from .const import DOMAIN

STORAGE_KEY = f"{DOMAIN}.tv_watch"
STORE = f"{DOMAIN}_tv_watch"

FIBE = "ca.bell.tv.firetv"
FIBE_LINK = "fonsetv://watchOnDevice/channel/{code}"

# Fibe's own channel codes (call signs), tested on Radu's Kitchen Fire TV, 14 Dec 2026 (CNN 500, CP24 503, MS NOW
# 506 in Fibe's list; the link takes only the code, not the number). Each name a person may say points to the code.
# "news" marks the channels that "some news" may mean.
# The first news channel is the one "some news" opens before any was watched (Toronto's own news).
CHANNELS: dict[str, dict[str, Any]] = {
    "CP24H": {"names": ["cp24", "cp 24", "cp twenty four", "toronto news", "local news"], "news": True, "label": "CP24"},
    "CNNHD": {"names": ["cnn", "cnn news"], "news": True, "label": "CNN"},
    # MSNBC is called MS NOW since late 2025.
    "MSNOW": {"names": ["msnbc", "ms now", "msnow", "ms nbc"], "news": True, "label": "MS NOW"},
}

# Apps a person may name, with the package on Fire TV.
APPS: dict[str, dict[str, Any]] = {
    FIBE: {"names": ["fibe", "fibe tv", "bell", "bell tv", "live tv"], "label": "Fibe TV"},
    "com.amazon.firebat": {"names": ["prime", "prime video", "amazon prime", "amazon video"], "label": "Prime Video"},
    "com.cnn.mobile.fire.tv": {"names": ["cnn app"], "label": "CNN"},
    "com.amazon.firetv.youtube": {"names": ["youtube"], "label": "YouTube"},
    "com.netflix.ninja": {"names": ["netflix"], "label": "Netflix"},
}

NEWS_WORDS = {"news", "the news", "some news", "a bit of news", "nouvelles", "les nouvelles", "nachrichten", "noticias"}
LAST_WORDS = {"", "tv", "the tv", "television", "something", "last", "last channel", "the last channel", "the last", "my channel", "where i was"}


def _clean(text: str | None) -> str:
    text = re.sub(r"[^\w\s+]", " ", str(text or "").casefold())
    text = re.sub(r"\b(let s|lets|let us|watch|put on|turn on|open|start|play|please|channel|on the tv|on tv)\b", " ", text)
    return " ".join(text.split())


def understand(what: str | None) -> dict[str, Any]:
    """What the person asked for: a channel (code), an app (package), news, or the last channel."""
    said = _clean(what)
    if said in LAST_WORDS:
        return {"kind": "last"}
    if said in NEWS_WORDS or (said.endswith(" news") and not _channel(said)):
        return {"kind": "news"}
    code = _channel(said)
    if code:
        return {"kind": "channel", "code": code, "label": CHANNELS[code]["label"]}
    for package, app in APPS.items():
        if said in app["names"]:
            return {"kind": "app", "package": package, "label": app["label"]}
    # A code said as it is ("CP24"): Fibe may know it even if we do not yet.
    if re.fullmatch(r"[a-z0-9+]{2,10}", said.replace(" ", "")):
        code = said.replace(" ", "").upper()
        return {"kind": "channel", "code": code, "label": code, "guess": True}
    return {"kind": "unknown", "said": said}


def _channel(said: str) -> str | None:
    for code, ch in CHANNELS.items():
        if said in ch["names"] or said == code.casefold():
            return code
    return None


class WatchMemory:
    """The last channel each TV was tuned to, and the last news channel, kept across restarts."""

    def __init__(self, hass: HomeAssistant) -> None:
        self._store: Store[dict[str, Any]] = Store(hass, 1, STORAGE_KEY)
        self.tvs: dict[str, dict[str, Any]] = {}
        self.news: dict[str, Any] | None = None

    async def async_load(self) -> None:
        data = await self._store.async_load() or {}
        self.tvs = {k: v for k, v in (data.get("tvs") or {}).items() if isinstance(v, dict)}
        self.news = data.get("news") if isinstance(data.get("news"), dict) else None

    def tuned(self, tv: str, code: str, label: str) -> None:
        entry = {"code": code, "label": label, "at": int(time.time())}
        self.tvs[tv] = entry
        if CHANNELS.get(code, {}).get("news"):
            self.news = entry
        self._store.async_delay_save(lambda: {"tvs": self.tvs, "news": self.news}, 1)


async def memory(hass: HomeAssistant) -> WatchMemory:
    mem: WatchMemory | None = hass.data.get(STORE)
    if mem is None:
        mem = WatchMemory(hass)
        await mem.async_load()
        hass.data[STORE] = mem
    return mem


def fibe_command(code: str) -> str:
    return f"am start -a android.intent.action.VIEW -d {shlex.quote(FIBE_LINK.format(code=code))} {FIBE}"


def app_command(package: str) -> str:
    return f"monkey -p {shlex.quote(package)} -c android.intent.category.LAUNCHER 1"


async def watch(hass: HomeAssistant, tv: dict[str, Any], what: str | None) -> dict[str, Any]:
    """Opens the channel or app on the TV. Returns {"result", "watching"} or {"error"}."""
    from .tvremote import KEYS, _link

    if not tv["id"].startswith("firetv:"):
        return {"error": "Only a Fire TV can open channels by voice for now."}
    host = tv["id"][len("firetv:"):]
    link = _link(hass, host)
    if link is None:
        return {"error": "That TV cannot do this."}
    mem = await memory(hass)
    want = understand(what)
    if want["kind"] == "news":
        last = mem.news or next(({"code": c, "label": ch["label"]} for c, ch in CHANNELS.items() if ch.get("news")), None)
        want = {"kind": "channel", "code": last["code"], "label": last["label"]} if last else {"kind": "app", "package": FIBE, "label": "Fibe TV"}
    elif want["kind"] == "last":
        last = mem.tvs.get(tv["id"])
        want = {"kind": "channel", "code": last["code"], "label": last["label"]} if last else {"kind": "app", "package": FIBE, "label": "Fibe TV"}
    elif want["kind"] == "unknown":
        return {"error": f"I do not know the channel {want['said']!r} yet.", "channels": [ch["label"] for ch in CHANNELS.values()]}
    command = fibe_command(want["code"]) if want["kind"] == "channel" else app_command(want["package"])
    try:
        # Wake first: through HDMI-CEC the television comes on too.
        await link.shell(f"input keyevent {KEYS['wake']}; {command}", 8.0)
    except Exception:  # noqa: BLE001
        return {"error": "The TV did not answer."}
    if want["kind"] == "channel" and not want.get("guess"):
        mem.tuned(tv["id"], want["code"], want["label"])
    return {"result": f"{want['label']} is coming on.", "watching": want["label"]}
