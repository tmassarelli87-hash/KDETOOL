"""Disposable-VM experiment for a shell-aware recovery watchdog."""

from __future__ import annotations

import argparse
import os
import select
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from .plasma_process import PinnedPlasmaShell, PlasmaProcessError, _bus_call, _owner, _owner_pid
from .restore import (
    arm_restore, confirm_armed_restore, release_completed_restore, restore_has_claim,
    restore_status, resume_restore,
)
from .snapshot import SnapshotError
from .watchdog import (
    RecoveryWatchdog, _start_watchdog, _validate_timeout, _wait_for_confirmation,
)


@dataclass
class VMDesktopWatchdog(RecoveryWatchdog):
    state_dir: Path
    operation: str
    config_dir: Path
    monitor: subprocess.Popen | None = None
    monitor_log_path: Path | None = None

    def request_confirmation(self) -> None:
        if self.monitor is not None and self.monitor.poll() is not None:
            self.abandon()
            raise SnapshotError(f"VM watchdog monitor stopped; see {self.monitor_log_path}")
        super().request_confirmation()

    def wait(self) -> Literal["confirmed", "recovered"]:
        if self.monitor is None:
            return super().wait()
        try:
            code = self.process.wait()
        finally:
            self.abandon()
        monitor_code = self.monitor.wait()
        if code in (0, 2) and monitor_code == 0:
            return "confirmed" if code == 0 else "recovered"
        if code not in (0, 2) and monitor_code == 2:
            return "recovered"
        raise SnapshotError(
            f"VM watchdog or monitor failed (exits {code}, {monitor_code}); "
            f"see {self.log_path} and {self.monitor_log_path}"
        )


def _require_vm() -> None:
    if os.environ.get("P2S2_RUN_PLASMA_VM_TEST") != "1":
        raise SnapshotError("desktop watchdog experiment requires explicit disposable VM opt-in")
    try:
        result = subprocess.run(
            ["systemd-detect-virt", "--vm"], capture_output=True, text=True,
            timeout=10, check=False,
        )
    except (OSError, UnicodeError, subprocess.TimeoutExpired) as exc:
        raise SnapshotError(f"cannot verify VM: {exc}") from exc
    if result.returncode:
        raise SnapshotError("desktop watchdog experiment requires a disposable VM")


def start_vm_desktop_watchdog(
    state_dir: Path, operation: str, config_dir: Path, timeout: float,
) -> VMDesktopWatchdog:
    """Run only against a disposable, isolated Plasma test session."""
    _require_vm()
    _validate_timeout(timeout)
    state_dir = state_dir.absolute()
    guard = _start_watchdog(state_dir, "p2s2.vm_desktop_watchdog", [
        "--state-dir", str(state_dir), "--operation", operation,
        "--config-dir", str(config_dir.absolute()), "--timeout", str(timeout),
    ])
    return VMDesktopWatchdog(
        guard.process, guard.control_fd, guard.log_path, guard.deadline,
        state_dir, operation, config_dir.absolute(),
    )


def start_supervised_vm_desktop_watchdog(
    state_dir: Path, operation: str, config_dir: Path, timeout: float,
) -> VMDesktopWatchdog:
    """Arm an additional independent monitor before allowing VM mutation."""
    guard = start_vm_desktop_watchdog(state_dir, operation, config_dir, timeout)
    try:
        monitor, log_path = _start_monitor(guard)
    except SnapshotError as exc:
        guard.abandon()
        try:
            outcome = guard.wait()
        except SnapshotError as recovery_error:
            raise SnapshotError(f"cannot start VM monitor: {exc}; watchdog failed: {recovery_error}") from exc
        raise SnapshotError(f"cannot start VM monitor: {exc}; watchdog outcome: {outcome}") from exc
    guard.monitor = monitor
    guard.monitor_log_path = log_path
    return guard


def _start_monitor(guard: VMDesktopWatchdog) -> tuple[subprocess.Popen, Path]:
    if not hasattr(os, "pidfd_open"):
        raise SnapshotError("VM watchdog monitor requires pidfd support")
    pidfd = ready_read = ready_write = -1
    monitor = None
    try:
        pidfd = os.pidfd_open(guard.process.pid)
        ready_read, ready_write = os.pipe()
        log_fd, log_name = tempfile.mkstemp(prefix="monitor-", suffix=".log", dir=guard.state_dir)
        log_path = Path(log_name)
        with os.fdopen(log_fd, "wb") as log:
            monitor = subprocess.Popen(
                [
                    sys.executable, "-m", "p2s2.vm_desktop_watchdog",
                    "--state-dir", str(guard.state_dir), "--operation", guard.operation,
                    "--config-dir", str(guard.config_dir), "--monitor-pidfd", str(pidfd),
                    "--ready-fd", str(ready_write),
                ],
                stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                pass_fds=(pidfd, ready_write), start_new_session=True,
            )
        os.close(ready_write)
        ready_write = -1
        ready, _, _ = select.select([ready_read], [], [], 15)
        if not ready or os.read(ready_read, 32) != b"READY\n":
            raise SnapshotError(f"VM watchdog monitor did not start; see {log_path}")
        return monitor, log_path
    except (OSError, SnapshotError) as exc:
        if monitor is not None and monitor.poll() is None:
            monitor.terminate()
            try:
                monitor.wait(timeout=10)
            except subprocess.TimeoutExpired:
                monitor.kill()
                monitor.wait()
        raise SnapshotError(f"cannot start VM watchdog monitor: {exc}") from exc
    finally:
        for fd in (pidfd, ready_read, ready_write):
            if fd != -1:
                os.close(fd)


def _restart_shell(previous_owner: str) -> subprocess.Popen:
    if _bus_call("NameHasOwner", "org.kde.plasmashell") != "false":
        raise SnapshotError("cannot restart Plasma while its D-Bus name is owned")
    shell = subprocess.Popen(
        ["plasmashell", "--no-respawn"], stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline:
            if shell.poll() is not None:
                raise SnapshotError("restarted Plasma exited before becoming ready")
            has_owner = _bus_call("NameHasOwner", "org.kde.plasmashell")
            if has_owner == "true":
                owner = _owner()
                if owner == previous_owner or _owner_pid(owner) != shell.pid:
                    raise SnapshotError("another Plasma instance claimed the session bus")
                return shell
            if has_owner != "false":
                raise SnapshotError("invalid Plasma D-Bus ownership response")
            time.sleep(0.25)
        raise SnapshotError("restarted Plasma did not become ready")
    except (OSError, SnapshotError, PlasmaProcessError):
        if shell.poll() is None:
            shell.terminate()
            try:
                shell.wait(timeout=10)
            except subprocess.TimeoutExpired:
                shell.kill()
                shell.wait()
        raise


def recover_crashed_vm_watchdog(
    guard: VMDesktopWatchdog,
) -> tuple[str, subprocess.Popen]:
    """Resume a crashed watchdog's armed transaction in an isolated VM session."""
    _require_vm()
    code = guard.process.poll()
    if code is None or code in (0, 2):
        raise SnapshotError("VM watchdog has not failed")
    if guard.monitor is not None:
        raise SnapshotError("a supervised watchdog must be recovered by its monitor")
    guard.abandon()
    return _recover_failed_transaction(guard.state_dir, guard.operation, guard.config_dir)


def _recover_failed_transaction(
    state_dir: Path, operation: str, config_dir: Path,
) -> tuple[str, subprocess.Popen]:
    status = restore_status(state_dir, operation, config_dir)
    if status not in ("armed", "running", "completed"):
        raise SnapshotError("crashed VM watchdog has no recoverable armed transaction")
    owner = ""
    has_owner = _bus_call("NameHasOwner", "org.kde.plasmashell")
    if has_owner not in ("true", "false"):
        raise SnapshotError("invalid Plasma D-Bus ownership response")
    if status == "completed" and has_owner == "true":
        raise SnapshotError("VM recovery completed but a shell is already running; inspect manually")
    if has_owner == "true":
        with PinnedPlasmaShell.open_current(config_dir) as shell:
            owner = shell.owner
            shell.stop()
    if _bus_call("NameHasOwner", "org.kde.plasmashell") != "false":
        raise SnapshotError("Plasma restarted before VM recovery")
    try:
        backup = resume_restore(
            state_dir, operation, config_dir, retain_claim=True,
        )
    except (SnapshotError, OSError) as exc:
        raise SnapshotError(f"VM recovery failed; Plasma remains stopped: {exc}") from exc
    try:
        shell = _restart_shell(owner)
    except (SnapshotError, PlasmaProcessError, OSError) as exc:
        raise SnapshotError(f"VM recovery completed, but Plasma restart failed: {exc}") from exc
    try:
        release_completed_restore(state_dir, operation, config_dir)
    except SnapshotError as exc:
        raise SnapshotError(f"VM Plasma restarted, but the restore claim was not released: {exc}") from exc
    return backup, shell


def _monitor_worker(state_dir: Path, operation: str, config_dir: Path, pidfd: int, ready_fd: int) -> int:
    os.write(ready_fd, b"READY\n")
    os.close(ready_fd)
    select.select([pidfd], [], [])
    os.close(pidfd)
    status = restore_status(state_dir, operation, config_dir)
    if status == "confirmed":
        print("VM watchdog confirmed the transaction.", flush=True)
        return 0
    if status == "completed" and not restore_has_claim(state_dir, operation, config_dir):
        print("VM watchdog completed recovery.", flush=True)
        return 0
    backup, _ = _recover_failed_transaction(state_dir, operation, config_dir)
    print(f"VM watchdog monitor recovered Plasma. Backup snapshot: {backup}", flush=True)
    return 2


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--state-dir", required=True, type=Path)
    parser.add_argument("--operation", required=True)
    parser.add_argument("--config-dir", required=True, type=Path)
    parser.add_argument("--timeout", type=float)
    parser.add_argument("--control-fd", type=int)
    parser.add_argument("--monitor-pidfd", type=int)
    parser.add_argument("--ready-fd", required=True, type=int)
    args = parser.parse_args(argv)
    try:
        _require_vm()
        if args.monitor_pidfd is not None:
            if args.control_fd is not None or args.timeout is not None:
                raise SnapshotError("invalid VM watchdog monitor arguments")
            return _monitor_worker(
                args.state_dir, args.operation, args.config_dir, args.monitor_pidfd, args.ready_fd,
            )
        if args.timeout is None or args.control_fd is None:
            raise SnapshotError("missing VM watchdog arguments")
        _validate_timeout(args.timeout)
        with PinnedPlasmaShell.open_current(args.config_dir) as shell:
            arm_restore(args.state_dir, args.operation, args.config_dir)
            if _wait_for_confirmation(args.control_fd, args.ready_fd, args.timeout):
                confirm_armed_restore(args.state_dir, args.operation, args.config_dir)
                print("Confirmed; Plasma was not changed.", flush=True)
                return 0
            shell.stop()
            backup = resume_restore(args.state_dir, args.operation, args.config_dir, retain_claim=True)
            _restart_shell(shell.owner)
            try:
                release_completed_restore(args.state_dir, args.operation, args.config_dir)
            except SnapshotError as exc:
                raise SnapshotError(
                    f"VM Plasma restarted, but the restore claim was not released: {exc}"
                ) from exc
            print(f"VM Plasma restarted after recovery. Backup snapshot: {backup}", flush=True)
            return 2
    except (OSError, SnapshotError, PlasmaProcessError, ValueError) as exc:
        print(f"VM desktop watchdog error: {exc}", file=sys.stderr, flush=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
