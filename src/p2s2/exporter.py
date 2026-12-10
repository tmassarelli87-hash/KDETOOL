"""Export a Plasma panel's config groups to a portable manifest."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from .config import Config

PANEL_PLUGIN = "org.kde.panel"
LOCATION_NAMES = {"3": "top", "4": "bottom", "5": "left", "6": "right"}
ALIGNMENT_NAMES = {"0": "left", "1": "center", "2": "right"}
PATH_PATTERN = re.compile(r"(?<![A-Za-z0-9_:])/(?:[^/\s\"']+/)*[^/\s\"']+")


class ExportError(ValueError):
    """Raised when a containment cannot be exported as a panel."""


def _read_group_tree(config: Config, prefix: tuple[str, ...]) -> dict[str, Any]:
    """Represent KConfig groups as nested JSON objects without losing values."""
    result: dict[str, Any] = {}
    for group, values in sorted(config.groups.items(), key=lambda item: len(item[0])):
        if group[: len(prefix)] != prefix:
            continue
        cursor = result
        for component in group[len(prefix) :]:
            child = cursor.setdefault(component, {})
            if not isinstance(child, dict):
                raise ExportError(f"config key conflicts with group {'/'.join(group)}")
            cursor = child
        for key, value in values.items():
            if isinstance(cursor.get(key), dict):
                raise ExportError(f"config key conflicts with group {'/'.join(group + (key,))}")
            cursor[key] = value
    return result


def _widget_config(config: Config, applet_group: tuple[str, ...]) -> dict[str, Any]:
    return _read_group_tree(config, applet_group + ("Configuration",))


def export_panel(
    config_path: Path,
    containment_id: str,
    *,
    plasma_version: str = "6.x",
    display_width: int | None = None,
    display_height: int | None = None,
    display_scale: float | None = None,
) -> tuple[dict[str, Any], list[str]]:
    config = Config.load(config_path)
    containment = ("Containments", containment_id)
    if config.get(containment, "plugin") != PANEL_PLUGIN:
        raise ExportError(f"containment {containment_id} is not a Plasma panel")

    general = containment + ("General",)
    applets_prefix = containment + ("Applets",)
    applet_groups = [
        group
        for group in config.groups
        if len(group) == len(applets_prefix) + 1
        and group[: len(applets_prefix)] == applets_prefix
    ]
    applet_ids = {group[-1] for group in applet_groups}
    declared_order = [
        item for item in config.get(general, "AppletOrder").split(";") if item
    ]
    ordered_ids = list(dict.fromkeys(item for item in declared_order if item in applet_ids))
    ordered_ids.extend(sorted(applet_ids - set(ordered_ids)))

    widgets: list[dict[str, Any]] = []
    warnings: list[str] = []
    for applet_id in ordered_ids:
        applet_group = applets_prefix + (applet_id,)
        plugin_id = config.get(applet_group, "plugin")
        if not plugin_id:
            warnings.append(f"Applet {applet_id} has no plugin ID and was omitted.")
            continue

        widget_config = _widget_config(config, applet_group)
        paths = sorted(
            {
                match
                for value in _walk_strings(widget_config)
                for match in PATH_PATTERN.findall(value)
            }
        )
        if paths:
            warnings.append(
                f"{plugin_id} contains absolute paths; review and bundle assets "
                "manually: " + ", ".join(paths)
            )

        widgets.append(
            {
                "order": len(widgets),
                "plugin_id": plugin_id,
                "source": "unknown",
                "knewstuff_id": None,
                "min_width_hint": None,
                "config": widget_config,
            }
        )
        warnings.append(
            f"{plugin_id} source and minimum-width hint are unknown; dependency "
            "resolution must determine provenance before import."
        )

    source_display = {
        "width": _optional_int(display_width),
        "height": _optional_int(display_height),
        "scale": display_scale,
    }
    source_display = {key: value for key, value in source_display.items() if value is not None}

    location_value = config.get(containment, "location")
    general_values = config.groups.get(general, {})
    panel: dict[str, Any] = {
        "location": LOCATION_NAMES.get(location_value, "unknown"),
        "alignment": ALIGNMENT_NAMES.get(
            general_values.get("panelAlignment", ""), "unknown"
        ),
        "length_mode": _length_mode(general_values.get("panelLengthMode")),
        "thickness": _optional_int(general_values.get("panelThickness")),
        "floating": location_value == "0",
        "opacity": _opacity(general_values.get("panelOpacity")),
        "source_config": {
            key: value
            for key, value in general_values.items()
            if key in {"panelAlignment", "panelLengthMode", "panelThickness", "panelOpacity"}
        },
    }

    manifest = {
        "schema_version": "1.0",
        "plasma_version": plasma_version,
        "source_display": source_display,
        "panel": panel,
        "widgets": widgets,
    }
    return manifest, warnings


def _optional_int(value: str | int | None) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _length_mode(value: str | None) -> str:
    return {"0": "fit_content", "1": "fill", "2": "custom"}.get(
        value or "", "unknown"
    )


def _opacity(value: str | None) -> str:
    return {"0": "adaptive", "1": "opaque", "2": "translucent"}.get(
        value or "", "unknown"
    )


def _walk_strings(value: Any):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for child in value.values():
            yield from _walk_strings(child)
    elif isinstance(value, list):
        for child in value:
            yield from _walk_strings(child)
