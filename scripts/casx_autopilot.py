#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""CASX 全自动追新与 4K 洗版引擎（autopilot v4, 2026-11-18 Phase-2 全品类升级版）

核心能力：
1. 全品类豆瓣榜单覆盖（接管已停用的黑盒内置豆瓣订阅）：
   - 国产大陆热剧 (tv_drama, >=6.5)
   - 国漫/日漫新番 (tv_drama + sub_category=动画, >=7.0)
   - 高分欧美/日韩/英剧 (tv_drama 外剧, >=7.5)
   - 院线最新/热门高分电影 (movie_hot + movie_latest, >=6.8, >=2020年)
2. 双通道 139 搜源（CASX suggestions + 本地 PanSou 17080），科学画质优选（正片集数 + 4K/高码优先，不被预告片数量误导）
3. 预验备胎源自动沉淀至 StandbySourceStore；目录名经 TMDB / clean_media_dirname 规范化为『片名 (年份)』适配网易爆米花
4. 内置『1080p -> 4K 高码自动洗版升级 (Quality Upgrade)』：扫描库内近 3 年低码率 1080p 院线片，发现真 4K 高码活源自动升级替换！
"""
import datetime
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from lib.ft_preview_cache import cached_preview, cached_preview_batch
from lib.ft_common import (
    CircuitBreaker139,
    CasxClient,
    DB_PATH,
    DeadShareCache,
    PROJ,
    StandbySourceStore,
    STRM_DIR,
    TMDBHelper,
    atomic_write_json,
    build_known_tmdb_keys,
    clean_media_dirname,
    core_name,
    edition_key,
    tmdb_dedup_key,
    extract_share_id,
    format_filmly_dirname,
    normalize_139_share_url,
    is_4k_source,
    qscore,
    res_tier_of,
    season_of,
)
from lib.ft_naming import VIDEO_EXTS as _VIDEO_EXTS, ep_of as _ep_of, has_explicit_episode_tag as _has_ep_tag, has_invalid_episode_year_tag as _has_bad_yr_ep, is_valid_episode_number as _valid_ep, resolve_media_category
from lib.ft_llm_gate import verify_candidate as _llm_verify
from ft_filmly_normalizer import derive_initial_series_rename as _derive_init_rename

from lib.ft_content_filter import evaluate_content as _cf_evaluate, expand_title_aliases as _expand_aliases, title_matches_candidate_note as _title_matches_note

try:
    import ft_yeargate as _yg
    import ft_varietygate as _vg
except Exception as _gate_imp_err:
    _yg = None
    _vg = None
    print(f"[WARN] gate import failed: {type(_gate_imp_err).__name__}", file=sys.stderr)

from lib.ft_env import pansou_url as _env_pansou_url  # noqa: E402

STATE_PATH = os.path.join(PROJ, "autopilot_state.json")
LOG = os.path.join(PROJ, "autopilot.log")
PANSOU_LOCAL = _env_pansou_url() + "/api/search"
MAX_RESOLVE = 12
BLACK_NOTES = (
    "有声", "广播剧", "母带", "歌曲", "专辑", "伴奏", "课程", "教程",
    "电子书", "写真", "壁纸", "软件", "动态漫画", "有声漫画", "小说", "OST",
    ".7z", ".rar", "压缩包",
)
DEFAULT_MEDIA_GUARD_PATTERN = (
    r"(?i)^(?!.*(?:扫码进群|防失联|公众号|在线文档地址|[-_.]temp[.]|_[0-9]{8}_[0-9]{6}))"
    r"(?!.*[-.](?:7z(?:[.][0-9]+)?|rar|zip|apk|exe|epub|pdf|mp3|flac|wav|m4a|aac|txt|nfo|jpe?g|png|webp|url|torrent)$).+"
)


def arg(name, default):
    if name in sys.argv:
        try:
            return sys.argv[sys.argv.index(name) + 1]
        except IndexError:
            return default
    return default


DRY = "--dry" in sys.argv
LIMIT = int(arg("--limit", "12"))
UPGRADE_LIMIT = int(arg("--upgrade-limit", "2"))
SKIP_UPGRADE = "--no-upgrade" in sys.argv
CLIENT = CasxClient()


def log(msg):
    line = f"[{datetime.datetime.now().strftime('%F %T')}] {msg}"
    if DRY or sys.stdout.isatty():
        print(line, flush=True)
    try:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def load_state():
    if os.path.exists(STATE_PATH):
        try:
            return json.load(open(STATE_PATH, encoding="utf-8"))
        except Exception:
            return {}
    return {}


def pansou_139(kw, diagnostics=None):
    out = []
    try:
        u = f"{PANSOU_LOCAL}?kw={urllib.parse.quote(kw)}&cloud_types=mobile"
        with urllib.request.urlopen(urllib.request.Request(u), timeout=13) as r:
            d = json.loads(r.read().decode("utf-8", "replace"))
        if not isinstance(d, dict) or d.get("success") is False or d.get("code", 200) not in (0, 200, "200"):
            raise ValueError("pansou_application_failure")
        mob = ((d.get("data") or {}).get("merged_by_type") or {}).get("mobile") or []
        for it in mob:
            url = it.get("url") or ""
            note = it.get("note") or ""
            if "139.com" in url and not any(b in note for b in BLACK_NOTES):
                url = normalize_139_share_url(url, context_text=note)
                out.append({"url": url, "note": note, "dt": it.get("datetime") or ""})
    except Exception as exc:
        if diagnostics is not None:
            diagnostics.setdefault("dependency_errors", []).append("pansou:" + type(exc).__name__)
    return out


def search_139_candidates(title, dead_cache, diagnostics=None, *, media_type="tv", year=None):
    raw = []
    from lib.ft_clients import query_variants as _qv
    _pol_path = os.path.join(PROJ, "ft_policy.json")
    _alias_titles = _expand_aliases(title, policy_path=_pol_path)
    queries = []
    for _at in _alias_titles:
        for _q in _qv(_at):
            if _q not in queries:
                queries.append(_q)

    for idx, q_kw in enumerate(queries):
        if idx > 0 and len(raw) >= 4:
            break
        q = urllib.parse.quote(q_kw)
        try:
            sug_src = urllib.parse.quote(os.environ.get("FT_CASX_SUGGESTION_SOURCES", "pansou,net").strip() or "pansou,net")
            st, sug = CLIENT.request("GET", f"/tasks/suggestions?q={q}&sources={sug_src}&drive_type=cloud139", timeout=25)
        except Exception as exc:
            st, sug = 0, None
            if diagnostics is not None:
                diagnostics.setdefault("dependency_errors", []).append("suggestions:" + type(exc).__name__)
        if (st != 200 or not isinstance(sug, dict) or sug.get("success") is False) and diagnostics is not None:
            diagnostics.setdefault("dependency_errors", []).append(f"suggestions:http_{st}")
        if st == 200 and isinstance(sug, dict):
            for it in sug.get("data", []) or []:
                u = normalize_139_share_url(it.get("shareurl") or "", context_text=it.get("taskname") or "")
                note = it.get("taskname") or ""
                if "139.com" in u and not dead_cache.is_dead(u) and not any(b in note for b in BLACK_NOTES):
                    raw.append({"url": u, "note": note, "dt": it.get("datetime") or ""})
        for it in pansou_139(q_kw, diagnostics=diagnostics):
            if not dead_cache.is_dead(it["url"]):
                raw.append(it)

    seen, uniq = set(), []
    for l in raw:
        sid = extract_share_id(l["url"])
        if not sid or sid in seen:
            continue
        _ok_note, _note_rsn = _title_matches_note(
            title,
            l["note"],
            aliases=_alias_titles[1:],
            media_type=media_type,
            year=year,
        )
        if not _ok_note:
            continue
        seen.add(sid)
        uniq.append(l)

    def pre_score(l):
        n = l["note"]
        s = qscore(n)
        if re.search(r"完结|集全|全集|全\s*\d+\s*集", n):
            s += 12
        return (s, l["dt"])

    uniq.sort(key=pre_score, reverse=True)
    return uniq[:MAX_RESOLVE]


def resolve_links(uniq, dead_cache, diagnostics=None):
    if not uniq:
        return []
    urls = [l["url"] for l in uniq]
    st, resp = cached_preview_batch(CLIENT, urls, ttl=2700, timeout=150)
    by_u = {}
    if (st != 200 or not isinstance(resp, dict) or resp.get("success") is False) and diagnostics is not None:
        diagnostics.setdefault("dependency_errors", []).append(f"preview:http_{st}")
    if st == 200 and isinstance(resp, dict):
        for it in (resp.get("items") or []):
            by_u[it.get("shareurl") or ""] = it
    resolved = []
    for l in uniq:
        it = by_u.get(l["url"])
        if not it:
            st2, r2 = cached_preview_batch(CLIENT, [l["url"]], ttl=2700, timeout=90)
            if (st2 != 200 or not isinstance(r2, dict) or r2.get("success") is False) and diagnostics is not None:
                diagnostics.setdefault("dependency_errors", []).append(f"preview:http_{st2}")
            if st2 == 200 and isinstance(r2, dict) and r2.get("items"):
                it = r2["items"][0]
        if not it or not it.get("ok"):
            if isinstance(it, dict):
                err = str(it.get("error") or it.get("message") or "")
                if diagnostics is not None and re.search(r"timeout|timed out|超时|429|限流|5\d\d|connection|network|连接|网络", err, re.I):
                    diagnostics.setdefault("dependency_errors", []).append("preview:transient_error")
                dead_cache.mark_if_permanent_dead(l["url"], it.get("error") or it.get("message") or "")
            continue
        fid = str(it.get("resolved_pdir_fid") or "").strip()
        prof = it.get("media_profile") or {}
        vc = int(prof.get("video_count") or 0)
        epc = int(prof.get("episode_count") or 0)
        tot = int(prof.get("total_size") or prof.get("max_file_size") or 0)
        if vc <= 0:
            continue
        url = l["url"]
        if fid and fid not in ("0", "root") and "fid=" not in url:
            sep = "&" if ("?" in url.split("#")[-1]) else "?"
            url = f"{url}{sep}fid={fid}"
        resolved.append({
            "url": url,
            "fid": fid,
            "videos": vc,
            "eps": epc or vc,
            "total": tot,
            "note": l["note"],
            "dt": l["dt"],
        })
    return resolved


def rank_resolved(resolved, cat):
    """科学选源：不被多出的预告片/花絮数量欺骗，同进度优先选真 4K 与高单集均码源！"""
    is_movie = (cat == "电影")

    def _key(r):
        avg_b = (r["total"] or 0) / max(1, r["eps"] if not is_movie else 1)
        has_4k = 1 if is_4k_source(r["note"], avg_b, is_series=(not is_movie)) else 0
        qs = qscore(r["note"], avg_b)
        if is_movie:
            # 电影：拒绝多文件杂乱合集充当单片，优先 1~2 文件且体积 >= 2.5GB 的 4K 高码版
            single_ok = 1 if (1 <= r["videos"] <= 3 and r["total"] >= int(2.2 * 1024**3)) else 0
            return (single_ok, has_4k, qs, r["total"], r["dt"])
        # 剧集/动漫：集数相差 1 集以内时（常为预告片差异），4K 高码优先！
        ep_band = (r["eps"] // 2)
        return (ep_band, has_4k, qs, r["eps"], r["total"], r["dt"])

    return sorted(resolved, key=_key, reverse=True)


def repeated_arg(name):
    """Read repeatable per-feed scan caps without changing task quotas."""
    return [sys.argv[i + 1] for i, value in enumerate(sys.argv[:-1]) if value == name]


def _series_title_core(title):
    without_season = re.sub(r"第\s*[一二三四五六七八九十\d]+\s*季|\bSeason\s*\d+\b|\bS\d{1,2}\b", " ", str(title or ""), flags=re.I)
    return core_name(without_season)


def _notfound_delay(year, now):
    return datetime.timedelta(hours=24) if year is not None and int(year) >= now.year - 1 else datetime.timedelta(days=5)


def _retry_blocked(entry, year, now):
    if not isinstance(entry, dict):
        return False
    try:
        ts = datetime.datetime.fromisoformat(entry.get("ts", "2000-01-01T00:00:00"))
        status = entry.get("status")
        if status == "created":
            return now - ts < datetime.timedelta(days=45)
        if status in ("notfound", "dependency_error"):
            retry_at = entry.get("retry_at")
            deadline = datetime.datetime.fromisoformat(retry_at) if retry_at else ts + (
                datetime.timedelta(minutes=30) if status == "dependency_error" else _notfound_delay(year, now))
            return now < deadline
        _terminal_cooldowns = {
            "metadata_review": datetime.timedelta(hours=24),
            "gate_rejected": datetime.timedelta(hours=72),
            "variety_or_doc": datetime.timedelta(days=14),
            "content_filtered": datetime.timedelta(days=14),
            "pre2020": datetime.timedelta(days=30),
        }
        if status in _terminal_cooldowns:
            return now - ts < _terminal_cooldowns[status]
        _terminal_cooldowns = {
            "metadata_review": datetime.timedelta(hours=24),
            "gate_rejected": datetime.timedelta(hours=72),
            "variety_or_doc": datetime.timedelta(days=14),
            "content_filtered": datetime.timedelta(days=14),
            "pre2020": datetime.timedelta(days=30),
        }
        if status in _terminal_cooldowns:
            return now - ts < _terminal_cooldowns[status]
    except (ValueError, TypeError, OverflowError):
        pass
    return False


def _record_discovery_retry(state, candidate, now, reason, dependency=False, errors=None):
    previous = state.get(candidate["st_key"]) or {}
    attempt = 1 + (int(previous.get("attempt", 0)) if previous.get("status") == "dependency_error" else 0)
    delay = (datetime.timedelta(minutes=min(60, 5 * 2 ** min(4, attempt - 1)))
             if dependency else _notfound_delay(candidate.get("year"), now))
    retry_at = (now + delay).isoformat()
    entry = {"ts": now.isoformat(), "status": "dependency_error" if dependency else "notfound",
             "title": candidate["title"], "reason": reason, "retry_at": retry_at}
    if dependency:
        entry["attempt"] = attempt
    if errors:
        entry["dependency_errors"] = list(dict.fromkeys(errors))[:8]
    state[candidate["st_key"]] = entry
    log(f"[{candidate['cat']}]「{candidate['title']}」status={entry['status']} reason={reason} retry_at={retry_at}")


def _feed_items(api_cat, sub_cat, scan_limit, scan_budget=None):
    """Scan at most 3 server pages of 20, independent of untrusted total."""
    seen_ids = set()
    for start in range(0, min(60, max(0, int(scan_limit))), 20):
        remaining = scan_budget[0] if scan_budget is not None else scan_limit - start
        if remaining <= 0:
            break
        rows_allowed = min(20, scan_limit - start, remaining)
        if scan_budget is not None:
            scan_budget[0] -= rows_allowed
        query = {"main_category": api_cat, "start": start}
        if sub_cat:
            query["sub_category"] = sub_cat
        st, data = CLIENT.request("GET", "/media/douban/list?" + urllib.parse.urlencode(query), timeout=45)
        if st != 200 or not isinstance(data, dict) or data.get("success") is False:
            log(f"[discovery] feed={api_cat} start={start} unavailable status={st}")
            break
        items = data.get("items") or []
        for it in items[:rows_allowed]:
            ident = str(it.get("id") or it.get("douban_id") or "")
            if ident and ident in seen_ids:
                continue
            if ident:
                seen_ids.add(ident)
            yield it
        if len(items) < 20:
            break


def fetch_douban_candidates(existing_by_cat, state, now, feed_limits=None):
    # --feed-limit cn_tv=40 (repeatable), hard ceiling remains 60 rows / 3 pages.
    limits = dict(feed_limits or {})
    for value in repeated_arg("--feed-limit"):
        tag, sep, cap = value.partition("=")
        if not sep or not cap.isdigit():
            raise ValueError("--feed-limit requires feed_tag=nonnegative_integer")
        limits[tag] = int(cap)
    feeds = [
        ("tv_drama", "国产剧", "电视剧", "cn_tv", 6.5, 3),
        ("movie_hot", "华语", "电影", "movie_hot", 6.5, 2),
        ("movie_hot", None, "电影", "movie_hot", 6.5, 1),
        ("movie_latest", "华语", "电影", "movie_latest", 6.5, 2),
        ("movie_latest", None, "电影", "movie_latest", 6.5, 1),
        ("tv_drama", "动画", "动漫", "anime", 7.0, 2),
        ("tv_drama", None, "电视剧", "foreign_tv", 7.4, 2),
    ]
    # A parent feed shares its three-page/60-row budget across 华语 and 综合.
    budgets = {tag: [min(60, max(0, int(limits.get(tag, 60))))] for _, _, _, tag, _, _ in feeds}
    cands, seen_ek, picked_ids = [], set(), set()
    for api_cat, sub_cat, target_folder, feed_tag, min_rate, feed_quota in feeds:
        feed_picked = 0
        for it in _feed_items(api_cat, sub_cat, min(60, max(0, int(limits.get(feed_tag, 60)))), scan_budget=budgets[feed_tag]):
            title = (it.get("title") or "").strip()
            if not title:
                continue
            sub = it.get("card_subtitle") or ""
            _raw_rating = it.get("rating")
            try:
                rating = float((_raw_rating.get("value") if isinstance(_raw_rating, dict) else _raw_rating) or 0)
            except (ValueError, TypeError):
                rating = 0.0
            _cn_regions = ("中国大陆", "中国香港", "中国台湾", "中国澳门")
            if feed_tag == "cn_tv" and not any(r in sub for r in _cn_regions):
                continue
            if feed_tag == "foreign_tv" and (any(r in sub for r in _cn_regions) or not any(r in sub for r in ("美国", "英国", "韩国", "日本", "欧美"))):
                continue
            yr = None
            ym = re.search(r"\b(19\d{2}|20[0-3]\d)\b", sub)
            if ym:
                yr = int(ym.group(1))
                if yr < 2020:
                    continue
            if _yg:
                try:
                    if _yg.is_old(title)[0]:
                        continue
                except Exception:
                    pass
            if _vg:
                try:
                    if _vg.is_variety(title + " " + sub)[0]:
                        continue
                except Exception:
                    pass
            _cf_blk, _ = _cf_evaluate(
                title=title,
                note=title + " " + sub,
                media_type=("movie" if target_folder == "电影" else "tv"),
                policy_path=os.path.join(PROJ, "ft_policy.json"),
            )
            if _cf_blk:
                continue
            _cf_blk, _ = _cf_evaluate(
                title=title,
                note=title + " " + sub,
                media_type=("movie" if target_folder == "电影" else "tv"),
                policy_path=os.path.join(PROJ, "ft_policy.json"),
            )
            if _cf_blk:
                continue
            if rating and rating < min_rate:
                continue
            # Phase 2 止损：严禁未开分(rating==0)电影或外剧绕过评分门槛
            if not rating and feed_tag in ("foreign_tv", "movie_hot", "movie_latest"):
                continue
            ek = edition_key(title)
            ident = str(it.get("id") or it.get("douban_id") or "")
            if not ek or ek in seen_ek or (ident and ident in picked_ids) or ek in existing_by_cat.get(target_folder, set()):
                continue
            if target_folder in ("电视剧", "动漫") and any(ek in existing_by_cat.get(cat, set()) for cat in ("电视剧", "动漫")):
                continue
            st_key = f"{target_folder}:{ek}"
            # Cross-category lookup preserves cooldowns after anime/live-action corrections.
            state_keys = [st_key, title]
            if target_folder in ("电视剧", "动漫"):
                state_keys += [f"{cat}:{ek}" for cat in ("电视剧", "动漫")]
            if any(_retry_blocked(state.get(key), yr, now) for key in state_keys):
                continue
            seen_ek.add(ek)
            if ident:
                picked_ids.add(ident)
            cands.append({"title": title, "year": yr, "cat": target_folder, "feed": feed_tag,
                          "rating": rating, "ek": ek, "st_key": st_key})
            feed_picked += 1
            if feed_picked >= feed_quota:
                break
    return cands[:12]


def _cleanup_superseded_after_iso_upgrade(movie_dir, old_name, old_sz, casx_client=None, ol_client=None, probe_fn=None):
    """4K 蓝光 .iso 原盘洗版后的受控清理闭环：
    仅当云端实测新 .iso 存在、体积 >= max(20GB, 3*old_sz) 且通过 302 播放探针可播时，
    先停用指向该目录的电影任务防回弹，再精准删除旧 1080p 文件。返回 (cleaned_bool, reason)。
    """
    from lib.ft_common import OpenListClient as _OL
    from lib.ft_safety import cloud_file_url as _cf_url, probe_media as _probe
    ol = ol_client or _OL()
    client = casx_client or CLIENT
    probe = probe_fn or _probe

    cloud_dir = "/139" + str(movie_dir).rstrip("/")
    resp = ol.request("POST", "/api/fs/list", {"path": cloud_dir, "refresh": True}, timeout=25)
    if not isinstance(resp, dict) or resp.get("code") != 200:
        return False, "cloud_list_failed"
    items = [x for x in ((resp.get("data") or {}).get("content") or []) if not x.get("is_dir")]
    old_exists = any(x.get("name") == old_name for x in items)
    if not old_exists:
        return False, "old_already_gone"
    min_iso = max(int(20.0 * 1024**3), int(old_sz * 3))
    new_isos = [
        x for x in items
        if x.get("name") != old_name
        and str(x.get("name") or "").lower().endswith(".iso")
        and int(x.get("size") or 0) >= min_iso
    ]
    if not new_isos:
        return False, "no_verified_4k_iso"
    keeper = max(new_isos, key=lambda x: int(x.get("size") or 0))
    keeper_path = cloud_dir + "/" + keeper["name"]
    keeper_sz = int(keeper.get("size") or 0)
    live = probe(_cf_url(keeper_path), keeper_sz, timeout=12)
    if not isinstance(live, dict) or live.get("status") != "available" or int(live.get("actual_size") or 0) != keeper_sz:
        return False, f"iso_probe_failed:{(live or {}).get('status')}"

    # 先停用指向该单部电影目录的启用任务，彻底杜绝删旧后回弹
    st_t, tasks = client.request("GET", "/tasks", timeout=20)
    if st_t == 200 and isinstance(tasks, list):
        norm_dir = str(movie_dir).rstrip("/")
        for t in tasks:
            if t.get("enabled") and str(t.get("savepath") or "").rstrip("/") == norm_dir:
                client.request("PATCH", f"/tasks/{t['id']}", {"enabled": False}, timeout=15)

    rm = ol.request("POST", "/api/fs/remove", {"dir": cloud_dir, "names": [old_name]}, timeout=25)
    if isinstance(rm, dict) and rm.get("code") == 200:
        try:
            from lib.ft_guards import purge_lsdir_cache_entries
            purge_lsdir_cache_entries([(cloud_dir, old_name)], db_path=DB_PATH)
        except Exception:
            pass
        return True, f"removed_old={old_name} kept_iso={keeper['name']}({keeper_sz/1024**3:.1f}GB)"
    return False, f"remove_failed:{(rm or {}).get('code')}"


def run_quality_upgrade_pass(state, dead_cache, now):
    """UPG-01: 扫描库内近期(<4.5GB 且非 4K)院线单文件电影，发现真 4K 高码(>=8GB)139 活源时自动洗版升级！"""
    if SKIP_UPGRADE or UPGRADE_LIMIT <= 0:
        return 0
    low_res_movies = []
    try:
        con = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=15)
        rows = con.execute(
            "SELECT full_path, name, size FROM drive_account_lsdir_cache "
            "WHERE is_dir=0 AND full_path LIKE '/家庭影院/电影/%'"
        ).fetchall()
        con.close()
        snap_sizes = {}
        try:
            with open("/tmp/sizes139.json", encoding="utf-8") as _sf:
                snap_sizes = json.load(_sf)
        except Exception:
            snap_sizes = {}
        by_dir = {}
        for fp, nm, sz in rows:
            isz = int(sz or 0)
            if isz <= 0 and isinstance(snap_sizes, dict):
                alt = snap_sizes.get("/139" + str(fp)) or snap_sizes.get(str(fp)) or 0
                if isinstance(alt, (int, float)) and alt > 0:
                    isz = int(alt)
            d = fp.rsplit("/", 1)[0]
            by_dir.setdefault(d, []).append((nm, isz))
        for d, fl in by_dir.items():
            if len(fl) != 1 or "资源合集" in d or "修复合集" in d:
                continue
            nm, sz = fl[0]
            is_disc_or_remux = bool(re.search(r"\.iso(?:\b|$)|remux|原盘|bdmv|uhd[.\s_-]*blu-?ray", nm, re.I))
            # 双阶洗版池（专为网易爆米花原生硬解 4K .iso 原盘优化）：
            # 阶1: <6GB 或非4K 抢先版 -> 升任意真4K高码(>=8GB)；阶2: <14.5GB 早期流媒体4K -> 升 4K 蓝光 .iso 原盘 / REMUX (>=25GB)
            if sz <= 0 or is_disc_or_remux or sz >= int(14.5 * 1024**3):
                continue
            need_remux_tier = (sz >= int(6.0 * 1024**3) or res_tier_of(nm) >= 4)
            leaf = d.rsplit("/", 1)[-1]
            ym = re.search(r"\b(202[3-9])\b", leaf + " " + nm)
            if not ym:
                continue
            ck = f"upg:{core_name(leaf)}"
            prev = state.get(ck)
            if isinstance(prev, dict):
                try:
                    age = (now - datetime.datetime.fromisoformat(prev.get("ts", "2000-01-01T00:00:00"))).days
                    if age < (60 if prev.get("status") == "upgraded" else 10):
                        continue
                except Exception:
                    pass
            low_res_movies.append({"dir": d, "leaf": leaf, "cur_name": nm, "cur_sz": sz, "ck": ck})
    except Exception as e:
        log(f"[upgrade] 读取候选异常: {type(e).__name__}")
        return 0

    upgraded = 0
    for m in low_res_movies[:UPGRADE_LIMIT]:
        title = clean_media_dirname(m["leaf"])
        q_title = re.sub(r"\s*\(\d{4}\)\s*$", "", title).strip()
        uniq = search_139_candidates(q_title + " 4K", dead_cache)
        resolved = resolve_links(uniq, dead_cache)
        need_remux = (m["cur_sz"] >= int(6.0 * 1024**3) or res_tier_of(m["cur_name"]) >= 4)
        min_target_bytes = int(25.0 * 1024**3) if need_remux else max(int(7.5 * 1024**3), int(m["cur_sz"] * 1.85))
        best_4k = [
            r for r in rank_resolved(resolved, "电影")
            if 1 <= r["videos"] <= 2
            and r["total"] >= min_target_bytes
            and is_4k_source(r["note"], r["total"], is_series=False)
            and (not need_remux or re.search(r"\.iso(?:\b|$)|remux|原盘|bdmv|uhd|bluray|blu-ray", r["note"], re.I) or r["total"] >= int(28.0 * 1024**3))
        ]
        if not best_4k:
            state[m["ck"]] = {"ts": now.isoformat(), "status": "no_4k_yet", "cur_gb": round(m["cur_sz"] / 1024**3, 2)}
            continue
        # 4K 洗版前强制走 LLM 名实核验门禁，严防同名老片/错片污染电影目录
        win = None
        ym_m = re.search(r"\b((?:19|20)\d{2})\b", m["leaf"])
        m_yr = int(ym_m.group(1)) if ym_m else None
        for cand_4k in best_4k[:3]:
            st_pv, pv = cached_preview(CLIENT, cand_4k["url"], ttl=2700, timeout=45)
            pv_files = [x for x in ((pv.get("items") if (st_pv == 200 and isinstance(pv, dict)) else []) or []) if not (x.get("is_dir") or x.get("dir"))]
            gate = _llm_verify(q_title, share_url=cand_4k["url"], share_note=cand_4k["note"], files=pv_files, year=m_yr, cat="电影")
            if gate.get("match"):
                win = cand_4k
                break
            log(f"  [LLM-Gate 拦截洗版] {m['leaf']} 跳过可疑4K源 ({gate.get('reason')}): {cand_4k['note'][:40]}")
        if not win:
            state[m["ck"]] = {"ts": now.isoformat(), "status": "upgrade_gate_rejected", "cur_gb": round(m["cur_sz"] / 1024**3, 2)}
            continue
        if DRY:
            log(f"[dry-upgrade] {m['leaf']} ({m['cur_sz']/1024**3:.1f}GB) -> 4K ({win['total']/1024**3:.1f}GB) {win['note'][:50]}")
            continue
        # 创建临时洗版任务转存新 4K 文件至原目录，随后由 dup2 自动淘汰旧 1080p！
        tmp_payload = {
            "taskname": f"upgrade4k-{q_title[:24]}",
            "shareurl": win["url"],
            "shareurls": [win["url"]],
            "savepath": m["dir"],
            "pattern": DEFAULT_MEDIA_GUARD_PATTERN,
            "account_choice": "__AUTO__",
            "task_type": "drama",
            "enabled": True,
            "runweek_mode": "manual",
            "runweek": [],
        }
        st_c, r_c = CLIENT.request("POST", "/tasks", tmp_payload)
        tid = (r_c.get("id") or (r_c.get("data") or {}).get("id")) if isinstance(r_c, dict) else None
        if 200 <= st_c < 300 and tid:
            transferred = 0
            try:
                st_r, r_run = CLIENT.request("POST", f"/tasks/{tid}/run", {}, timeout=300)
                if not (200 <= st_r < 300):
                    log(f"  [4K洗版] 触发临时任务 #{tid} 失败: HTTP {st_r} {str(r_run)[:120]}")
                else:
                    cnt = ((r_run.get("result") or {}).get("counts") or {}) if isinstance(r_run, dict) else {}
                    transferred = int(cnt.get("transferred") or 0)
            finally:
                CLIENT.request("DELETE", f"/tasks/{tid}", timeout=60)
            if transferred > 0:
                upgraded += 1
                state[m["ck"]] = {
                    "ts": now.isoformat(),
                    "status": "upgraded",
                    "old_gb": round(m["cur_sz"] / 1024**3, 2),
                    "new_gb": round(win["total"] / 1024**3, 2),
                }
                log(f"✨ [4K原盘/高码洗版成功] {m['leaf']}: {m['cur_sz']/1024**3:.1f}GB -> {win['total']/1024**3:.1f}GB ({win['note'][:42]})")
                try:
                    cleaned, creason = _cleanup_superseded_after_iso_upgrade(m["dir"], m["cur_name"], m["cur_sz"])
                    if cleaned:
                        log(f"🧹 [4K ISO 洗版闭环清理] {m['leaf']}: {creason}")
                except Exception as _ce:
                    log(f"[upgrade-iso-cleanup] skip: {type(_ce).__name__}")
                try:
                    subprocess.run(["python3", os.path.join(PROJ, "scripts", "ft_filmly_normalizer.py")], timeout=90, capture_output=True)
                except Exception:
                    pass
                continue
        state[m["ck"]] = {"ts": now.isoformat(), "status": "try_failed"}
    return upgraded


from lib.ft_safety import serialized_main

@serialized_main
def run_with_backoff(client, tid, sleep=time.sleep, db_path=DB_PATH):
    """Only resubmit an explicit busy rejection with no new execution record."""
    from lib.ft_guards import api139_budget_level
    import contextlib
    with contextlib.closing(sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=3)) as db:
        db.execute("pragma query_only=on")
        def state():
            return db.execute("select coalesce(max(case when task_id=? then id end),0), "
                              "count(case when finished_at is null then 1 end) from task_executions", (tid,)).fetchone()
        baseline = state()[0]
        for delay in (0, 2, 6):
            if delay:
                sleep(delay)
            last, active = state()
            if last != baseline or CircuitBreaker139().is_open() or api139_budget_level() != "ok":
                return "deferred"
            if active >= 2:
                continue
            code, body = client.request("POST", f"/tasks/{tid}/run", {}, timeout=90)
            if 200 <= code < 300:
                return "submitted"
            if code not in (409, 503) or not re.search(r"queue.full|busy|队列已满|繁忙", str(body), re.I):
                return "unconfirmed"
        return "deferred"


def main():
    if CircuitBreaker139().is_open() and not DRY:
        log("139 限流熔断开启中，跳过本轮 autopilot")
        return 0

    state = load_state()
    dead_cache = DeadShareCache()
    standby = StandbySourceStore()
    tmdb = TMDBHelper()
    now = datetime.datetime.now()

    st_t, tasks = CLIENT.request("GET", "/tasks")
    if st_t != 200 or not isinstance(tasks, list):
        log(f"WARN 读取任务列表异常 st={st_t}")
        return 1

    existing_by_cat = {"电视剧": set(), "动漫": set(), "电影": set()}
    existing_tmdb = build_known_tmdb_keys(tasks=tasks, strm_dir=STRM_DIR)
    seen_share_ids = set()
    for _t0 in tasks:
        for _u0 in [_t0.get("shareurl")] + list(_t0.get("shareurls") or [] if isinstance(_t0.get("shareurls"), (list, tuple)) else []):
            _sid0 = extract_share_id(_u0)
            if _sid0:
                seen_share_ids.add(_sid0)
    for t in tasks:
        sp = str(t.get("savepath") or "")
        cat = "电影" if "/电影/" in sp else ("动漫" if "/动漫/" in sp else "电视剧")
        for raw in (t.get("taskname"), sp.rsplit("/", 1)[-1]):
            ek = edition_key(raw)
            if ek:
                existing_by_cat[cat].add(ek)

    # 补充扫描本地 strm/ 目录，确保手工入库或合集已有影片也不重复创建
    strm_root = os.path.join(PROJ, "strm")
    for cat in ("电视剧", "动漫", "电影"):
        cp = os.path.join(strm_root, cat)
        if os.path.isdir(cp):
            for d in os.listdir(cp):
                ek = edition_key(d)
                if ek:
                    existing_by_cat[cat].add(ek)

    _ap_feed_limits = {}
    try:
        _ap_pol_f = os.path.join(PROJ, "ft_policy.json")
        if os.path.isfile(_ap_pol_f):
            _ap_pol = json.load(open(_ap_pol_f, encoding="utf-8"))
            if _ap_pol.get("autopilot_movie_discovery_enabled") is False:
                _ap_feed_limits.update({"movie_hot": 0, "movie_latest": 0})
                log("[movie-stop-loss] autopilot 电影发现已按 ft_policy.json 收敛至 ft_chart_sync.py（movie_hot=0, movie_latest=0）")
    except Exception:
        pass
    if _ap_feed_limits:
        cands = fetch_douban_candidates(existing_by_cat, state, now, feed_limits=_ap_feed_limits)[:LIMIT]
    else:
        cands = fetch_douban_candidates(existing_by_cat, state, now)[:LIMIT]
    cand_desc = [c["cat"] + ":" + c["title"] for c in cands]
    log(f"autopilot v4 启动 dry={DRY} limit={LIMIT} 候选={cand_desc}")

    created_ids = []
    for c in cands:
        title, cat = c["title"], c["cat"]
        if c.get("ek") and c["ek"] in existing_by_cat.get(cat, set()):
            continue
        # Fail closed before searching or gate evaluation: feeds are hints, not identity.
        try:
            meta = tmdb.lookup(title, prefer_type=("movie" if cat == "电影" else "tv"))
        except Exception as exc:
            _record_discovery_retry(state, c, now, "metadata:" + type(exc).__name__, dependency=True)
            continue
        problem = None
        target_season = season_of(title)
        explicit_sequel = bool(isinstance(meta, dict) and meta.get("media_type") == "tv" and target_season and target_season > 1)
        if not isinstance(meta, dict) or not meta:
            problem = "metadata_missing"
        else:
            mtype = meta.get("media_type")
            year_raw = str(meta.get("year") or "")
            genres = meta.get("genre_ids")
            if mtype not in ("movie", "tv") or not str(meta.get("tmdb_id") or "").isdigit() or int(meta.get("tmdb_id") or 0) <= 0:
                problem = "metadata_identity_missing"
            elif (cat == "电影") != (mtype == "movie"):
                problem = "media_type_conflict"
            elif not year_raw.isdigit() or not (1900 <= int(year_raw) <= now.year + 1):
                problem = "metadata_year_missing"
            elif not isinstance(genres, list) or not genres or not all(str(g).isdigit() for g in genres):
                problem = "metadata_genres_missing"
            elif not isinstance(meta.get("title"), str) or not meta["title"].strip():
                problem = "metadata_title_missing"
            elif explicit_sequel and (_series_title_core(meta["title"]) != _series_title_core(title) or
                    (season_of(meta["title"]) is not None and season_of(meta["title"]) != target_season)):
                problem = "metadata_season_identity_conflict"
            elif not explicit_sequel and core_name(meta["title"]) != core_name(title):
                problem = "metadata_title_conflict"
            elif explicit_sequel and (not str(c.get("year") or "").isdigit() or not 2020 <= int(c["year"]) <= now.year + 1):
                problem = "season_year_missing"
        if problem:
            state[c["st_key"]] = {"ts": now.isoformat(), "status": "metadata_review", "reason": problem, "title": title}
            log(f"[{cat}]「{title}」metadata_review reason={problem}")
            continue
        # TMDB TV year is series first-air year, not a later season release year.
        # Only explicitly numbered new seasons may use the feed season year.
        yr = int(c["year"]) if explicit_sequel else int(meta["year"])
        tmdb_id = meta["tmdb_id"]
        from lib.ft_common import is_blocked_variety_or_doc as _ap_is_var_doc
        if _ap_is_var_doc(meta):
            log(f"[{cat}]「{title}」TMDB 实测为纪录片/综艺，跳过")
            state[c["st_key"]] = {"ts": now.isoformat(), "status": "variety_or_doc", "title": title}
            continue
        _ap_cf_blk, _ap_cf_rsn = _cf_evaluate(
            title=title,
            note=title,
            meta=meta,
            media_type=meta.get("media_type", "tv"),
            policy_path=os.path.join(PROJ, "ft_policy.json"),
        )
        if _ap_cf_blk:
            log(f"[{cat}]「{title}」内容过滤器拦截({_ap_cf_rsn})，跳过")
            state[c["st_key"]] = {"ts": now.isoformat(), "status": "content_filtered", "reason": _ap_cf_rsn, "title": title}
            continue
        if yr < 2020:
            log(f"[{cat}]「{title}」TMDB 实测年份 {yr}<2020，跳过")
            state[c["st_key"]] = {"ts": now.isoformat(), "status": "pre2020", "year": yr}
            continue
        if not explicit_sequel and c.get("year") is not None and abs(int(c["year"]) - yr) > 1:
            state[c["st_key"]] = {"ts": now.isoformat(), "status": "metadata_review", "reason": "metadata_year_conflict", "title": title}
            log(f"[{cat}]「{title}」metadata_review reason=metadata_year_conflict")
            continue
        # Do not pass feed/note animation hints to the authoritative genre decision.
        final_cat = resolve_media_category(meta, preview_videos=2, default=cat)
        if final_cat != cat:
            log(f"[{cat}->{final_cat}]「{title}」按 TMDB media_type/genre_ids 纠偏")
        cat = final_cat
        c = dict(c, cat=cat, year=yr, st_key=f"{cat}:{c['ek']}")
        if c["ek"] in existing_by_cat.get(cat, set()):
            continue
        diagnostics = {}
        try:
            uniq = search_139_candidates(title, dead_cache, diagnostics=diagnostics, media_type=("movie" if cat == "电影" else "tv"), year=yr)
            resolved = resolve_links(uniq, dead_cache, diagnostics=diagnostics)
        except Exception as exc:
            _record_discovery_retry(state, c, now, "source:" + type(exc).__name__, dependency=True)
            continue
        ranked = rank_resolved(resolved, cat)
        if cat == "电影":
            ranked = [r for r in ranked if r["total"] >= int(2.0 * 1024**3)]
        if not ranked:
            errors = diagnostics.get("dependency_errors") or []
            reason = "dependency_unavailable" if errors else ("empty_search" if not uniq else ("preview_invalid" if not resolved else "threshold_insufficient"))
            _record_discovery_retry(state, c, now, reason, dependency=bool(errors), errors=errors)
            continue
        ap_tk = tmdb_dedup_key(tmdb_id, media_type=meta["media_type"], raw_title=title)
        if ap_tk and ap_tk in existing_tmdb:
            log(f"[{cat}]「{title}」TMDB 主键 {ap_tk} 已在库，跳过重复建单并沉淀热备源")
            for runner_up in ranked[:4]:
                standby.record(title, runner_up["url"], videos=runner_up["videos"], total_bytes=runner_up["total"], note=runner_up["note"])
            state[c["st_key"]] = {"ts": now.isoformat(), "status": "dup_tmdb", "tmdb_key": ap_tk, "title": title}
            continue

        # 轻量 LLM 名实防错守门：依次校验 Top 候选，自动过滤张冠李戴错片/有声书
        main_l = None
        sample_files = []
        source_year_conflict = False
        gate_errors, gate_preview_invalid = list(diagnostics.get("dependency_errors") or []), False
        for cand_r in ranked[:3]:
            try:
                st_pv, pv = cached_preview(CLIENT, cand_r["url"], ttl=2700, timeout=45)
            except Exception as exc:
                gate_errors.append("gate_preview:" + type(exc).__name__)
                continue
            if st_pv != 200 or not isinstance(pv, dict) or pv.get("success") is False:
                gate_errors.append(f"gate_preview:http_{st_pv}")
                continue
            pv_files = [x for x in (pv.get("items") or []) if not (x.get("is_dir") or x.get("dir"))]
            if not pv_files:
                gate_preview_invalid = True
                continue
            source_text = " ".join(str(x.get("name") or x.get("filename") or "") for x in pv_files)
            source_years = {int(value) for value in re.findall(r"(?<!\d)(19\d{2}|20[0-3]\d)(?!\d)", source_text)}
            if source_years and all(abs(value - yr) > 1 for value in source_years):
                source_year_conflict = True
                log(f"[{cat}]「{title}」预览文件年份与元数据冲突，拒绝此源")
                continue
            if cat in ("电视剧", "动漫"):
                _vid_names = [
                    str(x.get("name") or x.get("filename") or "")
                    for x in pv_files
                    if os.path.splitext(str(x.get("name") or x.get("filename") or ""))[1].lower() in _VIDEO_EXTS
                ]
                if _vid_names:
                    if any(_has_bad_yr_ep(vn) for vn in _vid_names):
                        log(f"[{cat}]「{title}」[tv-guard] 预览文件含异常年份集号(>=1900)，拒绝此源")
                        continue
                    if len(_vid_names) == 1 and not _has_ep_tag(_vid_names[0]):
                        log(f"[{cat}]「{title}」[tv-guard] 单体视频缺少明确集号({_vid_names[0][:48]})，疑为网络电影/错片，拒绝此源")
                        continue
                    _tot_ep = meta.get("total_ep") if isinstance(meta, dict) else None
                    _bad_rng = [
                        vn for vn in _vid_names
                        if (_ep_of(vn) is not None and not _valid_ep(_ep_of(vn), tmdb_total_ep=_tot_ep, is_anime=(cat == "动漫")))
                    ]
                    if _bad_rng:
                        log(f"[{cat}]「{title}」[tv-guard] 预览集号超出 TMDB 合理范围({_bad_rng[0][:48]})，拒绝此源")
                        continue
            try:
                gate = _llm_verify(title, share_url=cand_r["url"], share_note=cand_r["note"], files=pv_files, year=yr, cat=cat, tmdb_id=tmdb_id)
            except Exception as exc:
                gate_errors.append("match_gate:" + type(exc).__name__)
                continue
            if not isinstance(gate, dict):
                gate_errors.append("match_gate:invalid_verdict")
                continue
            if gate.get("match"):
                main_l = cand_r
                sample_files = pv_files
                break
            log(f"  [LLM-Gate 拦截]「{title}」reason=match_gate_rejected")
        if not main_l:
            if gate_errors:
                _record_discovery_retry(state, c, now, "dependency_unavailable", dependency=True, errors=gate_errors)
                continue
            if gate_preview_invalid and not source_year_conflict:
                _record_discovery_retry(state, c, now, "preview_invalid")
                continue
            state[c["st_key"]] = {"ts": now.isoformat(), "status": "metadata_review" if source_year_conflict else "gate_rejected",
                                  "reason": "source_year_conflict" if source_year_conflict else "match_gate_rejected", "title": title}
            continue

        for runner_up in ranked[1:5]:
            if runner_up["url"] != main_l["url"]:
                standby.record(title, runner_up["url"], videos=runner_up["videos"], total_bytes=runner_up["total"], note=runner_up["note"])

        folder_name = format_filmly_dirname(title, year=yr, tmdb_id=tmdb_id)
        savepath = f"/家庭影院/{cat}/{folder_name}"
        task_pat, task_rep = DEFAULT_MEDIA_GUARD_PATTERN, None
        if sample_files:
            if cat != "电影":
                p0, r0 = _derive_init_rename(clean_media_dirname(title, year=yr), season_num=(season_of(title) or 1), sample_files=sample_files)
            else:
                from ft_filmly_normalizer import derive_initial_movie_rename as _derive_movie_rename
                p0, r0 = _derive_movie_rename(folder_name, sample_files=sample_files)
            if p0 and r0:
                task_pat, task_rep = p0, r0

        payload = {
            "taskname": folder_name,
            "shareurl": main_l["url"],
            "shareurls": [main_l["url"]],
            "savepath": savepath,
            "pattern": task_pat,
            "replace": task_rep,
            "account_choice": "__AUTO__",
            "task_type": "drama",
            "enabled": True,
            "skip_transferred_history": "follow",
            "ignore_extension": True,
            "sort_index": 1,
            "runweek_mode": "manual",
            "runweek": [],
        }
        main_sid = extract_share_id(main_l["url"])
        if main_sid and main_sid in seen_share_ids:
            log(f"[{cat}]「{folder_name}」share_id={main_sid} 已有/本轮已占，跳过重复建单")
            continue
        if DRY:
            log(f"[dry] 将创建 [{cat}]「{folder_name}」eps={main_l['eps']} {main_l['total']/1024**3:.1f}GB note={main_l['note'][:45]}")
            continue

        st_c, resp = CLIENT.request("POST", "/tasks", payload)
        if 200 <= st_c < 300:
            from lib.ft_clients import created_task_id as _created_tid
            tid = _created_tid(resp)
            if tid is None:
                log(f"⚠️ create_unknown「{folder_name}」: 未解析到正整数任务ID，暂不记账与触发")
                continue
            created_ids.append(tid)
            if main_sid:
                seen_share_ids.add(main_sid)
            existing_by_cat[cat].add(c["ek"])
            if ap_tk:
                existing_tmdb[ap_tk] = folder_name
            state[c["st_key"]] = {
                "ts": now.isoformat(),
                "status": "created",
                "task_id": tid,
                "url": main_l["url"],
                "videos": main_l["videos"],
                "gb": round(main_l["total"] / 1024**3, 1),
            }
            log(f"✅ 已创建 [{cat}]「{folder_name}」(#{tid}) 集数={main_l['eps']} 体积={main_l['total']/1024**3:.1f}GB")
        else:
            log(f"❌ 创建失败「{folder_name}」: {st_c} {str(resp)[:160]}")

    upgraded_n = run_quality_upgrade_pass(state, dead_cache, now)

    if created_ids and not DRY:
        try:
            subprocess.run(["python3", os.path.join(PROJ, "scripts", "ft_workflow_sync.py"), "--force"], timeout=60, capture_output=True)
        except Exception:
            pass
        for tid in created_ids:
            try:
                result = run_with_backoff(CLIENT, tid)
                log(f"task #{tid} initial run {result}")
            except Exception as exc:
                log(f"task #{tid} initial run unconfirmed {type(exc).__name__}")

    dead_cache.save()
    standby.save()
    tmdb.save()
    if not DRY:
        atomic_write_json(STATE_PATH, state)
    log(f"完成：新建 {len(created_ids)} 个任务，4K洗版升级 {upgraded_n} 部；累计状态 {len(state)} 条")
    return 0


if __name__ == "__main__":
    sys.exit(main())
