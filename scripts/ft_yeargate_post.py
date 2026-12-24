#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""年份闸门·后置巡检（2026-10-16 上线）

目的：兜住**所有绕过前置闸门**的建任务路径——前置闸门只覆盖
casx_autopilot / ft_tglistener / ft_ldlistener 三个入口，早期一次性批量
拆目录建任务脚本不受它们管辖，曾一次性漏进 199 个 2020 前老片子任务。

做法：扫「近 N 分钟新建」的任务，逐条判年（任务名 → savepath 末段 →
TMDB 兜底），命中 <2020 且不受连载保护者直接停用（PATCH，可逆）。

挂载点：ft_watchdog.py main() 末尾（每 15 分钟一次）。
用法：python3 ft_yeargate_post.py [--minutes 45] [--dry]
"""
import datetime
import fcntl
import json
import os
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import ft_yeargate as yg  # noqa: E402

PROJ = os.environ.get("FT_BASE_DIR") or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LOG = os.path.join(PROJ, "_fill/yeargate_post.log")
LOCK = None  # resolved under shared _fill/locks/ by acquire_shared_lock in main
WL_FILE = os.path.join(PROJ, "_fill/yeargate_whitelist.txt")
# 衍生单片不享受连载保护（连载 IP 的剧场版/电影版多为老片，如柯南剧场版 2002-2018）
EXCEPT_KEYS = ("剧场版", "剧场", "电影版", "電影版", "大电影")


def log(m):
    line = "[%s] %s" % (datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), m)
    try:
        with open(LOG, "a") as f:
            f.write(line + "\n")
    except Exception:
        pass
    print(line, flush=True)


def load_whitelist():
    wl = []
    try:
        for ln in open(WL_FILE, encoding="utf-8"):
            ln = ln.strip()
            if ln and not ln.startswith("#"):
                wl.append(ln)
    except Exception:
        pass
    return wl


from lib.ft_safety import SharedLockBusy, acquire_shared_lock, serialized_main, shared_lock_path

@serialized_main
def main(minutes=45, dry=False):
    lock_cm = acquire_shared_lock("yeargate_post.lock", timeout=0)
    try:
        lock_cm.__enter__()
    except (SharedLockBusy, OSError):
        return 0
    try:
        return _run_locked(minutes, dry)
    finally:
        lock_cm.__exit__(None, None, None)


def _run_locked(minutes, dry):
    st, tasks = yg.api("GET", "/tasks")
    if st != 200 or not isinstance(tasks, list):
        log("取任务失败 %s" % st)
        return 1

    cutoff = (datetime.datetime.now() - datetime.timedelta(minutes=minutes)).isoformat()
    new = [t for t in tasks if (t.get("created_at") or "") >= cutoff]
    if not new:
        return 0
    log("近 %d 分钟新建任务 %d 个" % (minutes, len(new)))

    wl = load_whitelist()
    key = None
    serial_names = yg.serial_names_in_project()
    activity = yg.recent_activity()
    seen = yg.load_json(yg.SEEN, {})
    stopped = protected = 0

    for t in new:
        if not t.get("enabled"):
            continue
        name = t.get("taskname") or ""
        sp = t.get("savepath") or ""
        tid = t.get("id")

        tmdb_status = (seen.get(str(tid)) or {}).get("status")
        old, y = yg.is_old(name)
        src = "taskname"
        if y is None and sp:
            old, y = yg.is_old(sp.rstrip("/").rsplit("/", 1)[-1])
            src = "savepath"
        if y is None:
            if key is None:
                key = yg._tmdb_key() or ""
            y2, tmdb_status = yg.tmdb_lookup(name, key, "/电影/" in sp, t.get("tmdb_id"))
            if y2:
                y, old, src = y2, y2 < yg.MIN_YEAR, "tmdb"
        if not old:
            continue

        # Even a year in the title must not discard current TMDB serial status.
        if not tmdb_status and not yg.protected_reason(name, sp, tid, serial_names, activity, None):
            if key is None:
                key = yg._tmdb_key() or ""
            _, tmdb_status = yg.tmdb_lookup(name, key, "/电影/" in sp, t.get("tmdb_id"))
        reason = yg.protected_reason(name, sp, tid, serial_names, activity, tmdb_status)
        if reason:
            log("保护(%s) #%s %s" % (reason, tid, name[:44]))
            protected += 1
            continue

        # 连载白名单（衍生单片除外）
        if wl and any(w in name or w in sp for w in wl):
            if any(k in name or k in sp for k in EXCEPT_KEYS):
                pass  # 剧场版/电影版：不保护，继续走停用
            else:
                log("保护(白名单) #%s %s" % (tid, name[:44]))
                protected += 1
                continue

        if dry:
            log("DRY 将停用 #%s %s (y=%s via %s)" % (tid, name[:50], y, src))
            continue
        s, _ = yg.api("PATCH", "/tasks/%d/status" % tid, {"enabled": False})
        if s in (200, 201):
            stopped += 1
            log("停用 #%s %s (y=%s via %s)" % (tid, name[:50], y, src))
        else:
            log("停用失败 #%s -> %s" % (tid, s))
        time.sleep(0.08)

    if stopped > 0 and not dry:
        try:
            subprocess.run(
                [sys.executable, os.path.join(PROJ, "scripts", "ft_workflow_sync.py"), "--force"],
                cwd=PROJ, timeout=60, capture_output=True,
            )
        except Exception as _e:
            log("联动 workflow_sync 异常: %s" % type(_e).__name__)
    log("后置巡检完成：新建 %d，停用 %d，保护 %d" % (len(new), stopped, protected))
    return 0


if __name__ == "__main__":
    m = 45
    if "--minutes" in sys.argv:
        m = int(sys.argv[sys.argv.index("--minutes") + 1])
    sys.exit(main(m, "--dry" in sys.argv))
