#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ft_completed_scan.py —— 已完结任务自动归档（停用），降低 139 轮转压力

背景：CASX 每 2 小时把**全部启用任务**轮转一遍（本库 1300+ 任务），大量"完结"
剧集仍在空转（每天数万次 skipped_existing 检查、43 万行日志）。停用它们不影响
播放（内容已在库），需要时一条 PATCH 即可恢复。

判定（全部满足才停用）：
  1) 任务名含完结信号：完结 / 集全 / 全集 / 全N集 / N集全
  2) 近 N 天（默认 7）内该任务没有任何 transferred>0 的执行
  3) 视频按季逐集覆盖明确总集数，停用前完整新鲜递归复核（电影至少1个视频）
  4) 不在保护名单（连载中关键词 / 用户白名单 yeargate_whitelist.txt）

用法:
  python3 scripts/ft_completed_scan.py [--apply] [--days 7]
输出:
  _fill/completed_report.json, 日志 _fill/completed.log
"""
import json, os, re, sqlite3, sys, time, urllib.parse, urllib.request

PROJ = os.environ.get("FT_BASE_DIR") or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from lib.ft_common import core_name, ep_of, season_of, VIDEO_EXTS, OpenListClient
from lib.ft_listing import list_directory_complete
from lib.ft_episode_identity import episode_present
from lib.ft_env import casx_api_url as _env_casx_api_url
BASE = _env_casx_api_url()
OUT = PROJ + "/_fill/completed_report.json"
LOG = PROJ + "/_fill/completed.log"
KEEP = ("更新", "更至", "连载", "年番", "未完", "未完结", "待续", "点映")

def fresh_tree_files(client, cloud_dir, timeout=90):
    """Bounded fresh, complete recursive evidence; any unknown child aborts."""
    deadline = time.monotonic() + timeout
    pending, seen, files = [cloud_dir.rstrip("/")], set(), []
    while pending:
        directory = pending.pop()
        if directory in seen or len(seen) >= 1000:
            raise ValueError("recursive listing safety bound")
        seen.add(directory)
        for item in list_directory_complete(client, directory,
                timeout=max(0, deadline - time.monotonic()), refresh=True):
            path = directory + "/" + item["name"]
            if item["is_dir"]:
                pending.append(path)
            else:
                files.append(dict(item, full_path=path))
                if len(files) > 100000:
                    raise ValueError("recursive file safety bound")
    return files


def complete_coverage(files, task, need, is_movie=False):
    videos = [f for f in files if str(f.get("name") or "").lower().endswith(VIDEO_EXTS)]
    if is_movie:
        return bool(videos)
    if not need or need < 1:
        return False  # an unnumbered completion label cannot prove a series complete
    target = season_of(task.get("taskname") or "", task.get("savepath") or "")
    pairs = {(season_of(f["name"], f.get("full_path") or ""), ep_of(f["name"]))
             for f in videos if ep_of(f["name"]) is not None}
    seasons = {season for season, _ in pairs if season is not None}
    return all(episode_present(target, ep, pairs, seasons) for ep in range(1, need + 1))


def recheck_completion(candidate, client, ol, days):
    """Re-read the task, live files and recent successes immediately before stop."""
    status, live = client.request("GET", "/tasks/%d" % candidate["id"], timeout=30)
    baseline = candidate["baseline"]
    if status != 200 or not isinstance(live, dict) or not live.get("enabled"):
        return False
    if any(field not in live or live[field] != baseline[field] for field in baseline):
        return False
    sp = live["savepath"].rstrip("/")
    try:
        files = fresh_tree_files(ol, "/139" + sp)
        if not complete_coverage(files, live, candidate["need"], candidate["is_movie"]):
            return False
        with sqlite3.connect("file:%s?mode=ro" % (PROJ + "/data/app.db"), uri=True) as con:
            recent = con.execute("""SELECT 1 FROM task_executions e
                JOIN task_execution_files f ON f.task_execution_id=e.id
                WHERE e.task_id=? AND f.status='success'
                AND e.started_at >= datetime('now','localtime', ?) LIMIT 1""",
                (candidate["id"], "-%d day" % (1 if candidate["is_movie"] else days))).fetchone()
        return recent is None
    except Exception:
        return False


def log(m):
    line = "[%s] %s" % (time.strftime("%F %T"), m)
    print(line, flush=True)
    try:
        with open(LOG, "a", encoding="utf-8") as _lf:
            _lf.write(line + "\n")
    except Exception:
        pass

def api(method, path, body=None, token=None):
    h = {}
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        h["Content-Type"] = "application/json"
    if token:
        h["Authorization"] = "Bearer " + token
    r = urllib.request.Request(BASE + path, data=data, headers=h, method=method)
    try:
        with urllib.request.urlopen(r, timeout=60) as x:
            return x.status, x.read().decode()
    except Exception as e:
        return getattr(e, "code", 0), str(e)

from lib.ft_safety import serialized_main

@serialized_main
def main():
    apply = "--apply" in sys.argv
    days = int(sys.argv[sys.argv.index("--days") + 1]) if "--days" in sys.argv else 14

    con = sqlite3.connect("file:%s?mode=ro" % (PROJ + "/data/app.db"), uri=True, timeout=30)
    con.row_factory = sqlite3.Row
    cur = con.cursor()
    tasks = [dict(r) for r in cur.execute(
        "SELECT id,taskname,savepath,enabled,shareurl FROM tasks WHERE enabled=1")]
    # 近 N 天及近 1 天是否有实际转存
    moved = {}
    for r in cur.execute("""
        SELECT e.task_id tid, SUM(CASE WHEN f.status='success' THEN 1 ELSE 0 END) n
        FROM task_executions e LEFT JOIN task_execution_files f ON f.task_execution_id=e.id
        -- CASX writes local timestamps; SQLite's bare `now` is UTC.
        WHERE e.started_at >= datetime('now', 'localtime', ?) GROUP BY e.task_id""", ("-%d day" % days,)):
        moved[r["tid"]] = r["n"] or 0
    moved_1d = {}
    for r in cur.execute("""
        SELECT e.task_id tid, SUM(CASE WHEN f.status='success' THEN 1 ELSE 0 END) n
        FROM task_executions e LEFT JOIN task_execution_files f ON f.task_execution_id=e.id
        WHERE e.started_at >= datetime('now', 'localtime', '-1 day') GROUP BY e.task_id"""):
        moved_1d[r["tid"]] = r["n"] or 0
    cached_files = [dict(r) for r in cur.execute(
        "SELECT full_path, name FROM drive_account_lsdir_cache WHERE is_dir=0")]
    con.close()

    ended_official = {}
    lo_path = PROJ + "/_fill/lag_official.json"
    if os.path.exists(lo_path):
        try:
            with open(lo_path, encoding="utf-8") as _lof:
                lo_items = (json.load(_lof) or {}).get("items") or {}
            if isinstance(lo_items, dict):
                for _k, _v in lo_items.items():
                    if isinstance(_v, dict) and _v.get("status") in ("Ended", "Canceled") and int(_v.get("official_ep") or 0) > 0:
                        for _ks in (_k, _v.get("title")):
                            _cn = core_name(_ks)
                            if _cn:
                                ended_official[_cn] = int(_v["official_ep"])
        except Exception:
            pass

    wl = []
    try:
        with open(PROJ + "/_fill/yeargate_whitelist.txt", encoding="utf-8") as _wlf:
            for ln in _wlf:
                ln = ln.strip()
                if ln and not ln.startswith("#"):
                    wl.append(ln)
    except Exception:
        pass

    cands, skipped = [], []
    for t in tasks:
        name = t["taskname"] or ""
        sp = (t["savepath"] or "").rstrip("/")
        is_single_movie = (
            sp.startswith("/家庭影院/电影/")
            and not re.search(r"合集|陆续|更新|更至|连载|全\s*\d+\s*[季部]|第\s*[一二三四五六七八九十\d]+\s*季", name + " " + sp.rsplit("/", 1)[-1])
        )
        cn_task = core_name(sp.rsplit("/", 1)[-1]) or core_name(name)
        off_ended_ep = ended_official.get(cn_task)
        sig = bool(re.search(r"完结|集全|全集|全\s*\d+\s*集|\d+\s*集全", name)) or is_single_movie or bool(off_ended_ep)
        if not sig:
            continue
        if any(w in name for w in wl):
            skipped.append({"id": t["id"], "why": "白名单", "name": name[:40]})
            continue
        # 「更新至N集 完结」会被 KEEP 里的"更新"误挡成连载：
        # 带"完结"且有明确集数时仍按完结处理（后文 lib>=need 数量闸门兜底）
        done_with_update = ("完结" in name) and bool(re.search(r"\d{1,4}\s*集", name))
        if any(k in name for k in KEEP) and not done_with_update and not off_ended_ep:
            skipped.append({"id": t["id"], "why": "连载/白名单", "name": name[:40]})
            continue
        if is_single_movie:
            if moved_1d.get(t["id"], 0) > 0:
                skipped.append({"id": t["id"], "why": "近1天仍有转存(电影)", "name": name[:40]})
                continue
        elif moved.get(t["id"], 0) > 0:
            skipped.append({"id": t["id"], "why": "近%d天仍有转存" % days, "name": name[:40]})
            continue
        files = [f for f in cached_files if any(
            (f.get("full_path") or "").startswith(root + "/")
            for root in {sp, "/家庭影院" + sp} if root)]
        want = re.search(r"(\d{1,4})\s*集", name)
        need = max(int(want.group(1)) if want else 0, off_ended_ep or 0, 1 if is_single_movie else 0)
        if not complete_coverage(files, t, need, is_single_movie):
            skipped.append({"id": t["id"], "why": "视频逐集覆盖不足或季号不确定", "name": name[:40]})
            continue
        n = sum(str(f.get("name") or "").lower().endswith(VIDEO_EXTS) for f in files)
        cands.append({"id": t["id"], "name": name[:60], "files": n, "need": need,
                      "savepath": sp, "is_movie": is_single_movie,
                      "baseline": {k: t[k] for k in ("taskname", "savepath", "shareurl")}})

    applied = []
    if apply and cands:
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        from lib.ft_common import CasxClient as _CasxClient
        _cli = _CasxClient()
        _ol = OpenListClient()
        for c in cands:
            if not recheck_completion(c, _cli, _ol, days):
                c["status"] = "live_recheck_failed"
                continue
            st, _ = _cli.request("PATCH", "/tasks/%d/status" % c["id"], {"enabled": False}, timeout=60)
            c["status"] = st
            if 200 <= st < 300:
                applied.append(c["id"])
            log("停用 #%s %s（%d 文件）-> %s" % (c["id"], c["name"][:36], c["files"], st))

    for c in cands:
        c.pop("baseline", None)  # report must not expose share URLs
    with open(OUT, "w", encoding="utf-8") as _of:
        json.dump({"ts": time.strftime("%FT%T"), "days": days, "candidates": cands,
                   "skipped": skipped, "applied": applied}, _of, ensure_ascii=False, indent=1)
    log("completed_scan: 候选 %d / 跳过 %d / 已停用 %d%s（报告 %s）"
        % (len(cands), len(skipped), len(applied), " [dry]" if not apply else "", OUT))
    return 0

if __name__ == "__main__":
    sys.exit(main())
