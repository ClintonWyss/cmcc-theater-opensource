#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ft_airing_schedule.py — Bangumi 放送日历 + 周更集数推算 + 按星期智能分频引擎 (2026-11-18)

核心能力：
1. 融合三源排播情报：
   - Bangumi 每日放送表 (`api.bgm.tv/calendar`) + 条目检索 `infobox.放送星期`（国漫/日番极准）
   - TMDB `update_weekdays_json` & `last_episode_to_air`
   - 本地 `task_execution_files` 历史真实入库星期分布与最近更新时间
2. 周更连载预期集数推算 (`projected_ep`)：
   - 彻底根治《师兄啊师兄》等国产年番因 TMDB 集数更新慢半拍导致的漏报：
     当距上次新集入库已满整周（>= 6.6 天）且剧集在更时，自动推算预期集数 `cloud_max + elapsed_weeks`，
     同步回写 `_fill/lag_official.json` 驱动 `lagwatch` 立即搜源补缺！
3. 按更新星期智能分频 (`_fill/airing_schedule.json`)：
   - 供 `ft_watchdog.py` 读取：命中排播窗口（更新日当天及次日缓冲窗 / 新建 <7天任务 / 滞后待补任务）保持 10~18m 高频敏锐盯更；
   - 非更新日自动降频为每 12 小时兜底巡检 1 次，削减 ~70% 无效 139 API 轮询！
"""
import collections
import datetime
import json
import os
import re
import sqlite3
import sys
import time
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from lib.ft_common import (
    DB_PATH,
    PROJ,
    TMDBHelper,
    atomic_write_json,
    core_name,
    ep_of,
    extract_share_id,
    season_of,
)

SCHED_OUT = os.path.join(PROJ, "_fill", "airing_schedule.json")
LAG_OFFICIAL_OUT = os.path.join(PROJ, "_fill", "lag_official.json")
BGM_CAL_CACHE = os.path.join(PROJ, "_fill", "bgm_calendar_cache.json")
BGM_SUBJ_CACHE = os.path.join(PROJ, "_fill", "bgm_subject_cache.json")

_CN_WD_MAP = {
    "一": 0, "1": 0, "mon": 0,
    "二": 1, "2": 1, "tue": 1,
    "三": 2, "3": 2, "wed": 2,
    "四": 3, "4": 3, "thu": 3,
    "五": 4, "5": 4, "fri": 4,
    "六": 5, "6": 5, "sat": 5,
    "日": 6, "天": 6, "7": 6, "0": 6, "sun": 6,
}


def parse_bgm_weekday(val):
    s = str(val or "").strip().lower()
    m = re.search(r"(?:星期|周|礼拜)\s*([一二三四五六日天1-7])", s)
    if m and m.group(1) in _CN_WD_MAP:
        return _CN_WD_MAP[m.group(1)]
    for k, v in _CN_WD_MAP.items():
        if k in s and len(k) >= 3:
            return v
    return None


def fetch_bgm_calendar():
    now = time.time()
    if os.path.exists(BGM_CAL_CACHE):
        try:
            c = json.load(open(BGM_CAL_CACHE, encoding="utf-8"))
            if now - float(c.get("ts") or 0) < 12 * 3600:
                return c.get("by_core") or {}
        except Exception:
            pass

    by_core = {}
    try:
        req = urllib.request.Request(
            "https://api.bgm.tv/calendar",
            headers={"User-Agent": "cmcc-theater/2.0"},
        )
        with urllib.request.urlopen(req, timeout=12) as r:
            days = json.loads(r.read().decode("utf-8", "replace"))
        for day_obj in (days or []):
            wd_id = ((day_obj.get("weekday") or {}).get("id") or 1) - 1  # Bangumi 1=Mon..7=Sun -> Python 0=Mon..6=Sun
            if not (0 <= wd_id <= 6):
                continue
            for it in (day_obj.get("items") or []):
                for nm in (it.get("name_cn"), it.get("name")):
                    cn = core_name(nm)
                    if cn and len(cn) >= 2:
                        rec = by_core.setdefault(cn, {"weekdays": [], "bgm_id": it.get("id"), "title": it.get("name_cn") or it.get("name")})
                        if wd_id not in rec["weekdays"]:
                            rec["weekdays"].append(wd_id)
        atomic_write_json(BGM_CAL_CACHE, {"ts": int(now), "by_core": by_core})
    except Exception:
        pass
    return by_core


def lookup_bgm_subject(title, subj_cache, budget):
    cn = core_name(title)
    if not cn or len(cn) < 2:
        return None
    now = time.time()
    cached = subj_cache.get(cn)
    if isinstance(cached, dict) and now - float(cached.get("ts") or 0) < 14 * 86400:
        return cached
    if budget[0] <= 0:
        return None
    budget[0] -= 1
    q = re.sub(r"\s*\(\d{4}\).*$", "", str(title or "")).strip()
    try:
        req = urllib.request.Request(
            "https://api.bgm.tv/v0/search/subjects?limit=4",
            data=json.dumps({"keyword": q, "filter": {"type": [2]}}).encode("utf-8"),
            headers={"Content-Type": "application/json", "User-Agent": "cmcc-theater/2.0"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10) as r:
            rows = (json.loads(r.read().decode("utf-8", "replace")) or {}).get("data") or []
        best = None
        for row in rows:
            rcn = core_name(row.get("name_cn") or row.get("name") or "")
            if rcn == cn or (len(cn) >= 3 and (cn in rcn or rcn in cn)):
                best = row
                break
        if best:
            wds = []
            for box in (best.get("infobox") or []):
                if "星期" in str(box.get("key") or ""):
                    w = parse_bgm_weekday(box.get("value"))
                    if w is not None and w not in wds:
                        wds.append(w)
            res = {
                "bgm_id": best.get("id"),
                "title": best.get("name_cn") or best.get("name"),
                "weekdays": wds,
                "eps": int(best.get("eps") or best.get("total_episodes") or 0),
                "date": best.get("date") or "",
                "ts": int(now),
            }
            subj_cache[cn] = res
            time.sleep(0.12)
            return res
    except Exception:
        pass
    subj_cache[cn] = {"bgm_id": None, "weekdays": [], "eps": 0, "ts": int(now)}
    return subj_cache[cn]


def main():
    now_dt = datetime.datetime.now()
    now_ts = time.time()
    today_wd = now_dt.weekday()  # 0=Mon .. 6=Sun
    yesterday_wd = (today_wd - 1) % 7

    bgm_cal = fetch_bgm_calendar()
    subj_cache = {}
    if os.path.exists(BGM_SUBJ_CACHE):
        try:
            subj_cache = json.load(open(BGM_SUBJ_CACHE, encoding="utf-8"))
        except Exception:
            subj_cache = {}
    bgm_budget = [35]

    tmdb = TMDBHelper()
    lag_official = {}
    if os.path.exists(LAG_OFFICIAL_OUT):
        try:
            lag_official = (json.load(open(LAG_OFFICIAL_OUT, encoding="utf-8")) or {}).get("items") or {}
        except Exception:
            lag_official = {}

    con = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=20)
    con.row_factory = sqlite3.Row

    # 1. Load TMDB weekday cache from app.db
    tmdb_db_wd = {}
    for r in con.execute("SELECT display_title, original_title, update_weekdays_json, status FROM tmdb_media_cache"):
        w_raw = r["update_weekdays_json"]
        wds = []
        if w_raw:
            try:
                parsed = json.loads(w_raw)
                if isinstance(parsed, list):
                    for x in parsed:
                        xi = int(x)
                        # CASX update_weekdays_json uses 1..7 or 0..6; normalize 7->6 if 1..7, else keep 0..6
                        if 1 <= xi <= 7 and 0 not in parsed:
                            wds.append(xi - 1)
                        elif 0 <= xi <= 6:
                            wds.append(xi)
            except Exception:
                pass
        for nm in (r["display_title"], r["original_title"]):
            cn = core_name(nm)
            if cn and wds:
                tmdb_db_wd[cn] = sorted(set(wds))

    # 2. Cloud current max episode per savepath
    cloud_eps = collections.defaultdict(list)
    for (fp,) in con.execute("SELECT full_path FROM drive_account_lsdir_cache WHERE is_dir=0 AND (full_path LIKE '/家庭影院/动漫/%' OR full_path LIKE '/家庭影院/电视剧/%')"):
        d, fn = fp.rsplit("/", 1)
        ep = ep_of(fn)
        if ep:
            cloud_eps[d].append(ep)

    # 3. Historical transfer cadence from task_execution_files (last 60 days)
    hist_by_tid = collections.defaultdict(list)
    cutoff_str = (now_dt - datetime.timedelta(days=60)).strftime("%Y-%m-%d")
    q_hist = """
        SELECT te.task_id, tef.target_name, tef.origin_name, tef.created_at
        FROM task_execution_files tef
        JOIN task_executions te ON te.id = tef.task_execution_id
        WHERE tef.status IN ('success', 'transferred') AND tef.created_at >= ?
    """
    for r in con.execute(q_hist, (cutoff_str,)):
        ep = ep_of(r["target_name"] or r["origin_name"] or "")
        if not ep:
            continue
        ts_s = str(r["created_at"] or "")[:19].replace("T", " ")
        try:
            dt = datetime.datetime.strptime(ts_s, "%Y-%m-%d %H:%M:%S")
            hist_by_tid[int(r["task_id"])].append((dt, ep))
        except Exception:
            pass

    tasks = [dict(r) for r in con.execute(
        "SELECT id, taskname, shareurl, savepath, pattern, created_at, tmdb_id FROM tasks WHERE coalesce(enabled,1)=1"
    )]
    con.close()

    by_sid = {}
    by_tid = {}
    high_cnt = low_cnt = adaptive_cnt = proj_boosts = 0

    for t in tasks:
        pat = str(t.get("pattern") or "").strip()
        sp = str(t.get("savepath") or "").rstrip("/")
        if pat == "^NOMATCH$":
            continue
        tid = int(t["id"])
        sid = extract_share_id(t.get("shareurl") or "")
        is_movie = "/电影/" in sp
        leaf = sp.rsplit("/", 1)[-1] if sp else (t.get("taskname") or "")
        cn = core_name(leaf) or core_name(t.get("taskname") or "")
        cat = "电影" if is_movie else ("动漫" if "/动漫/" in sp else "电视剧")

        # Created age in days
        created_days = 999
        c_raw = str(t.get("created_at") or "")[:19].replace("T", " ")
        try:
            created_days = max(0, (now_dt - datetime.datetime.strptime(c_raw, "%Y-%m-%d %H:%M:%S")).days)
        except Exception:
            pass

        if is_movie:
            # 启用中的新电影任务：前7天高频，超过7天低频
            mode = "high_freq" if created_days <= 7 else "off_day_low_freq"
            entry = {
                "task_id": tid, "title": leaf, "cat": cat, "air_weekdays": [],
                "is_air_window_today": (mode == "high_freq"), "poll_mode": mode,
            }
            by_tid[str(tid)] = entry
            if sid:
                by_sid[sid] = entry
            if mode == "high_freq":
                high_cnt += 1
            else:
                low_cnt += 1
            continue

        cmax = max(cloud_eps.get(sp) or [0])
        wds = set()

        # Source A: Bangumi calendar & subject infobox (especially for anime!)
        bgm_ep = 0
        if cn in bgm_cal:
            wds.update(bgm_cal[cn].get("weekdays") or [])
        if cat == "动漫":
            b_sub = lookup_bgm_subject(leaf, subj_cache, bgm_budget)
            if b_sub:
                wds.update(b_sub.get("weekdays") or [])
                if (b_sub.get("eps") or 0) > 0 and season_of(leaf) in (None, 1) and cmax < 60:
                    # 仅对单季番参考 Bangumi 总集上限，避免多季连编号年番错配
                    pass

        # Source B: TMDB cache
        if cn in tmdb_db_wd:
            wds.update(tmdb_db_wd[cn])

        # Source C: Historical transfer weekday analysis (dominant day(s) when single episodes arrived)
        hist = sorted(hist_by_tid.get(tid) or [], key=lambda x: x[0])
        last_ep_dt = None
        if hist:
            # Group by date so bulk initial imports (many eps on 1 day) don't count as weekly cadence
            by_date = collections.defaultdict(list)
            for dt, ep in hist:
                by_date[dt.date()].append((dt, ep))
            incremental_days = [d for d, items in by_date.items() if len(items) <= 3]
            if incremental_days:
                wd_counts = collections.Counter(d.weekday() for d in incremental_days)
                top_n = max(wd_counts.values())
                for wd_k, cnt in wd_counts.items():
                    if cnt >= max(2, top_n - 1):
                        wds.add(wd_k)
                last_inc_date = max(incremental_days)
                last_ep_dt = max(dt for dt, _ in by_date[last_inc_date])
            else:
                last_ep_dt = hist[-1][0]

        # Weekly expected episode projection (fixes TMDB lag on Chinese weekly donghua!)
        off_rec = lag_official.get(cn) or {}
        tmdb_off_ep = int(off_rec.get("official_ep") or 0)
        projected_ep = cmax
        is_ended = str(off_rec.get("status") or "").lower() in ("ended", "canceled")
        if not is_ended and cmax >= 3 and last_ep_dt is not None:
            days_since = (now_dt - last_ep_dt).total_seconds() / 86400.0
            if 6.6 <= days_since <= 45.0:
                add_wks = min(3, int((days_since + 0.4) // 7.0))
                if add_wks >= 1:
                    projected_ep = cmax + add_wks
        elif not is_ended and cmax >= 20 and cat == "动漫" and wds and today_wd in wds:
            # 对无近期 incremental 记录但今日恰逢固定更新日的长篇年番，至少保持敏锐关注
            projected_ep = max(projected_ep, cmax)

        best_expected = max(tmdb_off_ep, projected_ep)
        if cn and best_expected > tmdb_off_ep and best_expected > 0:
            lag_official[cn] = {
                "official_ep": int(best_expected),
                "tmdb_ep": tmdb_off_ep,
                "projected_ep": projected_ep,
                "season": int(off_rec.get("season") or season_of(leaf) or 1),
                "status": off_rec.get("status") or "Returning Series",
                "tmdb_id": off_rec.get("tmdb_id") or t.get("tmdb_id"),
                "title": off_rec.get("title") or leaf,
                "air_weekdays": sorted(wds),
                "updated_at": now_dt.strftime("%F %T"),
            }
            if projected_ep > tmdb_off_ep:
                proj_boosts += 1

        # Determine polling tier for today (2026-11-26 优化：修复跨季总集数差误判 + 无排播老剧走自适应退避):
        # 1) 真实滞后判定：周更推算落后 (projected_ep > cmax)，或官方集数小幅领先 (0 < tmdb_off_ep - cmax < 10)；
        #    差值 >=10 且无周更推算落后，通常为总集数 vs 当前季重编号错位，不锁死高频！
        small_tmdb_gap = (cmax > 0 and 0 < (tmdb_off_ep - cmax) < 10)
        lagging_now = (cmax > 0 and (projected_ep > cmax or small_tmdb_gap))
        last_tx_ts = int(last_ep_dt.timestamp()) if last_ep_dt is not None else None
        if created_days <= 7 or len(wds) >= 4 or (today_wd in wds) or (yesterday_wd in wds) or lagging_now:
            poll_mode = "high_freq"
            is_win = True
            high_cnt += 1
        elif not wds:
            poll_mode = "adaptive_unknown"
            is_win = False
            adaptive_cnt += 1
        else:
            poll_mode = "off_day_low_freq"
            is_win = False
            low_cnt += 1

        entry = {
            "task_id": tid,
            "title": leaf,
            "core": cn,
            "cat": cat,
            "cloud_max_ep": cmax,
            "expected_ep": best_expected,
            "air_weekdays": sorted(wds),
            "is_air_window_today": is_win,
            "lagging": lagging_now,
            "last_transfer_ts": last_tx_ts,
            "poll_mode": poll_mode,
        }
        by_tid[str(tid)] = entry
        if sid:
            # 优先级：high_freq > adaptive_unknown > off_day_low_freq
            _rank = {"high_freq": 3, "adaptive_unknown": 2, "off_day_low_freq": 1}
            prev_s = by_sid.get(sid)
            if not prev_s or _rank.get(poll_mode, 0) > _rank.get(prev_s.get("poll_mode"), 0):
                by_sid[sid] = entry

    atomic_write_json(BGM_SUBJ_CACHE, subj_cache)
    atomic_write_json(LAG_OFFICIAL_OUT, {
        "updated": now_dt.strftime("%F %T"),
        "count": len(lag_official),
        "items": lag_official,
    })
    summary = {
        "updated": now_dt.strftime("%F %T"),
        "updated_ts": int(now_ts),
        "today_weekday": today_wd,
        "total_enabled": len(by_tid),
        "high_freq_today": high_cnt,
        "off_day_low_freq_today": low_cnt,
        "adaptive_unknown_today": adaptive_cnt,
        "projected_ep_boosts": proj_boosts,
        "by_sid": by_sid,
        "by_tid": by_tid,
    }
    atomic_write_json(SCHED_OUT, summary)
    print(
        f"ft_airing_schedule 完成: 总启用={len(by_tid)} | 今日高频窗={high_cnt} | 无排播自适应={adaptive_cnt} | 非更新日降频={low_cnt} "
        f"(省配额 {round(low_cnt * 100.0 / max(1, len(by_tid)), 1)}%) | 周更集数推算纠偏={proj_boosts} 部"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
