#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ft_dup3_audit.py v4 —— 家庭影院重复/多版本总审计 (2026-11-18 Phase-2 升级版)

修复与增强：
1. [BUG-02 修复] `pick_keeper` 废除 `r = res_rank(n) or maxres` 白送 4K 漏洞与 `DV > 蓝光REMUX/高码HDR` 错判，
   统一调用 `ft_common.quality_rank` 科学择优。
2. [BUG-04 修复] 集号解析统一复用 `ft_common.ep_of`（覆盖 `SGZ.34.4K.iso` 点分集号与中文集号优先）。
3. [跨目录对齐修复] `show_key` 基于 `ft_common.core_name` + `part_tag` 构建（修复原版无法对齐『名称：尚公主...E01-E40已完结』与『尚公主 23 4K』的缺陷）。
"""
import json
import os
import re
import sqlite3
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from lib.ft_common import (
    DB_PATH,
    PROJ,
    atomic_write_json,
    core_name,
    ep_of,
    quality_rank,
    res_tier_of,
    season_of,
)
from lib.ft_safety import episode_coverage, snapshot_guard

SNAP = os.path.join(PROJ, "_fill", "sizes139.json")
REPORT = os.path.join(PROJ, "_fill", "dup3_report.json")
LOG = os.path.join(PROJ, "dup3_audit.log")

VID = re.compile(r"\.(mkv|mp4|iso|ts|avi|rmvb|mov|m2ts|wmv|flv|webm|m4v|mpg|mpeg)$", re.I)
YEAR = re.compile(r"(?:19|20)\d{2}")
PART = re.compile(
    r"终章\s*[上下]|终章|序章|前篇|后篇|上篇|下篇|上部|下部|"
    r"\bpart\s*[12]\b|\bcd\s*[12]\b|[\[（(]\s*[上下]\s*[\]）)]|"
    r"\bSP\b|\bOVA\b|\bOAD\b|\bPV\b|预告|花絮|特典|彩蛋|特别篇|番外|幕后",
    re.I,
)
COLLECTION = re.compile(r"合集|系列|剧场版合集|部全|全\d+部|部曲|资源合集", re.I)


def log(msg):
    line = "[%s] %s" % (time.strftime("%F %T"), msg)
    print(line, flush=True)
    try:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def years_of(name):
    return set(m.group(0) for m in YEAR.finditer(name or ""))


def part_tag(name):
    s = name or ""
    tags = []
    sn = season_of(s)
    if sn and sn > 1:
        tags.append(f"S{sn}")
    if re.search(r"剧场版|电影版|大电影", s):
        tags.append("MOVIE_ED")
    m_sub = re.search(r"(?:第\s*[一二三四五六七八九十\d]{1,3}\s*[季部篇卷]|Season\s*\d{1,2})\s*([上下中])(?![一-龥])", s, re.I)
    if m_sub:
        tags.append(m_sub.group(1))
    for m in PART.finditer(s):
        tags.append(re.sub(r"\s+", "", m.group(0)).upper())
    return "|".join(sorted(set(tags)))


def res_rank(name):
    """兼容旧版 ft_library_audit.py 调用接口：返回 3(4K)/2(1080p)/1(720p)/0(未知)。"""
    t = res_tier_of(name)
    if t >= 4:
        return 3
    if t == 3:
        return 2
    if t == 2:
        return 1
    return 0


def qflags(name):
    """兼容旧版 ft_library_audit.py 调用接口：返回 (dv, hdr, remux, v2)。"""
    s = str(name or "")
    dv = int(bool(re.search(r"\b(?:DV|DoVi)\b|杜比视界|Dolby[\s.]*Vision", s, re.I)))
    hdr = int(bool(re.search(r"\bHDR(?:10\+?)?\b|臻彩", s, re.I)))
    remux = int(bool(re.search(r"\bREMUX\b|蓝光原盘|原盘|\bBDMV\b|\bUHD[\s.]*BluRay\b", s, re.I)))
    ver = int(bool(re.search(r"(?:[.\s_\[\(])(?:V[23]|PROPER|REPACK)(?:[.\s_\]\)]|$)", s, re.I)))
    return (dv, hdr, remux, ver)


def show_key(name):
    if COLLECTION.search(name or ""):
        return ""
    k = core_name(name)
    if not k:
        return ""
    pt = part_tag(name)
    return k + ("#" + pt if pt else "")


def load_snapshot():
    with open(SNAP, encoding="utf-8") as f:
        snap = json.load(f)
    files = {k: int(v or 0) for k, v in snap.items() if VID.search(k)}
    dirs = {}
    for k, v in files.items():
        d, n = k.rsplit("/", 1)
        dirs.setdefault(d, []).append((n, v))
    return files, dirs


def task_enabled():
    m = {}
    try:
        con = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)
        for sp, en in con.execute("SELECT savepath, enabled FROM tasks"):
            if sp:
                m[sp.rstrip("/")] = max(m.get(sp.rstrip("/"), 0), 1 if en else 0)
        con.close()
    except Exception as e:
        raise RuntimeError("task_enabled 读取失败，禁止推断停用状态") from e
    return m


def pick_keeper(files, is_series=False):
    return max(files, key=lambda item: quality_rank(item[0], item[1], is_series=is_series))


def epmap(files):
    m = {}
    for n, sz in files:
        e = ep_of(n)
        if e is not None:
            m[e] = max(m.get(e, 0), sz)
    return m


def overlap_ratio(a, b):
    if not a or not b:
        return 0.0
    common = set(a) & set(b)
    return len(common) / float(min(len(a), len(b)))


def size_match_ratio(ea, eb):
    common = set(ea) & set(eb)
    if not common:
        return 0.0, 0
    same = sum(1 for e in common if abs(ea[e] - eb[e]) <= max(1048576, 0.01 * max(ea[e], eb[e])))
    return same / float(len(common)), len(common)


def main():
    quiet = "--quiet" in sys.argv
    fresh, reason, snapshot_meta = snapshot_guard(SNAP)
    if not fresh:
        log("审计暂缓：" + reason)
        return 1
    if not os.path.exists(SNAP):
        log("缺少快照 %s（先跑 scripts/ft_snapshot139.py）" % SNAP)
        return 1
    age_h = (time.time() - os.path.getmtime(SNAP)) / 3600.0
    files, dirs = load_snapshot()
    ten = task_enabled()
    log("==== dup3 audit v4 启动 ==== 视频 %d 个 / 目录 %d 个 / 快照 %.1fh 前" % (len(files), len(dirs), age_h))

    A, B, C, D, E, review = [], [], [], [], [], []

    # ---------- A 同目录多版本（非剧集） ----------
    for d, fl in dirs.items():
        if not (1 < len(fl) <= 8):
            continue
        parts = d.split("/")
        if len(parts) < 4:
            continue
        leaf = parts[-1]
        if COLLECTION.search(leaf):
            continue
        eps = set(e for e in (ep_of(n) for n, _ in fl) if e is not None)
        if len(eps) > 1 or (len(eps) == 1 and len(fl) > 4):
            continue
        if len(set(part_tag(n) for n, _ in fl)) > 1:
            continue
        ys = set()
        for n, _ in fl:
            ys |= years_of(n)
        if len(ys) > 1:
            review.append({
                "cls": "A", "dir": d, "reason": "同目录多文件且年份不同（疑似不同片/合集）",
                "files": [[n, sz] for n, sz in sorted(fl, key=lambda x: -x[1])],
            })
            continue
        keep = pick_keeper(fl, is_series=False)
        dels = [f for f in fl if f != keep]
        if not dels:
            continue
        same_size = all(abs(sz - keep[1]) == 0 for _, sz in dels)
        A.append({
            "cls": "A", "dir": d, "keep": list(keep),
            "delete": [list(x) for x in dels], "same_size": same_size,
            "reclaim": sum(sz for _, sz in dels),
        })

    # ---------- B 跨目录同片（电影独立目录 vs 合集子目录等） ----------
    g = {}
    for d in dirs:
        parts = d.split("/")
        if len(parts) < 4 or parts[2] not in ("电影", "电视剧", "动漫"):
            continue
        k = show_key(parts[-1])
        if len(k) < 2:
            continue
        g.setdefault((parts[2], k), []).append(d)

    for (cat_name, k), ds in g.items():
        if len(ds) < 2:
            continue
        info = [
            {
                "dir": d, "n": len(dirs[d]), "eps": epmap(dirs[d]),
                "bytes": sum(sz for _, sz in dirs[d]), "enabled": ten.get(d, 0),
            }
            for d in ds
        ]
        if all(not i["eps"] for i in info):
            info.sort(
                key=lambda i: (
                    max(quality_rank(n, sz, is_series=False) for n, sz in dirs[i["dir"]]),
                    i["enabled"],
                ),
                reverse=True,
            )
            keep, dels = info[0], info[1:]
            same_size = all(abs(i["bytes"] - keep["bytes"]) <= max(1048576, 0.01 * max(1, keep["bytes"])) for i in dels)
            B.append({
                "cls": "B", "key": k, "keep": keep["dir"],
                "keep_files": [list(x) for x in dirs[keep["dir"]]],
                "delete": [{"dir": i["dir"], "enabled": i["enabled"], "files": [list(x) for x in dirs[i["dir"]]]} for i in dels],
                "same_size": same_size,
                "reclaim": sum(i["bytes"] for i in dels),
            })

    # ---------- C 跨类目同片 ----------
    cats = {"电影": [], "电视剧": [], "动漫": []}
    for d in dirs:
        parts = d.split("/")
        if len(parts) >= 4 and parts[2] in cats:
            cats[parts[2]].append(d)
    seen = set()
    for ca, cb in (("电影", "电视剧"), ("电影", "动漫"), ("电视剧", "动漫")):
        by_kb = {}
        for db_ in cats[cb]:
            kb = show_key(db_.split("/")[-1])
            if len(kb) >= 2:
                by_kb.setdefault(kb, []).append(db_)
        for da in cats[ca]:
            ka = show_key(da.split("/")[-1])
            if len(ka) < 2 or ka not in by_kb:
                continue
            ea = epmap(dirs[da])
            for db_ in by_kb[ka]:
                pair = tuple(sorted([da, db_]))
                if pair in seen:
                    continue
                seen.add(pair)
                eb = epmap(dirs[db_])
                if not ea or not eb or overlap_ratio(ea, eb) < 0.6:
                    continue
                r, common = size_match_ratio(ea, eb)
                if r < 0.8:
                    continue
                ia = {"dir": da, "n": len(ea), "bytes": sum(sz for _, sz in dirs[da]), "enabled": ten.get(da, 0)}
                ib = {"dir": db_, "n": len(eb), "bytes": sum(sz for _, sz in dirs[db_]), "enabled": ten.get(db_, 0)}
                keep, drop = (ia, ib) if (ia["n"], ia["enabled"], ia["bytes"]) >= (ib["n"], ib["enabled"], ib["bytes"]) else (ib, ia)
                C.append({
                    "cls": "C", "key": ka, "keep": keep["dir"], "keep_eps": keep["n"],
                    "delete": [{"dir": drop["dir"], "eps": drop["n"], "enabled": drop["enabled"], "files": [list(x) for x in dirs[drop["dir"]]]}],
                    "same_size": r >= 0.95, "match_ratio": round(r, 3), "common": common,
                    "reclaim": drop["bytes"],
                })

    # ---------- D 同剧多目录（同类别，集号对齐） ----------
    for cat, ds in cats.items():
        bykey = {}
        for d in ds:
            k = show_key(d.split("/")[-1])
            if len(k) >= 2:
                bykey.setdefault(k, []).append(d)
        for k, group in bykey.items():
            if len(group) < 2:
                continue
            info = []
            for d in group:
                em = epmap(dirs[d])
                if em:
                    info.append({"dir": d, "eps": em, "bytes": sum(sz for _, sz in dirs[d]), "enabled": ten.get(d, 0)})
            if len(info) < 2:
                continue
            info.sort(key=lambda x: (len(x["eps"]), x["bytes"], x["enabled"]), reverse=True)
            keep = info[0]
            dels = [i for i in info[1:] if overlap_ratio(keep["eps"], i["eps"]) >= 0.6]
            if not dels:
                continue
            checks = [episode_coverage(dirs[keep["dir"]], dirs[i["dir"]], keep["dir"], i["dir"]) for i in dels]
            same_size = all(check[0] for check in checks)
            superset_safe = same_size and all(i["enabled"] == 0 for i in dels)
            D.append({
                "cls": "D", "cat": cat, "key": k, "keep": keep["dir"],
                "keep_eps": len(keep["eps"]),
                "keep_files": [list(x) for x in dirs[keep["dir"]]],
                "delete": [{"dir": i["dir"], "eps": len(i["eps"]), "enabled": i["enabled"], "files": [list(x) for x in dirs[i["dir"]]]} for i in dels],
                "same_size": same_size,
                "superset_safe": superset_safe,
                "coverage_reasons": [check[1] for check in checks],
                "reclaim": sum(i["bytes"] for i in dels),
            })

    # ---------- E 同目录同集多文件 ----------
    for d, fl in dirs.items():
        if len(d.split("/")) < 4:
            continue
        byep = {}
        for n, sz in fl:
            e = ep_of(n)
            if e is not None:
                byep.setdefault((season_of(n, d), e), []).append((n, sz))
        _seasons = set(s for (s, _e) in byep)
        _nums = [s for s in _seasons if s is not None]
        if None in _seasons and len(_nums) == 1:
            _moved = {}
            for (s, e), grp in byep.items():
                _moved.setdefault((_nums[0] if s is None else s, e), []).extend(grp)
            byep = _moved
        for (sn, e), group in byep.items():
            if len(group) < 2:
                continue
            if len(group) > 8:
                review.append({
                    "cls": "E", "dir": d, "ep": e,
                    "reason": f"同目录同季同集文件过多（{len(group)} 个）",
                    "files": [[n, sz] for n, sz in sorted(group, key=lambda x: -x[1])],
                })
                continue
            if len(set(part_tag(n) for n, _ in group)) > 1:
                continue
            keep = pick_keeper(group, is_series=True)
            dels = [x for x in group if x != keep]
            if not dels:
                continue
            same_size = all(sz == keep[1] for _, sz in dels)
            E.append({
                "cls": "E", "dir": d, "season": sn, "ep": e, "keep": list(keep),
                "delete": [list(x) for x in dels], "same_size": same_size,
                "reclaim": sum(sz for _, sz in dels),
            })

    def safe_files(rows):
        n = b = 0
        for r in rows:
            if not r.get("same_size"):
                continue
            if r["cls"] == "C" or (r["cls"] == "D" and not r.get("superset_safe")):
                continue
            if r["cls"] in ("A", "E"):
                n += len(r["delete"])
                b += r["reclaim"]
            else:
                for x in r["delete"]:
                    n += len(x["files"])
                    b += sum(f[1] for f in x["files"])
        return n, b

    sf_n, sf_b = safe_files(A + B + C + D + E)
    out = {
        "safety_schema": 2,
        "snapshot_sha256": snapshot_meta.get("sha256"),
        "generated": time.strftime("%F %T"),
        "snapshot_age_h": round(age_h, 1),
        "total_video": len(files),
        "total_dirs": len(dirs),
        "A": A, "B": B, "C": C, "D": D, "E": E, "review": review,
        "summary": {
            "A": len(A), "B": len(B), "C": len(C), "D": len(D), "E": len(E),
            "review": len(review),
            "same_size_groups": sum(1 for r in A + B + C + D + E if r.get("same_size")),
            "safe_delete_files": sf_n,
            "safe_delete_gb": round(sf_b / 2**30, 1),
            "report_only_gb": round(sum(r.get("reclaim", 0) for r in A + B + C + D + E if not r.get("same_size")) / 2**30, 1),
        },
    }
    atomic_write_json(REPORT, out)
    s = out["summary"]
    log("A %d | B %d | C %d | D %d | E %d | review %d | 同体积可安全删 %d 文件 (%.1f GB)" % (
        s["A"], s["B"], s["C"], s["D"], s["E"], s["review"], s["safe_delete_files"], s["safe_delete_gb"]
    ))
    if not quiet:
        for cls, rows in (("A", A), ("B", B), ("C", C), ("D", D), ("E", E)):
            for r in rows:
                print(f"[{cls}|{'同体积' if r.get('same_size') else '异体积'}] {r.get('dir') or r.get('keep')}")
    return 2 if s["safe_delete_files"] else 0


if __name__ == "__main__":
    sys.exit(main())
