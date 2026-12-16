"""SQLite catalog. Schema is versioned so later phases can add tables/columns."""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

SCHEMA_VERSION = 1

_SCHEMA_V1 = """
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);

CREATE TABLE scan_runs (
    id          INTEGER PRIMARY KEY,
    kind        TEXT NOT NULL,              -- 'scan' | 'hash'
    started_at  TEXT NOT NULL,
    finished_at TEXT,
    status      TEXT NOT NULL,              -- running | complete | interrupted | failed
    root        TEXT NOT NULL,
    scan_path   TEXT NOT NULL,              -- relative to root, '' = root
    scope_json  TEXT NOT NULL,
    stats_json  TEXT
);

CREATE TABLE directories (
    id            INTEGER PRIMARY KEY,
    path          TEXT NOT NULL UNIQUE,     -- relative to root, '' = root
    parent_path   TEXT,
    name          TEXT NOT NULL,
    depth         INTEGER NOT NULL,         -- 0 = root
    first_seen_run INTEGER NOT NULL,
    last_seen_run INTEGER NOT NULL
);
CREATE INDEX idx_dirs_parent ON directories(parent_path);

CREATE TABLE files (
    id            INTEGER PRIMARY KEY,
    path          TEXT NOT NULL UNIQUE,     -- relative to root
    dir_path      TEXT NOT NULL,
    name          TEXT NOT NULL,
    ext           TEXT NOT NULL,            -- lowercase, no dot, '' if none
    mime          TEXT,
    size          INTEGER NOT NULL,
    mtime_ns      INTEGER NOT NULL,
    ctime_ns      INTEGER NOT NULL,         -- inode change time (not creation) on Linux
    sha256        TEXT,
    hash_error    TEXT,
    first_seen_run INTEGER NOT NULL,
    last_seen_run INTEGER NOT NULL
);
CREATE INDEX idx_files_dir ON files(dir_path);
CREATE INDEX idx_files_sha ON files(sha256);
CREATE INDEX idx_files_size ON files(size);
CREATE INDEX idx_files_ext ON files(ext);
CREATE INDEX idx_files_seen ON files(last_seen_run);

CREATE TABLE errors (
    id      INTEGER PRIMARY KEY,
    run_id  INTEGER NOT NULL,
    path    TEXT NOT NULL,
    stage   TEXT NOT NULL,
    message TEXT NOT NULL
);
"""

MIGRATIONS = {1: _SCHEMA_V1}  # version -> DDL; add 2: ... for later phases


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class CatalogError(Exception):
    pass


class Catalog:
    COMMIT_EVERY = 2000

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.db = sqlite3.connect(self.path)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self._pending = 0
        try:
            self._migrate()
        except BaseException:
            self.db.close()  # rolls back any open schema transaction and releases the lock
            raise

    # -- schema -----------------------------------------------------------
    def _migrate(self) -> None:
        has_meta = self.db.execute(
            "SELECT 1 FROM sqlite_master WHERE name='meta'"
        ).fetchone()
        current = int(self.get_meta("schema_version") or 0) if has_meta else 0
        if current > SCHEMA_VERSION:
            raise CatalogError(
                f"catalog schema v{current} is newer than this program (v{SCHEMA_VERSION})"
            )
        for v in range(current + 1, SCHEMA_VERSION + 1):
            # One transaction per version: an interrupt can never leave a half-built schema.
            self.db.executescript(
                "BEGIN;\n" + MIGRATIONS[v]
                + f"\nINSERT INTO meta(key,value) VALUES('schema_version','{v}') "
                  "ON CONFLICT(key) DO UPDATE SET value=excluded.value;\nCOMMIT;"
            )

    def get_meta(self, key: str) -> str | None:
        r = self.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return r["value"] if r else None

    def set_meta(self, key: str, value: str) -> None:
        self.db.execute(
            "INSERT INTO meta(key,value) VALUES(?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )

    def bind_root(self, root: str) -> None:
        """A catalog belongs to one NAS root; refuse to mix roots."""
        existing = self.get_meta("root")
        if existing is None:
            self.set_meta("root", root)
            self.db.commit()
        elif existing != root:
            raise CatalogError(
                f"catalog is bound to root {existing!r}, not {root!r}. "
                "Use a separate --catalog file for a different root."
            )

    @property
    def root(self) -> str | None:
        return self.get_meta("root")

    # -- runs -------------------------------------------------------------
    def start_run(self, kind: str, root: str, scan_path: str, scope: dict) -> int:
        cur = self.db.execute(
            "INSERT INTO scan_runs(kind,started_at,status,root,scan_path,scope_json) "
            "VALUES(?,?,?,?,?,?)",
            (kind, now(), "running", root, scan_path, json.dumps(scope, sort_keys=True)),
        )
        self.db.commit()
        return int(cur.lastrowid)

    def finish_run(self, run_id: int, status: str, stats: dict) -> None:
        self.db.execute(
            "UPDATE scan_runs SET finished_at=?, status=?, stats_json=? WHERE id=?",
            (now(), status, json.dumps(stats, sort_keys=True), run_id),
        )
        self.db.commit()

    def runs(self, kind: str | None = None) -> list[sqlite3.Row]:
        q = "SELECT * FROM scan_runs"
        args: tuple = ()
        if kind:
            q += " WHERE kind=?"
            args = (kind,)
        return self.db.execute(q + " ORDER BY id", args).fetchall()

    # -- writes -----------------------------------------------------------
    def _tick(self) -> None:
        self._pending += 1
        if self._pending >= self.COMMIT_EVERY:
            self.commit()

    def commit(self) -> None:
        self.db.commit()
        self._pending = 0

    def upsert_dir(self, run_id: int, path: str, parent: str | None, name: str, depth: int) -> None:
        self.db.execute(
            "INSERT INTO directories(path,parent_path,name,depth,first_seen_run,last_seen_run) "
            "VALUES(?,?,?,?,?,?) ON CONFLICT(path) DO UPDATE SET last_seen_run=excluded.last_seen_run",
            (path, parent, name, depth, run_id, run_id),
        )
        self._tick()

    def files_in_dir(self, dir_path: str) -> dict[str, sqlite3.Row]:
        rows = self.db.execute(
            "SELECT id,name,size,mtime_ns FROM files WHERE dir_path=?", (dir_path,)
        ).fetchall()
        return {r["name"]: r for r in rows}

    def insert_file(self, run_id: int, f) -> None:
        self.db.execute(
            "INSERT INTO files(path,dir_path,name,ext,mime,size,mtime_ns,ctime_ns,"
            "first_seen_run,last_seen_run) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (f.path, f.dir_path, f.name, f.ext, f.mime, f.size, f.mtime_ns, f.ctime_ns, run_id, run_id),
        )
        self._tick()

    def update_changed_file(self, run_id: int, file_id: int, f) -> None:
        self.db.execute(
            "UPDATE files SET ext=?,mime=?,size=?,mtime_ns=?,ctime_ns=?,sha256=NULL,"
            "hash_error=NULL,last_seen_run=? WHERE id=?",
            (f.ext, f.mime, f.size, f.mtime_ns, f.ctime_ns, run_id, file_id),
        )
        self._tick()

    def touch_file(self, run_id: int, file_id: int) -> None:
        self.db.execute("UPDATE files SET last_seen_run=? WHERE id=?", (run_id, file_id))
        self._tick()

    def add_error(self, run_id: int, path: str, stage: str, message: str) -> None:
        self.db.execute(
            "INSERT INTO errors(run_id,path,stage,message) VALUES(?,?,?,?)",
            (run_id, path, stage, message),
        )
        self._tick()

    def set_hash(self, file_id: int, sha256: str) -> None:
        self.db.execute(
            "UPDATE files SET sha256=?, hash_error=NULL WHERE id=?", (sha256, file_id)
        )
        self._tick()

    def set_hash_error(self, file_id: int, message: str) -> None:
        self.db.execute("UPDATE files SET hash_error=? WHERE id=?", (message, file_id))
        self._tick()

    # -- hash queue -------------------------------------------------------
    @staticmethod
    def _pending_where(under: str, only_run: int | None, max_size: int | None) -> tuple[str, list]:
        where = ["sha256 IS NULL", "hash_error IS NULL"]
        args: list = []
        if only_run is not None:
            where.append("last_seen_run=?")
            args.append(only_run)
        if max_size is not None:
            where.append("size<=?")
            args.append(max_size)
        if under:
            where.append("(dir_path=? OR dir_path LIKE ? ESCAPE '\\')")
            args += [under, _like_escape(under) + "/%"]
        return " AND ".join(where), args

    def pending_hash_totals(self, under="", only_run=None, max_size=None) -> tuple[int, int]:
        w, a = self._pending_where(under, only_run, max_size)
        r = self.db.execute(
            f"SELECT COUNT(*) n, COALESCE(SUM(size),0) b FROM files WHERE {w}", a
        ).fetchone()
        return r["n"], r["b"]

    def pending_hash(self, under="", only_run=None, max_size=None, batch=500) -> Iterator[sqlite3.Row]:
        w, a = self._pending_where(under, only_run, max_size)
        last = 0
        while True:
            rows = self.db.execute(
                f"SELECT id,path,size,mtime_ns FROM files WHERE {w} AND id>? ORDER BY id LIMIT ?",
                a + [last, batch],
            ).fetchall()
            if not rows:
                return
            yield from rows
            last = rows[-1]["id"]

    def close(self) -> None:
        self.db.commit()
        self.db.close()


def _like_escape(s: str) -> str:
    return s.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
