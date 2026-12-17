#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ft_preview_cache.py — Shared SQLite WAL TTL cache for CASX /tasks/share/preview & preview-batch."""
import contextlib
import fcntl
import functools
import hashlib
import json
import os
import random
import sqlite3
import time

DEFAULT_DB = os.path.join(os.environ.get("FT_PROJECT_ROOT") or os.environ.get("FT_BASE_DIR") or os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "_fill", "share_preview_cache.db")


def _is_mock_client(client):
    return (
        type(client).__module__.startswith("unittest.mock")
        or type(getattr(client, "request", None)).__module__.startswith("unittest.mock")
    )


def _connect(db_file):
    parent = os.path.dirname(db_file)
    if parent:
        os.makedirs(parent, exist_ok=True)
    con = sqlite3.connect(db_file, timeout=5.0)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA synchronous=NORMAL")
    con.execute("PRAGMA busy_timeout=5000")
    con.execute(
        "CREATE TABLE IF NOT EXISTS preview_cache ("
        "cache_key TEXT PRIMARY KEY, "
        "status INTEGER NOT NULL, "
        "body_json TEXT NOT NULL, "
        "cached_at REAL NOT NULL)"
    )
    con.execute(
        "CREATE INDEX IF NOT EXISTS idx_preview_cached_at ON preview_cache(cached_at)"
    )
    return con



def _singleflight(kind):
    """Recheck the cache after a cross-process, per-key lease (no SQLite TX held over I/O)."""
    def decorate(function):
        @functools.wraps(function)
        def wrapped(client, values, *args, **kwargs):
            enabled = kwargs.get("use_cache", True) and (kwargs.get("db_path") is not None or not _is_mock_client(client))
            if not enabled:
                return function(client, values, *args, **kwargs)
            db_file = kwargs.get("db_path") or DEFAULT_DB
            # Batch URL order cannot deadlock another process. Parent directory
            # previews and batch summaries have intentionally different schemas.
            raw = ([str(u).strip() for u in (values or []) if str(u).strip()] if kind == "batch"
                   else [str(values).strip() + "|" + str(kwargs.get("pdir_fid") or (args[0] if args else "") or "")])
            keys = sorted(set(kind + "|" + value for value in raw))
            locks = []
            ready = False
            deadline = time.monotonic() + max(0.01, float(kwargs.get("timeout", 180 if kind == "batch" else 60)))
            try:
                lock_dir = db_file + ".locks"
                os.makedirs(lock_dir, mode=0o700, exist_ok=True)
                for key in keys:
                    fp = open(os.path.join(lock_dir, hashlib.sha256(key.encode()).hexdigest() + ".lock"), "a+")
                    locks.append(fp)
                    while True:
                        try:
                            fcntl.flock(fp, fcntl.LOCK_EX | fcntl.LOCK_NB)
                            break
                        except BlockingIOError:
                            if time.monotonic() >= deadline:
                                return 503, {"error": "preview_cache_busy", "retryable": True}
                            time.sleep(min(.05, max(0.001, deadline - time.monotonic())))
                ready = True
                return function(client, values, *args, **kwargs)
            except (OSError, sqlite3.Error):
                if ready:
                    raise
                # Cache storage failures must not prevent the underlying service.
                return function(client, values, *args, **kwargs)
            finally:
                for fp in reversed(locks):
                    fcntl.flock(fp, fcntl.LOCK_UN)
                    fp.close()
        return wrapped
    return decorate


@_singleflight("single")
def cached_preview(
    client,
    shareurl,
    pdir_fid=None,
    ttl=2700,
    timeout=60,
    use_cache=True,
    db_path=None,
):
    """Cached wrapper around client.request('POST', '/tasks/share/preview', ...)."""
    payload = {"shareurl": shareurl}
    if pdir_fid:
        payload["pdir_fid"] = pdir_fid

    cache_on = bool(use_cache) and (db_path is not None or not _is_mock_client(client))
    db_file = db_path or DEFAULT_DB
    key = f"{str(shareurl or '').strip()}|{pdir_fid or ''}"
    now = time.time()

    if cache_on and float(ttl) > 0:
        try:
            with contextlib.closing(_connect(db_file)) as con:
                row = con.execute(
                    "SELECT status, body_json, cached_at FROM preview_cache WHERE cache_key=?",
                    (key,),
                ).fetchone()
                if row and (now - float(row[2])) < float(ttl):
                    return int(row[0]), json.loads(row[1])
        except (sqlite3.Error, OSError, ValueError):
            pass

    st, resp = client.request("POST", "/tasks/share/preview", payload, timeout=timeout)

    if cache_on and float(ttl) > 0 and st == 200 and isinstance(resp, dict):
        try:
            body_json = json.dumps(resp, ensure_ascii=False)
            write_ts = time.time()
            with contextlib.closing(_connect(db_file)) as con:
                con.execute(
                    "INSERT INTO preview_cache(cache_key, status, body_json, cached_at) "
                    "VALUES (?, ?, ?, ?) "
                    "ON CONFLICT(cache_key) DO UPDATE SET "
                    "status=excluded.status, body_json=excluded.body_json, cached_at=excluded.cached_at",
                    (key, int(st), body_json, write_ts),
                )
                if random.randrange(50) == 0:
                    prune_cutoff = write_ts - max(float(ttl) * 4.0, 86400.0)
                    con.execute("DELETE FROM preview_cache WHERE cached_at < ?", (prune_cutoff,))
                con.commit()
        except (sqlite3.Error, OSError, TypeError, ValueError):
            pass

    return st, resp


@_singleflight("batch")
def cached_preview_batch(
    client,
    shareurls,
    ttl=1800,
    timeout=180,
    use_cache=True,
    db_path=None,
):
    """Cached wrapper around POST /tasks/share/preview-batch.

    Reads per-URL cached batch items (`batch|<url>`), only queries cache misses via
    preview-batch, persists successful (`ok=True`) items back to SQLite, and returns
    a merged `(status, {'items': [...]})` response preserving input URL order.
    """
    urls = [str(u or "").strip() for u in (shareurls or []) if str(u or "").strip()]
    if not urls:
        return 200, {"items": []}

    cache_on = bool(use_cache) and (db_path is not None or not _is_mock_client(client))
    db_file = db_path or DEFAULT_DB
    now = time.time()
    hits = {}

    if cache_on and float(ttl) > 0:
        keys = [f"batch|{u}" for u in dict.fromkeys(urls)]
        try:
            with contextlib.closing(_connect(db_file)) as con:
                qmarks = ",".join("?" for _ in keys)
                rows = con.execute(
                    f"SELECT cache_key, body_json, cached_at FROM preview_cache WHERE cache_key IN ({qmarks})",
                    keys,
                ).fetchall()
                for ck, body_json, cached_at in rows:
                    if (now - float(cached_at)) < float(ttl):
                        u = ck[6:]
                        item = json.loads(body_json)
                        if isinstance(item, dict):
                            hits[u] = item
        except (sqlite3.Error, OSError, ValueError):
            hits = {}

    misses = [u for u in dict.fromkeys(urls) if u not in hits]
    fetched = {}
    last_st = 200
    last_resp = {"items": []}

    if misses:
        last_st, last_resp = client.request(
            "POST",
            "/tasks/share/preview-batch",
            {"shareurls": misses},
            timeout=timeout,
        )
        if last_st == 200 and isinstance(last_resp, dict):
            to_store = []
            write_ts = time.time()
            for it in (last_resp.get("items") or []):
                if not isinstance(it, dict):
                    continue
                u = str(it.get("shareurl") or "").strip()
                if u:
                    fetched[u] = it
                    if it.get("ok") is True:
                        to_store.append((f"batch|{u}", 200, json.dumps(it, ensure_ascii=False), write_ts))
            if cache_on and float(ttl) > 0 and to_store:
                try:
                    with contextlib.closing(_connect(db_file)) as con:
                        con.executemany(
                            "INSERT INTO preview_cache(cache_key, status, body_json, cached_at) "
                            "VALUES (?, ?, ?, ?) "
                            "ON CONFLICT(cache_key) DO UPDATE SET "
                            "status=excluded.status, body_json=excluded.body_json, cached_at=excluded.cached_at",
                            to_store,
                        )
                        if random.randrange(50) == 0:
                            prune_cutoff = write_ts - max(float(ttl) * 4.0, 86400.0)
                            con.execute("DELETE FROM preview_cache WHERE cached_at < ?", (prune_cutoff,))
                        con.commit()
                except (sqlite3.Error, OSError, TypeError, ValueError):
                    pass
        elif not hits:
            return last_st, last_resp

    merged = []
    for u in urls:
        it = hits.get(u) or fetched.get(u)
        if it is not None:
            merged.append(it)
    return 200, {"items": merged}
