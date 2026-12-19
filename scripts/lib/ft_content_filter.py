#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ft_content_filter.py — Unified content admission filter and title alias resolver (stdlib-only).

Blocks non-drama / unwanted media categories from polluting TV/movie libraries:
  1. TMDB blocked genre IDs: Documentary (99), News (10763), Reality (10764), Talk (10767)
     (preserves Animation 16 unless also tagged 10764/10767);
  2. Short vertical micro-dramas, AI comic/short dramas (safely preserving [AI简中]/AI subtitle/upscale tags);
  3. Multi-in-one compilations (e.g. 八合一完整版 / 全集剪辑版 / 一口气看完);
  4. Configurable ft_policy.json["content_filter"] whitelist/blacklist (whitelist takes precedence).
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Iterable

try:
    from lib import ft_env as _ft_env
except Exception:
    _ft_env = None

DEFAULT_BLOCKED_GENRE_IDS = frozenset({99, 10763, 10764, 10767})

# Strip legitimate AI subtitle / upscale / enhancement tags before matching AI-drama patterns.
_SAFE_AI_TAG_RE = re.compile(
    r"\[[^\]]*AI[^\]]*\]"
    r"|【[^】]*AI(?:简中|繁中|双语|字幕|翻译|修复|超分|增强|画质|配音|校对)[^】]*】"
    r"|AI\s*(?:简中|繁中|双语|字幕|翻译|修复|超分|增强|画质|压制|配音|校对|英语|中字|精校)",
    re.I,
)

_PATTERN_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "short_drama",
        re.compile(
            r"抖音(?:爆火|热门|热播|同款)?短剧|快手短剧|红果短剧|竖屏短剧|微短剧|短剧合集|短剧全集|爆款短剧|爽剧合集|短剧完整版",
            re.I,
        ),
    ),
    (
        "ai_drama",
        re.compile(
            r"AI\s*(?:漫剧|短剧|动态漫|动态漫画|生成短剧|网剧|微短剧|剧集)",
            re.I,
        ),
    ),
    (
        "compilation",
        re.compile(
            r"(?:[二三四五六七八九十两]|\d{1,2})\s*合一(?:完整版|全集|合集|精剪版)?"
            r"|多合一(?:完整版|全集|合集)?"
            r"|(?:全集|合集|高能|超长)剪辑版"
            r"|一口气看完"
            r"|合集解说版"
            r"|精剪合集",
            re.I,
        ),
    ),
    (
        "doc_or_variety",
        re.compile(
            r"纪录片|记录片|纪实节目|警务纪实|观察类真人秀|恋爱综艺|真人秀|脱口秀|综艺节目",
            re.I,
        ),
    ),
)

_DEFAULT_CONTENT_FILTER = {
    "enabled": True,
    "blocked_genre_ids": [99, 10763, 10764, 10767],
    "preserve_anime_without_variety": True,
    "whitelist_titles": [],
    "whitelist_tmdb_ids": [],
    "blacklist_titles": [],
    "blacklist_tmdb_ids": [],
    "blocked_keywords": [],
}


def _default_policy_path() -> Path:
    env_p = os.environ.get("FT_POLICY_PATH")
    if env_p:
        return Path(env_p)
    if _ft_env is not None:
        return Path(_ft_env.base_dir()) / "ft_policy.json"
    return Path(__file__).resolve().parents[2] / "ft_policy.json"


def load_policy_dict(policy: dict | None = None, policy_path: str | os.PathLike[str] | None = None) -> dict:
    if isinstance(policy, dict):
        return policy
    p = Path(policy_path) if policy_path is not None else _default_policy_path()
    try:
        if p.is_file():
            data = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
    except Exception:
        pass
    return {}


def load_content_filter_policy(policy: dict | None = None, policy_path: str | os.PathLike[str] | None = None) -> dict:
    pol = load_policy_dict(policy=policy, policy_path=policy_path)
    cfg = dict(_DEFAULT_CONTENT_FILTER)
    raw = pol.get("content_filter")
    if isinstance(raw, dict):
        cfg.update(raw)
    return cfg


def load_title_aliases(policy: dict | None = None, policy_path: str | os.PathLike[str] | None = None) -> dict[str, list[str]]:
    pol = load_policy_dict(policy=policy, policy_path=policy_path)
    merged: dict[str, list[str]] = {}
    raw = pol.get("title_aliases")
    if isinstance(raw, dict):
        for k, v in raw.items():
            ks = str(k or "").strip()
            if not ks:
                continue
            vals = [str(x).strip() for x in (v if isinstance(v, list) else [v]) if str(x or "").strip()]
            if vals:
                merged[ks] = vals
    return merged


def expand_title_aliases(
    title: str,
    *,
    policy: dict | None = None,
    policy_path: str | os.PathLike[str] | None = None,
) -> list[str]:
    """Return [title, *aliases] deduplicated in order (bidirectional lookup)."""
    base = str(title or "").strip()
    if not base:
        return []
    aliases_map = load_title_aliases(policy=policy, policy_path=policy_path)
    out: list[str] = [base]
    seen = {base.lower()}

    def _add(val: str) -> None:
        v = str(val or "").strip()
        if v and v.lower() not in seen:
            seen.add(v.lower())
            out.append(v)

    for canonical, alts in aliases_map.items():
        if base == canonical:
            for a in alts:
                _add(a)
        elif base in alts:
            _add(canonical)
            for a in alts:
                _add(a)
    return out


def parse_genre_ids(raw: object) -> set[int]:
    """Parse TMDB genre_ids from int list, numeric strings, or '99:Documentary' tags."""
    out: set[int] = set()
    if not isinstance(raw, (list, tuple, set)):
        return out
    for g in raw:
        if isinstance(g, bool):
            continue
        if isinstance(g, int):
            out.add(g)
            continue
        s = str(g or "").strip()
        if s.isdigit():
            out.add(int(s))
            continue
        m = re.match(r"^(\d+)\s*[:\-]", s)
        if m:
            out.add(int(m.group(1)))
    return out


def _tmdb_tokens(meta: dict | None, media_type: str = "") -> set[str]:
    tokens: set[str] = set()
    if not isinstance(meta, dict):
        return tokens
    tid = meta.get("tmdb_id") or meta.get("id")
    if tid is not None and str(tid).isdigit():
        tid_s = str(int(tid))
        mt = str(meta.get("media_type") or media_type or "").strip().lower()
        tokens.add(tid_s)
        if mt in ("tv", "movie"):
            tokens.add(f"{mt}:{tid_s}")
    return tokens


def _norm_lower(s: str) -> str:
    return re.sub(r"\s+", "", str(s or "")).lower()


def evaluate_content(
    *,
    title: str = "",
    note: str = "",
    filenames: Iterable[str] | None = None,
    meta: dict | None = None,
    media_type: str = "tv",
    policy: dict | None = None,
    policy_path: str | os.PathLike[str] | None = None,
) -> tuple[bool, str]:
    """Return (blocked: bool, reason: str). Whitelist overrides all block rules."""
    cfg = load_content_filter_policy(policy=policy, policy_path=policy_path)
    if not cfg.get("enabled", True):
        return False, "disabled"

    parts = [str(title or ""), str(note or "")]
    if isinstance(meta, dict) and meta.get("title"):
        parts.append(str(meta.get("title") or ""))
    if filenames:
        parts.extend(str(f or "") for f in filenames)
    combined = " ".join(p for p in parts if p).strip()
    combined_norm = _norm_lower(combined)
    meta_tokens = _tmdb_tokens(meta, media_type=media_type)

    # 1. Whitelist check (highest priority)
    wl_tids = {str(x).strip().lower() for x in (cfg.get("whitelist_tmdb_ids") or []) if str(x or "").strip()}
    if meta_tokens and (meta_tokens & wl_tids):
        return False, "whitelist_tmdb"
    for wt in (cfg.get("whitelist_titles") or []):
        wn = _norm_lower(wt)
        if wn and wn in combined_norm:
            return False, f"whitelist_title:{wt}"

    # 2. Explicit TMDB / title blacklists
    bl_tids = {str(x).strip().lower() for x in (cfg.get("blacklist_tmdb_ids") or []) if str(x or "").strip()}
    hit_tid = meta_tokens & bl_tids
    if hit_tid:
        return True, f"blacklist_tmdb:{sorted(hit_tid)[0]}"

    for bt in (cfg.get("blacklist_titles") or []):
        bn = _norm_lower(bt)
        if bn and bn in combined_norm:
            return True, f"blacklist_title:{bt}"

    # 3. TMDB genre_ids check
    blocked_gids = parse_genre_ids(cfg.get("blocked_genre_ids")) or set(DEFAULT_BLOCKED_GENRE_IDS)
    if isinstance(meta, dict):
        gids = parse_genre_ids(meta.get("genre_ids"))
        hits = gids & blocked_gids
        if hits:
            preserve_anime = bool(cfg.get("preserve_anime_without_variety", True))
            if not (preserve_anime and 16 in gids and not (gids & {10764, 10767})):
                return True, "blocked_genre:" + ",".join(str(x) for x in sorted(hits))

    # 4. Pattern rules (strip safe AI subtitle/upscale tags first)
    sanitized_for_patterns = _SAFE_AI_TAG_RE.sub(" ", combined)
    for label, pat in _PATTERN_RULES:
        m = pat.search(sanitized_for_patterns)
        if m:
            return True, f"blocked_pattern:{label}:{m.group(0)}"

    # 5. Extra custom blocked keywords
    for kw in (cfg.get("blocked_keywords") or []):
        ks = str(kw or "").strip()
        if not ks:
            continue
        if ks.isascii():
            if re.search(rf"(?:^|[^A-Za-z0-9]){re.escape(ks)}(?:[^A-Za-z0-9]|$)", sanitized_for_patterns, re.I):
                return True, f"blocked_keyword:{ks}"
        elif ks in sanitized_for_patterns:
            return True, f"blocked_keyword:{ks}"

    return False, "ok"


def is_blocked_content(**kwargs) -> bool:
    return evaluate_content(**kwargs)[0]


_AUDIO_BOOK_RE = re.compile(r"有声剧|有声书|广播剧|电子书|小说|相声|评书|播客", re.I)
_TV_MOVIE_MARKER_RE = re.compile(r"网络电影|院线电影|电影版|大电影|\[电影\]|【电影】", re.I)
_DERIVATIVE_CONNECTOR_RE = re.compile(
    r"^\s*(?:[:：]|之|志异|新编|奇女子|画壁|倩女|魅首|外传|前传|番外|大电影|续集|电影版)"
)


def title_matches_candidate_note(
    target_title: str,
    note: str,
    *,
    aliases: list[str] | None = None,
    media_type: str = "tv",
    year: int | None = None,
) -> tuple[bool, str]:
    """Strictly verify candidate share/search note matches target_title (or safe alias).

    Prevents:
      - Unrelated fuzzy hits (e.g., searching 新聊斋 returning 武动乾坤);
      - Colon/subtitle/之 derivative web-movies matching a bare title/short alias
        (e.g., `聊斋：魅首诡案` or `聊斋志异` matching `新聊斋` via alias `聊斋`);
      - Explicit movie releases entering TV discovery.
    """
    t = str(target_title or "").strip()
    n = str(note or "").strip()
    if not t or not n:
        return False, "empty_title_or_note"
    if _AUDIO_BOOK_RE.search(n):
        return False, "audio_or_book_rejected"
    if media_type == "tv" and _TV_MOVIE_MARKER_RE.search(n) and not _TV_MOVIE_MARKER_RE.search(t):
        return False, "movie_marker_in_tv_note"

    t_low = t.lower()
    n_low = n.lower()

    def _check_keyword(kw: str, is_alias: bool) -> tuple[bool, str]:
        kw_s = str(kw or "").strip()
        if not kw_s:
            return False, "empty_kw"
        kw_low = kw_s.lower()
        idx = n_low.find(kw_low)
        if idx < 0:
            return False, "not_found"

        # Check ALL occurrences; accept only if at least one occurrence is a clean non-derivative match
        start = 0
        had_derivative = False
        while True:
            pos = n_low.find(kw_low, start)
            if pos < 0:
                break
            start = pos + len(kw_low)
            before = n[:pos]
            after = n[pos + len(kw_low):]

            # Reject when keyword is embedded inside a longer CJK/alnum word (unless primary title contains it)
            if before and re.search(r"[\u4e00-\u9fffA-Za-z0-9]$", before):
                # Allow e.g. `新聊斋` matching `新聊斋`, block `新聊斋` matching bare `聊斋` only via alias?
                # If is_alias and preceding char makes it a different title (e.g., 聊斋 inside 怪聊斋), reject unless it's target_title itself.
                if is_alias and not (before + kw_s).lower().endswith(t_low):
                    continue
                if not is_alias:
                    # Allow bracket/space/punctuation before primary title; allow `剧集：新聊斋`
                    pass

            # Derivative/subtitle guard: reject `聊斋：魅首诡案`, `聊斋之xxx`, `聊斋志异`, etc.
            # unless the exact continuation already appears in target_title itself.
            dm = _DERIVATIVE_CONNECTOR_RE.match(after)
            if dm:
                tail_snippet = after[:8].strip().lower()
                # Allow benign metadata prefix like `新聊斋：更新至12集` / `新聊斋:4K`
                if re.match(r"^\s*[:：]\s*(?:更新|更至|全\d|第\d|S\d|E\d|4K|2160|1080|20\d{2}|19\d{2}|\[|【|\(|（)", after, re.I):
                    pass
                elif tail_snippet and tail_snippet[:3] not in t_low:
                    had_derivative = True
                    continue

            # For short aliases (<= 2 chars), require strict boundary + year match (if year provided)
            if is_alias and len(kw_s) <= 2:
                if after and re.match(r"^[\u4e00-\u9fffA-Za-z0-9]", after):
                    had_derivative = True
                    continue
                if year is not None and str(year) not in n:
                    continue

            return True, ("primary_match" if not is_alias else f"alias_match:{kw_s}")

        return False, ("derivative_subtitle_mismatch" if had_derivative else "boundary_or_year_mismatch")

    ok_p, rsn_p = _check_keyword(t, is_alias=False)
    if ok_p:
        return True, rsn_p

    last_rsn = rsn_p
    for al in (aliases or []):
        if not al or str(al).strip().lower() == t_low:
            continue
        ok_a, rsn_a = _check_keyword(al, is_alias=True)
        if ok_a:
            return True, rsn_a
        if rsn_a == "derivative_subtitle_mismatch":
            last_rsn = rsn_a

    return False, (last_rsn if last_rsn != "not_found" else "title_not_in_note")
