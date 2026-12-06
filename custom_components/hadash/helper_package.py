"""Studio Helper's own package file: packages/studio_helper.yaml.

Some things in Home Assistant can only be written in YAML. Studio Helper keeps those in one file of its own, apart
from the person's own YAML, so it is easy to see, copy or remove everything it made. Today it holds template
sensors and template binary sensors ("the number of lights that are on", "someone is home").

The file only works when configuration.yaml loads the packages folder:

    homeassistant:
      packages: !include_dir_named packages

(!include_dir_merge_named works too.) When that line is missing, the helper explains how to add it; it never
changes configuration.yaml itself.

Inside the helper, each sensor is one item {id, type, name, state, ...}; the id is the sensor's unique_id, so
Home Assistant keeps the same entity across reloads and the Changes list can undo it.
"""

from __future__ import annotations

from pathlib import Path
import re
from typing import Any

import voluptuous as vol

from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from .helper import HelperProblem as PackageProblem

PACKAGE = "studio_helper"
PACKAGE_FILE = "packages/studio_helper.yaml"
TEMPLATE_TYPES = ("sensor", "binary_sensor")
HEADER = "# Made by Studio Helper (Dashboard Studio). Ask it to change these, or edit them by hand.\n"
PACKAGES_LINE = re.compile(r"^\s*packages:\s*!include_dir_(merge_)?named\s+(\S+)", re.M)


def packages_style(hass: HomeAssistant) -> tuple[str, bool] | None:
    """(the packages folder, merged style) from configuration.yaml, or None when packages are not loaded."""
    path = Path(hass.config.path("configuration.yaml"))
    if not path.exists():
        return None
    match = PACKAGES_LINE.search(path.read_text(encoding="utf-8", errors="ignore"))
    if not match:
        return None
    return match.group(2).strip("'\""), bool(match.group(1))


def package_path(hass: HomeAssistant) -> Path:
    style = packages_style(hass)
    folder = style[0] if style else "packages"
    return Path(hass.config.path(folder, f"{PACKAGE}.yaml"))


def needs_packages() -> str:
    return (
        "Template sensors go in Studio Helper's own package file, and this Home Assistant does not load packages yet. "
        "Tell the person to add these two lines under homeassistant: in configuration.yaml, then restart Home "
        "Assistant once:\n  homeassistant:\n    packages: !include_dir_named packages"
    )


def read_items(hass: HomeAssistant) -> list[dict[str, Any]]:
    from homeassistant.util.yaml import load_yaml

    path = package_path(hass)
    if not path.exists():
        return []
    data = load_yaml(str(path)) or {}
    style = packages_style(hass)
    if style and style[1]:
        data = data.get(PACKAGE) or {}
    if not isinstance(data, dict):
        raise PackageProblem(f"{PACKAGE_FILE} is not what Studio Helper wrote, so it leaves it alone.")
    items: list[dict[str, Any]] = []
    for block in data.get("template") or []:
        if not isinstance(block, dict):
            continue
        for kind in TEMPLATE_TYPES:
            for ent in block.get(kind) or []:
                if isinstance(ent, dict) and ent.get("unique_id"):
                    items.append({"id": ent["unique_id"], "type": kind, **{k: v for k, v in ent.items() if k != "unique_id"}})
    return items


def write_items(hass: HomeAssistant, items: list[dict[str, Any]]) -> None:
    from homeassistant.util.file import write_utf8_file_atomic
    from homeassistant.util.yaml import dump

    path = package_path(hass)
    if not items:
        # Nothing left: no empty file stays behind.
        path.unlink(missing_ok=True)
        return
    path.parent.mkdir(exist_ok=True)
    blocks = []
    for kind in TEMPLATE_TYPES:
        ents = [{"unique_id": i["id"], **{k: v for k, v in i.items() if k not in ("id", "type")}} for i in items if i.get("type") == kind]
        if ents:
            blocks.append({kind: ents})
    data: dict[str, Any] = {"template": blocks} if blocks else {}
    style = packages_style(hass)
    if style and style[1]:
        data = {PACKAGE: data}
    write_utf8_file_atomic(str(path), HEADER + (dump(data) if data else "{}\n"))


async def check_template(hass: HomeAssistant, item: dict[str, Any]) -> dict[str, Any]:
    """The sensor the way Home Assistant checks it; raises PackageProblem with the reason."""
    kind = item.get("type")
    if kind not in TEMPLATE_TYPES:
        raise PackageProblem("A template is a sensor or a binary_sensor (on or off).")
    data = {k: v for k, v in item.items() if k not in ("id", "type")}
    if not isinstance(data.get("name"), str) or not data["name"].strip():
        raise PackageProblem("A template sensor needs a name.")
    if not isinstance(data.get("state"), str) or "{" not in data["state"]:
        raise PackageProblem("A template sensor needs a state template, such as \"{{ states('sensor.x') }}\".")
    try:
        from homeassistant.components.template.config import async_validate_config_section

        await async_validate_config_section(hass, {kind: [data]})
    except ImportError:  # pragma: no cover
        pass
    except vol.Invalid as err:
        raise PackageProblem(f"Home Assistant does not accept this template sensor: {err}") from err
    check_unit(kind, data)
    return {"type": kind, **data}


def check_unit(kind: str, data: dict[str, Any]) -> None:
    """A device class must fit its unit: a count of lights is no temperature."""
    dclass, unit = data.get("device_class"), data.get("unit_of_measurement")
    if kind != "sensor" or not dclass:
        return
    try:
        from homeassistant.components.sensor import DEVICE_CLASS_UNITS, SensorDeviceClass

        allowed = DEVICE_CLASS_UNITS.get(SensorDeviceClass(dclass))
    except (ImportError, ValueError):
        raise PackageProblem(f"{dclass} is not a sensor device class. Leave device_class out for a plain number.") from None
    if allowed is not None and unit not in allowed:
        raise PackageProblem(
            f"A {dclass} sensor cannot have the unit {unit!r}. Leave device_class out for a count or a plain number."
        )


def preview(hass: HomeAssistant, state: str) -> str:
    """The value the template gives right now, so the person (and the AI) can see it is right."""
    from homeassistant.exceptions import TemplateError
    from homeassistant.helpers.template import Template

    try:
        value = Template(state, hass).async_render(parse_result=False)
    except TemplateError as err:
        raise PackageProblem(f"The state template does not work: {err}") from err
    return str(value).strip()[:120]


def entity_of(hass: HomeAssistant, item_id: str) -> str | None:
    registry = er.async_get(hass)
    for kind in TEMPLATE_TYPES:
        if eid := registry.async_get_entity_id(kind, "template", item_id):
            return eid
    return None


async def reload(hass: HomeAssistant) -> None:
    """Template reload reads the packages again. When nothing used templates yet, it starts the integration."""
    if hass.services.has_service("template", "reload"):
        await hass.services.async_call("template", "reload", blocking=True)
        return
    from homeassistant import config as conf_util
    from homeassistant.setup import async_setup_component

    config = await conf_util.async_hass_config_yaml(hass)
    await async_setup_component(hass, "template", config)
