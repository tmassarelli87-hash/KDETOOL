"""Experimental watchdog that extracts recovery files without restoring Plasma."""

from __future__ import annotations

import argparse
import math
import os
import select
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from .snapshot import SnapshotError, extract_snapshot, verify_snapshot


@dataclass
class RecoveryWatchdog:
    process: subprocess.Popen
    control_fd: int
    log_path: Path
    deadline: float

    def abandon(self) -> None:
        if self.control_fd != -1:
            os.close(self.control_fd)
            self.control_fd = -1

    def request_confirmation(self) -> None:
        if self.control_fd == -1:
            raise SnapshotError(f"watchdog is no longer active; see {self.log_path}")
        try:
            os.write(self.control_fd, b"confirm\n")
        except OSError as exc:
            raise SnapshotError(f"cannot confirm watchdog; see {self.log_path}: {exc}") from exc
        finally:
            self.abandon()

    def confirm(self) -> None:
        self.request_confirmation()
        if self.wait() != "confirmed":
            raise SnapshotError(f"watchdog already performed recovery; see {self.log_path}")

    def wait(self) -> Literal["confirmed", "recovered"]:
        try:
            code = self.process.wait()
        finally:
            self.abandon()
        if code not in (0, 2):
            raise SnapshotError(f"watchdog failed (exit {code}); see {self.log_path}")
        return "confirmed" if code == 0 else "recovered"


def _validate_timeout(timeout: float) -> None:
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
        raise SnapshotError("watchdog timeout must be a positive number")
    if not math.isfinite(timeout) or timeout <= 0 or timeout > 3600:
        raise SnapshotError("watchdog timeout must be between 0 and 3600 seconds")


def _start_watchdog(state_dir: Path, module: str, arguments: list[str]) -> RecoveryWatchdog:
    read_fd, write_fd = os.pipe()
    ready_read, ready_write = os.pipe()
    try:
        log_fd, log_name = tempfile.mkstemp(prefix="watchdog-", suffix=".log", dir=state_dir)
        log_path = Path(log_name)
        with os.fdopen(log_fd, "wb") as log:
            process = subprocess.Popen(
                [
                    sys.executable, "-m", module, *arguments,
                    "--control-fd", str(read_fd), "--ready-fd", str(ready_write),
                ],
                stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                pass_fds=(read_fd, ready_write), start_new_session=True,
            )
        os.close(read_fd)
        read_fd = -1
        os.close(ready_write)
        ready_write = -1
        ready, _, _ = select.select([ready_read], [], [], 15)
        message = os.read(ready_read, 128) if ready else b""
        try:
            prefix, deadline_text = message.decode("ascii").strip().split(" ", 1)
            deadline = float(deadline_text)
        except (UnicodeError, ValueError):
            raise SnapshotError(f"watchdog did not start; see {log_path}") from None
        if prefix != "READY" or not math.isfinite(deadline):
            raise SnapshotError(f"watchdog did not start; see {log_path}")
        return RecoveryWatchdog(process, write_fd, log_path, deadline)
    except OSError as exc:
        os.close(write_fd)
        raise SnapshotError(f"cannot start recovery watchdog: {exc}") from exc
    except SnapshotError:
        os.close(write_fd)
        raise
    finally:
        if read_fd != -1:
            os.close(read_fd)
        if ready_write != -1:
            os.close(ready_write)
        os.close(ready_read)


def start_recovery_watchdog(
    state_dir: Path, snapshot_id: str, destination: Path, timeout: float,
) -> RecoveryWatchdog:
    _validate_timeout(timeout)
    verify_snapshot(state_dir, snapshot_id)
    state_dir = state_dir.absolute()
    destination = destination.absolute()
    if os.path.lexists(destination):
        raise SnapshotError("watchdog recovery destination already exists")
    if not destination.parent.is_dir():
        raise SnapshotError("watchdog recovery destination parent does not exist")
    return _start_watchdog(state_dir, "p2s2.watchdog", [
        "--state-dir", str(state_dir), "--snapshot", snapshot_id,
        "--destination", str(destination), "--timeout", str(timeout),
    ])


def _wait_for_confirmation(control_fd: int, ready_fd: int, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    os.write(ready_fd, f"READY {deadline!r}\n".encode("ascii"))
    os.close(ready_fd)
    remaining = max(0.0, deadline - time.monotonic())
    ready, _, _ = select.select([control_fd], [], [], remaining)
    command = os.read(control_fd, 32) if ready else b""
    os.close(control_fd)
    return command == b"confirm\n" and time.monotonic() < deadline


def _worker(
    state_dir: Path, snapshot_id: str, destination: Path, timeout: float,
    control_fd: int, ready_fd: int,
) -> int:
    verify_snapshot(state_dir, snapshot_id)
    if _wait_for_confirmation(control_fd, ready_fd, timeout):
        print("Confirmed; no recovery files extracted.", flush=True)
        return 0
    files = extract_snapshot(state_dir, snapshot_id, destination)
    print(f"Extracted {len(files)} recovery files to {destination}; Plasma was not restored.",
          flush=True)
    return 2


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--state-dir", type=Path, required=True)
    parser.add_argument("--snapshot", required=True)
    parser.add_argument("--destination", type=Path, required=True)
    parser.add_argument("--timeout", type=float, required=True)
    parser.add_argument("--control-fd", type=int, required=True)
    parser.add_argument("--ready-fd", type=int, required=True)
    args = parser.parse_args(argv)
    try:
        return _worker(args.state_dir, args.snapshot, args.destination, args.timeout,
                       args.control_fd, args.ready_fd)
    except (OSError, SnapshotError, ValueError) as exc:
        print(f"watchdog error: {exc}", file=sys.stderr, flush=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
