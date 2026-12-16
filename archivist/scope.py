"""Scan scope: subtree, globs, caps, deterministic directory sampling, hash limits."""
from __future__ import annotations

import hashlib
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path

import pathspec

_SIZE_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([kmgt]?)(?:i?b)?\s*$", re.I)
_UNITS = {"": 1, "k": 1024, "m": 1024**2, "g": 1024**3, "t": 1024**4}


def parse_size(text: str) -> int:
    """'100MB', '1G', '500k', '1234' -> bytes (1024-based)."""
    m = _SIZE_RE.match(text)
    if not m:
        raise ValueError(f"invalid size: {text!r}")
    return int(float(m.group(1)) * _UNITS[m.group(2).lower()])


def parse_fraction(text: str) -> float:
    """'5%' or '0.05' -> 0.05."""
    t = text.strip()
    try:
        v = float(t[:-1]) / 100 if t.endswith("%") else float(t)
    except ValueError:
        raise ValueError(f"invalid sample fraction: {text!r}") from None
    if not 0 < v <= 1:
        raise ValueError("sample must be greater than 0 and at most 100%")
    return v


@dataclass
class Scope:
    root: str                      # absolute NAS root
    scan_path: str = ""            # relative to root, '' = whole root
    include: list[str] = field(default_factory=list)
    exclude: list[str] = field(default_factory=list)
    max_files: int | None = None
    max_depth: int | None = None   # levels below scan_path to descend
    max_bytes: int | None = None
    sample: float | None = None
    sample_seed: int = 0
    sample_depth: int = 2          # directories this many levels below scan_path are sampled
    hash: bool = True
    hash_max_size: int | None = None

    def to_dict(self) -> dict:
        return asdict(self)

    def is_unrestricted(self) -> bool:
        """True when a complete run of this scope covers the entire root."""
        return not (
            self.scan_path or self.include or self.exclude or self.max_files is not None
            or self.max_depth is not None or self.max_bytes is not None or self.sample
        )

    def describe(self) -> str:
        parts = [f"path=/{self.scan_path}" if self.scan_path else "path=<root>"]
        if self.include:
            parts.append("include=" + ",".join(self.include))
        if self.exclude:
            parts.append("exclude=" + ",".join(self.exclude))
        for name in ("max_files", "max_depth", "max_bytes"):
            v = getattr(self, name)
            if v is not None:
                parts.append(f"{name}={v}")
        if self.sample:
            parts.append(f"sample={self.sample:.4g} seed={self.sample_seed} depth={self.sample_depth}")
        if not self.hash:
            parts.append("no-hash")
        elif self.hash_max_size is not None:
            parts.append(f"hash-max-size={self.hash_max_size}")
        return "; ".join(parts)


def describe_dict(d: dict) -> str:
    return Scope(**d).describe()


class Filter:
    """Applies the scope's globs and sampling to relative (posix) paths."""

    def __init__(self, scope: Scope) -> None:
        self.scope = scope
        self._exclude = (
            pathspec.GitIgnoreSpec.from_lines(scope.exclude) if scope.exclude else None
        )
        self._include = (
            pathspec.GitIgnoreSpec.from_lines(scope.include) if scope.include else None
        )

    def dir_allowed(self, rel: str) -> bool:
        return not (self._exclude and self._exclude.match_file(rel + "/"))

    def file_allowed(self, rel: str) -> bool:
        if self._exclude and self._exclude.match_file(rel):
            return False
        if self._include and not self._include.match_file(rel):
            return False
        return True

    def sampled_in(self, rel: str) -> bool:
        """Deterministic: same seed + same path -> same answer, regardless of scan_path."""
        assert self.scope.sample
        h = hashlib.sha256(f"{self.scope.sample_seed}\0{rel}".encode()).digest()
        return int.from_bytes(h[:8], "big") / 2**64 < self.scope.sample


def rel_join(parent: str, name: str) -> str:
    return f"{parent}/{name}" if parent else name


def normalize_scan_path(root: Path, path: Path) -> str:
    """Return scan path relative to root (posix), validating containment."""
    root_r, path_r = root.resolve(), path.resolve()
    try:
        rel = path_r.relative_to(root_r)
    except ValueError:
        raise ValueError(f"{path} is not inside root {root}") from None
    return "" if str(rel) == "." else rel.as_posix()
