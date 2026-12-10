"""Internal file-restore watchdog; callers must keep Plasma stopped throughout."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from .restore import arm_restore, confirm_armed_restore, resume_restore
from .snapshot import SnapshotError
from .watchdog import (
    RecoveryWatchdog, _start_watchdog, _validate_timeout, _wait_for_confirmation,
)


def start_restore_watchdog(
    state_dir: Path, operation: str, config_dir: Path, timeout: float,
) -> RecoveryWatchdog:
    """Start only when the caller can guarantee exclusive stopped-Plasma access."""
    _validate_timeout(timeout)
    state_dir = state_dir.absolute()
    config_dir = config_dir.absolute()
    return _start_watchdog(state_dir, "p2s2.restore_watchdog", [
        "--state-dir", str(state_dir), "--operation", operation,
        "--config-dir", str(config_dir), "--timeout", str(timeout),
    ])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--state-dir", required=True, type=Path)
    parser.add_argument("--operation", required=True)
    parser.add_argument("--config-dir", required=True, type=Path)
    parser.add_argument("--timeout", required=True, type=float)
    parser.add_argument("--control-fd", required=True, type=int)
    parser.add_argument("--ready-fd", required=True, type=int)
    args = parser.parse_args(argv)
    try:
        _validate_timeout(args.timeout)
        arm_restore(args.state_dir, args.operation, args.config_dir)
        if _wait_for_confirmation(args.control_fd, args.ready_fd, args.timeout):
            confirm_armed_restore(args.state_dir, args.operation, args.config_dir)
            print("Confirmed; configuration was not restored.", flush=True)
            return 0
        backup = resume_restore(args.state_dir, args.operation, args.config_dir)
        print(f"Configuration restored. Previous configuration snapshot: {backup}", flush=True)
        return 2
    except (OSError, SnapshotError, ValueError) as exc:
        print(f"restore watchdog error: {exc}", file=sys.stderr, flush=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
