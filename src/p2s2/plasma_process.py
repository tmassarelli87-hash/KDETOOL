"""Internal, identity-pinned shutdown of the current D-Bus Plasma shell."""

from __future__ import annotations

import math
import os
import re
import select
import signal
import subprocess
from pathlib import Path


class PlasmaProcessError(ValueError):
    """Raised when a Plasma process cannot be identified or stopped safely."""


_OWNER = re.compile(r":[0-9]+\.[0-9]+\Z")
_BUS = ["qdbus6", "org.freedesktop.DBus", "/org/freedesktop/DBus"]


def _bus_call(method: str, argument: str) -> str:
    try:
        result = subprocess.run(
            _BUS + [f"org.freedesktop.DBus.{method}", argument],
            capture_output=True, text=True, timeout=10, check=False,
        )
    except (OSError, UnicodeError, subprocess.TimeoutExpired) as exc:
        raise PlasmaProcessError(f"cannot query session bus: {exc}") from exc
    if result.returncode:
        raise PlasmaProcessError(f"session bus query failed: {result.stderr.strip()}")
    return result.stdout.strip()


def _owner() -> str:
    owner = _bus_call("GetNameOwner", "org.kde.plasmashell")
    if not _OWNER.fullmatch(owner):
        raise PlasmaProcessError("invalid Plasma D-Bus owner")
    return owner


def _owner_pid(owner: str) -> int:
    value = _bus_call("GetConnectionUnixProcessID", owner)
    if not value.isascii() or not value.isdecimal():
        raise PlasmaProcessError("invalid Plasma process ID")
    try:
        pid = int(value)
    except ValueError as exc:
        raise PlasmaProcessError("invalid Plasma process ID") from exc
    if pid <= 0:
        raise PlasmaProcessError("invalid Plasma process ID")
    return pid


def _validate_process(pid: int, config_dir: Path) -> None:
    proc = Path("/proc") / str(pid)
    try:
        if proc.stat().st_uid != os.getuid():
            raise PlasmaProcessError("Plasma process belongs to another user")
        if Path(os.readlink(proc / "exe")).name != "plasmashell":
            raise PlasmaProcessError("D-Bus owner is not a plasmashell executable")
        environment = {}
        for item in (proc / "environ").read_bytes().split(b"\0"):
            key, separator, value = item.partition(b"=")
            if separator and key in (b"HOME", b"XDG_CONFIG_HOME"):
                environment[key] = os.fsdecode(value)
        config_home = environment.get(b"XDG_CONFIG_HOME", "")
        if not config_home:
            home = environment.get(b"HOME", "")
            if not home or not Path(home).is_absolute():
                raise PlasmaProcessError("cannot determine Plasma configuration directory")
            config_home = str(Path(home) / ".config")
        if not Path(config_home).is_absolute():
            raise PlasmaProcessError("Plasma configuration directory is not absolute")
        if Path(config_home).resolve(strict=True) != config_dir.resolve(strict=True):
            raise PlasmaProcessError("Plasma uses a different configuration directory")
    except OSError as exc:
        raise PlasmaProcessError(f"cannot verify Plasma process identity: {exc}") from exc


class PinnedPlasmaShell:
    def __init__(self, fd: int, owner: str, pid: int):
        self.fd = fd
        self.owner = owner
        self.pid = pid

    @classmethod
    def open_current(cls, config_dir: Path) -> PinnedPlasmaShell:
        if not hasattr(os, "pidfd_open") or not hasattr(signal, "pidfd_send_signal"):
            raise PlasmaProcessError("race-free process handles are unavailable")
        owner = _owner()
        pid = _owner_pid(owner)
        try:
            fd = os.pidfd_open(pid)
        except OSError as exc:
            raise PlasmaProcessError(f"cannot open Plasma process handle: {exc}") from exc
        try:
            _validate_process(pid, config_dir)
            if _owner() != owner or _owner_pid(owner) != pid or select.select([fd], [], [], 0)[0]:
                raise PlasmaProcessError("Plasma process changed during identification")
            return cls(fd, owner, pid)
        except OSError as exc:
            os.close(fd)
            raise PlasmaProcessError(f"cannot verify Plasma process handle: {exc}") from exc
        except PlasmaProcessError:
            os.close(fd)
            raise

    def stop(self, timeout: float = 30) -> None:
        if (isinstance(timeout, bool) or not isinstance(timeout, (int, float))
                or not math.isfinite(timeout) or timeout <= 0 or timeout > 3600):
            raise PlasmaProcessError("shutdown timeout must be between 0 and 3600 seconds")
        if self.fd < 0:
            raise PlasmaProcessError("Plasma process handle is closed")
        if _owner() != self.owner:
            raise PlasmaProcessError("Plasma D-Bus owner changed before shutdown")
        try:
            signal.pidfd_send_signal(self.fd, signal.SIGTERM)
            if not select.select([self.fd], [], [], timeout)[0]:
                raise PlasmaProcessError("Plasma did not stop in time")
        except OSError as exc:
            raise PlasmaProcessError(f"cannot stop Plasma process: {exc}") from exc
        has_owner = _bus_call("NameHasOwner", "org.kde.plasmashell")
        if has_owner != "false":
            raise PlasmaProcessError("Plasma D-Bus name is still owned or has restarted")

    def close(self) -> None:
        if self.fd >= 0:
            os.close(self.fd)
            self.fd = -1

    def __enter__(self) -> PinnedPlasmaShell:
        return self

    def __exit__(self, exc_type, exc, traceback) -> None:
        self.close()
