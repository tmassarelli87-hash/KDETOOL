"""Export a Plasma panel's config groups to a portable manifest."""

from __future__ import annotations

import json
import os
import re
import tempfile
import zipfile
from pathlib import Path
from typing import Any

from .config import Config
from .snapshot import _publish_without_replacing, _sync_directory

PANEL_PLUGIN = "org.kde.panel"
LOCATION_NAMES = {"3": "top", "4": "bottom", "5": "left", "6": "right"}
ALIGNMENT_NAMES = {"1": "left", "132": "center", "2": "right"}
PATH_PATTERN = re.compile(r"(?<![A-Za-z0-9_:])/(?:[^/\s\"']+/)*[^/\s\"']+")


class ExportError(ValueError):
    """Raised when a containment cannot be exported as a panel."""


def export_archive(config_path: Path, containment_id: str, output: Path, **options: Any) -> list[str]:
    """Write a new panel archive without overwriting an existing file."""
    manifest, warnings = export_panel(config_path, containment_id, **options)
    output.parent.mkdir(parents=True, exist_ok=True)
    fd, filename = tempfile.mkstemp(prefix=".p2s2-export-", dir=output.parent)
    staged = Path(filename)
    try:
        with os.fdopen(fd, "w+b") as stream:
            with zipfile.ZipFile(stream, "w", compression=zipfile.ZIP_DEFLATED) as archive:
                archive.writestr("manifest.json", json.dumps(manifest, indent=2, ensure_ascii=False) + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        _publish_without_replacing(staged, output)
        try:
            _sync_directory(output.parent)
        except OSError as exc:
            raise ExportError(f"archive published at {output}, but durability could not be confirmed: {exc}") from exc
    finally:
        staged.unlink(missing_ok=True)
    return warnings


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
    kconfig_helper: Path | None = None,
    plasma_shell_config: Path | None = None,
) -> tuple[dict[str, Any], list[str]]:
    config = (
        Config.load_kconfig(config_path, kconfig_helper)
        if kconfig_helper is not None
        else Config.load(config_path)
    )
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
    unordered_ids = applet_ids - set(ordered_ids)
    ordered_ids.extend(sorted(unordered_ids))

    widgets: list[dict[str, Any]] = []
    warnings: list[str] = []
    if unordered_ids:
        warnings.append(
            "AppletOrder does not include every widget; the order of these applets "
            "is unknown: " + ", ".join(sorted(unordered_ids))
        )
    if len(set(declared_order)) != len(declared_order) or set(declared_order) - applet_ids:
        warnings.append("AppletOrder contains duplicate or unknown applet IDs.")
    if kconfig_helper is None:
        warnings.append("Prototype parser may misread KConfig; use the native KConfig helper.")
    if plasma_shell_config is None:
        warnings.append("Panel view settings are unknown; provide plasmashellrc to read them.")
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
                "min_height_hint": None,
                "config": widget_config,
            }
        )
        warnings.append(
            f"{plugin_id} source and minimum size hints are unknown; dependency "
            "resolution must determine provenance before import."
        )

    source_display = {
        "width": _optional_int(display_width),
        "height": _optional_int(display_height),
        "scale": display_scale,
    }
    last_screen = _optional_int(config.get(containment, "lastScreen"))
    if last_screen is not None and last_screen >= 0:
        source_display["last_screen"] = last_screen
    source_display = {key: value for key, value in source_display.items() if value is not None}

    location_value = config.get(containment, "location")
    view_values: dict[str, str] = {}
    default_values: dict[str, str] = {}
    if plasma_shell_config is not None:
        views = (
            Config.load_kconfig(plasma_shell_config, kconfig_helper)
            if kconfig_helper is not None
            else Config.load(plasma_shell_config)
        )
        view_group = ("PlasmaViews", f"Panel {containment_id}")
        view_values = views.groups.get(view_group, {})
        default_values = views.groups.get(view_group + ("Defaults",), {})
    thickness = _optional_int(default_values.get("thickness"))
    if thickness is not None and thickness <= 0:
        thickness = None
    panel: dict[str, Any] = {
        "location": LOCATION_NAMES.get(location_value, "unknown"),
        "applet_order_complete": (
            not unordered_ids
            and len(set(declared_order)) == len(declared_order)
            and not (set(declared_order) - applet_ids)
        ),
        "alignment": ALIGNMENT_NAMES.get(view_values.get("alignment", ""), "unknown"),
        "length_mode": _length_mode(view_values.get("panelLengthMode")),
        "thickness": thickness,
        "floating": {"0": False, "1": True}.get(view_values.get("floating", "")),
        "opacity": _opacity(view_values.get("panelOpacity")),
        "min_length": _optional_int(default_values.get("minLength")),
        "max_length": _optional_int(default_values.get("maxLength")),
        "offset": _optional_int(default_values.get("offset")),
        "source_config": {
            key: value
            for key, value in view_values.items()
            if key in {"alignment", "panelLengthMode", "floating", "panelOpacity"}
        },
    }
    for key in ("thickness", "minLength", "maxLength", "offset"):
        if key in default_values:
            panel["source_config"][key] = default_values[key]
    if plasma_shell_config is not None:
        unknown = [
            key for key in ("alignment", "length_mode", "thickness", "floating", "opacity")
            if panel[key] is None or panel[key] == "unknown"
        ]
        if (
            panel["length_mode"] == "custom"
            and (
                panel["min_length"] is None
                or panel["max_length"] is None
                or panel["min_length"] > panel["max_length"]
            )
        ):
            unknown.append("custom length bounds")
        if unknown:
            warnings.append("Panel view settings missing or unsupported: " + ", ".join(unknown))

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
    return {"0": "fill", "1": "fit_content", "2": "custom"}.get(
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
