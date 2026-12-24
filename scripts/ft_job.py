#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ft_job.py — cron 作业统一入口与运行台账（2026-11-30 进程组超时 + stderr 尾摘加固版）

替代 `/usr/bin/flock -n LOCK cmd`：语义相同（非阻塞抢锁，抢不到就跳过），但会记账：
  _fill/jobs.db  runs(name, started_at, ended_at, rc, status, seconds, err_tail)
  status ∈ ok / finding / busy / failed / skipped_lock / timeout
2026-11-26 加固：子进程使用 `start_new_session=True`，超时时向整个进程组发 SIGTERM -> SIGKILL 并 wait，
杜绝 shell/DAG 包装脚本超时后遗留孤儿子进程继续持锁。
2026-11-30 加固：流式 tee 子进程 stderr（保留 cron 既有重定向日志），并在 failed/timeout 时落库 err_tail。
"""
import argparse
import collections
import fcntl
import json
import os
import random
import signal
import sqlite3
import subprocess
import sys
import threading
import time

from lib.ft_process import terminate_process_groups

PROJ = os.environ.get("FT_BASE_DIR") or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB = os.environ.get("FT_JOBS_DB") or os.path.join(PROJ, "_fill", "jobs.db")
KEEP_DAYS = 30
BUSY_RC = 75  # lib.ft_safety.serialized_main 抢不到 writer.lock 时的返回码


def db():
    con = sqlite3.connect(DB, timeout=30)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("""CREATE TABLE IF NOT EXISTS runs(
        id INTEGER PRIMARY KEY, name TEXT, started_at REAL, ended_at REAL,
        rc INTEGER, status TEXT, seconds REAL, err_tail TEXT)""")
    cols = {r[1] for r in con.execute("PRAGMA table_info(runs)")}
    if "err_tail" not in cols:
        try:
            con.execute("ALTER TABLE runs ADD COLUMN err_tail TEXT")
        except sqlite3.OperationalError:
            pass
    con.execute("""CREATE TABLE IF NOT EXISTS jobs(
        name TEXT PRIMARY KEY, every_min INTEGER, cmd TEXT, updated_at REAL)""")
    con.execute("CREATE INDEX IF NOT EXISTS ix_runs_name_start ON runs(name, started_at)")
    return con


def prune_old_runs(keep_days=KEEP_DAYS, db_path=None):
    target = db_path or DB
    if not os.path.exists(target):
        return 0
    con = sqlite3.connect(target, timeout=30)
    try:
        con.execute("PRAGMA journal_mode=WAL")
        cutoff = time.time() - float(keep_days) * 86400.0
        with con:
            cur = con.execute("DELETE FROM runs WHERE started_at < ?", (cutoff,))
            deleted = cur.rowcount if cur.rowcount is not None else 0
        con.execute("PRAGMA optimize")
        return max(0, int(deleted))
    finally:
        con.close()


def record(name, every, cmd, t0, rc, status, err_tail=None):
    try:
        con = db()
        now_ts = time.time()
        dur = round(max(0.0, now_ts - t0), 2)
        tail_val = (str(err_tail).strip()[-400:] or None) if err_tail else None
        with con:
            coalesced = False
            if int(every or 0) <= 5 and status == "ok" and not tail_val:
                # 高频(<=5m)连续 ok 合并窗口：在 6 分钟内就地刷新最新 ok 行 ended_at，减少 ~85% 行膨胀且保持 #43 新鲜度
                last_row = con.execute(
                    "SELECT id, started_at, status FROM runs WHERE name=? ORDER BY id DESC LIMIT 1",
                    (name,),
                ).fetchone()
                if last_row and last_row[2] == "ok" and (now_ts - float(last_row[1] or 0)) < 360.0:
                    con.execute(
                        "UPDATE runs SET ended_at=?, seconds=MAX(seconds, ?) WHERE id=?",
                        (now_ts, dur, last_row[0]),
                    )
                    coalesced = True
            if not coalesced:
                con.execute(
                    "INSERT INTO runs(name, started_at, ended_at, rc, status, seconds, err_tail) VALUES(?,?,?,?,?,?,?)",
                    (name, t0, now_ts, rc, status, dur, tail_val),
                )
            con.execute(
                "INSERT INTO jobs(name, every_min, cmd, updated_at) VALUES(?,?,?,?) "
                "ON CONFLICT(name) DO UPDATE SET every_min=excluded.every_min, cmd=excluded.cmd, "
                "updated_at=excluded.updated_at",
                (name, every, cmd, now_ts),
            )
            if random.randrange(50) == 0:
                con.execute("DELETE FROM runs WHERE started_at < ?", (now_ts - KEEP_DAYS * 86400,))
        con.close()
    except Exception as e:  # 记账失败不影响作业本身
        print("[ft_job] ledger error: %s" % e, file=sys.stderr)


def _kill_process_group(proc, grace=8):
    terminate_process_groups([proc], grace=grace)


def _tee_stderr(pipe, ring):
    try:
        for raw in iter(pipe.readline, b""):
            try:
                sys.stderr.buffer.write(raw)
                sys.stderr.buffer.flush()
            except Exception:
                pass
            txt = raw.decode("utf-8", "replace").rstrip("\r\n")
            if txt:
                ring.append(txt)
    except Exception:
        pass
    finally:
        try:
            pipe.close()
        except Exception:
            pass


def _scheduler_guard_host() -> tuple[bool, str, str]:
    """Return (allowed, reason, configured_owner) for host cron execution."""
    try:
        import ft_scheduler_guard
    except ImportError:
        scripts_dir = os.path.dirname(os.path.abspath(__file__))
        if scripts_dir not in sys.path:
            sys.path.insert(0, scripts_dir)
        import ft_scheduler_guard
    allowed, reason = ft_scheduler_guard.is_owner_allowed("host")
    return allowed, reason, ft_scheduler_guard.configured_owner()


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--name", required=True)
    ap.add_argument("--every", type=int, required=True, help="预期周期（分钟）")
    ap.add_argument("--lock")
    ap.add_argument("--ok-rc", default="0")
    ap.add_argument("--finding-rc", default="")
    ap.add_argument("--timeout", type=int, default=0)
    ap.add_argument("cmd", nargs=argparse.REMAINDER)
    a = ap.parse_args(argv)
    cmd = a.cmd[1:] if a.cmd and a.cmd[0] == "--" else a.cmd
    if not cmd:
        ap.error("missing command after --")
    ok_rc = {int(x) for x in a.ok_rc.split(",") if x.strip()}
    finding_rc = {int(x) for x in a.finding_rc.split(",") if x.strip()}
    cmd_s = " ".join(cmd)[:300]
    t0 = time.time()

    allowed, reason, owner = _scheduler_guard_host()
    if not allowed:
        payload = {
            "event": "scheduler_yielded",
            "job": a.name,
            "caller": "host",
            "configured_owner": owner,
            "reason": reason,
            "ts": round(time.time(), 3),
        }
        print(json.dumps(payload, ensure_ascii=False), flush=True)
        record(a.name, a.every, cmd_s, t0, 0, "scheduler_yielded")
        return 0

    lock_f = None
    if a.lock:
        lock_f = open(a.lock, "a+")
        try:
            fcntl.flock(lock_f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            record(a.name, a.every, cmd_s, t0, None, "skipped_lock")
            return 0
    env = dict(os.environ, FT_JOB_NAME=a.name)
    err_ring = collections.deque(maxlen=12)
    err_tail = None
    try:
        p = subprocess.Popen(
            cmd,
            cwd=PROJ,
            env=env,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
        t_err = threading.Thread(target=_tee_stderr, args=(p.stderr, err_ring), daemon=True)
        t_err.start()
        try:
            rc = p.wait(timeout=a.timeout or None)
            status = ("ok" if rc in ok_rc else "finding" if rc in finding_rc
                      else "busy" if rc == BUSY_RC else "failed")
        except subprocess.TimeoutExpired:
            _kill_process_group(p)
            rc, status = -9, "timeout"
        t_err.join(timeout=2.0)
        if status in ("failed", "timeout", "busy") and err_ring:
            err_tail = " | ".join(err_ring)[-400:]
    except OSError as e:
        err_tail = f"spawn error: {e}"
        print("[ft_job] %s" % err_tail, file=sys.stderr)
        rc, status = 127, "failed"
    record(a.name, a.every, cmd_s, t0, rc, status, err_tail=err_tail)
    return rc if status in ("failed", "timeout") else 0


if __name__ == "__main__":
    sys.exit(main())
