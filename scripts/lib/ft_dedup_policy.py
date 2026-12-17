"""Pure-stdlib Dedup Engine v2 Policy Library (P02-A..G).

Dependency rule: stdlib ONLY. Never imports ft_common, ft_clients, or ft_quality.
Core principle: quality_rank only ranks candidates; it NEVER authorizes deletion.
Any unknown, missing, ambiguous, or cross-source evidence fails closed to review.
"""
from __future__ import annotations

import json
import math
import re
import time
import unicodedata
from pathlib import PurePosixPath

POLICY_SCHEMA = 2
MIN_SAFE_BYTES = 50 * 1024 * 1024  # 50 MiB hard floor (forbids 0B / tiny trailers / stub files)
MIN_SAFE_DURATION_SEC = 120.0
DEFAULT_SNAPSHOT_MAX_AGE_SEC = 900

ALLOWED_SOURCE_CLASSES = frozenset(("web", "bluray_encode", "remux", "disc"))
LOSSLESS_AUDIO_CODECS = frozenset(("truehd", "flac", "mlp", "pcm_s16le", "pcm_s24le", "pcm_s32le", "alac"))
UNKNOWN_LANGS = frozenset(("", "und", "unknown", "mul", "zxx"))

# P02-A: ASCII alphanumeric negative boundaries so _SP_, SP01, _OVA_, OVA01, _OAD_, PV01 match reliably
CHAPTER_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:SP|OVA|OAD|SPECIALS?|PV)(?:[0-9]{1,3})?(?![A-Za-z0-9])"
    r"|(?<![A-Za-z0-9])(?:NCOP|NCED)(?![A-Za-z0-9])"
    r"|特别篇|番外|特典|花絮|预告|彩蛋|总集篇|合集|合并|纯享|去片头|去片尾|去尾|归档"
    r"|(?<![A-Za-z0-9])S00[._ -]?E[0-9]+",
    re.I,
)

# Extra edition/cut markers that must never auto-merge with standard cuts
EDITION_PROTECT_RE = re.compile(
    r"导演剪辑|导剪|加长版|未删减|终极版|重制版|修复版|剧场版|电影版|大电影|终章|序章|前篇|后篇|上篇|下篇|上部|下部"
    r"|(?<![A-Za-z0-9])(?:DIRECTOR'?S?[._ -]?CUT|EXTENDED|UNCUT|REMASTERED|THEATRICAL|IMAX|PART[._ -]?[12])(?![A-Za-z0-9])",
    re.I,
)

# P02-A: Bad/incomplete release markers (never treat extension .ts as TSRIP!)
BAD_RELEASE_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:CAM|HDCAM|TSRIP|TELESYNC|HDTS|PARTIAL|SAMPLE|TRAILER|TC|HDTC)(?![A-Za-z0-9])"
    r"|枪版|残缺|未完成",
    re.I,
)

_TMDB_RE = re.compile(r"[{\[]\s*tmdb(?:id)?[-:=\s]*(\d{1,10})\s*[}\]]", re.I)
_TS_RE = re.compile(r"_\d{8}_\d{6}")
_YEAR_RE = re.compile(r"(?<!\d)(?:19|20)\d{2}(?!\d)")
_QUALITY_STRIP_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:4k|2160[pi]?|1080[pi]?|720[pi]?|uhd|hdr10\+?|hdr|dv|dovi|dolby|vision|"
    r"bluray|blu-ray|remux|web-?dl|webdl|webrip|h\.?265|x265|hevc|h\.?264|x264|avc|av1|"
    r"aac|eac3|ddp|dts(?:-hd)?|truehd|atmos|flac|5\.1|7\.1|2\.0|10bit|8bit|60fps|50fps|sdr|hq|max)(?![A-Za-z0-9])"
    r"|杜比视界|杜比|臻彩|帧享|高码率?|蓝光|原盘|双语|国粤|国语|粤语|中字|内嵌|内封|官中|简中|繁中|中英|中文字幕|60帧",
    re.I,
)
_EP_STRIP_RE = re.compile(
    r"(?<![A-Za-z0-9])S\d{1,2}[._ -]?E\d{1,4}(?![A-Za-z0-9])"
    r"|第\s*\d{1,4}\s*[集话回]"
    r"|(?<![A-Za-z0-9])EP?\d{1,4}(?![A-Za-z0-9])",
    re.I,
)
_SEASON_STRIP_RE = re.compile(
    r"(?:第\s*[一二三四五六七八九十百0-9]+\s*[季部篇卷]|(?<![A-Za-z0-9])Season\s*\d{1,2}(?![A-Za-z0-9])|(?<![A-Za-z0-9])S\d{1,2}(?![A-Za-z0-9]))",
    re.I,
)


def positive_size(value) -> int:
    """Strict positive integer byte size. Rejects bool, float, str, 0, negatives, None."""
    return value if type(value) is int and value > 0 else 0


def finite_positive(value) -> float | None:
    if type(value) is bool or value is None:
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(num) or num <= 0.0:
        return None
    return num


def norm_nfc(text: str) -> str:
    return unicodedata.normalize("NFC", str(text or ""))


def is_protected_chapter(name_or_path: str) -> bool:
    """Inspect raw filename/path BEFORE stripping season/episode/quality tags."""
    raw = norm_nfc(name_or_path)
    return bool(CHAPTER_RE.search(raw))


def is_bad_release(name_or_path: str) -> bool:
    """Detect CAM/HDCAM/TSRIP/PARTIAL/SAMPLE/TRAILER while ignoring .ts extension."""
    p = PurePosixPath(norm_nfc(name_or_path))
    stem_and_parent = f"{p.parent}/{p.stem}" if str(p.parent) not in ("", ".") else p.stem
    return bool(BAD_RELEASE_RE.search(stem_and_parent))


def edition_signature(name_or_path: str) -> frozenset[str]:
    raw = norm_nfc(name_or_path)
    return frozenset(m.group(0).casefold() for m in EDITION_PROTECT_RE.finditer(raw))


def _core_title(text: str) -> str:
    s = norm_nfc(text)
    s = _TS_RE.sub(" ", s)
    s = _TMDB_RE.sub(" ", s)
    s = _YEAR_RE.sub(" ", s)
    s = _QUALITY_STRIP_RE.sub(" ", s)
    s = re.sub(r"[\s._\-\[\]\(\)【】（）!！·、,，:：/\\]+", "", s).casefold()
    return s


def series_title(leaf: str) -> str:
    """Extract explicit canonical work title from a series filename; empty for bare digits."""
    stem = PurePosixPath(norm_nfc(leaf)).stem
    stem = _TS_RE.sub("", stem)
    stem = _TMDB_RE.sub("", stem)
    stem = _EP_STRIP_RE.sub("", stem)
    stem = _SEASON_STRIP_RE.sub("", stem)
    title = _core_title(stem)
    if not title or title.isdigit():
        return ""
    return title


def strict_similar_names(raw_a: str, raw_b: str, *, is_series: bool = False) -> bool:
    """P02-A/B: Non-empty exact normalized equality; forbids empty or substring bridging."""
    if is_protected_chapter(raw_a) or is_protected_chapter(raw_b):
        return False
    if edition_signature(raw_a) != edition_signature(raw_b):
        return False
    ta = series_title(raw_a) if is_series else _core_title(PurePosixPath(norm_nfc(raw_a)).stem)
    tb = series_title(raw_b) if is_series else _core_title(PurePosixPath(norm_nfc(raw_b)).stem)
    if min(len(ta), len(tb)) < 2:
        return False
    if ta.isdigit() or tb.isdigit():
        return False
    return ta == tb


# P02-C: Track projection & role-aware 1-to-1 coverage
FFPROBE_SHOW_ENTRIES_V2 = (
    "format=duration,bit_rate,size:"
    "stream=index,codec_type,codec_name,width,height,channels,avg_frame_rate,"
    "color_transfer,color_primaries,pix_fmt,bits_per_raw_sample,profile,bit_rate:"
    "stream_disposition=attached_pic,default,forced,comment,hearing_impaired,visual_impaired:"
    "stream_tags=language,title:"
    "stream_side_data=side_data_type,dv_profile"
)

_COMMENTARY_RE = re.compile(r"commentary|评论|解说|导评", re.I)
_FORCED_RE = re.compile(r"(?<![A-Za-z0-9])(?:forced|signs|songs)(?![A-Za-z0-9])|强制", re.I)
_SDH_RE = re.compile(r"(?<![A-Za-z0-9])(?:sdh|cc|hi)(?![A-Za-z0-9])|听障", re.I)


def _norm_lang(lang) -> str:
    s = str(lang or "").strip().lower()
    mapping = {
        "chi": "zh", "zho": "zh", "chs": "zh", "cht": "zh", "cmn": "zh", "yue": "yue",
        "eng": "en", "jpn": "ja", "kor": "ko", "fre": "fr", "fra": "fr",
        "ger": "de", "deu": "de", "spa": "es", "rus": "ru", "ita": "it",
    }
    return mapping.get(s, s)


def project_track(stream: dict) -> dict:
    """Project raw ffprobe audio/subtitle stream preserving full role & disposition semantics."""
    tags = stream.get("tags") if isinstance(stream.get("tags"), dict) else {}
    disp = stream.get("disposition") if isinstance(stream.get("disposition"), dict) else None
    title = str(tags.get("title") or "").strip()
    lang = _norm_lang(tags.get("language") or stream.get("language"))
    codec = str(stream.get("codec_name") or stream.get("codec") or "").strip().lower()
    profile = str(stream.get("profile") or "").strip()
    channels = int(stream.get("channels") or 0) if type(stream.get("channels")) is not bool else 0

    if disp is None:
        return {
            "language": lang, "codec": codec, "channels": channels, "profile": profile,
            "title": title, "disposition": None, "role": "unknown",
            "forced": False, "hearing_impaired": False, "visual_impaired": False,
        }

    def _flag(key: str) -> bool | None:
        v = disp.get(key)
        if v in (0, 1):
            return bool(v)
        if type(v) is bool:
            return v
        return None

    comment_f = _flag("comment")
    forced_f = _flag("forced")
    hi_f = _flag("hearing_impaired")
    vi_f = _flag("visual_impaired")
    if None in (comment_f, forced_f):
        return {
            "language": lang, "codec": codec, "channels": channels, "profile": profile,
            "title": title, "disposition": dict(disp), "role": "unknown",
            "forced": bool(forced_f), "hearing_impaired": bool(hi_f), "visual_impaired": bool(vi_f),
        }

    is_commentary = bool(comment_f) or bool(_COMMENTARY_RE.search(title))
    is_forced = bool(forced_f) or bool(_FORCED_RE.search(title))
    is_hi = bool(hi_f) or bool(_SDH_RE.search(title))
    is_vi = bool(vi_f)

    if is_commentary and is_forced:
        role = "unknown"
    elif is_commentary:
        role = "commentary"
    elif is_forced:
        role = "forced"
    elif is_hi:
        role = "sdh"
    elif is_vi:
        role = "ad"
    else:
        role = "main"

    return {
        "language": lang,
        "codec": codec,
        "channels": channels,
        "profile": profile,
        "title": title,
        "disposition": dict(disp),
        "role": role,
        "forced": is_forced,
        "hearing_impaired": is_hi,
        "visual_impaired": is_vi,
    }


def _track_is_lossless(track: dict) -> bool:
    c = str(track.get("codec") or "").lower()
    p = str(track.get("profile") or "").lower()
    return c in LOSSLESS_AUDIO_CODECS or "dts-hd ma" in p


def track_coverage_v2(keep_tracks: list[dict], drop_tracks: list[dict], *, audio: bool = False) -> bool:
    """1-to-1 role-aware track coverage. Forced-only cannot cover main; commentary cannot cover main."""
    remaining = list(keep_tracks)
    for orig in drop_tracks:
        if not isinstance(orig, dict):
            return False
        lang = _norm_lang(orig.get("language"))
        if lang in UNKNOWN_LANGS:
            return False
        role = orig.get("role")
        if role not in ("main", "commentary", "forced", "sdh", "ad"):
            return False
        orig_forced = bool(orig.get("forced"))
        orig_hi = bool(orig.get("hearing_impaired"))
        orig_vi = bool(orig.get("visual_impaired"))

        cands = []
        for idx, cand in enumerate(remaining):
            if not isinstance(cand, dict):
                continue
            if _norm_lang(cand.get("language")) != lang:
                continue
            crole = cand.get("role")
            if crole not in ("main", "commentary", "forced", "sdh", "ad"):
                continue
            if crole != role:
                continue
            if bool(cand.get("forced")) != orig_forced:
                continue
            if bool(cand.get("hearing_impaired")) != orig_hi:
                continue
            if bool(cand.get("visual_impaired")) != orig_vi:
                continue
            if audio:
                och = orig.get("channels")
                cch = cand.get("channels")
                if type(och) is not int or och <= 0 or type(cch) is not int or cch < och:
                    continue
                if _track_is_lossless(orig) and not _track_is_lossless(cand):
                    continue
            cands.append((idx, cand))

        if not cands:
            return False
        pick_idx, _ = min(cands, key=lambda pair: int(pair[1].get("channels") or 0))
        remaining.pop(pick_idx)
    return True


def quality_dominates_v2(keep: dict, drop: dict) -> tuple[bool, str]:
    """P02-D: Conservative fail-closed dominance gate. Same-resolution ALWAYS returns review."""
    if not isinstance(keep, dict) or not isinstance(drop, dict):
        return False, "invalid_quality_record"
    if keep.get("status") != "available" or drop.get("status") != "available":
        return False, "media_status_unavailable"
    if keep.get("schema") != POLICY_SCHEMA or drop.get("schema") != POLICY_SCHEMA:
        return False, "schema_version_mismatch"
    if keep.get("external_inventory_complete") is not True or drop.get("external_inventory_complete") is not True:
        return False, "external_inventory_incomplete"

    # Bad release protection (CAM / HDCAM / TSRIP / PARTIAL / SAMPLE / TRAILER)
    for rec in (keep, drop):
        src_name = str(rec.get("source_name") or rec.get("path") or "")
        if not src_name or is_bad_release(src_name) or is_protected_chapter(src_name):
            return False, "protected_or_bad_release"

    ksize = positive_size(keep.get("actual_size"))
    dsize = positive_size(drop.get("actual_size"))
    if ksize < MIN_SAFE_BYTES or dsize < MIN_SAFE_BYTES:
        return False, "size_unknown_or_tiny"

    kdur = finite_positive(keep.get("duration"))
    ddur = finite_positive(drop.get("duration"))
    if kdur is None or ddur is None:
        return False, "duration_invalid"
    if kdur < MIN_SAFE_DURATION_SEC or ddur < MIN_SAFE_DURATION_SEC:
        return False, "short_duration_review"

    kfps = finite_positive(keep.get("fps"))
    dfps = finite_positive(drop.get("fps"))
    if kfps is None or dfps is None:
        return False, "fps_invalid"

    kw, kh = positive_size(keep.get("width")), positive_size(keep.get("height"))
    dw, dh = positive_size(drop.get("width")), positive_size(drop.get("height"))
    if min(kw, kh, dw, dh) <= 0:
        return False, "dimensions_invalid"

    kvbr = finite_positive(keep.get("video_bit_rate"))
    dvbr = finite_positive(drop.get("video_bit_rate"))
    if kvbr is None or dvbr is None:
        return False, "video_bitrate_unknown"

    # Provenance & source class match (REMUX vs WEB never auto-deletes)
    if keep.get("provenance_verified") is not True or drop.get("provenance_verified") is not True:
        return False, "provenance_unverified"
    ksrc = str(keep.get("source_class") or "").lower()
    dsrc = str(drop.get("source_class") or "").lower()
    if ksrc not in ALLOWED_SOURCE_CLASSES or dsrc not in ALLOWED_SOURCE_CLASSES or ksrc != dsrc:
        return False, "source_class_conflict"

    # Codec match (never compare raw bitrate across different video codecs)
    kcod = str(keep.get("video_codec") or "").strip().lower()
    dcod = str(drop.get("video_codec") or "").strip().lower()
    if not kcod or not dcod or kcod != dcod:
        return False, "video_codec_mismatch"

    # Same resolution (including HDR vs SDR or DV vs HDR) ALWAYS goes to review
    if (kw, kh) == (dw, dh):
        return False, "same_resolution_review"
    if kw < dw or kh < dh or kw * kh <= dw * dh:
        return False, "no_resolution_upgrade"

    # Conservative bitrate floors (prevents fake low-bitrate 4K defeating 1080p Remux)
    if (ksize / kdur) < 0.5 * (dsize / ddur):
        return False, "total_bitrate_regression"
    if kvbr < dvbr:
        return False, "video_bitrate_regression"

    # Duration, FPS, Aspect Ratio, Bit Depth, HDR/DV feature preservation
    if abs(kdur - ddur) > max(2.0, min(kdur, ddur) * 0.01):
        return False, "duration_mismatch"
    if kfps + 0.01 < dfps:
        return False, "fps_regression"
    if abs((kw / kh) - (dw / dh)) > 0.03:
        return False, "aspect_ratio_mismatch"
    kbd, dbd = positive_size(keep.get("bit_depth")), positive_size(drop.get("bit_depth"))
    if min(kbd, dbd) <= 0 or kbd < dbd:
        return False, "bit_depth_regression"

    khdr = set(keep.get("hdr_features") or ["unknown"])
    dhdr = set(drop.get("hdr_features") or ["unknown"])
    if "unknown" in khdr or "unknown" in dhdr:
        return False, "hdr_unknown"
    if not (dhdr - {"sdr"}).issubset(khdr):
        return False, "hdr_regression"

    kaudio = keep.get("audio")
    daudio = drop.get("audio")
    if not isinstance(daudio, list) or not daudio or not isinstance(kaudio, list):
        return False, "audio_missing"
    if not track_coverage_v2(kaudio, daudio, audio=True):
        return False, "audio_coverage_incomplete"

    ksubs = keep.get("subtitles")
    dsubs = drop.get("subtitles")
    if not isinstance(ksubs, list) or not isinstance(dsubs, list):
        return False, "subtitle_missing"
    if not track_coverage_v2(ksubs, dsubs, audio=False):
        return False, "subtitle_coverage_incomplete"

    return True, "verified_resolution_upgrade_v2"


# P02-F: Multi-source MediaRef identity & registry
def ref_key(ref: dict) -> tuple[str, str, str]:
    return (
        str(ref["source_id"]),
        str(ref["account_id"]),
        str(ref.get("object_id") or ref["mount_path"]),
    )


def encode_ref_key(key: tuple[str, str, str]) -> str:
    return json.dumps([key[0], key[1], key[2]], ensure_ascii=False, separators=(",", ":"))


def validate_media_ref(ref: dict, registry: dict[tuple[str, str], str]) -> tuple[bool, str]:
    """Validate authorized source/account mapping, path boundaries, and strict size."""
    if not isinstance(ref, dict):
        return False, "invalid_ref"
    sid = str(ref.get("source_id") or "")
    aid = str(ref.get("account_id") or "")
    mp = norm_nfc(str(ref.get("mount_path") or ""))
    lp = norm_nfc(str(ref.get("logical_path") or ""))
    if not sid or not aid or not mp or not lp:
        return False, "source_identity_missing"
    prefix = registry.get((sid, aid))
    if not prefix:
        return False, "unauthorized_source"
    prefix_norm = prefix.rstrip("/")
    if ".." in PurePosixPath(mp).parts or ".." in PurePosixPath(lp).parts:
        return False, "path_traversal_rejected"
    if not (mp == prefix_norm or mp.startswith(prefix_norm + "/")):
        return False, "mount_prefix_violation"
    expected_logical = mp[len(prefix_norm):]
    if expected_logical != lp or not lp.startswith("/家庭影院/"):
        return False, "logical_path_mismatch"
    if positive_size(ref.get("size")) <= 0:
        return False, "size_nonpositive"
    return True, "ok"


def can_auto_delete_pair(keep_ref: dict, drop_ref: dict, *, authorized_delete_source: str = "139") -> tuple[bool, str]:
    """Cross-source pairs are ALWAYS report-only; auto-delete only inside authorized single source/account."""
    if ref_key(keep_ref) == ref_key(drop_ref):
        return False, "identical_object"
    if keep_ref.get("source_id") != drop_ref.get("source_id") or keep_ref.get("account_id") != drop_ref.get("account_id"):
        return False, "cross_source_report_only"
    if keep_ref.get("source_id") != authorized_delete_source:
        return False, "source_delete_not_authorized"
    return True, "ok"


# P02-G: Snapshot v2 backfill (never overwrites positive sizes; enforces freshness & scope)
def backfill_sizes_v2(
    refs: list[dict],
    snapshot: dict | None,
    *,
    now: float | None = None,
    max_age_sec: int = DEFAULT_SNAPSHOT_MAX_AGE_SEC,
) -> tuple[list[dict], list[dict]]:
    """Backfill unknown/zero sizes ONLY from fresh, complete, schema=2 source-scoped snapshot."""
    now_ts = time.time() if now is None else float(now)
    reviews = []
    valid_snap = False
    entries = {}
    if isinstance(snapshot, dict) and snapshot.get("schema") == POLICY_SCHEMA and snapshot.get("complete") is True:
        gen = snapshot.get("generated_at")
        if type(gen) is int and 0 <= (now_ts - gen) <= max_age_sec and isinstance(snapshot.get("entries"), dict):
            valid_snap = True
            entries = snapshot["entries"]

    out = []
    for ref in refs:
        item = dict(ref)
        cur_sz = positive_size(item.get("size"))
        rk = ref_key(item)
        snap_val = None
        if valid_snap:
            raw_v = entries.get(rk) if rk in entries else entries.get(encode_ref_key(rk))
            snap_val = positive_size(raw_v)
        if cur_sz > 0:
            if snap_val and snap_val != cur_sz:
                reviews.append({"ref_key": rk, "reason": "snapshot_size_conflict", "known": cur_sz, "snapshot": snap_val})
            item["size"] = cur_sz
        elif snap_val and snap_val > 0:
            item["size"] = snap_val
        else:
            item["size"] = 0
        out.append(item)
    return out, reviews
