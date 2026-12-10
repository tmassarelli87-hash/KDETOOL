"""Read the subset of KConfig syntax used by Plasma applet layouts."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path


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

    def get(self, group: tuple[str, ...], key: str, default: str = "") -> str:
        return self.groups.get(group, {}).get(key, default)

    def children(self, group: tuple[str, ...]) -> list[tuple[str, ...]]:
        return sorted(
            candidate
            for candidate in self.groups
            if len(candidate) == len(group) + 1 and candidate[: len(group)] == group
        )
