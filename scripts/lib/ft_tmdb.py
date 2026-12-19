#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ft_tmdb.py — TMDB 元数据查询与纪录片/综艺拦截辅助模块。

由 `lib.ft_common` 拆出的 TMDB 领域模块，
`lib.ft_common` 保持 100% 向后兼容重导出。
"""
import json
import os
import re
import sqlite3
import threading
import time
import urllib.parse
import urllib.request

from lib.ft_clients import DB_PATH, TMDB_CACHE_FILE, atomic_write_json
from lib.ft_naming import clean_media_dirname, core_name
from lib.ft_metadata_guard import (episode_count_details_available, episode_count_facts, metadata_conflicts,
                                   needs_episode_count_details, review_record)

BLOCKED_TMDB_GENRE_IDS = frozenset({99, 10763, 10764, 10767})  # Documentary / News / Reality / Talk


def is_blocked_variety_or_doc(meta):
    """基于 TMDB genre_ids 拦截纪录片(99)、新闻(10763)、真人秀(10764)、脱口秀(10767)误入库。"""
    if not isinstance(meta, dict):
        return False
    from lib.ft_content_filter import parse_genre_ids as _parse_gids
    gids = _parse_gids(meta.get("genre_ids"))
    if gids & BLOCKED_TMDB_GENRE_IDS:
        # 动画(16) 若仅带非综艺标签不误杀；纯纪录/真人秀/脱口秀一律拦截
        if 16 in gids and not (gids & {10764, 10767}):
            return False
        return True
    return False


class TMDBHelper:
    """复用 CASX 已配置的 TMDB API Key 查询标准片名、首播年份与官方已播集数（带本地缓存）。"""

    def __init__(self, db_path=DB_PATH, cache_file=TMDB_CACHE_FILE):
        from copy import deepcopy

        self.db_path = db_path
        self.cache_file = cache_file
        self._lock = threading.Lock()
        self.api_key, self.api_base = self._load_cfg()
        self._cache = self._load_cache()
        self._saved_cache = deepcopy(self._cache)
        self._dirty = False
        self.last_review = None

    def _load_cfg(self):
        try:
            con = sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True, timeout=5)
            row = con.execute("SELECT config_json FROM tmdb_settings WHERE id=1").fetchone()
            con.close()
            if row and row[0]:
                cfg = json.loads(row[0])
                return (cfg.get("api_key") or "").strip(), (cfg.get("tmdb_api_base") or "https://api.tmdb.org/3").rstrip("/")
        except Exception:
            pass
        return "", "https://api.tmdb.org/3"

    def _load_cache(self):
        try:
            with open(self.cache_file, encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}

    def save(self):
        from copy import deepcopy
        import fcntl
        import os

        with self._lock:
            if self._dirty:
                # Serialize read/merge/publish across instances and processes.
                # Only locally changed keys may override the latest disk state;
                # unchanged entries in a stale snapshot must not roll it back.
                changes = {key: value for key, value in self._cache.items()
                           if key not in self._saved_cache or value != self._saved_cache[key]}
                lock_path = os.fspath(self.cache_file) + ".lock"
                os.makedirs(os.path.dirname(os.path.abspath(lock_path)), exist_ok=True)
                with open(lock_path, "a+", encoding="utf-8") as lock:
                    fcntl.flock(lock, fcntl.LOCK_EX)
                    try:
                        with open(self.cache_file, encoding="utf-8") as cache:
                            merged = json.load(cache)
                    except FileNotFoundError:
                        merged = {}
                    if not isinstance(merged, dict):
                        raise ValueError("TMDB cache must be an object")
                    merged.update(changes)
                    atomic_write_json(self.cache_file, merged)
                    self._cache = merged
                    self._saved_cache = deepcopy(merged)
                    self._dirty = False

    def lookup(self, title, prefer_type="tv", ttl_hours=18):
        self.last_review = None
        if not self.api_key or not title:
            return None
        _want_anime = bool(re.search(r"动画版?|动漫|国漫|日漫|\bAnime\b", str(title or ""), re.I))
        _want_live = bool(re.search(r"真人版?", str(title or "")))
        _ck_suffix = ":anime" if _want_anime else (":live" if _want_live else "")
        ck = f"{prefer_type}:{core_name(title)}{_ck_suffix}"
        if not ck or ck.startswith(":") or (":" + _ck_suffix) == ck:
            return None
        now = time.time()
        with self._lock:
            cached = self._cache.get(ck)
        if isinstance(cached, dict) and now - float(cached.get("ts") or 0) < ttl_hours * 3600:
            if needs_episode_count_details([title], cached):
                try:
                    u = f"{self.api_base}/tv/{cached['tmdb_id']}?api_key={self.api_key}&language=zh-CN"
                    with urllib.request.urlopen(urllib.request.Request(u), timeout=10) as r:
                        details = json.loads(r.read().decode("utf-8", "replace"))
                    cached = dict(cached, status=details.get("status"), **episode_count_facts(details))
                    if not episode_count_details_available([title], cached):
                        raise ValueError("episode total facts incomplete")
                except Exception:
                    self.last_review = review_record(title, ["episode_total_facts_unavailable"], [cached])
                    return None
            conflicts = metadata_conflicts(title, cached)
            if not episode_count_details_available([title], cached):
                conflicts.append("episode_total_facts_unavailable")
            if conflicts:
                self.last_review = review_record(title, conflicts, [cached])
                return None
            with self._lock:
                if cached != self._cache.get(ck):
                    self._cache[ck] = cached
                    self._dirty = True
            return cached

        q = clean_media_dirname(title)
        q = re.sub(r"\s*\(\d{4}\)\s*$", "", q)
        q = re.sub(r"[（(]\s*(?:动画版?|真人版?|TV版)\s*[)）]\s*$", "", q, flags=re.I)
        q = re.sub(r"\s*[·・\-_]?\s*(?:动画版|真人版|TV版)\s*$", "", q, flags=re.I)
        q = re.sub(r"\s*第[一二三四五六七八九十\d]+季\s*$", "", q).strip()
        if not q:
            return None

        ym_q = re.search(r"(?<!\d)((?:19|20)\d{2})(?!\d)", str(title or ""))
        hint_year = int(ym_q.group(1)) if ym_q else None
        order = ("tv", "movie") if prefer_type != "movie" else ("movie", "tv")
        query_variants = [q]
        _sub_split = re.split(r"[·・：:]", q, maxsplit=1)
        if len(_sub_split) == 2:
            _base_q = _sub_split[0].strip()
            _tail_q = _sub_split[1].strip()
            if len(_base_q) >= 2 and re.search(r"季|篇|番外|特别|传承|探案|续|重映|典藏", _tail_q):
                if _base_q not in query_variants:
                    query_variants.append(_base_q)

        rejected = []
        for q_try in query_variants:
            target_cn = core_name(q_try)
            if not target_cn:
                continue
            for mtype in order:
                try:
                    u = f"{self.api_base}/search/{mtype}?api_key={self.api_key}&language=zh-CN&query={urllib.parse.quote(q_try)}"
                    with urllib.request.urlopen(urllib.request.Request(u), timeout=10) as r:
                        results = json.loads(r.read().decode("utf-8", "replace")).get("results") or []
                    scored = []
                    for idx, row in enumerate(results[:10]):
                        nm = (row.get("name") or row.get("title") or "").strip()
                        orig = (row.get("original_name") or row.get("original_title") or "").strip()
                        rcn = core_name(nm)
                        ocn = core_name(orig)
                        exact = (rcn == target_cn or ocn == target_cn)
                        sub_ok = (not exact) and len(target_cn) >= 3 and (target_cn in rcn or rcn in target_cn)
                        if not (exact or sub_ok):
                            continue
                        dt_str = row.get("first_air_date") or row.get("release_date") or ""
                        year = int(dt_str[:4]) if len(dt_str) >= 4 and dt_str[:4].isdigit() else None
                        yr_match = (hint_year is not None and year is not None and abs(year - hint_year) <= 1)
                        _gids = row.get("genre_ids") or []
                        _genre_bonus = 1 if ((_want_anime and 16 in _gids) or (_want_live and 16 not in _gids)) else 0
                        candidate = {"tmdb_id": row.get("id"), "media_type": mtype,
                                     "title": nm, "year": year, "genre_ids": _gids}
                        conflicts = metadata_conflicts(title, candidate)
                        if conflicts:
                            rejected.append((candidate, conflicts))
                            continue
                        scored.append((1 if exact else 0, _genre_bonus, 1 if yr_match else 0, -abs(len(rcn) - len(target_cn)), -idx, row, nm, year, dt_str))
                    if not scored:
                        continue
                    scored.sort(key=lambda x: x[:5], reverse=True)
                    if len(scored) > 1 and scored[0][:4] == scored[1][:4] and scored[0][5].get("id") != scored[1][5].get("id"):
                        candidates = [{"tmdb_id": x[5].get("id"), "title": x[6], "year": x[7], "media_type": mtype} for x in scored[:5]]
                        self.last_review = review_record(title, ["ambiguous_equal_candidates"], candidates)
                        return None
                    for _ex, _gb, _ym, _ld, _ni, row, nm, year, dt_str in scored[:1]:
                        info = {
                            "tmdb_id": row.get("id"),
                            "media_type": mtype,
                            "title": nm or q_try,
                            "year": year,
                            "first_air_date": dt_str,
                            "genre_ids": list(row.get("genre_ids") or []),
                            "status": "Released" if mtype == "movie" else None,
                            "aired_ep": None,
                            "total_ep": None,
                            "ts": int(now),
                        }
                        if mtype == "tv" and row.get("id"):
                            try:
                                u2 = f"{self.api_base}/tv/{row['id']}?api_key={self.api_key}&language=zh-CN"
                                with urllib.request.urlopen(urllib.request.Request(u2), timeout=10) as r2:
                                    det = json.loads(r2.read().decode("utf-8", "replace"))
                                info["status"] = det.get("status")
                                info["total_ep"] = det.get("number_of_episodes")
                                if det.get("first_air_date") and not info.get("first_air_date"):
                                    info["first_air_date"] = det.get("first_air_date")
                                info.update(episode_count_facts(det))
                                last_air = det.get("last_episode_to_air") or {}
                                if last_air.get("episode_number"):
                                    info["aired_ep"] = int(last_air["episode_number"])
                                    info["aired_season"] = int(last_air.get("season_number") or 1)
                            except Exception:
                                pass
                        conflicts = metadata_conflicts(title, info)
                        if not episode_count_details_available([title], info):
                            conflicts.append("episode_total_facts_unavailable")
                        if conflicts:
                            self.last_review = review_record(title, conflicts, [info])
                            return None
                        with self._lock:
                            self._cache[ck] = info
                            self._dirty = True
                        return info
                except Exception:
                    continue
            if rejected:
                break
        if rejected:
            self.last_review = review_record(title, [r for _, reasons in rejected for r in reasons], [x for x, _ in rejected])
        return None

