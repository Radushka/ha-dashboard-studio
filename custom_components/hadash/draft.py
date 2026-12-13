"""The studio's unpublished changes, kept in Home Assistant too, so an AI assistant works on what the person sees.

The studio sends its draft here a moment after each change. An assistant (Claude through HA's MCP Server, or
the studio's own Ask box) reads the same draft, changes it, and the studio shows the change at once as one undo
step. Nothing reaches the tablets until the person presses Publish.

Each change by the assistant raises "change". The studio says which change it has seen, so a late save from an
older studio state can never wipe out what the assistant just did.
"""

from __future__ import annotations

from collections.abc import Callable
import copy
from typing import Any

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import DRAFT_STORAGE_KEY, STORAGE_VERSION

BY_STUDIO = "studio"
BY_ASSISTANT = "assistant"
# An open studio takes an assistant's change and saves it back a moment later. A save that soon after keeps the
# draft "wall": nothing but the assistant's changes, so a wall tablet may publish it (wall_publish.py).
ECHO_SECONDS = 15


class DraftStore:
    """Holds the draft: the whole project (main layout with its screens), and what it was based on."""

    def __init__(self, hass: HomeAssistant) -> None:
        self._store: Store[dict[str, Any]] = Store(hass, STORAGE_VERSION, DRAFT_STORAGE_KEY)
        self.data: dict[str, Any] = {}
        self._listeners: set[Callable[[dict[str, Any]], None]] = set()

    async def async_load(self) -> None:
        self.data = await self._store.async_load() or {}

    @property
    def change(self) -> int:
        return int(self.data.get("change", 0))

    def project_for(self, revision: int) -> dict[str, Any] | None:
        """The draft, when it was made on top of the version that is live now. Otherwise it is out of date."""
        if self.data.get("project") and self.data.get("base") == revision:
            return copy.deepcopy(self.data["project"])
        return None

    def public(self) -> dict[str, Any]:
        return {k: self.data.get(k) for k in ("project", "base", "change", "by", "note", "spot", "updated")}

    def wall_ready(self, revision: int) -> bool:
        """The draft holds only an assistant's changes on top of the live version, so a wall may publish it."""
        return bool(self.data.get("wall")) and self.project_for(revision) is not None

    def add_screen(self, screen: dict[str, Any], before: int) -> None:
        """A screen added from a tablet (Magic setup) also goes into a draft made on the version before it.

        The draft keeps its base, so an open studio takes the change like an assistant's (one undo step), and
        publishing that draft later keeps the new screen.
        """
        project = self.data.get("project")
        if not project or self.data.get("base") != before:
            return
        project.setdefault("screens", []).append(copy.deepcopy(screen))
        self.data = {**self.data, "change": self.change + 1, "by": BY_ASSISTANT, "note": f"Added the screen {screen.get('name')} from its tablet."}
        self._store.async_delay_save(lambda: self.data, 1)
        for listener in list(self._listeners):
            listener(self.public())

    def set_view(self, view: str, layout: dict[str, Any] | None, before: int) -> None:
        """A view changed on the wall (a long press) also goes into a draft made on the version before it, like a
        screen from Magic setup, so publishing that draft later keeps it."""
        project = self.data.get("project")
        if not project or self.data.get("base") != before:
            return
        for doc in [project, *[s.get("layout") or {} for s in project.get("screens", [])]]:
            set_view(doc, view, layout)
        self.data = {**self.data, "change": self.change + 1, "by": BY_ASSISTANT, "note": "Changed a full view from a tablet."}
        self._store.async_delay_save(lambda: self.data, 1)
        for listener in list(self._listeners):
            listener(self.public())

    def set_screen_cards(self, screen: str, widgets: list[dict[str, Any]], rows: int | None, before: int) -> None:
        """Cards arranged on the wall also go into a draft made on the version before, so publishing it keeps them."""
        project = self.data.get("project")
        if not project or self.data.get("base") != before:
            return
        layout = project if not screen else next((s.get("layout") for s in project.get("screens", []) if s.get("id") == screen), None)
        if layout is None:
            return
        layout["widgets"] = copy.deepcopy(widgets)
        if rows:
            layout.setdefault("grid", {})["rows"] = rows
        self.data = {**self.data, "change": self.change + 1, "by": BY_ASSISTANT, "note": "Arranged the cards on a tablet."}
        self._store.async_delay_save(lambda: self.data, 1)
        for listener in list(self._listeners):
            listener(self.public())

    def save_from_studio(self, project: dict[str, Any], base: int, seen: int) -> bool:
        """The studio's own change. Refused when the assistant changed the draft after the studio last looked."""
        if self.data.get("by") == BY_ASSISTANT and seen < self.change and self.data.get("base") == base:
            return False
        # The studio saving back the assistant's change it just took: still nothing but the assistant's work.
        echo = bool(self.data.get("wall")) and self.data.get("base") == base and seen >= self.change and self._recent()
        self.data = {
            "project": project,
            "base": base,
            "change": self.change,
            "by": BY_STUDIO,
            "note": None,
            "updated": dt_util.utcnow().isoformat(),
            "wall": echo,
            "wall_at": self.data.get("wall_at") if echo else None,
        }
        self._store.async_delay_save(lambda: self.data, 2)
        return True

    def save_from_assistant(self, project: dict[str, Any], base: int, note: str, spot: str | None = None) -> dict[str, Any]:
        """A change by the assistant. Every open studio gets it at once. spot names a setting the studio shows."""
        # Made on the live version, or on a draft that holds only the assistant's changes: a wall may publish it.
        clean = not (self.data.get("project") and self.data.get("base") == base)
        wall = clean or bool(self.data.get("wall") and self.data.get("base") == base)
        self.data = {
            "project": project,
            "base": base,
            "change": self.change + 1,
            "by": BY_ASSISTANT,
            "note": note,
            "spot": spot,
            "updated": dt_util.utcnow().isoformat(),
            "wall": wall,
            "wall_at": dt_util.utcnow().isoformat(),
        }
        self._store.async_delay_save(lambda: self.data, 1)
        for listener in list(self._listeners):
            listener(self.public())
        return self.data

    def _recent(self) -> bool:
        at = dt_util.parse_datetime(self.data.get("wall_at") or "")
        return at is not None and (dt_util.utcnow() - at).total_seconds() <= ECHO_SECONDS

    def clear(self) -> None:
        """After a publish the draft is the live layout, so there is nothing left to keep."""
        self.data = {"change": self.change}
        self._store.async_delay_save(lambda: self.data, 1)

    @callback
    def async_listen(self, listener: Callable[[dict[str, Any]], None]) -> Callable[[], None]:
        self._listeners.add(listener)
        return lambda: self._listeners.discard(listener)


STUDIO_ONLY = ("days", "pages")


def set_view(doc: dict[str, Any], view: str, layout: dict[str, Any] | None) -> None:
    """Sets one view's choices in a layout's house look (theme.views), or removes them when layout is empty."""
    theme = doc.setdefault("theme", {})
    views = dict(theme.get("views") or {})
    # A long press on the wall changes only sections and tiles: the studio's own choices (how many days, the
    # view's extra pages) stay as they were.
    kept = {k: v for k, v in (views.get(view) or {}).items() if k in STUDIO_ONLY}
    layout = {**kept, **(layout or {})}
    if layout:
        views[view] = copy.deepcopy(layout)
    else:
        views.pop(view, None)
    if views:
        theme["views"] = views
    else:
        theme.pop("views", None)
