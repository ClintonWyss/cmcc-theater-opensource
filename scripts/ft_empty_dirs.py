#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ft_empty_dirs.py v2 —— 空目录保守清理 (2026-11-18 Phase-2.1 升级，复用 OpenListClient)
清理后同步抹除 `drive_account_lsdir_cache` 对应旧行，防止残留空目录缓存。
"""
import argparse
import datetime
import json
import os
import sqlite3
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from lib.ft_common import DB_PATH, OpenListClient, PROJ, atomic_write_json

LOG = os.path.join(PROJ, "_fill", "empty_dirs.log")
REPORT = os.path.join(PROJ, "_fill", "empty_dirs_report.json")
TOP = {"/家庭影院", "/家庭影院/动漫", "/家庭影院/电影", "/家庭影院/电视剧", "/家庭影院/纪录片", "/家庭影院/纪录片(华语)"}


def log(msg):
    line = "[%s] %s" % (datetime.datetime.now().strftime("%F %T"), msg)
    try:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass
    print(line, flush=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--limit", type=int, default=20)
    a = ap.parse_args()

    con = sqlite3.connect("file:%s?mode=ro" % DB_PATH, uri=True, timeout=30)
    con.row_factory = sqlite3.Row
    dirs = {r["full_path"] for r in con.execute("SELECT full_path FROM drive_account_lsdir_cache WHERE is_dir=1")}
    files = {r["full_path"] for r in con.execute("SELECT full_path FROM drive_account_lsdir_cache WHERE is_dir=0")}
    fparent = {f.rsplit("/", 1)[0] for f in files}
    enabled = [dict(r) for r in con.execute("SELECT id,taskname,savepath FROM tasks WHERE enabled=1")]
    con.close()

    leaf_empty = [
        d for d in dirs
        if d not in TOP and d not in fparent and not any(o != d and o.startswith(d + "/") for o in dirs)
    ]

    ph = set()
    try:
        pl = json.load(open(os.path.join(PROJ, "placeholder_list.json"), encoding="utf-8"))
        for e in pl.get("items", []):
            d = (e.get("dir") or "").rstrip("/")
            strm_prefix = os.path.join(PROJ, "strm")
            if d.startswith(strm_prefix):
                d = "/家庭影院" + d[len(strm_prefix):]
            ph.add(d)
    except Exception:
        pass

    ol = OpenListClient()
    deleted, skipped, checked = [], [], 0
    for d in sorted(leaf_empty)[: a.limit]:
        checked += 1
        if d in ph:
            skipped.append({"dir": d, "why": "占位目标"})
            continue
        if any((t["savepath"] or "").rstrip("/") == d or (t["savepath"] or "").startswith(d + "/") for t in enabled):
            skipped.append({"dir": d, "why": "有启用任务指向"})
            continue
        cloud = "/139" + d
        try:
            r = ol.fs_list(cloud, page=1, per_page=50, refresh=True)
        except Exception as e:
            skipped.append({"dir": d, "why": "列目录异常 %s" % type(e).__name__})
            continue
        if r.get("code") != 200:
            skipped.append({"dir": d, "why": "云端不存在或不可读"})
            continue
        content = (r.get("data") or {}).get("content") or []
        if content:
            skipped.append({"dir": d, "why": "实时非空 %d 项" % len(content)})
            continue
        if not a.apply:
            deleted.append({"dir": d, "dry": True})
            continue
        parent, name = cloud.rsplit("/", 1)
        rr = ol.fs_remove(parent, [name])
        ok = False
        if rr.get("code") == 200:
            chk = ol.fs_list(parent, page=1, per_page=500, refresh=True)
            names = [i["name"] for i in (chk.get("data") or {}).get("content") or []]
            ok = name not in names
            if ok:
                try:
                    from lib.ft_guards import purge_lsdir_cache_rows
                    purge_lsdir_cache_rows(d, db_path=DB_PATH)
                except Exception:
                    pass
        deleted.append({"dir": d, "ok": ok})
        log("删除空目录 %s -> %s" % (d, "ok" if ok else rr.get("code")))

    atomic_write_json(REPORT, {"ts": time.strftime("%FT%T"), "checked": checked, "deleted": deleted, "skipped": skipped})
    log("empty_dirs: 检查 %d，删除 %d，跳过 %d%s" % (checked, len(deleted), len(skipped), "" if a.apply else " [dry]"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
