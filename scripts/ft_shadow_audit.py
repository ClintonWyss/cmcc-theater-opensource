#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ft_shadow_audit.py v2 —— 占位影子与未声明孤儿审计 (2026-11-18 Phase-2.1 升级)
统一复用 `ft_common.ep_of` / `edition_key` / `atomic_write_json`，修复：
1. 集号解析与 `ft_healthcheck.py` 完全对齐（支持 `SGZ.34.4K.iso`、`【tvzongheba】E03.mkv`、中文集号优先）；
2. 用 `edition_key(d)` 替代粗糙最长中文子串，避免跨季（第一季 vs 第二季）或衍生剧场版误配成同剧影子。
用法: python3 scripts/ft_shadow_audit.py [--no-live]
输出: _fill/shadow_report.json；退出码 0=干净 2=有影子/未声明孤儿
"""
import collections
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from lib.ft_common import PROJ, atomic_write_json, edition_key, ep_of
from lib.ft_common import season_of
from lib.ft_safety import probe_link, snapshot_guard

STRM = os.path.join(PROJ, "strm")
SNAP_PATH = os.path.join(PROJ, "_fill", "sizes139.json")
OUT = os.path.join(PROJ, "_fill", "shadow_report.json")
LIVE = "--no-live" not in sys.argv


def cloud_path_of(url):
    u = url.strip()
    p = urllib.parse.urlsplit(u).path
    p = urllib.parse.unquote(p)
    if "/dl/auto/" in p:
        p = p.split("/dl/auto/", 1)[1]
    p = "/" + p.lstrip("/")
    if not p.startswith("/家庭影院"):
        p = "/家庭影院" + p
    return p


def probe(u):
    return probe_link(u, timeout=10, local=True)


def main():
    fresh, reason, _meta = snapshot_guard(SNAP_PATH)
    if not fresh:
        print("审计暂缓：" + reason)
        return 1
    snap = json.load(open(SNAP_PATH, encoding="utf-8"))
    plist = json.load(open(os.path.join(PROJ, "placeholder_list.json"), encoding="utf-8")).get("items", [])
    declared = set()
    for it in plist:
        d = (it.get("dir") or "").rstrip("/")
        for e in (it.get("eps") or []):
            declared.add((d, int(e)))

    dead = []
    alive_index = collections.defaultdict(set)
    total = 0
    for root, _dirs, files in os.walk(STRM):
        for f in files:
            if not f.endswith(".strm"):
                continue
            total += 1
            fp = os.path.join(root, f)
            try:
                url = open(fp, encoding="utf-8").read().strip()
            except Exception:
                continue
            cp = cloud_path_of(url)
            d = os.path.basename(root)
            e = ep_of(f) or ep_of(cp)
            key = edition_key(d) or d
            if cp in snap:
                if e is not None:
                    alive_index[(key, season_of(f, root), e)].add((d, f))
            else:
                dead.append({"strm": fp, "cloud": cp, "dir": d, "ep": e,
                             "season": season_of(f, root), "show": key, "url": url})

    print("strm total", total, "dead(candidate)", len(dead))

    shadow, orphan, expected, unknown = [], [], [], []
    for idx, it in enumerate(dead):
        it["declared"] = (os.path.dirname(it["strm"]).rstrip("/"), it["ep"]) in declared
        sib = alive_index.get((it["show"], it["season"], it["ep"]))
        sib = [x for x in (sib or set()) if x[0] != it["dir"]]
        if it["declared"] and not sib:
            it["class"] = "expected_future"
            expected.append(it)
            continue
        if LIVE:
            if idx > 0 and idx % 40 == 0:
                time.sleep(0.5)
            it["live"] = probe(it["url"])
            if it["live"] in (302, 206, 200):
                it["class"] = "snapshot_stale"
                if it["ep"] is not None:
                    alive_index[(it["show"], it["season"], it["ep"])].add((it["dir"], os.path.basename(it["strm"])))
                continue
            if it["live"] not in (404, 410):
                it["class"] = "unverified"
                unknown.append(it)
                continue
        if sib:
            it["siblings"] = sorted(sib)[:5]
            shadow.append(it)
        else:
            orphan.append(it)

    unc = [o for o in orphan if not o.get("declared")]
    out = {
        "generated": time.strftime("%F %T"),
        "total_strm": total,
        "dead": len(dead),
        "shadow": shadow,
        "orphan": orphan,
        "orphan_undeclared": unc,
        "snapshot_stale": [i for i in dead if i.get("class") == "snapshot_stale"],
        "expected_future": expected,
        "unverified": unknown,
        "snapshot_sha256": _meta.get("sha256"),
    }
    atomic_write_json(OUT, out)
    print("SHADOW", len(shadow), "ORPHAN", len(orphan), "UNDECLARED", len(unc), "SNAP_STALE", len(out["snapshot_stale"]))
    for u in unc[:40]:
        print(" UNDECL", u["show"], "E%s" % u["ep"], "|", u["dir"], "|", os.path.basename(u["strm"]), u.get("live"))
    for s in shadow[:40]:
        print(" SHADOW", s["show"], "E%s" % s["ep"], "|", s["dir"], "->", s["siblings"][:2])
    return 2 if (shadow or unc or unknown) else 0


if __name__ == "__main__":
    sys.exit(main())
