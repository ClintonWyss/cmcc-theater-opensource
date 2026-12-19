#!/usr/bin/env python3
"""Automatically remove proven lower-resolution copies, one episode at a time.

Exact-byte duplicates are still handled by dup2/dup3. This companion verifies
identity, real streams, duration and track coverage before a quality upgrade.
"""

# REWORK1_R5_7C: entry-point quarantine before ALL business imports.
if __name__ == "__main__":
    import json as _rework_json
    print(_rework_json.dumps({"task_id": "REWORK1_R5_7C", "job": "quality_cleanup", "mode": "blocked_dry_run", "business_chain_entered": False, "production_io": False}))
    raise SystemExit(0)

import argparse
import collections
import json
import os
import re
import sqlite3
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from lib.ft_common import (PROJ, DB_PATH, VIDEO_EXTS, CasxClient, OpenListClient,
                           atomic_write_json, ep_of, season_of, edition_key)
from lib.ft_safety import serialized_main, snapshot_guard
from lib.ft_quality import inspect_quality, quality_dominates, strict_same_identity, split_part_tag
from lib.ft_quality_compensation import ExclusionTransaction, require_clean_journal

REVIEW_COOLDOWN_SEC = 7 * 86400
REPORT = os.path.join(PROJ, "_fill", "quality_cleanup.json")
LOG = os.path.join(PROJ, "_fill", "quality_cleanup.log")


def log(message):
    line = "[%s] %s" % (time.strftime("%F %T"), message)
    print(line, flush=True)
    try:
        st_out = os.fstat(sys.stdout.fileno())
        if os.path.exists(LOG):
            st_log = os.stat(LOG)
            if st_out.st_ino == st_log.st_ino and st_out.st_dev == st_log.st_dev:
                return
    except Exception:
        pass
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(line + "\n")


def candidate_groups(rows):
    """Group inside actual directories first; cross-directory pairs need identity.

    No directory is ever deleted just because another has more episodes.
    """
    directories = collections.defaultdict(list)
    for path, name, size in rows:
        if not str(name).lower().endswith(VIDEO_EXTS) or int(size or 0) <= 0:
            continue
        if not path.startswith("/家庭影院/"):
            continue
        parent = path.rsplit("/", 1)[0]
        directories[parent].append({"path": "/139" + path, "name": name, "size": int(size), "parent": parent})
    groups = collections.defaultdict(dict)
    for parent, files in directories.items():
        parts = parent.strip("/").split("/")
        category = parts[1] if len(parts) > 1 else ""
        is_series = category in ("电视剧", "动漫") or any(re.search(r"[Ss]\d+[Ee]\d+", x["name"]) for x in files)
        seasons = {season_of(x["name"], parent) for x in files} - {None}
        default_season = next(iter(seasons)) if len(seasons) == 1 else (1 if not seasons else None)
        for item in files:
            item.update(is_series=is_series, default_season=default_season)
            if is_series:
                ep = ep_of(item["name"])
                if ep is None:
                    continue
                _sn = season_of(item["name"], parent)
                season = _sn if _sn is not None else default_season
                # An implicit season is safe only within the same physical dir.
                local = ("local", parent, season, ep)
                groups[local][item["path"]] = item
                tmdb = re.findall(r"\{tmdb(?:id)?-(\d+)\}", parent, re.I)
                years = re.findall(r"(?<!\d)(?:19|20)\d{2}(?!\d)", parent)
                cross_identity = "tmdb:" + tmdb[-1] if tmdb else (edition_key(parts[-1]) + ":" + years[-1] if years else "")
                if cross_identity and season_of(item["name"], parent) is not None:
                    part = split_part_tag(parts[-1]) or split_part_tag(item["name"])
                    groups[("cross", category, cross_identity, season, part, ep)][item["path"]] = item
            else:
                groups[("local_movie", parent)][item["path"]] = item
                tmdb_m = re.findall(r"\{tmdb(?:id)?-(\d+)\}", parent, re.I)
                if tmdb_m:
                    part_m = split_part_tag(parts[-1]) or split_part_tag(item["name"])
                    groups[("cross_movie", category, "tmdb:" + tmdb_m[-1], part_m)][item["path"]] = item
    # Deduplicate groups and avoid large collections/ambiguous mixed directories.
    unique = {}
    for key, group in groups.items():
        if 1 < len(group) <= 8:
            values = sorted(group.values(), key=lambda x: x["path"])
            unique["|".join(x["path"] for x in values)] = values
    return sorted(unique.items())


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


def merge_upgrade_exclusion(existing, blocked, allowed):
    """Insert exact source exclusions without changing captures or old rules (CASX <=180 chars / [.] safe)."""
    original = str(existing or "")
    match = re.match(r"^((?:\(\?[imsx]+\))*)\^", original)
    if original and not match:
        return None
    try:
        old_rx = re.compile(original or r"^.*$")
        prefix = match.group(1) + "^" if match else "^"
        tail = original[match.end():] if match else ".*$"
        guards = "".join("(?!" + _safe_regex_literal(x) + "$)" for x in sorted(set(blocked)))
        proposed = prefix + guards + tail
        if len(proposed) > 180 or len(proposed.encode("utf-8")) > 255:
            return None
        new_rx = re.compile(proposed)
        if any(new_rx.search(x) for x in blocked):
            return None
        if not allowed or any(bool(new_rx.search(x)) != bool(old_rx.search(x)) for x in allowed):
            return None
        return proposed
    except re.error:
        return None


def exclusion_plan(con, drop, keep):
    """Map target names back to actual source names, including rename tasks."""
    con.row_factory = sqlite3.Row
    tasks = [dict(r) for r in con.execute("SELECT id,savepath,pattern,replace FROM tasks WHERE enabled=1")]
    plan = []
    for task in tasks:
        sp = str(task["savepath"] or "").rstrip("/")
        if not sp or not (drop["parent"] == sp or drop["parent"].startswith(sp + "/")):
            continue
        rows = [dict(r) for r in con.execute("""
            SELECT DISTINCT f.origin_name,f.target_name,f.relative_dir
            FROM task_execution_files f JOIN task_executions e ON e.id=f.task_execution_id
            WHERE e.task_id=? AND f.status='success'
        """, (task["id"],))]
        relative = drop["parent"][len(sp):].strip("/")
        relevant = [r for r in rows if str(r.get("relative_dir") or "").strip("/") == relative]
        blocked = {r["origin_name"] for r in relevant if (r.get("target_name") or r.get("origin_name")) == drop["name"] and r.get("origin_name")}
        if not blocked:
            return None, "启用任务缺少源目标名称映射，拒绝删后回弹"
        if any(r.get("origin_name") in blocked and
               str(r.get("relative_dir") or "").strip("/") != relative for r in rows):
            return None, "其他季或目录复用源文件名，拒绝全局排除"
        keep_origins = {r["origin_name"] for r in relevant if (r.get("target_name") or r.get("origin_name")) == keep["name"] and r.get("origin_name")}
        if blocked & keep_origins:
            return None, "两版本源名相同，不能安全排除"
        allowed = sorted({r["origin_name"] for r in relevant if r.get("origin_name") not in blocked and r.get("origin_name")})
        if keep["parent"] == drop["parent"] and not keep_origins:
            # The current keeper may have come from a different task. Its exact
            # basename still needs to remain accepted under unchanged rules.
            allowed.append(keep["name"])
        allowed.extend(["S01E9999.future.mkv", "第9999集 4K.mkv"])
        proposed = merge_upgrade_exclusion(task.get("pattern"), blocked, allowed)
        if proposed is None:
            return None, "源侧排除规则无法无损合并"
        plan.append({"task_id": task["id"], "old": task.get("pattern") or "", "new": proposed})
    return plan, "ok"


def apply_exclusions(client, plan, deadline=None, transaction=None):
    """No unjournaled task PATCH; legacy direct callers fail closed."""
    if transaction is None:
        raise RuntimeError("durable exclusion transaction required")
    if transaction.record["plan"] != [dict(item) for item in plan]:
        raise ValueError("journal/plan mismatch")
    return transaction.apply(client, deadline=deadline)


def live_listing(client, parent, timeout=20):
    result = client.fs_list("/139" + parent, per_page=5000, refresh=False, timeout=timeout)
    if result.get("code") != 200:
        raise ValueError("目录实时读取失败")
    data = result.get("data") or {}
    content = data.get("content") or []
    if int(data.get("total") or len(content)) > len(content):
        raise ValueError("目录分页不完整")
    return {x["name"]: int(x.get("size") or 0) for x in content if not x.get("is_dir")}


def _backfill_zero_sizes(rows, snap_path="/tmp/sizes139.json"):
    """对 CASX 目录缓存中暂时为 size=0 的文件，使用完整云端快照补齐真实体积，消除洗版/去重盲区。"""
    if not any(int(sz or 0) <= 0 for _, _, sz in rows):
        return rows
    try:
        with open(snap_path, encoding="utf-8") as f:
            snap = json.load(f)
    except Exception:
        return rows
    out = []
    for fp, nm, sz in rows:
        isz = int(sz or 0)
        if isz <= 0 and isinstance(snap, dict):
            alt = snap.get("/139" + str(fp)) or snap.get(str(fp)) or 0
            if type(alt) is int and alt > 0:
                isz = alt
        out.append((fp, nm, isz))
    return out


def main(argv=None):
    # R5_7C_RESUME: quarantine imported main too, before locks or business I/O.
    print(json.dumps({"task_id": "R5_7C_RESUME", "job": "quality_cleanup", "mode": "blocked_dry_run", "business_chain_entered": False, "production_io": False}))
    return 0
    # Legacy implementation below remains unreachable; no production reenable.
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--budget", type=float, default=120)
    parser.add_argument("--limit", type=int, default=8)
    args = parser.parse_args(argv)
    require_clean_journal(os.path.join(PROJ, "_fill", "quality_cleanup_compensation"))
    good, reason, meta = snapshot_guard()
    if not good:
        log("画质清理暂缓：" + reason)
        return 1
    started = time.monotonic()
    deadline = started + max(1, args.budget)
    planning_deadline = started + max(1, args.budget * .65)
    with sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=10) as con:
        rows = con.execute("SELECT full_path,name,size FROM drive_account_lsdir_cache WHERE is_dir=0 AND full_path LIKE '/家庭影院/%'").fetchall()
    rows = _backfill_zero_sizes(rows)
    groups = candidate_groups(rows)
    try:
        with open(REPORT, encoding="utf-8") as f:
            previous = json.load(f)
    except (OSError, ValueError):
        previous = {}
    cursor = str(previous.get("cursor") or "")
    groups = [x for x in groups if x[0] > cursor] + [x for x in groups if x[0] <= cursor]
    prev_reviews = {}
    now_ts = time.time()
    for rv in (previous.get("review") or []):
        if not isinstance(rv, dict):
            continue
        sig = rv.get("group_sig")
        ts_r = float(rv.get("reviewed_at") or previous.get("generated_at") or 0)
        if sig and (now_ts - ts_r) < REVIEW_COOLDOWN_SEC:
            prev_reviews[sig] = rv

    plans, review = [], []
    selected_drops = set()
    next_cursor = cursor
    processed_groups = 0
    for key, files in groups:
        if time.monotonic() >= planning_deadline or len(plans) >= args.limit:
            break
        next_cursor = key
        group_sig = "|".join(f"{x['path']}:{int(x.get('size') or 0)}" for x in sorted(files, key=lambda i: i["path"]))
        if group_sig in prev_reviews:
            review.append(prev_reviews[group_sig])
            continue
        processed_groups += 1
        quality = {}
        for item in files:
            remaining = planning_deadline-time.monotonic()
            if remaining < 1:
                break
            quality[item["path"]] = inspect_quality(item["path"], item["size"], timeout=min(20, remaining))
        for drop in files:
            if drop["path"] in selected_drops or len(plans) >= args.limit:
                continue
            possible = []
            for keep in files:
                if keep["path"] == drop["path"] or keep["path"] in selected_drops:
                    continue
                if not strict_same_identity(keep["path"], drop["path"], drop["is_series"],
                                            default_season=drop["default_season"]):
                    continue
                dominates, why = quality_dominates(quality.get(keep["path"], {}), quality.get(drop["path"], {}))
                if dominates:
                    possible.append(keep)
            if not possible:
                continue
            possible.sort(key=lambda x: (quality[x["path"]].get("width", 0)*quality[x["path"]].get("height", 0), x["size"]), reverse=True)
            keep = possible[0]
            if any(p["keep"]["path"] == drop["path"] for p in plans):
                continue
            plans.append({"keep": keep, "drop": drop, "keep_quality": quality[keep["path"]],
                          "drop_quality": quality[drop["path"]]})
            selected_drops.add(drop["path"])
        if not any(p["drop"]["path"] in {x["path"] for x in files} for p in plans):
            all_avail = all((quality.get(x["path"]) or {}).get("status") == "available" for x in files)
            rv_rec = {"paths": [x["path"] for x in files], "reason": "无已证明全面更优的分辨率版本",
                      "probe_status": {k: v.get("status", "unknown") for k, v in quality.items()},
                      "measured": {k: {f: v.get(f) for f in ("width", "height", "duration", "fps", "reason")} for k, v in quality.items()}}
            if all_avail:
                rv_rec["group_sig"] = group_sig
                rv_rec["reviewed_at"] = int(time.time())
            review.append(rv_rec)
    client, ol = CasxClient(), OpenListClient()
    deleted, blocked, errors = [], [], []
    for plan in plans:
        drop, keep = plan["drop"], plan["keep"]
        if not args.apply:
            continue
        if time.monotonic() >= deadline:
            blocked.append({"path": drop["path"], "reason": "本轮预算用完，延后处理"})
            continue
        transaction = None
        try:
            for item in (keep, drop):
                if time.monotonic() >= deadline:
                    raise TimeoutError("本轮预算用完")
                if live_listing(ol, item["parent"], timeout=min(20,max(.1,deadline-time.monotonic()))).get(item["name"]) != item["size"]:
                    raise ValueError("正片文件在计划后发生变化")
            # Bypass process metadata cache immediately before a destructive step.
            from lib.ft_safety import probe_media, cloud_file_url
            for item in (keep, drop):
                if time.monotonic() >= deadline:
                    raise TimeoutError("本轮预算用完")
                result = probe_media(cloud_file_url(item["path"]), item["size"], timeout=min(10,max(.1,deadline-time.monotonic())))
                if result.get("status") != "available" or result.get("actual_size") != item["size"]:
                    raise ValueError("删除前正片响应无法确认")
            with sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=10) as con:
                exclusions, why = exclusion_plan(con, drop, keep)
            if exclusions is None:
                blocked.append({"path": drop["path"], "reason": why})
                continue
            transaction = ExclusionTransaction(exclusions, journal_dir=os.path.join(PROJ, "_fill", "quality_cleanup_compensation"))
            if not apply_exclusions(client, exclusions, deadline=deadline, transaction=transaction):
                raise ValueError("源侧防回弹排除未能确认")
            # The keeper must still be listed after pattern writes.
            if time.monotonic() >= deadline:
                raise TimeoutError("本轮预算用完")
            if live_listing(ol, keep["parent"],timeout=min(20,max(.1,deadline-time.monotonic()))).get(keep["name"]) != keep["size"]:
                raise ValueError("保留文件已变化")
            if time.monotonic() >= deadline:
                raise TimeoutError("本轮预算用完")
            transaction.delete_intent()
            result = ol.fs_remove("/139" + drop["parent"], [drop["name"]], timeout=min(45,max(.1,deadline-time.monotonic())))
            if result.get("code") != 200:
                raise ValueError("删除失败")
            transaction.commit()
            deleted.append(plan)
            log("自动保留实测%dx%d，清理%dx%d：%s" % (
                plan["keep_quality"]["width"], plan["keep_quality"]["height"],
                plan["drop_quality"]["width"], plan["drop_quality"]["height"], drop["path"]))
        except Exception as e:
            if transaction is not None:
                try:
                    transaction.defer(type(e).__name__)
                except Exception as journal_error:
                    errors.append({"path": drop["path"], "reason": "compensation persist failed: " + type(journal_error).__name__})
            errors.append({"path": drop["path"], "reason": str(e)[:120]})
    post_ok = True
    if deleted:
        try:
            from lib.ft_guards import purge_lsdir_cache_entries
            purged = purge_lsdir_cache_entries(
                [(p["drop"]["parent"], p["drop"]["name"]) for p in deleted],
                db_path=DB_PATH,
            )
            log("已精准清理画质清理 lsdir_cache 残留行: %d" % purged)
        except Exception as e:
            log("画质清理 lsdir_cache 精准清理异常（将继续刷新）: %s" % type(e).__name__)
        from casx_maintain import refresh_cache, generate_strm
        post_ok = refresh_cache() and generate_strm()
        if post_ok:
            r = subprocess.run([sys.executable, os.path.join(PROJ, "scripts", "ft_strm_publish.py")], cwd=PROJ,
                               capture_output=True, timeout=180)
            post_ok = post_ok and r.returncode in (0, 75)
    report = {"generated_at": time.time(), "snapshot_sha256": meta.get("sha256"), "apply": args.apply,
              "cursor": next_cursor, "candidate_groups": len(groups), "processed_groups": processed_groups,
              "plans": plans, "deleted": deleted,
              "blocked": blocked, "review": review[:100], "errors": errors, "post_ok": post_ok,
              "duration_seconds": round(time.monotonic()-started, 2)}
    atomic_write_json(REPORT, report)
    log("画质择优完成：候选组%d / 证实升级%d / 已删低清%d / 防回弹待核实%d / 错误%d / apply=%s" % (
        len(groups), len(plans), len(deleted), len(blocked), len(errors), args.apply))
    return 1 if errors or not post_ok else 0


if __name__ == "__main__":
    sys.exit(main())
