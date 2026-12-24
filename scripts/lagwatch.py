#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""追更缺口监控与自愈联动器 v4 (lagwatch.py, 2026-11-18 Phase-2 升级版)
升级：
1. 接入 ft_common.CasxClient / ep_of / CircuitBreaker139 / StandbySourceStore / schedule_tier
2. 深夜休眠窗自动跳过省 139 配额；发现有效 139 分享自动沉淀入热备池
3. 检出实测滞后（measured > cloud_max）时，不再“只出报告不治病”，自动非阻塞拉起 ft_multisrc 定点换源闭环！
"""
import json
import os
import re
import shlex
import sqlite3
import subprocess
import sys
import time
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from lib.ft_preview_cache import cached_preview
from lib.ft_safety import shared_lock_path
from lib.ft_common import (
    CircuitBreaker139,
    CasxClient,
    DB_PATH,
    DeadShareCache,
    PROJ,
    StandbySourceStore,
    atomic_write_json,
    core_name,
    ep_of,
    schedule_tier,
    VIDEO_EXTS,
    is_junk_filename,
)
from lib.ft_env import pansou_url as _env_pansou_url

OUT = os.path.join(PROJ, "_fill", "lagwatch.json")
SCAN_STATE = os.path.join(PROJ, "_fill", "lagwatch_scan_state.json")
AIRING_FILE = os.path.join(PROJ, "_fill", "airing_schedule.json")
PANSOU = _env_pansou_url() + "/api/search?kw="
RES = {"480", "576", "720", "1080", "2160", "4k", "2k", "8k"}
DEEP = "--deep" in sys.argv
QUIET = "--quiet" in sys.argv
FORCE = "--force" in sys.argv
NO_SPAWN = "--no-spawn" in sys.argv

NOTE_PATS = [
    r"(?:更新至|更至|更新|更)\s*第?\s*(\d{1,4})\s*[集话]",
    r"(?:全|共)\s*(\d{1,4})\s*[集话]",
    r"(\d{1,4})\s*集全",
    r"完结.{0,6}?(\d{1,4})\s*集",
]

CLIENT = CasxClient()


_CN_SEASON = {"一": "1", "二": "2", "三": "3", "四": "4", "五": "5", "六": "6", "七": "7", "八": "8", "九": "9", "十": "10"}


def _extract_season_num(s):
    m = re.search(r"第\s*([一二三四五六七八九十]|\d{1,2})\s*季", s or "")
    if m:
        v = m.group(1)
        return _CN_SEASON.get(v, str(int(v)) if v.isdigit() else v)
    m2 = re.search(r"\bS0*(\d{1,2})(?:E\d|\b)", s or "", re.I)
    if m2:
        return str(int(m2.group(1)))
    return None


def series_ok(taskname, text):
    s_txt = _extract_season_num(text)
    if s_txt:
        s_task = _extract_season_num(taskname)
        if s_task != s_txt:
            return False
    if "篇" in (text or "") and "篇" not in (taskname or ""):
        return False
    return True


_JUNK_NOTE = re.compile(r"(有声|广播剧|动态漫画|漫画|小说|电子书|综艺|短剧|预告|花絮|解说|reaction|盘点|单口|团综)")


def _norm_title(s):
    import unicodedata
    return re.sub(r"[^0-9A-Za-z\u4e00-\u9fff]", "", unicodedata.normalize("NFKC", str(s or ""))).lower()


def _note_title_ok(note, core):
    """Require the note's leading title to start with the series core name."""
    line = str(note or "").splitlines()[0]
    s = unicodedata_normalize(line).strip()
    for _ in range(5):
        before = s
        s = re.sub(r"^\s*(?:[\[【（(][^\]】）)]{0,20}[\]】）)]\s*)+", "", s)
        s = re.sub(r"^\s*(?:[📺🗄🎬▶📌🔥✨💡⭐🔗🎭]|[^\w\u4e00-\u9fff])+\s*", "", s)
        s = re.sub(r"^\s*(?:剧集|名称|资源名称|片名|标题|动漫|国剧|电视剧|美剧|日剧|韩剧|港剧|电影)\s*[:：|｜]?\s*", "", s)
        if s == before:
            break
    return bool(core) and _norm_title(s).startswith(_norm_title(core))


def unicodedata_normalize(s):
    import unicodedata
    return unicodedata.normalize("NFKC", str(s or ""))


def scan_share(kw, taskname, dead_cache):
    mx = 0
    try:
        req = urllib.request.Request(PANSOU + urllib.parse.quote(kw), headers={"User-Agent": "CMCC-Theater-Lagwatch/4.1"})
        with urllib.request.urlopen(req, timeout=35) as r:
            d = json.loads(r.read().decode("utf-8", "replace"))
    except Exception:
        return 0, []
    ty_match = re.search(r"(?:19|20)\d{2}", taskname or "")
    ty = int(ty_match.group()) if ty_match else None
    urls = []
    for typ, lst in ((d.get("data") or {}).get("merged_by_type") or {}).items():
        for it in (lst or []):
            note = (it.get("note") or "") + " " + (it.get("title") or "")
            if _JUNK_NOTE.search(note):
                continue
            ny_match = re.search(r"(?:19|20)\d{2}", note)
            ny = int(ny_match.group()) if ny_match else None
            if ty and ny and abs(ty - ny) > 5:
                continue
            if ty and not ny and not re.search(r"第\s*[一二三四五六七八九十\d]+\s*季|\bS0*\d{1,2}E\d", note):
                continue
            if not series_ok(taskname, note) or not _note_title_ok(note, kw):
                continue
            for p in NOTE_PATS:
                for m in re.finditer(p, note):
                    v = int(m.group(1))
                    if str(v) not in RES and 0 < v < 2000:
                        mx = max(mx, v)
            u = it.get("url") or ""
            if "139.com" not in u or dead_cache.is_dead(u):
                continue
            urls.append((u, note[:80]))
    seen, out = set(), []
    for u, nt in urls:
        if u not in seen:
            seen.add(u)
            out.append((u, nt))
    return mx, out[:5]


def deep_max(url, dead_cache):
    """Measure episode-bearing videos recursively; ignore notes and advertisements."""
    from collections import deque
    queue = deque([(url, 0)])
    seen = {url}
    best_ep = best_size = 0
    best_url = url
    calls = 0
    deadline = time.monotonic() + 22
    breaker = CircuitBreaker139()
    while queue and calls < 8 and not breaker.is_open():
        current, depth = queue.popleft()
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        calls += 1
        try:
            status, result = cached_preview(CLIENT, current, ttl=2700, timeout=min(7, remaining))
        except (OSError, ValueError):
            continue
        if status != 200 or not isinstance(result, dict):
            if depth == 0:
                dead_cache.mark_if_permanent_dead(current, result)
            continue
        items = result.get("items") or []
        media = [item for item in items
                 if not (item.get("is_dir") or item.get("dir"))
                 and str(item.get("name") or item.get("file_name") or "").lower().endswith(VIDEO_EXTS)]
        episodes = [(ep_of(item.get("name") or item.get("file_name") or ""), int(item.get("size") or 0))
                    for item in media]
        episodes = [(ep, size) for ep, size in episodes if ep is not None]
        if episodes:
            folder_ep = max(ep for ep, _ in episodes)
            folder_size = sum(size for _, size in episodes)
            if folder_ep > best_ep or (folder_ep == best_ep and folder_size > best_size):
                best_ep, best_size, best_url = folder_ep, folder_size, current
        if episodes or depth >= 4:
            continue
        directories = [item for item in items if (item.get("is_dir") or item.get("dir")) and item.get("fid")]
        directories.sort(key=lambda item: (0 if re.search(r"(?i)(正片|主线|中配|国语|简体|season|s0*3)", str(item.get("name") or "")) else 1,
                                           str(item.get("name") or "")))
        for directory in directories[:8]:
            name = str(directory.get("name") or "")
            if (is_junk_filename(name)
                    or re.search(r"(?i)(浏览器访问|进群|公众号|防失联|使用说明|广告|彩蛋|花絮)", name)):
                continue
            share, _, query = current.partition("?")
            params = dict(urllib.parse.parse_qsl(query))
            params["fid"] = directory["fid"]
            child_url = share + "?" + urllib.parse.urlencode(params)
            if child_url not in seen:
                seen.add(child_url)
                queue.append((child_url, depth + 1))
    return best_ep, best_url, best_size


def main():
    if not FORCE and schedule_tier() == "sleep":
        return 0
    cb = CircuitBreaker139()
    if cb.is_open() and not FORCE:
        return 0

    dead_cache = DeadShareCache()
    standby = StandbySourceStore()

    con = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=20)
    con.row_factory = sqlite3.Row
    cache = {}
    for (p,) in con.execute("SELECT full_path FROM drive_account_lsdir_cache WHERE is_dir=0"):
        if p and "/" in p:
            d, name = p.rsplit("/", 1)
            cache.setdefault(d, []).append(name)
    rows = [dict(r) for r in con.execute("SELECT id, taskname, savepath, pattern, shareurl FROM tasks WHERE coalesce(enabled,1)=1")]
    con.close()

    from lib.ft_common import extract_share_id
    from lib.ft_mount_gate import count_main_episodes
    from lib.ft_guards import api139_budget_level
    groups = {}
    for t in rows:
        if str(t.get("pattern") or "").strip() == "^NOMATCH$" or "/电影/" in str(t.get("savepath") or ""):
            continue
        sp = (t["savepath"] or "").rstrip("/")
        ct = core_name(sp.rsplit("/", 1)[-1]) or core_name(t["taskname"])
        if not ct or len(ct) < 2:
            continue
        ep_stats = count_main_episodes([(sp + "/" + n, n) for n in (cache.get(sp) or [])], dir_hint=sp)
        cmax = ep_stats["effective_cloud"]
        g = groups.setdefault(ct, {"ids": [], "sids": [], "cloud": 0, "cloud_raw_max": 0,
                                   "cloud_unique_eps": 0, "cloud_seasons": 0, "name": t["taskname"], "dirs": []})
        g["ids"].append(t["id"])
        if sp not in g["dirs"]:
            g["dirs"].append(sp)
        sid = extract_share_id(t.get("shareurl") or "")
        if sid and sid not in g["sids"]:
            g["sids"].append(sid)
        if cmax > g["cloud"]:
            g["cloud"] = cmax
            g["cloud_raw_max"] = ep_stats["max_ep"]
            g["cloud_unique_eps"] = ep_stats["unique_main_eps"]
            g["cloud_seasons"] = ep_stats["season_count"]
            g["name"] = t["taskname"]

    official_map = {}
    off_file = os.path.join(PROJ, "_fill", "lag_official.json")
    if os.path.exists(off_file):
        try:
            official_map = (json.load(open(off_file, encoding="utf-8")) or {}).get("items") or {}
        except Exception:
            official_map = {}

    now_ts = time.time()
    try:
        scan_st = json.load(open(SCAN_STATE, encoding="utf-8")) if os.path.exists(SCAN_STATE) else {}
    except Exception:
        scan_st = {}
    try:
        prev_out = json.load(open(OUT, encoding="utf-8")) if os.path.exists(OUT) else {}
        prev_lag_by_core = {str(x.get("core") or ""): x for x in (prev_out.get("lag") or []) if isinstance(x, dict)}
    except Exception:
        prev_lag_by_core = {}
    airing_by_sid = {}
    if os.path.exists(AIRING_FILE):
        try:
            ad = json.load(open(AIRING_FILE, encoding="utf-8"))
            if now_ts - float(ad.get("updated_ts") or 0) < 48 * 3600:
                airing_by_sid = ad.get("by_sid") or {}
        except Exception:
            pass

    blvl = api139_budget_level()
    deep_cap = 10**6 if FORCE else (5 if blvl == "over" else (15 if blvl == "tight" else 35))
    deep_used = 0
    skipped_sched = 0
    lag = []
    checked = 0
    for ct, g in groups.items():
        if cb.is_open() and not FORCE:
            break
        cmax = g["cloud"]
        if not cmax:
            continue
        prev_lag = prev_lag_by_core.get(ct)
        if not FORCE and prev_lag is None:
            modes = [(airing_by_sid.get(s) or {}).get("poll_mode") or "high_freq" for s in g.get("sids") or []]
            if modes and all(m == "off_day_low_freq" for m in modes):
                min_gap = 12 * 3600
            elif modes and all(m == "adaptive_unknown" for m in modes):
                min_gap = 6 * 3600
            else:
                min_gap = 0
            last_t = float(scan_st.get(ct) or 0)
            if min_gap > 0 and 0 <= (now_ts - last_t) < min_gap:
                skipped_sched += 1
                continue
        checked += 1
        scan_st[ct] = int(now_ts)
        off_ep = int((official_map.get(ct) or {}).get("official_ep") or 0)
        nnote, url_notes = scan_share(ct, g["name"], dead_cache)
        # Bangumi + 周更周期推算兜底：即使分享说明未标最新集数，只要预期已更 (off_ep > cmax) 且有候选链，照样深入验盘！
        if nnote <= cmax and (off_ep <= cmax or not url_notes):
            continue
        measured = 0
        if DEEP:
            if deep_used >= deep_cap:
                if prev_lag and int(prev_lag.get("web") or 0) > cmax:
                    lag.append(dict(prev_lag, cloud=cmax, gap=int(prev_lag["web"]) - cmax))
                continue
            deep_used += 1
            for u, nt in url_notes:
                m_ep, r_url, tot_b = deep_max(u, dead_cache)
                if m_ep > 0:
                    standby.record(ct, r_url, videos=m_ep, total_bytes=tot_b, note=nt)
                measured = max(measured, m_ep)
        else:
            measured = nnote
        # 外部多网盘标注也可触发滞后（即使当前没有 139 候选链，避免“无 139 源即静默”）
        measured = max(measured, nnote)
        if measured > cmax:
            lag.append({
                "id": g["ids"][0],
                "ids": g["ids"],
                "name": g["name"],
                "core": ct,
                "cloud": cmax,
                "web": measured,
                "note": nnote,
                "gap": measured - cmax,
            })
        time.sleep(0.25)

    dead_cache.save()
    standby.save()
    atomic_write_json(SCAN_STATE, {k: v for k, v in scan_st.items() if k in groups})
    lag.sort(key=lambda x: -x["gap"])
    atomic_write_json(OUT, {
        "ts": time.strftime("%F %T"),
        "checked": checked,
        "skipped_sched": skipped_sched,
        "deep_used": deep_used,
        "budget_level": blvl,
        "lag": lag,
    })

    if not QUIET:
        print("检查 %d | 滞后 %d" % (checked, len(lag)))
        for x in lag:
            print("  #%-5s %-26s 云端%-4s 实测%-4s（note %s）差%d" % (
                x["id"], x["name"][:26], x["cloud"], x["web"], x["note"], x["gap"]
            ))

    # 闭环自愈：检出真实 139 滞后源时，按需异步唤醒 ft_multisrc（--no-spawn 时交给独立 ft_job cron，不偷跑黑盒进程）
    if lag and DEEP and not NO_SPAWN:
        target_id = lag[0]["id"]
        subprocess.Popen(
            [
                "bash", "-c",
                f"flock -n {shlex.quote(shared_lock_path('ft_multisrc.lock'))} python3 -u {PROJ}/scripts/ft_multisrc.py --apply --force --only {target_id} "
                f">> {PROJ}/_fill/multisrc_cron.log 2>&1",
            ],
            start_new_session=True,
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
