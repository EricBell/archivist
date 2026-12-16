import os

import pytest

from archivist.scanner import dry_run, scan
from archivist.scope import parse_fraction, parse_size
from conftest import make_bus, scope_for


def paths(catalog):
    return {r["path"] for r in catalog.db.execute("SELECT path FROM files")}


def test_parse_helpers():
    assert parse_size("100MB") == 100 * 1024**2 and parse_size("1G") == 1024**3 and parse_size("500k") == 512000
    assert parse_fraction("5%") == 0.05 and parse_fraction("0.25") == 0.25
    for bad in ("0%", "150%", "x"):
        with pytest.raises(ValueError):
            parse_fraction(bad)
    with pytest.raises(ValueError):
        parse_size("lots")


def test_subtree_scan_keeps_root_relative_paths(tree, catalog):
    scan(catalog, scope_for(tree, scan_path="Work/proj"), make_bus()[0])
    assert paths(catalog) == {f"Work/proj/{n}" for n in ("dup0.txt", "dup1.txt", "dup2.txt", "unique.py")}
    # A later full scan extends the same catalog and skips what is already there.
    res = scan(catalog, scope_for(tree), make_bus()[0])
    assert res["unchanged"] == 4 and res["new"] == 8


def test_exclude_and_include_globs(tree, catalog):
    scan(catalog, scope_for(tree, exclude=["*.tmp", "/Backup2017/", "deep/"], hash=False), make_bus()[0])
    p = paths(catalog)
    assert "Misc/tmp.tmp" not in p
    assert not any(x.startswith("Backup2017") for x in p)
    assert not any("deep" in x for x in p)
    assert "Work/proj/dup0.txt" in p
    dirs = {r["path"] for r in catalog.db.execute("SELECT path FROM directories")}
    assert "Backup2017" not in dirs


def test_include_glob_limits_files(tree, catalog):
    scan(catalog, scope_for(tree, include=["*.mp3", "*.jpg"], hash=False), make_bus()[0])
    assert paths(catalog) == {"Media/Music/a.mp3", "Media/Music/b.mp3", "Media/Photos/p.jpg"}


def test_max_depth(tree, catalog):
    scan(catalog, scope_for(tree, max_depth=1, hash=False), make_bus()[0])
    p = paths(catalog)
    assert "top.txt" in p and "Work/proj/dup0.txt" not in p
    catalog.db.execute("DELETE FROM files")
    scan(catalog, scope_for(tree, max_depth=2, hash=False), make_bus()[0])
    assert "Work/proj/dup0.txt" in paths(catalog) and "Work/old/deep/er/e.txt" not in paths(catalog)


def test_max_files_and_max_bytes(tree, catalog):
    res = scan(catalog, scope_for(tree, max_files=5, hash=False), make_bus()[0])
    assert res["files"] == 5 and res["truncated"] == "max_files=5"
    # deterministic: same cap, same files
    first = paths(catalog)
    catalog.db.execute("DELETE FROM files")
    scan(catalog, scope_for(tree, max_files=5, hash=False), make_bus()[0])
    assert paths(catalog) == first
    catalog.db.execute("DELETE FROM files")
    res = scan(catalog, scope_for(tree, max_bytes=100, hash=False), make_bus()[0])
    assert res["bytes"] <= 100 and res["truncated"].startswith("max_bytes")


def test_sampling_is_deterministic_and_whole_directories(tree, catalog, tmp_path):
    from archivist.catalog import Catalog

    def run(seed, sample=0.5, depth=2):
        c = Catalog(tmp_path / f"s{seed}-{sample}-{depth}.db")
        scan(c, scope_for(tree, sample=sample, sample_seed=seed, sample_depth=depth, hash=False), make_bus()[0])
        out = {r["path"] for r in c.db.execute("SELECT path FROM files")}
        c.close()
        return out

    a, b = run(1), run(1)
    assert a == b
    assert any(run(s) != a for s in range(2, 12))      # seed changes the selection
    full = {"Work/proj/dup0.txt", "Work/proj/dup1.txt", "Work/proj/dup2.txt", "Work/proj/unique.py"}
    assert (a & full) in (set(), full)                  # a directory is all-or-nothing
    assert "top.txt" in a                               # files above the sampling level always included
    # whole subtree of a selected unit comes along: Work/old (depth 2 unit) includes deep/er
    sel = [run(s) for s in range(20)]
    for s in sel:
        assert ("Work/old/deep/er/e.txt" in s) == any(x.startswith("Work/old/") for x in s)
    assert run(1, sample=1.0) == run(1, sample=1.0, depth=1) and len(run(1, sample=1.0)) == 12


def test_hash_limits(tree, catalog):
    scan(catalog, scope_for(tree, hash=False), make_bus()[0])
    assert catalog.db.execute("SELECT COUNT(*) n FROM files WHERE sha256 IS NOT NULL").fetchone()["n"] == 0
    scan(catalog, scope_for(tree, hash_max_size=4000), make_bus()[0])
    big = catalog.db.execute("SELECT COUNT(*) n FROM files WHERE size>4000 AND sha256 IS NOT NULL").fetchone()["n"]
    small = catalog.db.execute("SELECT COUNT(*) n FROM files WHERE size<=4000 AND sha256 IS NULL").fetchone()["n"]
    assert big == 0 and small == 0


def test_dry_run_writes_nothing(tree, tmp_path):
    db = tmp_path / "never.db"
    before = sorted(os.listdir(tmp_path))
    res = dry_run(scope_for(tree, exclude=["*.tmp"]), make_bus()[0], assume_mbps=50)
    assert res["files"] == 11 and res["dirs"] == 15 and res["bytes"] > 0
    assert res["est_hash_seconds"] == res["hash_bytes"] / (50 * 1024 * 1024)
    assert not db.exists() and sorted(os.listdir(tmp_path)) == before


def test_dry_run_cli_creates_no_catalog(tree, tmp_path, capsys):
    from archivist.cli import main
    db = tmp_path / "x.db"
    assert main(["scan", str(tree), "--catalog", str(db), "--dry-run", "--progress", "none"]) == 0
    assert not db.exists()
    assert "would catalog 12 files" in capsys.readouterr().err
