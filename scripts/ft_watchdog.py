#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""追更探测器 v3.2：源稳定签名 + 持久 pending + 有界跨轮退避。

HTTP 成功不代表转存成功。未知提交只读对账；真实终态与任务/文件进度
均证实后才能清 pending。负缓存按 6h 冷却、每轮最多两源重新实测，
排播缓存仅用于探测节拍。详见 WATCHDOG-RETRY-20261205.md。
"""
import contextlib
import datetime
import fcntl
import hashlib
import json
import os
import random
import shlex
import sqlite3
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from lib.ft_preview_cache import cached_preview_batch
from lib.ft_safety import shared_lock_path
from lib.ft_common import (
    CasxClient,
    CircuitBreaker139,
    DB_PATH,
    DeadShareCache,
    PROJ,
    atomic_write_json,
    extract_share_id,
    ep_of,
    is_permanent_ban_text,
    schedule_tier,
)

STATE = os.path.join(PROJ, "watch_state.json")
LOG = os.path.join(PROJ, "watch.log")
CLIENT = CasxClient()


def log(m):
    line = f"[{datetime.datetime.now().strftime('%F %T')}] {m}"
    print(line, flush=True)
    try:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def gate_ready(gate_file, min_interval_sec):
    try:
        last = float(open(gate_file, encoding="utf-8").read().strip())
        if time.time() - last < min_interval_sec:
            return False
    except Exception:
        pass
    return True


def gate_touch(gate_file):
    try:
        with open(gate_file, "w", encoding="utf-8") as f:
            f.write(str(time.time()))
    except OSError:
        pass


def gate_due(gate_file, min_interval_sec):
    if not gate_ready(gate_file, min_interval_sec):
        return False
    gate_touch(gate_file)
    return True


def adaptive_interval_sec(poll_mode, old_state, sched_meta, now_epoch):
    """根据排播模式与最近活跃时间返回该分享的最小探测间隔（秒）。"""
    if poll_mode == "off_day_low_freq":
        return 12 * 3600
    if poll_mode != "adaptive_unknown":
        return 0
    last_chg = float((old_state or {}).get("last_changed_at") or 0)
    if not last_chg:
        last_chg = float((sched_meta or {}).get("last_transfer_ts") or 0)
    if not last_chg:
        return 45 * 60
    idle = max(0.0, now_epoch - last_chg)
    if idle <= 48 * 3600:
        return 0
    if idle <= 7 * 86400:
        return 45 * 60
    return 120 * 60


def is_perm_banned(task):
    ban = str(task.get("shareurl_ban") or "")
    return bool(ban and is_permanent_ban_text(ban))


# Retry state is per task (several tasks may share one source). Never persist API bodies.
RETRY_LIMIT = 6
RETRY_BASE_SEC = 300
RETRY_CAP_SEC = 6 * 3600
RUNS_PER_ROUND = 3
DEAD_RECHECK_SEC = 6 * 3600
DEAD_RECHECK_LIMIT = 2


def source_summary(item):
    """Order-independent batch profile; latest_video is an arbitrary sample, not max."""
    mp = item.get("media_profile") or {}
    eps = sorted({int(e) for e in mp.get("episodes", []) if str(e).isdigit()})
    maximum = max(eps, default=0) or int(mp.get("episode_max") or 0)
    stable = [eps, sorted(mp.get("seasons") or []), mp.get("video_count"), mp.get("total_size")]
    signature = hashlib.sha256(json.dumps(stable, sort_keys=True).encode()).hexdigest()
    return signature, maximum, mp.get("video_count")


def execution_snapshot(tid, after=0):
    """Read only, exact task id. Missing evidence must never authorize a resend."""
    try:
        with contextlib.closing(sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=5)) as con:
            rows = con.execute("SELECT id,status,result_json FROM task_executions WHERE task_id=? AND id>? ORDER BY id DESC", (tid, after)).fetchall()
            progress_row = con.execute("SELECT transferred_progress_episode FROM tasks WHERE id=?", (tid,)).fetchone()
            progress = int((progress_row or [0])[0] or 0)
            return rows, progress
    except (sqlite3.Error, OSError, ValueError):
        return None, 0


def file_progress(execution_id, target, allow_existing=True):
    return target in execution_episodes(execution_id, allow_existing)


def execution_episodes(execution_id, allow_existing=True):
    """Exact episode evidence, never infer a lower missing episode from a maximum."""
    try:
        with contextlib.closing(sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=5)) as con:
            rows = con.execute("SELECT target_name,origin_name,status FROM task_execution_files WHERE task_execution_id=? AND status IN ('success','skipped_existing')", (execution_id,)).fetchall()
            return {ep_of(name) or ep_of(origin) for name, origin, status in rows
                    if allow_existing or status == "success"} - {None}
    except (sqlite3.Error, OSError):
        return set()


def run_outcome(http_status, body):
    if isinstance(body, dict):
        result = body.get("result") if isinstance(body.get("result"), dict) else body
        statuses = {body.get("status"), result.get("status")}
        counts = result.get("counts") or {}
        if "failed" in statuses or int(counts.get("failed") or 0) > 0:
            return "failed"
        if 200 <= http_status < 300 and "success" in statuses:
            return "success"
    # A gateway error, timeout or accepted/running response is NOT a failed run.
    if http_status in (400, 403, 404, 409, 422, 429):
        return "failed"
    return "unknown"


def defer_pending(pending, now, reason):
    pending["phase"] = "exhausted" if pending["attempts"] >= RETRY_LIMIT else "retry"
    pending["reason"] = reason
    pending["next_retry_at"] = now + min(RETRY_CAP_SEC, RETRY_BASE_SEC * 2 ** max(0, pending["attempts"] - 1))
    if reason == "rate_limited":
        pending["next_retry_at"] = max(pending["next_retry_at"], now + 2700)


def pending_review_reason(pending):
    """Fail closed: legacy intent and replacement acceptance need human evidence.

    No same-name/size, cached object, season-zero inference, or skipped_existing
    may authorize clearing a require_file generation. No cloud calls or writes.
    Explicit catchup generated by queue_generation has require_file=False.
    """
    if pending.get("intent") == "replacement_candidate":
        return "replacement_requires_identity_and_quality_review"
    if pending.get("require_file") is True:
        return "legacy_intent_unresolved" if "intent" not in pending else "inconsistent_require_file_intent"
    return None


def reconcile_pending(tid, pending, now):
    # after_execution_id belongs to the original submission. Observations must
    # not advance it: a newer failure can never hide an older relevant success.
    rows, progress = execution_snapshot(tid, pending.get("after_execution_id", 0))
    if not rows:
        return False
    if any(r[1] not in ("success", "failed", "cancelled", "canceled") for r in rows):
        pending["phase"] = "unknown"
        return False
    # REWORK2: never reinterpret an ambiguous old generation as catchup.
    if pending_review_reason(pending):
        return False
    required = set(pending.get("required_episodes") or [])
    target = int(pending.get("target_episode") or 0)
    evidence = set()
    terminal_success = False
    for eid, status, raw in rows:
        try:
            result = json.loads(raw or "{}")
        except (TypeError, ValueError):
            result = {}
        if run_outcome(200, {"status": status, "result": result}) != "success":
            continue
        terminal_success = True
        evidence.update(execution_episodes(eid, allow_existing=not pending.get("require_file")))
        if not required and not target and int((result.get("counts") or {}).get("transferred") or 0) > 0:
            return True
    if terminal_success:
        if required and required <= evidence:
            return True
        if not required and target and not pending.get("require_file") and progress >= target:
            return True
        if not required and target in evidence:
            return True
    # Do not move the backoff on every observation of the same terminal rows.
    observed = max(r[0] for r in rows)
    if observed != pending.get("observed_terminal_id"):
        pending["observed_terminal_id"] = observed
        defer_pending(pending, now, "no_file_progress" if terminal_success else "execution_failed")
    return False


def complete_generation(pending_map, key, tid):
    pending = pending_map[key]
    successors = pending.get("successors") or []
    if not successors:
        del pending_map[key]
        return
    # Promotion is a new generation, not a merged maximum. Its evidence starts
    # strictly after everything seen while reconciling the preceding generation.
    rows, _progress = execution_snapshot(tid)
    if rows is None:
        pending["reason"] = "promotion_db_unavailable"
        return
    successor = successors[0]
    successor.update(after_execution_id=max((r[0] for r in rows), default=0),
                     require_file=bool(successor.get("intent") == "replacement_candidate"), successors=successors[1:])
    pending_map[key] = successor


def queue_generation(cur, old, tid, signature, maximum, episodes):
    pending_map = cur.setdefault("pending", {})
    key = str(tid)
    # R2_WATCHDOG_INTENT: distinguish catchup vs replacement_candidate; reject None DB snapshot
    required = sorted(set(episodes) - set(old.get("source_episodes") or []))
    replacement = not required
    intent = "replacement_candidate" if replacement else "catchup"
    if replacement:
        required = sorted(set(episodes))
    if not required and maximum:
        required = [maximum]
    rows, _progress = execution_snapshot(tid)
    if rows is None:
        return
    generation = {"phase": "review" if replacement else "retry", "intent": intent,
                  "attempts": 0, "next_retry_at": 0,
                  "after_execution_id": max((r[0] for r in rows), default=0),
                  "source_signature": signature, "required_episodes": required,
                  "target_episode": max(required, default=maximum),
                  "require_file": replacement}
    if key not in pending_map:
        pending_map[key] = generation
    else:
        # Preserve the active generation's uncertainty, retry budget and evidence.
        # Each observed successor keeps its own exact demands and signature.
        pending_map[key].setdefault("successors", []).append(generation)


def pending_summary(cur):
    counts, tasks = {}, {}
    for key, pending in (cur.get("pending") or {}).items():
        phase = pending.get("phase", "unknown")
        counts[phase] = counts.get(phase, 0) + 1
        queued = len(pending.get("successors") or [])
        if queued:
            counts["queued"] = counts.get("queued", 0) + queued
        tasks[key] = {field: pending.get(field) for field in (
            "phase", "attempts", "reason", "next_retry_at", "submitted_at",
            "after_execution_id", "source_signature", "required_episodes")}
        tasks[key]["successor_count"] = queued
    return {"schema_version": 1, "counts": counts, "tasks": tasks}


def process_pending(state, sid2tids, cb):
    from lib.ft_guards import api139_budget_level
    dispatched = 0
    for sid, cur in state.items():
        pending_map = cur.get("pending") or {}
        for key in list(pending_map):
            tid = int(key)
            if tid not in sid2tids.get(sid, []):
                continue  # disabled, banned, dead or removed task: no mutation
            pending = pending_map[key]
            now = time.time()
            if pending.get("phase") == "unknown":
                if reconcile_pending(tid, pending, now):
                    complete_generation(pending_map, key, tid)
                    log(f"任务 #{tid} 已对账当前代终态及文件进度")
                atomic_write_json(STATE, state)
                continue
            # Reconcile all post-watermark executions even during backoff or
            # after budget exhaustion. Completion never consumes a queued demand.
            if reconcile_pending(tid, pending, now):
                complete_generation(pending_map, key, tid)
                atomic_write_json(STATE, state)
                continue
            if pending.get("phase") in ("unknown", "exhausted", "review") or now < pending.get("next_retry_at", 0):
                atomic_write_json(STATE, state)
                continue
            if dispatched >= RUNS_PER_ROUND or cb.is_open() or api139_budget_level() != "ok":
                continue
            rows, _progress = execution_snapshot(tid)
            if rows is None or any(r[1] not in ("success", "failed", "cancelled", "canceled") for r in rows):
                continue
            # A retry belongs to the same generation: retain its original
            # evidence floor so disjoint successful retries can accumulate.
            submission_floor = max((r[0] for r in rows), default=0)
            pending.setdefault("after_execution_id", submission_floor)
            pending.update(phase="unknown", attempts=pending.get("attempts", 0) + 1,
                           last_submission_after_execution_id=submission_floor, submitted_at=now)
            # Write-ahead uncertainty: crash/timeout after dispatch may have committed remotely.
            atomic_write_json(STATE, state)
            with open(STATE, "rb") as checkpoint:
                os.fsync(checkpoint.fileno())
            dirfd = os.open(os.path.dirname(os.path.abspath(STATE)), os.O_RDONLY)
            try:
                os.fsync(dirfd)
            finally:
                os.close(dirfd)
            dispatched += 1
            try:
                code, body = CLIENT.request("POST", f"/tasks/{tid}/run", {}, timeout=60)
            except Exception:
                code, body = -1, None
            outcome = run_outcome(code, body)
            if outcome == "failed":
                # Log only a fixed error class, never raw response/authorization.
                text = json.dumps(body, ensure_ascii=False) if isinstance(body, dict) else str(body)
                reason = "auth_rejected_00010003" if "00010003" in text else "run_failed"
                if code == 429 or any(signal in text for signal in ("9596", "访问过于频繁", "请求过于频繁")):
                    reason = "rate_limited"
                defer_pending(pending, now, reason)
            elif outcome == "success":
                if reconcile_pending(tid, pending, now):
                    complete_generation(pending_map, key, tid)
                    log(f"任务 #{tid} 已确认当前代转存终态及文件进度")
                elif pending["phase"] == "unknown":
                    # A terminal HTTP response cannot override contradictory
                    # running/unknown rows or an unreadable execution database.
                    rows, _progress = execution_snapshot(tid, pending.get("after_execution_id", 0))
                    if rows is not None and all(r[1] in ("success", "failed", "cancelled", "canceled") for r in rows):
                        defer_pending(pending, now, "no_file_progress")
            log(f"任务 #{tid} watchdog pending={pending_map.get(key, {}).get('phase', 'cleared')}")
            atomic_write_json(STATE, state)
            if pending.get("reason") == "rate_limited":
                return  # first explicit throttling signal stops all writes this round


def _main():
    dry = "--dry" in sys.argv
    force = "--force" in sys.argv
    no_spawn = "--no-spawn-subjobs" in sys.argv
    do_trigger = ("--no-trigger" not in sys.argv) and (not dry)
    maxn = 100000
    if "--max" in sys.argv:
        maxn = int(sys.argv[sys.argv.index("--max") + 1])

    tier = schedule_tier()
    from lib.ft_guards import api139_budget_level, api139_usage
    _blvl = api139_budget_level()

    if not force and not dry:
        if tier == "sleep":
            return 0
        if tier == "normal" and not gate_ready("/tmp/ft_watchdog_normal.gate", 17 * 60):
            return 0
        if _blvl != "ok" and not gate_ready("/tmp/ft_watchdog_budget.gate", 45 * 60 if _blvl == "over" else 20 * 60):
            return 0
        if tier == "normal":
            gate_touch("/tmp/ft_watchdog_normal.gate")
        if _blvl != "ok":
            gate_touch("/tmp/ft_watchdog_budget.gate")
            log(f"[budget] 139 今日调用 {api139_usage().get('total', 0)} 已{'超预算' if _blvl == 'over' else '达 70%'}，本轮降频运行")

    cb = CircuitBreaker139()
    if cb.is_open():
        log(f"[circuit-breaker] 139 限流退避中(剩余{cb.remaining_sec()}s)，跳过本轮分享探测")
        return 0

    tasks = None
    if isinstance(CLIENT, CasxClient) and os.path.exists(DB_PATH):
        try:
            con = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=10)
            con.row_factory = sqlite3.Row
            tasks = [dict(r) for r in con.execute(
                "SELECT id, taskname, shareurl, pattern, enabled, shareurl_ban FROM tasks"
            )]
            con.close()
        except Exception:
            tasks = None
    if tasks is None:
        st_t, tasks = CLIENT.request("GET", "/tasks")
        if st_t != 200 or not isinstance(tasks, list):
            log(f"读取任务失败 st={st_t}")
            return 1

    st = {}
    if os.path.exists(STATE):
        try:
            with open(STATE, encoding="utf-8") as f:
                st = json.load(f)
            if not isinstance(st, dict):
                raise ValueError("invalid state")
        except (OSError, ValueError):
            log("ERROR: watchdog 状态损坏/不可读，拒绝覆盖及转存；需人工恢复")
            return 1
    dead_rechecks = 0
    dead_cache = DeadShareCache()
    seen, links = set(), []
    sid2tids = {}
    dead_skipped = 0
    for t in tasks:
        if not t.get("enabled"):
            continue
        pat = str(t.get("pattern") or "").strip()
        if pat == "^NOMATCH$":
            continue
        u = t.get("shareurl") or ""
        if "yun.139.com/shareweb" not in u:
            continue
        sid = extract_share_id(u)
        if not sid:
            continue
        # 负缓存不是永久真值；6h冷却后有界复验，不盲信 app.db 历史误标。
        prior = st.get(sid) or {}
        dec = dead_cache.decision(sid, positive_evidence={"ts": float(prior.get("source_alive_at") or 0)})
        negative = {"ts": dec.get("ts") or 0} if dec.get("state") in ("blocked_until", "cooldown_until") else {}
        negative_recheck = bool(is_perm_banned(t) or dec.get("state") in ("blocked_until", "cooldown_until"))
        if negative_recheck and sid not in seen:
            last = max(float(negative.get("ts") or 0), float(prior.get("negative_checked_at") or 0))
            if time.time() - last < DEAD_RECHECK_SEC or dead_rechecks >= DEAD_RECHECK_LIMIT:
                dead_skipped += 1
                continue
            dead_rechecks += 1
        sid2tids.setdefault(sid, []).append(t.get("id"))
        if sid in seen:
            continue
        seen.add(sid)
        links.append({"sid": sid, "url": u, "name": t.get("taskname"), "negative_recheck": negative_recheck})

    offday_skipped = 0
    adaptive_skipped = 0
    sched_file = os.path.join(PROJ, "_fill", "airing_schedule.json")
    now_epoch = time.time()
    if not force and os.path.exists(sched_file):
        try:
            with open(sched_file, encoding="utf-8") as f:
                sched_data = json.load(f)
            if now_epoch - float(sched_data.get("updated_ts") or 0) < 48 * 3600:
                by_sid = sched_data.get("by_sid") or {}
                filtered_links = []
                for c in links:
                    if c["negative_recheck"] or (st.get(c["sid"]) or {}).get("pending"):
                        filtered_links.append(c)
                        continue
                    s_meta = by_sid.get(c["sid"]) or {}
                    pmode = s_meta.get("poll_mode") or "high_freq"
                    min_gap = adaptive_interval_sec(pmode, st.get(c["sid"]), s_meta, now_epoch)
                    if min_gap > 0:
                        prev_chk = (st.get(c["sid"]) or {}).get("checked_at") or ""
                        if prev_chk:
                            try:
                                age_sec = (datetime.datetime.now() - datetime.datetime.fromisoformat(prev_chk)).total_seconds()
                                if 0 <= age_sec < min_gap:
                                    if pmode == "off_day_low_freq":
                                        offday_skipped += 1
                                    else:
                                        adaptive_skipped += 1
                                    continue
                            except Exception:
                                pass
                    filtered_links.append(c)
                links = filtered_links
        except Exception:
            pass

    links = links[:maxn]
    log(
        f"watchdog v3.2 启动 [{tier}]: 本轮探测 {len(links)} 个活跃分享 "
        f"(非更新日跳过 {offday_skipped} · 无排播退避跳过 {adaptive_skipped} · 死链/封禁跳过 {dead_skipped})"
    )

    changes = []
    now_iso = datetime.datetime.now().isoformat()
    B = 12
    for i in range(0, len(links), B):
        if cb.is_open():
            log("探测途中触发 139 9596 熔断，提前收尾保护账号")
            break
        chunk = links[i:i + B]
        for c in chunk:
            if c["negative_recheck"]:
                st.setdefault(c["sid"], {})["negative_checked_at"] = now_epoch
        if not dry:
            atomic_write_json(STATE, st)
        st_code, resp = cached_preview_batch(CLIENT, [c["url"] for c in chunk], ttl=540, timeout=180, use_cache=not (force or any(c["negative_recheck"] for c in chunk)))
        if st_code != 200 or not isinstance(resp, dict):
            log(f"batch {i // B} 异常: HTTP {st_code}")
            continue
        items = resp.get("items") or []
        by_url = {it.get("shareurl"): it for it in items}
        for c in chunk:
            it = by_url.get(c["url"]) or {}
            if not it.get("ok"):
                dead_cache.mark_if_permanent_dead(c["url"], it.get("error") or it.get("message") or "")
                sid2tids.pop(c["sid"], None)  # failed fresh preview cannot authorize a write
                continue
            mp = it.get("media_profile") or {}
            signature, maximum, v = source_summary(it)
            old = st.get(c["sid"]) or {}
            old_max = int(old.get("source_episode_max") or ep_of(old.get("latest") or "") or 0)
            changed_now = bool(old and (
                (old.get("source_signature") and signature != old["source_signature"])
                or (not old.get("source_signature") and maximum > old_max)
                or (v is not None and old.get("videos") is not None and v > old["videos"])))
            # A count decrease with no new real episode is source deletion, not a new episode.
            current_episodes = {int(e) for e in mp.get("episodes", []) if str(e).isdigit()}
            newly_seen = current_episodes - set(old.get("source_episodes") or [])
            if old.get("videos") is not None and v is not None and v < old["videos"] and maximum <= old_max and not newly_seen:
                changed_now = False
            cur = dict(old, title=c["name"], videos=v, latest=f"E{maximum}" if maximum else None,
                       source_signature=signature, source_episode_max=maximum,
                       source_episodes=sorted({int(e) for e in mp.get("episodes", []) if str(e).isdigit()}),
                       source_alive_at=now_epoch, eps=mp.get("episode_count"), checked_at=now_iso,
                       last_changed_at=int(now_epoch) if changed_now else old.get("last_changed_at", 0))
            if changed_now:
                changes.append(c["sid"])
                log(f"源稳定签名变化: 「{c['name']}」 max_episode={maximum} videos={v}")
            # Upgrade migration: an old baseline may already have swallowed a failed run.
            for tid in sid2tids.get(c["sid"], []):
                migration_gap = False
                if old and not old.get("source_signature") and maximum:
                    rows, progress = execution_snapshot(tid)
                    migration_gap = rows is not None and progress < maximum
                if changed_now or migration_gap:
                    queue_generation(cur, old, tid, signature, maximum,
                                     [int(e) for e in mp.get("episodes", []) if str(e).isdigit()])
            st[c["sid"]] = cur
        time.sleep(random.uniform(0.25, 0.55))

    live_sids = {extract_share_id(t.get("shareurl") or "") for t in tasks if t.get("enabled")} - {None, ""}
    if live_sids:
        pruned = [k for k in list(st) if k not in live_sids]
        for k in pruned:
            del st[k]
    if not dry:
        dead_cache.save()
        atomic_write_json(STATE, st)
    log(f"探测完成: {len(links)} 个分享, 变化 {len(changes)} 条")

    if do_trigger:
        process_pending(st, sid2tids, cb)
    for cur in st.values():
        cur["pending_summary"] = pending_summary(cur)
    if not dry:
        atomic_write_json(STATE, st)
    phases = {}
    for cur in st.values():
        for pending in (cur.get("pending") or {}).values():
            phase = pending.get("phase", "unknown")
            phases[phase] = phases.get(phase, 0) + 1
    if phases:
        log(f"watchdog 待闭环任务: {json.dumps(phases, sort_keys=True)}；unknown/exhausted 需对账或人工核对，不自动重发")

    if dry or no_spawn:
        return 0

    gap_interval = 25 * 60 if tier == "golden" else 45 * 60
    if gate_due("/tmp/ft_gapscan.gate", gap_interval):
        subprocess.Popen(
            [
                "bash", "-c",
                f"flock -n {shlex.quote(shared_lock_path('gapscan.lock'))} python3 -u {PROJ}/scripts/ft_gapscan.py --round 4 "
                f">> {PROJ}/gapscan.log 2>&1",
            ],
            start_new_session=True,
        )

    subprocess.Popen(
        [
            "bash", "-c",
            f"flock -n {shlex.quote(shared_lock_path('ft_multisrc.lock'))} python3 -u {PROJ}/scripts/ft_multisrc.py --apply --limit 25 "
            f">/dev/null 2>> {PROJ}/_fill/multisrc_err.log",
        ],
        start_new_session=True,
    )

    if gate_due("/tmp/ft_watchdog_gov.gate", 45 * 60):
        subprocess.Popen(
            [
                "bash", "-c",
                f"flock -n {shlex.quote(shared_lock_path('ft_watchdog_gov.lock'))} bash -c '"
                f"python3 {PROJ}/scripts/ft_yeargate_post.py --minutes 60 >> {PROJ}/_fill/watchdog_gov.log 2>&1; "
                f"python3 {PROJ}/scripts/ft_varietygate.py --audit --minutes 60 >> {PROJ}/_fill/watchdog_gov.log 2>&1; "
                f"python3 {PROJ}/scripts/ft_unban.py --limit 30 >> {PROJ}/_fill/watchdog_gov.log 2>&1"
                "'",
            ],
            start_new_session=True,
        )

    return 0


def main():
    os.makedirs(os.path.dirname(os.path.abspath(STATE)), exist_ok=True)
    with open(STATE + ".lock", "a+") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            log("watchdog 状态锁繁忙，跳过本轮（不强杀持锁者）")
            return 75
        return _main()


if __name__ == "__main__":
    sys.exit(main())
