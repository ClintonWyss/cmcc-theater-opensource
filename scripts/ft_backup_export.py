#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ft_backup_export.py — 家庭影院「不可再生资产」加密导出（2026-11-26 DR 完备版）

只备份配置/代码/状态，不备份媒体（媒体在 139 云端，按用户策略可丢）。
2026-11-26 强化：
  - 新增导出：宿主 crontab、根目录 runtime state（watch/tgl/bulk/gapscan/autopilot）、
    PanSou compose/start.sh/.maintenance 自构建补丁源码；
  - 去除 shell=True 自检，改用原生 Popen 级联管道逐一校验 openssl/xz/tar 返回码，杜绝截断坏包通过自检；
  - 若晨间编排仍在运行，自动礼让等待最多 20 分钟后再快照，避免与晨间维护并发竞争。
"""
import argparse
import datetime
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import tarfile
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from lib.ft_env import (  # noqa: E402
    base_dir as _env_base_dir,
    lucky_dir as _env_lucky_dir,
    openlist_dir as _env_openlist_dir,
    pansou_dir as _env_pansou_dir,
)
from lib.ft_safety import morning_pipeline_busy  # noqa: E402
from lib.ft_restore import seal_tar, VALIDATOR_VERSION, ASSET_MANIFEST, METADATA_FILES, metadata_backup_paths, longterm_backup_paths  # noqa: E402

PROJ = _env_base_dir()
OPENLIST = _env_openlist_dir()
PANSOU = _env_pansou_dir()
LUCKY = _env_lucky_dir()
OUT_DIR = os.path.join(PROJ, "_backup", "export")
PASS_FILE = os.path.join(PROJ, ".backup_passphrase")
AGE_RECIPIENT_FILE = os.path.join(PROJ, ".backup_age_recipient")
STATE = os.path.join(PROJ, "_fill", "backup_export_state.json")
KEEP_DAILY = 2
KEEP_WEEKLY = 0
MEMORY_ROOT = os.environ.get('FT_BACKUP_MEMORY_ROOT', '/run/ft-backup-%d' % os.getuid())
MEMORY_LIMIT = 512 * 1024 * 1024
DROP_ROWS = ("task_execution_log_entries", "task_execution_files", "audit_logs", "playback_records", "share_preview_batch_cache", "tmdb_media_cache")
FILL_MAX_BYTES = 2 * 1024 * 1024
EXTRA_DATA_MAX_BYTES = 5 * 1024 * 1024
ROOT_STATES = (
    "watch_state.json",
    "tgl_state.json",
    "bulk_state.json",
    "gapscan_state.json",
    "autopilot_state.json",
)


def log(msg):
    print("[%s] %s" % (time.strftime("%F %T"), msg), flush=True)


def memory_workspace():
    """Fail closed unless the private, bounded, unswappable tmpfs is mounted.

    The root-owned service creates the mount; the exporter never invokes mount,
    changes system limits or falls back to a persistent filesystem.
    """
    root = Path(MEMORY_ROOT)
    info = root.lstat()  # Missing service is a backup failure, not a disk fallback.
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != 0o700):
        raise RuntimeError('backup memory root must be a private owned 0700 directory')
    mount = None
    with open('/proc/mounts', encoding='utf-8') as stream:
        for line in stream:
            fields = line.split()
            if len(fields) >= 4 and fields[1] == str(root.resolve()):
                mount = fields
                break
    if not mount or mount[2] != 'tmpfs' or 'noswap' not in mount[3].split(','):
        raise RuntimeError('backup requires a dedicated noswap tmpfs mount')
    usage = shutil.disk_usage(root)
    if usage.total > MEMORY_LIMIT:
        raise RuntimeError('backup tmpfs must be <=512 MiB')
    # Only reap this exporter's old, unlocked workspaces. Locks survive path
    # renaming and are released by the kernel after SIGKILL.
    for old in root.glob('ftbk-*'):
        try:
            st = old.lstat()
            if (not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid()
                    or time.time() - st.st_mtime < 86400):
                continue
            with open(old / '.active.lock', 'a') as handle:
                try:
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    continue
                shutil.rmtree(old)
        except FileNotFoundError:
            continue
    if shutil.disk_usage(root).free < 64 * 1024 * 1024:
        raise RuntimeError('backup tmpfs needs at least 64 MiB free after stale cleanup')
    work = tempfile.mkdtemp(prefix='ftbk-', dir=root)
    handle = open(os.path.join(work, '.active.lock'), 'w')
    fcntl.flock(handle, fcntl.LOCK_EX)
    return work, handle


def retained_archives(names, protected=()):
    """Latest archive per distinct date: 14 daily + 8 earlier ISO weeks.

    Unknown legacy names are kept conservatively. Retention is relative to the
    newest successful archive, so an offline gap cannot erase the last window.
    """
    dates, keep = {}, set(protected)
    for name in sorted(names):
        match = re.fullmatch(r'ft-backup-(\d{8})(?:-\d{6})?\.tar\.xz\.(?:age|enc)', name)
        if not match:
            keep.add(name)
            continue
        try:
            day = datetime.datetime.strptime(match[1], '%Y%m%d').date()
        except ValueError:
            keep.add(name)
            continue
        dates[day] = name
    days = sorted(dates, reverse=True)
    keep.update(dates[d] for d in days[:KEEP_DAILY])
    daily_weeks = {day.isocalendar()[:2] for day in days[:KEEP_DAILY]}
    weeks = set()
    for day in days[KEEP_DAILY:]:
        week = day.isocalendar()[:2]
        if week not in daily_weeks and week not in weeks and len(weeks) < KEEP_WEEKLY:
            keep.add(dates[day])
            weeks.add(week)
    return keep


def prune_archives(new_archive):
    # Preserve the most recently acknowledged off-site archive even when it is
    # outside the date window. No ACK means no pruning of existing history.
    try:
        with open(os.path.join(PROJ, '_fill', 'backup_offsite_ack.json'), encoding='utf-8') as stream:
            ack = json.load(stream)
        if not isinstance(ack, dict):
            return
        acknowledged = ack.get('backup_file')
        if (not isinstance(acknowledged, str) or os.path.basename(acknowledged) != acknowledged
                or not re.fullmatch('[0-9a-f]{64}', str(ack.get('sha256') or ''))):
            return
        old = Path(OUT_DIR) / acknowledged
        import hashlib
        if not old.is_file() or hashlib.sha256(old.read_bytes()).hexdigest() != ack['sha256']:
            return
    except (OSError, ValueError, TypeError):
        return
    names = [p.name for p in Path(OUT_DIR).iterdir()
             if p.is_file() and p.name.startswith('ft-backup-') and p.suffix in ('.age', '.enc')]
    keep = retained_archives(names, (new_archive, acknowledged))
    for name in set(names) - keep:
        for suffix in ('', '.sha256'):
            Path(OUT_DIR, name + suffix).unlink(missing_ok=True)


def sqlite_snapshot(src, dst, slim=False):
    s = sqlite3.connect("file:%s?mode=ro" % src, uri=True, timeout=30)
    d = sqlite3.connect(dst)
    d.execute('PRAGMA temp_store=MEMORY')
    with d:
        s.backup(d)
    s.close()
    if slim:
        tables = {r[0] for r in d.execute("select name from sqlite_master where type='table'")}
        for t in DROP_ROWS:
            if t in tables:
                d.execute('DELETE FROM "%s"' % t)
        if "task_executions" in tables:
            cols = {r[1] for r in d.execute("PRAGMA table_info(task_executions)")}
            if "started_at" in cols:
                d.execute("DELETE FROM task_executions WHERE date(COALESCE(started_at, created_at)) < date('now', '-1 day')")
        d.commit()
        d.execute("VACUUM")
    ok = d.execute("pragma integrity_check").fetchone()[0]
    d.close()
    if ok != "ok":
        raise RuntimeError("integrity_check failed for %s: %s" % (src, ok))
    return os.path.getsize(dst)


def add_path(tar, path, arcname, skip_logs=False, max_file_bytes=None, allow_large=()):
    if not os.path.exists(path):
        return False

    def _filt(ti):
        if "__pycache__" in ti.name or ti.name.endswith(".pyc"):
            return None
        if skip_logs and ti.name.endswith((".log", ".log.1", ".log.2", ".log.3")):
            return None
        if max_file_bytes and ti.isfile() and ti.size > max_file_bytes and ti.name not in allow_large:
            return None
        return ti

    tar.add(path, arcname=arcname, recursive=True, filter=_filt)
    return True


def add_metadata_assets(tar, project):
    paths = metadata_backup_paths(project)
    for relative in paths:
        tar.add(os.path.join(project, relative), arcname="casx/" + relative)
    return paths



def add_longterm_assets(tar, project):
    """Snapshot the whole immutable ledger under the writer lock, with no cap."""
    ledger = os.path.join(project, '_fill', 'longterm_metrics')
    if not os.path.isdir(ledger):
        return ()
    with open(os.path.join(ledger, '.lock'), 'a') as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        paths = longterm_backup_paths(project)
        for relative in paths:
            tar.add(os.path.join(project, relative), arcname='casx/' + relative)
    return paths


def load_age_recipient(recipient_file=AGE_RECIPIENT_FILE):
    if not os.path.isfile(recipient_file):
        return ""
    try:
        with open(recipient_file, encoding="utf-8") as _rf:
            for ln in _rf:
                s = ln.strip()
                if s.startswith("age1") and len(s) >= 50:
                    return s
    except OSError:
        return ""
    return ""


def verify_xz_tar(xz_path):
    """在 age 公钥加密前校验压缩归档 xz -> tar 完整性与必需核心条目（NAS 零私钥）。"""
    p_xz = subprocess.Popen(["xz", "-dc", xz_path], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    p_tar = subprocess.Popen(["tar", "-t"], stdin=p_xz.stdout, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    p_xz.stdout.close()
    tar_out, tar_err = p_tar.communicate(timeout=300)
    _, xz_err = p_xz.communicate(timeout=60)
    entries = [ln.strip() for ln in (tar_out or "").splitlines() if ln.strip()]
    entry_set = set(entries)
    required_entries = ("MANIFEST.json", ASSET_MANIFEST, "casx/data/app.db", "openlist/data/data.db", "host/crontab.txt")
    missing_req = [r for r in required_entries if r not in entry_set]
    if p_xz.returncode != 0 or p_tar.returncode != 0 or len(entries) < 10 or missing_req:
        raise RuntimeError(
            f"归档自检失败: rc=({p_xz.returncode},{p_tar.returncode}) entries={len(entries)} "
            f"missing={missing_req or 'none'} xz={(xz_err or b'').decode('utf-8','replace')[:80]} tar={(tar_err or '')[:80]}"
        )
    return len(entries)


def verify_encrypted_archive(enc_path, pass_file):
    """不使用 shell=True，严格校验 openssl -> xz -> tar 三段管道全部返回 0，并返回条目数。"""
    p_dec = subprocess.Popen(
        ["openssl", "enc", "-d", "-aes-256-cbc", "-pbkdf2", "-iter", "200000",
         "-pass", "file:" + pass_file, "-in", enc_path],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    p_xz = subprocess.Popen(
        ["xz", "-dc"],
        stdin=p_dec.stdout, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    p_dec.stdout.close()
    p_tar = subprocess.Popen(
        ["tar", "-t"],
        stdin=p_xz.stdout, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    p_xz.stdout.close()

    tar_out, tar_err = p_tar.communicate(timeout=300)
    _, xz_err = p_xz.communicate(timeout=60)
    _, dec_err = p_dec.communicate(timeout=60)

    entries = [ln.strip() for ln in (tar_out or "").splitlines() if ln.strip()]
    n_entries = len(entries)
    entry_set = set(entries)
    required_entries = ("MANIFEST.json", ASSET_MANIFEST, "casx/data/app.db", "openlist/data/data.db", "host/crontab.txt")
    missing_req = [r for r in required_entries if r not in entry_set]
    if p_dec.returncode != 0 or p_xz.returncode != 0 or p_tar.returncode != 0 or n_entries < 10 or missing_req:
        err_msg = (
            f"rc=({p_dec.returncode},{p_xz.returncode},{p_tar.returncode}) entries={n_entries} "
            f"missing={missing_req or 'none'} "
            f"dec={(dec_err or b'').decode('utf-8','replace')[:80]} "
            f"xz={(xz_err or b'').decode('utf-8','replace')[:80]} "
            f"tar={(tar_err or '')[:80]}"
        )
        raise RuntimeError("解密自检失败: " + err_msg)
    return n_entries


def export_lucky_tar(work_dir):
    """通过只读打包导出 Lucky 反代/白名单/SSL/DDNS 配置（排除大型 ipdb 与日志），不改变源目录 700 权限。"""
    if not os.path.isdir(LUCKY):
        return None
    dst = os.path.join(work_dir, "lucky-conf.tar")
    items = []
    for name in ("app-conf", "docker-compose.yml"):
        chk = subprocess.run(["sudo", "-n", "test", "-e", os.path.join(LUCKY, name)], capture_output=True, timeout=15)
        if chk.returncode == 0:
            items.append(name)
    if not items:
        return None
    cmd = ["sudo", "-n", "tar", "-cf", dst, "-C", LUCKY,
           "--exclude=ipdb", "--exclude=*.log", "--exclude=*.log.*", *items]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    if r.returncode != 0 or not os.path.isfile(dst):
        return None
    uid, gid = os.getuid(), os.getgid()
    subprocess.run(["sudo", "-n", "chown", f"{uid}:{gid}", dst], capture_output=True, timeout=15)
    os.chmod(dst, 0o600)
    return dst


def wait_for_morning_pipeline(max_wait=1200):
    t0 = time.monotonic()
    waited = False
    while morning_pipeline_busy() and (time.monotonic() - t0) < max_wait:
        if not waited:
            log("晨间编排尚在运行，礼让等待其完成后再导出快照...")
            waited = True
        time.sleep(15)
    if waited:
        log("晨间编排等待结束（耗时 %.0fs，busy=%s）" % (time.monotonic() - t0, morning_pipeline_busy()))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry", action="store_true", help="仅在专用内存卷打包校验，不发布密文")
    ap.add_argument("--no-wait", action="store_true", help="跳过晨间编排等待")
    ap.add_argument("--allow-legacy-openssl", action="store_true", help="仅应急：允许退回旧对称口令加密")
    args = ap.parse_args()

    age_bin = shutil.which("age")
    age_recipient = load_age_recipient()
    use_age = bool(age_bin and age_recipient)
    if not use_age:
        if not args.allow_legacy_openssl:
            log("❌ 缺少 age 二进制或 .backup_age_recipient 公钥，按零私钥铁律拒绝生成备份")
            return 1
        if not os.path.isfile(PASS_FILE) or os.path.getsize(PASS_FILE) < 24:
            log("❌ 缺少 age 公钥且口令文件缺失或过短，拒绝生成未加密备份")
            return 1
        if (os.stat(PASS_FILE).st_mode & 0o077) != 0:
            os.chmod(PASS_FILE, 0o600)

    if not args.dry and not args.no_wait:
        wait_for_morning_pipeline()

    os.makedirs(OUT_DIR, exist_ok=True)
    os.chmod(os.path.dirname(OUT_DIR), 0o700)
    os.chmod(OUT_DIR, 0o700)
    ts = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    t0 = time.time()
    work, workspace_lock = memory_workspace()
    try:
        app_sz = sqlite_snapshot(os.path.join(PROJ, "data", "app.db"), os.path.join(work, "app.db"), slim=True)
        dl_sz = sqlite_snapshot(os.path.join(PROJ, "data", "dl302.db"), os.path.join(work, "dl302.db"))
        ol_sz = sqlite_snapshot(os.path.join(OPENLIST, "data", "data.db"), os.path.join(work, "openlist-data.db"))
        dav_db_src = os.path.join(PROJ, "dav-data", "data.db")
        dav_sz = sqlite_snapshot(dav_db_src, os.path.join(work, "ft-webdav-data.db")) if os.path.exists(dav_db_src) else 0
        log("sqlite 快照: app.db(slim)=%.1fMB dl302=%.1fKB openlist=%.1fKB webdav=%.1fKB" % (
            app_sz / 1e6, dl_sz / 1e3, ol_sz / 1e3, dav_sz / 1e3))

        # 导出当前宿主 crontab（只读文本）
        cron_f = os.path.join(work, "crontab.txt")
        cr = subprocess.run(["crontab", "-l"], capture_output=True, text=True, timeout=15)
        if cr.returncode == 0 and cr.stdout.strip():
            with open(cron_f, "w", encoding="utf-8") as f:
                f.write(cr.stdout)

        # 2026-12-02 安全加固：不再静默 git add -u && commit 污染 main 分支，
        # 改为只读捕获未提交差异至 casx/uncommitted.patch 随密文包备份，并在 manifest 标记 git_dirty。
        auto_commit_rc = None
        uncommitted_patch = None
        diff_p = subprocess.run(["git", "-C", PROJ, "diff", "HEAD"], capture_output=True, text=True, timeout=30)
        if diff_p.returncode == 0 and diff_p.stdout.strip():
            uncommitted_patch = os.path.join(work, "uncommitted.patch")
            with open(uncommitted_patch, "w", encoding="utf-8") as _pf:
                _pf.write(diff_p.stdout)
            log("⚠️ 检测到未提交改动 (%d bytes)，已导出至 uncommitted.patch（不自动提交 main）" % len(diff_p.stdout))

        skipped_root_only = []
        lucky_tar = export_lucky_tar(work)
        if not lucky_tar:
            skipped_root_only.append(LUCKY)

        manifest = {
            "created_at": ts, "host": os.uname().nodename,
            "git_head": subprocess.run(["git", "-C", PROJ, "rev-parse", "HEAD"], capture_output=True, text=True, timeout=15).stdout.strip(),
            "git_dirty": bool(subprocess.run(["git", "-C", PROJ, "status", "--porcelain"], capture_output=True, text=True, timeout=30).stdout.strip()),
            "auto_commit_rc": auto_commit_rc,
            "slim_dropped_tables": list(DROP_ROWS),
            "includes_crontab": os.path.exists(cron_f),
            "includes_root_states": [s for s in ROOT_STATES if os.path.exists(os.path.join(PROJ, s))],
            "includes_pansou": os.path.isdir(PANSOU),
            "includes_lucky": bool(lucky_tar),
            "skipped_root_only": skipped_root_only,
        }
        with open(os.path.join(work, "MANIFEST.json"), "w", encoding="utf-8") as f:
            json.dump(manifest, f, ensure_ascii=False, indent=1)

        tar_path = os.path.join(work, "bundle.tar")
        with tarfile.open(tar_path, "w") as tar:
            tar.add(os.path.join(work, "MANIFEST.json"), arcname="MANIFEST.json")
            if os.path.exists(cron_f):
                tar.add(cron_f, arcname="host/crontab.txt")
            # 宿主机可选守护单元与脚本（只读纳入灾备）
            for _src_u, _arc_u in (
                ('/etc/systemd/system/ft-backup-memory.service', 'host/systemd/ft-backup-memory.service'),
                ("/etc/systemd/system/ipv6-guard.service", "host/systemd/ipv6-guard.service"),
                ("/etc/systemd/system/ipv6-guard.timer", "host/systemd/ipv6-guard.timer"),
            ):
                add_path(tar, _src_u, _arc_u)
            tar.add(os.path.join(work, "app.db"), arcname="casx/data/app.db")
            tar.add(os.path.join(work, "dl302.db"), arcname="casx/data/dl302.db")
            for n in ("secrets.json", ".device_fp", ".workerplane_secret", "workerplane-tls.crt", "workerplane-tls.key"):
                add_path(tar, os.path.join(PROJ, "data", n), "casx/data/" + n)
            for n in ("scripts", "tests", "ft_policy.json", "placeholder_list.json", "docker-compose.yml",
                      "nginx-public", "nginx-public-loader.conf", ".backup_age_recipient", ".gitignore", ".llm_env", ".admin_pw", ".webdav_probe_auth", "DEPLOY-NOTES.md",
                      "OPERATIONS-20261119.md", "CURRENT-RUNBOOK.md", "LONGTERM-METRICS.md", "host", "strm/.unaired_notice_4k.mp4",
                      "docker-compose.playback-pilot.yml", "PLAYBACK-PILOT.md", "playback-pilot/runtime/registry.json",
                      "_fill/strm_publish_state.json", "_fill/content_audit.json",
                      "_fill/rolling_ops_metrics.json") + ROOT_STATES:
                add_path(tar, os.path.join(PROJ, n), "casx/" + n)
            if uncommitted_patch and os.path.isfile(uncommitted_patch):
                tar.add(uncommitted_patch, arcname="casx/uncommitted.patch")
            _managed_src = os.path.join(PROJ, "strm_raw", ".dl302_strm_managed_dirs_auto.json")
            if not os.path.exists(_managed_src):
                _managed_src = os.path.join(PROJ, "strm", ".dl302_strm_managed_dirs_auto.json")
            add_path(tar, _managed_src, "casx/strm/.dl302_strm_managed_dirs_auto.json")
            fill = os.path.join(PROJ, "_fill")
            # Identity decisions/review queues and the exact referenced migration
            # history are irreplaceable; never silently omit them at the 2MB cap.
            exported_metadata = set(add_metadata_assets(tar, PROJ))
            add_longterm_assets(tar, PROJ)
            for n in sorted(os.listdir(fill)):
                if ("casx/_fill/" + n in METADATA_FILES
                        or "_fill/" + n in exported_metadata
                        or n in ("strm_publish_state.json", "strm_publish_meta_cache.json", "strm_publish_fast.json",
                                 "content_audit.json", "rolling_ops_metrics.json", "dup2_retention.json")):
                    continue
                p = os.path.join(fill, n)
                if os.path.isfile(p) and n.endswith((".json", ".txt", ".py")) and os.path.getsize(p) <= FILL_MAX_BYTES:
                    tar.add(p, arcname="casx/_fill/" + n)
            tar.add(os.path.join(work, "openlist-data.db"), arcname="openlist/data/data.db")
            for n in ("data/config.json", "docker-compose.yml", ".admin-password"):
                add_path(tar, os.path.join(OPENLIST, n), "openlist/" + n)
            # PanSou 配置与补丁源码
            for n in ("docker-compose.yml", "start.sh", "panicfix"):
                add_path(tar, os.path.join(PANSOU, n), "pansou/" + n, skip_logs=True, max_file_bytes=EXTRA_DATA_MAX_BYTES)
            if os.path.exists(os.path.join(work, "ft-webdav-data.db")):
                tar.add(os.path.join(work, "ft-webdav-data.db"), arcname="ft-webdav/data/data.db")
            add_path(tar, os.path.join(PROJ, "dav-data", "config.json"), "ft-webdav/data/config.json")
            # 可选反代配置（若存在）
            if lucky_tar and os.path.isfile(lucky_tar):
                tar.add(lucky_tar, arcname="lucky/lucky-conf.tar")
            # STRM 名录（体积小，便于灾后核对，不含媒体）
            lst = os.path.join(work, "strm_index.txt")
            with open(lst, "w", encoding="utf-8") as f:
                for dp, _ds, fs in os.walk(os.path.join(PROJ, "strm")):
                    for fn in fs:
                        if fn.endswith(".strm"):
                            f.write(os.path.relpath(os.path.join(dp, fn), PROJ) + "\n")
            tar.add(lst, arcname="casx/strm_index.txt")

        restore_contract = seal_tar(tar_path)
        if args.dry:
            log("dry: tar=%.1fMB（仅内存临时文件，未发布密文，随后清理）" % (os.path.getsize(tar_path) / 1e6))
            return 0

        if use_age:
            xz_path = os.path.join(work, "bundle.tar.xz")
            with open(xz_path, "wb") as fz:
                comp = subprocess.run(["xz", "-6", "-T2", "-c", tar_path], stdout=fz, timeout=600)
            if comp.returncode != 0:
                raise RuntimeError("xz 压缩失败 rc=%s" % comp.returncode)
            n_entries = verify_xz_tar(xz_path)
            out = os.path.join(OUT_DIR, "ft-backup-%s.tar.xz.age" % ts)
            tmp_out = out + ".part"
            enc = subprocess.run([age_bin, "-r", age_recipient, "-o", tmp_out, xz_path], capture_output=True, text=True, timeout=300)
            if enc.returncode != 0 or not os.path.isfile(tmp_out) or os.path.getsize(tmp_out) < 1024:
                try:
                    os.unlink(tmp_out)
                except OSError:
                    pass
                raise RuntimeError("age 公钥加密失败 rc=%s %s" % (enc.returncode, (enc.stderr or "")[:120]))
            os.chmod(tmp_out, 0o600)
            cipher_name = "age-x25519-chacha20poly1305"
        else:
            out = os.path.join(OUT_DIR, "ft-backup-%s.tar.xz.enc" % ts)
            tmp_out = out + ".part"
            comp = subprocess.Popen(["xz", "-6", "-T2", "-c", tar_path], stdout=subprocess.PIPE)
            try:
                with open(tmp_out, "wb") as fo:
                    enc = subprocess.run(["openssl", "enc", "-aes-256-cbc", "-pbkdf2", "-iter", "200000", "-salt",
                                          "-pass", "file:" + PASS_FILE], stdin=comp.stdout, stdout=fo, timeout=600)
            except Exception:
                comp.kill()
                comp.wait()
                raise
            comp.stdout.close()
            if comp.wait(timeout=60) != 0 or enc.returncode != 0:
                os.unlink(tmp_out)
                raise RuntimeError("xz/openssl 失败 rc=%s/%s" % (comp.returncode, enc.returncode))
            os.chmod(tmp_out, 0o600)
            try:
                n_entries = verify_encrypted_archive(tmp_out, PASS_FILE)
            except Exception:
                os.unlink(tmp_out)
                raise
            cipher_name = "openssl-aes-256-cbc-pbkdf2"

        os.replace(tmp_out, out)
        sha = subprocess.run(["sha256sum", out], capture_output=True, text=True, timeout=120).stdout.split()[0]
        with open(out + ".sha256", "w") as f:
            f.write("%s  %s\n" % (sha, os.path.basename(out)))

        prune_archives(os.path.basename(out))

        st = {"last_ok_at": time.time(), "file": os.path.basename(out), "bytes": os.path.getsize(out),
              "sha256": sha, "entries": n_entries, "cipher": cipher_name,
              "seconds": round(time.time() - t0, 1),
              "auto_commit_rc": auto_commit_rc, "git_dirty": manifest["git_dirty"],
              "restore_validator_version": VALIDATOR_VERSION,
              "plaintext_workspace": "bounded-noswap-tmpfs",
              "retention": {"daily_dates": KEEP_DAILY, "earlier_weeks": KEEP_WEEKLY, "protect_offsite_ack": True},
              "restore_asset_count": len(restore_contract["assets"]),
              "restore_asset_manifest_sha256": restore_contract["asset_manifest_sha256"]}
        tmp = STATE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(st, f, ensure_ascii=False, indent=1)
        os.replace(tmp, STATE)
        log("✅ 备份完成 %s %.1fMB entries=%d %.0fs" % (os.path.basename(out), st["bytes"] / 1e6, n_entries, st["seconds"]))
        return 0
    finally:
        shutil.rmtree(work, ignore_errors=True)
        workspace_lock.close()


if __name__ == "__main__":
    sys.exit(main())
