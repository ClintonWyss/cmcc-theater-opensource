#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ft_tmdb_sync.py —— 连载剧 TMDB 官方已播集数同步 + 缺失 tmdb_id 回填器 (2026-12-02 并发优化版)

每日并发（默认 4 workers）从 TMDB 拉取在追连载剧的 `last_episode_to_air`（当前已播最新集号）与连载状态，
更新 `_fill/lag_official.json`，并将目录名已带 `{tmdb-ID}` 或 TMDB 精确命中的 `tmdb_id/tmdb_media_type`
经 CASX API `PATCH /tasks/{id}` 安全回填，激活 CASX 原生 `tmdb_cache_scheduler`。
"""
import concurrent.futures
import datetime
import json
import os
import re
import sqlite3
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from lib.ft_common import CasxClient, DB_PATH, PROJ, TMDBHelper, atomic_write_json, core_name, season_of

OUT = os.path.join(PROJ, "_fill", "lag_official.json")
TMDB_TAG_RE = re.compile(r"\{tmdb-(\d+)\}", re.I)


def extract_tmdb_id_from_path(text):
    m = TMDB_TAG_RE.search(str(text or ""))
    return int(m.group(1)) if m else None


def backfill_task_tmdb(casx_client, tid, tmdb_id, media_type="tv"):
    if not tmdb_id or int(tmdb_id) <= 0:
        return False
    try:
        st, _resp = casx_client.request(
            "PATCH",
            f"/tasks/{int(tid)}",
            data={"tmdb_id": int(tmdb_id), "tmdb_media_type": str(media_type or "tv")},
            timeout=15,
        )
        return 200 <= int(st or 0) < 300
    except Exception:
        return False


def main():
    limit = int(sys.argv[sys.argv.index("--limit") + 1]) if "--limit" in sys.argv else 120
    workers = int(sys.argv[sys.argv.index("--workers") + 1]) if "--workers" in sys.argv else 4
    workers = max(1, min(6, workers))
    do_backfill = "--no-backfill" not in sys.argv

    tmdb = TMDBHelper()
    if not tmdb.api_key:
        print("TMDB API key 未配置，跳过")
        return 0

    con = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=20)
    rows = list(con.execute(
        "SELECT id, taskname, savepath, pattern, tmdb_id, tmdb_media_type FROM tasks WHERE enabled=1 AND task_type='drama'"
    ))
    con.close()

    existing = {}
    if os.path.exists(OUT):
        try:
            existing = (json.load(open(OUT, encoding="utf-8")) or {}).get("items") or {}
        except Exception:
            existing = {}

    jobs = []
    backfill_only = []
    seen_cores = set()
    for tid, name, sp, pat, cur_tmdb_id, cur_mtype in rows:
        sp_s = str(sp or "")
        tag_id = extract_tmdb_id_from_path(sp_s)
        if str(pat or "").strip() == "^NOMATCH$" or "/电影/" in sp_s:
            if not cur_tmdb_id and tag_id:
                backfill_only.append((tid, tag_id, "movie" if "/电影/" in sp_s else "tv"))
            continue
        leaf = sp_s.rstrip("/").rsplit("/", 1)[-1] or (name or "")
        cn = core_name(leaf)
        if not cn or (len(cn) < 2 and not tag_id):
            if not cur_tmdb_id and tag_id:
                backfill_only.append((tid, tag_id, "tv"))
            continue
        if cn in seen_cores:
            if not cur_tmdb_id and tag_id:
                backfill_only.append((tid, tag_id, "tv"))
            continue
        seen_cores.add(cn)
        if len(jobs) >= limit:
            if not cur_tmdb_id and tag_id:
                backfill_only.append((tid, tag_id, "tv"))
            continue
        jobs.append((tid, name or "", sp_s, leaf, cn, cur_tmdb_id, cur_mtype))

    def _query_one(job):
        tid, name, sp, leaf, cn, cur_tmdb_id, cur_mtype = job
        task_sn = season_of(leaf + " " + name) or 1
        meta = tmdb.lookup(leaf, prefer_type="tv", ttl_hours=18)
        return (tid, sp, leaf, cn, cur_tmdb_id, cur_mtype, task_sn, meta)

    if workers == 1 or len(jobs) <= 1:
        results = [_query_one(j) for j in jobs]
    else:
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            results = list(pool.map(_query_one, jobs))

    updated = 0
    backfilled = 0
    casx = CasxClient() if do_backfill else None
    now_str = datetime.datetime.now().strftime("%F %T")
    for tid, sp, leaf, cn, cur_tmdb_id, cur_mtype, task_sn, meta in results:
        tag_tmdb = extract_tmdb_id_from_path(sp)
        meta_tmdb = int(meta["tmdb_id"]) if (isinstance(meta, dict) and meta.get("tmdb_id")) else None
        meta_type = (meta.get("media_type") if isinstance(meta, dict) else None) or "tv"
        if isinstance(meta, dict) and meta.get("media_type") == "tv":
            aired_ep = meta.get("aired_ep")
            aired_sn = meta.get("aired_season") or 1
            if aired_ep and aired_sn == task_sn:
                existing[cn] = {
                    "official_ep": int(aired_ep),
                    "season": int(aired_sn),
                    "status": meta.get("status"),
                    "tmdb_id": meta.get("tmdb_id"),
                    "title": meta.get("title"),
                    "updated_at": now_str,
                }
                updated += 1
        if do_backfill and casx and not cur_tmdb_id:
            target_id = tag_tmdb or meta_tmdb
            if target_id and backfill_task_tmdb(casx, tid, target_id, "tv" if tag_tmdb else meta_type):
                backfilled += 1

    if do_backfill and casx and backfill_only:
        for tid, tag_id, mtype in backfill_only:
            if backfill_task_tmdb(casx, tid, tag_id, mtype):
                backfilled += 1

    tmdb.save()
    atomic_write_json(OUT, {
        "updated": now_str,
        "count": len(existing),
        "items": existing,
    })
    print(f"ft_tmdb_sync 完成: 本轮同步 {updated} 部, 回填 tmdb_id {backfilled} 部, 官方口径库共 {len(existing)} 部")
    return 0


if __name__ == "__main__":
    sys.exit(main())
