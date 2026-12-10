"""Watchdog for a verified marked panel in a disposable VM."""

from __future__ import annotations

import argparse
import json
import os
import re
import stat
import uuid
from pathlib import Path
from typing import Any

from .import_script import build_content_verification_script
from .inspect import InspectionError, _invalid_constant, _unique_object
from .plasma_process import PinnedPlasmaShell, PlasmaProcessError
from .restore import _write_record
from .snapshot import SnapshotError, _identity, _private_directory
from .vm_desktop_watchdog import _require_vm
from .vm_panel_recovery import _removal_script, remove_vm_marked_panel
from .watchdog import RecoveryWatchdog, _start_watchdog, _validate_timeout, _wait_for_confirmation


def _read_receipt(state_dir: Path, receipt_id: str) -> dict[str, Any]:
    if not isinstance(receipt_id, str) or re.fullmatch(r"[0-9a-f]{32}", receipt_id) is None:
        raise SnapshotError("invalid VM panel receipt ID")
    try:
        _private_directory(state_dir)
        path = state_dir / f"panel-receipt-{receipt_id}.json"
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            before = os.fstat(stream.fileno())
            if (not stat.S_ISREG(before.st_mode) or before.st_uid != os.getuid()
                    or before.st_mode & 0o077):
                raise SnapshotError("VM panel receipt is not a private regular file")
            data = stream.read(2 * 1024 * 1024 + 1)
            after = os.fstat(stream.fileno())
        if (len(data) > 2 * 1024 * 1024 or _identity(before) != _identity(after)
                or _identity(after) != _identity(path.stat(follow_symlinks=False))):
            raise SnapshotError("VM panel receipt changed or exceeded the size limit")
        record = json.loads(data, object_pairs_hook=_unique_object, parse_constant=_invalid_constant)
    except (OSError, UnicodeError, json.JSONDecodeError, RecursionError, InspectionError) as exc:
        raise SnapshotError(f"cannot read VM panel receipt: {exc}") from exc
    if (not isinstance(record, dict)
            or set(record) != {"version", "config_dir", "marker", "panel_id", "screen",
                               "panel", "widgets", "widget_ids"}
            or type(record["version"]) is not int or record["version"] != 1
            or not isinstance(record["config_dir"], str) or not Path(record["config_dir"]).is_absolute()):
        raise SnapshotError("invalid VM panel receipt")
    try:
        _removal_script(record["marker"], record["panel_id"])
        build_content_verification_script(
            record["panel_id"], record["screen"], record["panel"],
            record["widgets"], record["widget_ids"], report=False,
        )
    except InspectionError as exc:
        raise SnapshotError(f"invalid VM panel receipt: {exc}") from exc
    return record


def start_vm_panel_watchdog(
    state_dir: Path, config_dir: Path, marker: str, *, panel_id: int, screen: int,
    panel: dict[str, Any], widgets: list[dict[str, Any]], widget_ids: list[int], timeout: float,
) -> tuple[RecoveryWatchdog, str]:
    """Persist a panel receipt and arm recovery after panel creation in a VM."""
    _require_vm()
    _validate_timeout(timeout)
    _removal_script(marker, panel_id)
    build_content_verification_script(panel_id, screen, panel, widgets, widget_ids, report=False)
    state_dir = state_dir.absolute()
    config_dir = config_dir.absolute()
    receipt_id = uuid.uuid4().hex
    written = False
    path = state_dir / f"panel-receipt-{receipt_id}.json"
    try:
        _private_directory(state_dir, create=True)
        record = {
            "version": 1, "config_dir": str(config_dir.resolve(strict=True)),
            "marker": marker, "panel_id": panel_id, "screen": screen,
            "panel": panel, "widgets": widgets, "widget_ids": widget_ids,
        }
        if len(json.dumps(record).encode("utf-8")) > 2 * 1024 * 1024:
            raise SnapshotError("VM panel receipt exceeds the size limit")
        _write_record(path, record, replace=False)
        written = True
        guard = _start_watchdog(state_dir, "p2s2.vm_panel_watchdog", [
            "--state-dir", str(state_dir), "--config-dir", str(config_dir),
            "--receipt", receipt_id, "--timeout", str(timeout),
        ])
    except (OSError, ValueError, TypeError) as exc:
        retained = f"; receipt may be present as {receipt_id}" if written or os.path.lexists(path) else ""
        raise SnapshotError(f"cannot arm VM panel watchdog: {exc}{retained}") from exc
    return guard, receipt_id


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--state-dir", type=Path, required=True)
    parser.add_argument("--config-dir", type=Path, required=True)
    parser.add_argument("--receipt", required=True)
    parser.add_argument("--timeout", type=float, required=True)
    parser.add_argument("--control-fd", type=int, required=True)
    parser.add_argument("--ready-fd", type=int, required=True)
    args = parser.parse_args(argv)
    try:
        _require_vm()
        _validate_timeout(args.timeout)
        record = _read_receipt(args.state_dir, args.receipt)
        if args.config_dir.resolve(strict=True) != Path(record["config_dir"]):
            raise SnapshotError("VM panel receipt belongs to a different configuration directory")
        with PinnedPlasmaShell.open_current(args.config_dir):
            pass
        if _wait_for_confirmation(args.control_fd, args.ready_fd, args.timeout):
            print("VM marked panel confirmed; no recovery performed.", flush=True)
            return 0
        record = _read_receipt(args.state_dir, args.receipt)
        if args.config_dir.resolve(strict=True) != Path(record["config_dir"]):
            raise SnapshotError("VM panel receipt belongs to a different configuration directory")
        panel_id = remove_vm_marked_panel(
            args.config_dir, record["marker"], panel_id=record["panel_id"], screen=record["screen"],
            panel=record["panel"], widgets=record["widgets"], widget_ids=record["widget_ids"],
        )
        print(f"VM marked panel {panel_id} removed.", flush=True)
        return 2
    except (OSError, ValueError, PlasmaProcessError) as exc:
        print(f"VM panel watchdog error: {exc}", flush=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
