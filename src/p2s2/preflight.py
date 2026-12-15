"""Read-only checks for planning an eventual Plasma recovery."""

from __future__ import annotations

import os
import json
import re
import select
import subprocess
from pathlib import Path, PurePosixPath
from typing import Any

from .inspect import valid_plugin_id
from .plasma_process import PinnedPlasmaShell, PlasmaProcessError, _owner


class PreflightError(ValueError):
    """Raised when Plasma recovery checks cannot be performed."""


def inspect_live_screen(
    config_dir: Path, screen: int, width: int, height: int, plugin_ids: set[str],
) -> dict[str, Any]:
    """Compare a proposed layout with a pinned, running Plasma session."""
    if (any(type(value) is not int for value in (screen, width, height))
            or screen < 0 or width <= 0 or height <= 0):
        raise PreflightError("invalid target screen or dimensions")
    if not isinstance(plugin_ids, set) or not all(valid_plugin_id(value) for value in plugin_ids):
        raise PreflightError("invalid target widget IDs")
    payload = json.dumps(json.dumps({
        "screen": screen, "plugins": sorted(plugin_ids),
    }, ensure_ascii=True), ensure_ascii=True)
    script = """
(function () {
    var data = JSON.parse(DATA);
    var available = data.screen < screenCount;
    var geometry = available ? screenGeometry(data.screen) : null;
    print("P2S2_SCREEN_CHECK:" + JSON.stringify({
        available: available, width: available ? geometry.width : null,
        height: available ? geometry.height : null,
        missing_plugins: data.plugins.filter(function (id) {
            return knownWidgetTypes.indexOf(id) < 0;
        })
    }));
})();
""".replace("DATA", payload, 1)
    try:
        with PinnedPlasmaShell.open_current(config_dir) as shell:
            result = subprocess.run(
                ["qdbus6", shell.owner, "/PlasmaShell", "org.kde.PlasmaShell.evaluateScript", script],
                capture_output=True, text=True, timeout=30, check=False,
            )
            if _owner() != shell.owner or select.select([shell.fd], [], [], 0)[0]:
                raise PreflightError("Plasma changed during screen inspection")
    except (OSError, UnicodeError, subprocess.TimeoutExpired, PlasmaProcessError) as exc:
        raise PreflightError(f"cannot inspect live Plasma screen: {exc}") from exc
    match = re.fullmatch(r"P2S2_SCREEN_CHECK:(\{[^\n]*\})\s*", result.stdout)
    if result.returncode or not match:
        raise PreflightError(f"cannot inspect live Plasma screen: {result.stderr.strip()} {result.stdout.strip()}")
    try:
        data = json.loads(match.group(1))
    except json.JSONDecodeError as exc:
        raise PreflightError("invalid Plasma screen response") from exc
    if (not isinstance(data, dict) or set(data) != {"available", "width", "height", "missing_plugins"}
            or type(data["available"]) is not bool or not isinstance(data["missing_plugins"], list)
            or any(not isinstance(item, str) or item not in plugin_ids for item in data["missing_plugins"])
            or len(data["missing_plugins"]) != len(set(data["missing_plugins"]))):
        raise PreflightError("invalid Plasma screen response")
    if not data["available"]:
        raise PreflightError("target screen is unavailable")
    if type(data["width"]) is not int or type(data["height"]) is not int:
        raise PreflightError("invalid Plasma screen geometry")
    if (data["width"], data["height"]) != (width, height):
        raise PreflightError(
            f"target screen geometry changed: {data['width']}x{data['height']} instead of {width}x{height}"
        )
    if data["missing_plugins"]:
        raise PreflightError("widgets unavailable to Plasma: " + ", ".join(data["missing_plugins"]))
    return {
        "screen": screen, "width": width, "height": height,
        "warning": "Read-only observation; the session can change and this does not authorize an import.",
    }


def _processes_in_cgroup(group: str, root: Path) -> set[int]:
    path = PurePosixPath(group)
    if not group.startswith("/") or ".." in path.parts or path == PurePosixPath("/"):
        raise PreflightError("invalid or empty Plasma service cgroup")
    directory = root.joinpath(*path.parts[1:])
    if not directory.is_dir():
        raise PreflightError("Plasma service cgroup is unavailable")
    processes: set[int] = set()

    def fail(error: OSError) -> None:
        raise error

    try:
        for current, _, _ in os.walk(directory, followlinks=False, onerror=fail):
            entries = (Path(current) / "cgroup.procs").read_text(encoding="ascii").split()
            for entry in entries:
                if not entry.isascii() or not entry.isdecimal() or int(entry) <= 0:
                    raise PreflightError("invalid PID in Plasma service cgroup")
                processes.add(int(entry))
    except (OSError, UnicodeError) as exc:
        raise PreflightError(f"cannot read Plasma service cgroup: {exc}") from exc
    return processes


def inspect_plasma_service(*, cgroup_root: Path = Path("/sys/fs/cgroup")) -> dict[str, Any]:
    try:
        result = subprocess.run(
            [
                "systemctl", "--user", "show", "plasma-plasmashell.service",
                "--property=LoadState,ActiveState,MainPID,ControlGroup,KillMode,Restart",
                "--no-pager",
            ],
            capture_output=True, text=True, timeout=15, check=False,
        )
    except (OSError, subprocess.TimeoutExpired, UnicodeError) as exc:
        raise PreflightError(f"cannot inspect Plasma service: {exc}") from exc
    if result.returncode:
        raise PreflightError(f"cannot inspect Plasma service: {result.stderr.strip()}")
    fields: dict[str, str] = {}
    for line in result.stdout.splitlines():
        key, separator, value = line.partition("=")
        if not separator or key in fields:
            raise PreflightError("invalid Plasma service response")
        fields[key] = value
    required = {"LoadState", "ActiveState", "MainPID", "ControlGroup", "KillMode", "Restart"}
    if not required.issubset(fields):
        raise PreflightError("incomplete Plasma service response")
    if fields["LoadState"] != "loaded":
        raise PreflightError(f"Plasma service is not loaded: {fields['LoadState']}")
    try:
        main_pid = int(fields["MainPID"])
    except ValueError as exc:
        raise PreflightError("invalid Plasma service main PID") from exc
    if main_pid < 0:
        raise PreflightError("invalid Plasma service main PID")
    other_count = None
    other_pids = None
    if fields["ActiveState"] == "active":
        if main_pid == 0:
            raise PreflightError("active Plasma service has no main PID")
        processes = _processes_in_cgroup(fields["ControlGroup"], cgroup_root)
        if main_pid not in processes:
            raise PreflightError("Plasma service changed during inspection; retry")
        other_pids = sorted(processes - {main_pid})
        other_count = len(other_pids)
    warnings = []
    if fields["KillMode"] in ("control-group", "mixed") and other_count:
        warnings.append("Stopping this service may terminate other processes in its control group.")
    warnings.append("Service state can change after this read-only check.")
    if fields["Restart"] != "no":
        warnings.append(
            f"Plasma restart policy is {fields['Restart']}; a shell stopped outside systemd may restart."
        )
    warnings.append("This preflight does not synchronize Plasma or make restoration safe.")
    return {
        "service_state": fields["ActiveState"],
        "kill_mode": fields["KillMode"],
        "restart_policy": fields["Restart"],
        "other_processes_in_service": other_count,
        "other_process_pids": other_pids,
        "safe_to_restore": False,
        "warnings": warnings,
    }
