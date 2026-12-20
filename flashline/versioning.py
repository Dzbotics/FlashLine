"""Semantic version parsing and comparison (plan 4.3).

Accepts "1.2.3", "v1.2.3", "1.2.3-rc.1", "1.2.3+build5" and short forms like "1.2".
Pre-release versions sort before the release (1.2.3-rc.1 < 1.2.3), as in semver.
"""
from __future__ import annotations

import re
from functools import total_ordering
from pathlib import Path

_SEMVER_RE = re.compile(
    r"^v?(?P<major>\d+)(?:\.(?P<minor>\d+))?(?:\.(?P<patch>\d+))?"
    r"(?:-(?P<pre>[0-9A-Za-z.-]+))?(?:\+(?P<build>[0-9A-Za-z.-]+))?$"
)


@total_ordering
class Version:
    def __init__(self, text: str):
        if text is None:
            raise ValueError("version is empty")
        m = _SEMVER_RE.match(str(text).strip())
        if not m:
            raise ValueError(f"Not a semantic version: {text!r}")
        self.text = str(text).strip()
        self.major = int(m.group("major"))
        self.minor = int(m.group("minor") or 0)
        self.patch = int(m.group("patch") or 0)
        self.pre = m.group("pre")

    def _pre_key(self):
        # No pre-release sorts AFTER any pre-release.
        if self.pre is None:
            return (1,)
        parts = []
        for p in self.pre.split("."):
            parts.append((0, int(p), "") if p.isdigit() else (1, 0, p))
        return (0, tuple(parts))

    def key(self):
        return (self.major, self.minor, self.patch, self._pre_key())

    def __eq__(self, other):
        return isinstance(other, Version) and self.key() == other.key()

    def __lt__(self, other):
        if not isinstance(other, Version):
            return NotImplemented
        return self.key() < other.key()

    def __hash__(self):
        return hash(self.key())

    def __str__(self):
        s = f"{self.major}.{self.minor}.{self.patch}"
        return s + (f"-{self.pre}" if self.pre else "")

    __repr__ = __str__


def parse_version(text: str) -> Version:
    return Version(text)


def compare_versions(a: str, b: str) -> int:
    """Return -1 if a < b, 0 if equal, 1 if a > b."""
    va, vb = Version(a), Version(b)
    return (va > vb) - (va < vb)


def is_valid_version(text: str) -> bool:
    try:
        Version(text)
        return True
    except ValueError:
        return False


def read_version_file(path: str | Path) -> str:
    """Read the firmware's version file (e.g. firmware_demo/version.txt).

    ESP-IDF also reads version.txt at the project root to set PROJECT_VER,
    so the station and the firmware always agree on the version.
    """
    text = Path(path).read_text(encoding="utf-8").strip()
    Version(text)  # validate
    return text
