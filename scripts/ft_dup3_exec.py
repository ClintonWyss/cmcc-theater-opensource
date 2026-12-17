#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ft_dup3_exec.py v2 —— 安全执行 dup3 同体积重复与安全超集跨目录收敛 (2026-11-18 Phase-2 升级版)

升级：
1. 接入 ft_common.CasxClient 与 OpenListClient（消除裸 login）
2. 修复原版对子目录单独调用 lsdir-cache/refresh 遇到 CASX `scanned=0` 空操作导致已删文件 STRM 幽灵重现的问题：
   统一提交 `/家庭影院` 增量刷新 + STRM 生成 + `ft_strm_reencode.py` + `ft_placeholder_replay.py`
3. 支持 `--merge-superset`（UPG-05）：对 D 类同剧多目录中“保留目录集数 100% 覆盖旧目录、保留目录总体积更高且旧目录已无启用任务”的残留僵尸重复目录执行安全清理！
"""
import json
import os
import subprocess
import sys
import time
import sqlite3

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from lib.ft_common import CasxClient, OpenListClient, PROJ, atomic_write_json
from lib.ft_safety import (episode_coverage, snapshot_guard, serialized_main,
                           verify_media_pair, cloud_file_url, verify_deletion_pair)

REPORT = os.path.join(PROJ, "_fill", "dup3_report.json")
LOG = os.path.join(PROJ, "dup3_exec.log")
APPLY = "--apply" in sys.argv
MERGE_SUPERSET = "--merge-superset" in sys.argv
SAFE_CLASSES = ("A", "B", "D", "E") if MERGE_SUPERSET else ("A", "B", "E")

OL = OpenListClient()
CASX = CasxClient()


def log(msg):
    line = "[%s] %s" % (time.strftime("%F %T"), msg)
    print(line, flush=True)
    try:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def cloud_dir_of(d):
    return d if d.startswith("/139") else "/139" + d


def listing(d):
    r = OL.request("POST", "/api/fs/list", {"path": d, "password": "", "page": 1, "per_page": 2000, "refresh": False})
    if r.get("code") != 200:
        raise RuntimeError("目录读取失败，拒绝删除")
    out = {}
    for x in ((r.get("data") or {}).get("content") or []):
        if not x.get("is_dir"):
            out[x.get("name")] = int(x.get("size") or 0)
    return out


def currently_enabled(directory):
    directory = directory[4:] if directory.startswith("/139/") else directory
    with sqlite3.connect(f"file:{PROJ}/data/app.db?mode=ro", uri=True, timeout=10) as c:
        return c.execute("SELECT 1 FROM tasks WHERE enabled=1 AND rtrim(savepath,'/')=? LIMIT 1", (directory.rstrip("/"),)).fetchone() is not None


def group_covered(row, live_keeper, drops):
    if row.get("cls") != "D":
        return True
    for directory, files in drops.items():
        ok, _reason = episode_coverage(list(live_keeper.items()), files, row["keep"], directory)
        if not ok:
            return False
    return True


@serialized_main
def main():
    fresh, reason, meta = snapshot_guard()
    if not fresh:
        log("执行暂缓：" + reason)
        return 1
    if not os.path.exists(REPORT):
        log("缺少 %s（先跑 ft_dup3_audit.py）" % REPORT)
        return 1
    with open(REPORT, encoding="utf-8") as report_file:
        rep = json.load(report_file)
    if rep.get("safety_schema") != 2 or rep.get("snapshot_sha256") != meta.get("sha256") or time.time() - os.path.getmtime(REPORT) > 3600:
        log("审计报告过期或与完整快照不一致，拒绝执行")
        return 1

    plan = {}
    skipped = {"异体积": 0, "已不存在": 0, "体积不符": 0, "证据不足": 0}
    groups_done = 0
    verify_deadline = time.monotonic() + 120
    keep_guards = {}

    for cls in SAFE_CLASSES:
        for r in (rep.get(cls) or []):
            allow = bool(r.get("same_size")) or (cls == "D" and MERGE_SUPERSET and bool(r.get("superset_safe")))
            if cls == "D":
                allow = MERGE_SUPERSET and r.get("same_size") is True and r.get("superset_safe") is True
            if not allow:
                skipped["异体积"] += 1
                continue
            if cls in ("A", "E"):
                d = cloud_dir_of(r["dir"])
                cand = [(d, n, int(sz or 0)) for n, sz in r["delete"]]
            else:
                cand = []
                for x in r["delete"]:
                    if x.get("enabled"):
                        continue
                    dd = cloud_dir_of(x["dir"])
                    for n, sz in x["files"]:
                        cand.append((dd, n, int(sz or 0)))

            try:
                if cls in ("A", "E"):
                    keep_dir = cloud_dir_of(r["dir"])
                    keep_files = [r["keep"]]
                else:
                    keep_dir = cloud_dir_of(r["keep"])
                    keep_files = r.get("keep_files") or []
                live_keep = listing(keep_dir)
                if not keep_files or any(live_keep.get(n) != int(sz) for n, sz in keep_files):
                    raise ValueError("保留侧已变化")
                drops = {}
                for dd, n, sz in cand:
                    if cls in ("B", "D") and currently_enabled(dd):
                        raise ValueError("待删目录已有启用任务")
                    drops.setdefault(dd, []).append((n, sz))
                row = dict(r, cls=cls)
                if not group_covered(row, live_keep, drops):
                    raise ValueError("有独有集或版本不明")
                group_guards = {}
                for dd, n, sz in cand:
                    if time.monotonic() >= verify_deadline:
                        raise ValueError("本轮验证预算用完")
                    choices = [(kn, int(ks)) for kn, ks in keep_files if int(ks) == sz]
                    if cls == "D":
                        from lib.ft_common import ep_of, season_of
                        choices = [(kn, ks) for kn, ks in choices if (season_of(kn, keep_dir), ep_of(kn)) == (season_of(n, dd), ep_of(n))]
                    match = proof = None
                    for kn, ks in choices:
                        proof = verify_deletion_pair(OL, keep_dir + "/" + kn, dd + "/" + n, sz,
                            timeout=min(25, max(.1, verify_deadline-time.monotonic())))
                        if proof is not None:
                            match = kn
                            break
                    if match is None:
                        raise ValueError("全内容或稳定对象身份未能证明等价")
                    group_guards[(dd, n)] = (keep_dir, match, sz, proof)
                keep_guards.update(group_guards)
            except Exception as e:
                skipped["证据不足"] += 1
                log("转人工核对: %s" % str(e)[:80])
                continue

            cache = {}
            ok_any = False
            for dd, n, sz in cand:
                if dd not in cache:
                    cache[dd] = listing(dd)
                cur = cache[dd].get(n)
                if cur is None:
                    skipped["已不存在"] += 1
                    continue
                if cur != sz:
                    skipped["体积不符"] += 1
                    continue
                plan.setdefault(dd, {})[n] = sz
                ok_any = True
            if ok_any:
                groups_done += 1

    total = sum(len(v) for v in plan.values())
    totb = sum(sum(v.values()) for v in plan.values())
    log("== dup3_exec v2 计划: 待删 %d 文件 / %d 目录 | %.1f GB | 组 %d | DRY=%s ==" % (
        total, len(plan), totb / 2**30, groups_done, not APPLY
    ))
    if not APPLY or not total:
        return 0

    deleted = 0
    post_ok = True
    deleted_records = []
    for d, names in plan.items():
        nlist = list(names.keys())
        savepath = d[4:] if d.startswith("/139") else d
        dir_del = 0
        for n in nlist:
            kd, kn, ks, proof = keep_guards[(d, n)]
            if verify_deletion_pair(OL, kd + "/" + kn, d + "/" + n, ks, expected=proof) is None:
                log("删前完整对象复核失败，拒绝删除")
                continue
            try:
                result = OL.request("POST", "/api/fs/remove", {"dir": d, "names": [n]}, timeout=180)
                if isinstance(result, dict) and result.get("code") == 200:
                    deleted += 1
                    dir_del += 1
                    deleted_records.append({"savepath": savepath, "deleted_name": n})
                else:
                    log("删除未确认，保留待核对")
            except Exception as e:
                log("删除结果不明，不自动重试: %s" % type(e).__name__)
        log("删除 %s: %d/%d 个 OK" % (d, dir_del, len(nlist)))

    if deleted > 0:
        try:
            hook_f = os.path.join(PROJ, "_fill", "dup3_just_deleted.json")
            atomic_write_json(hook_f, deleted_records)
            subprocess.run(
                [sys.executable, os.path.join(PROJ, "scripts", "ft_rebound_guard.py"), "--apply", "--from-deleted", hook_f],
                cwd=PROJ, capture_output=True, text=True, timeout=90,
            )
            log("已执行 dup3 删后即时防回弹规则注入 (%d 条)" % len(deleted_records))
        except Exception as e:
            log("dup3 防回弹注入异常: %s" % type(e).__name__)
        try:
            from lib.ft_guards import purge_lsdir_cache_entries
            purged = purge_lsdir_cache_entries(deleted_records, db_path=os.path.join(PROJ, "data", "app.db"))
            log("已精准清理 dup3 lsdir_cache 残留行: %d" % purged)
        except Exception as e:
            log("dup3 lsdir_cache 精准清理异常（将继续刷新）: %s" % type(e).__name__)
        try:
            from casx_maintain import refresh_cache, generate_strm
            if not refresh_cache() or not generate_strm():
                raise RuntimeError("删除后刷新/生成失败")
            result = subprocess.run([sys.executable, os.path.join(PROJ, "scripts", "ft_strm_publish.py")],
                                    cwd=PROJ, capture_output=True, timeout=180)
            if result.returncode not in (0, 75):
                raise RuntimeError("ft_strm_publish.py failed rc=%s" % result.returncode)
        except Exception as e:
            post_ok = False
            log("刷新/生成失败 %s" % type(e).__name__)

    return 0 if deleted == total and post_ok else 1


if __name__ == "__main__":
    sys.exit(main())
