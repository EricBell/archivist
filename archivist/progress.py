"""Progress displays. They only render events; the scanner knows nothing about them."""
from __future__ import annotations

import sys
import time
from typing import TextIO

from rich.console import Console, Group
from rich.live import Live
from rich.progress import (
    BarColumn, DownloadColumn, Progress, SpinnerColumn, TaskProgressColumn,
    TextColumn, TimeElapsedColumn, TimeRemainingColumn, TransferSpeedColumn,
)
from rich.table import Table
from rich.text import Text

from .events import Event, EventBus, Stats


def _human(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return str(n)


class NullDisplay:
    def __init__(self, bus: EventBus, stats: Stats) -> None: ...
    def __enter__(self): return self
    def __exit__(self, *exc): return False


class PlainDisplay:
    """Line-oriented fallback for non-TTY output (pipes, cron, log files)."""

    def __init__(self, bus: EventBus, stats: Stats, stream: TextIO | None = None,
                 interval: float = 5.0) -> None:
        self.stats, self.stream, self.interval = stats, stream or sys.stderr, interval
        self._last = 0.0
        bus.subscribe(self._on)

    def __enter__(self): return self
    def __exit__(self, *exc): return False

    def _say(self, msg: str) -> None:
        print(time.strftime("%H:%M:%S"), msg, file=self.stream, flush=True)

    def _line(self) -> str:
        s = self.stats
        if s.stage == "hash":
            return (f"hash: {s.hashed_files}/{s.hash_total_files} files, "
                    f"{_human(s.hashed_bytes)}/{_human(s.hash_total_bytes)}, errors={s.errors}")
        return (f"walk: dirs={s.dirs} files={s.files} (new={s.new} changed={s.changed} "
                f"unchanged={s.unchanged}) {_human(s.bytes)} errors={s.errors} at {s.current_dir}")

    def _on(self, ev: Event) -> None:
        if ev.kind == "stage_start":
            self._say(f"stage start: {ev.data['stage']}")
        elif ev.kind == "stage_end":
            self._say(f"stage end: {self._line()}")
        elif ev.kind == "error":
            self._say(f"error [{ev.data['stage']}] {ev.data['path'] or '/'}: {ev.data['message']}")
        elif ev.kind == "truncated":
            self._say(f"cap reached: {ev.data['reason']}; stopping walk")
        elif time.monotonic() - self._last >= self.interval:
            self._last = time.monotonic()
            self._say(self._line())


class RichDisplay:
    """Live multi-line display: stage bars, running totals, current directory, recent errors."""

    def __init__(self, bus: EventBus, stats: Stats, console: Console | None = None) -> None:
        self.stats = stats
        self.console = console or Console(stderr=True)
        self.progress = Progress(
            SpinnerColumn(), TextColumn("[bold]{task.description}"), BarColumn(bar_width=30),
            TaskProgressColumn(), DownloadColumn(), TransferSpeedColumn(),
            TimeElapsedColumn(), TimeRemainingColumn(), console=self.console,
        )
        self._tasks: dict[str, int] = {}
        self.live = Live(get_renderable=self._render, console=self.console, refresh_per_second=8)
        bus.subscribe(self._on)

    def __enter__(self):
        self.live.start()
        return self

    def __exit__(self, *exc):
        self.live.stop()
        return False

    def _on(self, ev: Event) -> None:
        k, d = ev.kind, ev.data
        if k == "stage_start":
            label = {"walk": "Walking directories", "hash": "Hashing files"}[d["stage"]]
            total = d.get("total_bytes") if d["stage"] == "hash" else None
            self._tasks[d["stage"]] = self.progress.add_task(label, total=total)
        elif k == "stage_end":
            t = self._tasks.get(d["stage"])
            if t is not None:
                task = self.progress.tasks[t]
                self.progress.update(t, total=task.completed or 1, completed=task.completed or 1)
        elif k == "file" and "walk" in self._tasks:
            self.progress.advance(self._tasks["walk"], d["size"])
        elif k == "hash_progress" and "hash" in self._tasks:
            self.progress.advance(self._tasks["hash"], d["bytes"])

    def _render(self):
        s = self.stats
        t = Table.grid(padding=(0, 2))
        t.add_row("Directories", f"{s.dirs:,}", "Files", f"{s.files:,}", "Size", _human(s.bytes))
        t.add_row("New", f"{s.new:,}", "Changed", f"{s.changed:,}", "Skipped unchanged", f"{s.unchanged:,}")
        t.add_row("Hashed", f"{s.hashed_files:,}/{s.hash_total_files:,}", "Symlinks skipped",
                  f"{s.symlinks:,}", "Errors", f"[red]{s.errors:,}[/]" if s.errors else "0")
        parts = [self.progress, t]
        if s.stage == "walk":
            parts.append(Text(f"Now: {s.current_dir}", style="dim", overflow="ellipsis", no_wrap=True))
        if s.truncated:
            parts.append(Text(f"Cap reached ({s.truncated}); walk stopped early", style="yellow"))
        if s.recent_errors:
            parts.append(Text("\n".join(f"! {e}" for e in s.recent_errors), style="red",
                              overflow="ellipsis", no_wrap=True))
        return Group(*parts)


def make_display(mode: str, bus: EventBus, stats: Stats):
    """mode: auto | rich | plain | none."""
    if mode == "auto":
        mode = "rich" if sys.stderr.isatty() else "plain"
    return {"rich": RichDisplay, "plain": PlainDisplay, "none": NullDisplay}[mode](bus, stats)
