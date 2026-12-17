#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ft_lagscan.py v2 —— 追更外网滞后扫描（2026-11-18 Phase-2 升级版）
升级：
1. 接入 ft_common.CasxClient（消除裸 login）与统一权威 ep_of（中文集号优先于 SxxExx）
2. 联动 ft_tmdb_sync.py 自动生成的 `_fill/lag_official.json` 官方已播集数口径
3. 发现的 139 候选活链自动归集供换源/补缺器消费
"""
import json
import os
import re
import sqlite3
import sys
import time
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from lib.ft_env import pansou_edge_url as _env_pansou_edge_url, pansou_url as _env_pansou_url
from lib.ft_common import CasxClient, DB_PATH, PROJ, atomic_write_json, core_name, ep_of, is_default_media_guard

PS = _env_pansou_url()
EDGE = _env_pansou_edge_url()
LOG = os.path.join(PROJ, "_fill", "lagscan.log")
REPORT = os.path.join(PROJ, "_fill", "lag_report.json")
STATE = os.path.join(PROJ, "_fill", "lagscan_state.json")
OFFICIAL = os.path.join(PROJ, "_fill", "lag_official.json")
PREMIUM = re.compile(r"(点映|超前|抢先|SVIP|付费|解锁|直通结局)")
BAD_HIT = re.compile(r"(动态漫画|有声书|广播剧|漫画|小说|电子书)")
SERIES = re.compile(r"(更新|更至|首更|第\s*\d+\s*集|年番|连载)")
CLIENT = CasxClient()


def log(m):
    line = "[%s] %s" % (time.strftime("%F %T"), m)
    os.makedirs(os.path.dirname(LOG), exist_ok=True)
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(line + "\n")
    print(line, flush=True)


def note_ep(note):
    mx = None
    for pat in (
        r"更新至\s*第?\s*(\d{1,4})\s*[集话]",
        r"更至\s*第?\s*(\d{1,4})\s*[集话]",
        r"更\s*0*(\d{1,4})\s*集",
        r"第\s*(\d{1,4})\s*[集话]",
        r"S\d+E(\d{1,4})",
    ):
        for m in re.finditer(pat, note or "", re.I):
            v = int(m.group(1))
            if 0 < v < 3000 and v not in (480, 576, 720, 1080, 2160):
                mx = v if mx is None else max(mx, v)
    return mx


def ps_local(kw):
    try:
        with urllib.request.urlopen(PS + "/api/search?kw=" + urllib.parse.quote(kw), timeout=40) as r:
            d = json.loads(r.read().decode("utf-8", "replace"))
        return (d.get("data") or {}).get("merged_by_type") or {}
    except Exception:
        return {}


def ps_edge(kw):
    if not EDGE:
        return {}
    try:
        edge_host = urllib.parse.urlsplit(EDGE).hostname or ""
        headers = {"Host": edge_host} if edge_host else {}
        rq = urllib.request.Request(EDGE + "/api/search?kw=" + urllib.parse.quote(kw), headers=headers)
        with urllib.request.urlopen(rq, timeout=45) as r:
            d = json.loads(r.read().decode("utf-8", "replace"))
        return (d.get("data") or {}).get("merged_by_type") or {}
    except Exception:
        return {}


def main():
    def arg(k, d=None):
        if k in sys.argv:
            i = sys.argv.index(k)
            if i + 1 < len(sys.argv):
                return sys.argv[i + 1]
        return d

    LIMIT = int(arg("--limit", "120"))
    ONLY = arg("--only")
    DRY = "--dry" in sys.argv
    deadline = time.time() + 1400

    official_map = {}
    if os.path.exists(OFFICIAL):
        try:
            official_map = (json.load(open(OFFICIAL, encoding="utf-8")) or {}).get("items") or {}
        except Exception:
            official_map = {}

    st_t, tasks = CLIENT.request("GET", "/tasks")
    if st_t != 200 or not isinstance(tasks, list):
        log(f"读取任务失败: {st_t}")
        return 1

    con = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=30)
    dirs = {}
    for fp, nm in con.execute("SELECT full_path, name FROM drive_account_lsdir_cache WHERE is_dir=0"):
        d = (fp or "").rsplit("/", 1)[0]
        if not d:
            continue
        rec = dirs.setdefault(d, {"n": 0, "max": 0})
        rec["n"] += 1
        e = ep_of(nm)
        if e:
            rec["max"] = max(rec["max"], e)
    con.close()

    cands, seen = [], set()
    for t in tasks:
        if not t.get("enabled"):
            continue
        name = t.get("taskname") or ""
        sp = (t.get("savepath") or "").rstrip("/")
        pat = str(t.get("pattern") or "").strip()
        if name.startswith("br139-") or pat == "^NOMATCH$":
            continue
        if ONLY and str(t.get("id")) != str(ONLY):
            continue
        lib = dirs.get(sp)
        if not lib or lib["max"] <= 0:
            continue
        if re.search(r"(已完结|完结|集全|全集)", name + " " + sp):
            continue
        if not (SERIES.search(name + " " + sp) or (pat and not is_default_media_guard(pat))):
            continue
        cn = core_name(sp.rsplit("/", 1)[-1]) or core_name(name)
        if len(cn) < 2 or cn in seen:
            continue
        seen.add(cn)
        cands.append({
            "id": t["id"], "name": name, "core": cn, "savepath": sp,
            "lib_n": lib["n"], "lib_max": lib["max"],
        })

    st = json.load(open(STATE, encoding="utf-8")) if os.path.exists(STATE) else {}
    done = set(st.get("done") or [])
    fresh = [c for c in cands if c["core"] not in done]
    if not fresh:
        done = set()
        fresh = cands
    batch = fresh[:LIMIT]
    log("候选 %d（未扫 %d，本轮 %d）" % (len(cands), len(fresh), len(batch)))

    rows = []
    for i, c in enumerate(batch):
        if time.time() > deadline:
            break
        ext_max, hits = None, []
        for src, fn in (("local", ps_local), ("edge", ps_edge)):
            m = fn(c["core"])
            for typ, lst in (m or {}).items():
                for it in (lst or [])[:25]:
                    note = it.get("note") or ""
                    if c["core"][:3] not in note.lower() or BAD_HIT.search(note) or PREMIUM.search(note):
                        continue
                    e = note_ep(note)
                    if e is None:
                        continue
                    hits.append({"src": src, "type": typ, "ep": e, "note": note[:80], "url": (it.get("url") or "")[:140]})
                    ext_max = e if ext_max is None else max(ext_max, e)
            time.sleep(0.12)

        off = official_map.get(c["core"]) or official_map.get(c["core"][:4])
        official_ep = (off or {}).get("official_ep")
        need_confirm = False
        if official_ep:
            lag = official_ep - c["lib_max"]
        else:
            raw = (ext_max - c["lib_max"]) if (ext_max and c["lib_max"]) else None
            lag = None
            need_confirm = bool(raw and raw > 0)
        has139 = any(h["type"] == "mobile" and h["ep"] >= (c["lib_max"] + 1) for h in hits)
        c.update({
            "need_confirm": need_confirm,
            "official_ep": official_ep,
            "ext_max": ext_max,
            "lag": lag,
            "has139": has139,
            "hits": sorted(hits, key=lambda h: -(h["ep"] or 0))[:4],
        })
        rows.append(c)
        done.add(c["core"])
        if not DRY:
            st["done"] = sorted(done)
            st["updated"] = time.strftime("%F %T")
            atomic_write_json(STATE, st)

    old = []
    if os.path.exists(REPORT):
        try:
            _o = json.load(open(REPORT, encoding="utf-8"))
            old = (_o.get("all") or []) if isinstance(_o, dict) else (_o or [])
        except Exception:
            old = []
    keep = [r for r in old if r.get("core") not in done]
    allrows = keep + rows
    lags = sorted([r for r in allrows if r.get("lag") and r["lag"] > 0], key=lambda r: -r["lag"])
    pending = [r for r in allrows if r.get("need_confirm")]
    atomic_write_json(REPORT, {
        "generated": time.strftime("%F %T"),
        "scan_count": len(allrows),
        "lag": lags,
        "pending": pending,
        "all": allrows,
    })
    log("确认滞后 %d 个 / 待确认 %d 个；报告 %s" % (len(lags), len(pending), REPORT))
    return 0


if __name__ == "__main__":
    sys.exit(main())
