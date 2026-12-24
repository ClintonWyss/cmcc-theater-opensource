#!/usr/bin/env python3
"""Morning maintenance with explicit dependencies and durable stage results."""
import argparse
import concurrent.futures
import datetime
import tempfile
import threading
import fcntl
import json
import os
import signal
import subprocess
import sys
import time
import uuid

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from lib.ft_common import PROJ, atomic_write_json
from lib.ft_safety import SharedLockBusy, acquire_shared_lock, load_policy
from lib.ft_process import group_exists, terminate_process_groups

LOG = os.path.join(PROJ, "_fill", "morning_pipeline.log")
STATE = os.path.join(PROJ, "_fill", "morning_pipeline_state.json")
UTF8_ENV = dict(os.environ, PYTHONUTF8="1", LANG="C.UTF-8", LC_ALL="C.UTF-8", FT_PIPELINE_ACTIVE="1")
RUN = None
_STATE_LOCK = threading.Lock()
_ACTIVE_PROCS = {}  # pid -> (stage_name, Popen)
_SHUTDOWN_EVENT = threading.Event()
_TERMINATION_SIGNAL = None
_CLEANUP_LOCK = threading.Lock()


def log(msg):
    line = f"[{datetime.datetime.now().strftime('%F %T')}] {msg}"
    with _STATE_LOCK:
        print(line, flush=True)
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")


def save_run():
    with _STATE_LOCK:
        if RUN is not None:
            RUN["updated_at"] = time.time()
            atomic_write_json(STATE, RUN)


def _kill_stage_pg(proc, grace=2.5):
    terminate_process_groups([proc], grace=grace)


def terminate_active_stages(reason="terminated", grace=2.5):
    """外层超时或收到 SIGTERM/SIGINT 时，统一向所有活跃阶段进程组发 SIGTERM->SIGKILL 并完整回收。"""
    _SHUTDOWN_EVENT.set()
    with _CLEANUP_LOCK:
        with _STATE_LOCK:
            procs = list(_ACTIVE_PROCS.values())
        terminate_process_groups([proc for _nm, proc in procs], grace=grace)
        with _STATE_LOCK:
            for _nm, proc in procs:
                _ACTIVE_PROCS.pop(proc.pid, None)
            if RUN is not None:
                now_t = time.time()
                for _k, _v in (RUN.get("steps") or {}).items():
                    if isinstance(_v, dict) and _v.get("status") == "running":
                        _v.update(status="failed", rc=143, reason=reason, finished_at=now_t)
                bad = [k for k, v in (RUN.get("steps") or {}).items() if v.get("status") in ("failed", "blocked")]
                RUN.update(status="failed", reason=reason, finished_at=now_t, issue_steps=bad)
        save_run()


def _register_stage_proc(name, proc):
    with _STATE_LOCK:
        _ACTIVE_PROCS[proc.pid] = (name, proc)
    if _shutdown_requested():
        _kill_stage_pg(proc, grace=1.0)


def _unregister_stage_proc(proc):
    if proc is None:
        return
    with _STATE_LOCK:
        _ACTIVE_PROCS.pop(proc.pid, None)


def _install_signal_handlers():
    global _TERMINATION_SIGNAL
    _TERMINATION_SIGNAL = None
    def _on_signal(signum, _frame):
        # A Python signal handler can interrupt save_run/log while its lock is
        # held. Only assign a scalar here; normal control flow owns cleanup.
        global _TERMINATION_SIGNAL
        _TERMINATION_SIGNAL = signum
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            signal.signal(sig, _on_signal)
        except (ValueError, OSError):
            pass


def _shutdown_requested():
    return _TERMINATION_SIGNAL is not None or _SHUTDOWN_EVENT.is_set()


def _wait_stage(proc, timeout):
    deadline = time.monotonic() + timeout
    while True:
        if _TERMINATION_SIGNAL is not None:
            terminate_active_stages(reason=f"signal:{_TERMINATION_SIGNAL}", grace=2.5)
            raise SystemExit(128 + _TERMINATION_SIGNAL)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise subprocess.TimeoutExpired(proc.args, timeout)
        try:
            rc = proc.wait(timeout=min(0.2, remaining))
            if _TERMINATION_SIGNAL is not None:
                continue
            return rc
        except subprocess.TimeoutExpired:
            pass


def run_step(name, cmd, timeout=1800, log_out=None, needs=(), accepted=(0,), finding=False, buffered_log=False):
    if _shutdown_requested():
        if _TERMINATION_SIGNAL is not None:
            terminate_active_stages(reason=f"signal:{_TERMINATION_SIGNAL}", grace=2.5)
            raise SystemExit(128 + _TERMINATION_SIGNAL)
        with _STATE_LOCK:
            entry = {"started_at": time.time(), "finished_at": time.time(), "status": "blocked", "rc": None, "reason": "pipeline_terminated", "dependencies": list(needs)}
            if RUN is not None:
                RUN["steps"][name] = entry
        save_run()
        return None
    with _STATE_LOCK:
        dependencies = [d for d in needs if RUN is not None and RUN["steps"].get(d, {}).get("rc") != 0]
        entry = {"started_at": time.time(), "status": "running", "dependencies": list(needs)}
        if RUN is not None:
            RUN["steps"][name] = entry
    if dependencies:
        with _STATE_LOCK:
            entry.update(status="blocked", rc=None, reason="前置失败: " + ",".join(dependencies), finished_at=time.time())
        log(f"⊘ Stage [{name}] {entry['reason']}")
        save_run()
        return None
    log(f"▶ Stage [{name}] start")
    save_run()
    t0 = time.monotonic()
    p = None
    destination = log_out or os.path.join(PROJ, "_fill", "pipeline_steps.log")
    tmp_path = None
    try:
        if buffered_log:
            fd, tmp_path = tempfile.mkstemp(prefix=f"ftmp_{name}_", suffix=".log")
            with os.fdopen(fd, "w", encoding="utf-8") as output:
                output.write(f"\n[{name}] {time.strftime('%F %T')}\n")
                output.flush()
                p = subprocess.Popen(cmd, cwd=PROJ, stdout=output, stderr=output,
                                     env=UTF8_ENV, start_new_session=True)
                _register_stage_proc(name, p)
                rc = _wait_stage(p, timeout)
        else:
            with open(destination, "a", encoding="utf-8") as output:
                output.write(f"\n[{name}] {time.strftime('%F %T')}\n")
                output.flush()
                p = subprocess.Popen(cmd, cwd=PROJ, stdout=output, stderr=output,
                                     env=UTF8_ENV, start_new_session=True)
                _register_stage_proc(name, p)
                rc = _wait_stage(p, timeout)
        with _STATE_LOCK:
            if _shutdown_requested() and rc != 0:
                entry.update(rc=rc, status="failed", reason="pipeline_terminated")
            else:
                entry.update(rc=rc, status="ok" if rc in accepted else "failed")
                if finding and rc != 0 and rc in accepted:
                    entry["status"] = "findings"
    except subprocess.TimeoutExpired:
        _kill_stage_pg(p, grace=3.0)
        with _STATE_LOCK:
            entry.update(rc=124, status="failed", reason="timeout")
    except SystemExit:
        _kill_stage_pg(p, grace=1.5)
        with _STATE_LOCK:
            entry.update(rc=143, status="failed", reason="pipeline_terminated")
        raise
    except Exception as e:
        _kill_stage_pg(p, grace=1.5)
        with _STATE_LOCK:
            entry.update(rc=1, status="failed", reason=type(e).__name__)
    finally:
        if p is not None and (p.poll() is None or group_exists(p.pid)):
            _kill_stage_pg(p, grace=1.5)
        _unregister_stage_proc(p)
        if tmp_path and os.path.exists(tmp_path):
            try:
                with open(tmp_path, "r", encoding="utf-8", errors="replace") as tf:
                    buf = tf.read()
                with _STATE_LOCK:
                    with open(destination, "a", encoding="utf-8") as dst_f:
                        dst_f.write(buf)
            except OSError:
                pass
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
    with _STATE_LOCK:
        entry.update(finished_at=time.time(), duration_seconds=round(time.monotonic()-t0, 2))
        st_lbl = entry["status"]
        rc_val = entry["rc"]
        dur_val = entry["duration_seconds"]
    log(f"{'✓' if st_lbl=='ok' else '⚠'} Stage [{name}] rc={rc_val} ({dur_val:.1f}s)")
    save_run()
    return rc_val


def run_steps_parallel(specs, max_workers=3):
    """并行执行互相独立的只读审计步骤，缓冲各自日志避免混行并线程安全写状态。"""
    results = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, int(max_workers))) as ex:
        fut_map = {}
        for sp in specs:
            kw = dict(sp.get("kwargs") or {})
            kw["buffered_log"] = True
            fut = ex.submit(run_step, sp["name"], sp["cmd"], **kw)
            fut_map[fut] = sp["name"]
        for fut in concurrent.futures.as_completed(fut_map):
            nm = fut_map[fut]
            try:
                results[nm] = fut.result()
            except Exception:
                results[nm] = 1
    return results



def _read_json_safe(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def _has_audit_dead_tasks(proj=PROJ):
    """检查 7a.stale_audit / 7b.audit_all 是否检出仍处于启用状态的死链任务，供 8a 前立即接管自愈。"""
    import contextlib, sqlite3
    candidates = {}
    try:
        with open(os.path.join(proj, "_fill", "stale_audit.json"), encoding="utf-8") as f:
            sa = json.load(f)
        for item in (sa.get("src_dead_enabled") or []):
            tid = item.get("id")
            if tid:
                candidates[int(tid)] = str(item.get("shareurl") or "")
    except Exception:
        pass
    try:
        with open(os.path.join(proj, "_fill", "audit_all.json"), encoding="utf-8") as f:
            aa = json.load(f)
        for item in (aa.get("items") or []):
            if "EXPIRED" in (item.get("flags") or []) and item.get("id"):
                candidates.setdefault(int(item["id"]), str(item.get("shareurl") or ""))
    except Exception:
        pass
    if not candidates:
        return False
    db_path = os.path.join(proj, "data", "app.db")
    try:
        with contextlib.closing(sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=15)) as con:
            for tid, url in candidates.items():
                row = con.execute("SELECT enabled, shareurl FROM tasks WHERE id=?", (tid,)).fetchone()
                if row and row[0] and (not url or str(row[1] or "") == url):
                    return True
    except Exception:
        return bool(candidates)
    return False


def _collect_quality_cleanup_dirs(since_ts):
    p = os.path.join(PROJ, "_fill", "quality_cleanup.json")
    data = _read_json_safe(p)
    if not isinstance(data, dict):
        return None  # unknown -> fallback to full
    gen_at = float(data.get("generated_at") or 0)
    if gen_at < since_ts - 5:
        return None
    deleted = data.get("deleted") or []
    dirs = []
    for item in deleted:
        path = item.get("path") if isinstance(item, dict) else str(item)
        if path:
            d = os.path.dirname(path)
            if d and d not in dirs:
                dirs.append(d)
    return dirs


def _collect_dup3_deleted_dirs(since_ts):
    p = os.path.join(PROJ, "_fill", "dup3_just_deleted.json")
    if not os.path.exists(p):
        return []
    try:
        if os.path.getmtime(p) < since_ts - 5:
            return []
    except OSError:
        return None
    data = _read_json_safe(p)
    if not isinstance(data, list):
        return None
    dirs = []
    for item in data:
        sp = item.get("savepath") if isinstance(item, dict) else ""
        if sp and sp not in dirs:
            dirs.append(sp)
    return dirs


def _content_audit_only_p2_restricted(policy, since_ts):
    data = _read_json_safe(os.path.join(PROJ, "_fill", "content_audit.json"))
    if not isinstance(data, dict) or data.get("complete") is not True:
        return False
    if float(data.get("generated_at") or 0) < since_ts - 5:
        return False
    if int(data.get("unknown_this_run") or 0) > 0:
        return False
    findings = data.get("findings") or {}
    ack = set((policy.get("content_restricted_ack") or {}).keys())
    files = {k for k in ack if not k.endswith("/")}
    prefixes = tuple(k for k in ack if k.endswith("/"))
    for k, v in findings.items():
        st = (v or {}).get("status")
        if st == "cloud_restricted":
            continue
        if k in files or (prefixes and k.startswith(prefixes)):
            continue
        return False
    return True


def _healthcheck_only_p2(since_ts, health_path="/tmp/ft_health.json"):
    data = _read_json_safe(health_path)
    if not isinstance(data, dict) or data.get("complete") is not True:
        return False
    if float(data.get("generated_at") or 0) < since_ts - 5:
        return False
    for r in (data.get("results") or []):
        if not isinstance(r, dict) or r.get("level") == "ok":
            continue
        if str(r.get("item") or "").strip() == "晨间编排状态":
            continue
        if r.get("tier") != "P2":
            return False
    return True


def _prewarm_stage7_preview_cache(db_path=None, batch_size=12, ttl=2700, casx_client=None, max_workers=4):
    """在 7a/7b 并行审计前并发预热启用任务的单条 share_preview (<url>|) 缓存，避免 7a/7b 并发重复打 139 API。"""
    t0 = time.time()
    target_db = db_path or os.path.join(PROJ, "data", "app.db")
    try:
        import contextlib, sqlite3
        from lib.ft_common import CasxClient
        from lib.ft_preview_cache import cached_preview
        with contextlib.closing(sqlite3.connect(f"file:{target_db}?mode=ro", uri=True, timeout=15)) as con:
            urls = [
                str(r[0]).strip()
                for r in con.execute(
                    "SELECT DISTINCT shareurl FROM tasks WHERE enabled=1 AND shareurl IS NOT NULL AND shareurl != '' "
                    "AND (shareurl_ban IS NULL OR shareurl_ban = '')"
                ).fetchall()
                if str(r[0] or "").strip()
            ]
        if not urls:
            return 0
        cli = casx_client or CasxClient()
        workers = max(1, min(6, int(max_workers or 4), len(urls)))

        def _warm_one(u):
            try:
                st_c, resp = cached_preview(cli, u, ttl=ttl, timeout=60)
                return 1 if (st_c == 200 and isinstance(resp, dict)) else 0
            except Exception:
                return 0

        if workers == 1:
            warmed = sum(_warm_one(u) for u in urls)
        else:
            with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
                warmed = sum(pool.map(_warm_one, urls))
        dur = round(time.time() - t0, 2)
        if isinstance(RUN, dict):
            RUN.setdefault("steps", {})["6c.preview_prewarm"] = {
                "started_at": t0,
                "finished_at": time.time(),
                "duration_seconds": dur,
                "status": "ok",
                "rc": 0,
                "dependencies": ["6b.snapshot139"],
                "reason": f"prewarmed {warmed}/{len(urls)} enabled shareurls",
            }
            save_run()
        log(f"✓ Stage [6c.preview_prewarm] ok ({dur:.1f}s) warmed={warmed}/{len(urls)}")
        return warmed
    except Exception as e:
        log(f"⚠ Stage [6c.preview_prewarm] skipped: {type(e).__name__}: {str(e)[:100]}")
        return 0


def _record_reused_step(name, needs, reason):
    now = time.time()
    entry = {
        "started_at": now,
        "finished_at": now,
        "duration_seconds": 0.0,
        "status": "ok",
        "rc": 0,
        "dependencies": list(needs),
        "reason": reason,
    }
    if RUN is not None:
        RUN["steps"][name] = entry
    log(f"✓ Stage [{name}] rc=0 (0.0s) [{reason}]")
    save_run()
    return 0


def main():
    global RUN
    _SHUTDOWN_EVENT.clear()
    lock_cm = acquire_shared_lock("ft_morning_pipeline.lock", timeout=0)
    try:
        lock_cm.__enter__()
    except (SharedLockBusy, OSError):
        log("morning_pipeline already running, skip")
        return 75
    try:
        _install_signal_handlers()
        try:
            rc = _run_pipeline_body()
            if _TERMINATION_SIGNAL is not None:
                terminate_active_stages(reason=f"signal:{_TERMINATION_SIGNAL}", grace=2.5)
                return 128 + _TERMINATION_SIGNAL
            return rc
        finally:
            if _ACTIVE_PROCS:
                terminate_active_stages(reason="pipeline_exit", grace=2.0)
    finally:
        try:
            lock_cm.__exit__(None, None, None)
        except OSError:
            pass


def _run_pipeline_body():
    global RUN
    RUN = {"run_id": uuid.uuid4().hex, "started_at": time.time(), "status": "running", "steps": {}}
    save_run()
    policy = load_policy(PROJ)
    py = "/usr/bin/python3"
    def step(name, script, *args, **kwargs):
        return run_step(name, [py, "scripts/" + script, *args], **kwargs)

    step("1a.maintain", "casx_maintain.py", timeout=2400)
    step("1b.media_cleaner", "ft_media_cleaner.py", "--apply", timeout=600, needs=("1a.maintain",))
    step("1c.empty_dirs", "ft_empty_dirs.py", "--apply", timeout=300, needs=("1a.maintain",))
    run_step("2.dup_clean", ["/bin/bash", "scripts/ft_dup_weekly.sh"], timeout=1800, needs=("1a.maintain",))
    step("2b.hash_dedup_gc", "ft_hash_dedup.py", "--apply", timeout=900, accepted=(0, 75), needs=("1a.maintain",))
    step("3a.completed_scan", "ft_completed_scan.py", "--apply", timeout=600, needs=("1a.maintain",))
    step("3a2.unban", "ft_unban.py", "--limit", "30", timeout=600, accepted=(0, 75), needs=("3a.completed_scan",))
    step("3a3.rebound_guard", "ft_rebound_guard.py", "--apply", timeout=600, needs=("3a.completed_scan",))
    step("3b.workflow_sync", "ft_workflow_sync.py", timeout=180, needs=("3a.completed_scan",))
    run_steps_parallel([
        {"name": "3c.tmdb_sync", "cmd": [py, "scripts/ft_tmdb_sync.py", "--limit", "120"],
         "kwargs": {"timeout": 600, "needs": ("1a.maintain",)}},
        {"name": "3d.airing_schedule", "cmd": [py, "scripts/ft_airing_schedule.py"],
         "kwargs": {"timeout": 300}},
    ], max_workers=2)
    step("4.placeholder_gc_sync", "ft_placeholder_bulk2.py", "--days", "30", timeout=1800, needs=("1a.maintain",))
    step("5a.snapshot139", "ft_snapshot139.py", timeout=1200)
    step("5b.size_fill", "ft_size_fill.py", timeout=300, needs=("5a.snapshot139",))
    # 画质择优依赖当日新鲜快照，置于 5a.snapshot139 之后、6b.snapshot139 之前
    t_before_5c = time.time()
    rc_5c = step("5c.quality_cleanup", "ft_quality_cleanup.py", "--apply", "--budget", "120", "--limit", "8",
                 timeout=1800, needs=("1a.maintain", "5a.snapshot139"))
    rc_6 = step("6.patrol", "ft_patrol.py", "--skip-healthcheck", "--pipeline-mode", timeout=2400, needs=("1a.maintain", "5a.snapshot139"))
    # 若 5c 无文件删改且 6 正常完成，直接复用 5a 完整快照；仅有局部删改时秒级 patch，异常时自动回退全量
    dirty_5c = _collect_quality_cleanup_dirs(t_before_5c) if (rc_5c == 0 and rc_6 == 0) else None
    if dirty_5c == []:
        _record_reused_step("6b.snapshot139", ("6.patrol",), "reused 5a.snapshot139 (0 files changed)")
    elif isinstance(dirty_5c, list) and dirty_5c:
        patch_f = os.path.join(PROJ, "_fill", "snapshot_patch_6b.json")
        atomic_write_json(patch_f, {"dirs": dirty_5c})
        step("6b.snapshot139", "ft_snapshot139.py", "--patch-dirs", patch_f, timeout=1200, needs=("6.patrol",))
    else:
        step("6b.snapshot139", "ft_snapshot139.py", timeout=1200, needs=("6.patrol",))
    # 6c 预热启用任务 share_preview_cache.db（批量 12 并发），避免 7a.stale_audit 与 7b.audit_all 并发竞态重复请求 139
    run_step("6c.preview_prewarm", [py, "scripts/ft_morning_pipeline.py", "--prewarm-only"],
             timeout=900, needs=("6b.snapshot139",))
    # 7a/7b/7c/7e 均为只读审计且共享 share_preview_cache.db，并发执行显著压缩晨间编排时长
    stage7_res = run_steps_parallel([
        {"name": "7a.stale_audit", "cmd": [py, "scripts/ft_stale_audit.py"],
         "kwargs": {"timeout": 1200, "accepted": (0, 2), "finding": True, "needs": ("6b.snapshot139",)}},
        {"name": "7b.audit_all", "cmd": [py, "scripts/ft_audit_all.py"],
         "kwargs": {"timeout": 1500, "needs": ("6b.snapshot139",)}},
        # stale_scan 默认预算 900s（慢关键词单个可达 15s × 130 个），超时必须大于该预算
        {"name": "7c.stale_scan", "cmd": [py, "scripts/stale_scan.py"],
         "kwargs": {"timeout": 1000, "accepted": (0, 2), "finding": True, "needs": ("6b.snapshot139",)}},
        {"name": "7e.dup3_audit", "cmd": [py, "scripts/ft_dup3_audit.py", "--quiet"],
         "kwargs": {"timeout": 900, "accepted": (0, 2), "needs": ("6b.snapshot139",)}},
    ], max_workers=3)
    if _has_audit_dead_tasks():
        step("7c2.post_audit_unban", "ft_unban.py", "--limit", "30", timeout=600, accepted=(0, 75))
    rc = stage7_res.get("7e.dup3_audit")
    latest_snap = "6b.snapshot139"
    if rc == 2:
        t_before_7e2 = time.time()
        rc_7e2 = step("7e2.dup3_exec", "ft_dup3_exec.py", "--apply", "--merge-superset", timeout=1200)
        dirty_7e2 = _collect_dup3_deleted_dirs(t_before_7e2) if rc_7e2 == 0 else None
        if dirty_7e2 == []:
            _record_reused_step("7e3.resnapshot", ("7e2.dup3_exec",), "reused 6b.snapshot139 (0 files deleted)")
        elif isinstance(dirty_7e2, list) and dirty_7e2:
            patch_f2 = os.path.join(PROJ, "_fill", "snapshot_patch_7e3.json")
            atomic_write_json(patch_f2, {"dirs": dirty_7e2})
            step("7e3.resnapshot", "ft_snapshot139.py", "--patch-dirs", patch_f2, timeout=1200, needs=("7e2.dup3_exec",))
        else:
            step("7e3.resnapshot", "ft_snapshot139.py", timeout=1200, needs=("7e2.dup3_exec",))
        step("7e4.dup3_reaudit", "ft_dup3_audit.py", "--quiet", timeout=900,
             accepted=(0, 2), finding=True, needs=("7e3.resnapshot",))
        latest_snap = "7e3.resnapshot"
    # shadow_audit / library_audit / content_audit 彼此只读独立，在 dup3 清理与复拍快照后并发执行
    t_before_7h = time.time()
    post_specs = [
        {"name": "7d.shadow_audit", "cmd": [py, "scripts/ft_shadow_audit.py"],
         "kwargs": {"timeout": 900, "accepted": (0, 2), "finding": True, "needs": (latest_snap,)}},
        {"name": "7f.library_audit", "cmd": [py, "scripts/ft_library_audit.py"],
         "kwargs": {"timeout": 900, "needs": (latest_snap,)}},
        {"name": "7h.content_audit", "cmd": [py, "scripts/ft_content_audit.py", "--limit", str(int(policy.get("content_audit_limit") or 180)), "--budget", str(int(policy.get("content_audit_budget_seconds") or 210))],
         "kwargs": {"timeout": max(240, int(policy.get("content_audit_budget_seconds") or 210) + 60), "accepted": (0, 2), "finding": True}},
    ]
    if policy.get("manifest_export_enabled") is True:
        post_specs.append(
            {"name": "7g.manifest_export", "cmd": [py, "scripts/ft_manifest_export.py"],
             "kwargs": {"timeout": 300, "needs": ("6b.snapshot139",)}}
        )
    post_res = run_steps_parallel(post_specs, max_workers=3)
    rc_7h = post_res.get("7h.content_audit")
    if rc_7h == 2 and RUN["steps"].get("7h.content_audit", {}).get("status") == "findings":
        if _content_audit_only_p2_restricted(policy, t_before_7h):
            RUN["steps"]["7h.content_audit"].update(status="ok", reason="P2 cloud_restricted only")
            save_run()
    RUN["status"] = "checking"
    save_run()
    t_before_8a = time.time()
    rc_8a = run_step("8a.healthcheck", [py, "-X", "utf8", "scripts/ft_healthcheck.py"], timeout=900,
                     log_out=os.path.join(PROJ, "_fill", "healthcheck_pipeline.log"), accepted=(0, 1), finding=True)
    if rc_8a == 1 and RUN["steps"].get("8a.healthcheck", {}).get("status") == "findings":
        if _healthcheck_only_p2(t_before_8a):
            RUN["steps"]["8a.healthcheck"].update(status="ok", reason="only P2 findings")
            save_run()
    bad = [k for k, v in RUN["steps"].items() if v["status"] in ("failed", "blocked")]
    findings = [k for k, v in RUN["steps"].items() if v["status"] == "findings"]
    RUN.update(status="degraded" if bad else "ok", finished_at=time.time(), issue_steps=bad, finding_steps=findings)
    save_run()
    step("8b.nas_alert", "ft_nas_alert.py", "--from-cache", timeout=1000)
    bad = [k for k, v in RUN["steps"].items() if v["status"] in ("failed", "blocked")]
    findings = [k for k, v in RUN["steps"].items() if v["status"] == "findings"]
    RUN.update(status="degraded" if bad else "ok", finished_at=time.time(), issue_steps=bad, finding_steps=findings)
    save_run()
    log("晨间流程 %s (%.1f分钟): %s%s" % (
        RUN["status"], (time.time() - RUN["started_at"]) / 60,
        ",".join(bad) or "all stages ok",
        f" [deferred={','.join(findings)}]" if findings else "",
    ))
    return 1 if bad else 0


def _parse_args(argv=None):
    ap = argparse.ArgumentParser(
        description="Family theater morning maintenance DAG pipeline (cron 05:10)."
    )
    ap.add_argument(
        "--prewarm-only",
        action="store_true",
        help="Only prewarm Stage 7 share preview cache without running the full pipeline.",
    )
    return ap.parse_args(argv)


if __name__ == "__main__":
    _args = _parse_args()
    if _args.prewarm_only:
        _prewarm_stage7_preview_cache()
    else:
        sys.exit(main())
