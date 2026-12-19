#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ft_chart_sync.py — 榜单驱动 + TMDB 全局去重 + 三盘可用性探测（仅出待审片单，绝不自动跨盘中转）.

能力:
1. 拉取豆瓣热门/高分榜（华语/欧美/日韩电影 & 国产/欧美/日韩剧），严格过滤未开分(rating=0)与低分冷门片及 TC/TS/CAM/枪版关键词；
2. 按 (media_type, tmdb_id) 与 139 lsdir_cache + strm/ + NFO 全库精准去重（杜绝重复转存与双年份错刮）；
3. 仅检查 139(mobile) / 光鸭(guangya) / 115 + 磁力(magnet/ed2k) 可用性（严格忽略夸克及其他网盘，UTF-8 容错解码）；
4. 输出结构化缺口清单 _fill/chart_gap_queue.json，可选经 lib/ft_personal_outbox.py 投递个人飞书四色卡汇总供人工确认。
"""
from __future__ import annotations

import argparse
import datetime
import json
import os
import re
import sqlite3
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

PROJ = Path(os.environ.get("FT_BASE_DIR") or Path(__file__).resolve().parents[1])
sys.path.insert(0, str(PROJ / "scripts"))

from lib.ft_clients import CasxClient  # noqa: E402
from lib.ft_env import pansou_url as _env_pansou_url  # noqa: E402
from lib.ft_tmdb import TMDBHelper  # noqa: E402
from lib.ft_naming import edition_key  # noqa: E402
from lib.ft_content_filter import evaluate_content, expand_title_aliases  # noqa: E402

POLICY_PATH = PROJ / "ft_policy.json"
QUEUE_PATH = PROJ / "_fill/chart_gap_queue.json"
DB_PATH = PROJ / "data/app.db"
STRM_DIR = PROJ / "strm"
PANSOU_API = _env_pansou_url() + "/api/search"
_NO_PROXY = urllib.request.build_opener(urllib.request.ProxyHandler({}))

DEFAULT_BLOCKED_KW = (
    "TC", "TS", "CAM", "HDCAM", "HDTC", "HDTS", "TELECINE", "TELESYNC",
    "枪版", "抢先版", "高清抢先", "尝鲜版", "盗摄", "录屏", "未删减抢先",
    "无字生肉", "机翻", "广告版", "赌博",
)
_CAM_RE = re.compile(
    r"(?:^|[^A-Za-z0-9])(?:HD)?(?:CAM|TS|TC|TELESYNC|TELECINE|SCR|DVDSCR)(?:[^A-Za-z0-9]|$)"
    r"|(?:枪版|抢先版|高清抢先|尝鲜版|盗摄|录屏|无字生肉|澳门新葡京|广告版)",
    re.I,
)


def load_policy() -> dict:
    try:
        return json.loads(POLICY_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}


def is_blocked_release_text(text: str, extra_keywords: list[str] | None = None) -> bool:
    s = str(text or "")
    if _CAM_RE.search(s):
        return True
    for kw in (extra_keywords or ()):
        if len(kw) >= 2 and kw.lower() in s.lower():
            # Avoid false positives on short ASCII tokens inside normal words
            if kw.isascii():
                if re.search(rf"(?:^|[^A-Za-z0-9]){re.escape(kw)}(?:[^A-Za-z0-9]|$)", s, re.I):
                    return True
            else:
                return True
    return False


def build_owned_inventory(strm_dir: Path = STRM_DIR, db_path: Path = DB_PATH) -> tuple[set[tuple[str, int]], set[str]]:
    """Build exact (media_type, tmdb_id) and normalized title sets across strm/, NFOs, and app.db."""
    owned_tmdb: set[tuple[str, int]] = set()
    owned_ek: set[str] = set()

    for cat, mtype_hint in (("电影", "movie"), ("电视剧", "tv"), ("动漫", "tv")):
        base = strm_dir / cat
        if not base.is_dir():
            continue
        for dp, _dns, fns in os.walk(base):
            rel = os.path.relpath(dp, strm_dir)
            bn = os.path.basename(dp)
            ek = edition_key(bn)
            if ek:
                owned_ek.add(ek)
            m_id = re.search(r"\{tmdb-(\d+)\}", bn)
            if m_id:
                owned_tmdb.add((mtype_hint, int(m_id.group(1))))
            for fn in fns:
                if fn.endswith(".nfo"):
                    try:
                        txt = Path(dp, fn).read_text(encoding="utf-8", errors="replace")
                        mt_nfo = "movie" if "<movie>" in txt else ("tv" if "<tvshow>" in txt else mtype_hint)
                        m_tid = re.search(r"<tmdbid>(\d+)</tmdbid>", txt)
                        if m_tid:
                            owned_tmdb.add((mt_nfo, int(m_tid.group(1))))
                        m_title = re.search(r"<title>(.*?)</title>", txt)
                        if m_title:
                            ek2 = edition_key(m_title.group(1))
                            if ek2:
                                owned_ek.add(ek2)
                    except OSError:
                        pass
                elif fn.endswith(".strm"):
                    # Capture movies inside 资源合集系列 / 合集
                    ek3 = edition_key(Path(fn).stem)
                    if ek3 and cat == "电影":
                        owned_ek.add(ek3)

    if db_path.is_file():
        con = None
        try:
            con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5.0)
            con.execute("PRAGMA query_only=ON")
            for (fp,) in con.execute("SELECT full_path FROM drive_account_lsdir_cache WHERE is_dir=1").fetchall():
                if not fp:
                    continue
                bn = os.path.basename(fp.rstrip("/"))
                mt = "movie" if "/电影/" in fp else "tv"
                m_id = re.search(r"\{tmdb-(\d+)\}", bn)
                if m_id:
                    owned_tmdb.add((mt, int(m_id.group(1))))
                ek = edition_key(bn)
                if ek:
                    owned_ek.add(ek)
        except Exception:
            pass
        finally:
            if con is not None:
                con.close()

    return owned_tmdb, owned_ek


def probe_pansou_3drives(
    title: str,
    blocked_kw: list[str] | None = None,
    timeout: int = 18,
    *,
    aliases: list[str] | None = None,
    year: int | None = None,
) -> dict:
    """Read-only PanSou search across primary title + configured aliases (strictly 3 drives + magnet/ed2k)."""
    queries = [title] + [a for a in (aliases or []) if a and a != title]
    allowed_keys = ("mobile", "guangya", "115", "magnet", "ed2k")
    agg: dict[str, list[dict]] = {k: [] for k in allowed_keys}
    seen_urls: dict[str, set[str]] = {k: set() for k in allowed_keys}
    any_ok = False
    last_err = ""

    for q_idx, kw in enumerate(queries):
        u = PANSOU_API + "?kw=" + urllib.parse.quote(kw) + "&res=all"
        try:
            with _NO_PROXY.open(urllib.request.Request(u), timeout=timeout) as r:
                raw = r.read().decode("utf-8", "replace")
            merged = ((json.loads(raw).get("data") or {}).get("merged_by_type") or {})
            any_ok = True
        except Exception as exc:
            last_err = type(exc).__name__
            continue
        short_alias = (q_idx > 0 and len(kw.strip()) <= 2)
        for k in allowed_keys:
            for it in (merged.get(k) or []):
                note = str(it.get("note") or "")
                url = str(it.get("url") or "").strip()
                if not url or url in seen_urls[k] or is_blocked_release_text(note, blocked_kw):
                    continue
                if re.search(r"有声剧|有声书|广播剧|电子书|小说", note):
                    continue
                if q_idx > 0:
                    if kw.lower() not in note.lower():
                        continue
                    if short_alias:
                        if year is not None and str(year) not in note:
                            continue
                        if not re.search(rf"(?:^|[\s《【\[])({re.escape(kw)})(?=$|[\s\(（\]】》])", note):
                            continue
                seen_urls[k].add(url)
                agg[k].append(it)

    if not any_ok:
        return {"ok": False, "error": last_err or "probe_failed", "counts": {}, "recommended_tier": "unknown"}

    counts = {}
    clean_samples = {}
    for k in allowed_keys:
        good = agg[k]
        counts[k] = len(good)
        if good:
            clean_samples[k] = [
                {
                    "note": str(it.get("note") or "")[:90],
                    "has_pwd": bool(it.get("password") or it.get("pwd")),
                    "datetime": str(it.get("datetime") or ""),
                }
                for it in good[:2]
            ]

    if counts.get("mobile", 0) > 0:
        tier = "tier1_139_direct"
    elif counts.get("guangya", 0) > 0 or counts.get("magnet", 0) > 0:
        tier = "tier2_guangya_relay"
    elif counts.get("115", 0) > 0 or counts.get("ed2k", 0) > 0:
        tier = "tier3_115_fallback"
    else:
        tier = "no_3drive_source"

    return {"ok": True, "counts": counts, "samples": clean_samples, "recommended_tier": tier}


def evaluate_candidate(
    title: str,
    media_type: str,
    year: int | None,
    rating: float,
    subtitle: str,
    quality_gate: dict,
    years_filter: set[int] | None,
    *,
    policy: dict | None = None,
    current_year: int | None = None,
) -> tuple[bool, str]:
    """Deterministic quality filter (movies still block rating==0; newly-aired hot CN TV allowed if configured)."""
    if years_filter and year is not None and year not in years_filter:
        return False, f"year_out_of_range:{year}"
    cf_blk, cf_rsn = evaluate_content(title=title, note=subtitle, media_type=media_type, policy=policy)
    if cf_blk:
        return False, f"content_filter:{cf_rsn}"
    if is_blocked_release_text(title + " " + subtitle, quality_gate.get("blocked_release_keywords")):
        return False, "blocked_release_keyword"
    is_cn = any(k in subtitle for k in ("中国大陆", "中国香港", "中国台湾", "中国澳门", "华语", "中国"))
    cur_yr = int(current_year or datetime.date.today().year)
    if media_type == "movie":
        if rating <= 0 and not quality_gate.get("allow_unrated_movie", False):
            return False, "unrated_movie_blocked"
        min_r = float(quality_gate.get("movie_cn_min_rating", 6.5) if is_cn else quality_gate.get("movie_foreign_min_rating", 7.0))
        if rating < min_r:
            return False, f"low_rating:{rating}<{min_r}"
    else:
        if rating <= 0:
            if quality_gate.get("allow_unrated_hot_cn_tv", False) and is_cn and (year is None or year >= cur_yr):
                return True, "unrated_hot_cn_tv_admitted"
            return False, "unrated_tv_blocked"
        min_r = float(quality_gate.get("tv_cn_min_rating", 6.8) if is_cn else quality_gate.get("tv_foreign_min_rating", 7.5))
        if rating < min_r:
            return False, f"low_rating:{rating}<{min_r}"
    return True, "ok"


_MICRO_DRAMA_RE = re.compile(r"微短剧|竖屏短剧|短剧|漫剧", re.I)
_TENTPOLE_RE = re.compile(r"春节档|暑期档|国庆档|贺岁档|票房冠军|院线头部", re.I)


def _is_fresh_air_date(first_air_date: str, year: int | None, max_age_days: int, today: datetime.date | None = None) -> bool:
    ref = today or datetime.date.today()
    s = str(first_air_date or "").strip()[:10]
    if re.match(r"^\d{4}-\d{2}-\d{2}$", s):
        try:
            d = datetime.date.fromisoformat(s)
            delta = (ref - d).days
            return -7 <= delta <= max(1, int(max_age_days))
        except ValueError:
            pass
    return year is not None and int(year) >= ref.year


def classify_auto_approve(
    mtype: str,
    rating: float,
    votes: int,
    subtitle: str,
    auto_cfg: dict,
    *,
    is_tentpole: bool = False,
    year: int | None = None,
    first_air_date: str = "",
    max_unrated_age_days: int = 45,
    today: datetime.date | None = None,
) -> tuple[str, str]:
    """Return (decision, reason): 'auto_approved' | 'pending_approval' | 'filtered'."""
    sub = str(subtitle or "")
    is_cn = any(k in sub for k in ("中国", "华语", "台湾", "香港", "澳门", "国产"))
    if auto_cfg.get("exclude_micro_drama", True) and _MICRO_DRAMA_RE.search(sub):
        return "filtered", "micro_drama_blocked"
    if rating <= 0:
        if mtype == "tv" and is_cn and auto_cfg.get("allow_unrated_hot_cn_tv", False):
            if _is_fresh_air_date(first_air_date, year, max_unrated_age_days, today=today):
                return "auto_approved", "unrated_hot_cn_tv_fresh"
            return "pending_approval", "unrated_cn_tv_older_review"
        return "filtered", "unrated_blocked"

    if mtype == "movie":
        cn_auto = float(auto_cfg.get("movie_cn_min_rating", 7.0))
        cn_tp = float(auto_cfg.get("movie_cn_tentpole_min_rating", 6.5))
        fg_auto = float(auto_cfg.get("movie_foreign_min_rating", 7.5))
        fg_votes = int(auto_cfg.get("movie_foreign_min_votes", 5000))
        band = auto_cfg.get("movie_manual_review_band") or [6.5, 7.0]
        if is_cn:
            if rating >= cn_auto:
                return "auto_approved", f"cn_movie_ge_{cn_auto}"
            if (is_tentpole or _TENTPOLE_RE.search(sub)) and rating >= cn_tp:
                return "auto_approved", f"cn_tentpole_ge_{cn_tp}"
            if float(band[0]) <= rating < float(band[1]):
                return "pending_approval", f"borderline_cn_movie_{band[0]}_{band[1]}"
            return "filtered", f"low_cn_movie:{rating}"
        else:
            if rating >= fg_auto and (votes <= 0 or votes >= fg_votes):
                return "auto_approved", f"foreign_movie_ge_{fg_auto}"
            if rating >= 7.0:
                return "pending_approval", "borderline_foreign_movie"
            return "filtered", f"low_foreign_movie:{rating}"
    else:
        tv_cn = float(auto_cfg.get("tv_cn_min_rating", 7.2))
        tv_fg = float(auto_cfg.get("tv_foreign_min_rating", 7.8))
        if is_cn:
            if rating >= tv_cn:
                return "auto_approved", f"cn_tv_ge_{tv_cn}"
            if rating >= 6.8:
                return "pending_approval", "borderline_cn_tv"
            return "filtered", f"low_cn_tv:{rating}"
        else:
            if rating >= tv_fg:
                return "auto_approved", f"foreign_tv_ge_{tv_fg}"
            if rating >= 7.5:
                return "pending_approval", "borderline_foreign_tv"
            return "filtered", f"low_foreign_tv:{rating}"


def scan_charts(
    *,
    types: set[str],
    years: set[int],
    limit: int = 30,
    probe_pansou: bool = True,
    dry_run: bool = False,
    notify: bool = False,
    auto_enqueue: bool = False,
) -> dict:
    policy = load_policy()
    rp = policy.get("relay_pipeline") or {}
    qgate = rp.get("quality_gate") or {}
    auto_cfg = rp.get("auto_approve") or {}
    owned_tmdb, owned_ek = build_owned_inventory()
    client = CasxClient()
    tmdb = TMDBHelper()

    feeds = []
    if "movie" in types:
        feeds.extend([
            ("movie_hot", "华语", "movie"),
            ("movie_hot", None, "movie"),
            ("movie_top", "华语", "movie"),
            ("movie_top", "欧美", "movie"),
        ])
    if "tv" in types:
        feeds.extend([
            ("tv_drama", "国产剧", "tv"),
            ("tv_drama", "美剧", "tv"),
            ("tv_drama", "韩剧", "tv"),
            ("tv_drama", "日剧", "tv"),
        ])

    gaps = []
    seen_keys: set[str] = set()
    stats = {"scanned": 0, "owned_skipped": 0, "filtered_out": 0, "gaps_found": 0, "feed_errors": []}

    for main_cat, sub_cat, mtype in feeds:
        for start in (0, 20):
            q = {"main_category": main_cat, "start": start}
            if sub_cat:
                q["sub_category"] = sub_cat
            try:
                st, data = client.request("GET", "/media/douban/list?" + urllib.parse.urlencode(q), timeout=25)
            except Exception as exc:
                stats["feed_errors"].append(f"{main_cat}/{sub_cat}:{type(exc).__name__}")
                break
            if st != 200 or not isinstance(data, dict):
                stats["feed_errors"].append(f"{main_cat}/{sub_cat}:http_{st}")
                break
            items = data.get("items") or []
            if not items:
                break
            for it in items:
                stats["scanned"] += 1
                title = str(it.get("title") or "").strip()
                if not title:
                    continue
                sub = str(it.get("card_subtitle") or "")
                try:
                    rating = float((it.get("rating") or {}).get("value") or 0)
                except (TypeError, ValueError):
                    rating = 0.0
                yr = None
                ym = re.search(r"\b(202[0-9])\b", sub)
                if ym:
                    yr = int(ym.group(1))
                elif str(it.get("year") or "").isdigit():
                    yr = int(it["year"])

                ek = edition_key(title)
                if not ek or f"{mtype}:{ek}" in seen_keys:
                    continue
                if ek in owned_ek:
                    stats["owned_skipped"] += 1
                    seen_keys.add(f"{mtype}:{ek}")
                    continue

                ok_q, _reason = evaluate_candidate(title, mtype, yr, rating, sub, qgate, years, policy=policy)
                if not ok_q:
                    stats["filtered_out"] += 1
                    continue

                meta = None
                try:
                    meta = tmdb.lookup(title, prefer_type=mtype)
                except Exception:
                    meta = None
                cf_blk_meta, _cf_rsn_meta = evaluate_content(title=title, note=sub, meta=meta, media_type=mtype, policy=policy)
                if cf_blk_meta:
                    stats["filtered_out"] += 1
                    continue
                tid = int(meta["tmdb_id"]) if (isinstance(meta, dict) and str(meta.get("tmdb_id") or "").isdigit()) else None
                m_yr = int(meta["year"]) if (isinstance(meta, dict) and str(meta.get("year") or "").isdigit()) else yr
                first_air_date = str((meta or {}).get("first_air_date") or "") if isinstance(meta, dict) else ""
                if years and m_yr is not None and m_yr not in years:
                    stats["filtered_out"] += 1
                    continue
                if tid and (mtype, tid) in owned_tmdb:
                    stats["owned_skipped"] += 1
                    seen_keys.add(f"{mtype}:{ek}")
                    continue

                seen_keys.add(f"{mtype}:{ek}")
                if tid:
                    seen_keys.add(f"{mtype}:tmdb:{tid}")

                try:
                    _raw_r = it.get("rating")
                    votes = int((_raw_r.get("count") if isinstance(_raw_r, dict) else 0) or 0)
                except (TypeError, ValueError):
                    votes = 0
                decision, dec_reason = classify_auto_approve(
                    mtype, rating, votes, sub, auto_cfg,
                    year=m_yr, first_air_date=first_air_date,
                    max_unrated_age_days=int(qgate.get("unrated_hot_cn_tv_max_age_days", 45)),
                )
                if decision == "auto_approved" and tid is None:
                    decision, dec_reason = "pending_approval", "missing_tmdb_id_manual_review"
                if decision == "filtered":
                    stats["filtered_out"] += 1
                    continue

                tmdb_status = str((meta or {}).get("status") or "") if isinstance(meta, dict) else ""
                is_ongoing_tv = (mtype == "tv") and (tmdb_status not in ("Ended", "Canceled"))
                aliases = expand_title_aliases(title, policy=policy)[1:]

                ps = (
                    probe_pansou_3drives(title, qgate.get("blocked_release_keywords"), aliases=aliases, year=m_yr)
                    if probe_pansou
                    else {"ok": False, "counts": {}, "recommended_tier": "not_probed"}
                )
                gap_id = f"gap_{mtype}_{tid or ek[:16]}"
                gaps.append({
                    "gap_id": gap_id,
                    "title": title,
                    "aliases": aliases,
                    "media_type": mtype,
                    "year": m_yr,
                    "first_air_date": first_air_date,
                    "tmdb_id": tid,
                    "tmdb_status": tmdb_status,
                    "is_ongoing_tv": is_ongoing_tv,
                    "douban_rating": rating,
                    "douban_votes": votes,
                    "subtitle": sub[:80],
                    "source_feed": f"{main_cat}/{sub_cat or 'all'}",
                    "pansou_3drive": ps.get("counts") or {},
                    "recommended_tier": ps.get("recommended_tier"),
                    "approval_decision": decision,
                    "approval_reason": dec_reason,
                    "status": "approved" if decision == "auto_approved" else "pending_approval",
                })
                if len(gaps) >= limit:
                    break
            if len(gaps) >= limit:
                break
        if len(gaps) >= limit:
            break

    try:
        tmdb.save()
    except Exception:
        pass

    gaps.sort(key=lambda x: (-(x.get("douban_rating") or 0), -(x.get("year") or 0)))
    stats["gaps_found"] = len(gaps)

    auto_actions = {"tier1_created": [], "tier23_enqueued": [], "tv_ongoing_watch": [], "borderline_review": []}
    if auto_enqueue and auto_cfg.get("enabled", False):
        from ft_relay_pipeline import (
            load_ledger, load_relay_policy, search_pansou_3drives,
            create_casx_tier1_task, enqueue_relay_job,
        )
        r_pol = load_relay_policy()
        r_led = load_ledger()
        t1_limit = int(auto_cfg.get("tier1_max_creates_per_scan", 8))
        t1_sleep = float(auto_cfg.get("tier1_throttle_sec", 5))
        unrated_quota = int(auto_cfg.get("unrated_hot_cn_tv_daily_quota", 4))
        ongoing_t23_quota = int(auto_cfg.get("tv_tier23_ongoing_daily_quota", 3))
        t1_done = 0
        unrated_done = 0
        ongoing_t23_done = 0

        for g in gaps:
            if g.get("approval_decision") != "auto_approved":
                auto_actions["borderline_review"].append(g["gap_id"])
                continue
            is_unrated_auto = (g.get("approval_reason") == "unrated_hot_cn_tv_fresh")
            if is_unrated_auto and unrated_done >= unrated_quota:
                g["status"] = "deferred_unrated_quota"
                continue
            ps_full = search_pansou_3drives(
                g["title"],
                qgate.get("blocked_release_keywords"),
                aliases=g.get("aliases"),
                year=g.get("year"),
            )
            handled_t1 = False
            if ps_full.get("mobile") and t1_done < t1_limit:
                t1 = create_casx_tier1_task(
                    g["title"], g.get("year"), g.get("tmdb_id"), g["media_type"],
                    ps_full["mobile"], is_ongoing=bool(g.get("is_ongoing_tv")),
                    dry_run=dry_run, trigger_run=not dry_run,
                )
                if t1.get("ok"):
                    handled_t1 = True
                    g["dispatch_result"] = t1
                    g["status"] = "tier1_dispatched" if not dry_run else "dry_run_tier1"
                    auto_actions["tier1_created"].append({"title": g["title"], "media_type": g["media_type"], "status": t1.get("status"), "task_id": t1.get("task_id")})
                    if not dry_run and t1.get("status") == "TIER1_CREATED":
                        t1_done += 1
                        time.sleep(t1_sleep)
            if handled_t1:
                continue

            _is_cn_gap = any(k in str(g.get("subtitle") or "") for k in ("中国", "华语", "台湾", "香港", "澳门", "国产"))
            _has_cloud_t23 = bool(ps_full.get("guangya") or ps_full.get("115"))
            _allow_ongoing_now = (
                bool(auto_cfg.get("tv_tier23_allow_ongoing_hot_cn", False))
                and _is_cn_gap
                and _has_cloud_t23
                and ongoing_t23_done < ongoing_t23_quota
            )
            if g["media_type"] == "tv" and auto_cfg.get("tv_tier23_completed_only", True) and g.get("is_ongoing_tv") and not _allow_ongoing_now:
                g["status"] = "pending_tier1_watch"
                auto_actions["tv_ongoing_watch"].append(g["title"])
                continue
            if not dry_run:
                enq = enqueue_relay_job(
                    r_led, r_pol,
                    title=g["title"], year=g.get("year"), tmdb_id=g.get("tmdb_id"), media_type=g["media_type"],
                    source_mode="auto", priority="normal", reason=f"auto_approve:{g.get('approval_reason')}",
                    aliases=g.get("aliases"),
                )
                if enq.get("ok"):
                    g["status"] = "enqueued_night_relay"
                    g["relay_job_id"] = enq.get("job_id")
                    auto_actions["tier23_enqueued"].append({"title": g["title"], "job_id": enq.get("job_id"), "dedup": enq.get("dedup")})
                    if not enq.get("dedup"):
                        if is_unrated_auto:
                            unrated_done += 1
                        if g.get("is_ongoing_tv"):
                            ongoing_t23_done += 1
            else:
                g["status"] = "dry_run_night_relay"
                auto_actions["tier23_enqueued"].append({"title": g["title"], "mode": "dry_run"})
                if is_unrated_auto:
                    unrated_done += 1
                if g.get("is_ongoing_tv"):
                    ongoing_t23_done += 1

    result = {
        "schema": "ft.chart_gap_queue.v2",
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S+08:00"),
        "mode": "dry_run" if dry_run else "saved",
        "years": sorted(years),
        "types": sorted(types),
        "auto_enqueue": bool(auto_enqueue and auto_cfg.get("enabled", False)),
        "stats": stats,
        "auto_actions": auto_actions,
        "items": gaps,
    }

    if not dry_run:
        QUEUE_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = QUEUE_PATH.with_name(f".{QUEUE_PATH.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.chmod(tmp, 0o640)
        os.replace(tmp, QUEUE_PATH)

    borderline = [g for g in gaps if g.get("approval_decision") == "pending_approval"]
    new_t1 = [x for x in auto_actions["tier1_created"] if x.get("status") == "TIER1_CREATED"]
    new_t23 = [x for x in auto_actions["tier23_enqueued"] if not x.get("dedup")]
    if notify and not dry_run and (borderline or new_t1 or new_t23):
        try:
            from lib.ft_personal_outbox import enqueue as outbox_enqueue
            day_key = f"chart_gap_sync:{datetime.date.today().isoformat()}"
            lines = [f"【家庭影院高分榜单同步】Tier1直存 {len(new_t1)} 部 | 排入夜间队列 {len(new_t23)} 部 | 边缘待人工确认 {len(borderline)} 部"]
            for x in new_t1[:6]:
                lines.append(f"  ⚡ Tier1(139): {x['title']} (task#{x.get('task_id')})")
            for x in new_t23[:6]:
                lines.append(f"  🌙 夜间队列: {x['title']} ({x.get('job_id')})")
            for idx, g in enumerate(borderline[:8], 1):
                lines.append(
                    f"  🤔 待审{idx}. [{g['media_type']}] {g['title']} ({g.get('year') or '?'}) 豆瓣{g['douban_rating']} "
                    f"→ {g['recommended_tier']} | id={g['gap_id']}"
                )
            if borderline:
                lines.append("边缘片请用 ft_gap_cli.py approve --id <gap_id> --confirm 确认放行。")
            outbox_enqueue(str(PROJ), "\n".join(lines), category="chart_gap_weekly", event_key=day_key)
            result["notified_outbox"] = True
        except Exception as exc:
            result["notified_outbox"] = False
            result["notify_error"] = type(exc).__name__

    return result


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--type", default="movie,tv", help="comma-separated: movie,tv")
    ap.add_argument("--year", default="2025,2026", help="comma-separated years")
    ap.add_argument("--limit", type=int, default=25)
    ap.add_argument("--no-pansou", action="store_true")
    ap.add_argument("--notify", action="store_true", help="enqueue summary to personal_feishu_outbox")
    ap.add_argument("--auto-enqueue", action="store_true", help="auto-dispatch high-rated gaps per ft_policy.json")
    args = ap.parse_args(argv)

    types = {t.strip() for t in args.type.split(",") if t.strip() in ("movie", "tv")} or {"movie", "tv"}
    years = {int(y.strip()) for y in args.year.split(",") if y.strip().isdigit()}
    res = scan_charts(
        types=types,
        years=years,
        limit=max(1, min(100, args.limit)),
        probe_pansou=not args.no_pansou,
        dry_run=args.dry_run,
        notify=args.notify,
        auto_enqueue=args.auto_enqueue,
    )
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print(
            f"[ft_chart_sync] mode={res['mode']} scanned={res['stats']['scanned']} "
            f"owned={res['stats']['owned_skipped']} filtered={res['stats']['filtered_out']} "
            f"gaps={res['stats']['gaps_found']}"
        )
        for g in res["items"][:15]:
            print(f"  - {g['gap_id']} | {g['title']} ({g['year']}) rat={g['douban_rating']} | {g['recommended_tier']} | {g['pansou_3drive']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
