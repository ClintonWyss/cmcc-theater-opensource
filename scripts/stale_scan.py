#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""stale_scan.py v2 —— 全网进度对照 / 同剧拆目录 / 畸形文件名快速扫描 (2026-11-18 Phase-2.1 升级)
优化与修复：
1. 废除逐任务 `OpenList fs/list(refresh=True)` + `sleep(0.8)` 的慢速阻塞查询（原耗时 5~7 分钟且打击 139 接口），
   改为直接读取刚刷新完的 SQLite `drive_account_lsdir_cache`（耗时降至 <25 秒，0 次 139 API 消耗，0 令牌泄漏）；
2. 统一复用 `ft_common.ep_of` 与 `edition_key`（避免不同季被误报为 SPLIT）；
3. PanSou 接口统一经 `ft_env.pansou_url()`（`FT_PANSOU_URL`）读取。
输出：`_fill/stale_scan.json`
"""
import collections
import fcntl
import json
import os
import re
import sqlite3
import sys
import time
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from lib.ft_common import DB_PATH, PROJ, VIDEO_EXTS, atomic_write_json, core_name, edition_key, ep_of
from lib.ft_preview_cache import cached_preview
from lib.ft_env import pansou_url as _env_pansou_url

OUT = os.path.join(PROJ, "_fill", "stale_scan.json")
PANSOU = _env_pansou_url()
CACHE = os.path.join(PROJ, "_fill", "stale_search_cache.json")


NEWS_URLS = {}


def news_max(kw, timeout=6):
    """PanSou 结果 note 里标称的最大集号。

    只认标题里确实包含该剧核心名的条目：PanSou 关键词是模糊匹配，会把同搜索里的
    其他剧一起返回（"咒术回战" 首条是「李熊猫 全18集」→ 误报 web_max=18，实测源侧
    只有 12 集）。核心名不命中就整条丢弃，宁可不判也不误报滞后。

    同时把「标称集数最大的那条 URL」记进 NEWS_URLS[kw]，供 share_max() 实测复核。
    """
    mx = 0
    try:
        url = PANSOU + "/api/search?kw=" + urllib.parse.quote(kw) + "&cloud_types=mobile"
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            d = json.load(resp)
        for k in ("mobile", "other"):
            for it in (d.get("data") or {}).get("merged_by_type", {}).get(k) or []:
                if "yun.139.com" not in (it.get("url") or ""):
                    continue
                note = (it.get("note") or "") + " " + (it.get("title") or "")
                if kw not in note:
                    continue
                for m in re.finditer(r"(?:更新至|更新|更至|全)\s*第?\s*(\d{1,4})\s*(?:集|话|話)", note):
                    v = int(m.group(1))
                    if 0 < v <= 1500 and v > mx:
                        mx = v
                        NEWS_URLS[kw] = it.get("url")
    except Exception:
        return None
    return mx


def share_max(url, timeout=30, max_depth=2):
    """预览候选分享，实测其递归最大集号；用于复核初筛命中的滞后候选。

    标题里的「全N集」经常虚标（真相捕捉 第三季 标「全6集」，preview 下钻只有
    E01-E04），只凭标题会把假缺口写进巡检。仅对 stale 候选调用，代价可控。
    """
    if not url:
        return None
    try:
        from lib.ft_common import CasxClient
        client = CasxClient()
    except Exception:
        return None
    best = [0]

    def walk(fid=None, depth=0):
        st, r = cached_preview(client, url, pdir_fid=fid or None, ttl=2700, timeout=timeout)
        items = (r or {}).get("items") or [] if st == 200 else []
        dirs = []
        for it in items:
            if it.get("dir") or it.get("is_dir"):
                dirs.append(it)
            else:
                e = ep_of(it.get("name") or "")
                if e:
                    best[0] = max(best[0], e)
        if depth < max_depth:
            for d in dirs[:3]:
                if d.get("fid"):
                    walk(d["fid"], depth + 1)

    try:
        walk()
    except Exception:
        return None
    return best[0] or None


def scan(budget=900):
    deadline = time.monotonic() + budget
    try:
        with open(CACHE, encoding="utf-8") as _cf:
            previous = json.load(_cf)
    except (OSError, ValueError):
        previous = {}
    search_cache = previous.get("items") or {}
    con = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=30)
    con.row_factory = sqlite3.Row
    rows = [
        dict(r)
        for r in con.execute("SELECT id,taskname,savepath,shareurl,pattern FROM tasks WHERE COALESCE(enabled,1)=1")
    ]
    cache_files = collections.defaultdict(list)
    for fp, nm in con.execute("SELECT full_path, name FROM drive_account_lsdir_cache WHERE is_dir=0 AND full_path LIKE '/家庭影院/%'"):
        d = fp.rsplit("/", 1)[0]
        cache_files[d].append(nm)
    con.close()

    report = {"stale": [], "split": [], "blindname": [], "checked": 0, "ts": time.strftime("%F %T"), "pending": [], "title_only": [], "budget_exhausted": False}
    by_ek = collections.defaultdict(list)
    news_cache = {}

    # 聚合同一剧集所有目录的最大集号（防副目录误报滞后）
    ek_cloud_max = collections.defaultdict(int)
    for d, names in cache_files.items():
        parts = d.strip("/").split("/")
        if len(parts) >= 3 and parts[1] in ("电视剧", "动漫"):
            ek = edition_key(parts[2])
            if ek:
                ceps = [e for e in (ep_of(n) for n in names if str(n).lower().endswith(VIDEO_EXTS)) if e]
                if ceps:
                    ek_cloud_max[ek] = max(ek_cloud_max[ek], max(ceps))

    after = int(previous.get("cursor") or 0)
    rows.sort(key=lambda t: (t["id"] <= after, t["id"]))
    cursor = after
    for t in rows:
        sp = (t["savepath"] or "").rstrip("/")
        if "/电视剧/" not in sp and "/动漫/" not in sp:
            continue
        ct = core_name(t["taskname"]) or core_name(sp.rsplit("/", 1)[-1])
        ek = edition_key(sp.rsplit("/", 1)[-1]) or edition_key(t["taskname"])
        if not ct or len(ct) < 2:
            continue
        report["checked"] += 1
        by_ek[ek].append(t)

        # 收集 savepath 下（含子目录）的所有文件
        items = list(cache_files.get(sp, []))
        prefix = sp + "/"
        for d, ns in cache_files.items():
            if d.startswith(prefix):
                items.extend(ns)

        vids = [n for n in items if str(n).lower().endswith(VIDEO_EXTS)]
        ceps = [e for e in (ep_of(n) for n in vids) if e]
        cmax = max(ek_cloud_max.get(ek, 0), max(ceps) if ceps else 0)

        bad = [n for n in items if re.match(r"^第集|^第\s*集", n) or "\x01" in n]
        if bad:
            report["blindname"].append({"id": t["id"], "name": t["taskname"], "path": sp, "files": bad[:3]})

        if ct not in news_cache:
            cache = search_cache.get(ct) or {}
            # 负结果也给短 TTL：否则超时项每轮都重跑，永远 pending 且把预算吃光。
            # 只有「值得怀疑」（标称集数 > 云端集数）的条目才需要 url 做实测复核；
            # 其余复用缓存即可。否则每次升级缓存结构都会触发全量重搜（130 个 × 15s）。
            _ttl = 24*3600 if cache.get("max") is not None else 2*3600
            _need_url = (cache.get("max") or 0) > (cmax or 0)
            _fresh = "max" in cache and (cache.get("url") or not _need_url) and \
                     (time.time() - float(cache.get("ts") or 0) < _ttl)
            if _fresh:
                news_cache[ct] = cache.get("max")
            elif time.monotonic() < deadline-1:
                # 6s 对慢关键词容易超时，导致该条目永远 pending、
                # 缓存永不落盘、complete 永远 False。放宽到 15s 并用剩余预算封顶。
                value = news_max(ct, timeout=max(1.0, min(15, deadline-time.monotonic())))
                news_cache[ct] = value
                cursor = t["id"]
                search_cache[ct] = {"max": value, "ts": int(time.time()), "url": NEWS_URLS.get(ct)}
            else:
                news_cache[ct] = None
            cache = search_cache.get(ct) or {}
        nm = news_cache[ct]
        if nm is None:
            report["pending"].append({"id": t["id"], "core": ct})
        if nm and cmax and nm > cmax and nm <= cmax * 3:
            # 标题只是线索，必须实测候选分享：虚标「全N集」会把不存在的缺口写进巡检。
            # URL 可能来自本轮搜索（NEWS_URLS）或缓存（cache["url"]）。
            cand_url = NEWS_URLS.get(ct) or cache.get("url")
            real = share_max(cand_url) if (cand_url and time.monotonic() < deadline - 2) else None
            if real and real > cmax:
                report["stale"].append({
                    "id": t["id"], "name": t["taskname"], "core": ct,
                    "cloud_max": cmax, "web_max": nm, "src_max": real, "path": sp,
                })
            else:
                report["title_only"].append({
                    "id": t["id"], "name": t["taskname"], "core": ct,
                    "cloud_max": cmax, "web_max": nm, "src_max": real,
                })

    for ek, lst in by_ek.items():
        distinct_paths = sorted(set((x["savepath"] or "").rstrip("/") for x in lst))
        if len(distinct_paths) > 1:
            report["split"].append({
                "core": ek,
                "tasks": [{"id": x["id"], "name": x["taskname"], "path": x["savepath"]} for x in lst],
            })

    report["complete"] = not report["pending"]
    report["budget_exhausted"] = bool(report["pending"]) and time.monotonic() >= deadline - 1
    # complete 只表示本轮把所有任务扫完了，不表示全都核实过；pending 是「本轮没轮到/超时未查」。
    report["coverage_ok"] = report["complete"]
    atomic_write_json(CACHE, {"cursor": cursor, "items": search_cache})
    atomic_write_json(OUT, report)
    print("检查 %d 个启用剧集任务 | STALE %d | SPLIT %d | BLINDNAME %d | 待核实 %d" % (
        report["checked"], len(report["stale"]), len(report["split"]), len(report["blindname"]), len(report["pending"])
    ))
    return 2 if report["pending"] else 0


def main():
    budget = 900
    for i, a in enumerate(sys.argv[1:]):
        if a == "--budget" and i + 2 <= len(sys.argv[1:]):
            budget = int(sys.argv[i + 2])
    with open(os.path.join(PROJ, "_fill", "stale_scan.lock"), "a+") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("全网进度轮检正在运行")
            return 75
        return scan(budget)


if __name__ == "__main__":
    sys.exit(main())
