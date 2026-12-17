"""Read-only quality evidence for different encodes of one confirmed work.

Byte-equivalent duplicate detection remains in ft_safety. This module proves
only measured quality dominance; callers must establish identity separately.
No signed media URLs, ffprobe stderr or full response bodies are returned.
"""
import contextlib
import json
import sqlite3
import math
import os
import re
import subprocess
import time
from fractions import Fraction
from pathlib import PurePosixPath

from lib.ft_common import edition_key, ep_of, season_of, core_name
from lib.ft_safety import cloud_file_url, probe_media

_CACHE = {}
QUALITY_CACHE_DB = os.path.join(os.environ.get("FT_BASE_DIR") or os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "_fill", "quality_probe_cache.db")
QUALITY_CACHE_TTL = 14 * 86400


def _disk_cache_enabled(cache_db=None):
    if cache_db is not None:
        return bool(cache_db)
    if (
        type(probe_media).__module__.startswith("unittest.mock")
        or type(subprocess.run).__module__.startswith("unittest.mock")
    ):
        return False
    return bool(QUALITY_CACHE_DB)


def _disk_cache_connect(db_file):
    parent = os.path.dirname(db_file)
    if parent:
        os.makedirs(parent, exist_ok=True)
    con = sqlite3.connect(db_file, timeout=5.0)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA synchronous=NORMAL")
    con.execute("PRAGMA busy_timeout=5000")
    con.execute(
        "CREATE TABLE IF NOT EXISTS probe_cache ("
        "path TEXT NOT NULL, size INTEGER NOT NULL, "
        "result_json TEXT NOT NULL, cached_at REAL NOT NULL, "
        "PRIMARY KEY(path, size))"
    )
    return con


def _disk_cache_get(path, size, ttl=QUALITY_CACHE_TTL, cache_db=None):
    if not _disk_cache_enabled(cache_db):
        return None
    db_file = cache_db or QUALITY_CACHE_DB
    try:
        with contextlib.closing(_disk_cache_connect(db_file)) as con:
            row = con.execute(
                "SELECT result_json, cached_at FROM probe_cache WHERE path=? AND size=?",
                (str(path), int(size)),
            ).fetchone()
            if row and (time.time() - float(row[1])) < float(ttl):
                obj = json.loads(row[0])
                if isinstance(obj, dict) and obj.get("status") == "available" and int(obj.get("width") or 0) > 0:
                    return obj
    except (sqlite3.Error, OSError, ValueError):
        return None
    return None


def _disk_cache_set(path, size, result, cache_db=None):
    if not _disk_cache_enabled(cache_db):
        return
    if not isinstance(result, dict) or result.get("status") != "available" or int(result.get("width") or 0) <= 0:
        return
    db_file = cache_db or QUALITY_CACHE_DB
    try:
        now = time.time()
        with contextlib.closing(_disk_cache_connect(db_file)) as con:
            con.execute(
                "INSERT INTO probe_cache(path, size, result_json, cached_at) VALUES(?,?,?,?) "
                "ON CONFLICT(path, size) DO UPDATE SET result_json=excluded.result_json, cached_at=excluded.cached_at",
                (str(path), int(size), json.dumps(result, ensure_ascii=False), now),
            )
            con.execute("DELETE FROM probe_cache WHERE cached_at < ?", (now - QUALITY_CACHE_TTL * 2,))
            con.commit()
    except (sqlite3.Error, OSError, TypeError, ValueError):
        pass
_LANG = {"chi": "zho", "zh": "zho", "cmn": "zho", "zh-cn": "zho", "zh-tw": "zho",
         "en": "eng", "ja": "jpn", "jp": "jpn", "ko": "kor", "kr": "kor",
         "fre": "fra", "fr": "fra", "ger": "deu", "de": "deu", "es": "spa"}
_LOSSLESS_AUDIO = {"truehd", "mlp", "flac", "alac", "pcm_s16le", "pcm_s24le", "pcm_s32le",
                   "pcm_s16be", "pcm_s24be", "pcm_s32be"}
_SPECIAL = re.compile(r"特别篇|番外|特典|花絮|预告|彩蛋|总集篇|合并|合集|导演剪辑|加长|未删减|"
                      r"重制|修复版|修正版|去片头|去片尾|\b(?:SP|OVA|OAD|PV|NCOP|NCED|EXTENDED|DIRECTORS?)[._\s-]", re.I)
_EDITION = re.compile(r"\b(?:V[2-9]|PROPER|REPACK|UNRATED|REMASTERED|IMAX|EXTENDED|UNCUT)\b|"
                      r"终章\s*[上下]|终章|序章|前篇|后篇|上篇|下篇|上部|下部|剧场版|电影版|大电影|"
                      r"重译|精校|最终版|修正版|修复|国语版|粤语版|日语版|英语版", re.I)
_YEAR = re.compile(r"(?<!\d)(?:19|20)\d{2}(?!\d)")
_TMDB = re.compile(r"\{tmdb(?:id)?-(\d+)\}", re.I)
_SPLIT_PART_ZH = re.compile(
    r"(?:第\s*[一二三四五六七八九十\d]{1,2}\s*季|S\d{1,2}|终章|剧场版)\s*([上下中])(?=[\s）)\]_.-]|$|\{)|"
    r"[（(\[\s_-](上|下|中|上篇|下篇|中篇|前篇|后篇|上部|下部|上季|下季)(?=[）)\]\s_.-]|$|\{)"
)
_SPLIT_PART_EN = re.compile(r"\b(?:part|cour)\s*([1-9]\d?)\b", re.I)


def split_part_tag(text):
    """Extract split-cour / part marker (上/下/中/前篇/后篇/Part N/Cour N) from a dir or path."""
    s = str(text or "")
    m_en = _SPLIT_PART_EN.search(s)
    if m_en:
        return "part:" + m_en.group(1)
    m_zh = _SPLIT_PART_ZH.search(s)
    if m_zh:
        tok = m_zh.group(1) or m_zh.group(2) or ""
        norm = {"上篇": "上", "上部": "上", "上季": "上", "前篇": "上",
                "下篇": "下", "下部": "下", "下季": "下", "后篇": "下",
                "中篇": "中"}.get(tok, tok)
        return "zh:" + norm
    return ""



def _number(value, default=0.0):
    try:
        result = float(value)
        return result if math.isfinite(result) and result >= 0 else default
    except (ValueError, TypeError):
        return default


def _fps(value):
    try:
        result = float(Fraction(str(value)))
        return result if math.isfinite(result) and result > 0 else 0.0
    except (ValueError, TypeError, ZeroDivisionError):
        return 0.0


def _language(value):
    lang = str(value or "und").strip().lower()
    return _LANG.get(lang, lang)


def _hdr_features(stream):
    transfer = str(stream.get("color_transfer") or "").lower()
    features = set()
    if transfer == "smpte2084":
        features.add("hdr10")
    elif transfer == "arib-std-b67":
        features.add("hlg")
    elif transfer in {"bt709", "gamma22", "gamma28", "smpte170m", "smpte240m", "iec61966-2-1", "bt2020-10", "bt2020-12"}:
        features.add("sdr")
    for data in stream.get("side_data_list") or []:
        kind = str(data.get("side_data_type") or "").lower()
        if "dovi" in kind or "dolby vision" in kind:
            features.add("dv")
        if "dynamic hdr plus" in kind or "hdr10+" in kind:
            features.add("hdr10plus")
    return sorted(features) if features else ["unknown"]


def inspect_quality(path, size, timeout=20, cache_db=None):
    """Inspect a verified live media object with bounded network/process work.

    Results are cached in-memory (5m) and persisted in SQLite under (path, size)
    for 14 days when verified available. Unknown/transient failures are never cached.
    """
    size = int(size or 0)
    key = (str(path), size)
    cached = _CACHE.get(key)
    if cached and time.monotonic()-cached[0] < 300:
        return dict(cached[1])
    if size > 0:
        disk_hit = _disk_cache_get(path, size, cache_db=cache_db)
        if disk_hit is not None:
            _CACHE[key] = (time.monotonic(), dict(disk_hit))
            return dict(disk_hit)
    row = {"status": "unknown", "checked_at": int(time.time()), "expected_size": size}
    if size <= 0:
        return dict(row, reason="size_unknown")
    if str(path).lower().endswith(".iso"):
        return dict(row, reason="iso_not_directly_probeable")
    deadline = time.monotonic() + max(.1, timeout)
    url = cloud_file_url(str(path))
    live = probe_media(url, size, timeout=min(8, max(.1, deadline-time.monotonic())))
    if live.get("status") != "available" or live.get("actual_size") != size:
        return dict(row, reason="live_media_unverified", media_status=live.get("status"))
    command = ["ffprobe", "-v", "error", "-rw_timeout", "6000000",
               "-probesize", "4000000", "-analyzeduration", "4000000",
               "-show_entries", __import__("lib.ft_dedup_policy", fromlist=["FFPROBE_SHOW_ENTRIES_V2"]).FFPROBE_SHOW_ENTRIES_V2,
               "-of", "json", url]
    try:
        if time.monotonic() >= deadline:
            return dict(row, reason="budget_exhausted")
        result = subprocess.run(command, capture_output=True, text=True,
                                timeout=max(.1, deadline-time.monotonic()))
        if result.returncode != 0:
            return dict(row, reason="ffprobe_failed")
        payload = json.loads(result.stdout)
        streams = payload.get("streams") or []
        def _is_cover_art(st):
            if (st.get("disposition") or {}).get("attached_pic") == 1:
                return True
            if str(st.get("codec_name") or "").lower() in ("mjpeg", "png", "bmp", "webp", "gif") and _fps(st.get("avg_frame_rate")) <= 0.0:
                return True
            return False
        videos = [s for s in streams if s.get("codec_type") == "video" and not _is_cover_art(s)]
        if len(videos) != 1:
            return dict(row, reason="video_stream_ambiguous")
        video = videos[0]
        width, height = int(video.get("width") or 0), int(video.get("height") or 0)
        duration = _number((payload.get("format") or {}).get("duration"))
        fps = _fps(video.get("avg_frame_rate"))
        if not width or not height or not duration or not fps:
            return dict(row, reason="video_parameters_incomplete")
        from lib.ft_dedup_policy import project_track as _proj_track, POLICY_SCHEMA as _PSCHEMA
        audio = [_proj_track(s) for s in streams if s.get("codec_type") == "audio"]
        subtitles = [_proj_track(s) for s in streams if s.get("codec_type") == "subtitle"]
        raw_depth = int(video.get("bits_per_raw_sample") or 0)
        if not raw_depth:
            match = re.search(r"(?:p|le|be)(10|12|14|16)(?:le|be)?$", str(video.get("pix_fmt") or ""))
            raw_depth = int(match.group(1)) if match else (8 if str(video.get("pix_fmt") or "").startswith(("yuv", "rgb", "bgr")) else 0)
        vbr = _number(video.get("bit_rate")) or _number((payload.get("format") or {}).get("bit_rate"))
        row.update(schema=_PSCHEMA, status="available", width=width, height=height, duration=duration, fps=fps,
                   video_bit_rate=vbr, video_codec=str(video.get("codec_name") or ""), hdr_features=_hdr_features(video),
                   bit_depth=raw_depth, audio=audio, subtitles=subtitles,
                   actual_size=size, source_name=str(path))
        _CACHE[key] = (time.monotonic(), dict(row))
        _disk_cache_set(path, size, row, cache_db=cache_db)
        return row
    except (OSError, ValueError, TypeError, subprocess.TimeoutExpired):
        return dict(row, reason="quality_probe_unavailable")


def _valid_track_language(track):
    return _language(track.get("language")) not in {"", "und", "unknown", "mul", "zxx"}


def _track_coverage(keep, drop, audio=False):
    remaining = list(keep)
    for original in drop:
        if not _valid_track_language(original):
            return False
        lang = _language(original.get("language"))
        candidates = [(i, track) for i, track in enumerate(remaining)
                      if _valid_track_language(track) and _language(track.get("language")) == lang]
        if audio:
            if int(original.get("channels") or 0) <= 0:
                return False
            candidates = [(i, track) for i, track in candidates
                          if int(track.get("channels") or 0) >= int(original["channels"])]
            lossless = str(original.get("codec") or "").lower() in _LOSSLESS_AUDIO or "dts-hd ma" in str(original.get("profile") or "").lower()
            if lossless:
                candidates = [(i, track) for i, track in candidates
                              if str(track.get("codec") or "").lower() in _LOSSLESS_AUDIO or "dts-hd ma" in str(track.get("profile") or "").lower()]
        if not candidates:
            return False
        # Spend the least-capable eligible track first, preserving extra tracks
        # and higher channel counts for later requirements of the same language.
        index, _track = min(candidates, key=lambda pair:int(pair[1].get("channels") or 0))
        remaining.pop(index)
    return True


def quality_dominates(keep, drop):
    """P02-D Dedup Engine v2 conservative dominance gate."""
    from lib.ft_dedup_policy import quality_dominates_v2
    return quality_dominates_v2(keep, drop)

def strict_same_identity(keep_path, drop_path, is_series, default_season=None):
    """Only grant same-work identity for narrow, explicit path relationships."""
    keep, drop = PurePosixPath(str(keep_path)), PurePosixPath(str(drop_path))
    if keep == drop or not keep.name or not drop.name:
        return False
    ktext, dtext = str(keep), str(drop)
    from lib.ft_dedup_policy import is_protected_chapter as _prot_ch, series_title as _series_title
    if _SPECIAL.search(ktext) or _SPECIAL.search(dtext) or _prot_ch(ktext) or _prot_ch(dtext):
        return False
    ktags = {m.group(0).lower() for m in _EDITION.finditer(ktext)}
    dtags = {m.group(0).lower() for m in _EDITION.finditer(dtext)}
    if ktags != dtags:
        return False
    if split_part_tag(keep.parent.name) != split_part_tag(drop.parent.name):
        return False
    if split_part_tag(keep.name) != split_part_tag(drop.name):
        return False
    # Directory years identify the work; leaf years must not conflict. Release
    # timestamps and quality labels are not accepted as work identifiers.
    ky, dy = set(_YEAR.findall(ktext)), set(_YEAR.findall(dtext))
    if len(ky) > 1 or len(dy) > 1 or (ky and dy and ky != dy):
        return False
    kid, did = set(_TMDB.findall(ktext)), set(_TMDB.findall(dtext))
    if len(kid) > 1 or len(did) > 1 or (kid and did and kid != did):
        return False
    same_dir = keep.parent == drop.parent
    same_tmdb = bool(kid and kid == did)
    if not same_dir and not same_tmdb:
        kk, dk = edition_key(keep.parent.name), edition_key(drop.parent.name)
        if not kk or kk != dk or not ky or ky != dy:
            return False
    if is_series:
        ke, de = ep_of(keep.name), ep_of(drop.name)
        ks, ds = season_of(keep.name, str(keep.parent)), season_of(drop.name, str(drop.parent))
        if default_season is not None and isinstance(default_season, int) and default_season > 0:
            ks = ks if ks is not None else default_season
            ds = ds if ds is not None else default_season
        if not (ke is not None and ke == de and ks is not None and ks == ds):
            return False
        kt, dt = _series_title(keep.name), _series_title(drop.name)
        return min(len(kt), len(dt)) >= 2 and kt == dt
    # Movie files bearing episode numbers are not a safe movie upgrade pair.
    if ep_of(keep.name) is not None or ep_of(drop.name) is not None:
        return False
    # A shared folder is not a work identifier: a dump folder may contain many
    # unrelated films. Require an explicit title in both actual filenames.
    def title_of(leaf):
        stem = PurePosixPath(leaf).stem
        stem = re.sub(r"\{tmdb(?:id)?-\d+\}", "", stem, flags=re.I)
        return core_name(stem)
    kt, dt = title_of(keep.name), title_of(drop.name)
    if min(len(kt), len(dt)) < 2 or kt != dt:
        return False
    return same_dir or same_tmdb or bool(ky and ky == dy)
