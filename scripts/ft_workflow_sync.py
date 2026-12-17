#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ft_workflow_sync v2 (2026-11-18) — 让「追剧自动联动」工作流的 hook_task_uids 自动跟随启用任务。

改进：接入 ft_common.CasxClient，复用共享 .session_token（消灭原版每 20 分钟裸 login() 造成的 6.4 万条 refresh_tokens 泄漏）。
"""
import json
import os
import sqlite3
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from lib.ft_common import CasxClient, DB_PATH, PROJ
from lib.ft_safety import load_policy, morning_pipeline_busy

OUT = PROJ + "/_fill/workflow_backups"
DRY = "--dry" in sys.argv
WRITABLE = (
    "name", "enabled", "trigger_type", "crontab", "timezone",
    "hook_require_new_files", "hook_task_uids", "skip_on_no_new_files",
    "on_failure", "notify_enabled", "steps",
)


def log(msg):
    print("[%s] %s" % (time.strftime("%F %T"), msg), flush=True)


# 兼容 ft_healthcheck.py 动态 import 调用（底层仍走 CasxClient 共享缓存，不刷 refresh_tokens）
def login():
    c = CasxClient()
    return c._token or c.login()


def api(method, path, tok=None, data=None):
    st, resp = CasxClient().request(method, path, data=data, timeout=45)
    if not (200 <= st < 300):
        raise RuntimeError(f"CASX {method} {path} -> {st}")
    return resp


from lib.ft_safety import serialized_main

@serialized_main
def main():
    if not DRY and "--force" not in sys.argv and morning_pipeline_busy():
        log("晨间编排运行中，本轮跳过")
        return 0
    client = CasxClient()
    st, wfs = client.request("GET", "/workflows", timeout=45)
    if st != 200 or not isinstance(wfs, dict):
        raise RuntimeError(f"GET /workflows -> {st}: {str(wfs)[:120]}")
    items = wfs.get("items") or (wfs.get("data") or {}).get("items") or []
    if not items:
        log("没有工作流，跳过")
        return 0

    c = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=20)
    enabled = [str(r[0]) for r in c.execute("SELECT task_uid FROM tasks WHERE enabled=1 AND task_uid IS NOT NULL")]
    known = {str(r[0]) for r in c.execute("SELECT task_uid FROM tasks WHERE task_uid IS NOT NULL")}
    c.close()
    enabled_set = set(enabled)

    changed = 0
    for w in items:
        if (w.get("trigger_type") or "") != "drama_hook":
            continue
        hook = w.get("hook_task_uids") or []
        if isinstance(hook, str):
            try:
                hook = json.loads(hook)
            except Exception:
                hook = [x for x in hook.split(",") if x]
        cur = [str(x) for x in hook]
        missing = [u for u in enabled if u not in set(cur)]
        stale = [u for u in cur if u not in enabled_set]
        ghost = [u for u in cur if u not in known]
        policy_change = w.get("on_failure") != "stop"
        if not missing and not stale and not ghost and not policy_change:
            continue
        log("工作流#%s「%s」差异: 名单 %d / 启用 %d | 缺 %d 停用 %d 不存在 %d"
            % (w.get("id"), w.get("name"), len(cur), len(enabled), len(missing), len(stale), len(ghost)))
        if DRY:
            log("  --dry：不写入")
            continue
        if load_policy(PROJ).get("backup_enabled") is True:
            os.makedirs(OUT, mode=0o750, exist_ok=True)
            bf = os.path.join(OUT, "workflow%s-backup-%s.json" % (w.get("id"), time.strftime("%Y%m%d-%H%M%S")))
            with open(bf, "w", encoding="utf-8") as f:
                json.dump(w, f, ensure_ascii=False, indent=1)
        payload = {k: w.get(k) for k in WRITABLE if k in w}
        payload["hook_task_uids"] = enabled
        payload["on_failure"] = "stop"
        st_put, resp_put = client.request("PUT", "/workflows/%s" % w.get("id"), data=payload, timeout=45)
        if not (200 <= st_put < 300):
            log("  PUT 失败: %s %s" % (st_put, str(resp_put)[:120]))
            return 1
        log("  已写入 %d 条；刷新失败即停止生成STRM" % len(enabled))
        changed += 1

    if changed or DRY:
        _, wfs2 = client.request("GET", "/workflows", timeout=45)
        for w in ((wfs2 or {}).get("items") or []):
            if (w.get("trigger_type") or "") != "drama_hook":
                continue
            hook = {str(x) for x in (w.get("hook_task_uids") or [])}
            miss = len([u for u in enabled if u not in hook])
            log("  校验 工作流#%s: 名单 %d / 启用 %d / 缺 %d" % (w.get("id"), len(hook), len(enabled), miss))
            if miss or w.get("on_failure") != "stop":
                return 1
    if not changed:
        log("无差异，无需改动（%d 个启用任务）" % len(enabled))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as e:
        log("异常: %s: %s" % (type(e).__name__, str(e)[:200]))
        sys.exit(1)
