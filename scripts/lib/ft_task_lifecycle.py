#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""追更任务生命周期标记与 exhausted 计数清理（纯文件 JSON，原子写）。"""
from __future__ import annotations

import fcntl
import json
import os
import tempfile
import time

PROJ = os.environ.get("FT_BASE_DIR") or os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
LIFECYCLE_PATH = os.path.join(PROJ, "_fill", "task_lifecycle.json")
WATCH_STATE = os.path.join(PROJ, "watch_state.json")
PAUSED_OBSERVE = os.path.join(PROJ, "_fill", "watchdog_paused_observe.json")
MANUAL_DEFAULT = {1422: "美国恐怖故事 第十三季 (2026)", 1437: "一斩苍穹 (2026)"}


def _atomic_json(path, data, mode=0o640):
    d = os.path.dirname(os.path.abspath(path))
    os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=os.path.basename(path) + ".tmp.", dir=d)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            os.fchmod(f.fileno(), mode)
            json.dump(data, f, ensure_ascii=False, indent=1)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass


def load_lifecycle(path=LIFECYCLE_PATH):
    try:
        d = json.load(open(path, encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def manual_abandoned_ids(path=LIFECYCLE_PATH):
    d = load_lifecycle(path)
    sec = d.get("manual_abandoned")
    out = set()
    if isinstance(sec, dict):
        for k, v in sec.items():
            try:
                out.add(int(k if not isinstance(v, dict) else v.get("task_id") or v.get("id") or k))
            except (TypeError, ValueError):
                pass
    elif isinstance(sec, list):
        for v in sec:
            try:
                out.add(int(v if not isinstance(v, dict) else v.get("task_id") or v.get("id")))
            except (TypeError, ValueError):
                pass
    if not os.path.exists(path):
        out |= set(MANUAL_DEFAULT)
    return out


def mark_task_state(task_id, state, **extra):
    d = load_lifecycle()
    tasks = d.setdefault("tasks", {})
    rec = dict(tasks.get(str(task_id)) or {})
    rec.update({"state": state, "stop_reason": extra.pop("stop_reason", state),
                "updated_at": time.strftime("%F %T"), "updated_ts": time.time()})
    rec.update(extra)
    tasks[str(task_id)] = rec
    d["schema"] = 1
    d["updated_at"] = time.strftime("%F %T")
    _atomic_json(LIFECYCLE_PATH, d, mode=0o640)
    return rec


def _recompute_pending_summary(cur):
    counts = {}
    tasks = {}
    for key, pending in (cur.get("pending") or {}).items():
        if not isinstance(pending, dict):
            continue
        phase = str(pending.get("phase") or "unknown")
        counts[phase] = counts.get(phase, 0) + 1
        queued = len(pending.get("successors") or [])
        if queued:
            counts["queued"] = counts.get("queued", 0) + queued
        tasks[key] = {field: pending.get(field) for field in (
            "phase", "attempts", "reason", "next_retry_at", "submitted_at",
            "after_execution_id", "source_signature", "required_episodes")}
        tasks[key]["successor_count"] = queued
    return {"schema_version": 1, "counts": counts, "tasks": tasks}


def clear_watch_pending(task_id, watch_path=WATCH_STATE, paused_path=PAUSED_OBSERVE):
    """清除某个任务的 watchdog exhausted 计数并从自动观察暂停表移除。

    仅操作 watch_state.json 的 pending 记录和 paused_observe；不修改云盘或任务配置。
    """
    tid = str(int(task_id))
    changed = False
    removed = None
    lock_path = watch_path + ".lock"
    try:
        with open(lock_path, "a+", encoding="utf-8") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            try:
                try:
                    state = json.load(open(watch_path, encoding="utf-8"))
                except Exception:
                    state = {}
                if isinstance(state, dict):
                    for sid, cur in state.items():
                        if not isinstance(cur, dict):
                            continue
                        pm = cur.get("pending")
                        if isinstance(pm, dict) and tid in pm:
                            removed = pm.pop(tid)
                            cur["pending"] = pm
                            cur["pending_summary"] = _recompute_pending_summary(cur)
                            changed = True
                    if changed:
                        _atomic_json(watch_path, state, mode=0o640)
            finally:
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
    except Exception:
        changed = False
    try:
        po = json.load(open(paused_path, encoding="utf-8"))
        if isinstance(po, dict) and isinstance(po.get("tasks"), dict) and tid in po["tasks"]:
            po["tasks"].pop(tid, None)
            po["updated_at"] = time.strftime("%F %T")
            _atomic_json(paused_path, po, mode=0o640)
    except Exception:
        pass
    return {"cleared": bool(changed), "removed": removed}
