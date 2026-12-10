"""Shell-synchronized capture for an explicitly disposable VM session."""

from __future__ import annotations

import argparse
import os
import select
import sys
import time
from pathlib import Path

from .plasma_process import PinnedPlasmaShell, PlasmaProcessError, _bus_call
from .snapshot import SnapshotError, _private_directory, create_snapshot
from .vm_desktop_watchdog import _require_vm, _restart_shell
from .watchdog import RecoveryWatchdog, _start_watchdog, _validate_timeout, _wait_for_confirmation


def _start_snapshot_watchdog(
    state_dir: Path, config_dir: Path, shell: PinnedPlasmaShell, timeout: float,
) -> RecoveryWatchdog:
    _validate_timeout(timeout)
    _private_directory(state_dir, create=True)
    return _start_watchdog(state_dir, "p2s2.vm_snapshot", [
        "--state-dir", str(state_dir.absolute()), "--config-dir", str(config_dir.absolute()),
        "--owner", shell.owner, "--pid", str(shell.pid), "--timeout", str(timeout),
    ])


def create_vm_stopped_snapshot(config_dir: Path, state_dir: Path, *, timeout: float = 120) -> str:
    """Capture a stopped VM shell while a separate process guards its restart."""
    _require_vm()
    _validate_timeout(timeout)
    with PinnedPlasmaShell.open_current(config_dir) as shell:
        guard = _start_snapshot_watchdog(state_dir, config_dir, shell, timeout)
        try:
            if time.monotonic() >= guard.deadline or guard.process.poll() is not None:
                raise SnapshotError("VM snapshot watchdog expired before shutdown")
            shell.stop()
            if _bus_call("NameHasOwner", "org.kde.plasmashell") != "false":
                raise SnapshotError("Plasma restarted before snapshot capture")
            snapshot_id = create_snapshot(config_dir, state_dir)
            if (time.monotonic() >= guard.deadline or guard.process.poll() is not None
                    or _bus_call("NameHasOwner", "org.kde.plasmashell") != "false"):
                raise SnapshotError(f"VM snapshot {snapshot_id} was not captured under the guard")
            guard.request_confirmation()
            if guard.wait() != "recovered":
                raise SnapshotError("VM snapshot watchdog did not restart Plasma")
            return snapshot_id
        except (SnapshotError, PlasmaProcessError, OSError) as exc:
            guard.abandon()
            try:
                outcome = guard.wait()
            except SnapshotError as watchdog_error:
                raise SnapshotError(f"{exc}; VM shell restart could not be confirmed: {watchdog_error}") from exc
            raise SnapshotError(f"{exc}; VM snapshot watchdog outcome: {outcome}") from exc


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--state-dir", type=Path, required=True)
    parser.add_argument("--config-dir", type=Path, required=True)
    parser.add_argument("--owner", required=True)
    parser.add_argument("--pid", type=int, required=True)
    parser.add_argument("--timeout", type=float, required=True)
    parser.add_argument("--control-fd", type=int, required=True)
    parser.add_argument("--ready-fd", type=int, required=True)
    args = parser.parse_args(argv)
    try:
        _require_vm()
        _validate_timeout(args.timeout)
        with PinnedPlasmaShell.open_current(args.config_dir) as shell:
            if (shell.owner, shell.pid) != (args.owner, args.pid):
                raise SnapshotError("VM Plasma changed before snapshot watchdog was armed")
            confirmed = _wait_for_confirmation(args.control_fd, args.ready_fd, args.timeout)
            if not select.select([shell.fd], [], [], 30)[0]:
                if confirmed:
                    raise SnapshotError("VM Plasma did not stop for snapshot")
                print("VM Plasma remained running; no restart was needed.", flush=True)
                return 0
            if _bus_call("NameHasOwner", "org.kde.plasmashell") != "false":
                raise SnapshotError("another Plasma instance claimed the session bus")
            _restart_shell(shell.owner)
            print("VM Plasma restarted after snapshot.", flush=True)
            return 2
    except (OSError, SnapshotError, PlasmaProcessError, ValueError) as exc:
        print(f"VM snapshot watchdog error: {exc}", file=sys.stderr, flush=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
