"""Private, read-only capture and integrity checking of Plasma configuration."""

from __future__ import annotations

import ctypes
import hashlib
import json
import os
import re
import stat
import tempfile
import uuid
from pathlib import Path
from typing import Any


class SnapshotError(ValueError):
    """Raised when a snapshot cannot be created or verified."""


_FILES = ("plasma-org.kde.plasma.desktop-appletsrc", "plasmarc", "plasmashellrc")
_SNAPSHOT_ID = re.compile(r"[0-9a-f]{32}\Z")


def _private_directory(path: Path, *, create: bool = False) -> None:
    if create:
        path.mkdir(parents=True, mode=0o700, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise SnapshotError(f"snapshot directory must be private and owned by the current user: {path}")


def _sync_directory(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _open_regular(path: Path) -> tuple[int, os.stat_result]:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode):
        os.close(fd)
        raise SnapshotError(f"not a regular file: {path}")
    return fd, info


def _identity(info: os.stat_result) -> tuple[int, int, int, int, int]:
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _capture_file(
    source: Path, destination: Path, *, required: bool
) -> tuple[dict[str, Any], tuple[int, int, int, int, int] | None]:
    try:
        fd, before = _open_regular(source)
    except FileNotFoundError:
        if required:
            raise SnapshotError(f"required configuration file not found: {source}")
        return {"present": False}, None
    digest = hashlib.sha256()
    size = 0
    with os.fdopen(fd, "rb") as src, destination.open("xb") as dst:
        os.chmod(destination, 0o600)
        while chunk := src.read(1024 * 1024):
            dst.write(chunk)
            digest.update(chunk)
            size += len(chunk)
        dst.flush()
        os.fsync(dst.fileno())
        after = os.fstat(src.fileno())
        current = source.stat(follow_symlinks=False)
    if _identity(before) != _identity(after) or _identity(after) != _identity(current):
        raise SnapshotError(f"configuration changed during capture: {source}")
    return {"present": True, "size": size, "sha256": digest.hexdigest()}, _identity(after)


def create_snapshot(config_dir: Path, state_dir: Path) -> str:
    try:
        _private_directory(state_dir, create=True)
        with tempfile.TemporaryDirectory(prefix=".pending-", dir=state_dir) as temporary:
            stage = Path(temporary)
            files = {}
            identities = {}
            for index, name in enumerate(_FILES):
                files[name], identities[name] = _capture_file(
                    config_dir / name, stage / name, required=index == 0
                )
            for name in _FILES:
                try:
                    current = _identity((config_dir / name).stat(follow_symlinks=False))
                except FileNotFoundError:
                    current = None
                if current != identities[name]:
                    raise SnapshotError(f"configuration changed during capture: {config_dir / name}")
            metadata = {"version": 2, "files": files}
            metadata_path = stage / "snapshot.json"
            with metadata_path.open("x", encoding="utf-8") as stream:
                os.chmod(metadata_path, 0o600)
                json.dump(metadata, stream, sort_keys=True)
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
            _sync_directory(stage)
            snapshot_id = uuid.uuid4().hex
            try:
                _publish_without_replacing(stage, state_dir / snapshot_id)
            except FileExistsError as exc:
                raise SnapshotError("snapshot ID already exists") from exc
            _sync_directory(state_dir)
        return snapshot_id
    except OSError as exc:
        raise SnapshotError(f"cannot create snapshot: {exc}") from exc


def verify_snapshot(state_dir: Path, snapshot_id: str) -> dict[str, Any]:
    if not _SNAPSHOT_ID.fullmatch(snapshot_id):
        raise SnapshotError("invalid snapshot ID")
    try:
        _private_directory(state_dir)
        directory = state_dir / snapshot_id
        info = directory.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise SnapshotError("snapshot directory is not private")
        fd, metadata_info = _open_regular(directory / "snapshot.json")
        with os.fdopen(fd, "rb") as stream:
            if metadata_info.st_size > 65536:
                raise SnapshotError("snapshot metadata is too large")
            data = stream.read(65537)
            metadata_after = os.fstat(stream.fileno())
        if (len(data) > 65536 or _identity(metadata_info) != _identity(metadata_after)
                or _identity(metadata_after) != _identity((directory / "snapshot.json").stat(follow_symlinks=False))):
            raise SnapshotError("snapshot metadata changed during verification")
        metadata = json.loads(data)
        if not isinstance(metadata, dict) or type(metadata.get("version")) is not int or metadata["version"] not in (1, 2):
            raise SnapshotError("unsupported snapshot metadata")
        files = metadata.get("files")
        names = _FILES[:2] if metadata["version"] == 1 else _FILES
        if not isinstance(files, dict) or set(files) != set(names):
            raise SnapshotError("invalid snapshot file inventory")
        for index, name in enumerate(names):
            entry = files[name]
            if not isinstance(entry, dict) or type(entry.get("present")) is not bool:
                raise SnapshotError(f"invalid metadata for {name}")
            if not entry["present"]:
                if index == 0 or os.path.lexists(directory / name):
                    raise SnapshotError(f"invalid missing-file record for {name}")
                continue
            if type(entry.get("size")) is not int or entry["size"] < 0:
                raise SnapshotError(f"invalid size for {name}")
            expected = entry.get("sha256")
            if not isinstance(expected, str) or not re.fullmatch(r"[0-9a-f]{64}", expected):
                raise SnapshotError(f"invalid digest for {name}")
            fd, before = _open_regular(directory / name)
            digest = hashlib.sha256()
            size = 0
            with os.fdopen(fd, "rb") as stream:
                while chunk := stream.read(1024 * 1024):
                    digest.update(chunk)
                    size += len(chunk)
                after = os.fstat(stream.fileno())
            current = (directory / name).stat(follow_symlinks=False)
            if (_identity(before) != _identity(after) or _identity(after) != _identity(current)
                    or size != entry["size"] or digest.hexdigest() != expected):
                raise SnapshotError(f"snapshot integrity check failed for {name}")
        return metadata
    except (OSError, UnicodeError, json.JSONDecodeError, RecursionError) as exc:
        raise SnapshotError(f"cannot verify snapshot: {exc}") from exc


def compare_snapshot(state_dir: Path, snapshot_id: str, config_dir: Path) -> dict[str, str]:
    metadata = verify_snapshot(state_dir, snapshot_id)
    result: dict[str, str] = {}
    try:
        for name in _FILES:
            if name not in metadata["files"]:
                result[name] = "not_captured"
                continue
            entry = metadata["files"][name]
            try:
                fd, before = _open_regular(config_dir / name)
            except FileNotFoundError:
                result[name] = "missing" if entry["present"] else "unchanged"
                continue
            digest = hashlib.sha256()
            size = 0
            with os.fdopen(fd, "rb") as stream:
                while chunk := stream.read(1024 * 1024):
                    digest.update(chunk)
                    size += len(chunk)
                after = os.fstat(stream.fileno())
            current = (config_dir / name).stat(follow_symlinks=False)
            if _identity(before) != _identity(after) or _identity(after) != _identity(current):
                raise SnapshotError(f"configuration changed during comparison: {name}")
            if not entry["present"]:
                result[name] = "added"
            elif size == entry["size"] and digest.hexdigest() == entry["sha256"]:
                result[name] = "unchanged"
            else:
                result[name] = "modified"
        return result
    except OSError as exc:
        raise SnapshotError(f"cannot compare snapshot: {exc}") from exc


def _publish_without_replacing(source: Path, destination: Path) -> None:
    libc = ctypes.CDLL(None, use_errno=True)
    try:
        rename = libc.renameat2
    except AttributeError as exc:
        raise SnapshotError("atomic no-replace rename is unavailable") from exc
    rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int,
                       ctypes.c_char_p, ctypes.c_uint]
    rename.restype = ctypes.c_int
    if rename(-100, os.fsencode(source), -100, os.fsencode(destination), 1) != 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), str(destination))


def extract_snapshot(state_dir: Path, snapshot_id: str, destination: Path) -> list[str]:
    metadata = verify_snapshot(state_dir, snapshot_id)
    snapshot = state_dir / snapshot_id
    destination = destination.absolute()
    copied: list[str] = []
    try:
        with tempfile.TemporaryDirectory(prefix=".p2s2-recovery-", dir=destination.parent) as temp:
            stage = Path(temp)
            for name, entry in metadata["files"].items():
                if not entry["present"]:
                    continue
                fd, before = _open_regular(snapshot / name)
                digest = hashlib.sha256()
                size = 0
                with os.fdopen(fd, "rb") as src, (stage / name).open("xb") as dst:
                    os.chmod(stage / name, 0o600)
                    while chunk := src.read(1024 * 1024):
                        dst.write(chunk)
                        digest.update(chunk)
                        size += len(chunk)
                    dst.flush()
                    os.fsync(dst.fileno())
                    after = os.fstat(src.fileno())
                current = (snapshot / name).stat(follow_symlinks=False)
                if (_identity(before) != _identity(after) or _identity(after) != _identity(current)
                        or size != entry["size"] or digest.hexdigest() != entry["sha256"]):
                    raise SnapshotError(f"snapshot changed during extraction: {name}")
                copied.append(name)
            metadata_path = stage / "snapshot.json"
            with metadata_path.open("x", encoding="utf-8") as stream:
                os.chmod(metadata_path, 0o600)
                json.dump(metadata, stream, sort_keys=True)
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
            _sync_directory(stage)
            _publish_without_replacing(stage, destination)
            _sync_directory(destination.parent)
        return copied
    except OSError as exc:
        raise SnapshotError(f"cannot extract snapshot: {exc}") from exc
