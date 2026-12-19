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
