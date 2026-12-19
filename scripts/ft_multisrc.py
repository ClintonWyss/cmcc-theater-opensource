#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ft_multisrc.py v2 —— 智能画质守门·零重拉自动换源引擎 (2026-11-18 Phase-2 升级版)

彻底修复原版三大 Bug 并强化能力：
1. 画质不降级硬门槛：若原任务/云端目录为 4K 或高码率，候选新源必须同为 4K/匹配均码，绝不把 4K 任务切成抢先 720p/1080p 糊版！
2. 根治『同属 SxxExx 风格但文件名不同导致历史集翻倍重拉』（尚公主 #1479 事故）：
   - 即便命名风格相同，只要候选源旧集文件名与库内已有文件名不完全一致，自动为任务注入『集号下限过滤正则（仅放行 ep > 库内最大集）』
     或精确重命名规则（修复 derive_naming 误抓年份/季号的 Bug），保证只拉新集、历史集零重拉！
3. 支持 `--allow-dead-cur`（供 ft_unban 转发 200000727 死链任务自动换活源）与优先消费 StandbySourceStore 热备池及 lagwatch 滞后队列。
"""
import datetime
import json
import os
import re
import sqlite3
import sys
import time
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from lib.ft_preview_cache import cached_preview
from lib.ft_common import (
    CircuitBreaker139,
    CasxClient,
    DB_PATH,
    DEFAULT_MEDIA_GUARD_PATTERN,
    DeadShareCache,
    PROJ,
    StandbySourceStore,
    VIDEO_EXTS,
    atomic_write_json,
    core_name as _common_core_name,
    ep_of,
    extract_share_id,
    is_4k_source,
    is_default_media_guard,
    season_of as _common_season_of,
    qscore,
    schedule_tier,
)
from lib.ft_env import pansou_url as _env_pansou_url

PS = _env_pansou_url()
LOG = os.path.join(PROJ, "_fill", "multisrc.log")
STATE = os.path.join(PROJ, "_fill", "multisrc_state.json")
LASTRUN = os.path.join(PROJ, "_fill", "multisrc_last.txt")
LAGWATCH_JSON = os.path.join(PROJ, "_fill", "lagwatch.json")
AIRING_JSON = os.path.join(PROJ, "_fill", "airing_schedule.json")
REJECT_CACHE_TTL = 24 * 3600
QUALITY_REJECT_TTL = 6 * 3600
SEARCH_TIMEOUT = 13
HEALTHY_4K_AIR_COOLDOWN = 6 * 3600
HEALTHY_4K_OFF_COOLDOWN = 12 * 3600

APPLY = "--apply" in sys.argv
ALLOW_DEAD_CUR = "--allow-dead-cur" in sys.argv
ALLOW_STALLED = "--allow-stalled" in sys.argv
FORCE = "--force" in sys.argv


def arg(name, d=None):
    if name in sys.argv:
        i = sys.argv.index(name)
        if i + 1 < len(sys.argv):
            return sys.argv[i + 1]
    return d


LIMIT = int(arg("--limit", "30"))
ONLY = arg("--only")
CLIENT = CasxClient()


def log(msg):
    line = "[%s] %s" % (datetime.datetime.now().strftime("%F %T"), msg)
    os.makedirs(os.path.dirname(LOG), exist_ok=True)
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(line + "\n")
    print(line, flush=True)


def gate_ok():
    if FORCE or ONLY or ALLOW_DEAD_CUR or ALLOW_STALLED:
        return True
    from lib.ft_safety import morning_pipeline_busy
    tier = schedule_tier()
    if tier == "sleep" or morning_pipeline_busy():
        return False
    gate_min = 45 if tier == "golden" else 90
    try:
        last = float(open(LASTRUN, encoding="utf-8").read().strip())
        return (time.time() - last) >= gate_min * 60
    except Exception:
        return True


def gate_mark():
    if ONLY:
        return
    try:
        with open(LASTRUN, "w", encoding="utf-8") as f:
            f.write(str(time.time()))
    except OSError:
        pass


def title_matches(title, note):
    import unicodedata
    def folded(value):
        return re.sub(r"[\W_]+", "", unicodedata.normalize("NFKC", str(value or "")).casefold())
    key = folded(title)
    return bool(key and (key == folded(_common_core_name(note)) or
                         (len(key) >= 2 and key in folded(note))))


def ranked_hits(kw, hits, limit):
    # Match before truncation so noisy high-ranked results cannot hide a title.
    out, seen = [], set()
    for hit in hits:
        if not isinstance(hit, dict) or not title_matches(kw, hit.get("note") or ""):
            continue
        url = hit.get("url") or ""
        if not (urllib.parse.urlsplit(url).hostname or "").endswith(".139.com"):
            continue
        sid = extract_share_id(url)
        if sid and sid not in seen:
            seen.add(sid)
            out.append(hit)
    return out[:limit]


def pansou(kw, limit=8):
    try:
        u = PS + "/api/search?kw=" + urllib.parse.quote(kw) + "&cloud_types=mobile"
        with urllib.request.urlopen(u, timeout=SEARCH_TIMEOUT) as r:
            d = json.loads(r.read().decode("utf-8", "replace"))
        mob = ((d.get("data") or {}).get("merged_by_type") or {}).get("mobile") or []
        return ranked_hits(kw, mob, limit)
    except Exception:
        return []


def style_of(name):
    n = name or ""
    if re.search(r"第\s*\d{1,4}\s*[集话回]", n):
        return "zh"
    if re.search(r"S\d{1,2}\s*[._-]?\s*E\d{1,4}", n, re.I):
        return "sxx"
    if re.match(r"^0*\d{1,4}\b", n):
        return "bare"
    if re.match(r"^[Ee](?:[Pp])?\s*0*\d{1,4}\b", n):
        return "e_bare"
    return "?"


CASX_MAX_PATTERN_CHARS = 180
CASX_MAX_PATTERN_BYTES = 255

def api_pattern_fits(pattern):
    """Reject task filters outside the live CASX PATCH field limit."""
    return (isinstance(pattern, str) and len(pattern) <= CASX_MAX_PATTERN_CHARS
            and len(pattern.encode("utf-8")) <= CASX_MAX_PATTERN_BYTES)


def derive_naming(lib_name, cand_style, max_existing_ep=0):
    """定位库内命名模板（支持『第N集』与『SxxExx』），将异名新源（含裸集号 168 4K.mkv / E01.iso）统一重命名且跳过历史旧集。"""
    if not lib_name or cand_style not in ("sxx", "bare", "e_bare", "zh"):
        return None
    limit = int(max_existing_ep or 0)
    if not 0 <= limit <= 400:
        return None
    floor = rf"(?!0*{_episode_numbers_upto(limit)}(?!\d))" if limit else ""
    suffix = r".*[.](mkv|mp4|iso|ts)$"
    if cand_style == "sxx":
        cap = rf".*?[Ss]\d{{1,2}}[._ -]?[Ee]{floor}0*(\d{{1,4}})\b" + suffix
    elif cand_style == "zh":
        cap = rf".*?第\s*{floor}0*(\d{{1,4}})\s*[集话回]" + suffix
    elif cand_style in ("e_bare", "bare"):
        cap = rf"(?:[Ee](?:[Pp])?\s*)?{floor}0*(\d{{1,4}})\b" + suffix
    else:
        cap = rf"{floor}0*(\d{{1,4}})\b" + suffix
    floor_guard = r"(?!.*(?:扫码|进群|防失联|公众号|在线文档地址))"
    if cand_style == "bare" and not api_pattern_fits("(?i)^" + floor_guard + cap):
        cap = rf"{floor}0*(\d{{1,4}})\b" + suffix

    m_sxx = re.search(r"([Ss]\d{1,2}[._ -]?[Ee])(\d{1,4})", lib_name)
    if m_sxx and cand_style in ("bare", "e_bare", "zh"):
        s_prefix = lib_name[:m_sxx.end(1)]
        tail = lib_name[m_sxx.end(2):]
        dot = tail.rfind(".")
        if dot >= 0:
            mid = tail[:dot]
            new_pattern = "(?i)^" + floor_guard + cap
            if not api_pattern_fits(new_pattern):
                return None
            return new_pattern, s_prefix + "\\1" + mid + ".\\2"

    m = re.search(r"(第\s*)(\d{1,4})(\s*[集话回])", lib_name)
    if m and cand_style in ("sxx", "bare", "e_bare"):
        prefix = lib_name[:m.start(2)]
        tail = lib_name[m.end(2):]
        dot = tail.rfind(".")
        if dot >= 0:
            mid = tail[:dot]
            new_pattern = "(?i)^" + floor_guard + cap
            if not api_pattern_fits(new_pattern):
                return None
            return new_pattern, prefix + "\\1" + mid + ".\\2"
    return None


def _episode_numbers_upto(max_ep):
    """Compact expression for positive episode numbers up to the existing floor."""
    bound = str(int(max_ep))
    alternatives = ["[1-9]" + r"\d" * (width - 1) for width in range(1, len(bound))]
    prefix = ""
    for position, char in enumerate(bound):
        low = 1 if position == 0 else 0
        digit = int(char)
        remaining = len(bound) - position - 1
        if remaining == 0:
            group = str(low) if digit == low else f"[{low}-{digit}]"
            alternatives.append(prefix + group)
        elif digit > low:
            group = str(low) if digit == low + 1 else f"[{low}-{digit - 1}]"
            suffix = r"\d" if remaining == 1 else rf"\d{{{remaining}}}"
            alternatives.append(prefix + group + suffix)
        prefix += char
    return alternatives[0] if len(alternatives) == 1 else "(?:" + "|".join(alternatives) + ")"


_FLOOR_STYLE_PREFIX = {
    "sxx": r"(?:S\d\d?[._ -]?E|\bE(?:P)?\s*)",
    "zh": r"第\s*",
    "bare": r"^",
}


def build_ep_floor_guard(max_existing_ep, cand_style=None):
    """Build a compact validated ceiling (<=180 chars / <=255 bytes) for episode guards.

    Uses universal prefix first; if a 3-digit ceiling exceeds the 180-char API limit
    and cand_style is known (sxx/zh/bare), narrows to the style-specific prefix so
    cross-name switching works automatically across 1..400 episodes.
    """
    try:
        limit = int(max_existing_ep)
    except (TypeError, ValueError):
        return None
    if not 0 < limit <= 400:
        return None
    numbers = _episode_numbers_upto(limit)
    universal_prefix = r"(?:^|第\s*|S\d\d?[._ -]?E|\b(?:E(?:P|pisode)?|CE)\s*)"
    junk = r"(?!.*(?:扫码|防失联|公众号|在线文档))"
    ext = r".*[.](?:mkv|mp4|iso|ts|m2ts|srt|ass|ssa|vtt|sup)$"

    def _assemble(pfx):
        return rf"(?i)^(?!.*{pfx}0*{numbers}(?=\D|$)){junk}{ext}"

    pat = _assemble(universal_prefix)
    if api_pattern_fits(pat) and len(pat.encode()) <= 255:
        return pat
    if cand_style in _FLOOR_STYLE_PREFIX:
        styled = _assemble(_FLOOR_STYLE_PREFIX[cand_style])
        if api_pattern_fits(styled) and len(styled.encode()) <= 255:
            return styled
    return pat if len(pat.encode()) <= 255 else None


def build_api_safe_ep_floor_guard(max_existing_ep, cand_style=None):
    """Return a no-backfill pattern only when CASX can persist it (<=180 chars & <=255 bytes)."""
    pattern = build_ep_floor_guard(max_existing_ep, cand_style=cand_style)
    return pattern if (pattern and api_pattern_fits(pattern) and len(pattern.encode()) <= 255) else None


def _is_video_item(it):
    nm = str(it.get("name") or it.get("file_name") or "").lower()
    return nm.endswith(VIDEO_EXTS)


def preview_share(url, dead_cache, max_depth=3):
    def _walk(cur_url, depth):
        st, pv = cached_preview(CLIENT, cur_url, ttl=900, timeout=25)
        if st != 200 or not isinstance(pv, dict):
            if depth == 0:
                dead_cache.mark_if_permanent_dead(cur_url, pv)
            return None, [], cur_url
        items = pv.get("items") or []
        files = [i for i in items if not (i.get("is_dir") or i.get("dir"))]
        vids = [i for i in files if _is_video_item(i)]
        if vids:
            eps = [e for e in (ep_of(i.get("name") or i.get("file_name")) for i in vids) if e]
            return (max(eps) if eps else None), vids, cur_url
        if depth < max_depth and items:
            dirs = [i for i in items if (i.get("is_dir") or i.get("dir")) and i.get("fid")]
            best_res = None
            from lib.ft_clients import set_139_fid as _set_fid
            for d0 in dirs[:3]:
                try:
                    u2 = _set_fid(cur_url, str(d0["fid"]))
                except ValueError:
                    continue
                sub_ep, sub_files, sub_url = _walk(u2, depth + 1)
                if sub_files:
                    cand_key = (sub_ep or 0, len(sub_files))
                    if best_res is None or cand_key > best_res[0]:
                        best_res = (cand_key, sub_ep, sub_files, sub_url)
                    if sub_ep is not None and len(dirs) == 1:
                        break
            if best_res is not None:
                return best_res[1], best_res[2], best_res[3]
        eps = [e for e in (ep_of(i.get("name") or i.get("file_name")) for i in files) if e]
        return (max(eps) if eps else None), files, cur_url

    return _walk(url, 0)


def qualifies_for_switch(lib_is_4k, cand_is_4k, cep, baseline_ep, lib_max_ep, cur_dead, lib_avg_sz=0, c_avg=0):
    """判断是否满足换源条件：
    1) 原源已死：候选集数 >= max(1, lib_max_ep)；
    2) 正常追更：候选集数 >= baseline_ep + 1；
    3) 1080p -> 4K 主动升档：原库非4K且候选为真4K(且均体>=max(800MB, 原均体*1.4))，集数 >= max(1, baseline_ep) 即可升档。
    返回 (ok, is_4k_upgrade)。
    """
    if cep is None:
        return False, False
    if lib_is_4k and not cand_is_4k:
        return False, False
    if lib_avg_sz > 0 and c_avg > 0 and c_avg < lib_avg_sz * 0.45:
        return False, False
    if cur_dead:
        return (cep >= max(1, lib_max_ep)), (not lib_is_4k and cand_is_4k)
    if cep >= baseline_ep + 1:
        return True, (not lib_is_4k and cand_is_4k)
    if (not lib_is_4k) and cand_is_4k and cep >= max(1, baseline_ep):
        min_4k_bytes = max(800 * 1024 * 1024, int((lib_avg_sz or 0) * 1.4))
        if c_avg == 0 or c_avg >= min_4k_bytes:
            return True, True
    return False, False


def existing_pattern_compatible_with_candidate(existing_pat, cfiles, lib_max_ep, cep):
    """校验任务既有自定义 pattern 换到候选源后是否仍有效，杜绝换源制造 PATTERN_DEAD。"""
    pat = str(existing_pat or "").strip()
    if not pat:
        return True, "empty"
    try:
        rx = re.compile(pat)
    except re.error:
        return False, "invalid_regex"
    cnames = [str(cf.get("name") or cf.get("file_name") or "") for cf in (cfiles or [])]
    cnames = [nm for nm in cnames if nm]
    if not cnames:
        return True, "no_files"
    matched = [nm for nm in cnames if rx.search(nm)]
    if not matched:
        return False, "pattern_dead_on_candidate"
    if cep is not None and lib_max_ep is not None and cep > lib_max_ep:
        if not any((ep_of(nm) or 0) > lib_max_ep for nm in matched):
            return False, "misses_new_episodes"
    return True, "ok"


def existing_pattern_leaks_old_episodes(existing_pat, cfiles, lib_max_ep, lib_names_set):
    """检查既有自定义 pattern（尤其是旧下限负向前瞻）在异名候选源上是否会漏放 <=lib_max_ep 的历史旧集引发双份重拉。"""
    pat = str(existing_pat or "").strip()
    if not pat or not lib_max_ep:
        return False
    try:
        rx = re.compile(pat)
    except re.error:
        return False
    lib_set = set(lib_names_set or ())
    for cf in (cfiles or []):
        nm = str(cf.get("name") or cf.get("file_name") or "")
        if not nm or nm in lib_set:
            continue
        ce = ep_of(nm)
        if ce is not None and 0 < ce <= lib_max_ep and rx.search(nm):
            return True
    return False


def _spaced_search_title(raw_name):
    s = re.sub(r"[\(（\[【\{].*", "", str(raw_name or "")).strip()
    s = re.sub(r"(?:第\s*[0-9一二三四五六七八九十]+\s*[季部]|S\d{1,2}|\b\d{1,3}\b)$", "", s, flags=re.I).strip()
    return re.sub(r"\s+", " ", s).strip()


def extract_filename_search_terms(lib_names_set, cur_core):
    """当任务/目录名为泛称（如「日番合集」）且库内文件名均属于同一剧集时，反推真实片名检索词。"""
    if not lib_names_set:
        return None, []
    names = sorted(str(n) for n in lib_names_set if n)
    file_cores = {_common_core_name(n) for n in names if _common_core_name(n)}
    if len(file_cores) != 1:
        return None, []
    file_core = next(iter(file_cores))
    if not file_core or file_core == cur_core or len(file_core) < 2:
        return None, []
    sample = names[0]
    raw_prefix = re.split(
        r"[._\s-]+(?:(?:19|20)\d{2}\b|[Ss]\d{1,2}[._ -]?[Ee]\d+|第\s*\d+\s*[集话回])|[\(（\[【\{]",
        sample,
        maxsplit=1,
    )[0]
    raw_prefix = re.sub(r"[._]+", " ", raw_prefix).strip()
    terms = []
    for kw in (raw_prefix, file_core):
        if kw and len(kw) >= 2 and kw not in terms:
            terms.append(kw)
    return file_core, terms

def series_compatible(task_text, note_text):
    """双向季号防护：统一中英文/Arabic季号，防止第1/2/3季错配或混入它季资源。"""
    ts = _common_season_of(task_text or "")
    ns = _common_season_of(note_text or "")
    multi_pack = bool(re.search(r"合集|全\s*\d+\s*季|1[-~到至]\d+季", str(note_text or "")))
    if ns is not None and not multi_pack:
        if ts is not None and ns != ts:
            return False
        if ts is None and ns > 1:
            return False
    return True


import fcntl as _fcntl
from lib.ft_safety import mutation_lock

SELF_LOCK_PATH = "/tmp/ft_multisrc.self.lock"


def sort_candidates_round_robin(cand_tasks, lag_priority_ids, checked_map):
    """优先处理 lagwatch 滞后任务，其余按最久未检查时间轮询（避免低 ID 占满 --limit 导致高 ID 新剧饥饿）。"""
    cmap = checked_map if isinstance(checked_map, dict) else {}

    def _key(t):
        tid = t.get("id") or 0
        is_lag = 0 if tid in lag_priority_ids else 1
        last_ts = float(cmap.get(str(tid)) or 0)
        return (is_lag, last_ts, tid)

    return sorted(cand_tasks, key=_key)


def is_rejected_candidate(reject_map, tid, sid, now=None, ttl=None):
    """异季 24 小时、画质 6 小时候选负缓存：对已实测非4K降级或异季混入的 (tid, sid) 直接跳过，零 139 API 消耗。"""
    if not isinstance(reject_map, dict) or not tid or not sid:
        return False
    rec = reject_map.get(f"{tid}:{sid}")
    if not isinstance(rec, dict):
        return False
    now_ts = time.time() if now is None else float(now)
    if ttl is None:
        ttl = QUALITY_REJECT_TTL if rec.get("reason") == "non_4k" else REJECT_CACHE_TTL
    return 0 <= now_ts - float(rec.get("ts") or 0) < float(ttl)


def record_rejected_candidate(reject_updates, tid, sid, reason, now=None):
    if not isinstance(reject_updates, dict) or not tid or not sid:
        return
    now_ts = int(time.time() if now is None else now)
    reject_updates[f"{tid}:{sid}"] = {"reason": str(reason or "rejected")[:40], "ts": now_ts}


def should_skip_healthy_4k(
    tid,
    lib_is_4k,
    cur_url,
    dead_cache,
    lag_priority_ids,
    checked_map,
    airing_by_tid=None,
    now=None,
    shareurl_ban="",
):
    """分层调频：健康 + 未滞后 + 已 4K 的任务按排播窗退避（排播日 6h / 非排播日 12h），
    滞后/非4K/原链封禁或死链/从未检查的任务保持每小时优先扫描。"""
    if not lib_is_4k:
        return False
    if int(tid or 0) in (lag_priority_ids or ()):
        return False
    if str(shareurl_ban or "").strip():
        return False
    if dead_cache is not None and cur_url and dead_cache.is_dead(cur_url):
        return False
    last_ts = float((checked_map or {}).get(str(tid)) or 0)
    if last_ts <= 0:
        return False
    air = (airing_by_tid or {}).get(str(tid)) or {}
    if isinstance(air, dict) and air.get("lagging") is True:
        return False
    is_air_day = bool(isinstance(air, dict) and air.get("is_air_window_today") is True)
    cooldown = HEALTHY_4K_AIR_COOLDOWN if is_air_day else HEALTHY_4K_OFF_COOLDOWN
    now_ts = time.time() if now is None else float(now)
    return (now_ts - last_ts) < cooldown


def _save_state_merged(state_in_mem, switch_updates=None, checked_updates=None, active_tids=None, reject_updates=None):
    """加文件锁重载并合并写入 multisrc_state.json，避免 --only 与定时任务并发覆盖。"""
    lock_path = STATE + ".lock"
    os.makedirs(os.path.dirname(STATE), exist_ok=True)
    lk = open(lock_path, "a+")
    try:
        _fcntl.flock(lk.fileno(), _fcntl.LOCK_EX)
        disk = {}
        if os.path.exists(STATE):
            try:
                with open(STATE, encoding="utf-8") as _sf:
                    disk = json.load(_sf)
                if not isinstance(disk, dict):
                    disk = {}
            except Exception:
                disk = {}
        if switch_updates:
            for k, v in switch_updates.items():
                disk[str(k)] = v
        now_ts = time.time()
        if checked_updates:
            cmap = disk.get("_checked")
            if not isinstance(cmap, dict):
                cmap = {}
            for k, ts in checked_updates.items():
                sk = str(k)
                prev = float(cmap.get(sk) or 0)
                if float(ts) >= prev:
                    cmap[sk] = int(ts)
            if active_tids is not None:
                active_str = {str(x) for x in active_tids}
                cmap = {
                    k: v for k, v in cmap.items()
                    if (k in active_str) or (now_ts - float(v or 0) < 7 * 86400)
                }
            disk["_checked"] = cmap
        if reject_updates:
            rmap = disk.get("_rejected_cands")
            if not isinstance(rmap, dict):
                rmap = {}
            rmap.update(reject_updates)
            rmap = {
                k: v for k, v in rmap.items()
                if isinstance(v, dict) and (now_ts - float(v.get("ts") or 0)) < REJECT_CACHE_TTL
            }
            if len(rmap) > 5000:
                keep_keys = sorted(rmap, key=lambda k: float(rmap[k].get("ts") or 0))[-5000:]
                rmap = {k: rmap[k] for k in keep_keys}
            disk["_rejected_cands"] = rmap
        atomic_write_json(STATE, disk)
        if isinstance(state_in_mem, dict):
            state_in_mem.clear()
            state_in_mem.update(disk)
    finally:
        try:
            _fcntl.flock(lk.fileno(), _fcntl.LOCK_UN)
        except OSError:
            pass
        lk.close()


def _apply_switch_with_lock(tid, core, cur_url, curl, cur_dead, baseline_ep, cep, lib_max_ep, new_pat, new_rep, state, baseline=None, allow_stalled=False):
    """仅在写操作临界区（~1s）短持有全局 writer.lock，绝不在数分钟的只读 PanSou/preview 扫描期阻塞其它任务。"""
    payload = {"shareurl": curl, "shareurls": [curl]}
    if new_pat:
        if not api_pattern_fits(new_pat):
            log(f"      ⚠️ 跳过 #{tid}: 生成的 pattern 超出 CASX 长度上限 ({len(new_pat)} chars / {len(new_pat.encode('utf-8'))} bytes)")
            return False
        payload["pattern"] = new_pat
        payload["replace"] = "" if new_rep is None else new_rep
    try:
        with mutation_lock(timeout=30):
            # Every input used by the search/rename plan must still match.
            # CASX has no GET /tasks/{id}; re-read the supported list under
            # the writer lease and require one exact task before drift checks.
            st_chk, task_list = CLIENT.request("GET", "/tasks", timeout=15)
            matches = ([t for t in task_list if isinstance(t, dict) and t.get("id") == tid]
                       if isinstance(task_list, list) else [])
            t_live = matches[0] if len(matches) == 1 else None
            fields = ("id", "enabled", "taskname", "shareurl", "shareurls", "pattern", "replace", "savepath")
            if (st_chk != 200 or not isinstance(t_live, dict)
                    or not isinstance(baseline, dict)
                    or any(k not in t_live or k not in baseline for k in fields)
                    or any(t_live[k] != baseline[k] for k in fields)
                    or (not t_live["enabled"] and not allow_stalled)
                    or t_live["id"] != tid
                    or t_live["shareurl"] != cur_url):
                log(f"      跳过 #{tid}（任务读取失败、字段缺失或计划已漂移）")
                return False
            st2, r2 = CLIENT.request("PATCH", f"/tasks/{tid}", payload)
            if st2 != 200:
                log(f"      ❌ 切换失败 #{tid}: HTTP {st2}")
                return False
            if not t_live.get("enabled"):
                st3, _r3 = CLIENT.request("PATCH", f"/tasks/{tid}/status", {"enabled": True}, timeout=20)
                if st3 != 200:
                    log(f"      ❌ 复活启用失败 #{tid}: HTTP {st3}")
                    return False
            sw_rec = {
                "old": cur_url,
                "new": curl,
                "at": datetime.datetime.now().isoformat(timespec="seconds"),
                "from_ep": baseline_ep,
                "to_ep": cep,
                "core": core,
                "dead_recovery": cur_dead,
            }
            _save_state_merged(state, switch_updates={str(tid): sw_rec}, checked_updates={str(tid): int(time.time())})
            log(f"      ✅ 已安全切换 #{tid} -> ep{cep}")
            if allow_stalled or cur_dead:
                try:
                    from lib.ft_task_lifecycle import clear_watch_pending
                    clear_watch_pending(tid)
                except Exception as exc:
                    log(f"      ⚠️ 清除 exhausted 计数失败 #{tid}: {type(exc).__name__}")
            if cep > lib_max_ep or allow_stalled:
                st_run, _ = CLIENT.request("POST", f"/tasks/{tid}/run", {}, timeout=90)
                log(f"      🚀 已立即触发追更执行 #{tid}/run -> HTTP {st_run}")
            return True
    except TimeoutError as e:
        log(f"      ⏳ 写锁繁忙，跳过本轮切换 #{tid}（下轮重试）: {e}")
        return False


def main():
    if not gate_ok():
        return 0
    _self_lk_fh = None
    lock_path = f"/tmp/ft_multisrc.only.{ONLY}.lock" if ONLY else SELF_LOCK_PATH
    try:
        _self_lk_fh = open(lock_path, "a+")
        _fcntl.flock(_self_lk_fh.fileno(), _fcntl.LOCK_EX | _fcntl.LOCK_NB)
    except BlockingIOError:
        log(f"另一 ft_multisrc 实例正在扫描 ({os.path.basename(lock_path)})，跳过重叠运行")
        if _self_lk_fh:
            _self_lk_fh.close()
        return 75
    except OSError:
        _self_lk_fh = None
    try:
        return _main_body()
    finally:
        if _self_lk_fh:
            try:
                _fcntl.flock(_self_lk_fh.fileno(), _fcntl.LOCK_UN)
                _self_lk_fh.close()
            except OSError:
                pass


def _main_body():
    if CircuitBreaker139().is_open() and not FORCE:
        log("139 限流熔断开启中，跳过本轮 multisrc")
        return 75

    st_t, tasks = CLIENT.request("GET", "/tasks")
    lst = tasks if isinstance(tasks, list) else (tasks.get("items") if isinstance(tasks, dict) else [])
    if st_t != 200 or not lst:
        log(f"取任务列表失败: {st_t}")
        return 1

    state = {}
    if os.path.exists(STATE):
        try:
            state = json.load(open(STATE, encoding="utf-8"))
        except Exception:
            state = {}

    dead_cache = DeadShareCache()
    standby = StandbySourceStore()

    # 读取云端目录现状（集数、文件名集合、平均单集字节数）
    dir_files = {}
    try:
        con = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=20)
        for fp, nm, sz in con.execute("SELECT full_path, name, size FROM drive_account_lsdir_cache WHERE is_dir=0"):
            d = (fp or "").rsplit("/", 1)[0]
            dir_files.setdefault(d, []).append((nm, int(sz or 0)))
        con.close()
    except Exception:
        pass

    # 优先处理 lagwatch 已确认滞后的任务
    lag_priority_ids = set()
    if os.path.exists(LAGWATCH_JSON):
        try:
            lw = json.load(open(LAGWATCH_JSON, encoding="utf-8"))
            for row in (lw.get("lag") or []):
                for _id in (row.get("ids") or [row.get("id")]):
                    if _id:
                        lag_priority_ids.add(int(_id))
        except Exception:
            pass

    cand_tasks = []
    for t in lst:
        if not t.get("enabled") and not (ONLY and str(t.get("id")) == str(ONLY)):
            continue
        if ONLY and str(t.get("id")) != str(ONLY):
            continue
        name = str(t.get("taskname") or "")
        sp = (t.get("savepath") or "").rstrip("/")
        pat = str(t.get("pattern") or "").strip()
        if name.startswith("br139-") or pat == "^NOMATCH$":
            continue
        fl = dir_files.get(sp) or []
        eps = [ep_of(nm) for nm, _ in fl if ep_of(nm)]
        is_series = (
            re.search(r"(更新|更至|首更|更\s*0*\d+\s*集|年番|连载|第\s*\d+\s*集)", name + " " + sp)
            or bool(pat and not is_default_media_guard(pat))
            or len(set(eps)) >= 4
            or ALLOW_DEAD_CUR
            or ALLOW_STALLED
        )
        if not is_series:
            continue
        if ALLOW_STALLED and not t.get("enabled"):
            # Only system auto-stalled/exhausted tasks may be revived; manual abandon
            # and arbitrary disabled tasks must never be re-enabled here.
            try:
                from lib.ft_task_lifecycle import manual_abandoned_ids
                if int(t.get("id") or 0) in manual_abandoned_ids():
                    continue
            except Exception:
                continue
        cand_tasks.append(t)

    airing_by_tid = {}
    if os.path.exists(AIRING_JSON):
        try:
            _air_d = json.load(open(AIRING_JSON, encoding="utf-8"))
            if isinstance(_air_d, dict) and isinstance(_air_d.get("by_tid"), dict):
                airing_by_tid = _air_d["by_tid"]
                for _k_tid, _air_rec in airing_by_tid.items():
                    if isinstance(_air_rec, dict) and _air_rec.get("lagging") is True:
                        try:
                            lag_priority_ids.add(int(_k_tid))
                        except (TypeError, ValueError):
                            pass
        except Exception:
            airing_by_tid = {}

    checked_map = state.get("_checked") if isinstance(state.get("_checked"), dict) else {}
    reject_map = state.get("_rejected_cands") if isinstance(state.get("_rejected_cands"), dict) else {}
    cand_tasks = sort_candidates_round_robin(cand_tasks, lag_priority_ids, checked_map)
    log("=== multisrc v2 本轮候选 %d 个（limit=%d, apply=%s, allow_dead=%s）===" % (len(cand_tasks), LIMIT, APPLY, ALLOW_DEAD_CUR))

    checked = switched = skipped_cadence = skipped_negcache = 0
    checked_this_run = {}
    reject_updates = {}
    now_run = time.time()
    for t in cand_tasks:
        if checked >= LIMIT:
            break
        tid = t["id"]
        name = str(t.get("taskname") or "")
        sp = (t.get("savepath") or "").rstrip("/")
        cur_url = t.get("shareurl") or ""
        core = _common_core_name(sp.rsplit("/", 1)[-1]) or _common_core_name(name)
        if len(core) < 2:
            continue

        fl = dir_files.get(sp) or []
        lib_names_set = {nm for nm, _ in fl}
        lib_eps = [ep_of(nm) for nm, _ in fl if ep_of(nm)]
        lib_max_ep = max(lib_eps) if lib_eps else 0
        lib_avg_sz = (sum(sz for _, sz in fl) / len(fl)) if fl else 0
        lib_is_4k = is_4k_source(name + " " + sp + " " + " ".join(list(lib_names_set)[:3]), lib_avg_sz, is_series=True)

        if (not ONLY) and (not FORCE) and (not ALLOW_DEAD_CUR) and should_skip_healthy_4k(
            tid, lib_is_4k, cur_url, dead_cache, lag_priority_ids, checked_map,
            airing_by_tid=airing_by_tid, now=now_run, shareurl_ban=t.get("shareurl_ban") or "",
        ):
            skipped_cadence += 1
            continue

        checked += 1
        checked_this_run[str(tid)] = int(time.time())

        cur_ep, cur_files, _ = preview_share(cur_url, dead_cache)
        cur_dead = (cur_ep is None)
        if cur_dead and not (ALLOW_DEAD_CUR or dead_cache.is_dead(cur_url)):
            log(f"  #{tid} {core[:20]} 当前源取不到集号且非死链模式，跳过")
            continue
        cur_sizes = [int(i.get("size") or i.get("file_size") or 0) for i in (cur_files or [])]
        cur_avg = (sum(cur_sizes) / len(cur_sizes)) if (cur_sizes and any(cur_sizes)) else 0
        cur_sample = " ".join(str(i.get("name") or "") for i in (cur_files or [])[:3])
        cur_is_4k = (not cur_dead) and is_4k_source(cur_sample, cur_avg, is_series=True)
        eff_is_4k = lib_is_4k or cur_is_4k
        eff_avg_sz = max(lib_avg_sz, cur_avg) if cur_is_4k else lib_avg_sz
        baseline_ep = max(cur_ep or 0, lib_max_ep)
        # 若主源已死，允许切换到 >= lib_max_ep 的同进度活源以恢复追更；否则要求比当前基线至少新 1 集
        min_required_ep = max(1, lib_max_ep) if cur_dead else (baseline_ep + 1)

        # 组装候选池：先查 StandbySourceStore 预验备胎，再查 PanSou
        raw_cands = []
        for sb in standby.get_candidates(core, exclude_url=cur_url, dead_cache=dead_cache):
            raw_cands.append({"url": sb["url"], "note": sb.get("note") or core, "src": "standby"})
        cur_sid = extract_share_id(cur_url)
        ps_hits = pansou(core, 8)
        if not ps_hits:
            spaced_kw = _spaced_search_title(sp.rsplit("/", 1)[-1]) or _spaced_search_title(name)
            if spaced_kw and spaced_kw != core and len(spaced_kw) >= 2:
                ps_hits = pansou(spaced_kw, 8)
        file_core = None
        if (
            not ps_hits
            or all(extract_share_id(x.get("url") or "") in ("", cur_sid) for x in ps_hits)
        ):
            file_core, fb_terms = extract_filename_search_terms(lib_names_set, core)
            for fb_kw in fb_terms:
                fb_hits = pansou(fb_kw, 8)
                if fb_hits:
                    ps_hits = list(ps_hits or []) + list(fb_hits)
                    break
        match_cores = {c for c in (core, file_core) if c and len(c) >= 2}
        for p_it in ps_hits:
            u = p_it.get("url") or ""
            note = str(p_it.get("note") or "")
            if "139.com" in u and not dead_cache.is_dead(u):
                raw_cands.append({"url": u, "note": note, "src": "pansou"})

        seen_sids = {cur_sid}
        best = None
        for rc in raw_cands:
            u = rc["url"]
            note = rc["note"]
            sid = extract_share_id(u)
            if not sid or sid in seen_sids:
                continue
            seen_sids.add(sid)
            if rc["src"] != "standby":
                nc = _common_core_name(note)
                note_compact = re.sub(r"\s+", "", note.lower())
                if not any(title_matches(mc, note) for mc in match_cores):
                    continue
                if not series_compatible(name + " " + sp, note):
                    continue
                m_pwd = re.search(r"(?:提取码|密码|pwd)[：:\s]*([a-zA-Z0-9]{4})", note)
                if m_pwd and "pwd=" not in u:
                    u += ("&" if "?" in u.split("#")[-1] else "?") + "pwd=" + m_pwd.group(1)

            if (not ONLY) and (not FORCE) and (not cur_dead) and is_rejected_candidate(reject_map, tid, sid, now=now_run):
                skipped_negcache += 1
                continue
            cep, cfiles, curl = preview_share(u, dead_cache)
            if cep is None:
                continue
            _target_s = _common_season_of(name + " " + sp)
            if _target_s and _target_s > 1:
                _s_hits = [cf for cf in cfiles if _common_season_of(str(cf.get("name") or cf.get("file_name") or "")) == _target_s]
                _other_hits = [
                    cf for cf in cfiles
                    if (_common_season_of(str(cf.get("name") or cf.get("file_name") or "")) not in (None, _target_s))
                ]
                if not _s_hits or _other_hits:
                    log(f"    - 拒绝异季混入: 期望第{_target_s}季 (match={len(_s_hits)} other={len(_other_hits)})")
                    record_rejected_candidate(reject_updates, tid, sid, "wrong_season", now=now_run)
                    continue

            # 画质守门 + 1080p -> 4K 追更升档：原库为 4K 严禁降级；原库非 4K 允许同集/超前升档真 4K！
            c_sizes = [int(i.get("size") or i.get("file_size") or 0) for i in cfiles]
            c_avg = (sum(c_sizes) / len(c_sizes)) if (c_sizes and any(c_sizes)) else 0
            sample_names = " ".join(str(i.get("name") or "") for i in cfiles[:3])
            cand_is_4k = is_4k_source(note + " " + sample_names, c_avg, is_series=True)
            if eff_is_4k and not cand_is_4k:
                log(f"    - 拒绝降级: 候选 ep={cep} 非4K")
                record_rejected_candidate(reject_updates, tid, sid, "non_4k", now=now_run)
                continue
            ok_sw, is_4k_upg = qualifies_for_switch(
                eff_is_4k, cand_is_4k, cep, baseline_ep, lib_max_ep, cur_dead, lib_avg_sz=eff_avg_sz, c_avg=c_avg
            )
            if not ok_sw:
                continue

            standby.record(core, curl, videos=len(cfiles), total_bytes=sum(c_sizes), note=note, is_4k=cand_is_4k)
            rank_key = (1 if cand_is_4k else 0, cep, qscore(note + " " + sample_names, c_avg), c_avg)
            if not best or rank_key > best[0]:
                best = (rank_key, u, cep, curl, note[:60], cfiles, is_4k_upg)
            time.sleep(0.25)

        if not best:
            continue

        _, u, cep, curl, note, cfiles, is_4k_upg = best
        # 检查候选源内 <= lib_max_ep 的历史集文件名是否与库内完全一致
        overlap_mismatch = False
        for cf in cfiles:
            cnm = str(cf.get("name") or cf.get("file_name") or "")
            ce = ep_of(cnm)
            if ce and ce <= lib_max_ep and lib_names_set and cnm not in lib_names_set:
                overlap_mismatch = True
                break

        existing_pat = str(t.get("pattern") or "").strip()
        is_default_guard_only = is_default_media_guard(existing_pat)
        new_pat = None
        new_rep = None

        lib_sample = sorted(lib_names_set)[-1] if lib_names_set else ""
        lib_style = style_of(lib_sample)
        cand_styles = [style_of(str(cf.get("name") or "")) for cf in cfiles if ep_of(str(cf.get("name") or ""))]
        cand_style_set = set(cand_styles)
        if "bare" in cand_style_set and "e_bare" in cand_style_set:
            cand_style = "e_bare"
        else:
            cand_style = cand_styles[0] if cand_styles else "?"

        need_regen_pat = False
        if existing_pat and not is_default_guard_only:
            ok_exist_pat, exist_pat_reason = existing_pattern_compatible_with_candidate(
                existing_pat, cfiles, lib_max_ep, cep
            )
            leaks_old = overlap_mismatch and existing_pattern_leaks_old_episodes(
                existing_pat, cfiles, lib_max_ep, lib_names_set
            )
            if not ok_exist_pat or leaks_old:
                reason_txt = exist_pat_reason if not ok_exist_pat else "leaks_old_episodes"
                if cur_dead:
                    need_regen_pat = True
                    log(f"      原链已死且既有 pattern 不适配候选源 ({reason_txt})，自动按新源重建防重拉规则")
                else:
                    log(f"  #{tid} {core[:22]} 既有自定义 pattern 与候选源不兼容 ({reason_txt})，保留原源防 PATTERN_DEAD")
                    continue

        can_generate_pat = (not existing_pat) or is_default_guard_only or need_regen_pat
        canon_base = ""
        canon_in_lib = False
        try:
            from lib.ft_episode_naming import canonical_base_from_dir as _cbd, derive_canonical_rename_pattern as _dcrp
            canon_base = _cbd(sp.rsplit("/", 1)[-1])
            canon_in_lib = bool(canon_base and any(str(nm).startswith(canon_base + " - S") for nm in lib_names_set))
        except Exception:
            canon_in_lib = False
        if canon_in_lib and cand_style in ("sxx", "zh"):
            can_generate_pat = True
        if canon_in_lib and cand_style in ("sxx", "zh") and can_generate_pat and not new_pat:
            _season_num = int(_common_season_of(sp) or 1)
            _cn_rule = _dcrp(canon_base, cand_style, lib_max_ep, _season_num)
            if _cn_rule:
                new_pat, new_rep = _cn_rule
                log(f"      已生成标准 SxxExx 规范化重命名规则 ({cand_style} -> canonical, 仅放行 ep>{lib_max_ep})")

        # 若原库是标准 SxxExx/第N集，而新源是裸数字/E01（如 168 4K.mkv / E22.iso），必须同时注入重命名规则防止刮削成 1x68 及占位失效
        if not new_pat and lib_style in ("sxx", "zh") and cand_style != lib_style and cand_style in ("bare", "e_bare", "sxx", "zh") and can_generate_pat:
            dn = derive_naming(lib_sample, cand_style, max_existing_ep=lib_max_ep)
            if dn:
                new_pat, new_rep = dn
                log(f"      已生成跨风格对齐重命名规则 ({cand_style} -> {lib_style}, 仅放行 ep>{lib_max_ep})")
            else:
                log(f"  #{tid} {core[:22]} 跨命名风格无可用规则，保留原源")
                continue

        if not new_pat and (overlap_mismatch or need_regen_pat) and can_generate_pat:
            # 优先使用『集号下限过滤守门正则』：只拉 > lib_max_ep 的新集，旧集零重拉，且保留新集原生清晰度标签！
            floor_style = cand_style if cand_style in ("sxx", "zh", "bare") else None
            floor_pat = build_api_safe_ep_floor_guard(lib_max_ep, cand_style=floor_style) if lib_max_ep > 0 else None
            if floor_pat:
                rx = re.compile(floor_pat, re.I)
                future_hits = [
                    str(cf.get("name") or "") for cf in cfiles
                    if (ep_of(cf.get("name") or "") or 0) > lib_max_ep and rx.search(str(cf.get("name") or ""))
                ]
                old_leaks = [
                    str(cf.get("name") or "") for cf in cfiles
                    if 0 < (ep_of(cf.get("name") or "") or 0) <= lib_max_ep and rx.search(str(cf.get("name") or ""))
                ]
                if (cep == lib_max_ep or future_hits) and not old_leaks:
                    new_pat = floor_pat
                    new_rep = ""
                    log(f"      已生成防重拉下限守门正则 (仅放行 ep>{lib_max_ep})")
            if not new_pat and need_regen_pat and not overlap_mismatch and lib_max_ep == 0:
                new_pat = DEFAULT_MEDIA_GUARD_PATTERN
                new_rep = ""
            if not new_pat:
                log(f"  #{tid} {core[:22]} 候选异名且无法安全生成防重拉规则，跳过以防双份重拉")
                continue

        if new_pat:
            rx = re.compile(new_pat, re.I)
            accepted = [str(cf.get("name") or cf.get("file_name") or "") for cf in cfiles
                        if rx.search(str(cf.get("name") or cf.get("file_name") or ""))]
            if (not api_pattern_fits(new_pat)
                    or len(new_pat.encode()) > 255
                    or any(ep_of(filename) is not None and ep_of(filename) <= lib_max_ep for filename in accepted)
                    or (cep > lib_max_ep and not any((ep_of(filename) or 0) > lib_max_ep for filename in accepted))):
                log(f"  #{tid} {core[:22]} 未通过真实文件的防重拉/新集双检，保留原源")
                continue

        # 换源前轻量 LLM 名实核验（拦截同名短剧/动态漫/有声小说混入正剧目录）
        try:
            from lib.ft_llm_gate import verify_candidate as _ms_verify
            _ms_cat = "动漫" if "/动漫/" in sp else "电视剧"
            _ms_gate = _ms_verify(sp.rsplit("/", 1)[-1] or name, share_url=curl, share_note=note, files=cfiles, cat=_ms_cat, use_llm=True)
            if not _ms_gate.get("match"):
                log(f"  #{tid} {core[:22]} [LLM-Gate 拦截换源] {_ms_gate.get('reason')}")
                continue
        except Exception as exc:
            log(f"  #{tid} {core[:22]} gate=dependency_error error_type={type(exc).__name__}; 保留原源")
            continue

        log(f"  #{tid} {core[:22]} 基线 ep={baseline_ep}{' (原链已死)' if cur_dead else ''}{' [1080p→4K升档]' if is_4k_upg else ''} -> 新源 ep={cep}")
        if not APPLY:
            switched += 1
            continue

        if _apply_switch_with_lock(
            tid, core, cur_url, curl, cur_dead, baseline_ep, cep, lib_max_ep, new_pat, new_rep, state, baseline=t,
            allow_stalled=ALLOW_STALLED
        ):
            switched += 1
        time.sleep(0.6)

    if APPLY and (checked_this_run or reject_updates):
        _active_ids = None if ONLY else {t.get("id") for t in cand_tasks if t.get("id")}
        _save_state_merged(
            state,
            checked_updates=checked_this_run or None,
            active_tids=_active_ids,
            reject_updates=reject_updates or None,
        )
    dead_cache.save()
    standby.save()
    gate_mark()
    log("=== multisrc v2 完成：检查 %d 个，%s %d 个（分频跳过 %d，负缓存跳过 %d）===" % (
        checked, "切换" if APPLY else "可切换", switched, skipped_cadence, skipped_negcache))
    return 0


if __name__ == "__main__":
    sys.exit(main())
