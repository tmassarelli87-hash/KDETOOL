"""Read-only inspection of a locally supplied Plasma widget archive."""

from __future__ import annotations

import hashlib
import json
import os
import stat
import zipfile
import zlib
from pathlib import Path, PurePosixPath
from typing import Any

from .inspect import InspectionError, _invalid_constant, _unique_object, valid_plugin_id


_MAX_ARCHIVE_SIZE = 256 * 1024 * 1024
_MAX_METADATA_SIZE = 1024 * 1024
_MAX_UNPACKED = 256 * 1024 * 1024
_MAX_ENTRIES = 4096


def _validate_archive(archive: zipfile.ZipFile) -> None:
    entries = archive.infolist()
    if len(entries) > _MAX_ENTRIES:
        raise InspectionError("widget package contains too many entries")
    names: dict[str, bool] = {}
    total = 0
    for entry in entries:
        name = entry.filename.rstrip("/")
        parts = PurePosixPath(name).parts
        if (not name or name != "/".join(parts)
                or entry.filename != name + ("/" if entry.is_dir() else "") or "\\" in name
                or any(part in (".", "..", "/") for part in parts)):
            raise InspectionError("widget package contains an unsafe path")
        if name in names:
            raise InspectionError("widget package contains duplicate paths")
        mode = entry.external_attr >> 16
        file_type = stat.S_IFMT(mode)
        if (file_type not in (0, stat.S_IFREG, stat.S_IFDIR)
                or (file_type == stat.S_IFDIR and not entry.is_dir())
                or (file_type == stat.S_IFREG and entry.is_dir())):
            raise InspectionError("widget package contains a non-regular entry")
        names[name] = entry.is_dir()
        total += entry.file_size
        if total > _MAX_UNPACKED:
            raise InspectionError("widget package expands beyond the size limit")
    for name in names:
        for parent in PurePosixPath(name).parents:
            if str(parent) in names and not names[str(parent)]:
                raise InspectionError("widget package contains conflicting paths")


def audit_widget_packages(manifest: dict[str, Any], packages: dict[str, Path]) -> dict[str, Any]:
    plugin_ids = {widget["plugin_id"] for widget in manifest["widgets"]}
    unknown = set(packages) - plugin_ids
    if unknown:
        raise InspectionError(
            "widget package does not match an archive widget: " + ", ".join(sorted(unknown))
        )
    return {
        plugin_id: inspect_widget_package(path, plugin_id)
        for plugin_id, path in packages.items()
    }


def _identity(info: os.stat_result) -> tuple[int, int, int, int, int]:
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def inspect_widget_package(path: Path, expected_id: str) -> dict[str, Any]:
    if not valid_plugin_id(expected_id):
        raise InspectionError("invalid expected widget plugin ID")
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            before = os.fstat(stream.fileno())
            if not stat.S_ISREG(before.st_mode):
                raise InspectionError("widget package must be a regular file")
            if before.st_size > _MAX_ARCHIVE_SIZE:
                raise InspectionError("widget package exceeds the size limit")
            digest = hashlib.sha256()
            while chunk := stream.read(1024 * 1024):
                digest.update(chunk)
            stream.seek(0)
            with zipfile.ZipFile(stream) as archive:
                _validate_archive(archive)
                entries = []
                for entry in archive.infolist():
                    parts = PurePosixPath(entry.filename).parts
                    if (len(parts) in (1, 2) and parts[-1] == "metadata.json"
                            and entry.filename == "/".join(parts)
                            and all(part not in (".", "..", "/") for part in parts)):
                        entries.append(entry)
                if len(entries) != 1:
                    raise InspectionError("widget package must contain exactly one root metadata.json")
                if entries[0].file_size > _MAX_METADATA_SIZE:
                    raise InspectionError("widget metadata exceeds the size limit")
                with archive.open(entries[0]) as metadata_stream:
                    data = metadata_stream.read(_MAX_METADATA_SIZE + 1)
                if len(data) > _MAX_METADATA_SIZE:
                    raise InspectionError("widget metadata exceeds the size limit")
            after = os.fstat(stream.fileno())
            current = path.stat(follow_symlinks=False)
            if _identity(before) != _identity(after) or _identity(after) != _identity(current):
                raise InspectionError("widget package changed during inspection")
        metadata = json.loads(data, object_pairs_hook=_unique_object, parse_constant=_invalid_constant)
        if not isinstance(metadata, dict) or metadata.get("KPackageStructure") != "Plasma/Applet":
            raise InspectionError("widget package is not declared as a Plasma applet")
        plugin = metadata.get("KPlugin")
        if not isinstance(plugin, dict) or plugin.get("Id") != expected_id:
            raise InspectionError(f"widget package ID does not match {expected_id}")
        details = {}
        for key in ("Name", "Version", "Description", "Website"):
            value = plugin.get(key)
            if value is not None and not isinstance(value, str):
                raise InspectionError(f"invalid widget package {key}")
            details[key.lower()] = value
        return {
            "plugin_id": expected_id,
            "path": str(path),
            "sha256": digest.hexdigest(),
            "size": before.st_size,
            "metadata": details,
            "warning": "Package metadata and hashes do not establish trust; widget code can execute.",
        }
    except (OSError, UnicodeError, json.JSONDecodeError, zipfile.BadZipFile, RuntimeError,
            NotImplementedError, EOFError, zlib.error, RecursionError) as exc:
        raise InspectionError(f"cannot inspect widget package: {exc}") from exc
