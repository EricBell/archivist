import io

from archivist.events import EventBus, Stats
from archivist.progress import PlainDisplay, RichDisplay, make_display
from archivist.scanner import scan
from conftest import scope_for


def test_plain_display_logs_stages_and_errors():
    bus, stats = EventBus(), Stats()
    bus.subscribe(stats)
    buf = io.StringIO()
    PlainDisplay(bus, stats, stream=buf, interval=0)
    bus.emit("stage_start", stage="walk")
    bus.emit("dir", path="a/b")
    bus.emit("file", path="a/b/c", size=10, status="new")
    bus.emit("error", path="a/x", stage="walk", message="Permission denied")
    bus.emit("stage_end", stage="walk")
    out = buf.getvalue()
    assert "stage start: walk" in out and "files=1" in out and "Permission denied" in out


def test_auto_mode_is_plain_when_not_a_tty(monkeypatch):
    bus, stats = EventBus(), Stats()
    monkeypatch.setattr("sys.stderr", io.StringIO())
    assert isinstance(make_display("auto", bus, stats), PlainDisplay)


def test_rich_display_renders_full_scan(tree, catalog):
    from rich.console import Console
    bus, stats = EventBus(), Stats()
    bus.subscribe(stats)
    console = Console(file=io.StringIO(), force_terminal=True, width=120)
    with RichDisplay(bus, stats, console=console) as disp:
        scan(catalog, scope_for(tree), bus)
        rendered = io.StringIO()
        Console(file=rendered, force_terminal=False, width=120).print(disp._render())
    text = rendered.getvalue()
    assert "Walking directories" in text and "Hashing files" in text
    assert "Directories" in text and "Skipped unchanged" in text and "Errors" in text
