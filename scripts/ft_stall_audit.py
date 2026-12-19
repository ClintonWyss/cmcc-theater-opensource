#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""外部源停滞巡检（stall audit v2）：官方已播核验 + 中间缺集检测 + 自动换源复活池。

覆盖：
  - enabled 追更任务；
  - 系统自动停用/停滞（watch_state exhausted、永久失效外链、auto 观察）且非人工弃追的任务。
严格排除 `_fill/task_lifecycle.json` 中标记为 manual_abandoned 的任务（永久静默）。

每部候选：
  1. 用 TMDB 实时已播集数（按季 air_date <= 今天）核验官方进度；
  2. 检查云盘 1..official_ep 的断档缺集（不只看最大集数）；
  3. TMDB Ended 且云盘完整 -> 写入 `_fill/stall_archive.json`，不再巡检；
  4. 仍缺集/滞后 -> confirmed_true_gap，交给 ft_stall_remediate 自动换源/夜间中转。

结果写 `_fill/stall_audit.json`；有发现返回 rc=2，无发现 0，异常 1。
自动介入仅在生产 ft_job 包装（FT_JOB_NAME=stall_audit）或显式 --auto-remediate 时执行。
"""
import argparse
import collections
import json
import os
import re
import sqlite3
import sys
import time
import unicodedata
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed

PROJ = os.environ.get("FT_BASE_DIR") or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB_PATH = os.path.join(PROJ, "data", "app.db")
OUT = os.path.join(PROJ, "_fill", "stall_audit.json")
LOG = os.path.join(PROJ, "_fill", "stall_audit.log")
LIFECYCLE_PATH = os.path.join(PROJ, "_fill", "task_lifecycle.json")
ARCHIVE_PATH = os.path.join(PROJ, "_fill", "stall_archive.json")
WATCH_STATE = os.path.join(PROJ, "watch_state.json")
PAUSED_OBSERVE = os.path.join(PROJ, "_fill", "watchdog_paused_observe.json")
sys.path.insert(0, os.path.join(PROJ, "scripts"))
from lib.ft_common import atomic_write_json, core_name, ep_of, extract_share_id, is_permanent_ban_text  # noqa: E402
from lib.ft_env import pansou_url as _env_pansou_url  # noqa: E402

PANSOU = _env_pansou_url() + "/api/search?kw="
from lib.ft_episode_naming import is_canonical_episode_name  # noqa: E402
from lib.ft_mount_gate import count_main_episodes, is_special_or_extra  # noqa: E402
from lib.ft_stall_official import (  # noqa: E402
    classify_stall_gap,
    fetch_tmdb_official,
    load_official_items,
    lookup_official,
    update_lag_official,
)

BAD = re.compile(r"(有声|广播剧|动态漫画|漫画|小说|电子书|综艺|短剧|预告|花絮|解说|reaction|盘点|单口|团综)")
RES = {"480", "576", "720", "1080", "2160", "2026", "2025", "2024", "2023", "2022"}
NOTE_PATS = [
    r"(?:更新至|更至|更新|更)\s*第?\s*(?:EP|E)?\s*(\d{1,4})\s*[集话期]?",
    r"第\s*1\s*[–\-~到至]\s*(\d{1,4})\s*[集话]",
    r"\bS\d{1,2}E(\d{1,4})\b",
    r"(\d{1,4})\s*集全",
    r"(?:全|共|全集)\s*(\d{1,4})\s*集",
    r"\bEP\s*(\d{1,4})\b",
]
CN_NUM = {"一": "1", "二": "2", "三": "3", "四": "4", "五": "5", "六": "6", "七": "7", "八": "8", "九": "9", "十": "10"}


def log(msg):
    line = "[%s] %s" % (time.strftime("%F %T"), msg)
    print(line, flush=True)
    try:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def _load_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError, TypeError):
        return default


_TMDB_HELPER = None
_TMDB_ID_CACHE = {}


def lookup_tmdb_id_by_core(core):
    """Best-effort TMDB tv id lookup for legacy tasks without tmdb_id (cached)."""
    if not core:
        return None
    if core in _TMDB_ID_CACHE:
        return _TMDB_ID_CACHE[core]
    try:
        global _TMDB_HELPER
        if _TMDB_HELPER is None:
            from lib.ft_tmdb import TMDBHelper
            _TMDB_HELPER = TMDBHelper()
        info = _TMDB_HELPER.lookup(str(core), prefer_type="tv", ttl_hours=24)
        tid = (info or {}).get("tmdb_id") if isinstance(info, dict) else None
    except Exception:
        tid = None
    _TMDB_ID_CACHE[core] = tid
    return tid


def _manual_ids(lifecycle) -> set[int]:
    out = set()
    d = lifecycle.get("manual_abandoned") if isinstance(lifecycle, dict) else None
    if isinstance(d, dict):
        vals = list(d.keys())
    elif isinstance(d, list):
        vals = d
    else:
        vals = []
    for v in vals:
        try:
            out.add(int(v if not isinstance(v, dict) else v.get("task_id") or v.get("id")))
        except (TypeError, ValueError):
            pass
    return out


def _norm(s):
    return re.sub(r"[^0-9A-Za-z\u4e00-\u9fff]", "", unicodedata.normalize("NFKC", str(s or ""))).lower()


def note_title_ok(note, core):
    line = str(note or "").splitlines()[0]
    s = unicodedata.normalize("NFKC", line).strip()
    for _ in range(5):
        before = s
        s = re.sub(r"^\s*(?:[\[【（(][^\]】）)]{0,20}[\]】）)]\s*)+", "", s)
        s = re.sub(r"^\s*(?:[📺🗄🎬▶📌🔥✨💡⭐🔗🎭]|[^\w\u4e00-\u9fff])+\s*", "", s)
        s = re.sub(r"^\s*(?:剧集|名称|资源名称|片名|标题|动漫|国漫|国剧|电视剧|美剧|日剧|韩剧|港剧|电影)\s*[:：|｜]?\s*", "", s)
        if s == before:
            break
    return bool(core) and _norm(s).startswith(_norm(core))


def season_of_text(text):
    m = re.search(r"第\s*([一二三四五六七八九十]|\d{1,2})\s*季", str(text or ""))
    if m:
        v = m.group(1)
        return CN_NUM.get(v, v if v.isdigit() else None)
    m = re.search(r"(?:^|[^0-9A-Za-z])S0*(\d{1,2})(?:E\d|\b)", str(text or ""), re.I)
    if m:
        return str(int(m.group(1)))
    return None


def note_claim(note, core, folder_season=None, folder_year=None, folder_is_tv=False):
    note = str(note or "")
    if BAD.search(note) or not note_title_ok(note, core):
        return None
    if folder_is_tv and re.search(r"(日漫|国漫|动漫)", note):
        return None
    ns = season_of_text(note)
    if folder_season and ns and ns != folder_season:
        return None
    if folder_season and int(folder_season) >= 2 and ns is None and re.search(r"(全集|合集|1\s*[–\-~到至]\s*\d{3,4}|全\s*\d{3,4}\s*集)", note):
        return None
    if folder_season is None and ns and ns != "1":
        return None
    ym = re.search(r"(?:19|20)\d{2}", note)
    ny = int(ym.group()) if ym else None
    if folder_year and ny and abs(folder_year - ny) > 5:
        return None
    if folder_is_tv and folder_year and not ny and not re.search(r"第\s*[一二三四五六七八九十\d]+\s*季|\bS0*\d{1,2}E\d", note):
        return None
    mx = 0
    for p in NOTE_PATS:
        for m in re.finditer(p, note, re.I):
            v = int(m.group(1))
            if str(v) in RES or not 0 < v < 4000:
                continue
            mx = max(mx, v)
    return mx


def pansou_items(core, timeout=8):
    last = None
    for _attempt in range(2):
        try:
            req = urllib.request.Request(PANSOU + urllib.parse.quote(core), headers={"User-Agent": "CMCC-Theater-StallAudit/2.0"})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                d = json.loads(r.read().decode("utf-8", "replace"))
            out = []
            merged = ((d.get("data") or {}).get("merged_by_type") or {})
            for typ, lst in merged.items():
                for it in (lst or []):
                    out.append({"type": typ, "note": (it.get("note") or "") + " " + (it.get("title") or "")})
            return out, None
        except Exception as e:
            last = type(e).__name__
            time.sleep(0.4)
    return [], last


def scan_one(rec):
    items, err = pansou_items(rec["core"])
    rec["err"] = err
    mx, hits = 0, []
    for it in items:
        v = note_claim(it["note"], rec["core"], rec.get("folder_season"), rec.get("folder_year"),
                        rec.get("folder_is_tv", False))
        if not v:
            continue
        if v > mx:
            mx = v
        hits.append((v, it["note"][:90], it["type"]))
    hits.sort(reverse=True)
    rec["ext_max"] = mx
    rec["hits"] = [{"ep": v, "note": n, "type": t} for v, n, t in hits[:4]]
    return rec


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--quiet", action="store_true")
    ap.add_argument("--workers", type=int, default=3)
    ap.add_argument("--auto-remediate", action="store_true", help="explicitly enable controlled auto remediation")
    ap.add_argument("--no-auto-remediate", action="store_true", help="disable auto remediation even under FT_JOB_NAME=stall_audit")
    ap.add_argument("--remediate-max", type=int, default=2, help="max confirmed true gaps handled per audit cycle (bounded for cron timeout)")
    args = ap.parse_args(argv)
    started = time.time()
    if not os.path.exists(DB_PATH):
        log("DB missing")
        return 1
    con = sqlite3.connect("file:%s?mode=ro" % DB_PATH, uri=True, timeout=30)
    dirs = {}
    for fp, nm in con.execute("SELECT full_path, name FROM drive_account_lsdir_cache WHERE is_dir=0"):
        d = (fp or "").rsplit("/", 1)[0]
        if not (d.startswith("/家庭影院/电视剧/") or d.startswith("/家庭影院/动漫/")) or d.count("/") != 3:
            continue
        rec = dirs.setdefault(d, {"n": 0, "files": []})
        rec["n"] += 1
        rec["files"].append((fp, nm))
    invalid_urls = set()
    try:
        for (u, msg) in con.execute("SELECT shareurl, message FROM invalid_share_links"):
            if u and (not msg or is_permanent_ban_text(msg) or "失效" in str(msg) or "取消" in str(msg) or "不存在" in str(msg)):
                invalid_urls.add(str(u).strip())
    except Exception:
        pass
    task_rows = con.execute(
        "SELECT id, taskname, savepath, enabled, shareurl_ban, shareurl, pattern, task_type, "
        "transferred_progress_episode, tmdb_id, tmdb_media_type FROM tasks"
    ).fetchall()
    con.close()

    lifecycle = _load_json(LIFECYCLE_PATH, {})
    manual_ids = _manual_ids(lifecycle)
    if not os.path.exists(LIFECYCLE_PATH):
        manual_ids = {1422, 1437}  # bootstrap only when explicit registry is absent
    watch = _load_json(WATCH_STATE, {})
    pending_phase = {}
    watch_source_eps = {}
    if isinstance(watch, dict):
        for _sid, _st in watch.items():
            if isinstance(_st, dict):
                if isinstance(_st.get("source_episodes"), list):
                    try:
                        watch_source_eps[str(_sid)] = {int(x) for x in _st["source_episodes"] if str(x).isdigit()}
                    except Exception:
                        pass
                for _tid, _p in (_st.get("pending") or {}).items():
                    if isinstance(_p, dict):
                        try:
                            pending_phase[int(_tid)] = str(_p.get("phase") or "")
                        except (TypeError, ValueError):
                            pass
    paused_auto = set()
    po = _load_json(PAUSED_OBSERVE, {})
    if isinstance(po, dict):
        for k, v in (po.get("tasks") or {}).items():
            if isinstance(v, dict) and str(v.get("source") or "").startswith("unban_auto"):
                try:
                    paused_auto.add(int(k))
                except (TypeError, ValueError):
                    pass

    lifecycle_tasks = {}
    tasks = {}
    core_tmdb = {}
    for tid, tn, sp, en, ban, url, pat, typ, prog, tmdb_id, tmdb_mt in task_rows:
        sp = (sp or "").rstrip("/")
        if not (sp.startswith("/家庭影院/电视剧/") or sp.startswith("/家庭影院/动漫/")) or sp.count("/") != 3:
            continue
        _cn_task = core_name(sp.rsplit("/", 1)[-1])
        if tmdb_id and _cn_task:
            core_tmdb.setdefault(_cn_task, tmdb_id)
        u = str(url or "").strip()
        auto_stalled = False
        if tid not in manual_ids:
            if pending_phase.get(int(tid)) in ("exhausted", "review"):
                auto_stalled = True
            if (not en) and ((ban and is_permanent_ban_text(ban)) or u in invalid_urls or int(tid) in paused_auto):
                auto_stalled = True
        state = "manual_abandoned" if tid in manual_ids else (
            "auto_stalled" if auto_stalled else ("active" if en else "inactive_other"))
        lifecycle_tasks[str(tid)] = {
            "state": state,
            "taskname": tn,
            "savepath": sp,
            "enabled": bool(en),
            "stop_reason": "manual_abandoned" if state == "manual_abandoned" else (
                "auto_exhausted_or_dead_share" if state == "auto_stalled" else ("active" if en else "unknown_disabled")),
            "pending_phase": pending_phase.get(int(tid)),
            "share_ban": bool(ban),
            "invalid_link": u in invalid_urls,
        }
        tasks.setdefault(sp, []).append({
            "id": tid, "taskname": tn, "enabled": bool(en), "ban": ban, "pattern": pat,
            "type": typ, "progress": prog, "tmdb_id": tmdb_id, "tmdb_media_type": tmdb_mt,
            "lifecycle": state, "shareurl": u,
        })

    archive_doc = _load_json(ARCHIVE_PATH, {"schema": 1, "items": {}})
    archive_items = archive_doc.get("items") if isinstance(archive_doc, dict) else {}
    if not isinstance(archive_items, dict):
        archive_items = {}
    archived_keys = {str(k) for k in archive_items.keys()}

    official = {}
    off_path = os.path.join(PROJ, "_fill", "lag_official.json")
    try:
        official = load_official_items(PROJ, off_path)
    except Exception:
        official = {}

    # Build records for active + system auto-stalled tasks; manual abandoned and unknown
    # disabled tasks are deliberately excluded and remain permanently silent.
    recs = []
    for d in sorted(set(dirs.keys()) | set(tasks.keys())):
        ts = tasks.get(d) or []
        if not ts:
            continue
        states = {t.get("lifecycle") for t in ts}
        if "manual_abandoned" in states and not any(t.get("enabled") for t in ts):
            continue
        if not any(s in ("active", "auto_stalled") for s in states):
            continue
        r0 = dirs.get(d) or {"n": 0, "files": []}
        # Historical disabled dead tasks with no cloud files at all are not an
        # in-play blind spot; keep them out of the revival pool unless watchdog
        # explicitly recorded exhausted on them.
        if "active" not in states and r0.get("n", 0) == 0 and not any(pending_phase.get(int(t.get("id") or 0)) == "exhausted" for t in ts):
            continue
        stats = count_main_episodes(r0.get("files") or [], dir_hint=d)
        cloud_eps = set()
        noncanonical = []
        for fp, nm in r0.get("files") or []:
            if is_special_or_extra(nm, fp):
                continue
            e = ep_of(nm)
            if e and 1 <= e < 3000:
                cloud_eps.add(int(e))
                if not is_canonical_episode_name(d, nm):
                    noncanonical.append(nm)
        dn = d.rsplit("/", 1)[-1]
        cn = core_name(dn)
        if not cn or len(cn) < 2:
            continue
        off = lookup_official(cn, official) or {}
        ymm = re.search(r"\((20\d\d)\)", dn)
        tmdb_ids = [t.get("tmdb_id") for t in ts if t.get("tmdb_id")]
        task_share_ids = [extract_share_id(t.get("shareurl") or "") for t in ts if t.get("shareurl")]
        source_eps = set()
        for _sid in task_share_ids:
            if _sid and _sid in watch_source_eps:
                source_eps = watch_source_eps[_sid]
                break
        source_missing = []
        if source_eps and off.get("official_ep"):
            try:
                source_missing = [n for n in range(1, int(off["official_ep"]) + 1) if n not in source_eps]
            except Exception:
                source_missing = []
        recs.append({
            "dir": d, "core": cn, "cloud_max": stats["max_ep"], "cloud_n": r0.get("n", 0),
            "cloud_unique_eps": stats["unique_main_eps"], "cloud_seasons": stats["season_count"],
            "effective_cloud": stats["effective_cloud"], "excluded_specials": stats["excluded_specials"],
            "cloud_episodes": sorted(cloud_eps),
            "normalize_needed": bool(noncanonical),
            "noncanonical_count": len(noncanonical),
            "source_episodes": sorted(source_eps) if source_eps else None,
            "source_missing_episodes": source_missing,
            "enabled": any(t.get("enabled") for t in ts),
            "banned": any(t.get("ban") for t in ts),
            "pending_exhausted": any(pending_phase.get(int(t.get("id") or 0)) == "exhausted" for t in ts),
            "lifecycle": "auto_stalled" if ("auto_stalled" in states and "active" not in states) else ("active" if "active" in states else "auto_stalled"),
            "task_ids": [t["id"] for t in ts],
            "tmdb_id": rec_tmdb if (rec_tmdb := next((x for x in tmdb_ids if x), None)) else (core_tmdb.get(cn) or off.get("tmdb_id")),
            "status": off.get("status"), "official_ep": off.get("official_ep"),
            "off_updated": off.get("updated_at"),
            "official_source": "lag_official_cache" if off else "missing",
            "folder_season": season_of_text(dn),
            "folder_year": int(ymm.group(1)) if ymm else None,
            "folder_is_tv": True,
            "ext_max": 0, "hits": [], "err": None,
        })
    # Filter archived completed entries (unless a task was explicitly re-enabled).
    unarchived = []
    for r in recs:
        ak = "%s|%s" % (r["core"], r.get("tmdb_id") or "")
        if r["lifecycle"] != "active" and (ak in archived_keys or r["core"] in archived_keys):
            continue
        unarchived.append(r)
    recs = unarchived

    # Pre-pass TMDB live verification for auto-stalled pool. This identifies ended+complete
    # shows before any PanSou request (archives them; no longer patrolled).
    live_cache = {}
    live_updated = []
    for r in recs:
        if r["lifecycle"] != "auto_stalled" or not r.get("tmdb_id"):
            continue
        season_n = (int(r["folder_season"]) if str(r.get("folder_season") or "").isdigit() else 1)
        live = fetch_tmdb_official(r["tmdb_id"], season_n)
        if live:
            live_cache[(r["core"], r["tmdb_id"], season_n)] = live
            r["official_ep"] = live["official_ep"]
            r["status"] = live.get("status")
            r["official_source"] = "tmdb_live"
            r["official_verified_live"] = True
            r["official_status"] = live.get("status")
            r["official_tmdb_id"] = live.get("tmdb_id")
            official[r["core"]] = live
            live_updated.append((r["core"], live))
            if live.get("status") == "Ended" and not [n for n in range(1, int(live["official_ep"]) + 1) if n not in set(r["cloud_episodes"])]:
                ak = "%s|%s" % (r["core"], r.get("tmdb_id") or "")
                archive_items[ak] = {
                    "core": r["core"], "tmdb_id": r.get("tmdb_id"), "official_ep": live["official_ep"],
                    "status": "Ended", "archived_at": time.strftime("%F %T"),
                    "task_ids": r["task_ids"], "reason": "official_ended_and_cloud_complete",
                }
                r["archived"] = True

    scan_list = [r for r in recs if not r.get("archived")]
    log("candidates=%d (archived_complete=%d) workers=%d" % (len(scan_list), len(recs) - len(scan_list), args.workers))
    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as ex:
        futs = [ex.submit(scan_one, r) for r in scan_list]
        done = 0
        for f in as_completed(futs):
            done += 1
            try:
                f.result()
            except Exception as e:
                log("task_exc=%s" % type(e).__name__)
            if done % 50 == 0:
                log("progress %d/%d %.0fs" % (done, len(scan_list), time.time() - started))

    gaps = []
    errors = 0
    archived_new = 0
    for r in scan_list:
        if r.get("err"):
            errors += 1
        eff_cloud = int(r.get("effective_cloud") or r["cloud_max"])
        # Single-season subfolder (S2+) vs unseasoned cumulative all-series claim (>3x & >150) guard
        if r.get("folder_season") and int(r["folder_season"]) >= 2 and eff_cloud < 100 and r["ext_max"] > max(150, eff_cloud * 3):
            if not any(season_of_text(h.get("note", "")) == r["folder_season"] for h in (r.get("hits") or [])):
                continue
        cached_or_live_ep = int(r.get("official_ep") or 0)
        cloud_set = set(r.get("cloud_episodes") or [])
        if cached_or_live_ep and cloud_set:
            _start_ep = min(cloud_set)
            _range_from = _start_ep if _start_ep > 3 else 1
            internal_missing = any(n not in cloud_set for n in range(_range_from, cached_or_live_ep + 1))
        else:
            internal_missing = bool(cached_or_live_ep and cloud_set != set(range(1, cached_or_live_ep + 1)))
        has_signal = bool(r["ext_max"] > eff_cloud or internal_missing)
        # Live TMDB verification for any signal gap not already checked (enabled or auto-stalled).
        if has_signal and not r.get("tmdb_id"):
            _lt = lookup_tmdb_id_by_core(r["core"])
            if _lt:
                r["tmdb_id"] = _lt
                r["tmdb_id_source"] = "tmdb_lookup"
        if has_signal and r.get("tmdb_id") and not r.get("official_verified_live"):
            season_n = (int(r["folder_season"]) if str(r.get("folder_season") or "").isdigit() else 1)
            key = (r["core"], r["tmdb_id"], season_n)
            live = live_cache.get(key)
            if not live:
                live = fetch_tmdb_official(r["tmdb_id"], season_n)
                if live:
                    live_cache[key] = live
            if live:
                r["official_ep"] = live["official_ep"]
                r["status"] = live.get("status")
                r["official_source"] = "tmdb_live"
                r["official_verified_live"] = True
                r["official_status"] = live.get("status")
                r["official_tmdb_id"] = live.get("tmdb_id")
                official[r["core"]] = live
                live_updated.append((r["core"], live))
        if not has_signal:
            continue
        if r.get("source_episodes") and r.get("official_ep"):
            try:
                _se = set(int(x) for x in r["source_episodes"])
                r["source_missing_episodes"] = [n for n in range(1, int(r["official_ep"]) + 1) if n not in _se]
            except Exception:
                pass
        # Guard multi-season/long-running cumulative numbering against false intermediate gaps:
        # only trust the 1..official set when cloud episodes start near 1 or directory is explicit season.
        cloud_eps = sorted(set(r.get("cloud_episodes") or []))
        if cloud_set and min(cloud_set) > 3 and not r.get("folder_season"):
            # still compare max; omit intermediate missing to avoid cumulative-series false alarms
            pass
        r["cloud_episodes"] = cloud_eps
        r["ext_max"] = int(r.get("ext_max") or 0)
        c = classify_stall_gap(r, official)
        if c.get("classification") == "completed_archive":
            ak = "%s|%s" % (c["core"], c.get("tmdb_id") or r.get("tmdb_id") or "")
            archive_items[ak] = {
                "core": c["core"], "tmdb_id": c.get("tmdb_id") or r.get("tmdb_id"),
                "official_ep": c.get("official_ep"), "status": c.get("official_status") or c.get("status"),
                "archived_at": time.strftime("%F %T"), "task_ids": c.get("task_ids"),
                "reason": "official_ended_and_cloud_complete",
            }
            archived_new += 1
            continue
        if c.get("classification") == "no_gap":
            continue
        # Historical disabled tasks for long-ended shows are observations, not an
        # in-play auto-revival target; recently ended shows (like 云初令) remain eligible.
        _cutoff = time.strftime("%Y-%m-%d", time.localtime(time.time() - 45 * 86400))
        _last_air = str(c.get("official_last_air_date") or "")
        if (c.get("lifecycle") == "auto_stalled" and not c.get("pending_exhausted")
                and str(c.get("official_status") or "") == "Ended"
                and (not _last_air or _last_air < _cutoff)):
            c.update({
                "classification": "historical_inactive_gap",
                "tier": "P2",
                "classification_reason": "official_ended_over_45d_ago",
                "remediation_eligible": False,
                "needs_action": False,
            })
        if c.get("remediation_eligible") and int(c.get("missing_count") or 0) > 40:
            c.update({
                "tier": "P2",
                "classification_reason": "large_backlog_requires_manual_plan",
                "remediation_eligible": False,
                "needs_action": False,
            })
        gaps.append(c)
    gaps.sort(key=lambda x: (
        0 if x.get("pending_exhausted") else (1 if x.get("lifecycle") == "auto_stalled" else 2),
        -(x.get("official_gap") or 0), -x.get("gap", 0), x["core"]))

    # Persist refreshed official values and archive registry.
    if live_updated:
        for _core, _live in live_updated:
            update_lag_official(_core, _live, path=off_path)
    if archive_items:
        atomic_write_json(ARCHIVE_PATH, {"schema": 1, "updated_at": time.strftime("%F %T"), "items": archive_items}, mode=0o640)
    atomic_write_json(LIFECYCLE_PATH, {
        "schema": 1, "updated_at": time.strftime("%F %T"),
        "manual_abandoned": lifecycle.get("manual_abandoned") if isinstance(lifecycle, dict) and isinstance(lifecycle.get("manual_abandoned"), (dict, list)) else (
            {"1422": {"title": "美国恐怖故事 第十三季 (2026)", "reason": "用户确认人工弃追", "at": "2026-12-17"},
             "1437": {"title": "一斩苍穹 (2026)", "reason": "用户确认人工弃追", "at": "2026-12-17"}}),
        "auto_stalled_pool": sorted([int(k) for k, v in lifecycle_tasks.items() if v.get("state") == "auto_stalled"]),
        "tasks": lifecycle_tasks,
        "updated_ts": time.time(),
    }, mode=0o640)

    dead_gaps = [g for g in gaps if g.get("lifecycle") == "auto_stalled" or ((not g.get("enabled")) and g.get("banned"))]
    confirmed_gaps = [g for g in gaps if g.get("remediation_eligible") and g.get("lifecycle") in ("active", "auto_stalled")]
    false_positive_gaps = [g for g in gaps if str(g.get("classification") or "").startswith("false_positive")]
    class_summary = {
        "confirmed_true_gap": len(confirmed_gaps),
        "false_positive": len(false_positive_gaps),
        "unconfirmed_or_unknown": len([g for g in gaps if g.get("classification") not in ("confirmed_true_gap", "no_gap") and not str(g.get("classification") or "").startswith("false_positive")]),
    }
    out = {
        "ts": time.strftime("%F %T"),
        "count": len(recs),
        "gap_count": len(gaps),
        "dead_source_gap_count": len(dead_gaps),
        "auto_stalled_gap_count": len([g for g in gaps if g.get("lifecycle") == "auto_stalled"]),
        "auto_stalled_pool_count": len([r for r in recs if r.get("lifecycle") == "auto_stalled"]),
        "manual_abandoned_count": len(manual_ids),
        "archived_completed_new": archived_new,
        "true_gap_count": len(confirmed_gaps),
        "false_positive_gap_count": len(false_positive_gaps),
        "gap_class_summary": class_summary,
        "official_verified_at": time.strftime("%F %T"),
        "query_errors": errors,
        "elapsed_sec": round(time.time() - started, 1),
        "gaps": gaps,
    }
    atomic_write_json(OUT, out)
    log("done checked=%d gaps=%d true_gap=%d false_positive=%d dead_or_stalled_gaps=%d errors=%d %.0fs" % (
        len(recs), len(gaps), len(confirmed_gaps), len(false_positive_gaps), len(dead_gaps), errors, time.time() - started))
    auto_on = (bool(args.auto_remediate) or os.environ.get("FT_JOB_NAME") == "stall_audit") and not bool(args.no_auto_remediate)
    if auto_on and confirmed_gaps:
        try:
            import fcntl
            _lf = open("/tmp/ft_stall_remediate.lock", "a+")
            try:
                fcntl.flock(_lf.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                log("auto_remediate_skipped=lock_busy")
                _lf.close()
                _lf = None
            if _lf is not None:
                try:
                    from ft_stall_remediate import remediate_audit
                    rem = remediate_audit(OUT, execute=True, max_gaps=max(1, int(args.remediate_max or 2)), official_path=off_path)
                    log("auto_remediate processed=%s needs_manual=%s handled=%s deferred=%s queued=%s" % (
                        rem.get("processed"), (rem.get("summary") or {}).get("needs_manual"),
                        (rem.get("summary") or {}).get("handled"), (rem.get("summary") or {}).get("deferred"),
                        (rem.get("summary") or {}).get("queued")))
                    try:
                        out = json.load(open(OUT, encoding="utf-8"))
                        gaps = out.get("gaps") or gaps
                    except Exception:
                        pass
                finally:
                    try:
                        fcntl.flock(_lf.fileno(), fcntl.LOCK_UN)
                    except OSError:
                        pass
                    _lf.close()
        except Exception as exc:
            log("auto_remediate_error=%s" % type(exc).__name__)
    if not args.quiet:
        for g in gaps[:60]:
            tag = "DEAD" if g.get("lifecycle") == "auto_stalled" else ("DIS" if not g.get("enabled") else "EN")
            print("  %s cloud=%s missing=%s ext=%s off=%s %s | %s" % (
                tag, g.get("cloud_max"), g.get("missing_episodes"), g.get("ext_max"), g.get("official_ep"), g.get("core"),
                g["hits"][0]["note"][:60] if g.get("hits") else ""))
    return 2 if gaps else 0


if __name__ == "__main__":
    sys.exit(main())
