import json
import os
import time

from archivist.cli import main
from archivist.report import backup_candidates, build_report, dir_rollup
from archivist.scanner import scan
from conftest import make_bus, scope_for


def test_report_sections_and_numbers(tree, catalog):
    old = time.time() - 12 * 365.25 * 86400
    os.utime(tree / "Media/Music/a.mp3", (old, old))
    scan(catalog, scope_for(tree), make_bus()[0])
    text = build_report(catalog)
    for heading in ["Scan scope", "Totals", "Storage by top-level directory", "Storage by file type",
                    "Age distribution", "Directory nesting", "Largest directory collections",
                    "Candidate historical computer backups", "Exact duplicates", "Errors"]:
        assert f"## {heading}" in text
    assert "| Files | 12 |" in text
    assert "complete, unrestricted scan" in text
    assert "| 10-15 years | 1 |" in text
    assert "| Duplicate groups | 1 |" in text and "| Redundant copies | 2 |" in text
    assert "Maximum depth: **4**" in text


def test_report_flags_partial_scan_and_shows_scope(tree, catalog):
    scan(catalog, scope_for(tree, scan_path="Work", exclude=["*.tmp"], sample=None, max_files=3), make_bus()[0])
    text = build_report(catalog)
    assert "PARTIAL SCAN" in text
    scope_idx, totals_idx = text.index("## Scan scope"), text.index("## Totals")
    assert scope_idx < totals_idx < text.index("## Exact duplicates")
    assert "path=/Work" in text and "max_files=3" in text and "exclude=*.tmp" in text


def test_report_without_hashes_and_empty_catalog(tree, catalog):
    assert "Catalog is empty" in build_report(catalog)
    scan(catalog, scope_for(tree, hash=False), make_bus()[0])
    assert "No hashes yet" in build_report(catalog)


def test_rollup_and_backup_candidates(tree, catalog):
    scan(catalog, scope_for(tree, hash=False), make_bus()[0])
    roll = dir_rollup(catalog)
    assert roll["Work"][0] == 5 and roll[""][0] == 12 and roll["Work/old/deep"][0] == 1
    cands = {c["path"] for c in backup_candidates(catalog)}
    assert "Backup2017" in cands


def test_cli_end_to_end(tree, tmp_path, capsys):
    db, out = tmp_path / "c.db", tmp_path / "r.md"
    assert main(["scan", str(tree), "--catalog", str(db), "--progress", "plain"]) == 0
    assert main(["report", "--catalog", str(db), "-o", str(out)]) == 0
    assert "# NAS Discovery Report" in out.read_text()
    assert main(["hash", "--catalog", str(db), "--progress", "none"]) == 0
    assert main(["report", "--catalog", str(tmp_path / "missing.db")]) == 2
    other = tmp_path / "other"
    other.mkdir()
    assert main(["scan", str(other), "--catalog", str(db), "--progress", "none"]) == 2  # wrong root


def test_cli_subtree_requires_containment(tree, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    try:
        main(["scan", str(outside), "--root", str(tree), "--catalog", str(tmp_path / "c.db")])
    except SystemExit as e:
        assert "not inside root" in str(e)
    else:
        raise AssertionError("expected SystemExit")


def _rescan(tree, catalog, **kw):
    return scan(catalog, scope_for(tree, **kw), make_bus()[0])


def test_report_excludes_deleted_files_after_rescan(tree, catalog):
    _rescan(tree, catalog)
    (tree / "Media/Music/a.mp3").unlink()
    _rescan(tree, catalog)
    text = build_report(catalog)
    assert "| Files | 11 |" in text
    assert "Scoped to run 2" in text and "Excluded 1 files" in text


def test_report_moved_file_counted_once_and_not_a_duplicate(tree, catalog):
    _rescan(tree, catalog)
    os.rename(tree / "Media/Music/b.mp3", tree / "Media/Photos/b_moved.mp3")
    _rescan(tree, catalog)
    text = build_report(catalog)
    assert "| Files | 12 |" in text
    assert "| Duplicate groups | 1 |" in text and "| Redundant copies | 2 |" in text  # only the dup*.txt trio
    assert "Media/Music/b.mp3" not in text


def test_partial_rescan_does_not_hide_earlier_full_scan(tree, catalog):
    _rescan(tree, catalog)
    _rescan(tree, catalog, scan_path="Work")
    text = build_report(catalog)
    assert "| Files | 12 |" in text
    assert "Scoped to run 1" in text and "Excluded 0 files" in text


def test_no_full_scan_keeps_existing_behavior(tree, catalog):
    _rescan(tree, catalog, scan_path="Work")
    text = build_report(catalog)
    assert "PARTIAL SCAN" in text and "Scoped to run" not in text
    assert "| Files | 5 |" in text


def test_stale_directories_excluded_from_rollup_and_backups(tree, catalog):
    import shutil
    _rescan(tree, catalog, hash=False)
    shutil.rmtree(tree / "Backup2017")
    _rescan(tree, catalog, hash=False)
    assert "Backup2017" not in dir_rollup(catalog, since=2)
    assert "Backup2017" not in {c["path"] for c in backup_candidates(catalog, since=2)}
    assert "Backup2017" in {c["path"] for c in backup_candidates(catalog)}  # default unchanged
