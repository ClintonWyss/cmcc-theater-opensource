#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""追更盲区自动补缺器 (gapscan v2, 2026-11-18 Phase-2 升级版)

彻底修复 v1 跟踪 801 任务却『0 次自动补缺』的瘫痪缺陷：
1. 搜索词改为按剧名核心词搜索（不再搜极窄的『剧名 N+1』），且优先读取 lagwatch 已发现滞后项与 StandbySourceStore 热备池；
2. 解除『无 pattern 任务一律放弃补缺』的死锁：建临时补缺任务时自动生成『精确缺失集号白名单 pattern（逐文件匹配内部缺集和连续新集）』，
   即便主任务无 pattern 也能安全精准只拉缺失新集、绝不重拉历史旧集！
3. 增加 4K 画质不降级校验，补完仅触发增量缓存刷新 + 轻量 STRM 后置钩子（不再跑 4 分钟全量 maintain）。
"""
import datetime
import fcntl
import json
import os
import re
import subprocess
import sys
import time
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from lib.ft_preview_cache import cached_preview
from lib.ft_common import (
    CircuitBreaker139,
    CasxClient,
    DeadShareCache,
    OpenListClient,
    PROJ,
    StandbySourceStore,
    atomic_write_json,
    core_name,
    ep_of,
    extract_share_id,
    is_4k_source,
    schedule_tier,
    season_of,
)
from lib.ft_env import pansou_url as _env_pansou_url

STATE = os.path.join(PROJ, "gapscan_state.json")
LOG = os.path.join(PROJ, "gapscan.log")
WATCH_STATE = os.path.join(PROJ, "watch_state.json")
LAGWATCH_JSON = os.path.join(PROJ, "_fill", "lagwatch.json")
PANSOU = _env_pansou_url() + "/api/search?cloud_types=mobile&kw="
DEADLINE = 210
NOISE = ("预告", "PV", "花絮", "彩蛋", "特辑", "先导", "幕后", "OST", "主题曲", "片尾曲", " MV", "MV_")

CLIENT = CasxClient()
OL = OpenListClient()


def log(m):
    line = f"[{datetime.datetime.now().strftime('%F %T')}] {m}"
    print(line, flush=True)
    try:
        if os.path.exists(LOG):
            st_out = os.fstat(1)
            st_log = os.stat(LOG)
            if st_out.st_ino == st_log.st_ino and st_out.st_dev == st_log.st_dev:
                return
    except OSError:
        pass
    try:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def pansou_search(kw, timeout=13):
    u = PANSOU + urllib.parse.quote(kw)
    with urllib.request.urlopen(u, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", "replace"))


from lib.ft_guards import api139_budget_level, assert_leaf_media_dir, refresh_lsdir_and_wait, _fresh_terminal
from lib.ft_clients import created_task_id, normalize_139_share_url
from lib.ft_safety import SharedLockBusy, acquire_shared_lock, mutation_lock, shared_lock_path
from lib.ft_common import VIDEO_EXTS
from ft_multisrc import ranked_hits, title_matches, series_compatible
from pathlib import Path


def episode(filename):
    # Leading integers 264/265 are episodes only in this unambiguous layout.
    lead = re.fullmatch(r"(264|265)[ ._-]+(?:4k|2160p|1080p)(?:[ ._-].*)?", Path(filename).stem, re.I)
    return int(lead[1]) if lead else ep_of(filename)


def dest_info(savepath):
    leaf = assert_leaf_media_dir(savepath)
    files = []
    for page in range(1, 11):
        data = OL.fs_list('/139' + leaf, page=page, per_page=500, refresh=True, timeout=18)
        if data.get('code') != 200:
            raise ValueError('destination unavailable')
        obj = data['data']
        rows = obj['content']
        if any(x.get('is_dir') for x in rows):
            raise ValueError('nested destination')
        files.extend(rows)
        if len(files) == int(obj['total']):
            break
        if not rows:
            raise ValueError('short page')
    else:
        raise ValueError('incomplete listing')
    videos = [x for x in files if x['name'].lower().endswith(VIDEO_EXTS)]
    names = [x['name'] for x in videos]
    rel = leaf[len('/家庭影院/'):]
    raw = Path(PROJ) / 'strm_raw' / rel
    public = Path(PROJ) / 'strm' / rel
    visible = [p.name for p in raw.glob('*.strm') if not p.name.startswith('.') and (public / p.name).is_file()]
    if not names or not visible or any(not episode(n) for n in names + visible):
        raise ValueError('ambiguous inventory')
    if {Path(n).stem for n in names} != {Path(n).stem for n in visible}:
        raise ValueError('publication pending')
    return names, sum(int(x.get('size') or 0) for x in videos) / len(videos)


def continuity(names, target=None):
    seasons = {season_of(n) for n in names} - {None}
    if len(seasons) > 1 or (target and seasons - {target}):
        raise ValueError('mixed seasons')
    actual = {episode(n) for n in names} - {None, 0}
    if not actual:
        raise ValueError('empty')
    return target or next(iter(seasons), None), actual, set(range(min(actual), max(actual))) - actual


def select_missing(names, files, target, note, lib_4k, average):
    target, actual, holes = continuity(names, target)
    if re.search(r'有声|广播剧|动态漫画|剧场版|特别篇|总集篇|合集|导演剪辑|真人版', note):
        return []
    if season_of(note) not in (None, target or 1):
        return []
    candidates = {}
    for item in files:
        n = str(item.get('name') or item.get('file_name') or '')
        if not n.lower().endswith(VIDEO_EXTS) or any(w in n for w in NOISE) or re.search(r'剧场版|特别篇|总集篇|合集|剪辑|[._-]SP\d*\b', n, re.I):
            continue
        sn = season_of(n)
        if sn not in (None, target or 1) or ((target or 1) > 1 and sn != target):
            return []
        num = episode(n)
        if not num:
            continue
        if num in candidates:
            return []
        candidates[num] = (n, int(item.get('size') or item.get('file_size') or 0))
    if len(set(candidates) & actual) < min(2, len(actual)):
        return []
    wanted = sorted(holes & set(candidates))
    for num in range(max(actual)+1, max(actual)+9):
        if num not in candidates:
            break
        wanted.append(num)
    out = []
    for num in wanted:
        name, size = candidates[num]
        if size <= 0 or size < average * 0.45 or (lib_4k and not is_4k_source(name, size, is_series=True)):
            continue
        if not season_of(name) and target and season_of(note) != target:
            continue
        if len(out) < 8 and _fits_casx_pattern(exact_pattern(out + [name])):
            out.append(name)
    return out


def exact_pattern(names):
    if not names:
        return None
    return '^(?:' + '|'.join(re.escape(n).replace('\\.', '[.]').replace('\\ ', ' ') for n in names) + ')$'


def refresh_arrivals(leaf):
    if not refresh_lsdir_and_wait(CLIENT, leaf, timeout=75, purge_rows=False, log=lambda *a: None):
        return False
    start = datetime.datetime.now().astimezone().isoformat()
    code, _ = CLIENT.request('POST', '/dl302/strm/generate', {}, timeout=20)
    if not 200 <= code < 300:
        return False
    for _ in range(45):
        time.sleep(2)
        code, result = CLIENT.request('GET', '/dl302/strm/generate/status', timeout=10)
        state = _fresh_terminal(result, start) if code == 200 and isinstance(result, dict) else None
        if state in ('completed', 'success'):
            return subprocess.run([sys.executable, os.path.join(PROJ, 'scripts', 'ft_strm_publish.py'),
                                   '--full', '--additive', '--no-hooks'], capture_output=True, timeout=100).returncode == 0
        if state:
            break
    return False


def submit_missing(task, names, best, pattern):
    from casx_autopilot import run_with_backoff
    path = task['savepath']
    with mutation_lock(timeout=12):
        now_names, _ = dest_info(path)
        if set(now_names) != set(names) or api139_budget_level() != 'ok' or CircuitBreaker139().is_open():
            return False
        code, live = CLIENT.request('GET', '/tasks', timeout=15)
        original = next((t for t in live if t.get('id') == task['id']), None) if code == 200 and isinstance(live, list) else None
        if not original or any(original.get(k) != task.get(k) for k in ('enabled','savepath','shareurl','pattern','taskname')):
            return False
        label = f"gapsync-{task['id']}-{int(time.time())}"
        body = dict(taskname=label, shareurl=best['url'], shareurls=[best['url']], savepath=path,
                    pattern=pattern, replace=None, account_choice='__AUTO__', task_type='drama',
                    enabled=True, runweek_mode='manual', runweek=[])
        code, response = CLIENT.request('POST', '/tasks', body, timeout=20)
        tid = created_task_id(response) if 200 <= code < 300 else None
        if not tid or any(x.get('id') == tid for x in live):
            return False
        code, current = CLIENT.request('GET', '/tasks', timeout=15)
        new = next((x for x in current if x.get('id') == tid), None) if code == 200 and isinstance(current,list) else None
        if not new or new.get('taskname') != label:
            return False
        try:
            if any(new.get(k) != body[k] for k in ('pattern','savepath','shareurl')):
                return False
            result = run_with_backoff(CLIENT, tid)
            log(f"  #{tid} run={result}")
        finally:
            CLIENT.request('PATCH', f'/tasks/{tid}', {'enabled':False}, timeout=15)
        if result != 'submitted':
            return False
        return refresh_arrivals(path)


CASX_MAX_PATTERN_CHARS = 180
CASX_MAX_PATTERN_BYTES = 255


def _with_fid(url, fid):
    """为分享链接注入/替换 fid 参数，保留可能存在的 pwd 参数。"""
    base, sep, qs = str(url or "").partition("?")
    if not sep:
        return f"{base}?fid={fid}"
    pairs = [p for p in qs.split("&") if p and not p.startswith("fid=")]
    pairs.append(f"fid={fid}")
    return base + "?" + "&".join(pairs)


def deep_preview(url, dead_cache, depth=0, budget_ref=None, max_depth=3):
    if CircuitBreaker139().is_open() or api139_budget_level() != 'ok':
        return 0, [], url
    if budget_ref and time.time() - budget_ref[0] > DEADLINE:
        return 0, [], url
    st, pv = cached_preview(CLIENT, url, ttl=900, timeout=24)
    if st != 200 or not isinstance(pv, dict):
        if depth == 0:
            dead_cache.mark_if_permanent_dead(url, pv)
        return 0, [], url
    items = pv.get("items") or []
    files = [it for it in items if not (it.get("dir") or it.get("is_dir"))]
    dirs = [it for it in items if (it.get("dir") or it.get("is_dir"))]
    valid_files = [it for it in files if not any(k in str(it.get("name") or "") for k in NOISE)]
    eps = [ep_of(it.get("name") or it.get("file_name") or "") for it in valid_files]
    eps = [e for e in eps if e]
    mx = max(eps) if eps else 0
    if mx == 0 and dirs and depth < max_depth:
        parent = url
        for d in dirs[:3]:
            fid = str(d.get("fid") or "")
            if not fid:
                continue
            if re.search(r'剧场版|广播剧|有声|总集篇|动态漫画|特别篇|电影版', d.get('name') or ''):
                continue
            sub = _with_fid(parent, fid)
            m2, f2, u2 = deep_preview(sub, dead_cache, depth + 1, budget_ref, max_depth=max_depth)
            if m2 > mx:
                mx, valid_files, url = m2, f2, u2
    return mx, valid_files, url


def _digit_cls(a, b):
    if a == b:
        return a
    if int(b) == int(a) + 1:
        return f"[{a}{b}]"
    return f"[{a}-{b}]"


def _prefix_digit(ch, sub):
    return f"{ch}(?:{sub})" if "|" in sub else (ch + sub)


def _same_len_range_regex(a, b):
    n = len(a)
    if n == 1:
        return _digit_cls(a, b)
    if a == b:
        return a
    if a[0] == b[0]:
        return _prefix_digit(a[0], _same_len_range_regex(a[1:], b[1:]))
    if a[1:] == "0" * (n - 1) and b[1:] == "9" * (n - 1):
        tail = "[0-9]" if n == 2 else f"[0-9]{{{n - 1}}}"
        return _digit_cls(a[0], b[0]) + tail
    parts = []
    lo_d, hi_d = int(a[0]), int(b[0])
    mid_lo = lo_d
    if a[1:] != "0" * (n - 1):
        parts.append(_prefix_digit(a[0], _same_len_range_regex(a[1:], "9" * (n - 1))))
        mid_lo = lo_d + 1
    mid_hi = hi_d
    if b[1:] != "9" * (n - 1):
        mid_hi = hi_d - 1
    if mid_lo <= mid_hi:
        tail = "[0-9]" if n == 2 else f"[0-9]{{{n - 1}}}"
        parts.append(_digit_cls(str(mid_lo), str(mid_hi)) + tail)
    if b[1:] != "9" * (n - 1):
        parts.append(_prefix_digit(b[0], _same_len_range_regex("0" * (n - 1), b[1:])))
    return "|".join(parts)


def compact_int_range_regex(lo, hi):
    """将闭区间整数 [lo, hi] 压缩为最短精确数字正则（如 21..26 -> 2[1-6]）。"""
    lo_i, hi_i = int(lo), int(hi)
    if lo_i <= 0 or hi_i < lo_i:
        return None
    parts = []
    cur = lo_i
    while cur <= hi_i:
        dlen = len(str(cur))
        end = min(hi_i, 10 ** dlen - 1)
        parts.append(_same_len_range_regex(str(cur), str(end)))
        cur = end + 1
    return "|".join(parts)


def _fits_casx_pattern(pat):
    return isinstance(pat, str) and len(pat) <= CASX_MAX_PATTERN_CHARS and len(pat.encode("utf-8")) <= CASX_MAX_PATTERN_BYTES


def build_missing_whitelist_pattern(min_ep_exclusive, max_ep_inclusive, sample_files=None):
    r"""生成仅精确匹配 (min_ep_exclusive < ep <= max_ep_inclusive) 正片视频的紧凑白名单正则（严格 <=180 字符且不含 \.）。"""
    lo = int(min_ep_exclusive) + 1
    hi = int(max_ep_inclusive)
    if lo <= 0 or hi < lo or (hi - lo + 1) > 50:
        return None
    alt = compact_int_range_regex(lo, hi)
    if not alt:
        return None
    num_expr = f"(?:{alt})" if "|" in alt else alt
    # 严禁使用 \.（CASX PATCH/POST 会二次转义），统一使用 [.]；全单次展开集号范围控制长度 <=180 字符
    core_pat = (
        rf"(?i)^(?!.*(?:预告|花絮|彩蛋|特辑))"
        rf".*(?:第\s*|s\d{{1,2}}[\W_]?e|(?:^|[\W_])ep?)0*{num_expr}(?!\d|\s*[季部])"
        r".*[.](?:mkv|mp4|iso|ts|m2ts|mov)$"
    )
    bare_pat = (
        rf"(?i)^(?!.*(?:预告|花絮|彩蛋|特辑))"
        rf".*(?:^|[\W_])(?<![^0-9][57][.])0*{num_expr}(?=[\W_]+(?:4k|2160|1080))"
        r".*[.](?:mkv|mp4|iso|ts|m2ts|mov)$"
    )
    full_pat = (
        rf"(?i)^(?!.*(?:预告|花絮|彩蛋|特辑))"
        rf".*(?:第\s*|s\d{{1,2}}[\W_]?e|(?:^|[\W_])(?:ep?|(?<![^0-9][57][.])(?=\d+[\W_]+(?:4k|2160|1080))))0*{num_expr}(?!\d|\s*[季部])"
        r".*[.](?:mkv|mp4|iso|ts|m2ts|mov)$"
    )
    if sample_files:
        names = [str((x.get("name") or x.get("file_name") or "") if isinstance(x, dict) else x) for x in sample_files]
        if any(re.search(core_pat, nm) for nm in names) and _fits_casx_pattern(core_pat):
            return core_pat
        if any(re.search(bare_pat, nm) for nm in names) and _fits_casx_pattern(bare_pat):
            return bare_pat
    if _fits_casx_pattern(full_pat):
        return full_pat
    if _fits_casx_pattern(core_pat):
        return core_pat
    return None


SELF_LOCK = shared_lock_path("gapscan.self.lock", create=False)


def main():
    lock_cm = acquire_shared_lock("gapscan.self.lock", timeout=0)
    try:
        lock_cm.__enter__()
    except (SharedLockBusy, OSError):
        return 0
    try:
        return _main_locked()
    finally:
        lock_cm.__exit__(None, None, None)


def _main_locked():
    if "--force" not in sys.argv and "--only" not in sys.argv:
        from lib.ft_safety import morning_pipeline_busy
        if schedule_tier() == "sleep" or morning_pipeline_busy():
            return 0

    if CircuitBreaker139().is_open():
        log("139 限流熔断开启中，跳过 gapscan")
        return 0

    t0 = time.time()
    budget = [t0]
    dry = "--dry" in sys.argv
    rounds = int(sys.argv[sys.argv.index("--round") + 1]) if "--round" in sys.argv else 4
    only = int(sys.argv[sys.argv.index("--only") + 1]) if "--only" in sys.argv else None

    st_t, tasks = CLIENT.request("GET", "/tasks")
    if st_t != 200 or not isinstance(tasks, list):
        return 0

    wst = json.load(open(WATCH_STATE, encoding="utf-8")) if os.path.exists(WATCH_STATE) else {}
    gst = json.load(open(STATE, encoding="utf-8")) if os.path.exists(STATE) else {}
    dead_cache = DeadShareCache()
    standby = StandbySourceStore()

    lag_ids = set()
    if os.path.exists(LAGWATCH_JSON):
        try:
            for x in (json.load(open(LAGWATCH_JSON, encoding="utf-8")).get("lag") or []):
                for i in (x.get("ids") or [x.get("id")]):
                    if i:
                        lag_ids.add(str(i))
        except Exception:
            pass

    cands = []
    for t in tasks:
        if not isinstance(t, dict) or str(t.get("taskname") or "").startswith("gapsync-") or not t.get("enabled") or t.get("task_type") != "drama":
            continue
        if str(t.get("pattern") or "").strip() == "^NOMATCH$":
            continue
        u = str(t.get("shareurl") or "")
        if "139.com" not in u:
            continue
        sid = extract_share_id(u)
        w = wst.get(sid) or {}
        n = ep_of(w.get("latest")) or (int(w["eps"]) if str(w.get("eps") or "").isdigit() else None)
        if not str(t.get("savepath") or "").startswith(("/家庭影院/电视剧/", "/家庭影院/动漫/")):
            continue
        cname = core_name((t.get("savepath") or "").rsplit("/", 1)[-1]) or core_name(t.get("taskname"))
        if not cname or len(cname) < 2:
            continue
        cands.append({"id": str(t["id"]), "sid": sid, "task": t, "name": cname, "n": n})

    def priority(c):
        prev = gst.get(c['id'], {})
        checked = float(prev.get('last_checked') or 0)
        due = time.time() - checked >= 1800
        return (0 if due and (c['id'] in lag_ids or prev.get('missing')) else 1, checked)
    cands.sort(key=priority)
    if only:
        cands = [c for c in cands if c["id"] == str(only)]
    picked = cands[:rounds]
    log(f"gapscan v2 启动: 候选 {len(cands)} 个, 本轮处理 {len(picked)} (滞后优先={len(lag_ids)})" + (" [dry]" if dry else ""))

    acted = 0
    for c in picked:
        if time.time() - t0 > DEADLINE:
            break
        t, tid, name, n = c["task"], c["id"], c["name"], c["n"]
        if CircuitBreaker139().is_open() or api139_budget_level() != 'ok':
            break
        try:
            names, lib_avg = dest_info(t['savepath'])
            target, actual, holes = continuity(names, season_of((t.get('taskname') or '') + ' ' + t['savepath']))
        except Exception as exc:
            log(f'  #{tid} incomplete inventory {type(exc).__name__}')
            continue
        gst[tid] = dict(last_checked=time.time(), main_latest=max(actual), missing=sorted(holes))
        log(f'  #{tid} max={max(actual)} missing={sorted(holes)[:30]}')
        lib_4k = is_4k_source((t.get('taskname') or '') + ' ' + ' '.join(names[:8]), lib_avg, is_series=True)
        sources = []
        if holes or (n and n > max(actual)):
            sources.append(dict(url=t['shareurl'], note=t['taskname']))
        sources.extend(standby.get_candidates(name, exclude_url=t['shareurl'], dead_cache=dead_cache))
        try:
            mob = pansou_search(name)['data']['merged_by_type'].get('mobile') or []
            sources.extend(ranked_hits(name, mob, 10))
        except Exception:
            pass
        checked = set()
        best = None
        for hit in sources:
            if len(checked) >= 5 or time.time() - t0 > DEADLINE or CircuitBreaker139().is_open() or api139_budget_level() != 'ok':
                break
            note = hit.get('note') or name
            url = hit.get('url') or ''
            if not (urllib.parse.urlsplit(url).hostname or '').endswith('.139.com') or not title_matches(name, note):
                continue
            if not series_compatible(t['taskname'] + ' ' + t['savepath'], note) or dead_cache.is_dead(url):
                continue
            ident = extract_share_id(url)
            if not ident or ident in checked:
                continue
            checked.add(ident)
            url = normalize_139_share_url(url, context_text=note)
            _, files, resolved = deep_preview(url, dead_cache, 0, budget)
            chosen = select_missing(names, files, target, note, lib_4k, lib_avg)
            if not chosen:
                continue
            best = dict(url=resolved, files=chosen)
            break
        if best is None:
            continue
        numbers = sorted(episode(f) for f in best['files'])
        log(f'  #{tid} eligible={numbers}')
        if dry or acted >= 2:
            continue
        acted += 1
        try:
            success = submit_missing(t, names, best, exact_pattern(best['files']))
            gst[tid]['attempted_eps'] = numbers
            gst[tid]['refresh_ok'] = success
        except Exception as exc:
            log(f'  #{tid} pending verification {type(exc).__name__}')
    if dry:
        return 0
    dead_cache.save()
    atomic_write_json(STATE, gst)
    log(f'gapscan checked={len(picked)} attempted={acted} seconds={int(time.time()-t0)}')
    return 0
if __name__ == "__main__":
    sys.exit(main())
