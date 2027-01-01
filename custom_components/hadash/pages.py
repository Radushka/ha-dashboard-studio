"""The studio's and the tablets' pages, always fresh.

The asset files have a hash in their names, so they can be kept. The pages that name them cannot:
without a Cache-Control header a browser may keep an old studio.html for hours ("heuristic" caching).
After an update that old page asks for asset files the update removed, and the studio stays blank.
So the pages (and the small JSON files read at start) are served here with "no-cache": the browser
may keep a copy, but asks Home Assistant first each time, and gets a quick "not modified" when nothing changed.

The code files (assets) are the other way around: a screen may keep them, and starts without asking again for each
one. Home Assistant's own "keep this" setting for a folder also says it for a file that is missing, and a wall that
asked in the middle of an update would then remember for a month that the file is not there. So they have their own view.
"""

from __future__ import annotations

from pathlib import Path
import re

from aiohttp import web

from homeassistant.components.http import HomeAssistantView

from .const import URL_BASE, WWW

# A plain file name: no folders, no "..".
_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*\.(?:html|json|webmanifest)$")
_FOLDERS = ("", "wall")
_ASSET = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._-]*$")


class FreshPageView(HomeAssistantView):
    """/hadash/<page>.html and /hadash/wall/<page>.html (and .json), sent with Cache-Control: no-cache."""

    url = f"{URL_BASE}/{{name:[^/]+\\.(?:html|json|webmanifest)}}"
    extra_urls = [f"{URL_BASE}/wall/{{name:[^/]+\\.(?:html|json|webmanifest)}}"]
    name = "hadash:page"
    # Like the other files here: the pages sign in to Home Assistant themselves.
    requires_auth = False

    def __init__(self, root: Path = WWW) -> None:
        self._root = root

    async def get(self, request: web.Request, name: str) -> web.StreamResponse:
        folder = "wall" if request.path.startswith(f"{URL_BASE}/wall/") else ""
        if folder not in _FOLDERS or not _NAME.match(name):
            raise web.HTTPNotFound
        path = self._root / folder / name if folder else self._root / name
        hass = request.app["hass"]
        if not await hass.async_add_executor_job(path.is_file):
            raise web.HTTPNotFound
        return web.FileResponse(path, headers={"Cache-Control": "no-cache"})


class AssetView(HomeAssistantView):
    """/hadash/assets/<file>: kept by the browser, as its name changes with its contents.

    FileResponse sends the small copy (<file>.gz, made by tools/pack-integration.py) to a browser that takes gzip.
    """

    url = f"{URL_BASE}/assets/{{name}}"
    name = "hadash:asset"
    requires_auth = False

    def __init__(self, root: Path = WWW) -> None:
        self._root = root / "assets"

    async def get(self, request: web.Request, name: str) -> web.StreamResponse:
        path = self._root / name
        if not _ASSET.match(name) or not await request.app["hass"].async_add_executor_job(path.is_file):
            raise web.HTTPNotFound(headers={"Cache-Control": "no-store"})
        return web.FileResponse(path, headers={"Cache-Control": "public, max-age=31536000, immutable"})
