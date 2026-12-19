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


def phrase_key(text: str | None) -> str:
    """A phrase as words only, in any alphabet: "Новости на русском!" -> "новости на русском"."""
    return " ".join(re.findall(r"\w+", str(text or "").casefold()))


def channel_page(link: str) -> str | None:
    """The /videos page of a YouTube channel link (@handle, /channel/UC..., /c/name, /user/name), else None."""
    from urllib.parse import urlparse

    text = str(link or "").strip()
    if re.fullmatch(r"@[\w.-]{2,60}", text):
        return f"https://www.youtube.com/{text}/videos"
    p = urlparse(text if "://" in text else f"https://{text}")
    host = (p.hostname or "").lower()
    if host not in ("youtube.com", "www.youtube.com", "m.youtube.com"):
        return None
    m = re.match(r"/(@[\w.-]{2,60}|channel/UC[\w-]{10,40}|c/[\w.-]{2,60}|user/[\w.-]{2,60})", p.path)
    return f"https://www.youtube.com/{m.group(1)}/videos" if m else None


async def newest_video(hass: HomeAssistant, channel: str) -> dict[str, Any] | None:
    """The channel's newest video ({"id", "title"}), read from its page as the Videos card does."""
    from .const import NEWS

    page = channel_page(channel)
    store = hass.data.get(NEWS)
    if page is None or store is None:
        return None
    data = await store._read_youtube_page(page, 15)  # noqa: SLF001
    items = sorted((i for i in data.get("items") or [] if str(i.get("id", "")).startswith("yt:video:")), key=lambda i: -(i.get("published") or 0))
    if not items:
        return None
    return {"id": items[0]["id"][len("yt:video:"):], "title": items[0]["title"]}


YOUTUBE_TV = "com.amazon.firetv.youtube"


def youtube_command(video_id: str) -> str:
    link = f"https://www.youtube.com/watch?v={video_id}"
    return f"am start -a android.intent.action.VIEW -d {shlex.quote(link)} -p {YOUTUBE_TV}"


class WatchMemory:
    """The last channel each TV was tuned to, and the last news channel, kept across restarts."""

    def __init__(self, hass: HomeAssistant) -> None:
        self._store: Store[dict[str, Any]] = Store(hass, 1, STORAGE_KEY)
        self.tvs: dict[str, dict[str, Any]] = {}
        self.news: dict[str, Any] | None = None
        # Saved phrases: "Новости на русском" = the newest video of a YouTube channel.
        self.phrases: list[dict[str, Any]] = []

    async def async_load(self) -> None:
        data = await self._store.async_load() or {}
        self.tvs = {k: v for k, v in (data.get("tvs") or {}).items() if isinstance(v, dict)}
        self.news = data.get("news") if isinstance(data.get("news"), dict) else None
        self.phrases = [p for p in data.get("phrases") or [] if isinstance(p, dict) and p.get("phrase") and p.get("channel")]

    def _save(self) -> None:
        self._store.async_delay_save(lambda: {"tvs": self.tvs, "news": self.news, "phrases": self.phrases}, 1)

    def tuned(self, tv: str, code: str, label: str) -> None:
        entry = {"code": code, "label": label, "at": int(time.time())}
        self.tvs[tv] = entry
        if CHANNELS.get(code, {}).get("news"):
            self.news = entry
        self._save()

    def add_phrase(self, phrase: str, channel: str, label: str) -> None:
        key = phrase_key(phrase)
        self.phrases = [p for p in self.phrases if phrase_key(p["phrase"]) != key]
        self.phrases.append({"phrase": phrase.strip(), "channel": channel, "label": label.strip() or channel})
        self._save()

    def remove_phrase(self, phrase: str) -> bool:
        key = phrase_key(phrase)
        kept = [p for p in self.phrases if phrase_key(p["phrase"]) != key]
        changed = len(kept) != len(self.phrases)
        self.phrases = kept
        self._save()
        return changed

    def phrase_for(self, said: str | None) -> dict[str, Any] | None:
        """The saved phrase in what the person said ("включи новости на русском" holds "новости на русском")."""
        words = phrase_key(said)
        best = None
        for p in self.phrases:
            key = phrase_key(p["phrase"])
            if key and (words == key or f" {key} " in f" {words} ") and (best is None or len(key) > len(phrase_key(best["phrase"]))):
                best = p
        return best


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
    if saved := mem.phrase_for(what):
        return await _play_newest(hass, link, saved)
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


async def _play_newest(hass: HomeAssistant, link: Any, saved: dict[str, Any]) -> dict[str, Any]:
    from .news import NewsError
    from .tvremote import KEYS
    from .send import VIDEO_ID

    try:
        video = await newest_video(hass, saved["channel"])
    except NewsError:
        video = None
    if video is None or not VIDEO_ID.match(video["id"]):
        return {"error": f"I could not find a new video from {saved['label']} just now."}
    try:
        await link.shell(f"input keyevent {KEYS['wake']}; {youtube_command(video['id'])}", 8.0)
    except Exception:  # noqa: BLE001
        return {"error": "The TV did not answer."}
    return {"result": f"Playing the newest from {saved['label']}.", "watching": saved["label"], "video": video["title"]}


def phrases_prompt(hass: HomeAssistant) -> str | None:
    """The saved phrases, for the assistant: so "Новости на русском" goes to tv_control watch."""
    mem: WatchMemory | None = hass.data.get(STORE)
    if not mem or not mem.phrases:
        return None
    listed = "; ".join(f"\u00ab{p['phrase']}\u00bb = the newest video of {p['label']}" for p in mem.phrases)
    return (
        f"Saved TV phrases: {listed}. When the person says one of them, in any words close to it, call tv_control "
        "with action watch and what = that phrase exactly as saved. Answer in the person's language, in a few words."
    )
