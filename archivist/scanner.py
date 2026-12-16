"""Scan orchestration: walk -> catalog -> hash. Also the no-write dry run."""
from __future__ import annotations

import time

from .catalog import Catalog
from .events import EventBus
from .hasher import hash_pending
from .scope import Scope
from .walker import DirRec, FileRec, Walker

ERROR_EVENT_LIMIT = 100_000  # keep the errors table bounded on pathological trees


def scan(catalog: Catalog, scope: Scope, bus: EventBus, *, workers: int = 4) -> dict:
    """Run a scan (and hash pass unless disabled). Returns stats; stats['status'] says how it ended."""
    catalog.bind_root(scope.root)
    run_id = catalog.start_run("scan", scope.root, scope.scan_path, scope.to_dict())
    stats: dict = {"files": 0, "dirs": 0, "new": 0, "changed": 0, "unchanged": 0, "bytes": 0}
    status = "complete"
    errors_logged = 0

    def log_error(ev) -> None:
        nonlocal errors_logged
        if ev.kind == "error" and ev.data["stage"] == "walk" and errors_logged < ERROR_EVENT_LIMIT:
            errors_logged += 1
            catalog.add_error(run_id, ev.data["path"], "walk", ev.data["message"])

    bus.subscribe(log_error)
    walker = Walker(scope, bus)
    try:
        bus.emit("stage_start", stage="walk")
        existing: dict = {}
        existing_dir: str | None = None
        for rec in walker.run():
            if isinstance(rec, DirRec):
                catalog.upsert_dir(run_id, rec.path, rec.parent, rec.name, rec.depth)
                stats["dirs"] += 1
                continue
            assert isinstance(rec, FileRec)
            if rec.dir_path != existing_dir:
                existing, existing_dir = catalog.files_in_dir(rec.dir_path), rec.dir_path
            row = existing.get(rec.name)
            if row is None:
                catalog.insert_file(run_id, rec)
                kind = "new"
            elif row["size"] == rec.size and row["mtime_ns"] == rec.mtime_ns:
                catalog.touch_file(run_id, row["id"])
                kind = "unchanged"
            else:
                catalog.update_changed_file(run_id, row["id"], rec)
                kind = "changed"
            stats[kind] += 1
            stats["files"] += 1
            stats["bytes"] += rec.size
            bus.emit("file", path=rec.path, size=rec.size, status=kind)
        bus.emit("stage_end", stage="walk")
        catalog.commit()
        stats["truncated"] = walker.truncated

        if scope.hash:
            stats.update(hash_pending(
                catalog, scope.root, bus, run_id=run_id, only_run=run_id,
                max_size=scope.hash_max_size, workers=workers,
            ))
    except KeyboardInterrupt:
        status = "interrupted"
    except BaseException:
        catalog.finish_run(run_id, "failed", stats)
        raise
    stats["status"] = status
    stats["run_id"] = run_id
    catalog.finish_run(run_id, status, stats)
    return stats


def hash_only(catalog: Catalog, bus: EventBus, *, under: str = "", max_size: int | None = None,
              workers: int = 4) -> dict:
    root = catalog.root
    if root is None:
        raise ValueError("catalog is empty: run `archivist scan` first")
    run_id = catalog.start_run("hash", root, under, {"under": under, "hash_max_size": max_size})
    status, stats = "complete", {}
    try:
        stats = hash_pending(catalog, root, bus, run_id=run_id, under=under,
                             max_size=max_size, workers=workers)
    except KeyboardInterrupt:
        status = "interrupted"
    except BaseException:
        catalog.finish_run(run_id, "failed", stats)
        raise
    stats["status"] = status
    stats["run_id"] = run_id
    catalog.finish_run(run_id, status, stats)
    return stats


def dry_run(scope: Scope, bus: EventBus, *, assume_mbps: float = 100.0) -> dict:
    """Walk with the scope's filters and report what a scan would do. Touches no catalog."""
    walker = Walker(scope, bus)
    t0 = time.monotonic()
    dirs = files = total = hashable = 0
    bus.emit("stage_start", stage="walk")
    try:
        for rec in walker.run():
            if isinstance(rec, DirRec):
                dirs += 1
                continue
            files += 1
            total += rec.size
            if scope.hash and (scope.hash_max_size is None or rec.size <= scope.hash_max_size):
                hashable += rec.size
            bus.emit("file", path=rec.path, size=rec.size, status="new")
    except KeyboardInterrupt:
        pass
    bus.emit("stage_end", stage="walk")
    return {
        "dirs": dirs, "files": files, "bytes": total, "hash_bytes": hashable,
        "walk_seconds": time.monotonic() - t0, "truncated": walker.truncated,
        "assumed_hash_mbps": assume_mbps,
        "est_hash_seconds": hashable / (assume_mbps * 1024 * 1024) if assume_mbps else None,
    }
