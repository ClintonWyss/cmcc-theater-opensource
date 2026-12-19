#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""TG 频道监听器 v2:
1. 通过环境变量 `FT_TG_CHANNELS`（逗号分隔）配置待监听频道列表（默认空，需按需配置）
2. 接入 139 全局限流熔断器 CircuitBreaker139
3. 使用 edition_key 精确防重（允许同 IP 剧场版/新季入库，拦截同季重复建目录）
4. 新建任务后先跑 ft_workflow_sync 挂载联动钩子，再仅对新建 task_id 单点触发 /tasks/{id}/run
5. 持久 pending 队列先入队再推进水位，限额尾部保留；临时失败与未达入库门槛退避重试
6. 每分钟增量重编码后紧跟毫秒级 `ft_placeholder_replay.py --if-needed`
"""
import datetime
from concurrent.futures import ThreadPoolExecutor, as_completed
import importlib.util
import json
import os
import re
import sqlite3
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from lib.ft_safety import serialized_main
from lib.ft_common import (
    CircuitBreaker139,
    DB_PATH,
    DeadShareCache,
    PROJ,
    STRM_DIR,
    StandbySourceStore,
    TMDBHelper,
    atomic_write_json,
    build_known_tmdb_keys,
    edition_key,
    extract_tmdb_id,
    tmdb_dedup_key,
    extract_share_id,
)

try:
    import ft_yeargate as _yg
    import ft_varietygate as _vg
except Exception:
    _yg = None
    _vg = None

TGL_STATE = os.path.join(PROJ, "tgl_state.json")
LOG = os.path.join(PROJ, "tg_listen.log")
CHANNELS = [
    ch.strip()
    for ch in os.environ.get("FT_TG_CHANNELS", "").split(",")
    if ch.strip()
]

spec = importlib.util.spec_from_file_location("casx_bulk", os.path.join(os.path.dirname(os.path.abspath(__file__)), "casx_bulk.py"))
bulk = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bulk)


def log(msg):
    line = f"[{datetime.datetime.now().strftime('%F %T')}] {msg}"
    print(line, flush=True)
    try:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def normalize_tgl(data):
    """Accept legacy channel/skip state and add a durable, deduplicated queue."""
    if not isinstance(data, dict):
        raise ValueError("TG监听状态不是对象，拒绝重置频道水位")
    data.setdefault("channels", {})
    data.setdefault("skip_sids", [])
    data.setdefault("pending", [])
    if not isinstance(data.get("channel_backoff"), dict):
        data["channel_backoff"] = {}
    if not isinstance(data["channels"], dict) or not isinstance(data["pending"], list):
        raise ValueError("TG监听状态结构不合法，拒绝丢弃待处理队列")
    seen, pending = set(), []
    for item in data["pending"]:
        if not isinstance(item, dict) or not item.get("url"):
            raise ValueError("TG待处理记录不合法，需人工核实")
        sid = extract_share_id(item["url"])
        if not sid:
            raise ValueError("TG待处理记录没有分享ID，需人工核实")
        if sid not in seen:
            entry = dict(item, sid=sid)
            entry.setdefault("attempts", 0)
            entry.setdefault("next_attempt_at", 0)
            pending.append(entry)
            seen.add(sid)
    data["pending"] = pending
    data["queue_schema"] = 1
    return data


def load_tgl():
    if os.path.exists(TGL_STATE):
        with open(TGL_STATE, encoding="utf-8") as f:
            return normalize_tgl(json.load(f))
    return normalize_tgl({"channels": {}, "skip_sids": []})


def save_tgl(tgl):
    tgl["skip_sids"] = list(dict.fromkeys(tgl.get("skip_sids") or []))[-5000:]
    atomic_write_json(TGL_STATE, tgl)


def enqueue_candidate(tgl, note, url, channel, message_id, now):
    sid = extract_share_id(url)
    if not sid or any(item["sid"] == sid for item in tgl["pending"]):
        return False
    tgl["pending"].append({"sid": sid, "note": note, "url": url,
                           "channel": channel, "message_id": message_id,
                           "enqueued_at": now, "attempts": 0, "next_attempt_at": 0})
    return True


def defer_candidate(item, reason, now=None, eligibility=False):
    """Retry temporary failures and young shares with bounded exponential delay.

    The counter saturates rather than discarding a still-valid source. Failed
    previews retry from 5 minutes, insufficient episodes/size from 1 hour;
    both cap at 12 hours, without a permanent skip entry.
    """
    now = time.time() if now is None else now
    attempt = min(20, int(item.get("attempts") or 0) + 1)
    base = 3600 if eligibility else 300
    delay = min(12 * 3600, base * (2 ** min(attempt - 1, 8)))
    item.update(attempts=attempt, next_attempt_at=now + delay,
                last_error=str(reason)[:160], last_attempt_at=now)


def remove_candidate(tgl, sid):
    tgl["pending"] = [item for item in tgl["pending"] if item["sid"] != sid]


def first_line(text):
    for ln in (text or "").splitlines():
        ln = ln.strip()
        if ln:
            return ln[:140]
    return ""


def run_post_minute_guards():
    """每分钟轻量守护：双缓冲增量 STRM 发布 + 占位管理/回放。"""
    try:
        subprocess.run(
            [sys.executable, os.path.join(PROJ, "scripts", "ft_strm_publish.py")],
            cwd=PROJ,
            timeout=150,
            capture_output=True,
        )
    except Exception as e:
        log(f"strm_publish 调用异常: {type(e).__name__}")

    try:
        from lib.ft_safety import load_policy as _load_pol
        sf = os.path.join(PROJ, "ld_state.json")
        due = True
        if _load_pol().get("ld_listener_enabled") is False:
            due = False
        elif os.path.exists(sf):
            try:
                st = json.load(open(sf, encoding="utf-8"))
                _now = time.time()
                _nr = float(st.get("next_retry_ts") or 0)
                if _nr > _now:
                    due = False
                else:
                    due = (_now - float(st.get("last_fetch_ts") or 0)) > 1800
            except Exception:
                due = True
        if due:
            subprocess.run(
                ["python3", os.path.join(PROJ, "scripts", "ft_ldlistener.py")],
                timeout=360,
                capture_output=True,
            )
            log("LD 监听已运行")
    except Exception as e:
        log(f"LD 监听调用异常: {type(e).__name__}")


# Same project writer lease as casx_bulk: load, dedupe, create and commit.
@serialized_main
def main():
    max_create = 10
    if "--max-create" in sys.argv:
        max_create = max(1, int(sys.argv[sys.argv.index("--max-create") + 1]))
    dry = "--dry" in sys.argv
    if not dry and "--force" not in sys.argv:
        from lib.ft_safety import morning_pipeline_busy
        if morning_pipeline_busy():
            return

    state = bulk.load_state()
    used = bulk.build_used_sids(state)
    known = bulk.build_known(state)
    tgl = load_tgl()
    skip = set(tgl.get("skip_sids") or [])
    dead_cache = DeadShareCache()
    standby = StandbySourceStore()
    now = time.time()

    def persist():
        if not dry:
            tgl["skip_sids"] = list(skip)
            save_tgl(tgl)

    # Queue all observed candidates before advancing a channel checkpoint. The
    # queue and checkpoint are then committed atomically before any cloud action.
    # A per-run limit selects work from this queue; it never truncates intake.
    force_all = "--force" in sys.argv
    ch_backoff = tgl.setdefault("channel_backoff", {})
    due_channels = []
    for ch in CHANNELS:
        bo = ch_backoff.get(ch) if isinstance(ch_backoff.get(ch), dict) else {}
        if not force_all and float(bo.get("next_fetch_at") or 0) > now:
            continue
        due_channels.append(ch)

    fetched_html = {}
    if len(due_channels) <= 1:
        for ch in due_channels:
            try:
                fetched_html[ch] = (bulk.tme_fetch(ch), None)
            except Exception as e:
                fetched_html[ch] = ("", type(e).__name__)
    else:
        def _fetch_one(c):
            try:
                return c, bulk.tme_fetch(c), None
            except Exception as e:
                return c, "", type(e).__name__

        with ThreadPoolExecutor(max_workers=min(5, len(due_channels))) as ex:
            futs = [ex.submit(_fetch_one, c) for c in due_channels]
            for fut in as_completed(futs):
                c, body, err = fut.result()
                fetched_html[c] = (body, err)

    for ch in due_channels:
        htm, err = fetched_html.get(ch, ("", None))
        if err:
            log(f"[{ch}] fetch EXC {err}")
        posts = bulk.tme_posts(htm, ch) if htm else []
        if not posts:
            bo = ch_backoff.get(ch) if isinstance(ch_backoff.get(ch), dict) else {}
            streak = min(20, int(bo.get("empty_streak") or 0) + 1)
            # 连续 >=3 次无 139 链接/抓取失败时指数退避（30m -> 1h -> 2h -> 4h -> 6h 封顶），避免无效频道占满抓取预算
            delay = min(6 * 3600, 1800 * (2 ** min(streak - 3, 4))) if streak >= 3 else 0
            ch_backoff[ch] = {"empty_streak": streak, "next_fetch_at": now + delay, "last_check_at": now}
            continue
        if ch in ch_backoff:
            ch_backoff.pop(ch, None)
        maxmid = max(p[0] for p in posts)
        last = int(tgl["channels"].get(ch) or 0)
        if last == 0:
            tgl["channels"][ch] = maxmid
            persist()
            log(f"[{ch}] 基线建立 last_mid={maxmid} (最新 {len(posts)} 条不回溯)")
            continue
        fresh = sorted((p for p in posts if p[0] > last), key=lambda p: p[0])
        n_new = 0
        for mid, text, urls in fresh:
            for url in urls:
                sid = extract_share_id(url)
                if not sid or sid in used or sid in skip or dead_cache.is_dead(url):
                    continue
                note = first_line(text)
                if bulk.note_bad(note):
                    skip.add(sid)
                    continue
                try:
                    from lib.ft_content_filter import evaluate_content as _tg_eval_cf
                    _cf_blk, _cf_rsn = _tg_eval_cf(title=note, note=note)
                    if _cf_blk:
                        log(f"[{ch}] 跳过(内容过滤 {_cf_rsn}): {note[:44]}")
                        skip.add(sid)
                        continue
                except Exception:
                    pass
                try:
                    from lib.ft_content_filter import evaluate_content as _tg_eval_cf
                    _cf_blk, _cf_rsn = _tg_eval_cf(title=note, note=note)
                    if _cf_blk:
                        log(f"[{ch}] 跳过(内容过滤 {_cf_rsn}): {note[:44]}")
                        skip.add(sid)
                        continue
                except Exception:
                    pass
                if _yg:
                    try:
                        old, year = _yg.is_old(note)
                        if old:
                            log(f"[{ch}] 跳过(yeargate {year}<2020): {note[:44]}")
                            skip.add(sid)
                            continue
                    except Exception:
                        pass
                if _vg:
                    try:
                        variety, word = _vg.is_variety(note)
                        if variety:
                            log(f"[{ch}] 跳过(综艺 {word}): {note[:44]}")
                            skip.add(sid)
                            continue
                    except Exception:
                        pass
                if enqueue_candidate(tgl, note, url, ch, mid, now):
                    n_new += 1
        if maxmid > last:
            tgl["channels"][ch] = maxmid
        persist()
        if fresh:
            log(f"[{ch}] 新消息 {len(fresh)} 条, 新入队 {n_new} 个, 待处理 {len(tgl['pending'])} 个")

    # Preserve explicit legacy skips. Only new transient failures use pending;
    # historic skip_sids have no reason metadata and cannot be safely reclassified.
    tgl["pending"] = [item for item in tgl["pending"]
                      if item["sid"] not in used and item["sid"] not in skip
                      and not dead_cache.is_dead(item["url"])]
    persist()
    cb = CircuitBreaker139()
    if cb.is_open() and not dry:
        log(f"[circuit-breaker] 139退避，已保存队列{len(tgl['pending'])}条；剩余{cb.remaining_sec()}s")
        run_post_minute_guards()
        return 0

    batch = [item for item in tgl["pending"]
             if float(item.get("next_attempt_at") or 0) <= now][:max_create]
    created_ids = []
    if batch:
        try:
            if hasattr(bulk, "_CASX") and os.path.exists(DB_PATH):
                try:
                    con = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=10)
                    con.row_factory = sqlite3.Row
                    tasks = [dict(r) for r in con.execute(
                        "SELECT id, taskname, savepath, shareurl, enabled, pattern, shareurl_ban FROM tasks"
                    )]
                    con.close()
                    for _t in tasks:
                        _t["enabled"] = bool(_t.get("enabled"))
                    st_t = 200
                except Exception:
                    st_t, tasks = bulk.api("GET", "/tasks")
            else:
                st_t, tasks = bulk.api("GET", "/tasks")
            if st_t != 200 or not isinstance(tasks, list):
                raise RuntimeError("任务列表不可用，拒绝盲目建单")
        except Exception as e:
            for item in batch:
                defer_candidate(item, "tasks: " + type(e).__name__, now)
            persist()
            if not dry:
                run_post_minute_guards()
            return 1
        existing_editions = {}
        for task in tasks:
            if not task.get("enabled"):
                continue
            for raw in (task.get("taskname"), (task.get("savepath") or "").rsplit("/", 1)[-1]):
                ek = edition_key(raw)
                if len(ek) >= 2:
                    existing_editions.setdefault(ek, task.get("id"))
        _live_strm = STRM_DIR if os.path.dirname(os.path.abspath(TGL_STATE)) == os.path.abspath(PROJ) else None
        existing_tmdb = build_known_tmdb_keys(tasks=tasks, strm_dir=_live_strm)
        _tmdb_helper = TMDBHelper() if (existing_tmdb or os.path.exists(DB_PATH)) else None

        try:
            resolved = bulk.resolve_batch([item["url"] for item in batch])
        except Exception as e:
            resolved = {}
            log("preview批次异常，保留队列: " + type(e).__name__)
        for item in batch:
            note, url, sid = item["note"], item["url"], item["sid"]
            r = resolved.get(url)
            if not r or not r.get("ok") or not (r.get("videos") or 0):
                reason = (r.get("error") or r.get("message") or "preview empty") if isinstance(r, dict) else "preview unavailable"
                permanent = dead_cache.mark_if_permanent_dead(url, reason)
                if permanent:
                    skip.add(sid)
                    remove_candidate(tgl, sid)
                else:
                    defer_candidate(item, reason, now)
                persist()
                continue

            standby.record(note, bulk.build_task_url(url, r.get("fid")), videos=r.get("videos") or 0,
                           total_bytes=r.get("total") or 0, note=note)
            ek = edition_key(note)
            if len(ek) >= 2 and (ek in existing_editions or ek in known):
                log(f"[skip-dup] 同剧同季已存在（已入热备池）: {note[:46]}")
                skip.add(sid)
                remove_candidate(tgl, sid)
                persist()
                continue
            _cand_tk = ""
            _tm = None
            _prefer_mt = "movie" if ((r.get("videos") or 0) == 1 and not re.search(r"更新至|更至|连载|集全|全集|第\s*\d+\s*[集话]|S\d{1,2}E\d{1,3}", note, re.I)) else "tv"
            _tid_hit = extract_tmdb_id(note)
            if _tmdb_helper is not None:
                try:
                    _tm = _tmdb_helper.lookup(note, prefer_type=_prefer_mt)
                    if _tm and _tm.get("tmdb_id"):
                        _tid_hit = _tid_hit or _tm.get("tmdb_id")
                        _prefer_mt = _tm.get("media_type") or _prefer_mt
                except Exception:
                    _tm = None
            try:
                from lib.ft_content_filter import evaluate_content as _tg_eval_cf2
                _cf_blk2, _cf_rsn2 = _tg_eval_cf2(title=note, note=note, meta=_tm, media_type=_prefer_mt)
                if _cf_blk2:
                    log(f"[skip-content-filter] 拦截不入库类别({_cf_rsn2}): {note[:46]}")
                    skip.add(sid)
                    remove_candidate(tgl, sid)
                    persist()
                    continue
            except Exception:
                pass
            if existing_tmdb and _tid_hit:
                _cand_tk = tmdb_dedup_key(_tid_hit, media_type=_prefer_mt, raw_title=note)
                if _cand_tk and _cand_tk in existing_tmdb:
                    log(f"[skip-dup-tmdb] 同 TMDB({_cand_tk}) 同季已存在（{existing_tmdb[_cand_tk]}，已入热备池）: {note[:46]}")
                    skip.add(sid)
                    remove_candidate(tgl, sid)
                    persist()
                    continue
            _tg_is_movie = (
                ((r.get("videos") or 0) == 1 and not re.search(r"更新至|更至|首更|连载|集全|全集|全\s*\d+\s*集|第\s*\d+\s*[集话]|S\d{1,2}E\d{1,3}", note or "", re.I))
                or (bool(re.search(r"电影|影片", note or "")) and not re.search(r"电视剧|剧集|动漫|动画|国漫|日漫|新番", note or ""))
            )
            if _tg_is_movie:
                _allow_tg_movie = False
                try:
                    _pol_f = os.path.join(PROJ, "ft_policy.json")
                    if os.path.isfile(_pol_f):
                        _allow_tg_movie = bool(json.load(open(_pol_f, encoding="utf-8")).get("tglistener_auto_movie_enabled", False))
                except Exception:
                    _allow_tg_movie = False
                if not _allow_tg_movie:
                    log(f"[movie-stop-loss] 已按策略停用 TG 自动建电影任务（已沉淀热备池，电影统一交 ft_chart_sync 管控）: {note[:46]}")
                    skip.add(sid)
                    remove_candidate(tgl, sid)
                    persist()
                    continue
            if dry:
                log(f"[dry] would create: {note[:60]} | v={r.get('videos')} g={round((r.get('total') or 0)/1024**3,1)}")
                continue
            try:
                tid = bulk._make_from_resolved(note, url, r, state, known, used, "tglive")
            except Exception as e:
                defer_candidate(item, "create: " + type(e).__name__, now)
                persist()
                continue
            if tid:
                # Commit the existing bulk journal before consuming the durable
                # queue item. A crash before this point is deduped by live tasks.
                bulk.save_state(state)
                created_ids.append(tid)
                used.add(sid)
                if ek:
                    existing_editions[ek] = tid
                    known.add(ek)
                if _cand_tk:
                    existing_tmdb[_cand_tk] = note[:40]
                    known.add(_cand_tk)
                remove_candidate(tgl, sid)
            else:
                # The helper's 0 covers insufficient episodes/size and temporary
                # gate/create failures. Expire items stuck ineligible beyond 14 days & 12 attempts.
                age = now - float(item.get("enqueued_at") or now)
                if int(item.get("attempts") or 0) >= 12 and age >= 14 * 86400:
                    log(f"[skip-ttl] 连续 {item.get('attempts')} 次/{age/86400:.1f}天未达入库门槛，移出待处理队列: {note[:46]}")
                    skip.add(sid)
                    remove_candidate(tgl, sid)
                else:
                    defer_candidate(item, "not yet eligible or creation unconfirmed", now, eligibility=True)
            persist()

    if created_ids and not dry:
        try:
            subprocess.run(["python3", os.path.join(PROJ, "scripts", "ft_workflow_sync.py"), "--force"],
                           timeout=60, capture_output=True)
        except Exception:
            pass
        for tid in created_ids:
            if isinstance(tid, int) and tid > 0:
                try:
                    bulk.api("POST", f"/tasks/{tid}/run", {}, timeout=30)
                    log(f"已精准触发新任务 #{tid} 首轮转存（drama_hook 将在完成后自动增量刷 STRM）")
                except Exception as e:
                    log(f"触发新任务 #{tid} 请求已提交 ({type(e).__name__})")

    if not dry:
        dead_cache.save()
        standby.save()
        if batch and _tmdb_helper is not None:
            try:
                _tmdb_helper.save()
            except Exception:
                pass
        persist()
    if batch or created_ids:
        log(f"完成: 本轮处理 {len(batch)}, 新建 {len(created_ids)}, 待处理 {len(tgl['pending'])}, skip池 {len(skip)}")
    if not dry and "--no-minute-guards" not in sys.argv:
        run_post_minute_guards()
    return 0


if __name__ == "__main__":
    sys.exit(main())
