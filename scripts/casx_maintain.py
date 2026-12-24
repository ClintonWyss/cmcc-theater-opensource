#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""CASX 每日维护（maintain v2, 2026-11-18）：
1) 刷新 /家庭影院 目录缓存
2) 重新生成 STRM
3) 一致性 SQLite 备份（修复文件名排序导致 prepurge 卡槽问题，严格按 mtime 淘汰）+ DB 瘦身
4) 增量重编码 STRM + 重放前瞻占位
支持 `--backup-only [--force-backup]` 与 `--post-strm-only`（供轻量后处理快速收口）。
"""
import datetime
import fcntl
import glob
import os
import sqlite3
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from lib.ft_common import CasxClient, PROJ

LOG = os.path.join(PROJ, "maintain.log")
DB = os.path.join(PROJ, "data", "app.db")
DB_BACKUP_DIR = os.environ.get("CASX_DB_BACKUP_DIR", os.path.join(PROJ, "backups", "db"))
DB_BACKUP_KEEP = 4

CLIENT = CasxClient()
_LOCK = None


def log(msg):
    line = f"[{datetime.datetime.now().strftime('%F %T')}] {msg}"
    try:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def clean_backup_sidecars(snapshot):
    for suffix in ("-wal", "-shm"):
        try:
            sidecar = snapshot + suffix
            if os.path.exists(sidecar):
                os.unlink(sidecar)
        except OSError:
            pass


def backup_db(force=False):
    if not os.path.isfile(DB):
        log("db_backup WARN source missing")
        return False
    os.makedirs(DB_BACKUP_DIR, mode=0o700, exist_ok=True)
    try:
        os.chmod(DB_BACKUP_DIR, 0o700)
    except OSError:
        pass
    # 仅按 mtime 排序滚动备份，避免非时间戳命名的手动文件永久卡槽
    candidates = sorted(
        glob.glob(os.path.join(DB_BACKUP_DIR, "app.db.20*.sqlite3")),
        key=os.path.getmtime,
    )
    if not force and candidates:
        newest = os.path.getmtime(candidates[-1])
        if time.time() - newest < 20 * 3600:
            log("db_backup skip: latest age %.1fh" % ((time.time() - newest) / 3600.0))
            return True
    stamp = datetime.datetime.now().strftime("%Y%m%dT%H%M%S")
    final = os.path.join(DB_BACKUP_DIR, f"app.db.{stamp}.sqlite3")
    tmp = final + ".tmp"
    src = dst = None
    try:
        src = sqlite3.connect(f"file:{DB}?mode=ro", uri=True, timeout=60)
        old_umask = os.umask(0o177)
        try:
            dst = sqlite3.connect(tmp, timeout=60)
        finally:
            os.umask(old_umask)
        src.backup(dst, pages=4096, sleep=0.2)
        dst.commit()
        check = dst.execute("PRAGMA integrity_check").fetchone()[0]
        if check != "ok":
            raise RuntimeError(f"integrity_check={check}")
        dst.close()
        dst = None
        src.close()
        src = None
        os.chmod(tmp, 0o600)
        os.replace(tmp, final)
        clean_backup_sidecars(final)
        all_baks = sorted(
            glob.glob(os.path.join(DB_BACKUP_DIR, "app.db.20*.sqlite3")),
            key=os.path.getmtime,
        )
        for old in all_baks[:-DB_BACKUP_KEEP]:
            try:
                os.unlink(old)
                clean_backup_sidecars(old)
            except OSError:
                pass
        log("db_backup ok: %s (%.1fMB)" % (os.path.basename(final), os.path.getsize(final) / 1048576.0))
        return True
    except Exception as e:
        log(f"db_backup WARN {type(e).__name__}: {str(e)[:120]}")
        return False
    finally:
        if dst is not None:
            dst.close()
        if src is not None:
            src.close()
        try:
            if os.path.exists(tmp):
                os.unlink(tmp)
        except OSError:
            pass
        clean_backup_sidecars(tmp)


def _fresh_terminal(item, submitted_at, status_field="status"):
    state = (item.get(status_field) or "").lower()
    if state not in ("completed", "success", "failed", "error"):
        return None
    queued = item.get("queued_at") or item.get("started_at") or item.get("updated_at") or ""
    if queued and queued >= submitted_at:
        return state
    return None


def refresh_cache():
    submitted_at = (datetime.datetime.now() - datetime.timedelta(seconds=5)).isoformat()
    st, _ = CLIENT.request("POST", "/drive-accounts/1/lsdir-cache/refresh", {"target_path": "/家庭影院"})
    log(f"缓存刷新已提交: {st}")
    if not (200 <= st < 300):
        log("缓存刷新提交失败")
        return False
    deadline = time.monotonic() + 1200
    while time.monotonic() < deadline:
        time.sleep(10)
        st, status = CLIENT.request("GET", "/drive-accounts/lsdir-cache/status")
        if st != 200 or not isinstance(status, dict):
            continue
        items = status.get("items") or []
        item = next(
            (x for x in items if x.get("account_id") == 1 and (x.get("savepath") or "").rstrip("/") == "/家庭影院"),
            None,
        )
        if not item:
            continue
        state = _fresh_terminal(item, submitted_at)
        if state is None:
            fin = str(item.get("finished_at") or "")
            if fin and fin >= submitted_at and (item.get("status") or "").lower() in ("completed", "success"):
                state = "completed"
        if state in ("completed", "success"):
            log("缓存刷新完成 cached=%s dirs=%s" % (item.get("cached_items"), item.get("scanned_dirs")))
            return True
        if state in ("failed", "error"):
            log("缓存刷新失败: %s" % str(item.get("last_error") or "unknown")[:120])
            return False
    log("缓存刷新超时，跳过本轮 STRM 生成")
    return False


def generate_strm():
    submitted_at = (datetime.datetime.now() - datetime.timedelta(seconds=5)).isoformat()
    st, _ = CLIENT.request("POST", "/dl302/strm/generate", {})
    log(f"STRM 生成已提交: {st}")
    if not (200 <= st < 300):
        log("STRM 生成提交失败")
        return False
    deadline = time.monotonic() + 600
    while time.monotonic() < deadline:
        time.sleep(5)
        st, status = CLIENT.request("GET", "/dl302/strm/generate/status")
        if st != 200 or not isinstance(status, dict):
            continue
        state = _fresh_terminal(status, submitted_at)
        if state in ("completed", "success"):
            log("STRM 状态: %s generated=%s added=%s removed=%s" % (
                state, status.get("generated_files"), status.get("added_files"), status.get("removed_files")))
            return True
        if state in ("failed", "error"):
            log("STRM 生成失败: %s" % str(status.get("last_error") or status.get("message") or "unknown")[:160])
            return False
    log("STRM 生成超时")
    return False


def post_strm_hooks():
    success = True
    try:
        r = subprocess.run(
            ["python3", os.path.join(PROJ, "scripts", "ft_strm_publish.py")],
            capture_output=True, text=True, timeout=300,
        )
        success = success and r.returncode == 0
        tail = (r.stdout or "").strip().splitlines()[-1:] or [""]
        if tail[0]:
            log("publish: %s" % tail[0][:160])
    except Exception as e:
        success = False
        log(f"publish EXC {type(e).__name__}")

    try:
        r_fn = subprocess.run(
            ["python3", os.path.join(PROJ, "scripts", "ft_filmly_normalizer.py")],
            capture_output=True, text=True, timeout=180,
        )
        success = success and r_fn.returncode == 0
        out_fn = (r_fn.stdout or "").strip()
        if out_fn:
            log("filmly_normalizer: " + out_fn.splitlines()[-1][:160])
    except Exception as e:
        success = False
        log(f"filmly_normalizer EXC {type(e).__name__}")

    return success


from lib.ft_safety import SharedLockBusy, acquire_shared_lock, serialized_main

@serialized_main
def main():
    if "--post-strm-only" in sys.argv:
        return 0 if post_strm_hooks() else 1
    lock_cm = acquire_shared_lock("casx_maintain.lock", timeout=0)
    try:
        lock_cm.__enter__()
    except (SharedLockBusy, OSError):
        return 0
    try:
        return _run_maintain()
    finally:
        lock_cm.__exit__(None, None, None)


def _run_maintain():
    if "--backup-only" in sys.argv:
        from lib.ft_safety import load_policy
        if load_policy(PROJ).get("backup_enabled") is not True:
            log("backup-only ignored: disabled by user policy")
            return 0
        return 0 if backup_db(force="--force-backup" in sys.argv) else 1
    log("maintain 开始")
    # 0) 每日优先执行 139 令牌续期同步（从 OpenList /139 自动同步更新的同号签名令牌，防静态过期断流）
    token_sync_rc = 0
    tok_sync_script = os.path.join(PROJ, "scripts", "ft_token_sync139.py")
    if os.path.exists(tok_sync_script):
        try:
            r_ts = subprocess.run(
                ["python3", tok_sync_script],
                capture_output=True, text=True, timeout=120,
            )
            token_sync_rc = 0 if r_ts.returncode == 0 else (75 if r_ts.returncode == 75 else 1)
            if token_sync_rc:
                log("token_sync139 %s rc=%s" % (
                    "deferred" if token_sync_rc == 75 else "failed", r_ts.returncode))
            tail_ts = (r_ts.stdout or "").strip().splitlines()[-1:] or [""]
            if tail_ts[0]:
                log("token_sync139: " + tail_ts[0][:180])
        except Exception as e:
            token_sync_rc = 1
            log(f"token_sync139 EXC {type(e).__name__}")
    cache_ok = refresh_cache()
    strm_ok = generate_strm() if cache_ok else False
    from lib.ft_safety import load_policy
    backup_enabled = load_policy(PROJ).get("backup_enabled") is True
    backup_ok = True
    if backup_enabled:
        try:
            backup_ok = backup_db()
        except Exception as e:
            backup_ok = False
            log(f"db_backup EXC {type(e).__name__}")
    else:
        log("DB backup disabled by user policy")
    retention_ok = backup_ok
    if backup_ok:
        try:
            r = subprocess.run(
                ["python3", os.path.join(PROJ, "scripts", "casx_db_retention.py")],
                capture_output=True, text=True, timeout=1800,
            )
            for ln in (r.stdout or "").strip().splitlines()[-3:]:
                log(f"db_retention: {ln}")
            retention_ok = r.returncode == 0
            if not retention_ok:
                log(f"db_retention WARN rc={r.returncode} err={(r.stderr or '')[:160]}")
        except Exception as e:
            retention_ok = False
            log(f"db_retention EXC {type(e).__name__}")
    else:
        log("db_retention skipped: no verified DB backup available")
    hooks_ok = post_strm_hooks() if cache_ok and strm_ok else False
    steps_ok = cache_ok and strm_ok and hooks_ok and backup_ok and retention_ok
    log("maintain %s" % ("完成" if steps_ok and token_sync_rc == 0 else "失败/降级"))
    # Keep the existing remaining steps, but never hide renewal failure. A busy
    # renewal retains its deferred code only when no other maintenance failed.
    return token_sync_rc if steps_ok else 1


if __name__ == "__main__":
    sys.exit(main())
