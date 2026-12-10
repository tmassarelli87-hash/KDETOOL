"""Experimental marked-panel removal, restricted to isolated VM sessions."""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

from .inspect import InspectionError
from .plasma_process import PinnedPlasmaShell, PlasmaProcessError
from .vm_desktop_watchdog import _require_vm


def _removal_script(marker: str) -> str:
    if not isinstance(marker, str) or re.fullmatch(r"[0-9a-f]{32}", marker) is None:
        raise InspectionError("invalid transaction marker")
    data = json.dumps(marker)
    return """
(function () {
    var marker = MARKER;
    var matches = [];
    panelIds.forEach(function (id) {
        var panel = panelById(id);
        if (!panel) throw new Error("Panel list changed during recovery");
        panel.currentConfigGroup = ["P2S2_Transaction"];
        if (panel.readConfig("marker", "") === marker) matches.push(panel);
    });
    if (matches.length !== 1) throw new Error("Expected exactly one marked panel");
    var id = matches[0].id;
    matches[0].remove();
    if (panelById(id)) throw new Error("Marked panel remains after removal");
    print("P2S2_MARKED_PANEL_REMOVED:" + JSON.stringify({panel_id: id}));
})();
""".replace("MARKER", data, 1)


def remove_vm_marked_panel(config_dir: Path, marker: str) -> int:
    """Remove a uniquely marked panel in a disposable, isolated VM session."""
    _require_vm()
    script = _removal_script(marker)
    try:
        with PinnedPlasmaShell.open_current(config_dir) as shell:
            result = subprocess.run(
                ["qdbus6", shell.owner, "/PlasmaShell", "org.kde.PlasmaShell.evaluateScript", script],
                capture_output=True, text=True, timeout=30, check=False,
            )
    except (OSError, UnicodeError, subprocess.TimeoutExpired, PlasmaProcessError) as exc:
        raise InspectionError(f"VM marked-panel recovery failed: {exc}") from exc
    match = re.search(r"^P2S2_MARKED_PANEL_REMOVED:(\{[^\n]*\})\s*$", result.stdout, re.MULTILINE)
    if result.returncode or not match:
        raise InspectionError(f"VM marked-panel recovery failed: {result.stderr.strip()} {result.stdout.strip()}")
    try:
        payload = json.loads(match.group(1))
    except json.JSONDecodeError as exc:
        raise InspectionError("invalid VM marked-panel recovery response") from exc
    panel_id = payload.get("panel_id") if isinstance(payload, dict) else None
    if type(panel_id) is not int or panel_id < 0:
        raise InspectionError("invalid VM marked-panel recovery response")
    return panel_id
