#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""DB retention v2 (2026-11-18): 彻底治理 CASX app.db 膨胀（原 task_executions 单表占 1.03GB 未管）。

策略（2026-11-23 收紧并保持注释与常量一致）：
1. task_execution_files (skipped_existing) > 3天（FILE_KEEP_DAYS=3）：删除
2. task_execution_log_entries > 2天（LOG_KEEP_DAYS=2）：删除
3. task_executions：
   - > 8天（EXEC_KEEP_DAYS=8，仍覆盖 airing_schedule 7天星期画像）：级联删除子表残留 + 删除父表行
   - 2~8天（BLOB_TRIM_DAYS=2）且无新增成功转存的例行轮询行：置空大体积快照列，保留执行头记录
4. audit_logs > 3天（AUDIT_KEEP_DAYS=3）：删除
5. refresh_tokens：已吊销/已过期，或创建 > 3天（TOKEN_KEEP_DAYS=3）且近 3天未使用：删除
6. workflow_runs / workflow_run_steps > 7天（WF_KEEP_DAYS=7）：先删 steps 再删 runs
7. playback_records > 14天（PLAYBACK_KEEP_DAYS=14，周报看 7 天）：删除
8. 当删除/瘦身显著或空闲页占比 >= 15% 且磁盘空间充足时，自动执行安全 VACUUM 回收物理空间。
"""
import datetime
import os
import sqlite3
import sys

PROJ = os.environ.get("FT_BASE_DIR") or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_DEFAULT_DB = os.path.join(PROJ, "data", "app.db")
_DEFAULT_LOG = os.path.join(PROJ, "db_retention.log")
DB = _DEFAULT_DB
LOG = _DEFAULT_LOG

FILE_KEEP_DAYS = 3
LOG_KEEP_DAYS = 2
BLOB_TRIM_DAYS = 2
EXEC_KEEP_DAYS = 8  # 2026-11-23: 15→8，仍覆盖 airing_schedule 一周星期画像
AUDIT_KEEP_DAYS = 3
WF_KEEP_DAYS = 7
TOKEN_KEEP_DAYS = 3
PLAYBACK_KEEP_DAYS = 14  # 2026-11-23: 30→14，周报只看 7 天
PROBE_PLAYBACK_KEEP_DAYS = 2  # 2026-12-02: 内部探针(99%+)仅留 2 天，降 app.db 写放大
DISABLED_HISTORY_KEEP_DAYS = 30  # 2026-12-03: 停用超30天历史任务清理冗余 transferred_history_json 保留任务行防重
VACUUM_ROW_THRESHOLD = 100000
VACUUM_MIN_PAGES = 4000


def log(msg):
    line = "[%s] %s" % (datetime.datetime.now().strftime("%F %T"), msg)
    print(line, flush=True)
    try:
        _log_target = LOG
        if DB != _DEFAULT_DB and LOG == _DEFAULT_LOG:
            _log_target = os.path.join(os.path.dirname(os.path.abspath(DB)), "db_retention.log")
        with open(_log_target, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def table_exists(cur, name):
    return cur.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone() is not None


def _host_global_v6_addrs():
    """动态收集本机公网 IPv6 与固定后缀，确保本机发出的 IPv6 播放探针也纳入 2 天淘汰。"""
    import subprocess
    addrs = set()
    try:
        out = subprocess.check_output(["ip", "-6", "-o", "addr", "show", "scope", "global"], text=True, timeout=5)
        for ln in out.splitlines():
            parts = ln.split()
            if "inet6" in parts:
                ip_s = parts[parts.index("inet6") + 1].split("/")[0].lower()
                if ip_s:
                    addrs.add(ip_s)
    except Exception:
        pass
    return sorted(addrs)


def _vacuum_is_safe(current_size):
    try:
        st = os.statvfs(os.path.dirname(DB))
        free = st.f_bavail * st.f_frsize
        if free < max(current_size * 2, 1024 * 1048576):
            log("vacuum guard: free %.1fMB < required, skip" % (free / 1048576.0))
            return False
        return True
    except OSError as e:
        log("vacuum guard err %s, skip" % type(e).__name__)
        return False


def main():
    dry = "--dry" in sys.argv
    force_vac = "--vacuum" in sys.argv
    if not os.path.exists(DB):
        log("SKIP db missing: %s" % DB)
        return 0

    con = sqlite3.connect(DB, timeout=60)
    cur = con.cursor()
    cur.execute("PRAGMA foreign_keys = ON")

    try:
        res = cur.execute("PRAGMA quick_check").fetchone()
        if res and res[0] != "ok":
            log("ABORT quick_check: %s" % res[0])
            con.close()
            return 1
    except sqlite3.DatabaseError as e:
        log("ABORT quick_check err %s" % type(e).__name__)
        con.close()
        return 1

    size_before = os.path.getsize(DB)
    tag = "[DRY] " if dry else ""
    total_touched = 0
    report = []

    today = datetime.date.today()
    file_cut = (today - datetime.timedelta(days=FILE_KEEP_DAYS)).isoformat()
    log_cut = (today - datetime.timedelta(days=LOG_KEEP_DAYS)).isoformat()
    blob_cut = (today - datetime.timedelta(days=BLOB_TRIM_DAYS)).isoformat()
    exec_cut = (today - datetime.timedelta(days=EXEC_KEEP_DAYS)).isoformat()
    audit_cut = (today - datetime.timedelta(days=AUDIT_KEEP_DAYS)).isoformat()
    wf_cut = (today - datetime.timedelta(days=WF_KEEP_DAYS)).isoformat()
    tok_cut = (today - datetime.timedelta(days=TOKEN_KEEP_DAYS)).isoformat()
    play_cut = (today - datetime.timedelta(days=PLAYBACK_KEEP_DAYS)).isoformat()
    probe_play_cut = (today - datetime.timedelta(days=PROBE_PLAYBACK_KEEP_DAYS)).isoformat()
    tok_idle_cut = (today - datetime.timedelta(days=3)).isoformat()

    try:
        # 1) task_execution_files: skipped_existing older than 7d
        if table_exists(cur, "task_execution_files"):
            n = cur.execute(
                "SELECT COUNT(*) FROM task_execution_files "
                "WHERE status='skipped_existing' AND date(created_at) < ?",
                (file_cut,),
            ).fetchone()[0]
            if n:
                report.append(f"files_skip<{file_cut}={n}")
                if not dry:
                    cur.execute("BEGIN IMMEDIATE")
                    cur.execute(
                        "DELETE FROM task_execution_files "
                        "WHERE id IN (SELECT id FROM task_execution_files "
                        "WHERE status='skipped_existing' AND date(created_at) < ? LIMIT 500000)",
                        (file_cut,),
                    )
                    con.commit()
                total_touched += n

        # 2) task_execution_log_entries older than 7d
        if table_exists(cur, "task_execution_log_entries"):
            n = cur.execute(
                "SELECT COUNT(*) FROM task_execution_log_entries WHERE date(ts) < ?",
                (log_cut,),
            ).fetchone()[0]
            if n:
                report.append(f"log_entries<{log_cut}={n}")
                if not dry:
                    cur.execute("BEGIN IMMEDIATE")
                    cur.execute(
                        "DELETE FROM task_execution_log_entries "
                        "WHERE id IN (SELECT id FROM task_execution_log_entries WHERE date(ts) < ? LIMIT 600000)",
                        (log_cut,),
                    )
                    con.commit()
                total_touched += n

        # 3a) task_executions older than 15d (delete children explicitly + parent)
        if table_exists(cur, "task_executions"):
            n_old_exec = cur.execute(
                "SELECT COUNT(*) FROM task_executions WHERE date(COALESCE(started_at, created_at)) < ?",
                (exec_cut,),
            ).fetchone()[0]
            if n_old_exec:
                report.append(f"executions<{exec_cut}={n_old_exec}")
                if not dry:
                    cur.execute("BEGIN IMMEDIATE")
                    if table_exists(cur, "task_execution_log_entries"):
                        cur.execute(
                            "DELETE FROM task_execution_log_entries WHERE task_execution_id IN "
                            "(SELECT id FROM task_executions WHERE date(COALESCE(started_at, created_at)) < ?)",
                            (exec_cut,),
                        )
                    if table_exists(cur, "task_execution_files"):
                        cur.execute(
                            "DELETE FROM task_execution_files WHERE task_execution_id IN "
                            "(SELECT id FROM task_executions WHERE date(COALESCE(started_at, created_at)) < ?)",
                            (exec_cut,),
                        )
                    cur.execute(
                        "DELETE FROM task_executions WHERE date(COALESCE(started_at, created_at)) < ?",
                        (exec_cut,),
                    )
                    con.commit()
                total_touched += n_old_exec * 5

            # 3b) Trim heavy JSON blobs on 3~15d old executions that transferred 0 new files
            n_blobs = cur.execute(
                "SELECT COUNT(*) FROM task_executions e "
                "WHERE date(COALESCE(e.started_at, e.created_at)) < ? "
                "AND (e.tree_summary IS NOT NULL OR e.adapter_snapshot IS NOT NULL "
                "     OR e.plugins_snapshot IS NOT NULL OR e.run_log IS NOT NULL OR e.result_json IS NOT NULL) "
                "AND NOT EXISTS (SELECT 1 FROM task_execution_files f "
                "                WHERE f.task_execution_id = e.id AND f.status = 'success')",
                (blob_cut,),
            ).fetchone()[0]
            if n_blobs:
                report.append(f"exec_blobs_trimmed<{blob_cut}={n_blobs}")
                if not dry:
                    cur.execute("BEGIN IMMEDIATE")
                    cur.execute(
                        "UPDATE task_executions "
                        "SET tree_summary=NULL, adapter_snapshot=NULL, plugins_snapshot=NULL, run_log=NULL, result_json=NULL "
                        "WHERE date(COALESCE(started_at, created_at)) < ? "
                        "AND (tree_summary IS NOT NULL OR adapter_snapshot IS NOT NULL "
                        "     OR plugins_snapshot IS NOT NULL OR run_log IS NOT NULL OR result_json IS NOT NULL) "
                        "AND NOT EXISTS (SELECT 1 FROM task_execution_files f "
                        "                WHERE f.task_execution_id = task_executions.id AND f.status = 'success')",
                        (blob_cut,),
                    )
                    con.commit()
                total_touched += n_blobs * 5

        # 4) audit_logs older than 14d
        if table_exists(cur, "audit_logs"):
            n = cur.execute(
                "SELECT COUNT(*) FROM audit_logs WHERE date(created_at) < ?", (audit_cut,)
            ).fetchone()[0]
            if n:
                report.append(f"audit_logs<{audit_cut}={n}")
                if not dry:
                    cur.execute("BEGIN IMMEDIATE")
                    cur.execute("DELETE FROM audit_logs WHERE date(created_at) < ?", (audit_cut,))
                    con.commit()
                total_touched += n

        # 5) refresh_tokens: expired / revoked / stale
        if table_exists(cur, "refresh_tokens"):
            n = cur.execute(
                "SELECT COUNT(*) FROM refresh_tokens "
                "WHERE revoked_at IS NOT NULL "
                "OR (expires_at IS NOT NULL AND datetime(expires_at) < datetime('now')) "
                "OR (date(created_at) < ? AND (last_used_at IS NULL OR date(last_used_at) < ?))",
                (tok_cut, tok_idle_cut),
            ).fetchone()[0]
            if n:
                report.append(f"refresh_tokens_pruned={n}")
                if not dry:
                    cur.execute("BEGIN IMMEDIATE")
                    cur.execute(
                        "DELETE FROM refresh_tokens "
                        "WHERE revoked_at IS NOT NULL "
                        "OR (expires_at IS NOT NULL AND datetime(expires_at) < datetime('now')) "
                        "OR (date(created_at) < ? AND (last_used_at IS NULL OR date(last_used_at) < ?))",
                        (tok_cut, tok_idle_cut),
                    )
                    con.commit()
                total_touched += n

        # 6) workflow_runs & workflow_run_steps older than 14d
        if table_exists(cur, "workflow_runs"):
            n = cur.execute(
                "SELECT COUNT(*) FROM workflow_runs WHERE date(created_at) < ?", (wf_cut,)
            ).fetchone()[0]
            if n:
                report.append(f"workflow_runs<{wf_cut}={n}")
                if not dry:
                    cur.execute("BEGIN IMMEDIATE")
                    if table_exists(cur, "workflow_run_steps"):
                        cur.execute(
                            "DELETE FROM workflow_run_steps WHERE run_id IN "
                            "(SELECT id FROM workflow_runs WHERE date(created_at) < ?)",
                            (wf_cut,),
                        )
                    cur.execute("DELETE FROM workflow_runs WHERE date(created_at) < ?", (wf_cut,))
                    con.commit()
                total_touched += n

        # 7) playback_records: real playbacks kept 14d; internal & NAS host IPv6 probes pruned after 2d
        if table_exists(cur, "playback_records"):
            pb_cols = {r[1] for r in cur.execute("PRAGMA table_info(playback_records)")}
            if "real_ip" in pb_cols:
                from lib.ft_env import host_lan_ip, ipv6_suffix
                host_v6 = _host_global_v6_addrs()
                probe_ips = sorted({host_lan_ip(), "127.0.0.1", "::1", *host_v6})
                ph = ",".join("?" for _ in probe_ips)
                v6_suf = ipv6_suffix().lower()
                if v6_suf:
                    probe_where = (
                        f"date(created_at) < ? AND (real_ip IN ({ph}) "
                        "OR real_ip LIKE '172.%' OR lower(real_ip) LIKE ?)"
                    )
                    probe_params = [probe_play_cut] + probe_ips + [f"%{v6_suf}"]
                else:
                    probe_where = (
                        f"date(created_at) < ? AND (real_ip IN ({ph}) "
                        "OR real_ip LIKE '172.%')"
                    )
                    probe_params = [probe_play_cut] + probe_ips
                n_probe = cur.execute(
                    f"SELECT COUNT(*) FROM playback_records WHERE {probe_where}",
                    probe_params,
                ).fetchone()[0]
                if n_probe:
                    report.append(f"playback_probes<{probe_play_cut}={n_probe}")
                    if not dry:
                        cur.execute("BEGIN IMMEDIATE")
                        cur.execute(
                            f"DELETE FROM playback_records WHERE id IN "
                            f"(SELECT id FROM playback_records WHERE {probe_where} LIMIT 200000)",
                            probe_params,
                        )
                        con.commit()
                    total_touched += n_probe
            n = cur.execute(
                "SELECT COUNT(*) FROM playback_records WHERE date(created_at) < ?",
                (play_cut,),
            ).fetchone()[0]
            if n:
                report.append(f"playback_records<{play_cut}={n}")
                if not dry:
                    cur.execute("BEGIN IMMEDIATE")
                    cur.execute(
                        "DELETE FROM playback_records "
                        "WHERE id IN (SELECT id FROM playback_records WHERE date(created_at) < ? LIMIT 200000)",
                        (play_cut,),
                    )
                    con.commit()
                total_touched += n

        # 8) disabled tasks >30d: slim bloated transferred_history_json (preserves task row & edition_key dedup)
        if table_exists(cur, "tasks"):
            t_cols = {r[1] for r in cur.execute("PRAGMA table_info(tasks)")}
            if {"enabled", "updated_at", "transferred_history_json"} <= t_cols:
                dis_cut = (today - datetime.timedelta(days=DISABLED_HISTORY_KEEP_DAYS)).isoformat()
                n_hist = cur.execute(
                    "SELECT COUNT(*) FROM tasks WHERE enabled=0 AND date(updated_at) < ? "
                    "AND length(COALESCE(transferred_history_json, '')) > 1024",
                    (dis_cut,),
                ).fetchone()[0]
                if n_hist:
                    report.append(f"disabled_task_history<{dis_cut}={n_hist}")
                    if not dry:
                        cur.execute("BEGIN IMMEDIATE")
                        cur.execute(
                            "UPDATE tasks SET transferred_history_json='[]' "
                            "WHERE enabled=0 AND date(updated_at) < ? "
                            "AND length(COALESCE(transferred_history_json, '')) > 1024",
                            (dis_cut,),
                        )
                        con.commit()
                    total_touched += n_hist

        if not dry:
            page_cnt = cur.execute("PRAGMA page_count").fetchone()[0] or 1
            free_cnt = cur.execute("PRAGMA freelist_count").fetchone()[0] or 0
            free_ratio = free_cnt / float(page_cnt)
            need_vac = force_vac or (total_touched >= VACUUM_ROW_THRESHOLD) or (free_ratio >= 0.15 and page_cnt > VACUUM_MIN_PAGES)
            if need_vac and _vacuum_is_safe(size_before):
                try:
                    con.isolation_level = None
                    log("vacuum start (touched=%d, free_ratio=%.1f%%, size=%.1fMB)" % (
                        total_touched, free_ratio * 100.0, size_before / 1048576.0))
                    cur.execute("VACUUM")
                    cur.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                    log("vacuum done, size now %.1fMB" % (os.path.getsize(DB) / 1048576.0))
                except sqlite3.DatabaseError as e:
                    log("vacuum skipped: %s %s" % (type(e).__name__, str(e)[:120]))
            else:
                try:
                    cur.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                except sqlite3.DatabaseError:
                    pass
    except sqlite3.DatabaseError as e:
        log("DB ERROR %s: %s" % (type(e).__name__, str(e)[:160]))
        try:
            con.rollback()
        except Exception:
            pass
        con.close()
        return 1

    con.close()
    size_after = os.path.getsize(DB)
    log("%sdone touched=%d size %.1fMB -> %.1fMB | %s" % (
        tag, total_touched,
        size_before / 1048576.0, size_after / 1048576.0,
        "; ".join(report) if report else "nothing to prune"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
