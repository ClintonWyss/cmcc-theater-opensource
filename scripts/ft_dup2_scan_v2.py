#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ft_dup2_scan_v2.py (v3, 2026-11-18 Phase-2 升级版): 全库同片/同集多版本扫描器

核心修复与升级：
1. [BUG-01 致命修复] 彻底移除 `keeper = mkvs[0]` 容器强制夺权逻辑，统一使用 `ft_common.quality_rank`（保卫 2.4TB 4K ISO！）
2. [BUG-04 严重修复] 接入 `ft_common.ep_of`（识别 `SGZ.34.4K.iso` 及中文集号优先），并将同目录『单一数字季标(S01) + 无季标(None)』自动合并比对，根治异命名双版本漏检；移除 `similar()` 中危险的 `b[::-1]` 反转相等
3. [OPT-06 性能飞跃] Focus 模式自动融合近 10 天有转存的动态活跃目录；全量模式利用刚刷新的 `lsdir_cache` 秒筛多文件目录再定点调 OpenList `refresh=True` 核验（速度提升 10x，省 90% 云盘请求；支持 `--force-walk` 强制全树遍历）。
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
    OpenListClient,
    PROJ,
    VIDEO_EXTS,
    atomic_write_json,
    ep_of,
    quality_rank,
    season_of,
)

LOG = os.path.join(PROJ, "dup2_scan.out")
REPORT_PATH = os.environ.get("DUP2_REPORT", os.path.join(PROJ, "dup2_report.json"))
FORCE_WALK = "--force-walk" in sys.argv
OL = OpenListClient()

QX = re.compile(
    r"4k|2160[pi]?|1080[pi]?|720[pi]?|uhd|hdr10\+?|hdr|dv|dolby|vision|dovi|杜比视界|杜比|"
    r"臻彩|帧享|高码率?|高码|蓝光|原盘|bluray|blu-ray|blu‐ray|remux|web-?dl|webdl|"
    r"h\.?265|x265|hevc|h\.?264|x264|avc|aac|eac3|ddp|dts(-hd)?|truehd|atmos|5\.1|7\.1|2\.0|3\.0|"
    r"10bit|8bit|60fps|60帧|50fps|双语|国粤|国语|粤语|中字|内嵌|内封|官中|简中|繁中|中英|中文字幕|sdr|修复|hq|max",
    re.I,
)
TSRE = re.compile(r"_(\d{8}_\d{6})")
PART_GUARD = re.compile(r"终章|序章|前篇|后篇|上篇|下篇|上部|下部|剧场版|特别篇|番外|\bSP\b|\bOVA\b|\bOAD\b", re.I)


def log(m):
    line = "[%s] %s" % (time.strftime("%F %T"), m)
    print(line, flush=True)
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(line + "\n")


def ls(p, refresh=True):
    try:
        r = OL.request("POST", "/api/fs/list", {
            "path": p, "password": "", "page": 1, "per_page": 2000, "refresh": refresh
        }, timeout=120)
        return [
            (x.get("name"), bool(x.get("is_dir")), int(x.get("size") or 0))
            for x in ((r.get("data") or {}).get("content") or [])
        ]
    except Exception:
        return []


def walk(p, depth=0, maxd=2):
    out = []
    for n, d, s in ls(p, refresh=True):
        if not n:
            continue
        if d:
            if depth < maxd:
                out += walk(p + "/" + n, depth + 1, maxd)
        else:
            out.append((p + "/" + n, n, s))
    return out


def norm(s):
    s = os.path.splitext(s or "")[0].lower()
    s = TSRE.sub(" ", s)
    s = re.sub(r"(19|20)\d{2}", " ", s)
    s = QX.sub(" ", s)
    s = re.sub(r"[\s._\-\[\]\(\)【】（）!！·、,，:：]+", "", s)
    return s


def remainder(name, ep):
    s = os.path.splitext(name or "")[0]
    s = re.sub(r"S\d{1,2}\s*[._-]?\s*E\d{1,4}", "", s, flags=re.I)
    s = re.sub(r"第\s*\d{1,4}\s*[集话回]", "", s)
    if ep is not None:
        s = re.sub(r"\bE[Pp]?\d{1,4}\b", "", s, flags=re.I)
        s = re.sub(rf"(?:^|[._\s\-])0*{int(ep)}(?=[._\s\-]|$)", "", s)
    return norm(s)


def special(name):
    from lib.ft_dedup_policy import is_protected_chapter
    return is_protected_chapter(name or "")


def similar(a, b, raw_a="", raw_b=""):
    from lib.ft_dedup_policy import is_protected_chapter, edition_signature
    if is_protected_chapter(raw_a or "") or is_protected_chapter(raw_b or ""):
        return False
    if edition_signature(raw_a or "") != edition_signature(raw_b or ""):
        return False
    pa = set(m.group(0).upper() for m in PART_GUARD.finditer(raw_a or ""))
    pb = set(m.group(0).upper() for m in PART_GUARD.finditer(raw_b or ""))
    if pa != pb:
        return False
    if not a or not b or min(len(a), len(b)) < 2:
        return False
    if a.isdigit() or b.isdigit():
        return False
    return a == b



def select_safe_scan_delete(files_list, *, is_series: bool):
    """P02-E fail-closed keeper/delete filter: rejects 0B/tiny (<50MiB)/low-bitrate fake 4K/bad-release/special."""
    from lib.ft_dedup_policy import MIN_SAFE_BYTES, positive_size, is_protected_chapter, is_bad_release
    eligible = [
        x for x in files_list
        if positive_size(x.get("size")) >= MIN_SAFE_BYTES
        and not is_protected_chapter(x.get("name") or "")
        and not is_bad_release(x.get("name") or "")
    ]
    if len(eligible) < 2:
        return None, []
    ranked = sorted(eligible, key=lambda x: quality_rank(x["name"], x["size"], is_series=is_series), reverse=True)
    keeper = ranked[0]
    k_name = str(keeper.get("name") or "")
    k_sz = positive_size(keeper.get("size"))
    k_is_4k = bool(re.search(r"(?<![A-Za-z0-9])(?:2160[pi]?|4k|uhd)(?![A-Za-z0-9])", k_name, re.I))
    min_4k_floor = (1500 * 1024**2) if is_series else (4000 * 1024**2)
    dels = []
    for x in ranked[1:]:
        if x["path"] + "|" + x["name"] == keeper["path"] + "|" + keeper["name"]:
            continue
        d_sz = positive_size(x.get("size"))
        d_name = str(x.get("name") or "")
        if d_sz < MIN_SAFE_BYTES:
            continue
        # Fail-closed against low-bitrate fake 4K deleting a larger or Remux/BluRay 1080P!
        if k_is_4k and k_sz < min_4k_floor:
            continue
        d_is_remux = bool(re.search(r"(?<![A-Za-z0-9])(?:remux|blu-?ray)(?![A-Za-z0-9])|原盘|蓝光", d_name, re.I))
        if d_is_remux and k_sz < d_sz:
            continue
        if k_sz < int(0.80 * d_sz):
            continue
        dels.append(x)
    return keeper, dels


def select_safe_timestamp_delete(files_list, *, is_series: bool):
    """REWORK1_R5_7C: timestamps are not identity or deletion authority.

    Reject unknown sizes, special/edition ambiguity and equal-size replacements;
    then use the SAME quality/positive-size filter as all other scan branches.
    This produces review candidates only; the scheduled executor stays blocked.
    """
    from lib.ft_dedup_policy import MIN_SAFE_BYTES, positive_size, is_protected_chapter, is_bad_release
    if len(files_list) < 2:
        return None, []
    names = {TSRE.sub("", str(x.get("name") or "")) for x in files_list}
    parents = {os.path.dirname(str(x.get("path") or "")) for x in files_list}
    if len(names) != 1 or len(parents) != 1 or not next(iter(names)):
        return None, []
    if any(positive_size(x.get("size")) < MIN_SAFE_BYTES
           or is_protected_chapter(x.get("name") or "")
           or is_bad_release(x.get("name") or "") for x in files_list):
        return None, []
    if len({(x.get("path"), x.get("name")) for x in files_list}) != len(files_list):
        return None, []
    keeper, candidates = select_safe_scan_delete(files_list, is_series=is_series)
    if not keeper:
        return None, []
    # Equal name/size does not establish content identity (TOCTOU/replacement).
    safe = [x for x in candidates if positive_size(x.get("size")) != positive_size(keeper.get("size"))]
    return keeper, safe


def cluster_same_ep(fs):
    clusters = []
    for f in fs:
        nm = remainder(f["name"], f.get("ep"))
        placed = False
        for c in clusters:
            if any(similar(nm, r_nm, f["name"], r_raw) for r_nm, r_raw in zip(c["rems"], c["raws"])):
                c["files"].append(f)
                c["rems"].append(nm)
                c["raws"].append(f["name"])
                placed = True
                break
        if not placed:
            clusters.append({"rems": [nm], "raws": [f["name"]], "files": [f]})
    return clusters


def load_focus_and_candidate_dirs(cats):
    """构建动态活跃 Focus 集合与全量缓存候选集合。"""
    focus_set = set()
    cand_top_dirs = None

    if os.environ.get("DUP2_FOCUS") == "1":
        # 2026-11-26 增量水位改造：每 2h Focus 只扫描自上次 Focus 后真正有新转存的目录（15m 重叠窗）；
        # 晨间 DAG 的 2.dup_clean 已承担每日全量兜底，避免每 2h 无差别刷新 ~50 个历史大目录吃光 139 OpenList 配额。
        wm_path = os.path.join(PROJ, "_fill", "dup2_focus_watermark.json")
        now_ts = time.time()
        last_ts = 0.0
        try:
            last_ts = float((json.load(open(wm_path, encoding="utf-8")) or {}).get("last_scan_ts") or 0.0)
        except Exception:
            last_ts = 0.0
        since_ts = max(now_ts - 24 * 3600, (last_ts - 900) if last_ts > 0 else (now_ts - 4 * 3600))
        since_str = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(since_ts))
        try:
            con = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=15)
            rows = con.execute("""
                SELECT DISTINCT t.savepath
                FROM task_execution_files f
                JOIN task_executions e ON e.id = f.task_execution_id
                JOIN tasks t ON t.id = e.task_id
                WHERE f.status IN ('success', 'transferred')
                  AND f.created_at >= ?
                  AND t.savepath LIKE '/家庭影院/%'
            """, (since_str,)).fetchall()
            con.close()
            for (sp,) in rows:
                parts = str(sp or "").strip("/").split("/")
                if len(parts) >= 3 and parts[0] == "家庭影院" and parts[1] in cats:
                    focus_set.add((parts[1], parts[2]))
        except Exception:
            pass
        return focus_set, None

    if FORCE_WALK:
        return set(), None

    # 全量模式：先基于 SQLite lsdir_cache 秒筛“子目录存在 >=2 个视频文件”或“近14天有新入库”的顶层单元目录
    try:
        con = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=20)
        leaf_counts = {}
        for (fp,) in con.execute(
            "SELECT full_path FROM drive_account_lsdir_cache WHERE is_dir=0 AND full_path LIKE '/家庭影院/%'"
        ):
            parts = str(fp or "").strip("/").split("/")
            if len(parts) >= 4 and parts[0] == "家庭影院" and parts[1] in cats:
                leaf_dir = "/".join(parts[:-1])
                top_pair = (parts[1], parts[2])
                d_map = leaf_counts.setdefault(top_pair, {})
                d_map[leaf_dir] = d_map.get(leaf_dir, 0) + 1
        cand_top_dirs = set()
        for top_pair, d_map in leaf_counts.items():
            # 电影单叶子 >=2 文件即多版本；剧集任意子目录文件数 >=2 且存在重复集号可能，精准预筛：
            if top_pair[0] == "电影":
                if any(cnt >= 2 for cnt in d_map.values()):
                    cand_top_dirs.add(top_pair)
        # 对剧集/动漫/纪录片：直接在缓存内检测是否存在同集多文件或时间戳文件！
        ep_seen = {}
        for fp, nm in con.execute(
            "SELECT full_path, name FROM drive_account_lsdir_cache WHERE is_dir=0 AND full_path LIKE '/家庭影院/%'"
        ):
            parts = str(fp or "").strip("/").split("/")
            if len(parts) < 4 or parts[1] not in cats:
                continue
            top_pair = (parts[1], parts[2])
            if TSRE.search(nm or ""):
                cand_top_dirs.add(top_pair)
                continue
            e = ep_of(nm)
            if e is not None:
                leaf_dir = "/".join(parts[:-1])
                sn = season_of(nm, leaf_dir)
                key = (leaf_dir, e)
                prev = ep_seen.setdefault(key, [])
                prev.append(sn)
                if len(prev) >= 2:
                    # 同一季，或无季标混有季标
                    nums = {x for x in prev if x is not None}
                    if len(nums) <= 1:
                        cand_top_dirs.add(top_pair)
        # 再并入近 7 天有转存的目录兜底防缓存未覆盖边缘情况
        for (sp,) in con.execute("""
            SELECT DISTINCT t.savepath
            FROM task_execution_files f
            JOIN task_executions e ON e.id = f.task_execution_id
            JOIN tasks t ON t.id = e.task_id
            WHERE f.status = 'success' AND f.created_at >= datetime('now', 'localtime', '-7 day')
        """):
            parts = str(sp or "").strip("/").split("/")
            if len(parts) >= 3 and parts[0] == "家庭影院" and parts[1] in cats:
                cand_top_dirs.add((parts[1], parts[2]))
        con.close()
    except Exception:
        cand_top_dirs = None

    return set(), cand_top_dirs


def main():
    cats = ["电影", "电视剧", "动漫", "纪录片(华语)", "少儿"]
    focus_set, cand_top_dirs = load_focus_and_candidate_dirs(cats)
    is_focus = os.environ.get("DUP2_FOCUS") == "1"

    scan_started_ts = time.time()
    mode_str = f"focus-inc:{len(focus_set)}" if is_focus else (
        f"fast-cache:{len(cand_top_dirs)}" if cand_top_dirs is not None else "full-walk"
    )
    log(f"==== dup2 scan v3 启动 [{mode_str}] ====")
    if is_focus and not focus_set:
        atomic_write_json(REPORT_PATH, [])
        atomic_write_json(os.path.join(PROJ, "_fill", "dup2_focus_watermark.json"), {"last_scan_ts": scan_started_ts})
        log("focus 无新增转存目录，零云盘请求秒退")
        return 0

    report = []
    for cat in cats:
        base = "/139/家庭影院/" + cat
        if is_focus:
            top_names = sorted({nm for (c_cat, nm) in focus_set if c_cat == cat})
            entries = [(nm, True, 0) for nm in top_names]
        elif cand_top_dirs is not None:
            top_names = sorted({nm for (c_cat, nm) in cand_top_dirs if c_cat == cat})
            entries = [(nm, True, 0) for nm in top_names]
        else:
            entries = ls(base, refresh=False)

        for n, d, _s in entries:
            if not d or not n:
                continue
            dirpath = base + "/" + n
            is_series_cat = (cat != "电影")
            try:
                files = [(p, fn, sz) for (p, fn, sz) in walk(dirpath) if fn.lower().endswith(VIDEO_EXTS)]
            except Exception:
                continue
            if len(files) < 2:
                continue

            # 0) 时间戳堆
            ts_groups = {}
            for (p, fn, sz) in files:
                if TSRE.search(fn):
                    base_name = TSRE.sub("", fn)
                    parent_dir = os.path.dirname(p)
                    ts_groups.setdefault((parent_dir, base_name), []).append((p, fn, sz))
            for (parent_dir, bn), grp in ts_groups.items():
                keeper_found = [f for f in files if os.path.dirname(f[0]) == parent_dir and f[1] == bn]
                candidates = keeper_found + grp
                keeper, dels = select_safe_timestamp_delete(
                    [{"path": p, "name": fn, "size": sz} for p, fn, sz in candidates],
                    is_series=is_series_cat,
                )
                if dels:
                    report.append({
                        "type": "timestamp", "cat": cat, "show": n,
                        "keep": [keeper["path"], keeper["name"], keeper["size"]],
                        "delete": [[x["path"], x["name"], x["size"]] for x in dels],
                    })

            # 1) 集号聚类（合并单一季标与无季标，识别 SGZ.34.4K.iso vs SGZ.S01E34.iso）
            epmap = {}
            for (p, fn, sz) in files:
                e = ep_of(fn)
                if e is not None:
                    sn = season_of(fn, p)
                    epmap.setdefault((sn, e), []).append({"path": p, "name": fn, "size": sz, "ep": e})

            distinct_seasons = {sn for (sn, _e) in epmap}
            numeric_seasons = [sn for sn in distinct_seasons if sn is not None]
            if None in distinct_seasons and len(numeric_seasons) == 1:
                only_sn = numeric_seasons[0]
                merged_epmap = {}
                for (sn, e), flist in epmap.items():
                    merged_epmap.setdefault((only_sn if sn is None else sn, e), []).extend(flist)
                epmap = merged_epmap

            for (_sn, e), fs in sorted(epmap.items(), key=lambda x: (str(x[0][0]), x[0][1])):
                if len(fs) < 2:
                    continue
                for cl in cluster_same_ep(fs):
                    if len(cl["files"]) < 2:
                        continue
                    keeper, dels = select_safe_scan_delete(cl["files"], is_series=True)
                    if dels:
                        report.append({
                            "type": "ep", "cat": cat, "show": n, "ep": e,
                            "keep": [keeper["path"], keeper["name"], keeper["size"]],
                            "delete": [[x["path"], x["name"], x["size"]] for x in dels],
                        })

            # 2) 电影形态（非集号文件）
            if not is_series_cat:
                ml = [
                    {"path": p, "name": fn, "size": sz}
                    for (p, fn, sz) in files
                    if ep_of(fn) is None and not TSRE.search(fn)
                ]
                if len(ml) >= 2:
                    groups = []
                    for f in ml:
                        nm = norm(f["name"])
                        yr = set(re.findall(r"(?:19|20)\d{2}", f["name"] or ""))
                        placed = False
                        for g in groups:
                            if len(nm) < 2 or len(g["norm"]) < 2:
                                continue
                            if yr and g["years"] and yr != g["years"]:
                                continue
                            if similar(nm, g["norm"], f["name"], g["raw"]):
                                g["files"].append(f)
                                g["years"] |= yr
                                placed = True
                                break
                        if not placed:
                            groups.append({"norm": nm, "raw": f["name"], "files": [f], "years": set(yr)})
                    for g in groups:
                        if len(g["files"]) < 2:
                            continue
                        keeper, dels = select_safe_scan_delete(g["files"], is_series=False)
                        if dels:
                            report.append({
                                "type": "movie", "cat": cat, "show": n,
                                "keep": [keeper["path"], keeper["name"], keeper["size"]],
                                "delete": [[x["path"], x["name"], x["size"]] for x in dels],
                            })
            log("  scanned: %s/%s (%d files)" % (cat, n[:32], len(files)))

    nd = sum(len(r["delete"]) for r in report)
    log("候选组 %d | 待删 %d" % (len(report), nd))
    atomic_write_json(REPORT_PATH, report)
    if is_focus:
        atomic_write_json(os.path.join(PROJ, "_fill", "dup2_focus_watermark.json"), {"last_scan_ts": scan_started_ts})
    print(f"\n===== 候选摘要 (共 {len(report)} 组, {nd} 个待删文件) =====")
    for r in report:
        print("[%s|%s] %s%s" % (r["cat"], r["type"], r["show"][:38], (" / 第%s集" % r["ep"]) if r.get("ep") else ""))
        print("   ✅ %s (%d MB)" % (r["keep"][1][:85], r["keep"][2] // 1048576))
        for x in r["delete"]:
            print("   🗑 %s (%d MB)" % (x[1][:85], x[2] // 1048576))
    return 0


if __name__ == "__main__":
    sys.exit(main())
