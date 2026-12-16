"""Progress events. The scanner emits events; displays and loggers only render them."""
from __future__ import annotations

import threading
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Callable


@dataclass
class Event:
    kind: str
    data: dict[str, Any] = field(default_factory=dict)


class EventBus:
    """Fan-out of events to listeners. emit() is thread-safe (hash workers emit)."""

    def __init__(self) -> None:
        self._listeners: list[Callable[[Event], None]] = []
        self._lock = threading.Lock()

    def subscribe(self, fn: Callable[[Event], None]) -> None:
        self._listeners.append(fn)

    def emit(self, kind: str, **data: Any) -> None:
        ev = Event(kind, data)
        with self._lock:
            for fn in self._listeners:
                fn(ev)


class Stats:
    """Aggregates events into running totals that any display can read."""

    def __init__(self) -> None:
        self.stage = ""
        self.dirs = 0
        self.files = 0
        self.new = 0
        self.changed = 0
        self.unchanged = 0
        self.bytes = 0
        self.symlinks = 0
        self.errors = 0
        self.hash_total_files = 0
        self.hash_total_bytes = 0
        self.hashed_files = 0
        self.hashed_bytes = 0
        self.current_dir = ""
        self.truncated = ""
        self.recent_errors: deque[str] = deque(maxlen=5)

    def __call__(self, ev: Event) -> None:
        k, d = ev.kind, ev.data
        if k == "stage_start":
            self.stage = d["stage"]
            if d["stage"] == "hash":
                self.hash_total_files = d.get("total_files", 0)
                self.hash_total_bytes = d.get("total_bytes", 0)
        elif k == "dir":
            self.dirs += 1
            self.current_dir = d["path"] or "/"
        elif k == "file":
            self.files += 1
            self.bytes += d["size"]
            status = d["status"]
            if status == "new":
                self.new += 1
            elif status == "changed":
                self.changed += 1
            else:
                self.unchanged += 1
        elif k == "skipped":
            self.symlinks += 1
        elif k == "hash_progress":
            self.hashed_bytes += d["bytes"]
        elif k == "hash_file_done":
            self.hashed_files += 1
        elif k == "error":
            self.errors += 1
            self.recent_errors.append(f"{d['path'] or '/'}: {d['message']}")
        elif k == "truncated":
            self.truncated = d["reason"]
