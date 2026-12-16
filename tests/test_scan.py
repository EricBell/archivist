import os
import threading

import pytest

from archivist.catalog import CatalogError
from archivist.hasher import hash_pending
from archivist.scanner import dry_run, hash_only, scan
from conftest import make_bus, scope_for, snapshot


def paths(catalog):
    return {r["path"] for r in catalog.db.execute("SELECT path FROM files")}


def test_scan_populates_catalog(tree, catalog):
    bus, stats, _ = make_bus()
    res = scan(catalog, scope_for(tree), bus)
    assert res["status"] == "complete"
    assert res["files"] == 12
    assert "Work/proj/dup0.txt" in paths(catalog)
    r = catalog.db.execute("SELECT * FROM files WHERE path='Media/Music/a.mp3'").fetchone()
    assert (r["size"], r["ext"], r["dir_path"], r["name"]) == (5000, "mp3", "Media/Music", "a.mp3")
    assert r["mime"] == "audio/mpeg" and r["sha256"] and len(r["sha256"]) == 64
    d = catalog.db.execute("SELECT * FROM directories WHERE path='Work/old/deep/er'").fetchone()
    assert d["depth"] == 4 and d["parent_path"] == "Work/old/deep"
    assert catalog.db.execute("SELECT depth FROM directories WHERE path=''").fetchone()["depth"] == 0
    assert stats.new == 12 and stats.hashed_files == 12


def test_scanner_is_read_only(tree, catalog):
    # Make the whole tree unwritable; a scan that tried to write would fail loudly.
    before = snapshot(tree)
    for dp, dn, fn in os.walk(tree):
        for n in dn + fn:
            os.chmod(os.path.join(dp, n), 0o555 if n in dn else 0o444)
    os.chmod(tree, 0o555)
    try:
        bus, _, _ = make_bus()
        res = scan(catalog, scope_for(tree), bus)
        assert res["files"] == 12 and res["hash_errors"] == 0
    finally:
        for dp, dn, fn in os.walk(tree):
            for n in dn:
                os.chmod(os.path.join(dp, n), 0o755)
        os.chmod(tree, 0o755)
    assert snapshot(tree) == before  # names, sizes, mtimes and contents untouched


def test_incremental_rescan_skips_unchanged(tree, catalog):
    bus, _, _ = make_bus()
    scan(catalog, scope_for(tree), bus)
    hashes = {r["path"]: r["sha256"] for r in catalog.db.execute("SELECT path,sha256 FROM files")}
    bus2, stats2, ev2 = make_bus()
    res = scan(catalog, scope_for(tree), bus2)
    assert res["unchanged"] == 12 and res["new"] == 0 and res["changed"] == 0
    assert res["hashed"] == 0 and stats2.hashed_bytes == 0
    assert {r["path"]: r["sha256"] for r in catalog.db.execute("SELECT path,sha256 FROM files")} == hashes
    # change one file and add one
    (tree / "top.txt").write_text("changed, longer content")
    (tree / "new.txt").write_text("brand new")
    res = scan(catalog, scope_for(tree), make_bus()[0])
    assert (res["changed"], res["new"], res["unchanged"], res["hashed"]) == (1, 1, 11, 2)
    row = catalog.db.execute("SELECT sha256 FROM files WHERE path='top.txt'").fetchone()
    assert row["sha256"] != hashes["top.txt"]


def test_unreadable_entries_are_logged_not_fatal(tree, catalog):
    if os.geteuid() == 0:
        pytest.skip("root ignores permissions")
    locked = tree / "Misc"
    secret = tree / "Work/proj/secret.txt"
    secret.write_text("nope")
    os.chmod(locked, 0)
    os.chmod(secret, 0)
    try:
        bus, stats, _ = make_bus()
        res = scan(catalog, scope_for(tree), bus)
    finally:
        os.chmod(locked, 0o755)
        os.chmod(secret, 0o644)
    assert res["status"] == "complete"
    errs = catalog.db.execute("SELECT path,stage FROM errors ORDER BY id").fetchall()
    assert {("Misc", "walk"), ("Work/proj/secret.txt", "hash")} <= {(r["path"], r["stage"]) for r in errs}
    assert stats.errors >= 2
    assert "Work/proj/dup0.txt" in paths(catalog)  # scan continued


def test_symlinks_not_followed(tree, catalog):
    os.symlink(tree / "Work", tree / "loop")
    os.symlink(tree / "top.txt", tree / "link.txt")
    bus, stats, _ = make_bus()
    scan(catalog, scope_for(tree), bus)
    assert stats.symlinks == 2
    assert not any(p.startswith("loop") or p == "link.txt" for p in paths(catalog))


def test_interrupt_then_resume_hashes_only_remainder(tree, catalog):
    bus, stats, _ = make_bus()
    count = 0

    def interrupter(ev):
        nonlocal count
        if ev.kind == "hash_file_done":
            count += 1
            if count == 4:
                raise KeyboardInterrupt

    bus.subscribe(interrupter)
    res = scan(catalog, scope_for(tree), bus, workers=1)
    assert res["status"] == "interrupted"
    run = catalog.db.execute("SELECT status FROM scan_runs ORDER BY id DESC").fetchone()
    assert run["status"] == "interrupted"
    done = catalog.db.execute("SELECT COUNT(*) n FROM files WHERE sha256 IS NOT NULL").fetchone()["n"]
    assert 4 <= done < 12
    bus2, stats2, _ = make_bus()
    res2 = hash_only(catalog, bus2, workers=1)
    assert res2["status"] == "complete" and res2["hashed"] == 12 - done
    assert catalog.db.execute("SELECT COUNT(*) n FROM files WHERE sha256 IS NULL").fetchone()["n"] == 0


def test_catalog_refuses_different_root(tree, catalog, tmp_path):
    scan(catalog, scope_for(tree), make_bus()[0])
    other = tmp_path / "other"
    other.mkdir()
    with pytest.raises(CatalogError):
        scan(catalog, scope_for(other), make_bus()[0])


def test_hash_stage_reports_changed_size(tree, catalog, monkeypatch):
    bus, _, _ = make_bus()
    res = scan(catalog, scope_for(tree, hash=False), bus)
    assert res["files"] == 12
    (tree / "top.txt").write_text("grew after cataloging")
    catalog.bind_root(str(tree))
    rid = catalog.start_run("hash", str(tree), "", {})
    out = hash_pending(catalog, str(tree), bus, run_id=rid)
    assert out["hash_errors"] == 1
    row = catalog.db.execute("SELECT hash_error FROM files WHERE path='top.txt'").fetchone()
    assert "size changed" in row["hash_error"]


def test_schema_creation_is_atomic(tmp_path, monkeypatch):
    import sqlite3
    from archivist import catalog as cat_mod

    broken = dict(cat_mod.MIGRATIONS)
    broken[1] = broken[1] + "\nTHIS IS NOT SQL;"
    monkeypatch.setattr(cat_mod, "MIGRATIONS", broken)
    with pytest.raises(sqlite3.Error):
        cat_mod.Catalog(tmp_path / "half.db")
    monkeypatch.undo()
    c = cat_mod.Catalog(tmp_path / "half.db")  # reopens cleanly: nothing half-built was left behind
    assert c.get_meta("schema_version") == "1"
    c.close()
