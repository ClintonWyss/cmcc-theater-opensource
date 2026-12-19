#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""统一剧集集号识别与 SxxExx 规范化命名工具（纯函数，无 I/O）。

解决乱命名导致网易爆米花漏认/集数异常：
  - YUNCHU.S01E01.iso / YUCNHU.S01E14.mkv / E18.iso / 01 4K 60FPS.iso / 第15集...
统一输出：`{片名} ({年份}) - S01E15.mkv`（扩展名保留）。
"""
from __future__ import annotations

import os
import re
from typing import Iterable

from lib.ft_naming import VIDEO_EXTS, clean_media_dirname, ep_of, is_valid_episode_number, season_of

MAX_PATTERN_CHARS = 180
MAX_PATTERN_BYTES = 255


def api_pattern_fits(pattern: str) -> bool:
    return isinstance(pattern, str) and len(pattern) <= MAX_PATTERN_CHARS and len(pattern.encode("utf-8")) <= MAX_PATTERN_BYTES


def canonical_base_from_dir(dir_leaf: str) -> str:
    """从标准目录名生成干净的 `片名 (年份)`；移除 `{tmdb-...}` 与杂乱后缀。"""
    s = re.sub(r"\s*\{tmdb(?:id)?-\d+\}", " ", str(dir_leaf or ""), flags=re.I)
    s = re.sub(r"\s+", " ", s).strip()
    return clean_media_dirname(s) if s else ""


def parse_episode_identity(filename: str, path_hint: str = "") -> tuple[int, int] | None:
    """返回 (season, episode)；仅对视频文件生效，无法识别返回 None。"""
    name = os.path.basename(str(filename or "")).strip()
    ext = os.path.splitext(name)[1].lower()
    if ext not in VIDEO_EXTS:
        return None
    ep = ep_of(name)
    if not is_valid_episode_number(ep):
        return None
    season = season_of(name, path_hint) if path_hint else season_of(name)
    try:
        sn = max(1, int(season)) if season else 1
    except (TypeError, ValueError):
        sn = 1
    return sn, int(ep)


def canonical_episode_name(base: str, season: int, episode: int, ext: str) -> str:
    ext_l = str(ext or "").lower()
    if ext_l and not ext_l.startswith("."):
        ext_l = "." + ext_l
    sn = max(1, int(season or 1))
    ep = max(1, int(episode or 1))
    return f"{str(base).strip()} - S{sn:02d}E{ep:02d}{ext_l}"


def canonical_episode_target(dir_leaf: str, filename: str) -> str | None:
    ident = parse_episode_identity(filename, dir_leaf)
    if not ident:
        return None
    base = canonical_base_from_dir(dir_leaf)
    if not base:
        return None
    ext = os.path.splitext(str(filename))[1].lower()
    return canonical_episode_name(base, ident[0], ident[1], ext)


def is_canonical_episode_name(dir_leaf: str, filename: str) -> bool:
    target = canonical_episode_target(dir_leaf, filename)
    return bool(target and target == str(filename))


def episode_tag(filename: str) -> str | None:
    ident = parse_episode_identity(filename)
    if not ident:
        return None
    return f"S{ident[0]:02d}E{ident[1]:02d}"


def episode_numbers_upto(max_ep: int) -> str:
    bound = str(max(1, int(max_ep)))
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


def derive_canonical_rename_pattern(base: str, cand_style: str, max_existing_ep: int = 0,
                                    season: int = 1) -> tuple[str, str] | None:
    """生成 CASX pattern+replace，把候选源异名/乱前缀文件规范成 `{base} - SxxExx.ext`。

    仅放行集号 > max_existing_ep，避免历史集重复拉取。长度不合法返回 None。
    """
    if not base or cand_style not in ("sxx", "zh", "bare", "e_bare"):
        return None
    limit = int(max_existing_ep or 0)
    if not 0 <= limit <= 400:
        return None
    floor = rf"(?!0*{episode_numbers_upto(limit)}(?!\d))" if limit else ""
    junk = r"(?!.*(?:扫码|进群|防失联|公众号|在线文档地址))"
    suffix = r".*[.](mkv|mp4|iso|ts)$"
    no_yr = r"(?!(?:19|20)\d{2}(?!\d))"
    if cand_style in ("sxx",):
        cap = rf".*?[Ss]\d{{1,2}}[._ -]?[Ee]{no_yr}{floor}0*(\d{{1,4}})\b" + suffix
    elif cand_style == "zh":
        cap = rf".*?第\s*{no_yr}{floor}0*(\d{{1,4}})\s*[集话回]" + suffix
    else:
        cap = rf"(?:[Ee](?:[Pp])?\s*)?{no_yr}{floor}0*(\d{{1,3}})\b" + suffix
    pattern = "(?i)^" + junk + cap
    sn = max(1, int(season or 1))
    replace = f"{base} - S{sn:02d}E\\1.\\2"
    if not api_pattern_fits(pattern) or not api_pattern_fits(replace):
        return None
    try:
        re.compile(pattern)
    except re.error:
        return None
    return pattern, replace
