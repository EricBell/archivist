"""Hash pass: SHA-256 of cataloged files, resumable, with bounded worker concurrency."""
from __future__ import annotations

import hashlib
import os
import threading
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait

from .catalog import Catalog
from .events import EventBus

CHUNK = 1024 * 1024


def hash_file(path: str, expected_size: int, bus: EventBus, stop: threading.Event) -> str:
    """Read-only SHA-256. Raises OSError / InterruptedError / ValueError."""
    flags = os.O_RDONLY | getattr(os, "O_NOATIME", 0)
    try:
        fd = os.open(path, flags)
    except PermissionError:
        fd = os.open(path, os.O_RDONLY)  # O_NOATIME requires file ownership
    h = hashlib.sha256()
    total = 0
    with os.fdopen(fd, "rb") as f:
        while chunk := f.read(CHUNK):
            if stop.is_set():
                raise InterruptedError
            h.update(chunk)
            total += len(chunk)
            bus.emit("hash_progress", bytes=len(chunk))
    if total != expected_size:
        raise ValueError(f"size changed during hashing ({expected_size} -> {total})")
    return h.hexdigest()


def hash_pending(
    catalog: Catalog,
    root: str,
    bus: EventBus,
    *,
    run_id: int,
    under: str = "",
    only_run: int | None = None,
    max_size: int | None = None,
    workers: int = 4,
    stop: threading.Event | None = None,
) -> dict:
    """Hash every un-hashed file matching the filters. Returns summary stats.

    Raises KeyboardInterrupt after a clean shutdown if interrupted.
    """
    stop = stop or threading.Event()
    n, total_bytes = catalog.pending_hash_totals(under, only_run, max_size)
    bus.emit("stage_start", stage="hash", total_files=n, total_bytes=total_bytes)
    done = errors = 0
    in_flight: dict = {}
    interrupted = False

    def finish(fut) -> None:
        nonlocal done, errors
        row = in_flight.pop(fut)
        try:
            digest = fut.result()
        except InterruptedError:
            return
        except (OSError, ValueError) as e:
            msg = getattr(e, "strerror", None) or str(e)
            catalog.set_hash_error(row["id"], msg)
            catalog.add_error(run_id, row["path"], "hash", msg)
            bus.emit("error", path=row["path"], stage="hash", message=msg)
            errors += 1
            return
        catalog.set_hash(row["id"], digest)
        bus.emit("hash_file_done", path=row["path"], size=row["size"])
        done += 1

    pool = ThreadPoolExecutor(max_workers=max(1, workers))
    try:
        for row in catalog.pending_hash(under, only_run, max_size):
            while len(in_flight) >= workers * 4:
                finished, _ = wait(list(in_flight), return_when=FIRST_COMPLETED)
                for fut in finished:
                    finish(fut)
            fut = pool.submit(hash_file, os.path.join(root, row["path"]), row["size"], bus, stop)
            in_flight[fut] = row
        for fut in list(in_flight):
            wait([fut])
            finish(fut)
    except KeyboardInterrupt:
        interrupted = True
        stop.set()
    finally:
        pool.shutdown(wait=True, cancel_futures=True)
        for fut in list(in_flight):  # record whatever completed before the interrupt
            if fut.done() and not fut.cancelled():
                finish(fut)
        catalog.commit()
    bus.emit("stage_end", stage="hash")
    if interrupted:
        raise KeyboardInterrupt
    return {"hashed": done, "hash_errors": errors, "pending_at_start": n}
