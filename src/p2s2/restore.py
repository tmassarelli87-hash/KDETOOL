"""Internal, resumable file recovery; callers must keep Plasma stopped."""

from __future__ import annotations

import fcntl
import json
import os
import stat
import tempfile
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from .snapshot import (
    SnapshotError, _private_directory, _publish_without_replacing, _sync_directory,
    compare_snapshot, create_snapshot, extract_snapshot, verify_snapshot,
)


@contextmanager
def _lock(state_dir: Path) -> Iterator[Path]:
    try:
        _private_directory(state_dir, create=True)
        directory = state_dir / "restore-transactions"
        _private_directory(directory, create=True)
        _sync_directory(state_dir)
        fd = os.open(directory / "lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise SnapshotError("restore lock is not a regular file")
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise SnapshotError("another restore operation is in progress") from exc
            yield directory
        finally:
            os.close(fd)
    except OSError as exc:
        raise SnapshotError(f"restore transaction failed: {exc}") from exc


def _config_directory(config_dir: Path) -> Path:
    try:
        info = config_dir.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
            raise SnapshotError("configuration directory must be owned and not a symlink")
        return config_dir.resolve(strict=True)
    except OSError as exc:
        raise SnapshotError(f"cannot access configuration directory: {exc}") from exc


@contextmanager
def _config_lock(config_dir: Path) -> Iterator[None]:
    try:
        fd = os.open(config_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError as exc:
        raise SnapshotError(f"cannot lock configuration directory: {exc}") from exc
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise SnapshotError("another configuration transaction is in progress") from exc
        yield
    finally:
        os.close(fd)


_CLAIM_FILE = ".p2s2-restore-claim"


def _read_claim(config_dir: Path) -> dict | None:
    try:
        fd = os.open(config_dir / _CLAIM_FILE, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    try:
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                    or info.st_mode & 0o077):
                raise SnapshotError("restore claim is not a private regular file")
            data = stream.read(65537)
        if len(data) > 65536:
            raise SnapshotError("restore claim is too large")
        claim = json.loads(data)
    except (OSError, UnicodeError, json.JSONDecodeError, RecursionError) as exc:
        raise SnapshotError(f"cannot read restore claim: {exc}") from exc
    if (not isinstance(claim, dict) or type(claim.get("version")) is not int or claim["version"] != 2
            or not isinstance(claim.get("state_dir"), str)
            or not isinstance(claim.get("operation"), str)
            or claim.get("phase") not in ("preparing", "active")):
        raise SnapshotError("invalid restore claim")
    _validate_operation(claim["operation"])
    return claim


def _require_claim(config_dir: Path, state_dir: Path, operation: str | None) -> None:
    claim = _read_claim(config_dir)
    if operation is None:
        if claim is not None:
            raise SnapshotError(
                "another restore transaction owns this configuration and must be completed or cancelled"
            )
    elif claim != {
        "version": 2, "state_dir": str(state_dir.resolve(strict=True)),
        "operation": operation, "phase": "active",
    }:
        raise SnapshotError("restore transaction does not own this configuration")


def _release_claim(config_dir: Path, state_dir: Path, operation: str) -> None:
    _require_claim(config_dir, state_dir, operation)
    try:
        (config_dir / _CLAIM_FILE).unlink()
        _sync_directory(config_dir)
    except OSError as exc:
        raise SnapshotError(f"restore finished, but claim release could not be confirmed: {exc}") from exc


def _release_finished_claim(config_dir: Path, state_dir: Path, operation: str) -> None:
    claim = _read_claim(config_dir)
    if claim == {
        "version": 2, "state_dir": str(state_dir.resolve(strict=True)),
        "operation": operation, "phase": "active",
    }:
        _release_claim(config_dir, state_dir, operation)


@contextmanager
def _transaction_lock(
    state_dir: Path, config_dir: Path, operation: str | None, *, check_claim: bool = True,
) -> Iterator[Path]:
    with _lock(state_dir) as directory:
        with _config_lock(config_dir):
            _check_separate_directories(state_dir, config_dir)
            if check_claim:
                _require_claim(config_dir, state_dir, operation)
            yield directory


def _write_record(path: Path, record: dict, *, replace: bool) -> None:
    fd, filename = tempfile.mkstemp(dir=path.parent, prefix=".record-")
    temp = Path(filename)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            os.fchmod(stream.fileno(), 0o600)
            json.dump(record, stream, sort_keys=True)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        if replace:
            os.replace(temp, path)
        else:
            _publish_without_replacing(temp, path)
        _sync_directory(path.parent)
    finally:
        temp.unlink(missing_ok=True)


def _read_record(path: Path) -> dict:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise SnapshotError("restore transaction record is not a regular file")
            data = stream.read(65537)
        if len(data) > 65536:
            raise SnapshotError("restore transaction record is too large")
        record = json.loads(data)
    except (OSError, UnicodeError, json.JSONDecodeError, RecursionError) as exc:
        raise SnapshotError(f"cannot read restore transaction: {exc}") from exc
    if (not isinstance(record, dict) or type(record.get("version")) is not int
            or record["version"] != 1
            or record.get("status") not in (
                "prepared", "armed", "running", "completed", "cancelled", "confirmed"
            )
            or not isinstance(record.get("config_dir"), str)
            or not isinstance(record.get("snapshot"), str)
            or not isinstance(record.get("backup"), str)):
        raise SnapshotError("invalid restore transaction record")
    return record


def _validate_operation(operation: str) -> None:
    if (not isinstance(operation, str) or len(operation) != 32
            or any(char not in "0123456789abcdef" for char in operation)):
        raise SnapshotError("invalid restore transaction ID")


def _check_separate_directories(state_dir: Path, config_dir: Path) -> None:
    state_path = state_dir.resolve(strict=True)
    if config_dir.is_relative_to(state_path) or state_path.is_relative_to(config_dir):
        raise SnapshotError("configuration and snapshot directories must be separate")


def prepare_restore(state_dir: Path, snapshot_id: str, config_dir: Path) -> str:
    """Prepare recovery only while the caller has exclusive, stopped Plasma access."""
    config_dir = _config_directory(config_dir)
    with _transaction_lock(state_dir, config_dir, None) as directory:
        for path in directory.glob("*.json"):
            if _read_record(path)["status"] in ("prepared", "armed", "running"):
                raise SnapshotError("another restore transaction must be completed or cancelled")
        if verify_snapshot(state_dir, snapshot_id)["version"] != 2:
            raise SnapshotError("restore requires a complete version 2 snapshot")
        backup_id = create_snapshot(config_dir, state_dir)
        if any(value != "unchanged" for value in
               compare_snapshot(state_dir, backup_id, config_dir).values()):
            raise SnapshotError("configuration changed while preparing restore")
        operation = uuid.uuid4().hex
        record = {
            "version": 1, "snapshot": snapshot_id, "backup": backup_id,
            "config_dir": str(config_dir), "status": "prepared",
        }
        claim = {
            "version": 2, "state_dir": str(state_dir.resolve(strict=True)),
            "operation": operation, "phase": "preparing",
        }
        try:
            _write_record(config_dir / _CLAIM_FILE, claim, replace=False)
            _write_record(directory / f"{operation}.json", record, replace=False)
            claim["phase"] = "active"
            _write_record(config_dir / _CLAIM_FILE, claim, replace=True)
        except (OSError, SnapshotError) as exc:
            raise SnapshotError(
                f"cannot prepare restore transaction {operation}; its claim may require inspection: {exc}"
            ) from exc
        return operation


def cancel_incomplete_preparation(state_dir: Path, operation: str, config_dir: Path) -> None:
    """Release a claim that never became active after an interrupted preparation."""
    _validate_operation(operation)
    config_dir = _config_directory(config_dir)
    with _transaction_lock(state_dir, config_dir, operation, check_claim=False) as directory:
        expected = {
            "version": 2, "state_dir": str(state_dir.resolve(strict=True)),
            "operation": operation, "phase": "preparing",
        }
        if _read_claim(config_dir) != expected:
            raise SnapshotError("restore preparation is not incomplete or claim does not match")
        path = directory / f"{operation}.json"
        if os.path.lexists(path):
            record = _read_record(path)
            if record["config_dir"] != str(config_dir) or record["status"] not in ("prepared", "cancelled"):
                raise SnapshotError("incomplete preparation has an unexpected transaction record")
            if record["status"] == "prepared":
                record["status"] = "cancelled"
                _write_record(path, record, replace=True)
        try:
            (config_dir / _CLAIM_FILE).unlink()
            _sync_directory(config_dir)
        except OSError as exc:
            raise SnapshotError(f"preparation was cancelled, but claim release failed: {exc}") from exc


def resume_restore(
    state_dir: Path, operation: str, config_dir: Path, *, retain_claim: bool = False,
) -> str:
    """Resume a prepared recovery; this does not stop or restart Plasma."""
    if type(retain_claim) is not bool:
        raise SnapshotError("retain_claim must be a boolean")
    _validate_operation(operation)
    config_dir = _config_directory(config_dir)
    with _transaction_lock(state_dir, config_dir, operation, check_claim=False) as directory:
        record_path = directory / f"{operation}.json"
        record = _read_record(record_path)
        if record["config_dir"] != str(config_dir):
            raise SnapshotError("invalid restore transaction record")
        if record["status"] in ("cancelled", "confirmed"):
            raise SnapshotError(f"restore transaction was {record['status']}")
        metadata = verify_snapshot(state_dir, record["snapshot"])
        verify_snapshot(state_dir, record["backup"])
        if metadata["version"] != 2:
            raise SnapshotError("restore requires a complete version 2 snapshot")
        if record["status"] == "completed":
            if retain_claim:
                _require_claim(config_dir, state_dir, operation)
            else:
                _release_finished_claim(config_dir, state_dir, operation)
            return record["backup"]
        _require_claim(config_dir, state_dir, operation)
        if record["status"] == "prepared":
            if any(value != "unchanged" for value in
                   compare_snapshot(state_dir, record["backup"], config_dir).values()):
                raise SnapshotError("configuration changed after restore was prepared")
        if record["status"] in ("prepared", "armed"):
            record["status"] = "running"
            _write_record(record_path, record, replace=True)
        with tempfile.TemporaryDirectory(prefix=".restore-", dir=directory) as temp:
            recovery = Path(temp) / "snapshot"
            extract_snapshot(state_dir, record["snapshot"], recovery)
            for name, entry in metadata["files"].items():
                target = config_dir / name
                try:
                    info = target.lstat()
                except FileNotFoundError:
                    info = None
                if info is not None and not stat.S_ISREG(info.st_mode):
                    raise SnapshotError(f"refusing to replace non-regular configuration: {name}")
                if not entry["present"]:
                    if info is not None:
                        target.unlink()
                else:
                    fd, filename = tempfile.mkstemp(dir=config_dir, prefix=".p2s2-restore-")
                    staged = Path(filename)
                    try:
                        with os.fdopen(fd, "wb") as dst:
                            with (recovery / name).open("rb") as src:
                                while chunk := src.read(1024 * 1024):
                                    dst.write(chunk)
                            dst.flush()
                            os.fsync(dst.fileno())
                        os.replace(staged, target)
                    finally:
                        staged.unlink(missing_ok=True)
                _sync_directory(config_dir)
        if any(value != "unchanged" for value in
               compare_snapshot(state_dir, record["snapshot"], config_dir).values()):
            raise SnapshotError("restored configuration does not match snapshot")
        record["status"] = "completed"
        _write_record(record_path, record, replace=True)
        if not retain_claim:
            _release_claim(config_dir, state_dir, operation)
        return record["backup"]


def release_completed_restore(state_dir: Path, operation: str, config_dir: Path) -> None:
    """Release a completed restore's retained claim after its caller is finished."""
    _validate_operation(operation)
    config_dir = _config_directory(config_dir)
    with _transaction_lock(state_dir, config_dir, operation) as directory:
        record = _read_record(directory / f"{operation}.json")
        if record["config_dir"] != str(config_dir) or record["status"] != "completed":
            raise SnapshotError("only a completed restore claim can be released")
        _release_claim(config_dir, state_dir, operation)


def cancel_prepared_restore(state_dir: Path, operation: str) -> None:
    """Cancel only an operation that has not begun modifying files."""
    _validate_operation(operation)
    with _lock(state_dir) as directory:
        path = directory / f"{operation}.json"
        record = _read_record(path)
        config_dir = _config_directory(Path(record["config_dir"]))
        with _config_lock(config_dir):
            _check_separate_directories(state_dir, config_dir)
            if record["status"] == "cancelled":
                _release_finished_claim(config_dir, state_dir, operation)
                return
            if record["status"] != "prepared":
                raise SnapshotError("only a prepared restore can be cancelled")
            _require_claim(config_dir, state_dir, operation)
            record["status"] = "cancelled"
            _write_record(path, record, replace=True)
            _release_claim(config_dir, state_dir, operation)


def restore_status(state_dir: Path, operation: str, config_dir: Path) -> str:
    """Read the status of a transaction bound to this configuration directory."""
    _validate_operation(operation)
    config_dir = _config_directory(config_dir)
    with _lock(state_dir) as directory:
        _check_separate_directories(state_dir, config_dir)
        record = _read_record(directory / f"{operation}.json")
        if record["config_dir"] != str(config_dir):
            raise SnapshotError("invalid restore transaction record")
        return record["status"]


def restore_has_claim(state_dir: Path, operation: str, config_dir: Path) -> bool:
    """Check whether this transaction still holds its configuration claim."""
    _validate_operation(operation)
    config_dir = _config_directory(config_dir)
    with _transaction_lock(state_dir, config_dir, operation, check_claim=False) as directory:
        record = _read_record(directory / f"{operation}.json")
        if record["config_dir"] != str(config_dir):
            raise SnapshotError("invalid restore transaction record")
        claim = _read_claim(config_dir)
        if claim is None:
            return False
        _require_claim(config_dir, state_dir, operation)
        return True


def arm_restore(state_dir: Path, operation: str, config_dir: Path) -> None:
    """Arm before mutation, while the caller has exclusive access to stopped Plasma."""
    _validate_operation(operation)
    config_dir = _config_directory(config_dir)
    with _transaction_lock(state_dir, config_dir, operation) as directory:
        path = directory / f"{operation}.json"
        record = _read_record(path)
        if record["status"] != "prepared" or record["config_dir"] != str(config_dir):
            raise SnapshotError("restore transaction cannot be armed")
        if verify_snapshot(state_dir, record["snapshot"])["version"] != 2:
            raise SnapshotError("restore requires a complete version 2 snapshot")
        if any(value != "unchanged" for value in
               compare_snapshot(state_dir, record["backup"], config_dir).values()):
            raise SnapshotError("configuration changed after restore was prepared")
        record["status"] = "armed"
        _write_record(path, record, replace=True)


def confirm_armed_restore(state_dir: Path, operation: str, config_dir: Path) -> None:
    """Mark an armed transaction confirmed without replacing configuration files."""
    _validate_operation(operation)
    config_dir = _config_directory(config_dir)
    with _transaction_lock(state_dir, config_dir, operation, check_claim=False) as directory:
        path = directory / f"{operation}.json"
        record = _read_record(path)
        if record["config_dir"] != str(config_dir):
            raise SnapshotError("restore transaction cannot be confirmed")
        if record["status"] == "confirmed":
            _release_finished_claim(config_dir, state_dir, operation)
            return
        if record["status"] != "armed" or record["config_dir"] != str(config_dir):
            raise SnapshotError("restore transaction cannot be confirmed")
        _require_claim(config_dir, state_dir, operation)
        record["status"] = "confirmed"
        _write_record(path, record, replace=True)
        _release_claim(config_dir, state_dir, operation)
