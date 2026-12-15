"""Prepare, but do not execute, a Plasma panel import script."""

from __future__ import annotations

import json
import re
from typing import Any

from .inspect import InspectionError, apply_size_hints, valid_plugin_id


def validate_import_plan(
    manifest: dict[str, Any], report: dict[str, Any], *, screen: int, width: int, height: int,
    width_hints: dict[int, int] | None = None,
    height_hints: dict[int, int] | None = None,
) -> str:
    """Build the VM import script after checking its read-only plan."""
    dependencies = report["dependencies"]
    if any(item["approval"] != "approved" for item in dependencies):
        raise InspectionError("explicit approval is required for every widget")
    if any(item["status"] != "installed" for item in dependencies):
        raise InspectionError("all widgets must already be installed")
    return build_import_script(
        manifest, report["layout"]["planned_widget_orders"], screen=screen, width=width,
        height=height, width_hints=width_hints, height_hints=height_hints,
    )


def _validate_config(value: Any, depth: int = 0) -> None:
    if not isinstance(value, dict) or depth > 64:
        raise InspectionError("widget configuration must contain nested groups and string values")
    if depth and not value:
        raise InspectionError("empty widget configuration groups cannot be restored")
    for key, child in value.items():
        if not isinstance(key, str) or not key:
            raise InspectionError("widget configuration keys must be nonempty strings")
        if isinstance(child, dict):
            _validate_config(child, depth + 1)
        elif not isinstance(child, str):
            raise InspectionError("widget configuration values must be strings")


def build_import_script(
    manifest: dict[str, Any],
    planned_orders: list[int],
    *,
    screen: int,
    width: int,
    height: int,
    width_hints: dict[int, int] | None = None,
    height_hints: dict[int, int] | None = None,
    transaction_marker: str | None = None,
) -> str:
    manifest = apply_size_hints(manifest, width_hints, height_hints)
    if transaction_marker is not None and (
        not isinstance(transaction_marker, str)
        or re.fullmatch(r"[0-9a-f]{32}", transaction_marker) is None
    ):
        raise InspectionError("invalid transaction marker")
    if any(type(value) is not int for value in (screen, width, height)):
        raise InspectionError("screen and target dimensions must be integers")
    if screen < 0 or width <= 0 or height <= 0:
        raise InspectionError("invalid target screen or dimensions")
    widgets = sorted(manifest["widgets"], key=lambda widget: widget["order"])
    if (not isinstance(planned_orders, list)
            or any(type(order) is not int for order in planned_orders)
            or planned_orders != [w["order"] for w in widgets[:len(planned_orders)]]):
        raise InspectionError("planned widgets must be an ordered prefix of the manifest")
    if widgets and not planned_orders:
        raise InspectionError("no widgets fit; use install-only instead of creating a panel")

    panel = manifest["panel"]
    if panel.get("applet_order_complete") is False:
        raise InspectionError("widget order is incomplete; review the archive before import")
    location = panel.get("location")
    if location not in ("top", "bottom", "left", "right"):
        raise InspectionError("panel location must be known before import")
    alignment = panel.get("alignment", "unknown")
    length_mode = panel.get("length_mode", "unknown")
    opacity = panel.get("opacity", "unknown")
    floating = panel.get("floating")
    thickness = panel.get("thickness")
    min_length = panel.get("min_length")
    max_length = panel.get("max_length")
    offset = panel.get("offset")
    if alignment not in ("left", "center", "right", "unknown"):
        raise InspectionError("unsupported panel alignment")
    if length_mode not in ("fill", "fit_content", "custom", "unknown"):
        raise InspectionError("unsupported panel length mode")
    if opacity not in ("adaptive", "opaque", "translucent", "unknown"):
        raise InspectionError("unsupported panel opacity")
    if floating is not None and type(floating) is not bool:
        raise InspectionError("invalid floating panel setting")
    if thickness is not None and (type(thickness) is not int or thickness <= 0):
        raise InspectionError("invalid panel thickness")
    if min_length is not None and (type(min_length) is not int or min_length <= 0):
        raise InspectionError("invalid panel minimum length")
    if max_length is not None and (type(max_length) is not int or max_length <= 0):
        raise InspectionError("invalid panel maximum length")
    if offset is not None and type(offset) is not int:
        raise InspectionError("invalid panel offset")
    if (min_length is None) != (max_length is None):
        raise InspectionError("panel minimum and maximum lengths must be supplied together")
    if min_length is not None and max_length is not None and min_length > max_length:
        raise InspectionError("panel minimum length exceeds maximum length")
    if length_mode == "custom" and min_length is None:
        raise InspectionError("custom panel length requires minimum and maximum lengths")
    selected = widgets[:len(planned_orders)]
    axis = "width" if location in ("top", "bottom") else "height"
    hint_key = f"min_{axis}_hint"
    if any(widget.get(hint_key) is None for widget in selected):
        raise InspectionError(f"selected widgets require minimum-{axis} hints")
    available = width if axis == "width" else height
    if sum(widget[hint_key] for widget in selected) > available:
        raise InspectionError(f"selected widgets exceed the target {axis}")
    for widget in selected:
        _validate_config(widget.get("config", {}))
    payload = {
        "screen": screen, "width": width, "height": height, "marker": transaction_marker,
        "panel": {
            "location": location, "alignment": alignment, "length_mode": length_mode,
            "opacity": opacity, "floating": floating, "thickness": thickness,
            "min_length": min_length, "max_length": max_length, "offset": offset,
        },
        "widgets": [
            {"plugin_id": widget["plugin_id"], "config": widget.get("config", {})}
            for widget in selected
        ],
    }
    data = json.dumps(json.dumps(payload, ensure_ascii=True), ensure_ascii=True)
    return """
(function () {
    var data = JSON.parse(DATA);
    if (data.screen >= screenCount) throw new Error("Target screen is unavailable");
    var geometry = screenGeometry(data.screen);
    if (geometry.width !== data.width || geometry.height !== data.height)
        throw new Error("Target geometry changed since planning");
    data.widgets.forEach(function (item) {
        if (knownWidgetTypes.indexOf(item.plugin_id) < 0)
            throw new Error("Widget is unavailable: " + item.plugin_id);
    });
    var panel = null;
    var widgetIds = [];
    try {
        panel = new Panel();
        if (data.marker !== null) {
            panel.currentConfigGroup = ["P2S2_Transaction"];
            panel.writeConfig("marker", data.marker);
            if (panel.readConfig("marker", "") !== data.marker)
                throw new Error("Cannot mark imported panel");
        }
        panel.screen = data.screen;
        panel.location = data.panel.location;
        if (data.panel.alignment !== "unknown") panel.alignment = data.panel.alignment;
        if (data.panel.length_mode !== "unknown")
            panel.lengthMode = data.panel.length_mode === "fit_content" ? "fit" : data.panel.length_mode;
        if (data.panel.opacity !== "unknown") panel.opacity = data.panel.opacity;
        if (data.panel.floating !== null) panel.floating = data.panel.floating;
        if (data.panel.thickness !== null) panel.height = data.panel.thickness;
        if (data.panel.min_length !== null) panel.minimumLength = data.panel.min_length;
        if (data.panel.max_length !== null) panel.maximumLength = data.panel.max_length;
        if (data.panel.offset !== null) panel.offset = data.panel.offset;
        function writeGroup(widget, group, path) {
            Object.keys(group).forEach(function (key) {
                var value = group[key];
                if (typeof value === "string") {
                    widget.currentConfigGroup = path;
                    widget.writeConfig(key, value);
                } else {
                    writeGroup(widget, value, path.concat([key]));
                }
            });
        }
        data.widgets.forEach(function (item) {
            var widget = panel.addWidget(item.plugin_id);
            if (!widget || typeof widget.id !== "number" || widget.id <= 0 ||
                widgetIds.indexOf(widget.id) >= 0)
                throw new Error("Failed to add widget: " + item.plugin_id);
            widgetIds.push(widget.id);
            writeGroup(widget, item.config, []);
            widget.reloadConfig();
        });
        print("P2S2_IMPORT:" + JSON.stringify({panel_id: panel.id, requested_screen: data.screen,
                                               widget_ids: widgetIds}));
    } catch (error) {
        if (panel) panel.remove();
        throw error;
    }
})();
""".replace("DATA", data, 1)


def build_verification_script(panel_id: int, screen: int, plugin_ids: list[str]) -> str:
    if type(panel_id) is not int or panel_id < 0 or type(screen) is not int or screen < 0:
        raise InspectionError("invalid panel or screen ID")
    if not isinstance(plugin_ids, list) or len(plugin_ids) > 256 or not all(
        valid_plugin_id(plugin_id) for plugin_id in plugin_ids
    ):
        raise InspectionError("invalid expected widget plugin IDs")
    expected = json.dumps(sorted(plugin_ids), ensure_ascii=True)
    return (
        "(function () {"
        f"var p=panelById({panel_id});"
        'if (!p) throw new Error("Imported panel is unavailable");'
        f'if (p.screen !== {screen}) throw new Error("Imported panel screen is " + p.screen);'
        "var widgets=p.widgets().map(function(w){return w.type;}).sort();"
        f"if (JSON.stringify(widgets) !== JSON.stringify({expected})) "
        'throw new Error("Imported widgets do not match the plan");'
        'print("P2S2_SCREEN_AND_WIDGETS_VERIFIED:" + JSON.stringify({panel_id:p.id,screen:p.screen}));'
        "})();"
    )


def build_content_verification_script(
    panel_id: int, screen: int, panel: dict[str, Any],
    widgets: list[dict[str, Any]], widget_ids: list[int], *, report: bool = True,
) -> str:
    if type(panel_id) is not int or panel_id < 0 or type(screen) is not int or screen < 0:
        raise InspectionError("invalid panel or screen ID")
    if not isinstance(panel, dict) or not isinstance(widgets, list) or not isinstance(widget_ids, list):
        raise InspectionError("invalid expected panel or widgets")
    if (len(widgets) > 256 or len(widgets) != len(widget_ids)
            or any(type(widget_id) is not int or widget_id <= 0 for widget_id in widget_ids)
            or len(set(widget_ids)) != len(widget_ids)):
        raise InspectionError("invalid expected widget IDs")
    expected_widgets = []
    for widget, widget_id in zip(widgets, widget_ids):
        if not isinstance(widget, dict) or not valid_plugin_id(widget.get("plugin_id")):
            raise InspectionError("invalid expected widget plugin ID")
        config = widget.get("config", {})
        _validate_config(config)
        expected_widgets.append({"id": widget_id, "plugin_id": widget["plugin_id"], "config": config})
    location = panel.get("location")
    alignment = panel.get("alignment", "unknown")
    length = panel.get("length_mode", "unknown")
    opacity = panel.get("opacity", "unknown")
    floating = panel.get("floating")
    thickness = panel.get("thickness")
    min_length = panel.get("min_length")
    max_length = panel.get("max_length")
    offset = panel.get("offset")
    if (location not in ("top", "bottom", "left", "right")
            or alignment not in ("left", "center", "right", "unknown")
            or length not in ("fill", "fit_content", "custom", "unknown")
            or opacity not in ("adaptive", "opaque", "translucent", "unknown")
            or (floating is not None and type(floating) is not bool)
            or (thickness is not None and (type(thickness) is not int or thickness <= 0))):
        raise InspectionError("invalid expected panel properties")
    if (
        (min_length is not None and (type(min_length) is not int or min_length <= 0))
        or (max_length is not None and (type(max_length) is not int or max_length <= 0))
        or (offset is not None and type(offset) is not int)
        or ((min_length is None) != (max_length is None))
        or (min_length is not None and max_length is not None and min_length > max_length)
        or (length == "custom" and min_length is None)
    ):
        raise InspectionError("invalid expected panel geometry")
    payload = {
        "panel_id": panel_id, "screen": screen,
        "panel": {"location": location, "alignment": alignment,
                  "lengthMode": "fit" if length == "fit_content" else length,
                  "opacity": opacity, "floating": floating, "height": thickness,
                  "minimumLength": min_length, "maximumLength": max_length,
                  "offset": offset},
        "widgets": expected_widgets,
    }
    data = json.dumps(json.dumps(payload, ensure_ascii=True), ensure_ascii=True)
    return """
(function () {
    var data = JSON.parse(DATA);
    var panel = panelById(data.panel_id);
    if (!panel || panel.screen !== data.screen) throw new Error("Panel or screen mismatch");
    Object.keys(data.panel).forEach(function (key) {
        var expected = data.panel[key];
        if (expected !== "unknown" && expected !== null && panel[key] !== expected)
            throw new Error("Panel property mismatch: " + key);
    });
    var actual = panel.widgets().map(function (widget) { return widget.id; }).sort();
    var expected = data.widgets.map(function (widget) { return widget.id; }).sort();
    if (JSON.stringify(actual) !== JSON.stringify(expected))
        throw new Error("Widget IDs do not match");
    if (data.widgets.length) {
        panel.currentConfigGroup = ["General"];
        var savedOrder = String(panel.readConfig("AppletOrder", "__P2S2_MISSING_ORDER__"));
        var expectedOrder = data.widgets.map(function (widget) { return String(widget.id); }).join(";");
        if (savedOrder !== expectedOrder) throw new Error("Widget order mismatch");
    }
    function verifyGroup(widget, group, path) {
        Object.keys(group).forEach(function (key) {
            var value = group[key];
            if (typeof value === "string") {
                widget.currentConfigGroup = path;
                var missing = value === "__P2S2_MISSING__" ? "__P2S2_MISSING_2__" : "__P2S2_MISSING__";
                if (widget.readConfig(key, missing) !== value)
                    throw new Error("Widget configuration mismatch");
            } else {
                verifyGroup(widget, value, path.concat([key]));
            }
        });
    }
    data.widgets.forEach(function (item) {
        var widget = panel.widgetById(item.id);
        if (!widget || widget.type !== item.plugin_id) throw new Error("Widget type mismatch");
        verifyGroup(widget, item.config, []);
    });
    if (REPORT) print("P2S2_CONTENT_VERIFIED:" + JSON.stringify({panel_id:panel.id,screen:panel.screen}));
})();
""".replace("REPORT", "true" if report else "false", 1).replace("DATA", data, 1)
