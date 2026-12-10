"""Read-only checks for planning an eventual Plasma recovery."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path, PurePosixPath
from typing import Any


class PreflightError(ValueError):
    """Raised when Plasma recovery checks cannot be performed."""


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
    if fields["ActiveState"] == "active":
        if main_pid == 0:
            raise PreflightError("active Plasma service has no main PID")
        processes = _processes_in_cgroup(fields["ControlGroup"], cgroup_root)
        if main_pid not in processes:
            raise PreflightError("Plasma service changed during inspection; retry")
        other_count = len(processes - {main_pid})
    return {
        "service_state": fields["ActiveState"],
        "kill_mode": fields["KillMode"],
        "restart_policy": fields["Restart"],
        "other_processes_in_service": other_count,
        "safe_to_restore": False,
        "warnings": [
            "Stopping this service may terminate other processes in its control group."
            if fields["KillMode"] in ("control-group", "mixed") and other_count
            else "Service state can change after this read-only check.",
            "This preflight does not synchronize Plasma or make restoration safe.",
        ],
    }
