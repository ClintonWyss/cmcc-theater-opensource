#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ft_library_audit.py v3 —— 全量重复/多版本盘查（只读，2026-11-18 Phase-2.1 升级）
统一复用 `ft_common.ep_of` / `season_of` / `atomic_write_json` 与 `ft_dup3_audit.show_key`，彻底消除 `AttributeError` 与集号分叉。
输出：`_fill/library_audit.json`
"""
import collections
import json
import os
import re
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import ft_dup3_audit as d3
from lib.ft_common import PROJ, atomic_write_json, ep_of, season_of

SNAP = os.path.join(PROJ, "_fill", "sizes139.json")
OUT = os.path.join(PROJ, "_fill", "library_audit.json")

VID = d3.VID
RES = d3.res_rank
Q = d3.qflags

TECH = re.compile(
    r"(?i)(?:[.\s_\-\[\]()])(2160p|1080p|720p|4k|uhd|web[-. ]?dl|webrip|bluray|blu[-.]ray|remux|"
    r"h\.?265|h\.?264|hevc|x265|x264|hdr10\+?|hdr|dv|dovi|dolby|atmos|truehd|dts|ddp|aac|flac|"
    r"10bit|8bit|60fps|50fps|24fps|25fps|sdr|imax|v2|proper|repack|nf|amzn|dsnp|atvp|itunes)"
)
YEAR_RE = re.compile(r"(19|20)\d{2}")


def film_title(n):
    s = re.sub(r"\.(mkv|mp4|iso|ts|avi|rmvb|mov|m2ts|wmv|flv|webm|m4v|mpg|mpeg)$", "", n or "", flags=re.I)
    m = TECH.search(s)
    if m:
        s = s[:m.start()]
    s = re.sub(r"[（(]\s*(19|20)\d{2}\s*[)）]", " ", s)
    s = YEAR_RE.sub(" ", s)
    s = re.sub(r"(电影版|内封|官中|简繁|双语|特效字幕|中字|国语|粤语|高清|完整版|未删减|加长版|导演剪辑版)", " ", s)
    s = re.sub(r"[\W_]+", "", s, flags=re.U)
    return s.lower()


def fmt(x):
    return round(x / 2 ** 30, 2)


def year_of(n):
    m = YEAR_RE.search(n or "")
    return m.group(0) if m else None


def vlabel(n):
    r = {3: "2160p", 2: "1080p", 1: "720p"}.get(RES(n), "?")
    dv, hdr, remux, ver = Q(n)
    parts = [r]
    for flag, name in ((dv, "DV"), (hdr, "HDR"), (remux, "REMUX"), (ver, "V2")):
        if flag:
            parts.append(name)
    parts.append(os.path.splitext(n)[1].lstrip(".").lower())
    return "/".join(parts)


def main():
    with open(SNAP, encoding="utf-8") as f:
        snap = json.load(f)
    vids = {k: int(v or 0) for k, v in snap.items() if VID.search(k)}
    rep = {
        "generated": time.strftime("%F %T"),
        "snapshot_age_h": round((time.time() - os.path.getmtime(SNAP)) / 3600, 1),
        "total_video": len(vids),
    }

    # 1 同名同大小跨目录
    by = collections.defaultdict(list)
    for p, sz in vids.items():
        d, n = p.rsplit("/", 1)
        by[(n, sz)].append(p)
    exact = []
    for (n, sz), ps in by.items():
        dirs = sorted(set(x.rsplit("/", 1)[0] for x in ps))
        if len(dirs) < 2:
            continue
        exact.append({
            "name": n, "size": sz, "gb": fmt(sz), "dirs": dirs,
            "paths": ps, "reclaim_gb": fmt(sz * (len(ps) - 1)),
        })
    exact.sort(key=lambda x: -x["size"])

    # 2 同目录同集/同片多文件
    grp = collections.defaultdict(list)
    for p, sz in vids.items():
        d, n = p.rsplit("/", 1)
        e = ep_of(n)
        s = season_of(n, d)
        key = (d, s, e) if e is not None else (d, "mv", film_title(n) or n.lower())
        grp[key].append((n, sz))
    same_dir = []
    for key, fl in grp.items():
        if len(fl) < 2:
            continue
        d, season, ep = key
        sizes = [sz for _, sz in fl]
        same_size = len(set(sizes)) == 1
        same_dir.append({
            "dir": d, "season": season, "ep": ep,
            "same_size": same_size,
            "total_gb": fmt(sum(sizes)), "reclaim_gb": fmt(sum(sizes) - max(sizes)),
            "files": [{"name": n, "gb": fmt(sz), "label": vlabel(n)} for n, sz in sorted(fl, key=lambda x: -x[1])],
        })
    same_dir.sort(key=lambda x: -x["reclaim_gb"])

    # 3 电影同片多版本
    films = []
    for p, sz in vids.items():
        if "/电影/" not in p:
            continue
        n = p.rsplit("/", 1)[1]
        if ep_of(n) is not None:
            continue
        k = film_title(n)
        if len(k) < 2:
            continue
        films.append({"path": p, "name": n, "size": sz, "key": k})

    parent = list(range(len(films)))

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a, b):
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    for i in range(len(films)):
        for j in range(i + 1, len(films)):
            a, b = films[i]["key"], films[j]["key"]
            if a == b:
                union(i, j)
                continue
            short, long = (a, b) if len(a) <= len(b) else (b, a)
            if len(short) >= 4 and short in long:
                rest = long.replace(short, "", 1)
                if rest.isdigit() or re.fullmatch(r"(ii|iii|iv|v|2|3|4|5)", rest):
                    continue
                ya, yb = year_of(films[i]["name"]), year_of(films[j]["name"])
                if ya and yb and ya != yb:
                    continue
                union(i, j)

    cg = collections.defaultdict(list)
    for i, f in enumerate(films):
        cg[find(i)].append(f)
    film_versions = []
    for rows in cg.values():
        if len(rows) < 2:
            continue
        sizes = set(r["size"] for r in rows)
        film_versions.append({
            "key": rows[0]["key"],
            "same_size": len(sizes) == 1,
            "count": len(rows),
            "total_gb": fmt(sum(r["size"] for r in rows)),
            "reclaim_gb": fmt(sum(r["size"] for r in rows) - max(r["size"] for r in rows)),
            "files": [{
                "dir": r["path"].rsplit("/", 1)[0].replace("/家庭影院/", ""),
                "name": r["name"], "gb": fmt(r["size"]), "label": vlabel(r["name"]),
            } for r in sorted(rows, key=lambda x: -x["size"])],
        })
    film_versions.sort(key=lambda x: -x["reclaim_gb"])

    # 4 同剧多目录
    cats = {"电影": [], "电视剧": [], "动漫": []}
    for d in set(p.rsplit("/", 1)[0] for p in vids):
        parts = d.split("/")
        if len(parts) >= 4 and parts[2] in cats:
            cats[parts[2]].append(d)
    series_multi = []
    for cat, ds in cats.items():
        bykey = collections.defaultdict(list)
        for d in ds:
            bykey[d3.show_key(d.split("/")[-1])].append(d)
        for k, group in bykey.items():
            if len(k) < 2 or len(group) < 2:
                continue
            info = []
            for d in group:
                fl = [(p.rsplit("/", 1)[1], sz) for p, sz in vids.items() if p.rsplit("/", 1)[0] == d]
                em = {e: sz for e, sz in ((ep_of(n), sz) for n, sz in fl) if e is not None}
                if not em:
                    continue
                info.append({"dir": d, "eps": em, "bytes": sum(sz for _, sz in fl)})
            if len(info) < 2:
                continue
            info.sort(key=lambda x: (-len(x["eps"]), -x["bytes"]))
            keep = info[0]
            for i in info[1:]:
                common = set(keep["eps"]) & set(i["eps"])
                if len(common) < 0.5 * min(len(keep["eps"]), len(i["eps"])):
                    continue
                same = sum(1 for e in common if keep["eps"][e] == i["eps"][e])
                series_multi.append({
                    "cat": cat, "key": k,
                    "keep": keep["dir"].replace("/家庭影院/", ""), "keep_eps": len(keep["eps"]),
                    "drop": i["dir"].replace("/家庭影院/", ""), "drop_eps": len(i["eps"]),
                    "common": len(common), "same_size_eps": same,
                    "same_size": same == len(common),
                    "drop_gb": fmt(i["bytes"]),
                })
    series_multi.sort(key=lambda x: -x["drop_gb"])

    # 5 跨类目同片
    cross = []
    leaf = collections.defaultdict(set)
    for cat, ds in cats.items():
        for d in ds:
            leaf[d3.show_key(d.split("/")[-1])].add(cat)
    for k, cs in leaf.items():
        if len(k) >= 2 and len(cs) >= 2:
            cross.append({"key": k, "cats": sorted(cs)})

    # 6 错类目（豁免策略声明的跨影剧合集系列目录与动漫 OVA/SP/终章特别篇，仍写入 misfiled_ack 透明可查）
    col_prefixes = ["电影/资源合集系列/"]
    try:
        pol = json.load(open(os.path.join(PROJ, "ft_policy.json"), encoding="utf-8"))
        if isinstance(pol.get("library_audit_collection_prefixes"), list):
            col_prefixes = [str(x).strip("/") + "/" for x in pol["library_audit_collection_prefixes"] if str(x).strip("/")]
    except Exception:
        pass
    SP_DIR_RE = re.compile(r"(?:特别篇|终章|剧场版|SP|OVA|OAD)", re.I)
    misfiled = []
    misfiled_ack = []
    for cat, ds in cats.items():
        for d in ds:
            fl = [p.rsplit("/", 1)[1] for p in vids if p.rsplit("/", 1)[0] == d]
            if not fl:
                continue
            neps = sum(1 for n in fl if ep_of(n) is not None)
            rel_d = d.replace("/家庭影院/", "")
            if cat == "电影" and neps >= 3 and neps >= 0.7 * len(fl):
                item = {"dir": rel_d, "kind": "电影目录实为剧集", "files": len(fl), "with_ep": neps}
                if any(rel_d.startswith(pref) for pref in col_prefixes):
                    misfiled_ack.append(item)
                else:
                    misfiled.append(item)
            if cat in ("电视剧", "动漫") and neps == 0 and len(fl) <= 2:
                item = {"dir": rel_d, "kind": "剧集目录疑似单片", "files": len(fl), "with_ep": 0}
                if SP_DIR_RE.search(rel_d):
                    misfiled_ack.append(item)
                else:
                    misfiled.append(item)

    # 6b 脏目录名与 tvshow.nfo 动画错归电视剧透明审计（不盲搬存量，仅留档可见）
    DIRTY_DIR_RE = re.compile(r"[《》“”‘’\U0001F300-\U0001FAFF\u2600-\u27BF]|(?:^|\s)\d+(?:\.\d+)?[GT]B?(?:\s|$)|\s{2,}|\s+$|^\s+")
    dirty_dirs = []
    anime_in_tv = []
    strm_root = os.path.join(PROJ, "strm")
    for cat in ("电影", "电视剧", "动漫"):
        cdir = os.path.join(strm_root, cat)
        if not os.path.isdir(cdir):
            continue
        for dn in sorted(os.listdir(cdir)):
            dp = os.path.join(cdir, dn)
            if not os.path.isdir(dp):
                continue
            if DIRTY_DIR_RE.search(dn):
                dirty_dirs.append(f"{cat}/{dn}")
            if cat == "电视剧":
                nfop = os.path.join(dp, "tvshow.nfo")
                if os.path.isfile(nfop):
                    try:
                        ntxt = open(nfop, encoding="utf-8", errors="replace").read(8192)
                        if any(g in ntxt for g in ("<genre>动画</genre>", "<genre>Animation</genre>", "<genre>动漫</genre>")):
                            anime_in_tv.append(dn)
                    except OSError:
                        pass

    # 7 垃圾/广告
    junk = []
    JPAT = re.compile(r"\.(txt|url|apk|exe|html?|lnk|bat|cmd|ps1)$", re.I)
    AD = re.compile(r"加群|解压密码|浏览器访问|获取更多|攻略|薅羊毛|广告|二维码|客服|微信|QQ群|在线文档", re.I)
    jd = collections.defaultdict(list)
    for p in snap:
        n = p.rsplit("/", 1)[-1]
        if JPAT.search(n) or (re.search(r"\.(jpg|jpeg|png|gif|webp)$", n, re.I) and AD.search(n)):
            jd[p.rsplit("/", 1)[0]].append(n)
    for d, ns in jd.items():
        junk.append({"dir": d.replace("/家庭影院/", ""), "count": len(ns), "names": ns[:10]})

    # 8 双扩展名 / 时间戳
    de = [[p.replace("/家庭影院/", ""), fmt(sz)] for p, sz in vids.items()
          if re.search(r"\.(mkv|mp4|iso|ts|avi|rmvb)\.(mkv|mp4|iso|ts|avi|rmvb)$", p, re.I)]
    ts = [[p.replace("/家庭影院/", ""), fmt(sz)] for p, sz in vids.items()
          if re.search(r"_\d{8}_\d{6}", p)]

    rep.update({
        "exact_cross_dir": exact,
        "same_dir_multi": same_dir,
        "film_versions": film_versions,
        "series_multi_dir": series_multi,
        "cross_category": cross,
        "misfiled": misfiled,
        "misfiled_ack": misfiled_ack,
        "junk": junk,
        "double_ext": de,
        "timestamp_copies": ts,
        "dirty_dirs": dirty_dirs,
        "anime_in_tv": anime_in_tv,
        "summary": {
            "exact_groups": len(exact),
            "exact_gb": fmt(sum(x["size"] * (len(x["paths"]) - 1) for x in exact)),
            "same_dir_groups": len(same_dir),
            "same_dir_same_size": sum(1 for x in same_dir if x["same_size"]),
            "same_dir_reclaim_gb": round(sum(x["reclaim_gb"] for x in same_dir), 2),
            "film_groups": len(film_versions),
            "film_same_size": sum(1 for x in film_versions if x["same_size"]),
            "film_reclaim_gb": round(sum(x["reclaim_gb"] for x in film_versions), 2),
            "series_multi_groups": len(series_multi),
            "series_multi_gb": round(sum(x["drop_gb"] for x in series_multi), 2),
            "cross_category": len(cross),
            "misfiled": len(misfiled),
            "misfiled_ack": len(misfiled_ack),
            "junk_files": sum(x["count"] for x in junk),
            "double_ext": len(de),
            "timestamp_copies": len(ts),
            "dirty_dirs": len(dirty_dirs),
            "anime_in_tv": len(anime_in_tv),
        },
    })
    atomic_write_json(OUT, rep)
    print(json.dumps(rep["summary"], ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
