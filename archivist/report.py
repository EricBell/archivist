"""NAS Discovery Report: pure queries over the catalog, rendered as Markdown."""
from __future__ import annotations

import json
import re
import time
from collections import Counter, defaultdict

from .catalog import Catalog
from .scope import Scope, describe_dict

CATEGORIES = {
    "documents": "pdf doc docx odt rtf txt md tex pages epub mobi djvu xls xlsx ods csv ppt pptx odp",
    "images": "jpg jpeg png gif bmp tif tiff heic webp raw cr2 nef arw dng svg psd ico",
    "video": "mp4 mkv avi mov wmv flv m4v mpg mpeg webm vob ts",
    "audio": "mp3 flac wav m4a aac ogg wma aiff opus mid",
    "code": "py js ts java c h cpp hpp cs go rs rb php sh pl sql html css json xml yaml yml toml ipynb",
    "archives": "zip rar 7z tar gz tgz bz2 xz iso img dmg bak",
    "executables": "exe dll msi so bin app deb rpm",
}
EXT_CATEGORY = {e: c for c, exts in CATEGORIES.items() for e in exts.split()}

BACKUP_NAME = re.compile(r"back-?up|laptop|old[ _-]?(pc|computer|machine|drive|disk)|\b(19|20)\d\d\b|"
                         r"clone|image|archive|snapshot|migrat", re.I)
OS_MARKERS = {
    "windows": {"windows", "program files", "program files (x86)", "documents and settings",
                "users", "appdata", "my documents", "ntuser.dat"},
    "unix": {".bashrc", ".profile", ".ssh", ".config", "home", "etc", "var", ".zshrc"},
    "mac": {"library", "applications", ".ds_store", "desktop", "movies"},
}
AGE_BUCKETS = [("< 1 year", 1), ("1-2 years", 2), ("2-5 years", 5), ("5-10 years", 10),
               ("10-15 years", 15), ("15+ years", None)]
YEAR_S = 365.25 * 86400


def human(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB", "PB"):
        if abs(n) < 1024:
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} EB"


def _table(headers: list[str], rows: list[list], right: set[int] = frozenset()) -> str:
    if not rows:
        return "_none_\n"
    sep = ["---:" if i in right else "---" for i in range(len(headers))]
    out = ["| " + " | ".join(headers) + " |", "| " + " | ".join(sep) + " |"]
    for r in rows:
        out.append("| " + " | ".join(str(c).replace("|", "\\|") for c in r) + " |")
    return "\n".join(out) + "\n"


def latest_full_scan(cat: Catalog) -> int | None:
    """Id of the most recent complete, unrestricted scan run, or None if there isn't one."""
    best = None
    for r in cat.runs("scan"):  # ordered by id
        if r["status"] == "complete" and Scope(**json.loads(r["scope_json"])).is_unrestricted():
            best = r["id"]
    return best


def _coverage(cat: Catalog) -> tuple[bool, list]:
    return latest_full_scan(cat) is not None, cat.runs("scan")


def dir_rollup(cat: Catalog, since: int = 0) -> dict[str, list[int]]:
    """path -> [recursive_files, recursive_bytes] for every directory seen in run `since` or later."""
    agg: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    for r in cat.db.execute("SELECT dir_path, COUNT(*) n, SUM(size) b FROM files "
                          "WHERE last_seen_run>=? GROUP BY dir_path", (since,)):
        agg[r["dir_path"]][0] += r["n"]
        agg[r["dir_path"]][1] += r["b"]
    parents = {r["path"]: r["parent_path"] for r in cat.db.execute("SELECT path,parent_path FROM directories WHERE last_seen_run>=?", (since,))}
    depth = {r["path"]: r["depth"] for r in cat.db.execute("SELECT path,depth FROM directories WHERE last_seen_run>=?", (since,))}
    for path in sorted(parents, key=lambda p: -depth[p]):
        par = parents[path]
        if par is not None and par in parents:
            a, b = agg[path], agg[par]
            b[0] += a[0]
            b[1] += a[1]
    return {p: agg[p] for p in parents}


def backup_candidates(cat: Catalog, min_score: int = 3, since: int = 0) -> list[dict]:
    names = defaultdict(set)
    for r in cat.db.execute("SELECT parent_path p, name FROM directories "
                          "WHERE parent_path IS NOT NULL AND last_seen_run>=?", (since,)):
        names[r["p"]].add(r["name"].lower())
    for r in cat.db.execute("SELECT dir_path p, name FROM files "
                          "WHERE (name LIKE '.%' OR name LIKE 'ntuser%') AND last_seen_run>=?", (since,)):
        names[r["p"]].add(r["name"].lower())
    roll = dir_rollup(cat, since)
    found = []
    for r in cat.db.execute("SELECT path, name, depth FROM directories WHERE depth>0 AND last_seen_run>=?", (since,)):
        reasons, score = [], 0
        if BACKUP_NAME.search(r["name"]):
            score += 1
            reasons.append("name looks like a backup/old machine/year")
        for osname, markers in OS_MARKERS.items():
            hit = names[r["path"]] & markers
            if len(hit) >= 2:
                score += 2
                reasons.append(f"{osname} system layout ({', '.join(sorted(hit)[:4])})")
        if score >= min_score or (score >= 2 and "system layout" in " ".join(reasons)):
            files, size = roll.get(r["path"], [0, 0])
            found.append({"path": r["path"], "score": score, "reasons": reasons, "files": files, "bytes": size})
    found.sort(key=lambda c: c["path"])
    kept: list[dict] = []   # drop candidates nested inside an already-reported one
    for c in found:
        if not any(c["path"].startswith(k["path"] + "/") for k in kept):
            kept.append(c)
    return sorted(kept, key=lambda c: -c["bytes"])


def build_report(cat: Catalog, top: int = 15, now: float | None = None) -> str:
    now = now or time.time()
    db = cat.db
    out: list[str] = ["# NAS Discovery Report\n"]
    full, runs = _coverage(cat)
    cutoff = latest_full_scan(cat)
    since = cutoff or 0
    root = cat.root or "(none)"
    out.append(f"Root: `{root}`  \nGenerated: {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(now))}\n")

    # Scope (always first so a partial scan can't be mistaken for the whole NAS)
    if not runs:
        out.append("> **Catalog is empty.** Run `archivist scan` first.\n")
        return "\n".join(out)
    banner = ("Coverage: a complete, unrestricted scan of the root is in the catalog."
              if full else
              "**PARTIAL SCAN.** The catalog does not contain a complete, unrestricted scan of the "
              "root. Everything below describes only what was scanned, not the whole NAS.")
    out.append(f"> {banner}\n")
    if cutoff is not None:
        sf = db.execute("SELECT COUNT(*) n FROM files WHERE last_seen_run<?", (cutoff,)).fetchone()["n"]
        sd = db.execute("SELECT COUNT(*) n FROM directories WHERE last_seen_run<?", (cutoff,)).fetchone()["n"]
        out.append(f"> Scoped to run {cutoff} (latest complete, unrestricted scan). "
                   f"Excluded {sf:,} files and {sd:,} directories not seen since an earlier run.\n")
    out.append("## Scan scope\n")
    out.append(_table(["Run", "Status", "Started", "Scope", "Files seen", "Cap hit"], [
        [r["id"], r["status"], r["started_at"], describe_dict(json.loads(r["scope_json"])),
         (json.loads(r["stats_json"]).get("files", "") if r["stats_json"] else ""),
         (json.loads(r["stats_json"]).get("truncated", "") if r["stats_json"] else "")]
        for r in runs
    ], right={0, 4}))

    t = db.execute("SELECT COUNT(*) n, COALESCE(SUM(size),0) b, "
                   "SUM(sha256 IS NOT NULL) h, SUM(hash_error IS NOT NULL) he FROM files "
                   "WHERE last_seen_run>=?", (since,)).fetchone()
    nd = db.execute("SELECT COUNT(*) n FROM directories WHERE last_seen_run>=?", (since,)).fetchone()["n"]
    out.append("## Totals\n")
    out.append(_table(["Metric", "Value"], [
        ["Files", f"{t['n']:,}"], ["Directories", f"{nd:,}"], ["Total size", human(t["b"])],
        ["Hashed files", f"{t['h'] or 0:,} ({(t['h'] or 0) * 100 / t['n']:.1f}%)" if t["n"] else "0"],
        ["Hash errors", f"{t['he'] or 0:,}"],
    ], right={1}))

    roll = dir_rollup(cat, since)
    top_level = sorted(((p, v) for p, v in roll.items() if p and "/" not in p), key=lambda x: -x[1][1])
    rootfiles = roll.get("", [0, 0])
    out.append("## Storage by top-level directory\n")
    out.append(_table(["Directory", "Files", "Size", "% of total"], [
        [f"`{p}`", f"{v[0]:,}", human(v[1]), f"{v[1] * 100 / t['b']:.1f}%" if t["b"] else "-"]
        for p, v in top_level[:top]], right={1, 2, 3}))

    cats: Counter = Counter()
    cat_bytes: Counter = Counter()
    ext_stats = []
    for r in db.execute("SELECT ext, COUNT(*) n, SUM(size) b FROM files "
                          "WHERE last_seen_run>=? GROUP BY ext", (since,)):
        c = EXT_CATEGORY.get(r["ext"], "other")
        cats[c] += r["n"]
        cat_bytes[c] += r["b"]
        ext_stats.append((r["ext"] or "(none)", r["n"], r["b"]))
    out.append("## Storage by file type\n")
    out.append(_table(["Category", "Files", "Size"],
                      [[c, f"{cats[c]:,}", human(cat_bytes[c])] for c in sorted(cats, key=lambda c: -cat_bytes[c])],
                      right={1, 2}))
    out.append(f"\nTop extensions by size:\n")
    out.append(_table(["Extension", "Files", "Size"],
                      [[f"`{e}`", f"{n:,}", human(b)] for e, n, b in sorted(ext_stats, key=lambda x: -x[2])[:top]],
                      right={1, 2}))

    out.append("## Age distribution (by modified time)\n")
    buckets = [[label, 0, 0] for label, _ in AGE_BUCKETS]
    for r in db.execute("SELECT mtime_ns, size FROM files WHERE last_seen_run>=?", (since,)):
        age = (now - r["mtime_ns"] / 1e9) / YEAR_S
        for i, (_, limit) in enumerate(AGE_BUCKETS):
            if limit is None or age < limit:
                buckets[i][1] += 1
                buckets[i][2] += r["size"]
                break
    out.append(_table(["Age", "Files", "Size"], [[b[0], f"{b[1]:,}", human(b[2])] for b in buckets], right={1, 2}))

    out.append("## Directory nesting\n")
    row = db.execute("SELECT MAX(depth) m, AVG(depth) a FROM directories WHERE last_seen_run>=?",
                     (since,)).fetchone()
    out.append(f"Maximum depth: **{row['m']}**, average directory depth: **{(row['a'] or 0):.1f}**\n")
    hist = db.execute("SELECT depth, COUNT(*) n FROM directories WHERE last_seen_run>=? "
                      "GROUP BY depth ORDER BY depth", (since,)).fetchall()
    out.append(_table(["Depth", "Directories"], [[r["depth"], f"{r['n']:,}"] for r in hist], right={0, 1}))
    deep = db.execute("SELECT path, depth FROM directories WHERE last_seen_run>=? "
                      "ORDER BY depth DESC, path LIMIT 5", (since,)).fetchall()
    out.append("Deepest directories:\n")
    out.append(_table(["Depth", "Path"], [[r["depth"], f"`{r['path']}`"] for r in deep], right={0}))

    out.append("## Largest directory collections\n")
    by_size = sorted(((p, v) for p, v in roll.items() if p), key=lambda x: -x[1][1])[:top]
    out.append(_table(["Directory (recursive)", "Files", "Size"],
                      [[f"`{p}`", f"{v[0]:,}", human(v[1])] for p, v in by_size], right={1, 2}))
    leaf = [r for r in db.execute("SELECT dir_path, COUNT(*) n, SUM(size) b FROM files WHERE last_seen_run>=? "
                                  "GROUP BY dir_path ORDER BY n DESC LIMIT ?", (since, top))]
    out.append("Directories with the most files directly inside:\n")
    out.append(_table(["Directory", "Files", "Size"],
                      [[f"`{r['dir_path'] or '/'}`", f"{r['n']:,}", human(r["b"])] for r in leaf], right={1, 2}))

    out.append("## Candidate historical computer backups\n")
    out.append("_Heuristic: backup-like names plus operating-system folder layouts. Candidates need human review._\n")
    cands = backup_candidates(cat, since=since)[:top]
    out.append(_table(["Directory", "Score", "Files", "Size", "Why"],
                      [[f"`{c['path']}`", c["score"], f"{c['files']:,}", human(c["bytes"]), "; ".join(c["reasons"])]
                       for c in cands], right={1, 2, 3}))

    out.append("## Exact duplicates\n")
    out.append(duplicates_section(cat, top, since))

    e = db.execute("SELECT stage, COUNT(*) n FROM errors GROUP BY stage").fetchall()
    out.append("## Errors\n")
    if e:
        out.append(_table(["Stage", "Count"], [[r["stage"], r["n"]] for r in e], right={1}))
        recent = db.execute("SELECT path,stage,message FROM errors ORDER BY id DESC LIMIT 10").fetchall()
        out.append(_table(["Path", "Stage", "Message"], [[f"`{r['path'] or '/'}`", r["stage"], r["message"]] for r in recent]))
    else:
        out.append("_no errors recorded_\n")
    return "\n".join(out)


def duplicates_section(cat: Catalog, top: int, since: int = 0) -> str:
    db = cat.db
    cov = db.execute("SELECT COUNT(*) n, SUM(sha256 IS NOT NULL) h FROM files "
                    "WHERE size>0 AND last_seen_run>=?", (since,)).fetchone()
    if not cov["n"] or not cov["h"]:
        return "_No hashes yet. Run `archivist hash` (or scan without `--no-hash`)._\n"
    groups = db.execute(
        "SELECT sha256, size, COUNT(*) n FROM files "
        "WHERE sha256 IS NOT NULL AND size>0 AND last_seen_run>=? "
        "GROUP BY sha256, size HAVING n>1 ORDER BY (n-1)*size DESC", (since,)
    ).fetchall()
    redundant = sum(g["n"] - 1 for g in groups)
    wasted = sum((g["n"] - 1) * g["size"] for g in groups)
    s = (f"Hash coverage: {cov['h']:,} of {cov['n']:,} non-empty files "
         f"({cov['h'] * 100 / cov['n']:.1f}%)"
         + ("; **results are incomplete until hashing finishes**" if cov["h"] < cov["n"] else "") + "\n\n")
    s += _table(["Metric", "Value"], [
        ["Duplicate groups", f"{len(groups):,}"], ["Redundant copies", f"{redundant:,}"],
        ["Reclaimable space", human(wasted)]], right={1})
    rows = []
    for g in groups[:top]:
        paths = [r["path"] for r in db.execute(
            "SELECT path FROM files WHERE sha256=? AND size=? AND last_seen_run>=? ORDER BY path LIMIT 3",
            (g["sha256"], g["size"], since))]
        more = f" (+{g['n'] - 3} more)" if g["n"] > 3 else ""
        rows.append([g["n"], human(g["size"]), human((g["n"] - 1) * g["size"]),
                     "<br>".join(f"`{p}`" for p in paths) + more])
    s += "\nLargest duplicate groups:\n\n" + _table(["Copies", "Each", "Wasted", "Paths"], rows, right={0, 1, 2})
    return s
