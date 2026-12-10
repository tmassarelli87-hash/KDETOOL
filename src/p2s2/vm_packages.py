"""Install explicitly approved applets into a disposable VM-only package root."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import subprocess
import tempfile
import uuid
from dataclasses import dataclass, replace
from pathlib import Path

from .inspect import InspectionError, valid_plugin_id
from .package_audit import inspect_widget_package
from .plasma_process import PlasmaProcessError, _bus_call
from .snapshot import (
    SnapshotError, _private_directory, _publish_without_replacing, _sync_directory,
)
from .vm_desktop_watchdog import _require_vm


_INSTALLATION_MARKER = ".p2s2-installation.json"


@dataclass(frozen=True)
class VMPackageInstallation:
    root: Path
    installation_id: str
    device: int
    inode: int
    approved_digests: tuple[tuple[str, str], ...]


def _vm_data_path() -> Path:
    data_home = os.environ.get("XDG_DATA_HOME", "")
    if not data_home or not Path(data_home).is_absolute():
        raise InspectionError("an isolated XDG_DATA_HOME is required in the VM")
    data_path = Path(data_home)
    _private_directory(data_path)
    return data_path.resolve(strict=True)


def _marker(installation_id: str, approved_digests: tuple[tuple[str, str], ...]) -> dict:
    return {"version": 1, "installation_id": installation_id, "packages": dict(approved_digests)}


def _read_marker(path: Path) -> dict:
    fd = os.open(path / _INSTALLATION_MARKER, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        marker_info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(marker_info.st_mode) or marker_info.st_uid != os.getuid()
                or marker_info.st_mode & 0o077):
            raise InspectionError("VM package installation marker is not private")
        data = stream.read(65537)
    if len(data) > 65536:
        raise InspectionError("VM package installation marker is too large")
    try:
        marker = json.loads(data)
    except (UnicodeError, json.JSONDecodeError, RecursionError) as exc:
        raise InspectionError(f"invalid VM package installation marker: {exc}") from exc
    if (not isinstance(marker, dict) or set(marker) != {"version", "installation_id", "packages"}
            or type(marker["version"]) is not int or marker["version"] != 1
            or not isinstance(marker["installation_id"], str)
            or not re.fullmatch(r"[0-9a-f]{32}", marker["installation_id"])
            or not isinstance(marker["packages"], dict) or not marker["packages"]
            or any(not valid_plugin_id(plugin_id) or not isinstance(digest, str)
                   or not re.fullmatch(r"[0-9a-f]{64}", digest)
                   for plugin_id, digest in marker["packages"].items())):
        raise InspectionError("invalid VM package installation marker")
    return marker


def _verify_installed_root(path: Path, installation: VMPackageInstallation) -> None:
    info = path.lstat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077
            or (info.st_dev, info.st_ino) != (installation.device, installation.inode)):
        raise InspectionError("VM package root has changed; refusing rollback")
    marker = _read_marker(path)
    if marker != _marker(installation.installation_id, installation.approved_digests):
        raise InspectionError("VM package installation marker has changed; refusing rollback")


def _sync_tree(root: Path) -> None:
    def fail(error: OSError) -> None:
        raise error

    for current, directories, files in os.walk(root, topdown=False, followlinks=False, onerror=fail):
        directory = Path(current)
        for name in directories:
            if not stat.S_ISDIR((directory / name).lstat().st_mode):
                raise InspectionError("installed package contains a non-directory group")
        for name in files:
            path = directory / name
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            try:
                if not stat.S_ISREG(os.fstat(fd).st_mode):
                    raise InspectionError("installed package contains a non-regular file")
                os.fsync(fd)
            finally:
                os.close(fd)
        _sync_directory(directory)


def install_vm_packages(
    packages: dict[str, Path], approved_digests: dict[str, str],
) -> VMPackageInstallation:
    """Install only into a new private root outside the VM's Plasma search path."""
    _require_vm()
    if (not isinstance(packages, dict) or not isinstance(approved_digests, dict)
            or not packages or set(packages) != set(approved_digests)):
        raise InspectionError("explicit digest approval is required for every widget package")
    for plugin_id, digest in approved_digests.items():
        if not valid_plugin_id(plugin_id):
            raise InspectionError("invalid widget plugin ID")
        if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise InspectionError("invalid approved package digest")
    installation_id = uuid.uuid4().hex
    approved = tuple(sorted(approved_digests.items()))
    marker_data = json.dumps(_marker(installation_id, approved), sort_keys=True) + "\n"
    if len(marker_data.encode("utf-8")) > 65536:
        raise InspectionError("VM package installation marker is too large")
    try:
        data_path = _vm_data_path()
        with tempfile.TemporaryDirectory(prefix=".p2s2-packages-", dir=data_path) as temp:
            staged = {}
            for index, (plugin_id, source) in enumerate(sorted(packages.items())):
                report = inspect_widget_package(source, plugin_id)
                if report["sha256"] != approved_digests[plugin_id]:
                    raise InspectionError(f"approved digest does not match package {plugin_id}")
                destination = Path(temp) / f"{index}.plasmoid"
                fd = os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                digest = hashlib.sha256()
                copied = 0
                with os.fdopen(fd, "rb") as src, destination.open("xb") as dst:
                    if not stat.S_ISREG(os.fstat(src.fileno()).st_mode):
                        raise InspectionError("widget package must be a regular file")
                    while chunk := src.read(1024 * 1024):
                        copied += len(chunk)
                        if copied > report["size"]:
                            raise InspectionError(f"package changed after approval: {plugin_id}")
                        digest.update(chunk)
                        dst.write(chunk)
                    dst.flush()
                    os.fsync(dst.fileno())
                if digest.hexdigest() != approved_digests[plugin_id]:
                    raise InspectionError(f"package changed after approval: {plugin_id}")
                report = inspect_widget_package(destination, plugin_id)
                if report["sha256"] != approved_digests[plugin_id]:
                    raise InspectionError(f"staged package digest does not match: {plugin_id}")
                staged[plugin_id] = destination
            root = Path(temp) / "packages"
            root.mkdir(mode=0o700)
            destination = data_path / "p2s2-package-sandbox"
            for plugin_id, source in staged.items():
                command = ["kpackagetool6", "-t", "Plasma/Applet", "-p", str(root),
                           "-i", str(source)]
                try:
                    result = subprocess.run(command, capture_output=True, text=True,
                                            timeout=60, check=False)
                except (OSError, UnicodeError, subprocess.TimeoutExpired) as exc:
                    raise InspectionError(f"VM package installation failed; nothing published: {exc}") from exc
                if result.returncode:
                    raise InspectionError(
                        f"VM package installation failed for {plugin_id}; nothing published: "
                        f"{result.stderr.strip()} {result.stdout.strip()}"
                    )
                installed = root / plugin_id
                if installed.is_symlink() or not installed.is_dir():
                    raise InspectionError(
                        f"VM package installation did not create {plugin_id}; nothing published"
                    )
            marker_path = root / _INSTALLATION_MARKER
            with marker_path.open("x", encoding="utf-8") as marker_file:
                os.fchmod(marker_file.fileno(), 0o600)
                marker_file.write(marker_data)
                marker_file.flush()
                os.fsync(marker_file.fileno())
            _sync_tree(root)
            info = root.stat(follow_symlinks=False)
            _publish_without_replacing(root, destination)
            try:
                _sync_directory(data_path)
            except OSError as exc:
                raise InspectionError(
                    f"VM package root was published at {destination}, but durability "
                    f"could not be confirmed: {exc}"
                ) from exc
            return VMPackageInstallation(destination, installation_id, info.st_dev, info.st_ino, approved)
    except (OSError, SnapshotError) as exc:
        raise InspectionError(f"cannot prepare VM package sandbox: {exc}") from exc


def load_vm_package_installation(
    approved_digests: dict[str, str], *, installation_id: str | None = None, active: bool = False,
) -> VMPackageInstallation:
    """Reconstruct a receipt after interruption, requiring the original digest approvals."""
    _require_vm()
    if type(active) is not bool:
        raise InspectionError("invalid VM package receipt location")
    if installation_id is not None and (
        not isinstance(installation_id, str) or not re.fullmatch(r"[0-9a-f]{32}", installation_id)
    ):
        raise InspectionError("invalid VM package installation ID")
    try:
        data_path = _vm_data_path()
        root = (data_path / "plasma" / "plasmoids" if active
                else data_path / "p2s2-package-sandbox")
        if active:
            _private_directory(root.parent)
        path = (data_path / f".p2s2-package-rollback-{installation_id}"
                if installation_id is not None else root)
        info = path.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise InspectionError("VM package root is not private")
        marker = _read_marker(path)
        if (marker["packages"] != approved_digests
                or (installation_id is not None and marker["installation_id"] != installation_id)):
            raise InspectionError("VM package installation does not match the approved receipt")
        return VMPackageInstallation(
            root, marker["installation_id"], info.st_dev, info.st_ino,
            tuple(sorted(marker["packages"].items())),
        )
    except (OSError, SnapshotError) as exc:
        raise InspectionError(f"cannot inspect VM package installation: {exc}") from exc


def activate_vm_packages(installation: VMPackageInstallation) -> VMPackageInstallation:
    """Make a sandbox available to a stopped, isolated VM Plasma session."""
    _require_vm()
    try:
        data_path = _vm_data_path()
        if (not isinstance(installation, VMPackageInstallation)
                or installation.root != data_path / "p2s2-package-sandbox"):
            raise InspectionError("invalid VM package installation receipt")
        if _bus_call("NameHasOwner", "org.kde.plasmashell") != "false":
            raise InspectionError("VM Plasma must be stopped before package activation")
        _verify_installed_root(installation.root, installation)
        parent = data_path / "plasma"
        _private_directory(parent, create=True)
        destination = parent / "plasmoids"
        _publish_without_replacing(installation.root, destination)
        activated = replace(installation, root=destination)
        try:
            _verify_installed_root(destination, activated)
            _sync_directory(parent)
            _sync_directory(data_path)
        except (OSError, InspectionError) as exc:
            raise InspectionError(f"VM packages moved to {destination}, but verification failed: {exc}") from exc
        return activated
    except (OSError, SnapshotError, PlasmaProcessError) as exc:
        raise InspectionError(f"cannot activate VM packages: {exc}") from exc


def rollback_vm_packages(installation: VMPackageInstallation) -> Path:
    """Move an installation to private quarantine, preserving all package files."""
    _require_vm()
    if (not isinstance(installation, VMPackageInstallation)
            or not isinstance(installation.installation_id, str)
            or not re.fullmatch(r"[0-9a-f]{32}", installation.installation_id)):
        raise InspectionError("invalid VM package installation receipt")
    try:
        data_path = _vm_data_path()
        sandbox = data_path / "p2s2-package-sandbox"
        active = data_path / "plasma" / "plasmoids"
        root = installation.root
        if root not in (sandbox, active):
            raise InspectionError("VM package receipt belongs to a different data directory")
        if root == active:
            _private_directory(active.parent)
            if _bus_call("NameHasOwner", "org.kde.plasmashell") != "false":
                raise InspectionError("VM Plasma must be stopped before package rollback")
        quarantine = data_path / f".p2s2-package-rollback-{installation.installation_id}"
        if os.path.lexists(quarantine):
            _verify_installed_root(quarantine, installation)
        else:
            _verify_installed_root(root, installation)
            _publish_without_replacing(root, quarantine)
            try:
                _verify_installed_root(quarantine, installation)
            except (OSError, InspectionError) as exc:
                raise InspectionError(
                    f"VM package root moved to {quarantine}, but its identity could not be verified: {exc}"
                ) from exc
        try:
            if root == active:
                _sync_directory(active.parent)
            _sync_directory(data_path)
        except OSError as exc:
            raise InspectionError(
                f"VM package root was moved to {quarantine}, but durability could not be confirmed: {exc}"
            ) from exc
        return quarantine
    except (OSError, SnapshotError, PlasmaProcessError) as exc:
        raise InspectionError(f"cannot roll back VM package sandbox: {exc}") from exc
