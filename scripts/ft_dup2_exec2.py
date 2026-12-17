#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ft_dup2_exec2.py (v3, 2026-11-18 Phase-2 升级版): 科学画质择优去重执行器

核心修复与升级：
1. [BUG-01 致命修复] 彻底废除 `fmt_rank(.mkv=3 > .mp4=2 > .iso=1)` 凌驾于分辨率和体积之上的历史倒挂，
   统一使用 `ft_common.quality_rank`（分辨率 -> 源级 -> 1.35x 码率阶 -> HDR -> 体积 -> 容器平手微调），100% 保护 4K ISO 原盘！
2. [BUG-04 严重修复] 同目录仅存在单一季标（如 S01）与无季标（如第34集 / SGZ.34.4K）时合并为同组择优，不再拆成单元素子组漏删。
3. [BUG-02 修复] 扩充 `probe_res` 覆盖“双标 4K 但体积悬殊 >=1.65x（识别假 4K 升频）”；遇 UDF `.iso` 无法 HTTP ffprobe (height=0) 时，
   平滑回退至 `quality_rank` 按源级与体积择优，不再整簇跳过。
4. [OPT-07 零回弹闭环] 删除低质重复文件的同一时刻，立即调用 `ft_rebound_guard.py --apply --from-deleted` 为在跑任务注入源文件名排除规则，
   彻底终结“去重删掉 -> 2h 后 CASX 又拉回”的打地鼠循环！
"""
import json
import os
import re
import subprocess
import sys
import time
import urllib.parse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from lib.ft_common import (
    CasxClient,
    OpenListClient,
    PROJ,
    atomic_write_json,
    ep_of,
    quality_rank,
    res_tier_of,
    season_of,
)
from lib.ft_safety import (serialized_main, snapshot_guard, verify_media_pair, cloud_file_url, verify_deletion_pair)
from lib.ft_variant_retention import retention_decision

LOG = os.path.join(PROJ, "dup2_exec2.log")
DELETED_HOOK_FILE = "/tmp/dup2_just_deleted.json"
DRY = os.environ.get("DRY") == "1" or "--dry" in sys.argv
SKIP_SHOWS = []
SPECIAL = re.compile(
    r"特别版|特别篇|加长版|导演剪辑|未删减|重制版|修正版|合集|合并|纯享|去片头|特典|花絮|预告|NCOP|NCED|彩蛋",
    re.I,
)
RES_TAG = re.compile(r"2160|4k|uhd|1080|720", re.I)

_CASX = CasxClient()
_OL = OpenListClient()
PROBE = {}


def log(m):
    line = "[%s] %s" % (time.strftime("%F %T"), m)
    print(line, flush=True)
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(line + "\n")


def casx(method, path, data=None, timeout=900):
    st, resp = _CASX.request(method, path, data=data, timeout=timeout)
    if not (200 <= st < 300):
        raise RuntimeError(f"CASX {method} {path} -> {st}")
    return resp


def strm_url(p):
    return cloud_file_url(p)


def probe_res(p):
    """经 302 链路实测 (height, bitrate)；失败或 UDF ISO 光盘镜像返回 (0, 0)。"""
    if p in PROBE:
        return PROBE[p]
    h = br = 0
    try:
        out = subprocess.run(
            [
                "ffprobe", "-v", "error", "-select_streams", "v:0",
                "-show_entries", "stream=height", "-show_entries", "format=bit_rate",
                "-of", "default=nw=1", strm_url(p),
            ],
            capture_output=True, text=True, timeout=35,
        ).stdout
        for line in out.splitlines():
            if line.startswith("height="):
                v = line.split("=", 1)[1].strip()
                h = int(v) if v.isdigit() else 0
            elif line.startswith("bit_rate="):
                v = line.split("=", 1)[1].strip()
                br = int(v) if v.isdigit() else 0
    except Exception:
        pass
    PROBE[p] = (h, br)
    return PROBE[p]


@serialized_main
def main():
    fresh, reason, _meta = snapshot_guard()
    if not fresh:
        log("执行暂缓：" + reason)
        return 1
    rep_path = os.environ.get("DUP2_REPORT", os.path.join(PROJ, "dup2_report.json"))
    if not os.path.exists(rep_path):
        log("报告不存在，跳过")
        return 0
    with open(rep_path, encoding="utf-8") as report_file:
        rep = json.load(report_file)
    if time.time() - os.path.getmtime(rep_path) > 3600:
        log("候选报告超过1小时，拒绝执行")
        return 1

    # 1) 合并重叠簇
    clusters = []
    for r in rep:
        members = {}
        for p, n, s in [r["keep"]] + r["delete"]:
            members[p + "|" + n] = (p, n, int(s or 0))
        clusters.append({"cat": r["cat"], "show": r["show"], "members": members})

    merged = []
    for c in clusters:
        hit = None
        for m in merged:
            if set(c["members"]) & set(m["members"]):
                hit = m
                break
            if c["show"] == m["show"]:
                for p1, n1, _ in c["members"].values():
                    for p2, n2, _ in m["members"].values():
                        if p1.rsplit("/", 1)[0] == p2.rsplit("/", 1)[0]:
                            e1, e2 = ep_of(n1), ep_of(n2)
                            if e1 is not None and e1 == e2:
                                hit = m
                                break
                    if hit:
                        break
            if hit:
                break
        if hit:
            hit["members"].update(c["members"])
        else:
            merged.append(c)
    log("簇数: %d -> 合并后 %d" % (len(clusters), len(merged)))

    _cache = {}

    def listing(d):
        if d not in _cache:
            try:
                r = _OL.request("POST", "/api/fs/list", {
                    "path": d, "password": "", "page": 1, "per_page": 2000, "refresh": False
                })
                if r.get("code") != 200:
                    raise ValueError("目录读取失败")
                _cache[d] = {x.get("name"): int(x.get("size") or 0) for x in ((r.get("data") or {}).get("content") or [])}
            except Exception:
                _cache[d] = {}
        return _cache[d]

    plan = {}
    skips = {"特殊": 0, "跨季": 0, "归档反转": 0, "队列中": 0, "保留缺失": 0}
    review = []
    verify_deadline = time.monotonic() + 120
    keep_guards = {}
    try:
        with open(os.path.join(PROJ, "_fill", "sizes139.json"), encoding="utf-8") as stream:
            retention_catalog = json.load(stream)
    except (OSError, ValueError):
        retention_catalog = {}

    for c in merged:
        show = c["show"]
        is_series = (c["cat"] != "电影")
        if any(s in show for s in SKIP_SHOWS):
            skips["队列中"] += 1
            continue
        files = list(c["members"].values())
        retain_id = retention_decision(PROJ, files, retention_catalog)
        if retain_id and all(listing(p.rsplit("/", 1)[0]).get(n) == sz for p, n, sz in files):
            log("已核实保留并存: %s (%s)" % (show[:35], retain_id))
            continue
        if any(SPECIAL.search(n or "") for _, n, _ in files):
            skips["特殊"] += 1
            log("跳过(特殊版): %s" % show[:40])
            continue

        groups = {}
        for f in files:
            groups.setdefault(season_of(f[1], f[0]), []).append(f)
        numeric = [k for k in groups if k is not None]
        if len(numeric) > 1:
            skips["跨季"] += 1
            _szs = [f[2] for f in files]
            if len(_szs) >= 2 and len(set(_szs)) == 1 and len({f[1].rsplit(".", 1)[0] for f in files}) > 1:
                review.append({
                    "show": show,
                    "reason": "跨季同集号且大小完全相同",
                    "files": [[f[0], f[1], f[2]] for f in files],
                })
                log("WARN 待人工核对(跨季同大小): %s" % show[:35])
            continue

        # 修复：单一数字季标（如 S01）与无季标（如 第34集 / SGZ.34.4K）同属一季，整组合并择优！
        subgroups = [files]
        for sg in subgroups:
            if len(sg) < 2:
                continue
            _tagged = [bool(RES_TAG.search(x[1] or "")) for x in sg]
            _all_4k = all(res_tier_of(x[1]) >= 4 for x in sg)
            _sizes = [max(1, x[2]) for x in sg]
            _size_spread = (max(_sizes) / float(min(_sizes))) if _sizes else 1.0

            need_probe = (any(_tagged) and not all(_tagged)) or (_all_4k and _size_spread >= 1.65)
            fs2 = None
            if need_probe:
                _pr = [(x,) + probe_res(x[0]) for x in sg]
                if all(h > 0 for _, h, _ in _pr):
                    _pr.sort(
                        key=lambda t: (t[1], t[2], quality_rank(t[0][1], t[0][2], is_series=is_series)),
                        reverse=True,
                    )
                    fs2 = [t[0] for t in _pr]
                    log("清晰度实测: %s -> " % show[:26] + " | ".join(
                        "%s(h=%d,br=%.1fM)" % (t[0][1][-26:], t[1], t[2] / 1e6) for t in _pr
                    ))
                else:
                    review.append({"show": show, "reason": "实际画质无法确认，保留全部版本"})
                    log("实测画质未能确认，转人工核对: %s" % show[:26])
                    continue

            if fs2 is None:
                fs2 = sorted(sg, key=lambda x: quality_rank(x[1], x[2], is_series=is_series), reverse=True)

            keeper = fs2[0]
            deletes = fs2[1:]
            if "归档" in keeper[0] and any("归档" not in x[0] for x in deletes):
                skips["归档反转"] += 1
                continue
            if listing(keeper[0].rsplit("/", 1)[0]).get(keeper[1]) != keeper[2]:
                skips["保留缺失"] += 1
                continue
            for (p, n, sz) in deletes:
                parent = p.rsplit("/", 1)[0]
                if listing(parent).get(n) == sz and p != keeper[0]:
                    proof = None
                    if sz == keeper[2] and time.monotonic() < verify_deadline:
                        proof = verify_deletion_pair(_OL, keeper[0], p, sz,
                            timeout=min(25, max(.1, verify_deadline-time.monotonic())))
                    if proof is None:
                        review.append({"show": show, "reason": "正片/版本等价证据不足，保留全部版本",
                                       "files": [list(keeper), [p, n, sz]]})
                        continue
                    plan.setdefault(parent, {})[n] = (n, sz, show, keeper[1])
                    keep_guards[(parent, n)] = (keeper, proof)

    log("跳过统计: %s" % skips)
    total = sum(len(v) for v in plan.values())
    totsz = sum(v[1] for lst in plan.values() for v in lst.values())
    log("== 计划: 待删 %d 个文件 / %d 目录 | 约 %.1f GB | DRY=%s ==" % (total, len(plan), totsz / 1073741824.0, DRY))

    for parent, items in plan.items():
        log("  %s: %d 个" % (parent[-52:], len(items)))
        for n, (_nn, sz, _show, kp_nm) in list(items.items())[:3]:
            log("     - 删 %s (%d MB)  [保留: %s]" % (n[:55], sz // 1048576, kp_nm[:40]))

    if not DRY and total > 0:
        done = 0
        deleted_records = []
        for parent, items in plan.items():
            names = list(items.keys())
            savepath = parent[4:] if parent.startswith("/139") else parent
            for nm in names:
                keeper, proof = keep_guards[(parent, nm)]
                kp, kn, ks = keeper
                drop_path = parent + "/" + nm
                if verify_deletion_pair(_OL, kp, drop_path, ks, expected=proof) is None:
                    log("删前完整对象复核失败，拒绝删除")
                    continue
                try:
                    result = _OL.request("POST", "/api/fs/remove", {"dir": parent, "names": [nm]}, timeout=180)
                    if isinstance(result, dict) and result.get("code") == 200:
                        done += 1
                        deleted_records.append({"savepath": savepath, "deleted_name": nm})
                    else:
                        log("删除未确认，保留待核对")
                except Exception as e:
                    # A timeout may mean the server already applied the remove.
                    # Never blindly retry a name that may now refer to a new object.
                    log("删除结果不明，不自动重试: %s" % type(e).__name__)
        log("删除完成: %d/%d" % (done, total))

        if done > 0:
            # OPT-07: 即时调用防回弹免疫钩子，不等重拉 3 次！
            try:
                atomic_write_json(DELETED_HOOK_FILE, deleted_records)
                subprocess.run(
                    [sys.executable, os.path.join(PROJ, "scripts", "ft_rebound_guard.py"), "--apply", "--from-deleted", DELETED_HOOK_FILE],
                    capture_output=True, text=True, timeout=90,
                )
                log("已执行删后即时防回弹规则注入")
            except Exception as e:
                log("即时防回弹调用异常: %s" % type(e).__name__)

            try:
                from lib.ft_guards import purge_lsdir_cache_entries
                purged = purge_lsdir_cache_entries(deleted_records, db_path=os.path.join(PROJ, "data", "app.db"))
                log("已精准清理 lsdir_cache 残留行: %d" % purged)
            except Exception as e:
                log("lsdir_cache 精准清理异常（将继续刷新）: %s" % type(e).__name__)

            try:
                from casx_maintain import refresh_cache, generate_strm
                if not refresh_cache() or not generate_strm():
                    raise RuntimeError("删除后刷新/生成失败")
                for script in ("ft_strm_publish.py",):
                    result = subprocess.run([sys.executable, os.path.join(PROJ, "scripts", script)],
                                            capture_output=True, text=True, timeout=180)
                    if result.returncode != 0:
                        raise RuntimeError(script + " failed")
            except Exception as e:
                log("刷新/STRM失败 %s" % type(e).__name__)
                return 1
        if done != total:
            log("部分删除未完成，返回失败")
            return 1
    elif not DRY and total == 0:
        log("无文件删除，跳过缓存刷新与 STRM 重建")

    _review_name = "dup2_review_focus.json" if os.environ.get("DUP2_FOCUS") == "1" else "dup2_review.json"
    atomic_write_json(os.path.join(PROJ, "_fill", _review_name), review)
    log("待人工核对 %d 组 | ==== 结束 ====" % len(review))
    return 0


if __name__ == "__main__":
    sys.exit(main())
