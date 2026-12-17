#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ft_stale_audit.py v2 —— 追更「静默断更」审计 (2026-11-18 Phase-2.1 升级)
修复与增强：
1. 统一接入 `CasxClient` + `OpenListClient`，消灭裸 `/api/auth/login` 导致的 `refresh_tokens` 泄漏；
2. 修复 SQLite `datetime('now','-7 days')` UTC 与东八区 `started_at` 时区错位，并豁免已设集数下限白名单/防回弹门禁的等待新集任务；
3. 统一复用 `ft_common.ep_of` 解析集号（消除目录名/特殊命名的集号分叉）。
输出：`_fill/stale_audit.json`（healthcheck 第 24 项读取）；有异常退出码 2。
"""
import collections
import datetime
import json
import os
import re
import sqlite3
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from lib.ft_preview_cache import cached_preview
from lib.ft_safety import mutation_lock
from lib.ft_common import (
    CasxClient,
    DB_PATH,
    DeadShareCache,
    OpenListClient,
    PROJ,
    VIDEO_EXTS,
    atomic_write_json,
    ep_of,
    is_permanent_ban_text,
)

OUT = os.path.join(PROJ, "_fill", "stale_audit.json")
TRANSIENT_STATE = os.path.join(PROJ, "_fill", "stale_audit_transient.json")
TRANSIENT_PROMOTE_SEC = 7200
CASX = CasxClient()
OL = OpenListClient()


def classify_stale_err(err):
    """区分永久死链(permanent)与 139 限流/瞬断错误(transient)。"""
    txt = str(err or "")
    if is_permanent_ban_text(txt):
        return "permanent"
    low = txt.lower()
    if (
        any(k in txt for k in ("远程服务器操作失败", "9596", "超出系统限制", "HTTP502", "HTTP503", "HTTP504"))
        or ("timeout" in low)
        or ("timed out" in low)
    ):
        return "transient"
    return "permanent"


def epmax(names):
    eps = []
    vcount = 0
    for n in names or []:
        if not str(n).lower().endswith(VIDEO_EXTS + (".strm",)):
            continue
        vcount += 1
        e = ep_of(n)
        if e is not None and 0 < e < 4000:
            eps.append(e)
    return (max(eps) if eps else None), vcount, set(eps)


class CloudListing(list):
    """List-compatible result carrying collection completeness."""
    def __init__(self):
        super().__init__()
        self.errors = []

    @property
    def complete(self):
        return not self.errors


def cloud_list(savepath, maxpages=6):
    out = CloudListing()

    def walk(p, depth):
        received = 0
        for page in range(1, maxpages + 1):
            try:
                response = OL.fs_list(p, page=page, per_page=500, refresh=False)
                if not isinstance(response, dict) or response.get("code") != 200:
                    raise ValueError("listing unsuccessful")
                d = response.get("data")
                if not isinstance(d, dict) or not isinstance(d.get("content"), list):
                    raise ValueError("invalid listing body")
                cs = d["content"]
                total = int(d["total"]) if d.get("total") is not None else None
                for c in cs:
                    if not isinstance(c, dict) or not c.get("name"):
                        raise ValueError("invalid listing entry")
                    if c.get("is_dir"):
                        if depth < 3:
                            walk(p + "/" + c["name"], depth + 1)
                        else:
                            out.errors.append("depth_limit")
                    else:
                        out.append(c["name"])
                received += len(cs)
                if total is not None:
                    if received >= total:
                        return
                    if not cs:
                        raise ValueError("incomplete listing page")
                elif len(cs) < 500:
                    return
            except Exception as exc:
                out.errors.append("cloud_list:" + type(exc).__name__)
                return
        out.errors.append("page_limit")

    walk("/139" + savepath, 0)
    return out


def src_list(url):
    st, r = cached_preview(CASX, url, ttl=2700, timeout=60)
    if st != 200 or not isinstance(r, dict):
        if not is_permanent_ban_text(r):
            time.sleep(1.5)
            st, r = cached_preview(CASX, url, ttl=2700, timeout=60, use_cache=False)
        if st != 200 or not isinstance(r, dict):
            return None, f"HTTP{st} {str(r)[:120]}"
    items = r.get("items") or []

    def _isdir(x):
        return bool(x.get("is_dir") or x.get("dir") or x.get("isdir"))

    names = [it["name"] for it in items if it.get("name") and not _isdir(it)]
    dirs = [it for it in items if _isdir(it)]
    if dirs and len(items) <= 3:
        for it in dirs[:3]:
            st2, r2 = cached_preview(CASX, url, pdir_fid=it["fid"], ttl=2700, timeout=60)
            if st2 == 200 and isinstance(r2, dict):
                names += [x["name"] for x in (r2.get("items") or []) if x.get("name") and not _isdir(x)]
            else:
                return None, "source_child_listing_failed"
    return names, None


def audit_bytes():
    try:
        with open(OUT, "rb") as stream:
            return stream.read()
    except FileNotFoundError:
        return None


def publish_report(report, before):
    # A targeted review can finish while this broad collection is in flight.
    # Never overwrite that newer report with a previously collected snapshot.
    with mutation_lock():
        if audit_bytes() != before:
            raise RuntimeError("stale audit changed during collection; retry")
        atomic_write_json(OUT, report)


def _main_collect():
    before = audit_bytes()
    scope = "all"
    limit = 0
    args = sys.argv[1:]
    for i, a in enumerate(args):
        if a == "--scope" and i + 1 < len(args):
            scope = args[i + 1]
        if a == "--limit" and i + 1 < len(args):
            limit = int(args[i + 1])

    con = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=30)
    con.row_factory = sqlite3.Row

    report = {
        "ts": time.strftime("%FT%T"),
        "scope": scope,
        "complete": True,
        "status": "complete",
        "unknown": [],
        "unscanned_count": 0,
        "silent": [],
        "enabled_gap": [],
        "zombie_gap": [],
        "zombie_empty": [],
        "src_dead_enabled": [],
        "src_transient_err": [],
        "counts": {},
    }

    silent_wl = set()
    wl_path = os.path.join(PROJ, "_fill", "silent_whitelist.txt")
    if os.path.exists(wl_path):
        with open(wl_path, encoding="utf-8") as _wl_f:
            _wl_lines = _wl_f.readlines()
        for ln in _wl_lines:
            ln = ln.split("#")[0].strip()
            if ln.isdigit():
                silent_wl.add(int(ln))

    # A 静默 0/0（采用东八区 ISO8601 时间边界，且豁免有意排除历史集等待新集的负向前瞻门禁）
    if scope in ("all", "enabled", "silent"):
        cutoff_7d = (datetime.datetime.now() - datetime.timedelta(days=7)).isoformat()
        q = """
        SELECT t.id, t.taskname, t.savepath, t.pattern, COUNT(*) n, MAX(e.started_at) last
        FROM task_executions e JOIN tasks t ON t.id=e.task_id
        WHERE t.enabled=1 AND e.started_at >= ?
          AND e.result_json LIKE '%"transferred": 0%' AND e.result_json LIKE '%"skipped": 0%'
        GROUP BY t.id HAVING COUNT(*) >= 2 ORDER BY n DESC
        """
        for r in con.execute(q, (cutoff_7d,)):
            if r["id"] in silent_wl:
                continue
            pat = str(r["pattern"] or "")
            # 若 pattern 为 build_ep_floor_guard / 缺集精准白名单（含集数排他门禁），仅当源真有新集时由 B 类检出
            pstrip = re.sub(r"^\(\?[a-z]+\)", "", pat.lstrip())
            if pstrip.startswith("^(?!") and ("S\\d{1,2}E0*" in pat or "第\\s*0*(" in pat or "0*(?:" in pat):
                continue
            report["silent"].append({
                "id": r["id"], "name": r["taskname"], "savepath": r["savepath"],
                "count": r["n"], "last": str(r["last"]),
            })

    dead_cache = DeadShareCache()
    now_ts = int(time.time())
    transient_map = {}
    if os.path.exists(TRANSIENT_STATE):
        try:
            with open(TRANSIENT_STATE, encoding="utf-8") as _tf:
                _td = json.load(_tf)
            if isinstance(_td, dict):
                transient_map = _td
        except Exception:
            transient_map = {}
    prior_dead_ts = {}
    if os.path.exists(OUT):
        try:
            with open(OUT, encoding="utf-8") as _of:
                _old = json.load(_of)
            _old_epoch = int(time.mktime(time.strptime(_old.get("ts") or "", "%Y-%m-%dT%H:%M:%S")))
            for _od in (_old.get("src_dead_enabled") or []):
                if isinstance(_od, dict) and _od.get("id") and _od.get("shareurl"):
                    prior_dead_ts[str(_od["id"])] = (str(_od["shareurl"]), _old_epoch)
        except Exception:
            pass

    # B 启用目录源-云端缺口
    if scope in ("all", "enabled"):
        rows = con.execute("SELECT id,taskname,savepath,shareurl,pattern FROM tasks WHERE enabled=1 ORDER BY id").fetchall()
        by = collections.OrderedDict()
        for r in rows:
            by.setdefault(r["savepath"], []).append(dict(r))
        items = list(by.items())
        if limit and len(items) > limit:
            report["unscanned_count"] += len(items) - limit
            report["unknown"].append({"reason": "enabled_limit"})
            items = items[:limit]
        for i, (sp, tasks) in enumerate(items):
            if CASX.cb.is_open():
                report["unscanned_count"] += len(items) - i
                report["unknown"].append({"reason": "enabled_circuit_breaker"})
                break
            t = tasks[0]
            tid_s = str(t["id"])
            url_s = str(t.get("shareurl") or "")
            sn, err = src_list(t["shareurl"]) if t["shareurl"] else (None, "no url")
            if err:
                # Only an explicit permanent-ban response is a complete finding;
                # other source failures cannot establish that no gap exists.
                if not is_permanent_ban_text(err):
                    report["unknown"].append({"id": t["id"], "sp": sp, "reason": "source_unavailable"})
                ekind = classify_stale_err(err)
                if ekind == "transient" or err == "source_child_listing_failed":
                    prev_t = transient_map.get(tid_s) if isinstance(transient_map.get(tid_s), dict) else None
                    if prev_t and prev_t.get("shareurl") == url_s:
                        first_ts = int(prev_t.get("first_ts") or now_ts)
                        cnt = int(prev_t.get("count") or 0) + 1
                    elif tid_s in prior_dead_ts and prior_dead_ts[tid_s][0] == url_s:
                        first_ts = int(prior_dead_ts[tid_s][1])
                        cnt = 2
                    else:
                        first_ts = now_ts
                        cnt = 1
                    transient_map[tid_s] = {
                        "shareurl": url_s,
                        "first_ts": first_ts,
                        "last_ts": now_ts,
                        "count": cnt,
                        "err": err[:120],
                    }
                    if ("超出系统限制" in err) and cnt >= 2 and (now_ts - first_ts) >= TRANSIENT_PROMOTE_SEC:
                        report["src_dead_enabled"].append({
                            "id": t["id"], "name": t["taskname"], "sp": sp, "shareurl": t["shareurl"],
                            "err": err[:120], "persistent_quota_expired": True,
                        })
                    else:
                        report["src_transient_err"].append({
                            "id": t["id"], "name": t["taskname"], "sp": sp, "shareurl": t["shareurl"],
                            "err": err[:120], "count": cnt,
                        })
                    continue
                if t.get("shareurl"):
                    dead_cache.mark_if_permanent_dead(t["shareurl"], err)
                report["src_dead_enabled"].append({"id": t["id"], "name": t["taskname"], "sp": sp, "shareurl": t["shareurl"], "err": err[:120]})
                continue
            transient_map.pop(tid_s, None)
            smax, scount, _sset = epmax(sn)
            cn = cloud_list(sp)
            if not getattr(cn, "complete", True):
                report["unknown"].append({"id": t["id"], "sp": sp, "reason": "cloud_incomplete",
                                          "errors": cn.errors})
                continue
            cmax, ccount, cset = epmax(cn)
            if smax and not cmax:
                report["enabled_gap"].append({"id": t["id"], "name": t["taskname"], "sp": sp,
                                              "src_max": smax, "cloud_max": cmax,
                                              "src_files": scount, "cloud_files": ccount})
            elif smax and cmax:
                if smax in cset or smax <= cmax:
                    pass
                elif scount and ccount >= scount and smax > cmax * 3:
                    pass
                else:
                    report["enabled_gap"].append({
                        "id": t["id"], "name": t["taskname"], "sp": sp,
                        "src_max": smax, "cloud_max": cmax,
                        "src_files": scount, "cloud_files": ccount,
                    })
            if i % 25 == 0:
                print("  B %d/%d" % (i, len(items)), flush=True)
            time.sleep(0.15)

    # C 僵尸目录
    if scope in ("all", "zombie"):
        done_re = re.compile(r"集全|全集|\b\d{1,3}\s*全\b|全\s*\d+\s*集|完结|已完结|第[一二三四五六七八九十\d]+季.*全")
        rows = con.execute("SELECT id,taskname,savepath,shareurl,enabled,pattern FROM tasks").fetchall()
        by = collections.defaultdict(lambda: {"n": 0, "en": 0, "ids": [], "url": None, "name": None, "tombstone": True})
        for r in rows:
            d = by[r["savepath"] or "(none)"]
            d["n"] += 1
            d["ids"].append(r["id"])
            if r["enabled"]:
                d["en"] += 1
            if str(r["pattern"] or "") != "^NOMATCH$":
                d["tombstone"] = False
            if d["url"] is None:
                d["url"], d["name"] = r["shareurl"], r["taskname"]
        exe = {r["task_id"]: r["m"] for r in con.execute("SELECT task_id, MAX(started_at) m FROM task_executions GROUP BY task_id")}
        cutoff_30d = (datetime.datetime.now() - datetime.timedelta(days=30)).strftime("%Y-%m-%d")
        cands = []
        for sp, d in by.items():
            if d["en"] > 0 or d["tombstone"]:
                continue
            if "/动漫/" not in sp and "/电视剧/" not in sp:
                continue
            if done_re.search(sp):
                continue
            lasts = [exe[i] for i in d["ids"] if i in exe]
            lm = max(lasts) if lasts else None
            if not lm or str(lm) < cutoff_30d:
                continue
            cands.append({"sp": sp, "name": d["name"], "url": d["url"], "last": lm})
        if limit and len(cands) > limit:
            report["unscanned_count"] += len(cands) - limit
            report["unknown"].append({"reason": "zombie_limit"})
            cands = cands[:limit]
        for i, c in enumerate(cands):
            if CASX.cb.is_open():
                report["unscanned_count"] += len(cands) - i
                report["unknown"].append({"reason": "zombie_circuit_breaker"})
                break
            if not c["url"]:
                report["unknown"].append({"sp": c["sp"], "reason": "no_source_url"})
                continue
            sn, err = src_list(c["url"])
            if err:
                report["unknown"].append({"sp": c["sp"], "reason": "source_unavailable"})
                continue
            smax, scount, _sset = epmax(sn)
            cn = cloud_list(c["sp"])
            if not getattr(cn, "complete", True):
                report["unknown"].append({"sp": c["sp"], "reason": "cloud_incomplete", "errors": cn.errors})
                continue
            cmax, ccount, cset = epmax(cn)
            if smax and cmax:
                if smax in cset or smax <= cmax or (scount and ccount >= scount and smax > cmax * 3):
                    continue
                if smax > cmax:
                    report["zombie_gap"].append({
                        "sp": c["sp"], "name": c["name"], "src_max": smax, "cloud_max": cmax,
                        "src_files": scount, "cloud_files": ccount, "last_run": str(c["last"]),
                    })
            elif ccount == 0 and scount:
                report["zombie_empty"].append({
                    "sp": c["sp"], "name": c["name"], "src_files": scount, "last_run": str(c["last"]),
                })
            if i % 20 == 0:
                print("  C %d/%d" % (i, len(cands)), flush=True)
            time.sleep(0.15)

    con.close()
    report["complete"] = not report["unknown"]
    report["status"] = "complete" if report["complete"] else "incomplete"
    previous = json.loads(before) if before else {}
    # Incomplete collection cannot retract a known alert. Also retain categories
    # outside the requested scope; they have not been rechecked by this run.
    groups = {"silent": "silent", "enabled_gap": "enabled", "src_dead_enabled": "enabled",
              "src_transient_err": "enabled", "zombie_gap": "zombie", "zombie_empty": "zombie"}
    for key, group in groups.items():
        if not report["complete"] or scope not in ("all", group):
            def identity(item):
                # Attempt timestamps and elapsed hours change; the task is still one alert.
                for field in ("id", "tid", "sp", "savepath"):
                    if item.get(field) is not None:
                        return (field, str(item[field]))
                return ("row", json.dumps(item, sort_keys=True, ensure_ascii=False))
            seen = {identity(x) for x in report[key]}
            promoted = {identity(x) for x in report["src_dead_enabled"]} if key == "src_transient_err" else set()
            for item in previous.get(key) or []:
                marker = identity(item)
                if marker not in seen and marker not in promoted:
                    report[key].append(item)
                    seen.add(marker)
    report["counts"] = {
        "silent": len(report["silent"]),
        "enabled_gap": len(report["enabled_gap"]),
        "zombie_gap": len(report["zombie_gap"]),
        "zombie_empty": len(report["zombie_empty"]),
        "src_dead_enabled": len(report["src_dead_enabled"]),
        "src_transient_err": len(report["src_transient_err"]),
    }
    transient_map = {
        k: v for k, v in transient_map.items()
        if isinstance(v, dict) and (now_ts - int(v.get("last_ts") or 0)) <= 48 * 3600
    }
    atomic_write_json(TRANSIENT_STATE, transient_map)
    dead_cache.save()
    publish_report(report, before)
    print(json.dumps(report["counts"], ensure_ascii=False))
    for k in ("silent", "src_dead_enabled", "enabled_gap", "zombie_gap"):
        for x in report[k][:10]:
            print(k, json.dumps(x, ensure_ascii=False))
    bad = report["counts"]["silent"] + report["counts"]["enabled_gap"] + report["counts"]["src_dead_enabled"]
    return 2 if bad or not report["complete"] else 0


def main():
    before = audit_bytes()
    previous = json.loads(before) if before else {}
    # Durable marker comes before DB/network work: termination at any point
    # leaves an explicitly incomplete report carrying the previous alerts.
    marker = {**previous, "complete": False, "status": "incomplete",
              "attempted_at": time.strftime("%FT%T"),
              "unknown": [{"reason": "collection_in_progress_or_interrupted"}]}
    publish_report(marker, before)
    return _main_collect()


if __name__ == "__main__":
    sys.exit(main())
