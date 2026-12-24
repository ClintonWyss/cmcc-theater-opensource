#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""综艺闸门 ft_varietygate.py（2026-10-17 用户策略：不再保存综艺）

判定（任一命中即为综艺）：
  1) 标题/路径含明确综艺词：综艺 / 真人秀 / 脱口秀 / 选秀 / 韩综 / 音综
  2) 文件名或任务名含「第N期」「期上/期下」——剧集用「集/话」，综艺才用「期」
  3) 命中常见综艺节目名清单（SHOWS）
  4) 用户白名单 `_fill/variety_whitelist.txt` 可豁免（整行）

用法：
  python3 scripts/ft_varietygate.py --audit --days 7 [--dry]   # 巡检近 N 天新建任务并停用
  python3 scripts/ft_varietygate.py --audit --minutes 45       # 后置闸门（watchdog 每 15 分钟）
  python3 scripts/ft_varietygate.py --list                     # 列出库里疑似综艺目录与体积
"""
import argparse
import datetime
import fcntl
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

if os.path.dirname(os.path.abspath(__file__)) not in sys.path:
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from lib.ft_env import casx_api_url as _env_casx_api_url  # noqa: E402

PROJ = os.environ.get("FT_BASE_DIR") or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BASE = _env_casx_api_url()
DB = PROJ + "/data/app.db"
LOG = PROJ + "/_fill/varietygate.log"
WHITELIST = PROJ + "/_fill/variety_whitelist.txt"

PAT = re.compile(r"综艺|真人秀|脱口秀|选秀|韩综|音综|观察类|恋爱综艺")
EPISODE = re.compile(r"第\s*\d{1,3}\s*期|期[上下]\b|\d{4}[-.]\d{1,2}[-.]\d{1,2}.*期")
SHOWS = (
    "快乐大本营", "天天向上", "奔跑吧", "极限挑战", "向往的生活", "现在就出发", "开始推理吧",
    "种地吧", "乘风破浪", "披荆斩棘", "王牌对王牌", "我们的歌", "蒙面唱将", "脱口秀大会",
    "喜人奇妙夜", "一年一度喜剧大赛", "明星大侦探", "大侦探", "密室大逃脱", "中餐厅",
    "花儿与少年", "心动的信号", "怦然心动", "再见爱人", "妻子的浪漫旅行", "你好星期六",
    "单身即地狱", "换乘恋爱", "认识的哥哥", "Running Man", "奔跑吧兄弟", "歌手2024",
    "歌手2025", "歌手2026", "我是歌手", "中国好声音", "爸爸去哪儿", "极限男人帮",
)


def log(msg):
    line = "[%s] %s" % (datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), msg)
    try:
        with open(LOG, "a") as f:
            f.write(line + "\n")
    except Exception:
        pass
    print(line, flush=True)


def load_whitelist():
    out = []
    try:
        for ln in open(WHITELIST, encoding="utf-8"):
            ln = ln.strip()
            if ln and not ln.startswith("#"):
                out.append(ln)
    except Exception:
        pass
    return out


def is_variety(text, wl=None):
    """返回 (bool, 命中原因)。wl: 白名单关键词列表。"""
    t = str(text or "")
    if not t:
        return False, ""
    if wl and any(w in t for w in wl):
        return False, "whitelist"
    m = PAT.search(t)
    if m:
        return True, m.group(0)
    for s in SHOWS:
        if s in t:
            return True, s
    m = EPISODE.search(t)
    if m:
        return True, "期次命名"
    try:
        from lib.ft_content_filter import evaluate_content as _eval_cf
        blocked, cf_reason = _eval_cf(title=t, note=t)
        if blocked:
            return True, cf_reason
    except Exception:
        pass
    return False, ""


sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from lib.ft_common import CasxClient as _CasxClient
_VG_CASX = _CasxClient()


def casx_login():
    return _VG_CASX._token or _VG_CASX.login()


def patch_status(tid, enabled, token=None):
    code, _ = _VG_CASX.request("PATCH", "/tasks/%d/status" % tid, {"enabled": enabled}, timeout=60)
    return code


def q_tasks(where, args=()):
    con = sqlite3.connect("file:%s?mode=ro" % DB, uri=True, timeout=30)
    con.row_factory = sqlite3.Row
    rows = [dict(r) for r in con.execute(
        "SELECT id,taskname,savepath,enabled,created_at FROM tasks WHERE " + where, args)]
    con.close()
    return rows


def list_library():
    con = sqlite3.connect("file:%s?mode=ro" % DB, uri=True, timeout=30)
    con.row_factory = sqlite3.Row
    agg = {}
    for f in con.execute("SELECT full_path, name, size FROM drive_account_lsdir_cache WHERE is_dir=0"):
        p = (f["full_path"] or "").lstrip("/")
        hit, why = is_variety(p)
        if not hit:
            continue
        parts = p.split("/")
        key = "/".join(parts[:3]) if len(parts) >= 3 else p
        a = agg.setdefault(key, {"n": 0, "gb": 0.0, "why": why})
        a["n"] += 1
        a["gb"] += (f["size"] or 0) / 1e9
    con.close()
    for k, v in sorted(agg.items(), key=lambda x: -x[1]["gb"]):
        print("%8.1f GB / %3d 文件 | %s | 命中=%s" % (v["gb"], v["n"], k, v["why"]))
    print("合计 %.1f GB / %d 个目录" % (sum(v["gb"] for v in agg.values()), len(agg)))


def audit(days=None, minutes=None, dry=False):
    wl = load_whitelist()
    if minutes:
        since = "datetime('now','localtime','-%d minute')" % minutes
    else:
        since = "datetime('now','localtime','-%d day')" % (days or 7)
    rows = q_tasks("created_at >= " + since + " AND enabled=1")
    hits = []
    for r in rows:
        hit, why = is_variety((r["taskname"] or "") + " " + (r["savepath"] or ""), wl)
        if hit:
            hits.append((r, why))
    if not hits:
        log("varietygate: 近%s新任务 %d 个，命中 0" % ((" %d 分钟" % minutes) if minutes else (" %d 天" % (days or 7)), len(rows)))
        return 0
    log("varietygate: 命中 %d 个综艺任务%s" % (len(hits), " [dry]" if dry else ""))
    if dry:
        for r, why in hits:
            log("  [dry] #%s %s（%s）" % (r["id"], r["taskname"][:56], why))
        return 0
    tok = casx_login()
    ok = fail = 0
    for r, why in hits:
        code = patch_status(r["id"], False, tok)
        if code == 200:
            ok += 1
            log("  停用 #%s %s（%s）" % (r["id"], r["taskname"][:50], why))
        else:
            fail += 1
            log("  停用失败 #%s code=%s" % (r["id"], code))
    if ok > 0 and not dry:
        try:
            subprocess.run(
                [sys.executable, os.path.join(PROJ, "scripts", "ft_workflow_sync.py"), "--force"],
                cwd=PROJ, timeout=60, capture_output=True,
            )
        except Exception as _e:
            log("联动 workflow_sync 异常: %s" % type(_e).__name__)
    log("varietygate 完成: 停用 %d / 失败 %d" % (ok, fail))
    return 0


from lib.ft_safety import SharedLockBusy, acquire_shared_lock, serialized_main

@serialized_main
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--audit", action="store_true")
    ap.add_argument("--days", type=int, default=7)
    ap.add_argument("--minutes", type=int)
    ap.add_argument("--dry", action="store_true")
    ap.add_argument("--list", action="store_true")
    a = ap.parse_args()
    if a.list:
        list_library()
        return 0
    os.makedirs(os.path.dirname(LOG), exist_ok=True)
    lock_cm = acquire_shared_lock("ft_varietygate.lock", timeout=0)
    try:
        lock_cm.__enter__()
    except (SharedLockBusy, OSError):
        print("已有 varietygate 实例在运行")
        return 0
    try:
        return audit(days=a.days, minutes=a.minutes, dry=a.dry)
    finally:
        lock_cm.__exit__(None, None, None)


if __name__ == "__main__":
    sys.exit(main())
