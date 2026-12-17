#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ft_media_cleaner.py —— 影院库纯净度清道夫与长期断更僵尸任务休眠器 (BLIND-04, 2026-11-18)

治理范围：
1. 自动扫描并清理混入 `/家庭影院/` 的分卷压缩包（.7z.001 / .rar / .zip）、安装包（.apk / .exe）、
   纯引流广告假视频（文件名含 扫码进群 / 防失联 / 关注公众号，或 <2MB 极小广告贴片）及非影院音频垃圾（.mp3 / .flac）；
2. 自动休眠“创建超过 75 天、近 75 天 0 成功转存、且云端目录为空（0 视频文件）”的彻底死壳任务，释放每 10m 轮询配额。
"""
import datetime
import os
import re
import sqlite3
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from lib.ft_common import (
    CasxClient,
    DB_PATH,
    DEFAULT_MEDIA_GUARD_PATTERN,
    OpenListClient,
    PROJ,
    atomic_write_json,
)

from ft_completed_scan import fresh_tree_files

REPORT = os.path.join(PROJ, "_fill", "media_cleaner_report.json")
LOG = os.path.join(PROJ, "_fill", "media_cleaner.log")

JUNK_EXT_RE = re.compile(r"\.(?:7z(?:\.\d+)?|rar|zip|apk|exe|dmg|epub|mobi|torrent|mp3|flac|wav|m4a)$", re.I)
AD_NAME_RE = re.compile(r"扫码进群|防失联|关注公众号|引流|免费领|资源防丢|在线文档地址[,，]日更资源", re.I)
TINY_VID_RE = re.compile(r"\.(?:mp4|mkv|ts|avi|mov|flv)$", re.I)


def log(m):
    line = f"[{datetime.datetime.now().strftime('%F %T')}] {m}"
    print(line, flush=True)
    try:
        os.makedirs(os.path.dirname(LOG), exist_ok=True)
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def confirmed_empty_tree(ol, savepath):
    """Unknown, failed, partial and nested-file trees are never empty."""
    if not isinstance(savepath, str) or not savepath.startswith("/家庭影院/"):
        return False
    try:
        return not fresh_tree_files(ol, "/139" + savepath.rstrip("/"))
    except Exception:
        return False


from lib.ft_safety import serialized_main

@serialized_main
def main():
    apply = "--apply" in sys.argv
    ol = OpenListClient()
    casx = CasxClient()

    con = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=25)
    con.row_factory = sqlite3.Row

    junk_files = []
    dir_file_counts = {}
    for r in con.execute(
        "SELECT full_path, name, size FROM drive_account_lsdir_cache WHERE is_dir=0 AND full_path LIKE '/家庭影院/%'"
    ):
        fp = r["full_path"] or ""
        nm = r["name"] or ""
        sz = int(r["size"] or 0)
        parent = fp.rsplit("/", 1)[0]
        dir_file_counts[parent] = dir_file_counts.get(parent, 0) + 1

        reason = None
        if JUNK_EXT_RE.search(nm):
            reason = "archive_or_audio_ext"
        elif AD_NAME_RE.search(nm):
            reason = "ad_filename"
        elif TINY_VID_RE.search(nm) and 0 < sz < 512 * 1024:
            reason = "corrupt_sub512kb_video"

        if reason:
            junk_files.append({"dir": parent, "name": nm, "size": sz, "reason": reason})

    # 查找 >75 天创建、近 75 天 0 成功转存、且云端目录 0 文件的死壳任务
    zombie_tasks = []
    recent_ok = {
        row[0] for row in con.execute("""
            SELECT DISTINCT e.task_id
            FROM task_execution_files f
            JOIN task_executions e ON e.id = f.task_execution_id
            WHERE f.status = 'success' AND f.created_at >= datetime('now', 'localtime', '-75 day')
        """)
    }
    for r in con.execute("""
        SELECT id, taskname, savepath, created_at
        FROM tasks
        WHERE enabled = 1 AND created_at < datetime('now', 'localtime', '-75 day')
    """):
        tid = r["id"]
        sp = str(r["savepath"] or "").rstrip("/")
        if tid in recent_ok:
            continue
        if not any(parent == sp or parent.startswith(sp + "/") for parent in dir_file_counts):
            zombie_tasks.append({"id": tid, "name": r["taskname"], "savepath": sp, "created_at": r["created_at"]})

    # 查找所有启用中且未设任何过滤门禁（pattern 与 replace 均为空）的存量裸奔任务，统一补齐 [.] 安全媒体防护网
    unprotected_tasks = [
        {"id": row["id"], "name": row["taskname"]}
        for row in con.execute("""
            SELECT id, taskname FROM tasks
            WHERE enabled = 1
              AND (pattern IS NULL OR trim(pattern) = '' OR pattern LIKE '^(?i)%')
              AND (replace IS NULL OR trim(replace) = '')
        """)
    ]
    con.close()

    removed_cnt = 0
    hibernated_cnt = 0
    guarded_cnt = 0
    if apply:
        by_dir = {}
        for jf in junk_files:
            by_dir.setdefault("/139" + jf["dir"], []).append(jf["name"])
        removed_entries = []
        for cdir, names in by_dir.items():
            res = ol.request("POST", "/api/fs/remove", {"dir": cdir, "names": names})
            if res.get("code") == 200:
                removed_cnt += len(names)
                removed_entries.extend((cdir, nm) for nm in names)
                log(f"已清理非影视/引流垃圾 {cdir}: {names[:3]}")
        if removed_entries:
            try:
                from lib.ft_guards import purge_lsdir_cache_entries
                purged = purge_lsdir_cache_entries(removed_entries, db_path=DB_PATH)
                if purged:
                    log(f"已精准清理垃圾文件 lsdir_cache 残留行: {purged}")
            except Exception as e:
                log(f"垃圾文件 lsdir_cache 精准清理异常: {type(e).__name__}")
        for zt in zombie_tasks:
            status, live = casx.request("GET", f"/tasks/{zt['id']}")
            if (status != 200 or not isinstance(live, dict) or not live.get("enabled")
                    or any(live.get(k) != zt[v] for k, v in (("savepath", "savepath"), ("taskname", "name"), ("created_at", "created_at")))
                    or not confirmed_empty_tree(ol, zt["savepath"])):
                continue
            # Workers may have transferred files since the initial DB snapshot.
            with sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True) as recent_con:
                has_recent = recent_con.execute("""SELECT 1 FROM task_execution_files f
                    JOIN task_executions e ON e.id=f.task_execution_id
                    WHERE e.task_id=? AND f.status='success'
                    AND f.created_at >= datetime('now','localtime','-75 day') LIMIT 1""",
                    (zt["id"],)).fetchone()
            if has_recent:
                continue
            st_code, _ = casx.request("PATCH", f"/tasks/{zt['id']}/status", {"enabled": False})
            if 200 <= st_code < 300:
                hibernated_cnt += 1
                log(f"已休眠 >75d 空目录僵尸任务 #{zt['id']} {zt['name'][:36]}")
        for ut in unprotected_tasks:
            st_code, _ = casx.request("PATCH", f"/tasks/{ut['id']}", {"pattern": DEFAULT_MEDIA_GUARD_PATTERN})
            if 200 <= st_code < 300:
                guarded_cnt += 1
        if guarded_cnt:
            log(f"已为 {guarded_cnt} 个存量无门禁启用任务自动补齐防音频/防压缩包/防广告过滤门禁")

    report = {
        "ts": datetime.datetime.now().isoformat(timespec="seconds"),
        "apply": apply,
        "junk_found": len(junk_files),
        "junk_removed": removed_cnt,
        "junk_bytes": sum(x["size"] for x in junk_files),
        "junk_items": junk_files[:50],
        "zombie_found": len(zombie_tasks),
        "zombie_hibernated": hibernated_cnt,
        "zombie_tasks": zombie_tasks[:50],
    }
    atomic_write_json(REPORT, report)
    log(f"media_cleaner 完成: 垃圾文件 检出={len(junk_files)}/清理={removed_cnt}, 死壳任务 检出={len(zombie_tasks)}/休眠={hibernated_cnt}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
