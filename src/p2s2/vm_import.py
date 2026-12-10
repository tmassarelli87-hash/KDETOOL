"""Disposable-VM-only integration of import planning and rollback watchdog."""

from __future__ import annotations

import json
import re
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .import_script import build_content_verification_script, build_import_script
from .inspect import InspectionError, inspect_manifest
from .restore import prepare_restore
from .snapshot import SnapshotError, compare_snapshot
from .vm_desktop_watchdog import (
    VMDesktopWatchdog, _require_vm, start_supervised_vm_desktop_watchdog as start_vm_desktop_watchdog,
)
from .watchdog import _validate_timeout


_DBUS = [
    "qdbus6", "org.kde.plasmashell", "/PlasmaShell",
    "org.kde.PlasmaShell.evaluateScript",
]


@dataclass
class PendingVMImport:
    panel_id: int
    widget_ids: list[int]
    omitted_orders: list[int]
    watchdog: VMDesktopWatchdog


def _evaluate(script: str) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(_DBUS + [script], capture_output=True, text=True,
                              timeout=30, check=False)
    except (OSError, UnicodeError, subprocess.TimeoutExpired) as exc:
        raise InspectionError(f"cannot execute Plasma test script: {exc}") from exc


def start_vm_import(
    manifest: dict[str, Any], *, state_dir: Path, snapshot_id: str, config_dir: Path,
    screen: int, width: int, height: int, approved_plugins: set[str], timeout: float,
    width_hints: dict[int, int] | None = None,
    height_hints: dict[int, int] | None = None,
) -> PendingVMImport:
    """Start an import only in an explicitly opted-in, disposable VM."""
    _require_vm()
    _validate_timeout(timeout)
    report = inspect_manifest(
        manifest, width, height, width_hints=width_hints, height_hints=height_hints,
        approved_plugins=approved_plugins,
    )
    dependencies = report["dependencies"]
    if any(item["approval"] != "approved" for item in dependencies):
        raise InspectionError("explicit approval is required for every widget")
    if any(item["status"] != "installed" for item in dependencies):
        raise InspectionError("all widgets must already be installed in the VM")
    orders = report["layout"]["planned_widget_orders"]
    script = build_import_script(
        manifest, orders, screen=screen, width=width, height=height,
        width_hints=width_hints, height_hints=height_hints,
    )
    if any(value != "unchanged" for value in
           compare_snapshot(state_dir, snapshot_id, config_dir).values()):
        raise InspectionError("VM configuration does not match the pre-import snapshot")
    operation = prepare_restore(state_dir, snapshot_id, config_dir)
    try:
        guard = start_vm_desktop_watchdog(state_dir, operation, config_dir, timeout)
    except SnapshotError as exc:
        raise InspectionError(f"cannot arm VM rollback transaction {operation}: {exc}") from exc
    try:
        if (time.monotonic() >= guard.deadline or guard.process.poll() is not None
                or (guard.monitor is not None and guard.monitor.poll() is not None)):
            raise InspectionError("VM watchdog expired or failed before panel creation")
        result = _evaluate(script)
        match = re.search(r"^P2S2_IMPORT:(\{[^\n]*\})\s*$", result.stdout, re.MULTILINE)
        if result.returncode or not match:
            raise InspectionError(f"VM panel creation failed: {result.stderr.strip()} {result.stdout.strip()}")
        payload = json.loads(match.group(1))
        panel_id = payload.get("panel_id") if isinstance(payload, dict) else None
        if type(panel_id) is not int or panel_id < 0:
            raise InspectionError("invalid imported panel ID")
        widget_ids = payload.get("widget_ids")
        if not isinstance(widget_ids, list):
            raise InspectionError("invalid imported widget IDs")
        selected = sorted(manifest["widgets"], key=lambda widget: widget["order"])[:len(orders)]
        verify_script = build_content_verification_script(
            panel_id, screen, manifest["panel"], selected, widget_ids,
        )
        while (time.monotonic() < guard.deadline and guard.process.poll() is None
               and (guard.monitor is None or guard.monitor.poll() is None)):
            check = _evaluate(verify_script)
            if check.returncode == 0 and "P2S2_CONTENT_VERIFIED:" in check.stdout:
                if (time.monotonic() >= guard.deadline or guard.process.poll() is not None
                        or (guard.monitor is not None and guard.monitor.poll() is not None)):
                    break
                return PendingVMImport(
                    panel_id, widget_ids, report["layout"]["omitted_widget_orders"], guard,
                )
            time.sleep(0.25)
        raise InspectionError("VM panel verification failed or watchdog timed out")
    except (InspectionError, ValueError) as exc:
        guard.abandon()
        try:
            outcome = guard.wait()
        except SnapshotError as watchdog_error:
            raise InspectionError(f"{exc}; VM rollback could not be confirmed: {watchdog_error}") from exc
        if outcome != "recovered":
            raise InspectionError(f"{exc}; unexpected VM watchdog outcome: {outcome}") from exc
        raise InspectionError(f"{exc}; VM rollback completed") from exc
