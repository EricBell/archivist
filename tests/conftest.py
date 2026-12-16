import os
import pytest

from archivist.catalog import Catalog
from archivist.events import EventBus, Stats
from archivist.scope import Scope


@pytest.fixture
def tree(tmp_path):
    root = tmp_path / "nas"
    for d in ["Backup2017/Users/me/Documents", "Backup2017/Windows", "Work/proj", "Work/old/deep/er",
              "Media/Music", "Media/Photos", "Misc"]:
        (root / d).mkdir(parents=True)
    for i in range(3):
        (root / f"Work/proj/dup{i}.txt").write_text("same content")
    (root / "Work/proj/unique.py").write_text("print('hi')")
    (root / "Media/Music/a.mp3").write_bytes(os.urandom(5000))
    (root / "Media/Music/b.mp3").write_bytes(os.urandom(7000))
    (root / "Media/Photos/p.jpg").write_bytes(os.urandom(3000))
    (root / "Backup2017/Users/me/Documents/d.docx").write_text("doc")
    (root / "Backup2017/Windows/x.dll").write_text("dll")
    (root / "Work/old/deep/er/e.txt").write_text("deep")
    (root / "Misc/tmp.tmp").write_text("junk")
    (root / "top.txt").write_text("root file")
    return root


@pytest.fixture
def catalog(tmp_path):
    c = Catalog(tmp_path / "cat.db")
    yield c
    c.close()


def make_bus():
    bus, stats = EventBus(), Stats()
    bus.subscribe(stats)
    events = []
    bus.subscribe(events.append)
    return bus, stats, events


def scope_for(root, **kw):
    return Scope(root=str(root), **kw)


def snapshot(root):
    """Everything observable about a tree: names, sizes, mtimes, contents."""
    snap = {}
    for dp, dn, fn in os.walk(root):
        for n in dn + fn:
            p = os.path.join(dp, n)
            st = os.lstat(p)
            snap[p] = (st.st_size, st.st_mtime_ns, open(p, "rb").read() if os.path.isfile(p) and not os.path.islink(p) else None)
    return snap
