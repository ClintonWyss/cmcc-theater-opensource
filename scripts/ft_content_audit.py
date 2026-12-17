#!/usr/bin/env python3
"""Bounded, rotating read-only checks of real media, excluding future STRMs.

Writes only audit state. Does not delete, rename, transfer, scrape or fix media.
"""
import argparse
import bisect
import concurrent.futures
import contextlib
import fcntl
import json
import os
import sqlite3
import sys
import time
from pathlib import Path
from urllib.parse import unquote, urlsplit

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from lib.ft_common import PROJ, ep_of, atomic_write_json
from lib.ft_guards import record_api139
from lib.ft_safety import load_policy, probe_media
from lib.ft_episode_identity import episode_key, episode_present
from lib.ft_naming import season_of
from lib.ft_evidence_progress import (catalog_versions, container_success, conclusive_result,
                                      prepare_progress, record_observations, progress_summary)

STATE = os.path.join(PROJ, "_fill", "content_audit.json")
BAD = {"cloud_restricted", "missing", "unexpected_content", "size_mismatch"}


def cloud_path(url):
    path = unquote(urlsplit(url).path)
    if "/dl/auto/" not in path:
        return None
    path = "/" + path.split("/dl/auto/", 1)[1].lstrip("/")
    return path if path.startswith("/家庭影院/") else "/家庭影院" + path


def read_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def is_expected(path, url, declarations, cloud, identity_cache=None):
    key = episode_key(path.name, str(path.parent))
    cache = identity_cache if identity_cache is not None else {}
    parent = str(path.parent)
    if parent not in cache:
        pairs = {(d[1], d[2]) if len(d) == 3 else (None, d[1])
                 for d in declarations if d[0] == parent}
        seasons = {season_of(p.name, parent) for p in path.parent.glob("*.strm")} if pairs else set()
        cache[parent] = pairs, seasons
    pairs, seasons = cache[parent]
    declared = bool(key and episode_present(key[0], key[1], pairs, seasons))
    return declared and cloud_path(url) not in cloud


def acked(path, ack):
    """已在 ft_policy.content_restricted_ack 登记的平台屏蔽项。

    键可以是整条 strm 相对路径，或以 "/" 结尾的目录前缀（整剧被屏蔽时用）。
    只豁免 cloud_restricted，不豁免 missing / size_mismatch / unexpected_content。
    """
    if not ack:
        return False
    files = {k for k in ack if not k.endswith("/")}
    prefixes = tuple(k for k in ack if k.endswith("/"))
    return path in files or (bool(prefixes) and path.startswith(prefixes))


def directory_ack_state(findings, old, ack):
    """Only previously reviewed members of a directory exemption stay quiet."""
    prev = old.get("ack_dir_baselines") or {}
    previous_findings = old.get("findings") or {}
    baselines, deltas = {}, {}
    for prefix in sorted(k for k in ack if k.endswith("/")):
        current = {n for n, r in findings.items()
                   if r.get("status") == "cloud_restricted" and n.startswith(prefix)}
        baseline = prev.get(prefix)
        if not isinstance(baseline, list):
            # Upgrade migration uses the previous result, never discoveries in
            # this same run; a new directory exemption cannot auto-ack new faults.
            baseline = [n for n, r in previous_findings.items()
                        if n.startswith(prefix) and r.get("status") == "cloud_restricted"]
        baselines[prefix] = sorted(current.intersection(baseline))
        new = sorted(current.difference(baseline).difference(ack))
        if new:
            deltas[prefix] = new
    return baselines, deltas


def acknowledge_paths(paths):
    """Explicitly acknowledge only named, currently pending restricted objects."""
    old = read_json(STATE, {})
    ack = set((load_policy(PROJ).get("content_restricted_ack") or {}).keys())
    baselines, deltas = directory_ack_state(old.get("findings") or {}, old, ack)
    pending_paths = {n for values in deltas.values() for n in values}
    requested = set(paths)
    if not requested or not requested.issubset(pending_paths):
        raise ValueError("--ack-path must name currently pending directory delta paths")
    for prefix in baselines:
        baselines[prefix] = sorted(set(baselines[prefix]) | {n for n in requested if n.startswith(prefix)})
    old["ack_dir_baselines"] = baselines
    baselines, deltas = directory_ack_state(old.get("findings") or {}, old, ack)
    old.update(ack_dir_baselines=baselines, ack_dir_deltas=deltas, ack_updated_at=int(time.time()))
    pending = {n: r for n, r in (old.get("findings") or {}).items()
               if not (r.get("status") == "cloud_restricted" and acked(n, ack))}
    for n in {n for values in deltas.values() for n in values}:
        pending[n] = old["findings"][n]
    old.update(pending_issue_count=len(pending), acked_count=len(old.get("findings") or {}) - len(pending))
    atomic_write_json(STATE, old)
    print("已确认目录新增屏蔽 %d 项；剩余待复核 %d 项" % (len(requested), len(pending)))
    return 0


def audit(args):
    policy = load_policy(PROJ)
    limit = args.limit if args.limit is not None else int(policy["content_audit_limit"])
    budget = args.budget if args.budget is not None else float(policy["content_audit_budget_seconds"])
    start = time.monotonic()
    now = time.time()
    old = read_json(STATE, {})
    findings = dict(old.get("findings") or {})
    checked = dict(old.get("checked") or {})
    outcomes = dict(old.get("outcomes") or {})
    conclusive_checked = dict(old.get("conclusive_checked") or {})
    root = Path(PROJ) / "strm"
    paths = {str(p.relative_to(root)): p for p in root.rglob("*.strm")}
    active_prefixes = ()
    with contextlib.closing(sqlite3.connect(f"file:{PROJ}/data/app.db?mode=ro", uri=True, timeout=10)) as c:
        cloud = dict(c.execute("SELECT full_path,size FROM drive_account_lsdir_cache WHERE is_dir=0 AND full_path LIKE '/家庭影院/%'"))
        try:
            sps = [
                str(r[0] or "").strip().strip("/")
                for r in c.execute("SELECT DISTINCT savepath FROM tasks WHERE enabled=1")
                if str(r[0] or "").strip()
            ]
            rel_sps = []
            for sp in sps:
                if sp.startswith("家庭影院/"):
                    sp = sp[len("家庭影院/"):]
                elif sp == "家庭影院":
                    sp = ""
                if sp:
                    rel_sps.append(sp + "/")
            active_prefixes = tuple(dict.fromkeys(rel_sps))
        except sqlite3.Error:
            active_prefixes = ()
    plist = read_json(os.path.join(PROJ, "placeholder_list.json"), {"items": []})
    declarations = {(str(i.get("dir", "")).rstrip("/"), season_of(str(i.get("template") or ""), str(i.get("dir") or "")), int(e)) for i in plist.get("items", []) for e in i.get("eps", [])}
    # One immutable declaration/season snapshot per audit, including the second
    # expected check before probing; large series must not be rescanned per file.
    identity_cache = {}
    names = sorted(paths)
    cursor = str(old.get("cursor") or "")
    at = bisect.bisect(names, cursor)
    rotation = names[at:] + names[:at]
    ack_keys = set((policy.get("content_restricted_ack") or {}).keys())
    recheck_sec = float(policy["content_recheck_hours"]) * 3600
    acked_recheck_sec = max(recheck_sec, 7.0 * 86400.0)
    _, prior_deltas = directory_ack_state(findings, old, ack_keys)
    unacknowledged = {n for values in prior_deltas.values() for n in values}
    confirmed_ack = {n for n, r in findings.items()
                     if r.get("status") == "cloud_restricted" and acked(n, ack_keys)
                     and n not in unacknowledged}

    def recheck_for(name):
        return acked_recheck_sec if name in confirmed_ack else recheck_sec

    media_snapshot = {}
    read_errors = {}
    def expected_future(name):
        try:
            url = paths[name].read_text(encoding="utf-8").strip()
            media_snapshot[name] = (url, int(cloud.get(cloud_path(url)) or 0))
            return is_expected(paths[name], url, declarations, cloud, identity_cache)
        except (OSError, ValueError) as exc:
            read_errors[name] = type(exc).__name__
            return False  # unreadable objects require checking, never exclude them
    decl_real_cache = {n: expected_future(n) for n in names}
    real_names = [n for n in names if not decl_real_cache[n]]
    manifest, source_snapshots = catalog_versions(media_snapshot, real_names, old.get("evidence_progress"), outcomes)
    evidence_progress, changed_versions = prepare_progress(old.get("evidence_progress"), manifest, outcomes, checked, now, source_snapshots)
    # Path-only historical evidence cannot certify a detectably changed source.
    # Retire its current status; the new version must obtain a real observation.
    for name in changed_versions:
        for mapping in (checked, outcomes, conclusive_checked, findings):
            mapping.pop(name, None)
    due_findings = [
        n for n, r in findings.items()
        if n in paths and now - float(r.get("checked_at") or 0) >= recheck_for(n)
    ]
    recent = sorted(names, key=lambda n: (decl_real_cache[n], -paths[n].stat().st_mtime))
    # Three lanes keep legacy missing-outcome work from waiting behind all
    # never-attempted media. Vacant quota returns to the other priority bins.
    rot_floor = (limit // 5) if limit >= 5 else 0
    non_rot_budget = max(1, limit - rot_floor)
    never_cap = max(1, (non_rot_budget * 2) // 3) if limit >= 5 else max(1, limit)
    fresh_cap = max(1, non_rot_budget - never_cap) if limit >= 5 else max(1, limit // 4)

    never_checked = [n for n in recent if n not in checked and not decl_real_cache[n]][:never_cap]
    new = [
        n for n in recent
        if n in checked and not decl_real_cache[n]
        and paths[n].stat().st_mtime > float(checked.get(n) or 0)
        and now - float(checked.get(n) or 0) > 3600
    ][:fresh_cap]
    active_shows = [
        n for n in recent
        if active_prefixes and not decl_real_cache[n] and n.startswith(active_prefixes)
        and (now - float(checked.get(n) or 0) >= recheck_sec)
    ][:fresh_cap]
    oldest_checked = sorted(
        (n for n in real_names if n in checked and (now - float(checked.get(n) or 0) >= recheck_for(n))),
        key=lambda n: float(checked.get(n) or 0),
    )[:rot_floor] if rot_floor > 0 else []
    oldest_set = set(oldest_checked)
    missing_outcome_before = {n for n in real_names if n not in outcomes}
    missing_due = sorted(
        (n for n in missing_outcome_before if n in checked
         and now - float(checked.get(n) or 0) >= recheck_for(n)),
        key=lambda n: (float(checked.get(n) or 0), n),
    )
    missing_pct = max(0, min(60, int(policy.get("content_audit_missing_outcome_percent", 40))))
    missing_floor = min(non_rot_budget, limit * missing_pct // 100) if limit >= 5 else 0
    missing_reserved = [n for n in missing_due if n not in oldest_set][:missing_floor]
    reserved_set = oldest_set | set(missing_reserved)
    # Reserve service for fresh/active arrivals even when old findings are due.
    bins = [due_findings, new, active_shows, never_checked[::2], never_checked[1::2]]
    balanced = [bucket[i] for i in range(max((len(b) for b in bins), default=0))
                for bucket in bins if i < len(bucket)]
    priority = [n for n in dict.fromkeys(args.path + balanced) if n not in reserved_set]
    priority = priority[:max(0, limit - len(reserved_set))]
    # Start with oldest media, then alternate missing evidence and other
    # priorities. A short budget therefore still serves the reserved lanes.
    interleaved = []
    for i in range(max(len(oldest_checked), (len(missing_reserved) + 1) // 2, (len(priority) + 1) // 2)):
        if i < len(oldest_checked):
            interleaved.append(oldest_checked[i])
        interleaved.extend(missing_reserved[i * 2:(i + 1) * 2])
        interleaved.extend(priority[i * 2:(i + 1) * 2])
    order = list(dict.fromkeys(interleaved + rotation))
    results = []
    expected = 0
    cursor_new = cursor
    prio_set = set(args.path) | set(due_findings) | set(never_checked) | set(new) | set(active_shows) | set(missing_reserved)
    work_items = []
    for name in order:
        if len(work_items) + len(results) >= limit:
            break
        if name not in paths:
            findings.pop(name, None)
            continue
        path = paths[name]
        try:
            if name in read_errors:
                results.append({"path": name, "status": "unknown", "reason": read_errors[name],
                                "checked_at": int(now), "content_version": manifest[name]})
                continue
            url, expected_size = media_snapshot[name]
            if is_expected(path, url, declarations, cloud, identity_cache):
                findings.pop(name, None)
                expected += 1
                continue
            eff_recheck = recheck_for(name)
            if name not in args.path and now - float(checked.get(name) or 0) < eff_recheck:
                if name not in prio_set:
                    cursor_new = name
                continue
            work_items.append((name, url, expected_size, name not in prio_set))
        except (OSError, ValueError) as e:
            results.append({"path": name, "status": "unknown", "reason": type(e).__name__,
                            "checked_at": int(now), "content_version": manifest[name]})

    # 并发小批次 Range 探针（默认 2 并发降低 SQLite legacy 池争用，每批按顺序落盘 cursor 与结果）
    _pol_workers = int(policy.get("content_audit_workers") or 2)
    _arg_workers = getattr(args, "workers", None)
    batch_size = max(1, min(4, int(_arg_workers if _arg_workers is not None else _pol_workers)))
    for i in range(0, len(work_items), batch_size):
        remaining = budget - (time.monotonic() - start)
        if remaining <= 1.0 or len(results) >= limit:
            break
        batch = work_items[i : min(len(work_items), i + batch_size, i + max(0, limit - len(results)))]
        tmo = min(12.0, remaining)
        if len(batch) == 1 or batch_size == 1:
            batch_res = []
            for nm, u, exp_sz, is_rot in batch:
                try:
                    r = probe_media(u, exp_sz, timeout=tmo)
                except (OSError, ValueError) as e:
                    r = {"status": "unknown", "reason": type(e).__name__, "checked_at": int(now)}
                batch_res.append((nm, is_rot, r))
        else:
            def _probe_one(item):
                nm, u, exp_sz, is_rot = item
                try:
                    r = probe_media(u, exp_sz, timeout=tmo)
                except (OSError, ValueError) as e:
                    r = {"status": "unknown", "reason": type(e).__name__, "checked_at": int(now)}
                return (nm, is_rot, r)
            with concurrent.futures.ThreadPoolExecutor(max_workers=len(batch)) as pool:
                batch_res = list(pool.map(_probe_one, batch))
        for nm, is_rot, result in batch_res:
            if is_rot:
                cursor_new = nm
            result["path"] = nm
            result["content_version"] = manifest[nm]
            results.append(result)
    for result in results:
        nm = result["path"]
        if result["status"] == "available" and not container_success(result):
            result.update(status="unknown", reason="available_without_container_evidence")
        checked[nm] = result["checked_at"]
        outcomes[nm] = {k: result[k] for k in ("status", "checked_at", "evidence_level", "reason", "content_version") if k in result}
        if conclusive_result(result):
            conclusive_checked[nm] = result["checked_at"]
        if result["status"] in BAD:
            findings[nm] = result
        elif result["status"] == "available":
            findings.pop(nm, None)
        elif nm in findings:
            findings[nm]["last_attempt"] = result
    findings = {n: r for n, r in findings.items() if n in paths}
    checked = {n: ts for n, ts in checked.items() if n in paths}
    outcomes = {n: r for n, r in outcomes.items() if n in paths}
    conclusive_checked = {n: ts for n, ts in conclusive_checked.items() if n in paths}
    # 已登记的平台屏蔽项不再计入「需处理异常」：否则已核实无解的问题会让每轮
    # 内容轮检恒返回 rc=2，晨间编排永远 degraded、告警也就失去信号价值。
    ack = set((policy.get("content_restricted_ack") or {}).keys())
    pending = {n: r for n, r in findings.items()
               if not (r.get("status") == "cloud_restricted" and acked(n, ack))}

    ack_dir_baselines, ack_dir_deltas = directory_ack_state(findings, old, ack)
    for name in {n for values in ack_dir_deltas.values() for n in values}:
        pending[name] = findings[name]

    # 全库分层覆盖率 SLA 统计（排除预期未来占位，真实反映正片核验覆盖进度）
    now_end = time.time()
    record_observations(evidence_progress, results, manifest, now_end)
    real_total = len(real_names)
    checked_real_ts = [float(checked[n]) for n in real_names if n in checked and float(checked.get(n) or 0) > 0]
    cov_ever = len(checked_real_ts)
    never_real = max(0, real_total - cov_ever)
    cov_7d = sum(1 for t in checked_real_ts if now_end - t <= 7 * 86400)
    cov_14d = sum(1 for t in checked_real_ts if now_end - t <= 14 * 86400)
    cov_30d = sum(1 for t in checked_real_ts if now_end - t <= 30 * 86400)
    oldest_age_days = round((now_end - min(checked_real_ts)) / 86400.0, 1) if checked_real_ts else None
    daily_cap = max(1, 2 * int(policy.get("content_audit_limit") or limit or 180))
    daily_backlog_cap = max(1, int(daily_cap * 0.55))
    # Retain bounded, per-day unique paths for observed throughput. The legacy
    # `checked` map contains only last attempts and cannot measure actual flow.
    day = str(int(now_end // 86400))
    def retained_days(key):
        return {str(d): sorted(set(values).intersection(paths))
                for d, values in (old.get(key) or {}).items()
                if isinstance(values, list) and str(d).isdigit()
                and 0 <= int(day) - int(d) < 30}
    history = retained_days("probe_days")
    history[day] = sorted(set(history.get(day, [])) | {r["path"] for r in results})
    conclusive_history = retained_days("conclusive_probe_days")
    conclusive_history[day] = sorted(set(conclusive_history.get(day, [])) |
                                     {r["path"] for r in results if conclusive_result(r)})
    window_days = max(1, min(7, int(now_end // 86400) - min(map(int, history)) + 1))
    window_paths = set().union(*(set(v) for k, v in history.items() if int(day) - int(k) < 7))
    conclusive_paths = set().union(*(set(v) for k, v in conclusive_history.items() if int(day) - int(k) < 7))
    observed_daily = len(window_paths.intersection(real_names)) / window_days
    rotation_done = sum(1 for r in results if r["path"] in oldest_set)
    backlog_days = {str(d): dict(v) for d, v in (old.get("backlog_days") or {}).items()
                    if isinstance(v, dict) and str(d).isdigit() and 0 <= int(day) - int(d) < 31}
    backlog_days[day] = {"real_count": real_total, "never_attempted": never_real,
                         "overdue_14d": sum(1 for n in real_names if now_end - float(checked.get(n) or 0) > 14 * 86400),
                         "conclusive_recorded": sum(n in conclusive_checked for n in real_names)}
    net_windows = {}
    for days in (7, 14):
        baselines = [int(d) for d in backlog_days if 0 < int(day) - int(d) <= days]
        if baselines:
            base_day = min(baselines)
            before, current = backlog_days[str(base_day)], backlog_days[day]
            net_windows[str(days)] = {"observed_calendar_days": int(day) - base_day,
                                     "real_catalog_change": real_total - int(before.get("real_count", real_total)),
                                     "never_attempted_change": never_real - int(before.get("never_attempted", never_real)),
                                     "overdue_14d_change": current["overdue_14d"] - int(before.get("overdue_14d", current["overdue_14d"])),
                                     "conclusive_record_change": current["conclusive_recorded"] - int(before.get("conclusive_recorded", 0))}
        else:
            net_windows[str(days)] = {"observed_calendar_days": 0, "status": "insufficient_history"}
    coverage_stats = {
        "coverage_basis": "checked_* and cov_* count attempts; conclusive/container fields are separate",
        "real_strm_count": real_total,
        "conclusive_recorded_real_count": sum(n in conclusive_checked for n in real_names),
        "conclusive_7d_real_count": sum(now_end - float(conclusive_checked.get(n) or 0) <= 7 * 86400 for n in real_names),
        "conclusive_14d_real_count": sum(now_end - float(conclusive_checked.get(n) or 0) <= 14 * 86400 for n in real_names),
        "container_confirmed_real_count": sum(outcomes.get(n, {}).get("evidence_level") == "container" and outcomes.get(n, {}).get("status") == "available" for n in real_names),
        "evidence_not_recorded_real_count": sum(n not in outcomes for n in real_names),
        "latest_unknown_real_count": sum(outcomes.get(n, {}).get("status") == "unknown" for n in real_names),
        "evidence_progress": progress_summary(evidence_progress, manifest, paths, now_end),
        "content_version_changed_real_count": len(changed_versions),
        "missing_outcome_queue_due_count": len(missing_due),
        "missing_outcome_quota_percent": missing_pct,
        "missing_outcome_target_this_run": len(missing_reserved),
        "missing_outcome_reserved_checked_this_run": sum(r["path"] in set(missing_reserved) for r in results),
        "missing_outcome_checked_this_run": sum(r["path"] in missing_outcome_before for r in results),
        "net_backlog_windows": net_windows,
        "declared_placeholder_count": len(paths) - real_total,
        "checked_ever_count": cov_ever,
        "checked_ever_pct": round(cov_ever * 100.0 / real_total, 1) if real_total else 100.0,
        "never_checked_real_count": never_real,
        "cov_7d_count": cov_7d,
        "cov_7d_pct": round(cov_7d * 100.0 / real_total, 1) if real_total else 100.0,
        "cov_14d_count": cov_14d,
        "cov_14d_pct": round(cov_14d * 100.0 / real_total, 1) if real_total else 100.0,
        "cov_30d_count": cov_30d,
        "cov_30d_pct": round(cov_30d * 100.0 / real_total, 1) if real_total else 100.0,
        "oldest_checked_age_days": oldest_age_days,
        "est_backlog_clear_days": round(never_real / daily_backlog_cap, 1) if never_real else 0.0,
        "est_full_cycle_days": round(real_total / daily_cap, 1) if real_total else 0.0,
        "estimate_basis": "conditional_capacity_2_runs_per_day_55pct_backlog",
        "observed_window_days": window_days,
        "observed_rate_mature": window_days >= 7,
        "observed_rate_warning": "short_calendar_window_not_SLA" if window_days < 7 else "observed_not_guaranteed",
        "observed_7d_unique_real_count": len(window_paths.intersection(real_names)),
        "observed_7d_conclusive_real_count": len(conclusive_paths.intersection(real_names)),
        "observed_unique_real_per_day": round(observed_daily, 1),
        "observed_full_cycle_days": round(real_total / observed_daily, 1) if observed_daily else None,
        "overdue_14d_real_count": sum(1 for n in real_names if now_end - float(checked.get(n) or 0) > 14 * 86400),
        "rotation_target_this_run": len(oldest_checked),
        "rotation_checked_this_run": rotation_done,
        "rotation_actual_pct": round(rotation_done * 100 / len(results), 1) if results else 0.0,
    }

    report = {"generated_at": int(now_end), "complete": True, "coverage": "rotating_sample",
              "catalog_strm_count": len(paths), "checked_this_run": len(results),
              "expected_future_skipped": expected, "cursor": cursor_new,
              "checked": checked, "findings": findings, "latest_results": results,
              "outcomes": outcomes, "conclusive_checked": conclusive_checked, "backlog_days": backlog_days,
              "evidence_progress": evidence_progress,
              "evidence_contract": "network < container < sample_decode < identity; this job checks container only",
              "known_issue_count": len(findings), "acked_count": len(findings) - len(pending),
              "pending_issue_count": len(pending),
              "unknown_this_run": sum(r["status"] == "unknown" for r in results),
              "coverage_stats": coverage_stats,
              "probe_days": history,
              "conclusive_probe_days": conclusive_history,
              "ack_dir_baselines": ack_dir_baselines,
              "ack_dir_deltas": ack_dir_deltas,
              "duration_seconds": round(time.monotonic()-start, 2)}
    if results and (os.path.abspath(PROJ) == os.path.abspath(os.environ.get("FT_BASE_DIR") or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))) or os.environ.get("FT_RECORD_API139_TEST") == "1"):
        record_api139("dl302_probe", len(results))
    atomic_write_json(STATE, report)
    # Durable local metrics only; ledger failures must not discard a real audit.
    try:
        from ft_longterm_metrics import record_audit
        record_audit(report, project=PROJ)
    except Exception as exc:
        print("[content_audit/metrics] " + type(exc).__name__, file=sys.stderr)
    print("正片内容轮检: 本轮%d / 已登记异常%d（其中已核实屏蔽%d）/ 待处理%d / 本轮探测未定%d / 预期占位跳过%d (%.1fs)" % (
        len(results), len(findings), report["acked_count"], len(pending), report["unknown_this_run"], expected, report["duration_seconds"]))
    return 2 if pending or report["unknown_this_run"] else 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--limit", type=int)
    parser.add_argument("--budget", type=float)
    parser.add_argument("--workers", type=int)
    parser.add_argument("--path", action="append", default=[])
    parser.add_argument("--ack-path", action="append", default=[], help="确认指定目录新增屏蔽条目，仅更新明确列出的待复核路径")
    args = parser.parse_args(argv)
    lock_path = os.path.join(PROJ, "_fill", "content_audit.lock")
    with open(lock_path, "a+") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("内容轮检正在运行")
            return 75
        if args.ack_path:
            return acknowledge_paths(args.ack_path)
        attempt = {"started_at": time.time(), "complete": False}
        attempt_path = STATE + ".attempt.json"
        atomic_write_json(attempt_path, attempt)
        try:
            rc = audit(args)
            attempt.update(complete=True, rc=rc, finished_at=time.time())
        except Exception as e:
            attempt.update(rc=1, reason=type(e).__name__, finished_at=time.time())
            rc = 1
        atomic_write_json(attempt_path, attempt)
        return rc


if __name__ == "__main__":
    sys.exit(main())
