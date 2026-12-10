"""Read-only archive validation, dependency audit and layout planning."""

from __future__ import annotations

import json
import re
import subprocess
import zipfile
import zlib
from pathlib import Path
from typing import Any


class InspectionError(ValueError):
    """Raised when an archive or dependency cannot be inspected safely."""


_PLUGIN_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,255}\Z")
_MAX_MANIFEST_SIZE = 1024 * 1024
_MAX_WIDGETS = 256


def valid_plugin_id(value: Any) -> bool:
    return isinstance(value, str) and _PLUGIN_ID.fullmatch(value) is not None


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise InspectionError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def _invalid_constant(value: str) -> None:
    raise InspectionError(f"invalid JSON constant: {value}")


def read_manifest(path: Path) -> dict[str, Any]:
    try:
        with zipfile.ZipFile(path) as archive:
            entries = [item for item in archive.infolist() if item.filename == "manifest.json"]
            if len(entries) != 1:
                raise InspectionError("archive must contain exactly one manifest.json")
            entry = entries[0]
            if entry.file_size > _MAX_MANIFEST_SIZE:
                raise InspectionError("manifest.json exceeds the size limit")
            with archive.open(entry) as stream:
                data = stream.read(_MAX_MANIFEST_SIZE + 1)
            if len(data) > _MAX_MANIFEST_SIZE:
                raise InspectionError("manifest.json exceeds the size limit")
        manifest = json.loads(
            data, object_pairs_hook=_unique_object, parse_constant=_invalid_constant
        )
    except (OSError, zipfile.BadZipFile, UnicodeError, json.JSONDecodeError,
            RuntimeError, NotImplementedError, EOFError, zlib.error, RecursionError) as exc:
        raise InspectionError(f"cannot read archive: {exc}") from exc

    validate_manifest(manifest)
    return manifest


def validate_manifest(manifest: Any) -> None:
    if not isinstance(manifest, dict) or manifest.get("schema_version") != "1.0":
        raise InspectionError("unsupported or missing manifest schema version")
    panel = manifest.get("panel")
    widgets = manifest.get("widgets")
    if not isinstance(panel, dict) or not isinstance(widgets, list):
        raise InspectionError("manifest must contain a panel object and widgets array")
    if "applet_order_complete" in panel and type(panel["applet_order_complete"]) is not bool:
        raise InspectionError("applet order completeness must be a boolean")
    if len(widgets) > _MAX_WIDGETS:
        raise InspectionError("manifest contains too many widgets")
    orders: set[int] = set()
    for widget in widgets:
        if not isinstance(widget, dict):
            raise InspectionError("each widget must be an object")
        plugin_id = widget.get("plugin_id")
        if not valid_plugin_id(plugin_id):
            raise InspectionError("invalid widget plugin ID")
        order = widget.get("order")
        if type(order) is not int or order < 0 or order in orders:
            raise InspectionError("widget orders must be distinct non-negative integers")
        orders.add(order)
        for axis in ("width", "height"):
            hint = widget.get(f"min_{axis}_hint")
            if hint is not None and (type(hint) is not int or hint <= 0):
                raise InspectionError(f"minimum-{axis} hints must be positive integers or null")


def installed_plugins(plugin_ids: set[str]) -> dict[str, bool]:
    result: dict[str, bool] = {}
    for plugin_id in sorted(plugin_ids):
        try:
            completed = subprocess.run(
                ["kpackagetool6", "-t", "Plasma/Applet", "-s", plugin_id],
                capture_output=True, text=True, timeout=15, check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise InspectionError(f"cannot query installed applets: {exc}") from exc
        if completed.returncode not in (0, 3):
            raise InspectionError(
                f"cannot query applet {plugin_id} (exit {completed.returncode}): "
                f"{completed.stderr.strip()}"
            )
        result[plugin_id] = completed.returncode == 0
    return result


def apply_size_hints(
    manifest: dict[str, Any], width_hints: dict[int, int] | None = None,
    height_hints: dict[int, int] | None = None,
) -> dict[str, Any]:
    validate_manifest(manifest)
    widths = width_hints if width_hints is not None else {}
    heights = height_hints if height_hints is not None else {}
    orders = {widget["order"] for widget in manifest["widgets"]}
    for axis, hints in (("width", widths), ("height", heights)):
        for order, hint in hints.items():
            if type(order) is not int or order not in orders:
                raise InspectionError(f"{axis} hint refers to unknown widget order: {order}")
            if type(hint) is not int or hint <= 0:
                raise InspectionError(f"{axis} hint for widget {order} must be a positive integer")
    return {
        **manifest,
        "widgets": [
            {
                **widget,
                "min_width_hint": widths.get(widget["order"], widget.get("min_width_hint")),
                "min_height_hint": heights.get(widget["order"], widget.get("min_height_hint")),
            }
            for widget in manifest["widgets"]
        ],
    }


def inspect_manifest(
    manifest: dict[str, Any], width: int, height: int,
    *, width_hints: dict[int, int] | None = None,
    height_hints: dict[int, int] | None = None,
    approved_plugins: set[str] | None = None,
) -> dict[str, Any]:
    resolved = apply_size_hints(manifest, width_hints, height_hints)
    if width <= 0 or height <= 0:
        raise InspectionError("target dimensions must be positive logical pixels")
    widgets = sorted(resolved["widgets"], key=lambda widget: widget["order"])
    hints = width_hints if width_hints is not None else {}
    heights = height_hints if height_hints is not None else {}
    plugin_ids = {widget["plugin_id"] for widget in widgets}
    approved = approved_plugins if approved_plugins is not None else set()
    if not isinstance(approved, set) or not all(valid_plugin_id(item) for item in approved):
        raise InspectionError("approved widget IDs must be valid plugin IDs")
    unknown_approvals = approved - plugin_ids
    if unknown_approvals:
        raise InspectionError(
            "approval does not match an archive widget: " + ", ".join(sorted(unknown_approvals))
        )
    inventory = installed_plugins(plugin_ids)
    location = manifest["panel"].get("location")
    available = (
        width if location in ("top", "bottom")
        else height if location in ("left", "right")
        else None
    )
    placed: list[int] = []
    omitted: list[int] = []
    used = 0
    reason = None
    if manifest["panel"].get("applet_order_complete") is False:
        reason = "The exported widget order is incomplete; review it before planning a layout."
    elif available is None:
        reason = "Unknown panel location requires install-only mode."
    axis = "height" if location in ("left", "right") else "width"
    for widget in widgets:
        hint = widget.get(f"min_{axis}_hint")
        if reason is None and hint is None:
            reason = (
                f"At least one widget has no minimum-{axis} hint; "
                "remaining widgets cannot be planned safely; use install-only if needed."
            )
        if reason is None and used + hint > available:
            reason = f"Remaining widgets do not fit in the target logical {axis}."
        if reason is not None:
            omitted.append(widget["order"])
        else:
            placed.append(widget["order"])
            used += hint
    return {
        "dependencies": [
            {
                "plugin_id": plugin_id,
                "status": "installed" if installed else "not_found",
                "approval": "approved" if plugin_id in approved else "required",
            }
            for plugin_id, installed in inventory.items()
        ],
        "layout": {
            "location": location,
            "target_width": width,
            "target_height": height,
            "available_length": available,
            "width_hints": [
                {
                    "order": widget["order"],
                    "width": widget.get("min_width_hint"),
                    "source": "user" if widget["order"] in hints else "manifest",
                }
                for widget in widgets
            ],
            "height_hints": [
                {
                    "order": widget["order"],
                    "height": widget.get("min_height_hint"),
                    "source": "user" if widget["order"] in heights else "manifest",
                }
                for widget in widgets
            ],
            "planned_widget_orders": placed,
            "omitted_widget_orders": omitted,
            "reason": reason,
        },
        "warnings": [
            "Widget packages may execute arbitrary QML or native code; installed does not mean trusted.",
            "A plugin not found by kpackagetool6 may require another discovery mechanism.",
            "Size hints are estimates and do not guarantee that the resulting layout will fit.",
            "Approvals apply only to this preview; no installation or import has been authorized.",
            "This is a read-only estimate. No packages were installed and no panel was modified.",
        ],
    }
