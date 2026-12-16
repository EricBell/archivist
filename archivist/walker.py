"""Read-only directory walker. Never opens files for writing; never follows symlinks."""
from __future__ import annotations

import mimetypes
import os
from dataclasses import dataclass
from typing import Iterator

from .events import EventBus
from .scope import Filter, Scope, rel_join


@dataclass
class DirRec:
    path: str
    parent: str | None
    name: str
    depth: int          # 0 = root


@dataclass
class FileRec:
    path: str
    dir_path: str
    name: str
    ext: str
    mime: str | None
    size: int
    mtime_ns: int
    ctime_ns: int


def _encodable(name: str) -> bool:
    try:
        name.encode("utf-8")
        return True
    except UnicodeEncodeError:
        return False


class Walker:
    def __init__(self, scope: Scope, bus: EventBus) -> None:
        self.scope = scope
        self.bus = bus
        self.filter = Filter(scope)
        self.files = 0
        self.bytes = 0
        self.truncated = ""

    def _cap_reached(self, size: int) -> bool:
        s = self.scope
        if s.max_files is not None and self.files >= s.max_files:
            self.truncated = f"max_files={s.max_files}"
        elif s.max_bytes is not None and self.bytes + size > s.max_bytes:
            self.truncated = f"max_bytes={s.max_bytes}"
        if self.truncated:
            self.bus.emit("truncated", reason=self.truncated)
        return bool(self.truncated)

    def run(self) -> Iterator[DirRec | FileRec]:
        start = self.scope.scan_path
        depth = start.count("/") + 1 if start else 0
        yield from self._dir(start, depth, 0, sampled=self.scope.sample is None)

    def _dir(self, rel: str, depth: int, rel_depth: int, sampled: bool) -> Iterator[DirRec | FileRec]:
        parent = rel.rpartition("/")[0] if rel else None
        yield DirRec(rel, parent, rel.rpartition("/")[2], depth)
        self.bus.emit("dir", path=rel)

        abs_dir = os.path.join(self.scope.root, rel) if rel else self.scope.root
        try:
            with os.scandir(abs_dir) as it:
                entries = sorted(it, key=lambda e: e.name)
        except OSError as e:
            self.bus.emit("error", path=rel, stage="walk", message=e.strerror or str(e))
            return

        files: list[FileRec] = []
        subdirs: list[str] = []
        for e in entries:
            if not _encodable(e.name):
                self.bus.emit("error", path=rel_join(rel, e.name.encode("utf-8", "backslashreplace").decode()),
                              stage="walk", message="undecodable filename (not valid UTF-8); skipped")
                continue
            child = rel_join(rel, e.name)
            try:
                if e.is_symlink():
                    self.bus.emit("skipped", path=child, reason="symlink")
                    continue
                if e.is_dir(follow_symlinks=False):
                    if self._dir_wanted(child, rel_depth + 1, sampled):
                        subdirs.append(child)
                elif e.is_file(follow_symlinks=False) and self.filter.file_allowed(child):
                    st = e.stat(follow_symlinks=False)
                    ext = os.path.splitext(e.name)[1].lstrip(".").lower()
                    files.append(FileRec(
                        path=child, dir_path=rel, name=e.name, ext=ext,
                        mime=mimetypes.guess_type(e.name)[0], size=st.st_size,
                        mtime_ns=st.st_mtime_ns, ctime_ns=st.st_ctime_ns,
                    ))
            except OSError as exc:
                self.bus.emit("error", path=child, stage="walk", message=exc.strerror or str(exc))

        for f in files:
            if self._cap_reached(f.size):
                return
            self.files += 1
            self.bytes += f.size
            yield f

        for child in subdirs:
            if self.truncated:
                return
            child_sampled = sampled or self._is_sample_unit(rel_depth + 1) and self.filter.sampled_in(child)
            yield from self._dir(child, depth + 1, rel_depth + 1, child_sampled)

    def _is_sample_unit(self, rel_depth: int) -> bool:
        return bool(self.scope.sample) and rel_depth == self.scope.sample_depth

    def _dir_wanted(self, child: str, rel_depth: int, sampled: bool) -> bool:
        s = self.scope
        if not self.filter.dir_allowed(child):
            return False
        if s.max_depth is not None and rel_depth > s.max_depth:
            return False
        if s.sample and not sampled and rel_depth >= s.sample_depth:
            # Below the sampling level: only descend if this unit is selected.
            if rel_depth == s.sample_depth:
                return self.filter.sampled_in(child)
            return False
        return True
