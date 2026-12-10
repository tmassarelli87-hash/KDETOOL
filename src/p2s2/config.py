"""Read the subset of KConfig syntax used by Plasma applet layouts."""

from __future__ import annotations

from dataclasses import dataclass, field
import json
from pathlib import Path
import subprocess


class ConfigFormatError(ValueError):
    """Raised when a config line cannot be interpreted safely."""


@dataclass
class Config:
    groups: dict[tuple[str, ...], dict[str, str]] = field(default_factory=dict)

    @classmethod
    def load(cls, path: Path) -> Config:
        groups: dict[tuple[str, ...], dict[str, str]] = {}
        current: tuple[str, ...] | None = None

        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeError) as exc:
            raise ConfigFormatError(f"cannot read {path}: {exc}") from exc

        for line_number, raw_line in enumerate(lines, start=1):
            line = raw_line.strip()
            if not line or line.startswith(("#", ";")):
                continue
            if line.startswith("[") and line.endswith("]"):
                components = line[1:-1].split("][")
                if not all(components):
                    raise ConfigFormatError(f"{path}:{line_number}: invalid group")
                current = tuple(components)
                groups.setdefault(current, {})
                continue
            if current is None or "=" not in raw_line:
                raise ConfigFormatError(
                    f"{path}:{line_number}: expected a group or key=value"
                )
            key, value = raw_line.split("=", 1)
            key = key.strip()
            if not key:
                raise ConfigFormatError(f"{path}:{line_number}: empty key")
            groups[current][key] = value.strip()

        return cls(groups)

    @classmethod
    def load_kconfig(cls, path: Path, helper: Path) -> Config:
        try:
            result = subprocess.run(
                [str(helper.absolute()), str(path.absolute())],
                capture_output=True, text=True, timeout=30, check=False,
            )
        except (OSError, UnicodeError, subprocess.TimeoutExpired) as exc:
            raise ConfigFormatError(f"cannot run KConfig helper: {exc}") from exc
        if result.returncode:
            raise ConfigFormatError(
                f"KConfig helper failed (exit {result.returncode}): {result.stderr.strip()}"
            )
        try:
            data = json.loads(result.stdout)
        except json.JSONDecodeError as exc:
            raise ConfigFormatError(f"invalid KConfig helper output: {exc}") from exc
        if not isinstance(data, dict) or not isinstance(data.get("groups"), list):
            raise ConfigFormatError("invalid KConfig helper output: missing groups")
        groups: dict[tuple[str, ...], dict[str, str]] = {}
        for item in data["groups"]:
            if not isinstance(item, dict):
                raise ConfigFormatError("invalid KConfig helper group")
            group_path, entries = item.get("path"), item.get("entries")
            if (not isinstance(group_path, list) or not group_path
                    or not all(isinstance(part, str) and part for part in group_path)
                    or not isinstance(entries, dict)
                    or not all(isinstance(k, str) and isinstance(v, str) for k, v in entries.items())):
                raise ConfigFormatError("invalid KConfig helper group or entries")
            key = tuple(group_path)
            if key in groups:
                raise ConfigFormatError("duplicate KConfig helper group")
            groups[key] = entries
        return cls(groups)

    def get(self, group: tuple[str, ...], key: str, default: str = "") -> str:
        return self.groups.get(group, {}).get(key, default)

    def children(self, group: tuple[str, ...]) -> list[tuple[str, ...]]:
        return sorted(
            candidate
            for candidate in self.groups
            if len(candidate) == len(group) + 1 and candidate[: len(group)] == group
        )
