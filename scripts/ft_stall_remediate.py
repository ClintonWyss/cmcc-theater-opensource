#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""受控外部滞后真漏集自动介入（官方已播核验后的 confirmed_true_gap）。

分级顺序（单并发、绝不删除现有正片/STRM）：
  1. 规范化目录内已有乱命名（仅重命名，不删除；仅当审计标记 normalize_needed）；
  2. 启用任务先重跑原 CASX 139 任务；自动停用/ exhausted 任务跳过此步；
  3. 调用现有 ft_multisrc + ft_llm_gate 找源并切换干净 Tier1 139 活链；
     对系统自动停用（auto_stalled）任务允许 --allow-stalled：切换后清除 exhausted、
     自动 enabled=True 并触发拉取；人工弃追任务永不进入本流程；
  4. 139 暂无干净新源时，按缺失集数生成 ft_relay_pipeline 夜间低峰补漏任务
     （guangya_share/115_offline，携带 episodes 列表，严守磁盘 <100 GiB 暂停与 115≤5）；
     当前门禁暂停时也照常入队，由夜间执行器在 00:15 窗口按实时磁盘/115 门禁执行；
  5. 连续 3 天三盘均无干净新源才发一条大白话橙卡；成功/入队只记台账，不弹异常卡。
"""
from __future__ import annotations

import argparse
import datetime
import fcntl
import json
import os
import re
import subprocess
import sys
import time
from typing import Any, Callable, Mapping

PROJ = os.environ.get("FT_BASE_DIR") or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPTS = os.path.join(PROJ, "scripts")
if SCRIPTS not in sys.path:
    sys.path.insert(0, SCRIPTS)

from lib.ft_stall_official import (  # noqa: E402
    classify_stall_gap,
    load_official_items,
    lookup_official,
)
from lib.ft_safety import SharedLockBusy, acquire_shared_lock, shared_lock_path  # noqa: E402

AUDIT_PATH = os.path.join(PROJ, "_fill", "stall_audit.json")
STATE_PATH = os.path.join(PROJ, "_fill", "stall_remediation.json")
LEDGER_PATH = os.path.join(PROJ, "_fill", "relay_ledger.json")
LOCK_PATH = shared_lock_path("ft_stall_remediate.lock", create=False)
MANUAL_STATUSES = frozenset({"needs_manual", "failed"})
HANDLED_STATUSES = frozenset({"handled"})
DEFERRED_STATUSES = frozenset({"deferred", "skipped_cooldown", "waiting_source", "alerted_no_source"})
NO_SOURCE_REASONS = frozenset({
    "no_clean_tier2_or_115_source",
    "no_clean_tier1_source_after_gate",
    "no_clean_source",
    "no_tier2_or_tier3_source_found",
})


def _now_iso(ts: float | None = None) -> str:
    return datetime.datetime.fromtimestamp(ts if ts is not None else time.time()).strftime("%Y-%m-%dT%H:%M:%S+08:00")


def _today(ts: float | None = None) -> str:
    return datetime.datetime.fromtimestamp(ts if ts is not None else time.time()).strftime("%Y-%m-%d")


def _atomic_json(path: str, data: dict, mode: int = 0o640) -> None:
    tmp = "%s.tmp.%d" % (path, os.getpid())
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write("\n")
        f.flush()
        os.fsync(f.fileno())
    try:
        os.chmod(tmp, mode)
    except OSError:
        pass
    os.replace(tmp, path)


def _load_json(path: str, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError, TypeError):
        return default


def _task_info(gap: Mapping) -> dict:
    """Derive the minimal identity passed to the existing remediation helpers."""
    dirname = str(gap.get("dir") or "").rstrip("/")
    leaf = dirname.rsplit("/", 1)[-1] if dirname else str(gap.get("core") or "")
    core = str(gap.get("core") or "").strip()
    tids = gap.get("task_ids") or []
    tid = None
    if isinstance(tids, (list, tuple)) and tids:
        try:
            tid = int(tids[0])
        except (TypeError, ValueError):
            tid = None
    else:
        try:
            tid = int(gap.get("id")) if gap.get("id") is not None else None
        except (TypeError, ValueError):
            tid = None
    ym = re.search(r"\((20\d\d)\)", leaf)
    year = int(ym.group(1)) if ym else gap.get("official_year")
    try:
        year = int(year) if year else None
    except (TypeError, ValueError):
        year = None
    missing = gap.get("missing_episodes")
    if not isinstance(missing, list):
        missing = []
    missing = sorted({int(x) for x in missing if str(x).isdigit() and int(x) > 0})
    return {
        "task_id": tid,
        "task_ids": tids,
        "dir": dirname,
        "title": core or leaf,
        "leaf": leaf,
        "year": year,
        "tmdb_id": gap.get("official_tmdb_id") or gap.get("tmdb_id"),
        "official_gap": int(gap.get("official_gap") or 0),
        "official_ep": gap.get("official_ep"),
        "cloud_ep": gap.get("cloud_ep") or gap.get("cloud_max"),
        "core": core or leaf,
        "enabled": bool(gap.get("enabled")) if gap.get("enabled") is not None else True,
        "pending_exhausted": bool(gap.get("pending_exhausted")),
        "lifecycle": str(gap.get("lifecycle") or ("active" if gap.get("enabled") else "auto_stalled")),
        "missing_episodes": missing,
        "source_episodes": gap.get("source_episodes") or [],
        "cloud_episodes": gap.get("cloud_episodes") or [],
        "normalize_needed": bool(gap.get("normalize_needed")),
    }


def _default_guard(gap: Mapping, task: Mapping) -> dict:
    """Fail closed on 139 风控/熔断/预算不足 or active morning mutation phase."""
    try:
        from lib.ft_clients import CircuitBreaker139
        cb = CircuitBreaker139()
        if cb.is_open():
            return {"ok": False, "manual": False, "deferred": True, "reason": "139_circuit_breaker_open", "remaining_sec": cb.remaining_sec()}
    except Exception as exc:
        return {"ok": False, "manual": False, "deferred": True, "reason": "139_guard_unreadable:" + type(exc).__name__}
    try:
        from lib.ft_guards import api139_budget_level
        level = api139_budget_level()
        if level != "ok":
            return {"ok": False, "manual": False, "deferred": True, "reason": "139_api_budget_" + str(level)}
    except Exception as exc:
        return {"ok": False, "manual": False, "deferred": True, "reason": "139_budget_unreadable:" + type(exc).__name__}
    try:
        from lib.ft_safety import morning_pipeline_busy
        if morning_pipeline_busy():
            return {"ok": False, "manual": False, "deferred": True, "reason": "morning_pipeline_busy"}
    except Exception:
        pass
    return {"ok": True}


def _default_refresh(gap: Mapping, task: Mapping) -> dict:
    """Step 1: re-run the original CASX task; never delete existing cloud files."""
    if not task.get("enabled", True):
        return {"ok": False, "reason": "task_disabled_skip_refresh"}
    tid = task.get("task_id")
    if not tid:
        return {"ok": False, "reason": "missing_task_id"}
    from lib.ft_common import CasxClient
    client = CasxClient()
    st, resp = client.request("POST", f"/tasks/{int(tid)}/run", {}, timeout=90)
    if not (200 <= int(st or 0) < 300):
        txt = json.dumps(resp, ensure_ascii=False) if not isinstance(resp, str) else resp
        if "9596" in txt or "访问过于频繁" in txt:
            return {"ok": False, "guard_blocked": True, "reason": "casx_run_139_9596"}
        return {"ok": False, "http": int(st or 0), "reason": "casx_run_http_%s" % st}
    counts = {}
    if isinstance(resp, dict):
        result = resp.get("result") if isinstance(resp.get("result"), dict) else {}
        counts = result.get("counts") if isinstance(result.get("counts"), dict) else {}
        if not counts and isinstance(resp.get("counts"), dict):
            counts = resp["counts"]
    transferred = int(counts.get("transferred") or 0)
    if not transferred and isinstance(resp, dict):
        try:
            transferred = int(resp.get("transferred") or 0)
        except (TypeError, ValueError):
            transferred = 0
    # A successful run that merely re-downloads already-present episodes (e.g. old
    # share E18/E19 after canonical rename) is NOT progress. Verify real cloud set.
    if transferred > 0 and gap.get("dir") and int(gap.get("official_ep") or 0) > 0:
        try:
            from lib.ft_common import OpenListClient, ep_of
            from lib.ft_mount_gate import is_special_or_extra
            ol = OpenListClient()
            rr = ol.fs_list("/139" + str(gap["dir"]), refresh=True)
            items = ((rr.get("data") or {}).get("content")) or []
            eps = set()
            for it in items:
                nm = str(it.get("name") or "")
                if is_special_or_extra(nm, str(gap["dir"])):
                    continue
                e = ep_of(nm)
                if e:
                    eps.add(int(e))
            off_ep = int(gap.get("official_ep") or 0)
            start = min(eps) if eps else 1
            if start > 3:
                remaining = [n for n in range(start, off_ep + 1) if n not in eps]
            else:
                remaining = [n for n in range(1, off_ep + 1) if n not in eps]
            if remaining:
                return {"ok": True, "http": int(st or 0), "transferred": transferred,
                        "progressed": False, "cloud_caught_up": False,
                        "remaining_missing": remaining,
                        "reason": "transferred_non_gap_or_already_present"}
            return {"ok": True, "http": int(st or 0), "transferred": transferred,
                    "progressed": True, "cloud_caught_up": True}
        except Exception:
            pass
    return {
        "ok": True,
        "http": int(st or 0),
        "transferred": transferred,
        "progressed": transferred > 0,
        "lagging_confirmed": transferred <= 0,
    }


def _default_switch(gap: Mapping, task: Mapping) -> dict:
    """Step 2: existing multisrc search + preview + ft_llm_gate task switch."""
    tid = task.get("task_id")
    if not tid:
        return {"ok": False, "reason": "missing_task_id"}
    cmd = [sys.executable, os.path.join(SCRIPTS, "ft_multisrc.py"), "--only", str(int(tid)), "--apply", "--allow-dead-cur"]
    if task.get("lifecycle") == "auto_stalled" or not task.get("enabled", True):
        cmd.append("--allow-stalled")
    try:
        cp = subprocess.run(cmd, cwd=PROJ, capture_output=True, text=True, timeout=180)
    except subprocess.TimeoutExpired:
        return {"ok": False, "busy": True, "deferred": True, "reason": "ft_multisrc_timeout"}
    except Exception as exc:
        return {"ok": False, "reason": "ft_multisrc_spawn_" + type(exc).__name__}
    out = (cp.stdout or "") + "\n" + (cp.stderr or "")
    if re.search(r"139\s*限流熔断开启|9596", out):
        return {"ok": False, "guard_blocked": True, "reason": "139_circuit_breaker_or_9596"}
    if cp.returncode == 75 or "另一 ft_multisrc 实例" in out or "写锁繁忙" in out:
        return {"ok": False, "busy": True, "deferred": True, "reason": "multisrc_or_writer_busy"}
    if "已安全切换" in out or re.search(r"切换\s*[1-9]\d*\s*个", out):
        return {"ok": True, "stage": "tier1_switch", "reason": "ft_multisrc_switched_with_llm_gate"}
    return {"ok": False, "reason": "no_clean_tier1_source_after_gate"}


def _default_queue(gap: Mapping, task: Mapping) -> dict:
    """Step 3: enqueue missing-episode relay job for the night 00:15 window.

    Queueing is allowed even when a transient gate is active: the relay executor
    enforces the data-volume <100 GiB disk watermark and 115 <=5 quota at execution time.
    """
    import ft_relay_pipeline as rp
    policy = rp.load_relay_policy()
    ledger = rp.load_ledger()
    title = str(task.get("title") or gap.get("core") or "").strip()
    if not title:
        return {"ok": False, "reason": "missing_title"}
    missing = task.get("missing_episodes") or []
    missing = sorted({int(x) for x in missing if int(x) > 0})
    gap_ep = max(1, int(gap.get("official_gap") or len(missing) or 1))
    if not missing:
        # Fallback for old audit records without cloud episodes: assume tail gap.
        ce = int(task.get("cloud_ep") or gap.get("cloud_ep") or gap.get("cloud_max") or 0)
        oe = int(gap.get("official_ep") or 0)
        if oe > ce:
            missing = list(range(ce + 1, oe + 1))
    estimated_gib = max(1.0, min(150.0, round(max(len(missing), 1) * 1.6, 1)))
    gate = rp.check_disk_and_write_gates(int(estimated_gib * (1024 ** 3)), ledger, policy)
    q_ok, q_msg = rp.check_115_quota(ledger, policy)
    is_anime = str(gap.get("dir") or "").startswith("/家庭影院/动漫/")
    res = rp.enqueue_relay_job(
        ledger, policy,
        title=title, year=task.get("year"), tmdb_id=task.get("tmdb_id"), media_type="tv",
        source_mode="auto", estimated_gib=estimated_gib,
        priority="high" if task.get("pending_exhausted") else "normal",
        reason="stall_true_gap:task=%s:eps=%s" % (task.get("task_id"), ",".join(str(x) for x in missing)),
        episodes=missing,
        is_anime=is_anime,
    )
    if res.get("ok"):
        return {
            "ok": True, "stage": "relay_queue", "job_id": res.get("job_id"),
            "dedup": bool(res.get("dedup")), "source_mode": res.get("source_mode"),
            "episodes": res.get("episodes") or missing,
            "estimated_gib": estimated_gib, "gate": gate, "q115_ok": bool(q_ok),
            "q115_detail": str(q_msg)[:80],
        }
    err = str(res.get("error") or "enqueue_failed")
    if err == "no_tier2_or_tier3_source_found":
        return {"ok": False, "reason": "no_clean_tier2_or_115_source", "gate": gate, "q115_ok": bool(q_ok)}
    return {"ok": False, "reason": err[:100], "gate": gate, "q115_ok": bool(q_ok)}


def _default_normalize(gap: Mapping, task: Mapping) -> dict:
    """Rename unnormalized legacy files in the task directory to canonical SxxExx names."""
    tid = task.get("task_id")
    if not tid:
        return {"ok": False, "reason": "missing_task_id"}
    try:
        import ft_episode_normalize as epn
        res = epn.normalize_for_task(int(tid), publish=True, log_fn=lambda m: None)
    except Exception as exc:
        return {"ok": False, "reason": "normalize_" + type(exc).__name__}
    return {
        "ok": bool(res.get("ok")),
        "renamed_count": int(res.get("renamed_count") or 0),
        "renamed": res.get("renamed") or [],
        "strm_publish": res.get("strm_publish"),
    }


def run_remediation_sequence(
    gap: Mapping,
    task: Mapping,
    *,
    guard_fn: Callable | None = None,
    refresh_fn: Callable | None = None,
    switch_fn: Callable | None = None,
    queue_fn: Callable | None = None,
) -> dict:
    """Run ordered controlled remediation. Pure/injectable for deterministic tests."""
    if not gap.get("remediation_eligible") or gap.get("classification") != "confirmed_true_gap":
        return {"status": "skipped", "stage": "none", "needs_manual": False, "reason": "not_confirmed_true_gap"}
    if gap.get("lifecycle") == "manual_abandoned":
        return {"status": "skipped", "stage": "none", "needs_manual": False, "reason": "manual_abandoned"}
    guard_fn = guard_fn or _default_guard
    refresh_fn = refresh_fn or _default_refresh
    switch_fn = switch_fn or _default_switch
    queue_fn = queue_fn or _default_queue
    try:
        g = guard_fn(gap, task) or {"ok": True}
    except Exception as exc:
        g = {"ok": False, "manual": False, "deferred": True, "reason": "guard_exception:" + type(exc).__name__}
    if not g.get("ok"):
        status = "needs_manual" if g.get("manual", True) else "deferred"
        return {"status": status, "stage": "guard", "needs_manual": status == "needs_manual",
                "reason": str(g.get("reason") or "guard_blocked")[:120]}

    # 1) refresh/re-run original task first (skip only for disabled auto-stalled tasks
    #    or when the live source has no episode that cloud lacks — re-running only
    #    duplicates already-present files and must not short-circuit the switch/relay path).
    _skip_refresh = False
    _src_eps = set(int(x) for x in (gap.get("source_episodes") or []) if str(x).isdigit())
    _cloud_eps = set(int(x) for x in (gap.get("cloud_episodes") or []) if str(x).isdigit())
    if _src_eps and _cloud_eps and _src_eps.issubset(_cloud_eps):
        _skip_refresh = True
    if task.get("enabled", True) and not _skip_refresh:
        try:
            r1 = refresh_fn(gap, task) or {}
        except Exception as exc:
            r1 = {"ok": False, "reason": "refresh_exception:" + type(exc).__name__}
        if r1.get("ok") and (r1.get("progressed") is True or int(r1.get("transferred") or 0) > 0 or r1.get("cloud_caught_up") is True):
            return {"status": "handled", "stage": "refresh", "needs_manual": False,
                    "reason": "original_task_refreshed", "transferred": int(r1.get("transferred") or 0)}
        if r1.get("guard_blocked"):
            return {"status": "deferred", "stage": "refresh", "needs_manual": False,
                    "reason": str(r1.get("reason") or "refresh_guard_blocked")[:120]}

    # 2) original source still lagging/stopped: try existing clean Tier1 switch
    #    (ft_multisrc already runs PanSou search, preview and ft_llm_gate).
    try:
        r2 = switch_fn(gap, task) or {}
    except Exception as exc:
        r2 = {"ok": False, "reason": "switch_exception:" + type(exc).__name__}
    if r2.get("ok"):
        return {"status": "handled", "stage": "tier1_switch", "needs_manual": False,
                "reason": str(r2.get("reason") or "tier1_switched")[:120]}
    if r2.get("guard_blocked"):
        return {"status": "deferred", "stage": "tier1_switch", "needs_manual": False,
                "reason": str(r2.get("reason") or "switch_guard_blocked")[:120]}
    if r2.get("busy") or r2.get("deferred"):
        return {"status": "deferred", "stage": "tier1_switch", "needs_manual": False,
                "reason": str(r2.get("reason") or "tier1_worker_busy")[:120]}

    # 3) no clean 139 source: enqueue missing-episode relay queue (guarded at execution time).
    try:
        r3 = queue_fn(gap, task) or {}
    except Exception as exc:
        r3 = {"ok": False, "reason": "queue_exception:" + type(exc).__name__}
    if r3.get("ok"):
        return {"status": "handled", "stage": "relay_queue", "needs_manual": False,
                "reason": "relay_job_enqueued", "job_id": r3.get("job_id"),
                "dedup": bool(r3.get("dedup")), "estimated_gib": r3.get("estimated_gib"),
                "episodes": r3.get("episodes") or task.get("missing_episodes") or [],
                "source_mode": r3.get("source_mode")}
    if r3.get("deferred_gate") or r3.get("busy") or r3.get("deferred"):
        return {"status": "deferred", "stage": "relay_queue", "needs_manual": False,
                "reason": str(r3.get("reason") or "relay_queue_deferred")[:120]}
    return {"status": "needs_manual", "stage": "relay_queue", "needs_manual": True,
            "reason": str(r3.get("reason") or r2.get("reason") or "no_clean_source")[:120]}


def _state_record_for(state: Mapping, tid: Any) -> dict:
    tasks = state.get("tasks") if isinstance(state, dict) else {}
    rec = tasks.get(str(tid)) if isinstance(tasks, dict) else None
    return dict(rec) if isinstance(rec, dict) else {}


def _relay_job_state(job_id: str) -> str:
    if not job_id:
        return ""
    try:
        led = _load_json(LEDGER_PATH, {})
        job = (led.get("jobs") or {}).get(str(job_id)) or {}
        return str(job.get("state") or "")
    except Exception:
        return ""


def _send_three_day_alert(task: Mapping, gap: Mapping, first_date: str) -> bool:
    try:
        from lib.ft_common import send_feishu_notify
        title = task.get("title") or gap.get("core") or "未知剧集"
        eps = task.get("missing_episodes") or gap.get("missing_episodes") or []
        eps_txt = "、".join("E%02d" % int(x) for x in eps[:12]) or "后续集数"
        text = (
            "⚠️ 家庭影院自动换源连续3天未找到干净新源：%s（taskID %s）。"
            "139/光鸭/115 三盘暂无可补齐 %s 的干净来源，已保持待换源观察，"
            "请稍后关注或手动确认。"
        ) % (title, task.get("task_id"), eps_txt)
        ok = send_feishu_notify(text, category="manual", event_key="stall_no_source:%s:%s" % (task.get("task_id"), first_date))
        return bool(ok)
    except Exception:
        return False


def remediate_audit(
    audit_path: str = AUDIT_PATH,
    *,
    state_path: str = STATE_PATH,
    official_path: str | None = None,
    execute: bool = False,
    max_gaps: int = 2,
    cooldown_sec: int = 1800,
    guard_fn: Callable | None = None,
    refresh_fn: Callable | None = None,
    switch_fn: Callable | None = None,
    queue_fn: Callable | None = None,
    normalize_fn: Callable | None = None,
    now_ts: float | None = None,
) -> dict:
    """Annotate audit gaps officially and, when execute=True, remediate bounded gaps."""
    now_ts = time.time() if now_ts is None else float(now_ts)
    doc = _load_json(audit_path, None)
    if not isinstance(doc, dict):
        return {"ok": False, "error": "audit_unreadable"}
    official_items = load_official_items(path=official_path) if official_path else load_official_items()
    gaps = list(doc.get("gaps") or [])
    annotated = []
    for g in gaps:
        if not isinstance(g, dict):
            continue
        c = classify_stall_gap(g, official_items)
        if isinstance(g.get("remediation"), dict):
            c["remediation"] = g["remediation"]
        annotated.append(c)
    doc["gaps"] = annotated
    doc["official_verified_at"] = _now_iso(now_ts)
    doc["gap_class_summary"] = {
        "confirmed_true_gap": sum(1 for g in annotated if g.get("classification") == "confirmed_true_gap"),
        "false_positive": sum(1 for g in annotated if str(g.get("classification", "")).startswith("false_positive")),
        "unconfirmed_or_unknown": sum(1 for g in annotated if g.get("classification") not in ("confirmed_true_gap", "no_gap") and not str(g.get("classification", "")).startswith("false_positive")),
    }
    state = _load_json(state_path, {"schema": 1, "tasks": {}, "runs": []})
    if not isinstance(state, dict):
        state = {"schema": 1, "tasks": {}, "runs": []}
    state.setdefault("tasks", {})
    state.setdefault("runs", [])
    results = []
    processed = 0
    attempts = 0
    max_substantive = max(1, int(max_gaps))
    max_attempts = max_substantive * 2
    waiting_cooldown_sec = max(int(cooldown_sec), 72000)  # 20h same-day dedup for waiting_source
    normalize_fn = normalize_fn or _default_normalize

    # Fair round-robin scheduling: prioritize pending_exhausted, then never-tried /
    # least-recently-attempted gaps so max_gaps=1/2 never starves later shows.
    eligible_entries = []
    for idx, g in enumerate(annotated):
        if g.get("lifecycle") == "manual_abandoned":
            continue
        if not g.get("remediation_eligible") or g.get("classification") != "confirmed_true_gap":
            continue
        if not (g.get("enabled") is True or g.get("lifecycle") == "auto_stalled"):
            continue
        task = _task_info(g)
        tid = task.get("task_id")
        if not tid:
            continue
        prev = _state_record_for(state, tid)
        try:
            last_ts = float(prev.get("ts") or 0)
        except (TypeError, ValueError):
            last_ts = 0.0
        # Sort key: pending_exhausted first, then least-recently-attempted (0 = never tried)
        sort_key = (
            0 if g.get("pending_exhausted") else 1,
            0 if last_ts == 0.0 else 1,
            last_ts,
            idx,
        )
        eligible_entries.append((sort_key, g, task, tid, prev, last_ts))
    eligible_entries.sort(key=lambda item: item[0])

    for _sk, g, task, tid, prev, last_ts in eligible_entries:
        # A handled gap with the same/smaller official gap is idempotent for 24h.
        if prev.get("status") == "handled" and int(prev.get("gap_episodes") or 0) >= int(g.get("official_gap") or 0):
            if now_ts - last_ts < 86400:
                if prev.get("stage") == "relay_queue" and prev.get("job_id"):
                    _js = _relay_job_state(str(prev.get("job_id")))
                    if _js:
                        prev = dict(prev, relay_job_state=_js)
                        state["tasks"][str(tid)] = prev
                g["remediation"] = prev
                g["remediation_status"] = "handled"
                results.append({"task_id": tid, "status": "skipped_already_handled", "needs_manual": False, "stage": prev.get("stage")})
                continue
        if prev.get("status") == "handled" and prev.get("stage") == "relay_queue" and prev.get("job_id"):
            _js = _relay_job_state(str(prev.get("job_id")))
            if _js in ("APPROVED_QUEUED", "PAUSED_GATE", "UPLOADING", "DOWNLOADING", "PUBLISHED"):
                prev = dict(prev, relay_job_state=_js)
                state["tasks"][str(tid)] = prev
                g["remediation"] = prev
                g["remediation_status"] = "handled"
                results.append({"task_id": tid, "status": "skipped_already_handled", "needs_manual": False, "stage": "relay_queue", "relay_job_state": _js})
                continue
        eff_cd = waiting_cooldown_sec if (
            prev.get("status") in ("waiting_source", "alerted_no_source")
            and int(prev.get("gap_episodes") or 0) >= int(g.get("official_gap") or 0)
        ) else cooldown_sec
        if last_ts and now_ts - last_ts < eff_cd and prev.get("status") in ("deferred", "needs_manual", "waiting_source", "alerted_no_source"):
            g["remediation"] = prev
            g["remediation_status"] = prev.get("status")
            g["needs_manual"] = False
            results.append({"task_id": tid, "status": "skipped_cooldown", "needs_manual": False, "reason": prev.get("reason")})
            continue
        if not execute:
            results.append({"task_id": tid, "status": "planned", "stage": "dry_run", "needs_manual": False,
                            "official_gap": int(g.get("official_gap") or 0),
                            "missing_episodes": task.get("missing_episodes") or []})
            continue
        if processed >= max_substantive or attempts >= max_attempts:
            results.append({"task_id": tid, "status": "deferred", "stage": "queue", "needs_manual": False,
                            "reason": "max_gaps_per_cycle_reached"})
            continue
        attempts += 1
        norm_outcome = None
        if task.get("normalize_needed"):
            try:
                norm_outcome = normalize_fn(g, task) or {}
            except Exception as exc:
                norm_outcome = {"ok": False, "reason": "normalize_exception:" + type(exc).__name__}
        outcome = run_remediation_sequence(
            g, task, guard_fn=guard_fn, refresh_fn=refresh_fn, switch_fn=switch_fn, queue_fn=queue_fn,
        )
        status = outcome.get("status")
        needs_manual = bool(outcome.get("needs_manual"))
        reason = str(outcome.get("reason") or "")[:160]
        # Map all-drive no-source and soft guard blocks into waiting pool; never raise
        # daily P1/alert until 3 consecutive days without any clean source.
        no_source_dates = list(prev.get("no_source_dates") or [])
        alerted_at = prev.get("alerted_at")
        alert_sent = False
        if status == "needs_manual" and reason in NO_SOURCE_REASONS:
            today = _today(now_ts)
            if today not in no_source_dates:
                no_source_dates.append(today)
            no_source_dates = sorted(no_source_dates)[-7:]
            consecutive = 0
            try:
                dset = set(no_source_dates)
                d0 = datetime.date.fromisoformat(today)
                while (d0 - datetime.timedelta(days=consecutive)).isoformat() in dset:
                    consecutive += 1
            except Exception:
                consecutive = len(no_source_dates)
            status = "waiting_source"
            needs_manual = False
            if consecutive >= 3:
                first_date = sorted(no_source_dates)[0]
                event_key = "stall_no_source:%s:%s" % (tid, first_date)
                if prev.get("alert_event_key") == event_key and prev.get("alerted"):
                    status = "alerted_no_source"
                else:
                    queued = _send_three_day_alert(task, g, first_date)
                    alert_sent = queued
                    if queued:
                        alerted_at = _now_iso(now_ts)
                        status = "alerted_no_source"
        elif status in ("handled", "deferred"):
            no_source_dates = []
        if status == "needs_manual" and reason == "guard_exception":
            needs_manual = True
        rec = {
            "status": status,
            "stage": outcome.get("stage"),
            "needs_manual": needs_manual,
            "reason": reason,
            "task_id": tid,
            "title": task.get("title"),
            "official_ep": g.get("official_ep"),
            "cloud_ep": g.get("cloud_ep"),
            "official_gap": g.get("official_gap"),
            "missing_episodes": task.get("missing_episodes") or [],
            "gap_episodes": int(g.get("official_gap") or 0),
            "ts": now_ts,
            "updated_at": _now_iso(now_ts),
            "no_source_dates": no_source_dates,
            "alerted": bool(alert_sent or prev.get("alerted") or status == "alerted_no_source"),
        }
        if alerted_at:
            rec["alerted_at"] = alerted_at
        if prev.get("alert_event_key"):
            rec["alert_event_key"] = prev.get("alert_event_key")
        if alert_sent:
            rec["alert_event_key"] = "stall_no_source:%s:%s" % (tid, sorted(no_source_dates)[0])
        for k in ("job_id", "dedup", "transferred", "estimated_gib", "episodes", "source_mode"):
            if outcome.get(k) is not None:
                rec[k] = outcome[k]
        if norm_outcome is not None:
            rec["normalize"] = norm_outcome
        state["tasks"][str(tid)] = rec
        state["runs"].append(dict(rec))
        state["runs"] = state["runs"][-100:]
        if rec["status"] != "deferred":
            processed += 1
        g["remediation"] = rec
        g["remediation_status"] = rec["status"]
        g["needs_manual"] = rec["needs_manual"]
        results.append(dict(rec))
    state["schema"] = 1
    state["updated_at"] = _now_iso(now_ts)
    doc["remediation_checked_at"] = _now_iso(now_ts)
    doc["remediation_summary"] = {
        "processed": processed,
        "needs_manual": sum(1 for r in results if r.get("needs_manual")),
        "handled": sum(1 for r in results if r.get("status") == "handled"),
        "deferred": sum(1 for r in results if r.get("status") == "deferred"),
        "queued": sum(1 for r in results if r.get("stage") == "relay_queue" and r.get("status") == "handled"),
        "waiting_source": sum(1 for r in results if r.get("status") in ("waiting_source", "alerted_no_source")),
        "results": results,
    }
    if execute:
        _atomic_json(state_path, state, mode=0o600)
        _atomic_json(audit_path, doc, mode=0o640)
    return {"ok": True, "execute": bool(execute), "processed": processed,
            "summary": doc["remediation_summary"], "gap_class_summary": doc["gap_class_summary"]}


def _self_test() -> dict:
    gap = {"classification": "confirmed_true_gap", "remediation_eligible": True, "official_gap": 2, "core": "测试剧", "enabled": True}
    task = {"task_id": 1, "title": "测试剧", "year": 2026, "enabled": True}
    calls = []
    def guard(g, t): calls.append("guard"); return {"ok": True}
    def rf_ok(g, t): calls.append("refresh_ok"); return {"ok": True, "transferred": 2, "progressed": True}
    def rf_lag(g, t): calls.append("refresh_lag"); return {"ok": True, "transferred": 0, "lagging_confirmed": True}
    def sw_ok(g, t): calls.append("switch_ok"); return {"ok": True}
    def sw_no(g, t): calls.append("switch_no"); return {"ok": False, "reason": "no_clean_tier1_source_after_gate"}
    def q_ok(g, t): calls.append("queue_ok"); return {"ok": True, "job_id": "relay_test"}
    def q_no(g, t): calls.append("queue_no"); return {"ok": False, "reason": "no_clean_tier2_or_115_source"}
    r1 = run_remediation_sequence(gap, task, guard_fn=guard, refresh_fn=rf_ok, switch_fn=sw_ok, queue_fn=q_ok)
    assert r1["status"] == "handled" and r1["stage"] == "refresh" and calls[:2] == ["guard", "refresh_ok"], (r1, calls)
    calls.clear()
    r2 = run_remediation_sequence(gap, task, guard_fn=guard, refresh_fn=rf_lag, switch_fn=sw_ok, queue_fn=q_ok)
    assert r2["status"] == "handled" and r2["stage"] == "tier1_switch" and calls == ["guard", "refresh_lag", "switch_ok"], (r2, calls)
    calls.clear()
    r3 = run_remediation_sequence(gap, task, guard_fn=guard, refresh_fn=rf_lag, switch_fn=sw_no, queue_fn=q_ok)
    assert r3["status"] == "handled" and r3["stage"] == "relay_queue" and calls == ["guard", "refresh_lag", "switch_no", "queue_ok"], (r3, calls)
    calls.clear()
    r4 = run_remediation_sequence(gap, task, guard_fn=guard, refresh_fn=rf_lag, switch_fn=sw_no, queue_fn=q_no)
    assert r4["status"] == "needs_manual" and r4["needs_manual"] is True, r4
    r5 = run_remediation_sequence(gap, task, guard_fn=lambda g, t: {"ok": False, "manual": True, "reason": "139_circuit_breaker_open"}, refresh_fn=rf_ok, switch_fn=sw_ok, queue_fn=q_ok)
    assert r5["status"] == "needs_manual" and r5["stage"] == "guard", r5
    # auto-stalled disabled task skips refresh and goes straight to tier1 switch
    stalled_task = dict(task, enabled=False, lifecycle="auto_stalled")
    calls.clear()
    r6 = run_remediation_sequence(dict(gap, lifecycle="auto_stalled", enabled=False), stalled_task,
                                  guard_fn=guard, refresh_fn=rf_ok, switch_fn=sw_ok, queue_fn=q_ok)
    assert r6["status"] == "handled" and r6["stage"] == "tier1_switch" and calls == ["guard", "switch_ok"], (r6, calls)
    # manual abandoned never runs
    r7 = run_remediation_sequence(dict(gap, lifecycle="manual_abandoned"), task,
                                  guard_fn=guard, refresh_fn=rf_ok, switch_fn=sw_ok, queue_fn=q_ok)
    assert r7["status"] == "skipped" and r7["reason"] == "manual_abandoned", r7
    # relay gate check: unlimited daily write (0) admits >150 GiB cumulative write while <100 GiB disk still pauses
    import ft_relay_pipeline as _rp
    _pol = _rp.load_relay_policy()
    assert int(_pol.get("daily_write_limit_gib") or 0) == 0, _pol
    class _VFS:
        def __init__(self, gib):
            self.f_frsize = 4096
            self.f_bavail = (gib * (1024 ** 3)) // 4096
    import pathlib as _pl; _led = _rp.load_ledger(_pl.Path("/nonexistent/rem_self_test.json"))
    _led["daily_written_bytes"]["2026-12-17"] = 250 * (1024 ** 3)
    _g_ok = _rp.check_disk_and_write_gates(20 * 1024**3, _led, _pol, statvfs_fn=lambda _: _VFS(300), today_str="2026-12-17")
    assert _g_ok["admitted"] is True and _g_ok["reason"] == "ok", _g_ok
    _g_low = _rp.check_disk_and_write_gates(20 * 1024**3, _led, _pol, statvfs_fn=lambda _: _VFS(95), today_str="2026-12-17")
    assert _g_low["admitted"] is False and _g_low["paused_low_disk"] is True, _g_low
    return {"self_test": "PASS", "cases": 8}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--self-test", action="store_true")
    ap.add_argument("--dry-run", action="store_true", help="classify/plan only; never call external actions")
    ap.add_argument("--execute", action="store_true", help="actually run controlled remediation (requires lock)")
    ap.add_argument("--max-gaps", type=int, default=2)
    ap.add_argument("--audit-path", default=AUDIT_PATH)
    ap.add_argument("--state-path", default=STATE_PATH)
    args = ap.parse_args(argv)
    if args.self_test:
        print(json.dumps(_self_test(), ensure_ascii=False))
        return 0
    if args.execute and args.dry_run:
        ap.error("--execute and --dry-run are mutually exclusive")
    if not args.execute:
        res = remediate_audit(args.audit_path, state_path=args.state_path, execute=False, max_gaps=args.max_gaps)
        print(json.dumps(res, ensure_ascii=False))
        return 0
    lock_cm = acquire_shared_lock("ft_stall_remediate.lock", timeout=0)
    try:
        lock_cm.__enter__()
    except (SharedLockBusy, OSError):
        print(json.dumps({"ok": False, "error": "remediate_lock_busy_single_concurrency"}, ensure_ascii=False))
        return 75
    try:
        res = remediate_audit(args.audit_path, state_path=args.state_path, execute=True, max_gaps=args.max_gaps)
        print(json.dumps(res, ensure_ascii=False))
        return 0 if res.get("ok") else 1
    finally:
        try:
            lock_cm.__exit__(None, None, None)
        except OSError:
            pass


if __name__ == "__main__":
    raise SystemExit(main())
