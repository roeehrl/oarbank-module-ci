"""Keeps a node's CI data from growing without bound, so leftovers of old jobs never fail later ones.

Every job cleans up after itself (the runner's `finally`, see runner.py and executors.py). What outlives a job on
purpose is the module's per-node data: the build caches (`cache/<name>`) and the git mirrors (`mirrors/*.git`). The
janitor bounds them. It runs at the start of every job, at most once an hour per node, and:

- deletes mirrors no job has fetched for `mirror_keep_days`;
- deletes whole cache entries, least recently used first, while the caches are over `cache_max_gb` or the disk has
  less than `min_free_gb` free;
- deletes stray lock and temp files older than a day.

It never touches anything while another job on the node is using the data: each job holds a shared lock on
`<data>/.inuse` for as long as it runs, and the janitor only works when it can take that lock exclusively (without
waiting). A job that starts while the janitor works waits for it (a few seconds, at most `BUDGET_S`).
"""
from __future__ import annotations

import fcntl
import json
import os
import shutil
import time
from contextlib import contextmanager
from pathlib import Path

EVERY_S = 3600
BUDGET_S = 120                      # the janitor stops (and resumes next time) after this long
STRAY_S = 86400
DEFAULTS = {"cache_max_gb": 40.0, "mirror_keep_days": 30, "min_free_gb": 30.0}
STAMP = ".janitor.json"


def limits(settings: dict) -> dict:
    out = dict(DEFAULTS)
    for k in DEFAULTS:
        v = settings.get(k)
        if isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0:
            out[k] = v
    return out


@contextmanager
def in_use(data: Path):
    """Held by every job for its whole run: the janitor leaves the data alone while any job holds it."""
    data.mkdir(parents=True, exist_ok=True)
    f = open(data / ".inuse", "a+")
    try:
        fcntl.flock(f, fcntl.LOCK_SH)
        yield
    finally:
        try:
            fcntl.flock(f, fcntl.LOCK_UN)
        finally:
            f.close()


def _size(p: Path) -> int:
    total = 0
    try:
        if p.is_symlink() or p.is_file():
            return p.lstat().st_size
        for root, _dirs, files in os.walk(p, onerror=lambda e: None):
            for n in files:
                try:
                    total += os.lstat(os.path.join(root, n)).st_size
                except OSError:
                    pass
    except OSError:
        pass
    return total


def _used(p: Path) -> float:
    """When a job last used this entry: the newest mtime among it and its direct children (cheap, and what a fetch or
    a cache write touches)."""
    newest = 0.0
    try:
        newest = p.lstat().st_mtime
        if p.is_dir() and not p.is_symlink():
            with os.scandir(p) as it:
                for e in it:
                    try:
                        newest = max(newest, e.stat(follow_symlinks=False).st_mtime)
                    except OSError:
                        pass
    except OSError:
        pass
    return newest


def _remove(p: Path) -> bool:
    try:
        if p.is_dir() and not p.is_symlink():
            shutil.rmtree(p, onerror=_force)
        else:
            p.unlink()
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return not p.exists() and not p.is_symlink()


def _force(func, path, _exc):
    """rmtree's error hook: a read-only directory (git objects, cargo sources) stops deletion; make it writable."""
    try:
        os.chmod(os.path.dirname(path) or ".", 0o700)
        if os.path.isdir(path) and not os.path.islink(path):
            os.chmod(path, 0o700)
        func(path)
    except OSError:
        pass


def _free_gb(p: Path) -> float:
    try:
        st = os.statvfs(p)
        return st.f_bavail * st.f_frsize / 1e9
    except OSError:
        return float("inf")


def sweep(data: Path, settings: dict, now: float | None = None, force: bool = False) -> dict | None:
    """Bound the node's CI data. Returns what it did, or None when it skipped (ran recently, or data is in use)."""
    now = time.time() if now is None else now
    data.mkdir(parents=True, exist_ok=True)
    stamp = data / STAMP
    try:
        last = json.loads(stamp.read_text()).get("at", 0)
    except (OSError, ValueError, AttributeError):
        last = 0
    if not force and now - float(last or 0) < EVERY_S:
        return None
    f = open(data / ".inuse", "a+")
    try:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return None                                 # a job is running: next time
        report = _sweep(data, limits(settings), now)
        tmp = stamp.with_suffix(".tmp")
        tmp.write_text(json.dumps({"at": now, **report}))
        os.replace(tmp, stamp)
        return report
    finally:
        try:
            fcntl.flock(f, fcntl.LOCK_UN)
        finally:
            f.close()


def _sweep(data: Path, lim: dict, now: float) -> dict:
    deadline = time.monotonic() + BUDGET_S
    removed, failed, freed = [], [], 0
    mirrors, cache = data / "mirrors", data / "cache"

    def drop(p: Path, why: str):
        nonlocal freed
        size = _size(p)
        if _remove(p):
            removed.append(f"{p.relative_to(data)} ({why})")
            freed += size
        else:
            failed.append(str(p.relative_to(data)))

    # 1. stray locks and temp files (a job killed mid-step leaves them)
    for d in (data, mirrors, cache):
        if not d.is_dir():
            continue
        for e in d.iterdir():
            if (e.name.endswith((".lock", ".tmp")) or e.name.startswith("tmp")) and now - _used(e) > STRAY_S:
                drop(e, "stray")

    # 2. mirrors nobody fetched lately
    keep_s = float(lim["mirror_keep_days"]) * 86400
    if mirrors.is_dir() and keep_s > 0:
        for m in mirrors.iterdir():
            if time.monotonic() > deadline:
                break
            if m.is_dir() and now - _used(m) > keep_s:
                drop(m, f"unused {int((now - _used(m)) // 86400)} days")

    # 3. caches over budget, or the disk short: least recently used first
    max_b = float(lim["cache_max_gb"]) * 1e9
    entries = []
    if cache.is_dir():
        for e in cache.iterdir():
            if time.monotonic() > deadline:
                break
            if e.name.startswith("."):
                continue
            entries.append([_used(e), e, _size(e)])
    entries.sort(key=lambda x: x[0])
    total = sum(x[2] for x in entries)
    for used, e, size in entries:
        if time.monotonic() > deadline:
            break
        short = _free_gb(data) < float(lim["min_free_gb"])
        if total <= max_b and not short:
            break
        drop(e, "disk short" if short and total <= max_b else "over the cache budget")
        total -= size
    return {"removed": removed, "failed": failed, "freed_gb": round(freed / 1e9, 2),
            "cache_gb": round(max(total, 0) / 1e9, 2), "free_gb": round(min(_free_gb(data), 1e9), 1)}


def status(data: Path) -> dict:
    try:
        return json.loads((data / STAMP).read_text())
    except (OSError, ValueError):
        return {}
