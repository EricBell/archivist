"""archivist command line: scan | hash | report."""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

from .catalog import Catalog, CatalogError
from .events import EventBus, Stats
from .progress import make_display
from .report import build_report, human
from .scanner import dry_run, hash_only, scan
from .scope import Scope, normalize_scan_path, parse_fraction, parse_size


def _size(text: str) -> int:
    try:
        return parse_size(text)
    except ValueError as e:
        raise argparse.ArgumentTypeError(str(e)) from None


def _fraction(text: str) -> float:
    try:
        return parse_fraction(text)
    except ValueError as e:
        raise argparse.ArgumentTypeError(str(e)) from None


def _add_common(p: argparse.ArgumentParser) -> None:
    p.add_argument("--catalog", default="archivist.db", help="SQLite catalog file (default: ./archivist.db)")
    p.add_argument("--progress", choices=["auto", "rich", "plain", "none"], default="auto",
                   help="progress display (auto: live display on a terminal, plain log lines otherwise)")


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="archivist", description="Read-only NAS discovery scanner.")
    sub = ap.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("scan", help="walk a directory tree into the catalog, then hash")
    s.add_argument("path", type=Path, help="directory to scan (the whole root, or a subtree of it)")
    s.add_argument("--root", type=Path, help="NAS root; catalog paths are relative to it (default: PATH)")
    s.add_argument("--include", action="append", default=[], metavar="GLOB",
                   help="only catalog files matching this gitignore-style glob (repeatable)")
    s.add_argument("--exclude", action="append", default=[], metavar="GLOB",
                   help="skip files/directories matching this gitignore-style glob (repeatable)")
    s.add_argument("--max-files", type=int, metavar="N", help="stop after cataloging N files")
    s.add_argument("--max-depth", type=int, metavar="N", help="descend at most N levels below PATH")
    s.add_argument("--max-bytes", type=_size, metavar="SIZE", help="stop before cataloging more than SIZE bytes")
    s.add_argument("--sample", type=_fraction, metavar="PCT",
                   help="deterministic sample of whole directories, e.g. 5%%")
    s.add_argument("--sample-seed", type=int, default=0, help="sample seed (default 0)")
    s.add_argument("--sample-depth", type=int, default=2, metavar="N",
                   help="directories N levels below PATH are the sampling unit (default 2); "
                        "files above that level are always included")
    s.add_argument("--no-hash", action="store_true", help="inventory only; skip hashing")
    s.add_argument("--hash-max-size", type=_size, metavar="SIZE", help="do not hash files larger than SIZE")
    s.add_argument("--hash-workers", type=int, default=4, metavar="N")
    s.add_argument("--dry-run", action="store_true",
                   help="walk and report what would be scanned; write nothing, create no catalog")
    s.add_argument("--assume-mbps", type=float, default=100.0,
                   help="hash throughput assumed for the dry-run time estimate (MiB/s, default 100)")
    _add_common(s)

    h = sub.add_parser("hash", help="hash cataloged files that have no hash yet (resumable)")
    h.add_argument("--under", default="", metavar="REL_DIR", help="only files under this catalog directory")
    h.add_argument("--hash-max-size", type=_size, metavar="SIZE")
    h.add_argument("--hash-workers", type=int, default=4, metavar="N")
    _add_common(h)

    r = sub.add_parser("report", help="write the NAS Discovery Report (Markdown)")
    r.add_argument("--output", "-o", type=Path, help="write to a file instead of stdout")
    r.add_argument("--top", type=int, default=15, help="rows per top-N table (default 15)")
    r.add_argument("--catalog", default="archivist.db")
    return ap


def _scope_from_args(a: argparse.Namespace) -> Scope:
    root = (a.root or a.path)
    if not root.is_dir():
        raise SystemExit(f"error: root {root} is not a directory")
    if not a.path.is_dir():
        raise SystemExit(f"error: {a.path} is not a directory")
    try:
        rel = normalize_scan_path(root, a.path)
    except ValueError as e:
        raise SystemExit(f"error: {e}") from None
    if a.sample_depth < 1:
        raise SystemExit("error: --sample-depth must be at least 1")
    return Scope(
        root=str(root.resolve()), scan_path=rel, include=a.include, exclude=a.exclude,
        max_files=a.max_files, max_depth=a.max_depth, max_bytes=a.max_bytes,
        sample=a.sample, sample_seed=a.sample_seed, sample_depth=a.sample_depth,
        hash=not a.no_hash, hash_max_size=a.hash_max_size,
    )


def _summary(label: str, stats: dict) -> None:
    keys = [k for k in ("files", "dirs", "new", "changed", "unchanged", "hashed", "hash_errors", "truncated")
            if stats.get(k) not in (None, "")]
    print(f"{label} {stats['status']}: " + ", ".join(f"{k}={stats[k]}" for k in keys), file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return _run(args)
    except (CatalogError, ValueError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2


def _run(a: argparse.Namespace) -> int:
    if a.cmd == "report":
        if not Path(a.catalog).exists():
            print(f"error: no catalog at {a.catalog}", file=sys.stderr)
            return 2
        cat = Catalog(a.catalog)
        text = build_report(cat, top=a.top)
        cat.close()
        if a.output:
            a.output.write_text(text)
            print(f"report written to {a.output}", file=sys.stderr)
        else:
            print(text)
        return 0

    bus, stats = EventBus(), Stats()
    bus.subscribe(stats)

    if a.cmd == "scan":
        scope = _scope_from_args(a)
        if a.dry_run:
            with make_display(a.progress, bus, stats):
                res = dry_run(scope, bus, assume_mbps=a.assume_mbps)
            print("Dry run (nothing written):", file=sys.stderr)
            print(f"  scope:  {scope.describe()}", file=sys.stderr)
            print(f"  would catalog {res['files']:,} files in {res['dirs']:,} directories, {human(res['bytes'])}", file=sys.stderr)
            if scope.hash:
                est = res["est_hash_seconds"]
                print(f"  would hash {human(res['hash_bytes'])}; at an ASSUMED {res['assumed_hash_mbps']:g} MiB/s "
                      f"that is about {est / 60:.1f} min (real speed depends on the mount)", file=sys.stderr)
            print(f"  walk took {res['walk_seconds']:.1f}s", file=sys.stderr)
            if res["truncated"]:
                print(f"  stopped early: {res['truncated']}", file=sys.stderr)
            return 0
        cat = Catalog(a.catalog)
        try:
            with make_display(a.progress, bus, stats):
                res = scan(cat, scope, bus, workers=a.hash_workers)
        finally:
            cat.close()
        _summary("scan", res)
        return 130 if res["status"] == "interrupted" else 0

    if a.cmd == "hash":
        if not Path(a.catalog).exists():
            print(f"error: no catalog at {a.catalog}", file=sys.stderr)
            return 2
        cat = Catalog(a.catalog)
        try:
            with make_display(a.progress, bus, stats):
                res = hash_only(cat, bus, under=a.under, max_size=a.hash_max_size, workers=a.hash_workers)
        finally:
            cat.close()
        _summary("hash", res)
        return 130 if res["status"] == "interrupted" else 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
