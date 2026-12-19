#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ft_rebound_guard.py v2 —— 删后回弹守门器 (2026-11-18 Phase-2 升级版)

彻底修复原版三大漏洞：
1. [BUG-13 修复] CASX 的 `task.pattern` 匹配的是分享源侧原始文件名 `origin_name`，原版误用重命名后的 `target_name`
   构造排除正则导致源目不同名时完全失效！现联合读取 `origin_name` 与 `target_name` 精准拦截源侧旧文件名。
2. [BUG-13 修复] 原版遇到任务已有默认负向过滤 pattern（`^(?!...)`）或含 1 个 uncovered 文件就整单放弃；
   现支持在既有负向断言头部无损追加 `(?!escaped_origin)`，不再因默认守护规则而放弃止损！
3. [OPT-07 即时免疫] 新增 `--from-deleted <json>` 模式，供 `ft_dup2_exec2` 删除重复文件当刻直接调用，
   实现『删一次即永久免疫回弹』，无需再等反复拉取 3 次浪费 6 小时和云盘配额！
"""
import json
import os
import re
import sqlite3
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from lib.ft_common import CasxClient, DB_PATH, PROJ, atomic_write_json, ep_of, season_of

OUT = os.path.join(PROJ, "_fill", "rebound_report.json")
LOG = os.path.join(PROJ, "_fill", "rebound.log")
CLIENT = CasxClient()


def log(msg):
    line = "[%s] %s" % (time.strftime("%F %T"), msg)
    print(line, flush=True)
    try:
        os.makedirs(os.path.dirname(LOG), exist_ok=True)
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def ep_pair(name, path=""):
    e = ep_of(name)
    if e is None:
        return None
    sn = season_of(name, path) or 1
    return (sn, e)


def _safe_regex_literal(text):
    r"""构造免疫 CASX PATCH 二次转义的字面量（用 [.] 代替 \.，保留普通空格）。"""
    out = []
    for ch in str(text or ""):
        if ch == ".":
            out.append("[.]")
        elif ch in r"^$*+?{}[]\|()":
            out.append("\\" + ch)
        else:
            out.append(ch)
    return "".join(out)


def _fits_casx_pattern(pat):
    return isinstance(pat, str) and len(pat) <= 180 and len(pat.encode("utf-8")) <= 255


def merge_negative_pattern(existing_pat, block_names):
    """将需要排除的精确源文件名无损合并入无 pattern 或既有 `^(?!...).+$` 负向过滤规则中（严格遵守 180字符/255字节与 [.] 纪律）。"""
    if not block_names:
        return None
    lookaheads = "".join(f"(?!{_safe_regex_literal(nm)}$)" for nm in sorted(set(block_names)))
    ep = str(existing_pat or "").strip()
    if not ep:
        pat = f"^{lookaheads}.+$"
    elif ep.startswith("(?i)^(?!") and (ep.endswith(".*$") or ep.endswith(".+$") or ep.endswith(".+")):
        pat = "(?i)^" + lookaheads + ep[5:]
    elif ep.startswith("^(?!") and (ep.endswith(".*$") or ep.endswith(".+$") or ep.endswith(".+")):
        pat = "^" + lookaheads + ep[1:]
    else:
        return None
    if not _fits_casx_pattern(pat):
        return None

    try:
        rx = re.compile(pat)
    except re.error:
        return None
    if any(rx.match(nm) for nm in block_names):
        return None
    return pat


def run_instant_from_deleted(deleted_json_path, apply=True):
    """由 ft_dup2_exec2 删完文件立即触发：定位指向该 savepath 的在跑任务并排除对应 origin_name。"""
    try:
        records = json.load(open(deleted_json_path, encoding="utf-8"))
    except Exception:
        return 0
    if not records:
        return 0

    con = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=20)
    con.row_factory = sqlite3.Row
    tasks = [
        dict(r) for r in con.execute(
            "SELECT id, taskname, savepath, pattern, replace, enabled FROM tasks WHERE enabled=1"
        )
    ]
    # 映射 (task_id, target_name) -> origin_name
    by_sp = {}
    for rec in records:
        sp = str(rec.get("savepath") or "").rstrip("/")
        nm = str(rec.get("deleted_name") or "")
        if sp and nm:
            by_sp.setdefault(sp, set()).add(nm)

    immunized = 0
    for t in tasks:
        sp = str(t.get("savepath") or "").rstrip("/")
        del_names = by_sp.get(sp)
        if not del_names or t.get("replace"):
            continue
        origins = set(del_names)
        for dnm in del_names:
            for (orig,) in con.execute("""
                SELECT DISTINCT f.origin_name
                FROM task_execution_files f
                JOIN task_executions e ON e.id = f.task_execution_id
                WHERE e.task_id = ? AND (f.target_name = ? OR f.origin_name = ?)
            """, (t["id"], dnm, dnm)):
                if orig:
                    origins.add(orig)
        new_pat = merge_negative_pattern(t.get("pattern"), origins)
        if not new_pat or new_pat == t.get("pattern"):
            continue
        if apply:
            st, _ = CLIENT.request("PATCH", f"/tasks/{t['id']}", {"pattern": new_pat})
            if st == 200:
                immunized += 1
                log(f"[instant-guard] 任务 #{t['id']} ({t['taskname'][:26]}) 已即时排除 {len(origins)} 个已删低质源文件")
    con.close()
    return immunized


from lib.ft_safety import serialized_main

@serialized_main
def main():
    apply = "--apply" in sys.argv
    if "--from-deleted" in sys.argv:
        idx = sys.argv.index("--from-deleted")
        if idx + 1 < len(sys.argv):
            return 0 if run_instant_from_deleted(sys.argv[idx + 1], apply=apply) >= 0 else 1

    days = int(sys.argv[sys.argv.index("--days") + 1]) if "--days" in sys.argv else 7
    mins = int(sys.argv[sys.argv.index("--min") + 1]) if "--min" in sys.argv else 3

    con = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=30)
    con.row_factory = sqlite3.Row
    cur = con.cursor()
    reps = [dict(r) for r in cur.execute("""
        SELECT e.task_id tid, f.origin_name orig, f.target_name tn, COUNT(*) cc, MAX(f.created_at) last_at
        FROM task_execution_files f JOIN task_executions e ON e.id=f.task_execution_id
        WHERE f.status='success' AND f.created_at >= datetime('now', 'localtime', ?)
        GROUP BY e.task_id, f.origin_name, f.target_name HAVING cc >= ?
        ORDER BY cc DESC
    """, (f"-{days} day", mins))]

    tasks = {r["id"]: dict(r) for r in cur.execute(
        "SELECT id, taskname, savepath, pattern, replace, enabled FROM tasks"
    )}
    cache = {}
    for r in cur.execute("SELECT full_path, name FROM drive_account_lsdir_cache WHERE is_dir=0"):
        fp = r["full_path"] or ""
        d, _, nm = fp.rpartition("/")
        cache.setdefault(d, []).append(nm)
    con.close()

    by_task = {}
    for r in reps:
        t = tasks.get(r["tid"])
        if t and t.get("enabled"):
            by_task.setdefault(r["tid"], []).append(r)

    findings = []
    applied = []
    for tid, rows in by_task.items():
        t = tasks[tid]
        sp = (t.get("savepath") or "").rstrip("/")
        names = cache.get(sp) or cache.get("/家庭影院" + sp) or []
        epmap = {}
        for n in names:
            ep_k = ep_pair(n, sp)
            if ep_k:
                epmap.setdefault(ep_k, []).append(n)

        covered, uncovered = [], []
        for r in rows:
            ep_k = ep_pair(r["tn"], sp) or ep_pair(r["orig"], sp)
            others = [n for n in epmap.get(ep_k, []) if n != r["tn"]] if ep_k else []
            if others:
                covered.append({
                    "origin": r["orig"] or r["tn"],
                    "file": r["tn"],
                    "ep": ep_k,
                    "times": r["cc"],
                    "covered_by": others[:2],
                })
            else:
                uncovered.append({"origin": r["orig"], "file": r["tn"], "ep": ep_k, "times": r["cc"]})

        rec = {
            "task_id": tid,
            "taskname": t.get("taskname"),
            "savepath": sp,
            "existing_pattern": t.get("pattern"),
            "covered": covered,
            "uncovered": uncovered,
        }
        findings.append(rec)

        if not covered or t.get("replace"):
            continue
        block_origins = [str(c["origin"] or c["file"]) for c in covered if (c.get("origin") or c.get("file"))]
        pat = merge_negative_pattern(t.get("pattern"), block_origins)
        if not pat or pat == t.get("pattern"):
            rec["skip_reason"] = "pattern 无法安全合并或已包含"
            continue
        rec["suggested_pattern"] = pat
        if apply:
            st_code, _ = CLIENT.request("PATCH", f"/tasks/{tid}", {"pattern": pat})
            rec["applied"] = (st_code == 200)
            applied.append({"task_id": tid, "status": st_code, "pattern": pat})
            log(f"apply #{tid} pattern={pat[:100]} -> {st_code}")

    report = {
        "ts": time.strftime("%FT%T"),
        "days": days,
        "min": mins,
        "repeat_rows": len(reps),
        "tasks": findings,
        "applied": applied,
    }
    atomic_write_json(OUT, report)
    log("rebound_guard v2 完成: 反复转存 %d 文件 / 涉及任务 %d；已应用止损 %d" % (len(reps), len(findings), len(applied)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
