#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ft_relay_pipeline.py — 家庭影院三盘补源与单线程校验中转流水线（Phase 2 方案 C）.

架构铁律:
1. 仅限 139 + 光鸭 + 115 三盘（严格忽略夸克及其他网盘）；统一归档回 139 走现有 STRM 播放链。
2. 独立隔离中转目录 ${FT_TRANSIT_DIR}（0700），单任务全局 flock 串行，
   数据卷 100 GiB 硬暂停 / 150 GiB 迟滞恢复（每日写入上限可按需配置，<=0 为不限）。
3. 上传 139 前先清洗离线包（滤除广告小视频/.url/.html/推广图等，保留主正片+合法外挂字幕 .srt/.ass/.sup）
   并规范命名为 {片名} ({年份}) {tmdb-ID}/{片名} ({年份}).ext。
4. 139 原生分片直传（ft_139_uploader.py）：SHA256 秒传探测 + 100 MiB 分片断点续传 +
   EOS 403 URL 刷新 + 401 自动只读重读 SQLite Token + 限速 + OpenList 并发复制任务避让（严禁重启 OpenList）。
5. 离线 15 分钟超时主动取消并清理云端 /_ft_transit/<job_id>/；115 仅按需兜底（≤5 部/天，随机退避 60-180s）。
6. 266,983B 受限片防死循环：命中使用中/回读探针指纹立即将源 sha256 记为 139_hash_banned 并中止同哈希重试。
7. 强校验（139 源站存在 + 字节数完全一致 + 64KiB 非受限探针）全部通过后，方执行先删本地再删源盘 /_ft_transit/；
   最终经 ft_mount_gate + CASX lsdir + ft_strm_publish 无损发布 .strm。
"""
from __future__ import annotations

import argparse
import datetime
import fcntl
import hashlib
import json
import os
import random
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

PROJ = Path(os.environ.get("FT_BASE_DIR") or Path(__file__).resolve().parents[1])
sys.path.insert(0, str(PROJ / "scripts"))

from lib.ft_139_uploader import (  # noqa: E402
    Cloud139Client,
    Cloud139Error,
    HashBannedError,
    OPENLIST_API,
    OPENLIST_DB,
    RESTRICTED_CLIP_BYTES,
    RESTRICTED_CLIP_FIRST64K_SHA256,
    RESTRICTED_CLIP_SHA256,
    compute_file_sha256,
    compute_first64k_sha256,
    openlist_request,
    select_rate_limit_bps,
    verify_139_uploaded_file,
)
from lib.ft_env import pansou_url as _env_pansou_url  # noqa: E402
from lib.ft_safety import SharedLockBusy, WriterLockBusy, acquire_lock_file, mutation_lock, shared_lock_path  # noqa: E402
from ft_chart_sync import is_blocked_release_text  # noqa: E402

POLICY_PATH = PROJ / "ft_policy.json"
LEDGER_PATH = PROJ / "_fill/relay_ledger.json"
QUEUE_PATH = PROJ / "_fill/chart_gap_queue.json"
LOCK_PATH = Path(shared_lock_path("ft_relay_pipeline.lock", create=False))
TRANSIT_ROOT = Path(os.environ.get("FT_TRANSIT_DIR") or (PROJ / "runtime" / "_ft_transit"))
VOL1_MOUNT = Path(os.environ.get("FT_DATA_VOLUME") or PROJ)
PANSOU_API = _env_pansou_url() + "/api/search"
GUANGYA_API = "https://api.guangyapan.com"
_NO_PROXY = urllib.request.build_opener(urllib.request.ProxyHandler({}))
# Hard hygiene floors: prevent trailers / truncated fragments from entering the library.
MIN_MOVIE_FEATURE_BYTES = 800 * 1024 * 1024
MIN_TV_EPISODE_BYTES = 150 * 1024 * 1024
MIN_ANIME_EPISODE_BYTES = 55 * 1024 * 1024
# 139 move/listing is eventually consistent; poll before declaring FINAL_VERIFY_FAILED.
FINAL_VERIFY_RETRIES = 8
FINAL_VERIFY_DELAY_S = 3.0

VIDEO_EXTS = {".mkv", ".mp4", ".iso", ".ts", ".m2ts", ".avi", ".mov", ".webm"}
SUB_EXTS = {".srt", ".ass", ".ssa", ".sup", ".vtt"}
JUNK_EXTS = {
    ".url", ".html", ".htm", ".txt", ".nfo", ".jpg", ".jpeg", ".png", ".webp",
    ".gif", ".bmp", ".apk", ".exe", ".bat", ".cmd", ".lnk", ".torrent",
    ".zip", ".rar", ".7z", ".sfv", ".md5", ".pdf", ".doc", ".docx",
}
AD_VIDEO_RE = re.compile(
    r"(?:^|[^A-Za-z0-9])(?:sample|trailer|preview|teaser|promo|intro|outro)(?:[^A-Za-z0-9]|$)"
    r"|(?:广告|推广|扫码|公众号|防失联|宣传片|预告|片花|澳门|新葡京|菠菜|福利群)",
    re.I,
)


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S+08:00")


def _today_cst() -> str:
    cst = datetime.timezone(datetime.timedelta(hours=8))
    return datetime.datetime.now(cst).strftime("%Y-%m-%d")


def _atomic_write_json(path: Path, data: dict, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write("\n")
        f.flush()
        os.fsync(f.fileno())
    os.chmod(tmp, mode)
    os.replace(tmp, path)


def load_relay_policy() -> dict:
    try:
        pol = json.loads(POLICY_PATH.read_text(encoding="utf-8"))
        return dict(pol.get("relay_pipeline") or {})
    except Exception:
        return {}


def load_ledger(path: Path = LEDGER_PATH) -> dict:
    base = {
        "schema": "ft.relay_ledger.v1",
        "paused_low_disk": False,
        "daily_written_bytes": {},
        "daily_115_count": {},
        "p115_cooldown_until": 0.0,
        "banned_hashes_139": {},
        "jobs": {},
    }
    if not path.is_file():
        return base
    try:
        d = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(d, dict):
            for k, v in base.items():
                d.setdefault(k, v)
            return d
    except Exception:
        pass
    return base


def save_ledger(ledger: dict, path: Path = LEDGER_PATH) -> None:
    _atomic_write_json(path, ledger, mode=0o600)


# -------------------- Watermark & Budget Gates --------------------

def check_disk_and_write_gates(
    estimated_bytes: int,
    ledger: dict,
    policy: dict,
    *,
    mount_path: Path = VOL1_MOUNT,
    statvfs_fn=None,
    today_str: str | None = None,
) -> dict:
    """Enforce 100 GiB hard pause / 150 GiB hysteresis resume; daily write cap is optional (<=0 means unlimited)."""
    pause_b = int(policy.get("pause_below_gib", 100)) * (1024 ** 3)
    resume_b = int(policy.get("resume_at_gib", 150)) * (1024 ** 3)
    daily_limit_gib = int(policy.get("daily_write_limit_gib", 0) or 0)
    daily_cap = daily_limit_gib * (1024 ** 3) if daily_limit_gib > 0 else 0
    day = today_str or _today_cst()
    daily_used = int((ledger.get("daily_written_bytes") or {}).get(day, 0))
    paused = bool(ledger.get("paused_low_disk", False))

    try:
        st = (statvfs_fn or os.statvfs)(str(mount_path))
        avail = int(st.f_bavail) * int(st.f_frsize)
    except OSError as exc:
        return {
            "admitted": False,
            "paused_low_disk": True,
            "reason": f"statvfs_error:{type(exc).__name__}",
            "available_gib": 0.0,
            "daily_written_gib": round(daily_used / (1024 ** 3), 2),
        }

    # Hysteresis check
    if paused:
        if avail < resume_b:
            return {
                "admitted": False,
                "paused_low_disk": True,
                "reason": f"hysteresis_wait_resume:avail={avail // (1024**3)}GiB<resume={resume_b // (1024**3)}GiB",
                "available_gib": round(avail / (1024 ** 3), 2),
                "daily_written_gib": round(daily_used / (1024 ** 3), 2),
            }
        paused = False

    projected_avail = avail - max(0, int(estimated_bytes))
    if avail < pause_b or projected_avail < pause_b:
        return {
            "admitted": False,
            "paused_low_disk": True,
            "reason": f"low_disk_pause:projected={projected_avail // (1024**3)}GiB<100GiB",
            "available_gib": round(avail / (1024 ** 3), 2),
            "daily_written_gib": round(daily_used / (1024 ** 3), 2),
        }

    if daily_cap > 0 and daily_used + max(0, int(estimated_bytes)) > daily_cap:
        return {
            "admitted": False,
            "paused_low_disk": False,
            "reason": f"daily_write_cap_exceeded:used={daily_used // (1024**3)}GiB+est={estimated_bytes // (1024**3)}GiB>{daily_cap // (1024**3)}GiB",
            "available_gib": round(avail / (1024 ** 3), 2),
            "daily_written_gib": round(daily_used / (1024 ** 3), 2),
        }

    return {
        "admitted": True,
        "paused_low_disk": False,
        "reason": "ok",
        "available_gib": round(avail / (1024 ** 3), 2),
        "daily_written_gib": round(daily_used / (1024 ** 3), 2),
        "daily_remaining_gib": round((daily_cap - daily_used) / (1024 ** 3), 2) if daily_cap > 0 else None,
    }


def check_115_quota(ledger: dict, policy: dict, *, today_str: str | None = None, now_ts: float | None = None) -> tuple[bool, str]:
    cap = int(policy.get("p115_daily_quota", 5))
    day = today_str or _today_cst()
    now = float(now_ts if now_ts is not None else time.time())
    cd_until = float(ledger.get("p115_cooldown_until") or 0.0)
    if now < cd_until:
        return False, f"115_cooldown_active:{int(cd_until - now)}s_left"
    used = int((ledger.get("daily_115_count") or {}).get(day, 0))
    if used >= cap:
        return False, f"115_daily_quota_reached:{used}/{cap}"
    return True, f"ok:{used}/{cap}"


# -------------------- Guardrail 2: Package Sanitizer & Normalizer --------------------

_TRANSIT_RAW_URL_HOST_SUFFIXES = (
    "guangyapan.com",
    "feijipan.com",
    "115.com",
    "115cdn.com",
    "115cdn.net",
    "anxia.com",
    "115vod.com",
    "139.com",
    "10086.cn",
    "mcloud.139.com",
    "cmecloud.cn",
)


def _safe_transit_name(name: str) -> str:
    """Strict single-component filename from cloud listings: no traversal, no separators."""
    raw = str(name or "")
    if not raw or raw in (".", ".."):
        raise ValueError("unsafe_transit_filename")
    if "/" in raw or "\\" in raw or "\x00" in raw or any(ord(ch) < 32 for ch in raw):
        raise ValueError("unsafe_transit_filename")
    if Path(raw).is_absolute() or Path(raw).name != raw:
        raise ValueError("unsafe_transit_filename")
    if len(raw.encode("utf-8")) > 255:
        raise ValueError("unsafe_transit_filename")
    return raw


def _contained_child(base: Path, name: str) -> Path:
    safe = _safe_transit_name(name)
    base_resolved = base.resolve()
    child = (base_resolved / safe).resolve()
    if child == base_resolved or child.parent != base_resolved or base_resolved not in child.parents:
        raise ValueError("transit_path_escape")
    return child


def _is_allowed_transit_raw_url(url: str) -> bool:
    s = str(url or "")
    if not s or any(ch.isspace() or ord(ch) < 32 for ch in s) or "\\" in s:
        return False
    try:
        p = urllib.parse.urlsplit(s)
    except ValueError:
        return False
    if p.scheme != "https" or not p.hostname:
        return False
    if p.username is not None or p.password is not None:
        return False
    try:
        port = p.port
    except ValueError:
        return False
    if port not in (None, 443):
        return False
    host = p.hostname.lower().rstrip(".")
    if host == "download4.caiyun.feixin.10086.cn":
        return True
    for suffix in _TRANSIT_RAW_URL_HOST_SUFFIXES:
        if host == suffix or host.endswith("." + suffix):
            return True
    return False


def _safe_filename(name: str) -> str:
    cleaned = re.sub(r'[\\/:*?"<>|\x00-\x1f]', " ", str(name or "")).strip()
    return re.sub(r"\s+", " ", cleaned)


def _norm_folder_name(title: str, year, tmdb_id) -> str:
    safe_title = _safe_filename(title)
    yr_part = f" ({year})" if year else ""
    tmdb_part = f" {{tmdb-{tmdb_id}}}" if tmdb_id else ""
    return f"{safe_title}{yr_part}{tmdb_part}"


def _extract_sub_lang_suffix(fname: str) -> str:
    low = fname.lower()
    if any(k in low for k in (".chs", ".zh-cn", "简体", "简中", "简英", "简繁")):
        return ".zh-CN"
    if any(k in low for k in (".cht", ".zh-tw", "繁体", "繁中")):
        return ".zh-TW"
    if any(k in low for k in (".chi", ".zh", "中文", "中字", "双语")):
        return ".zh"
    if any(k in low for k in (".eng", ".en.")):
        return ".en"
    return ""


def sanitize_and_normalize_package(
    raw_dir: Path,
    clean_dir: Path,
    *,
    title: str,
    year: int | None,
    tmdb_id: int | None,
    media_type: str = "movie",
    min_main_video_bytes: int = 50 * 1024 * 1024,
    min_movie_feature_bytes: int = MIN_MOVIE_FEATURE_BYTES,
    min_tv_episode_bytes: int = MIN_TV_EPISODE_BYTES,
    min_anime_episode_bytes: int = MIN_ANIME_EPISODE_BYTES,
    is_anime: bool | None = None,
    episodes: list[int] | None = None,
) -> dict:
    """Guardrail 2: Clean junk/ad/sample files, keep main video(s) + valid subtitles,
    and normalize into clean_dir/{Title} ({Year}) {tmdb-ID}/{Title} ({Year}).ext."""
    raw_dir = Path(raw_dir)
    clean_dir = Path(clean_dir)
    if clean_dir.exists():
        shutil.rmtree(clean_dir)
    clean_dir.mkdir(parents=True, exist_ok=True)

    safe_title = _safe_filename(title)
    yr_part = f" ({year})" if year else ""
    norm_folder_name = f"{safe_title}{yr_part}{f' {{tmdb-{tmdb_id}}}' if tmdb_id else ''}"
    dest_dir = clean_dir / norm_folder_name
    dest_dir.mkdir(parents=True, exist_ok=True)

    videos: list[tuple[Path, int]] = []
    subs: list[tuple[Path, int]] = []
    filtered_out: list[dict] = []

    for dp, _dns, fns in os.walk(raw_dir):
        for fn in sorted(fns):
            fp = Path(dp, fn)
            if not fp.is_file():
                continue
            ext = fp.suffix.lower()
            sz = fp.stat().st_size
            if ext in JUNK_EXTS or fn.startswith("."):
                filtered_out.append({"name": fn, "size": sz, "reason": "junk_ext"})
                continue
            if ext in VIDEO_EXTS:
                if AD_VIDEO_RE.search(fn):
                    filtered_out.append({"name": fn, "size": sz, "reason": "ad_or_sample_video"})
                    continue
                videos.append((fp, sz))
            elif ext in SUB_EXTS:
                if sz <= 0 or sz > 100 * 1024 * 1024:
                    filtered_out.append({"name": fn, "size": sz, "reason": "invalid_sub_size"})
                    continue
                subs.append((fp, sz))
            else:
                filtered_out.append({"name": fn, "size": sz, "reason": "unsupported_ext"})

    if not videos:
        return {
            "ok": False,
            "reason": "no_valid_video_after_sanitize",
            "norm_folder_name": norm_folder_name,
            "kept_files": [],
            "filtered_out": filtered_out,
        }

    anime_mode = bool(is_anime) or str(media_type or "").lower() == "anime"
    ep_floor = int(min_anime_episode_bytes) if anime_mode else int(min_tv_episode_bytes)
    ad_drop_floor = min(ep_floor, min_main_video_bytes) if anime_mode else min_main_video_bytes

    # Filter mini ad/intro clips when a genuine feature video exists
    max_vid_size = max(sz for _, sz in videos)
    kept_videos: list[tuple[Path, int]] = []
    if media_type == "movie":
        # For a movie, keep only the largest main feature video (and drop small ad/extra clips)
        videos.sort(key=lambda x: x[1], reverse=True)
        main_fp, main_sz = videos[0]
        if main_sz < int(min_movie_feature_bytes):
            filtered_out.append({"name": main_fp.name, "size": main_sz, "reason": "movie_too_small"})
            return {
                "ok": False,
                "reason": f"movie_too_small:{main_fp.name}:{main_sz}<{int(min_movie_feature_bytes)}",
                "min_bytes": int(min_movie_feature_bytes),
                "norm_folder_name": norm_folder_name,
                "kept_files": [],
                "filtered_out": filtered_out,
            }
        kept_videos.append((main_fp, main_sz))
        for fp, sz in videos[1:]:
            reason = "mini_ad_video" if (max_vid_size >= 200 * 1024 * 1024 and sz < min_main_video_bytes) else "secondary_non_main_video"
            filtered_out.append({"name": fp.name, "size": sz, "reason": reason})
    else:
        req_eps = {int(x) for x in (episodes or []) if int(x) > 0}
        if req_eps:
            from lib.ft_naming import ep_of as _epof_scope
            matched = [(fp, sz) for fp, sz in videos if (_epof_scope(fp.name) or 0) in req_eps]
            if matched:
                for fp, sz in videos:
                    if (_epof_scope(fp.name) or 0) not in req_eps:
                        filtered_out.append({"name": fp.name, "size": sz, "reason": "outside_requested_episodes"})
                videos = matched
                max_vid_size = max(sz for _, sz in videos)
        for fp, sz in videos:
            if max_vid_size >= 200 * 1024 * 1024 and sz < ad_drop_floor:
                filtered_out.append({"name": fp.name, "size": sz, "reason": "mini_ad_video"})
                continue
            kept_videos.append((fp, sz))

    def _extract_tv_se(fname: str) -> str | None:
        from lib.ft_naming import (
            ep_of as _epof,
            has_invalid_episode_year_tag as _bad_yr_ep,
            is_valid_episode_number as _valid_ep,
            season_of as _season_of,
        )
        fname = fname.lstrip(".")
        if _bad_yr_ep(fname):
            return None
        e = _epof(fname)
        if not _valid_ep(e, is_anime=anime_mode):
            return None
        sn = _season_of(fname) or 1
        try:
            sn = max(1, int(sn))
        except (TypeError, ValueError):
            sn = 1
        return f"S{sn:02d}E{int(e):02d}"

    kept_files: list[dict] = []
    base_stem = f"{safe_title}{yr_part}"

    # For TV: deduplicate duplicate encodings of the same SxxEyy (keep highest bitrate / largest)
    if media_type == "tv":
        from lib.ft_naming import has_explicit_episode_tag as _has_ep_tag, has_invalid_episode_year_tag as _bad_yr_ep
        if len(kept_videos) == 1 and not _has_ep_tag(kept_videos[0][0].name):
            fp0, sz0 = kept_videos[0]
            filtered_out.append({"name": fp0.name, "size": sz0, "reason": "tv_single_file_missing_episode_tag"})
            return {
                "ok": False,
                "reason": f"tv_single_file_missing_episode_tag:{fp0.name}",
                "norm_folder_name": norm_folder_name,
                "kept_files": [],
                "filtered_out": filtered_out,
            }
        by_ep: dict[str, tuple[Path, int]] = {}
        untagged: list[tuple[Path, int]] = []
        for fp, sz in kept_videos:
            if _bad_yr_ep(fp.name):
                filtered_out.append({"name": fp.name, "size": sz, "reason": "invalid_episode_year_tag"})
                continue
            tag = _extract_tv_se(fp.name)
            if tag:
                prev = by_ep.get(tag)
                if prev is None:
                    by_ep[tag] = (fp, sz)
                elif sz > prev[1]:
                    filtered_out.append({"name": prev[0].name, "size": prev[1], "reason": f"dup_episode_lower_bitrate:{tag}"})
                    by_ep[tag] = (fp, sz)
                else:
                    filtered_out.append({"name": fp.name, "size": sz, "reason": f"dup_episode_lower_bitrate:{tag}"})
            else:
                untagged.append((fp, sz))
        ordered_tv: list[tuple[str, Path, int]] = [(k, v[0], v[1]) for k, v in sorted(by_ep.items())]
        if not ordered_tv and len(untagged) <= 1:
            for fp, sz in untagged:
                filtered_out.append({"name": fp.name, "size": sz, "reason": "tv_single_file_missing_episode_tag"})
            return {
                "ok": False,
                "reason": "tv_single_file_missing_episode_tag",
                "norm_folder_name": norm_folder_name,
                "kept_files": [],
                "filtered_out": filtered_out,
            }
        next_n = len(ordered_tv) + 1
        for fp, sz in untagged:
            tag = f"S01E{next_n:02d}"
            while tag in by_ep:
                next_n += 1
                tag = f"S01E{next_n:02d}"
            ordered_tv.append((tag, fp, sz))
            next_n += 1
        video_stage_list = ordered_tv
    else:
        video_stage_list = [("", fp, sz) for fp, sz in kept_videos]

    # Tiered floor for TV/anime episodes: drop undersized ad/sample/fragment files
    # individually instead of rejecting an entire valid pack; only reject when 0 valid episodes remain.
    if media_type in ("tv", "anime"):
        kept_stage = []
        tiny = []
        for tag, fp, sz in video_stage_list:
            if sz < ep_floor:
                tiny.append((fp.name, sz))
                filtered_out.append({"name": fp.name, "size": sz, "reason": "episode_too_small"})
            else:
                kept_stage.append((tag, fp, sz))
        video_stage_list = kept_stage
        if not video_stage_list:
            nm0, sz0 = tiny[0] if tiny else ("unknown", 0)
            return {
                "ok": False,
                "reason": f"tv_episode_too_small:{nm0}:{sz0}<{ep_floor}",
                "min_bytes": ep_floor,
                "anime_mode": anime_mode,
                "norm_folder_name": norm_folder_name,
                "kept_files": [],
                "filtered_out": filtered_out,
            }

    # Stage normalized videos (hardlink when same fs to avoid extra SSD writes, fallback copy2)
    vid_stems_by_ep: dict[str, str] = {}
    for ep_tag, fp, sz in video_stage_list:
        ext = fp.suffix.lower()
        if media_type == "movie":
            target_name = f"{base_stem}{ext}"
        else:
            target_name = f"{base_stem} - {ep_tag}{ext}"
            vid_stems_by_ep[ep_tag] = f"{base_stem} - {ep_tag}"
        dst = dest_dir / target_name
        try:
            os.link(fp, dst)
        except OSError:
            shutil.copy2(fp, dst)
        kept_files.append({"kind": "video", "src_name": fp.name, "target_name": target_name, "local_path": str(dst), "size": sz})

    # Stage valid external subtitles aligned to movie or matching TV episode stem
    used_sub_names: set[str] = set()
    for idx, (fp, sz) in enumerate(subs):
        ext = fp.suffix.lower()
        lang = _extract_sub_lang_suffix(fp.name)
        if media_type == "movie":
            cand = f"{base_stem}{lang}{ext}"
            n = 2
            while cand in used_sub_names:
                cand = f"{base_stem}{lang}.{n}{ext}"
                n += 1
        else:
            sub_ep = _extract_tv_se(fp.name)
            if sub_ep and sub_ep in vid_stems_by_ep:
                ep_stem = vid_stems_by_ep[sub_ep]
                cand = f"{ep_stem}{lang}{ext}"
                n = 2
                while cand in used_sub_names:
                    cand = f"{ep_stem}{lang}.{n}{ext}"
                    n += 1
            else:
                cand = _safe_filename(fp.name)
                if cand in used_sub_names:
                    cand = f"{Path(cand).stem}.{idx+1}{ext}"
        used_sub_names.add(cand)
        dst = dest_dir / cand
        try:
            os.link(fp, dst)
        except OSError:
            shutil.copy2(fp, dst)
        kept_files.append({"kind": "subtitle", "src_name": fp.name, "target_name": cand, "local_path": str(dst), "size": sz})

    return {
        "ok": True,
        "norm_folder_name": norm_folder_name,
        "dest_dir": str(dest_dir),
        "kept_files": kept_files,
        "filtered_out": filtered_out,
        "total_bytes": sum(x["size"] for x in kept_files),
    }


# -------------------- Three-Drive Source Helpers --------------------

def search_pansou_3drives(
    title: str,
    blocked_kw: list[str] | None = None,
    timeout: int = 20,
    *,
    aliases: list[str] | None = None,
    year: int | None = None,
    media_type: str = "tv",
) -> dict:
    """Strictly 3 drives (mobile/139, guangya, 115) + magnet/ed2k; supports alias expansion with year guard."""
    queries = [title] + [a for a in (aliases or []) if a and a != title]
    out = {"mobile": [], "guangya": [], "115": [], "magnet": [], "ed2k": []}
    seen_urls: dict[str, set[str]] = {k: set() for k in out}
    first_exc: Exception | None = None
    any_ok = False
    for q_idx, kw in enumerate(queries):
        u = PANSOU_API + "?kw=" + urllib.parse.quote(kw) + "&res=all"
        try:
            with _NO_PROXY.open(urllib.request.Request(u), timeout=timeout) as r:
                raw = r.read().decode("utf-8", "replace")
            merged = ((json.loads(raw).get("data") or {}).get("merged_by_type") or {})
            any_ok = True
        except Exception as exc:
            if first_exc is None:
                first_exc = exc
            continue
        short_alias = (q_idx > 0 and len(kw.strip()) <= 2)
        for k in out:
            for it in (merged.get(k) or []):
                note = str(it.get("note") or "")
                url = str(it.get("url") or "").strip()
                if not url or url in seen_urls[k] or is_blocked_release_text(note, blocked_kw):
                    continue
                from lib.ft_content_filter import title_matches_candidate_note as _rp_match_note
                _ok_m, _ = _rp_match_note(title, note, aliases=aliases, media_type=media_type, year=year)
                if not _ok_m:
                    continue
                seen_urls[k].add(url)
                out[k].append({
                    "url": url,
                    "password": str(it.get("password") or it.get("pwd") or "").strip(),
                    "note": note[:120],
                    "datetime": str(it.get("datetime") or ""),
                })
    if not any_ok and first_exc is not None:
        raise first_exc
    return out


def _load_guangya_creds_ro(db_path: Path = OPENLIST_DB) -> dict:
    con = None
    try:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5.0)
        con.execute("PRAGMA query_only=ON")
        row = con.execute("SELECT addition FROM x_storages WHERE mount_path='/guangya' AND disabled=0").fetchone()
    finally:
        if con is not None:
            con.close()
    if not row:
        raise RuntimeError("guangya_storage_unavailable")
    c = json.loads(row[0] or "{}")
    if not c.get("access_token") or not c.get("device_id"):
        raise RuntimeError("guangya_credentials_missing")
    return c


def _gy_post(path: str, body: dict, timeout: int = 60) -> dict:
    c = _load_guangya_creds_ro()
    headers = {
        "Content-Type": "application/json",
        "Authorization": "Bearer " + c["access_token"],
        "Did": c["device_id"],
        "Dt": "4",
        "User-Agent": "Mozilla/5.0",
    }
    req = urllib.request.Request(GUANGYA_API + path, data=json.dumps(body).encode("utf-8"), headers=headers)
    with _NO_PROXY.open(req, timeout=timeout) as resp:
        r = json.loads(resp.read(16 * 1024 * 1024).decode("utf-8", "replace"))
    if r.get("code") not in (None, 0):
        raise RuntimeError(f"gy_api_err:{r.get('code')}")
    return r.get("data") or {}


def guangya_ensure_transit_dir(job_id: str) -> tuple[str, str]:
    """Ensure /guangya/_ft_transit/<job_id> exists and return (vpath, fileId)."""
    root_v = "/guangya/_ft_transit"
    job_v = f"{root_v}/{job_id}"
    openlist_request("POST", "/api/fs/mkdir", {"path": root_v}, timeout=20)
    openlist_request("POST", "/api/fs/mkdir", {"path": job_v}, timeout=20)
    # Resolve fileId via GuangYa native list
    d = _gy_post("/userres/v1/file/get_file_list", {"parentId": "", "page": 0, "pageSize": 100, "orderBy": 3, "sortType": 1})
    root_hit = next((f for f in (d.get("list") or []) if f.get("resType") == 2 and f.get("fileName") == "_ft_transit"), None)
    if not root_hit:
        raise RuntimeError("guangya_transit_root_missing")
    d2 = _gy_post("/userres/v1/file/get_file_list", {"parentId": root_hit["fileId"], "page": 0, "pageSize": 100, "orderBy": 3, "sortType": 1})
    job_hit = next((f for f in (d2.get("list") or []) if f.get("resType") == 2 and f.get("fileName") == job_id), None)
    if not job_hit:
        raise RuntimeError("guangya_job_transit_dir_missing")
    return job_v, str(job_hit["fileId"])


def guangya_restore_share_to_transit(share_url: str, code: str, job_id: str, media_type: str = "movie",
                                     episodes: list[int] | None = None) -> dict:
    """Save video + subtitle files from a GuangYa share URL into /guangya/_ft_transit/<job_id>.
    When `episodes` is provided, only those episode numbers are restored (scoped补齐)."""
    parsed = urllib.parse.urlparse(share_url)
    sid = parsed.path.split("/s/")[-1].strip("/")
    q = urllib.parse.parse_qs(parsed.query)
    pwd = code or (q.get("code") or [""])[0]
    tok_d = _gy_post("/userres/v1/get_share_access_token", {"shareId": sid, "code": pwd})
    stoken = str(tok_d.get("accessToken") or "")
    if not stoken:
        raise RuntimeError("guangya_share_token_missing")

    # Walk share files (max depth 3)
    files: list[dict] = []
    def _walk(parent_id: str, depth: int) -> None:
        cursor = None
        for _ in range(20):
            body = {"accessToken": stoken, "parentId": parent_id, "pageSize": 100, "orderBy": 3, "sortType": 1}
            if cursor:
                body["cursor"] = cursor
            d = _gy_post("/userres/v1/get_share_page_files_list", body)
            for f in (d.get("list") or []):
                if f.get("resType") == 2:
                    if depth < 3:
                        _walk(str(f["fileId"]), depth + 1)
                else:
                    files.append({
                        "id": str(f["fileId"]),
                        "name": str(f.get("fileName") or ""),
                        "size": int(f.get("fileSize") or 0),
                    })
            if not d.get("hasMore") or not d.get("cursor"):
                break
            cursor = d["cursor"]
    _walk("", 0)

    # Select clean videos + subtitles only (avoid pulling junk from share!)
    vids = [f for f in files if Path(f["name"]).suffix.lower() in VIDEO_EXTS and not AD_VIDEO_RE.search(f["name"])]
    subs = [f for f in files if Path(f["name"]).suffix.lower() in SUB_EXTS and f["size"] > 0]
    ep_filter = sorted({int(x) for x in (episodes or []) if int(x) > 0})
    if ep_filter:
        want = set(ep_filter)
        # Same episode may have multiple 4K/1080p versions in a share; keep the largest
        # candidate per episode to avoid downloading duplicate versions.
        by_ep: dict[int, dict] = {}
        for f in vids:
            from lib.ft_common import ep_of
            ep = ep_of(f["name"])
            if ep not in want:
                continue
            prev = by_ep.get(ep)
            if prev is None or int(f.get("size") or 0) > int(prev.get("size") or 0):
                by_ep[ep] = f
        vids = [by_ep[e] for e in sorted(by_ep)]
        if not vids:
            raise RuntimeError("guangya_share_no_valid_video_for_episodes")
        from lib.ft_common import ep_of as _epof
        subs = [s for s in subs if _epof(s["name"]) in want]
    if not vids:
        raise RuntimeError("guangya_share_no_valid_video")
    if media_type == "movie":
        # Prefer high-bitrate 4K/1080p reasonable single movie (<= 45 GiB; prefer MKV/MP4 over raw ISO unless only ISO)
        non_iso = [v for v in vids if Path(v["name"]).suffix.lower() != ".iso" and v["size"] <= 45 * (1024 ** 3)]
        pool = non_iso or [v for v in vids if v["size"] <= 48 * (1024 ** 3)] or vids
        pool.sort(key=lambda x: x["size"], reverse=True)
        chosen = [pool[0]] + subs[:8]
    else:
        chosen = vids + subs

    job_v, job_fid = guangya_ensure_transit_dir(job_id)
    d_res = _gy_post("/userres/v1/restore_share", {
        "accessToken": stoken,
        "fileIds": [x["id"] for x in chosen],
        "parentId": job_fid,
    })
    tid = d_res.get("taskId")
    if not tid:
        raise RuntimeError("guangya_restore_taskid_missing")
    deadline = time.monotonic() + 300
    while time.monotonic() < deadline:
        t = _gy_post("/userres/v1/get_task_status", {"taskId": tid})
        st = t.get("status")
        detail = t.get("detail") or {}
        if st == 3 or (st == 2 and detail.get("code") not in (None, 0)):
            raise RuntimeError(f"guangya_restore_failed:status={st}")
        if st == 2:
            break
        time.sleep(2)
    else:
        raise TimeoutError("guangya_restore_timeout")

    # Wait until OpenList sees restored files
    for _ in range(10):
        r = openlist_request("POST", "/api/fs/list", {"path": job_v, "page": 1, "per_page": 200, "refresh": True}, timeout=20)
        got = (r.get("data") or {}).get("content") or []
        if len(got) >= len(chosen):
            return {"cloud_transit_dir": job_v, "files": [{"name": x["name"], "size": int(x.get("size") or 0)} for x in got]}
        time.sleep(2)
    raise RuntimeError("guangya_transit_files_not_visible")


def submit_and_wait_offline_with_timeout(
    provider: str,
    url: str,
    job_id: str,
    *,
    timeout_sec: int = 900,
    ol_req_fn=None,
    sleep_fn=None,
) -> dict:
    """Guardrail 3: Submit magnet/ed2k/HTTP offline to /guangya/_ft_transit/<job_id> or /115/_ft_transit/<job_id>.
    If not 100% within timeout_sec (default 15m), actively cancel task and clean cloud transit dir."""
    req_fn = ol_req_fn or openlist_request
    sleeper = sleep_fn or time.sleep
    if provider == "guangya":
        tool, root_v = "GuangYaPan", "/guangya/_ft_transit"
    elif provider == "115":
        tool, root_v = "115 Cloud", "/115/_ft_transit"
    else:
        raise ValueError(f"unsupported_offline_provider:{provider}")

    job_v = f"{root_v}/{job_id}"
    req_fn("POST", "/api/fs/mkdir", {"path": root_v})
    req_fn("POST", "/api/fs/mkdir", {"path": job_v})

    sub = req_fn("POST", "/api/fs/add_offline_download", {
        "path": job_v,
        "urls": [url],
        "tool": tool,
        "delete_policy": "delete_never",
    })
    if sub.get("code") != 200:
        # Handle 115 10008 already-exists gracefully without blind resubmit
        msg = str(sub.get("message") or "")
        if provider == "115" and "10008" in msg:
            return {"ok": False, "status": "115_10008_takeover_needed", "cloud_transit_dir": job_v}
        safe_remove_cloud_transit(job_v, ol_req_fn=req_fn)
        return {"ok": False, "status": f"submit_failed:code={sub.get('code')}", "cloud_transit_dir": job_v}

    tasks = (sub.get("data") or {}).get("tasks") or []
    tid = str(tasks[0].get("id")) if tasks else ""
    deadline = time.monotonic() + max(1, int(timeout_sec))
    poll_s = 15

    while time.monotonic() < deadline:
        und = req_fn("GET", "/api/task/offline_download/undone")
        und_list = (und.get("data") or []) if und.get("code") == 200 else []
        match_u = next((t for t in und_list if (tid and str(t.get("id")) == tid) or (not tid and job_id in str(t.get("name") or ""))), None)
        if match_u is not None:
            if not tid:
                tid = str(match_u.get("id") or "")
            if match_u.get("error"):
                if tid:
                    req_fn("POST", f"/api/task/offline_download/cancel?tid={urllib.parse.quote(tid)}")
                safe_remove_cloud_transit(job_v, ol_req_fn=req_fn)
                return {"ok": False, "status": f"offline_error:{str(match_u.get('error'))[:100]}", "tid": tid, "cancelled": True}
            sleeper(min(poll_s, max(1, deadline - time.monotonic())))
            poll_s = min(60, poll_s + 10)
            continue

        # Not in undone: check done
        dn = req_fn("GET", "/api/task/offline_download/done")
        dn_list = (dn.get("data") or []) if dn.get("code") == 200 else []
        match_d = next((t for t in dn_list if (tid and str(t.get("id")) == tid) or (not tid and job_id in str(t.get("name") or ""))), None)
        if match_d is not None:
            if match_d.get("error") or match_d.get("state") not in (2,):
                safe_remove_cloud_transit(job_v, ol_req_fn=req_fn)
                return {"ok": False, "status": f"offline_done_failed:state={match_d.get('state')}", "tid": tid}
            # Verify actual files appeared in cloud_transit_dir
            ls = req_fn("POST", "/api/fs/list", {"path": job_v, "page": 1, "per_page": 200, "refresh": True})
            content = (ls.get("data") or {}).get("content") or []
            if content:
                return {"ok": True, "status": "OFFLINE_DONE", "tid": tid, "cloud_transit_dir": job_v, "files": content}
        sleeper(min(15, max(1, deadline - time.monotonic())))

    # Timeout reached -> Guardrail 3: actively cancel zombie offline task + clean cloud transit dir!
    cancelled = False
    if tid:
        c_res = req_fn("POST", f"/api/task/offline_download/cancel?tid={urllib.parse.quote(tid)}")
        cancelled = c_res.get("code") == 200
    cleaned = safe_remove_cloud_transit(job_v, ol_req_fn=req_fn)
    return {
        "ok": False,
        "status": "OFFLINE_TIMEOUT_CANCELLED",
        "tid": tid,
        "timeout_sec": timeout_sec,
        "cancelled": cancelled,
        "cloud_cleaned": cleaned,
    }


def safe_remove_cloud_transit(cloud_job_dir: str, ol_req_fn=None) -> bool:
    """Strictly delete ONLY /guangya/_ft_transit/<job_id> or /115/_ft_transit/<job_id>; NEVER touch other dirs."""
    p = str(cloud_job_dir or "").rstrip("/")
    if not re.fullmatch(r"/(?:guangya|115)/_ft_transit/[A-Za-z0-9_.-]+", p):
        raise PermissionError(f"refuse_non_transit_cloud_delete:{p}")
    req_fn = ol_req_fn or openlist_request
    parent = os.path.dirname(p)
    name = os.path.basename(p)
    r = req_fn("POST", "/api/fs/remove", {"dir": parent, "names": [name]})
    return r.get("code") == 200


def download_cloud_transit_to_local(
    cloud_job_dir: str,
    local_raw_dir: Path,
    *,
    rate_limit_mbps: float | None = None,
    max_depth: int = 3,
) -> dict:
    """Recursively download files from /guangya/_ft_transit/<job_id> or /115/_ft_transit/<job_id>
    to NAS local_raw_dir using resumable single-connection curl (-C -)."""
    local_raw_dir.mkdir(parents=True, exist_ok=True)
    downloaded: list[dict] = []
    total_bytes = 0

    def _walk_dl(vdir: str, dst_dir: Path, depth: int) -> None:
        nonlocal total_bytes
        r = openlist_request("POST", "/api/fs/list", {"path": vdir, "page": 1, "per_page": 200, "refresh": True}, timeout=30)
        if r.get("code") != 200:
            raise RuntimeError(f"cloud_list_fail:{vdir}:code={r.get('code')}")
        for it in ((r.get("data") or {}).get("content") or []):
            raw_nm = str(it.get("name") or "")
            if not raw_nm:
                continue
            nm = _safe_transit_name(raw_nm)
            child_v = vdir.rstrip("/") + "/" + nm
            if it.get("is_dir"):
                if depth < max_depth:
                    sub_dst = _contained_child(dst_dir, nm)
                    sub_dst.mkdir(parents=True, exist_ok=True)
                    _walk_dl(child_v, sub_dst, depth + 1)
                continue
            ext = Path(nm).suffix.lower()
            if ext in JUNK_EXTS:
                continue
            expected_sz = int(it.get("size") or 0)
            g = openlist_request("POST", "/api/fs/get", {"path": child_v, "password": ""}, timeout=30)
            raw_url = str((g.get("data") or {}).get("raw_url") or "")
            if g.get("code") != 200 or not raw_url:
                raise RuntimeError(f"cloud_get_raw_url_fail:{nm}:code={g.get('code')}")
            if not _is_allowed_transit_raw_url(raw_url):
                raise ValueError(f"unsafe_raw_url:{nm}")
            out_path = _contained_child(dst_dir, nm)
            priority_prefix = []
            if shutil.which("nice"):
                priority_prefix += ["nice", "-n", "10"]
            if shutil.which("ionice"):
                priority_prefix += ["ionice", "-c", "3"]
            cmd = priority_prefix + [
                "curl", "-fsSL", "--retry", "4", "--retry-delay", "5",
                "--proto", "=https", "--proto-redir", "=https", "--max-redirs", "0",
                "-C", "-",
                "-A", "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
                "-o", str(out_path),
            ]
            if rate_limit_mbps and rate_limit_mbps > 0:
                cmd.extend(["--limit-rate", f"{int(rate_limit_mbps * 1024)}K"])
            cmd.append(raw_url)
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=7200)
            if proc.returncode != 0:
                raise RuntimeError(f"curl_download_failed:{nm}:rc={proc.returncode}")
            actual_sz = out_path.stat().st_size
            if expected_sz > 0 and actual_sz != expected_sz:
                raise RuntimeError(f"download_size_mismatch:{nm}:got={actual_sz}:want={expected_sz}")
            total_bytes += actual_sz
            downloaded.append({"name": nm, "local_path": str(out_path), "size": actual_sz})

    _walk_dl(cloud_job_dir, local_raw_dir, 0)
    return {"ok": True, "files": downloaded, "total_bytes": total_bytes}


def publish_to_strm_safely(target_139_rel_dir: str) -> dict:
    """Refresh OpenList & CASX leaf lsdir cache, assert ft_mount_gate safety, and publish incremental STRM."""
    from lib.ft_mount_gate import assert_media_tree_safe
    from lib.ft_clients import CasxClient
    from lib.ft_guards import refresh_lsdir_and_wait, _fresh_terminal

    gate = assert_media_tree_safe(proj=str(PROJ), require_casx=True)
    if not gate.get("ok"):
        return {"ok": False, "reason": f"mount_gate_blocked:{gate.get('reasons')}"}

    # Warm OpenList directory listing for parent category + new leaf folder (best-effort)
    rel_clean = "/" + target_139_rel_dir.strip("/")
    parent_cat = os.path.dirname(rel_clean)
    try:
        openlist_request("POST", "/api/fs/list", {"path": "/139" + parent_cat, "page": 1, "per_page": 200, "refresh": True}, timeout=20)
        openlist_request("POST", "/api/fs/list", {"path": "/139" + rel_clean, "page": 1, "per_page": 200, "refresh": True}, timeout=20)
    except Exception:
        pass

    client = CasxClient()
    ls_ok = refresh_lsdir_and_wait(client, rel_clean, timeout=90, purge_rows=False, log=lambda *a: None)
    if not ls_ok:
        return {"ok": False, "reason": "lsdir_refresh_failed", "lsdir_ok": False}

    start_iso = datetime.datetime.now().astimezone().isoformat()
    code, _ = client.request("POST", "/dl302/strm/generate", {}, timeout=30)
    if not (200 <= code < 300):
        return {"ok": False, "reason": f"strm_generate_http_{code}", "lsdir_ok": ls_ok}

    gen_done = False
    for _ in range(45):
        time.sleep(2)
        sc, res = client.request("GET", "/dl302/strm/generate/status", timeout=15)
        if sc == 200 and isinstance(res, dict):
            state = _fresh_terminal(res, start_iso)
            if state in ("completed", "success"):
                gen_done = True
                break
            if state:
                return {"ok": False, "reason": f"strm_generate_failed:{state}", "lsdir_ok": ls_ok}

    if not gen_done:
        return {"ok": False, "reason": "strm_generate_timeout", "lsdir_ok": ls_ok}

    pub = subprocess.run(
        [sys.executable, str(PROJ / "scripts/ft_strm_publish.py"), "--full", "--additive", "--no-hooks"],
        capture_output=True, text=True, timeout=180,
    )
    return {
        "ok": pub.returncode == 0 and gen_done,
        "lsdir_ok": ls_ok,
        "strm_generated": gen_done,
        "publish_rc": pub.returncode,
        "publish_tail": (pub.stdout or pub.stderr or "")[-240:],
    }


# -------------------- Core Job Execution --------------------

DEFAULT_MEDIA_GUARD_PATTERN = (
    r"(?i)^(?!.*(?:扫码进群|防失联|公众号|在线文档地址|[-_.]temp[.]|_[0-9]{8}_[0-9]{6}))"
    r"(?!.*[-.](?:7z(?:[.][0-9]+)?|rar|zip|apk|exe|epub|pdf|mp3|flac|wav|m4a|aac|txt|nfo|jpe?g|png|webp|url|torrent)$).+"
)


def create_casx_tier1_task(
    title: str,
    year: int | None,
    tmdb_id: int | None,
    media_type: str,
    share_candidates: list[dict],
    *,
    is_ongoing: bool = False,
    dry_run: bool = False,
    trigger_run: bool = True,
) -> dict:
    """Tier 1 (139 direct save / auto-chase): validate live 139 share via cached_preview,
    respect CircuitBreaker139 & API budget, create CASX task with standard folder name,
    and optionally trigger immediate run."""
    from lib.ft_clients import CasxClient, created_task_id, normalize_139_share_url
    from lib.ft_common import CircuitBreaker139
    from lib.ft_env import cloud_root as _env_cloud_root
    from lib.ft_guards import api139_budget_level
    from lib.ft_preview_cache import cached_preview_batch

    if CircuitBreaker139().is_open():
        return {"ok": False, "reason": "139_circuit_breaker_open"}
    if api139_budget_level() != "ok":
        return {"ok": False, "reason": "139_api_budget_throttled"}

    client = CasxClient()
    cat_zh = "电影" if media_type == "movie" else ("动漫" if media_type == "anime" else "电视剧")
    series_cats = ("/电视剧/", "/动漫/")
    safe_t = _safe_filename(title)
    yr_part = f" ({year})" if year else ""
    tmdb_part = f" {{tmdb-{tmdb_id}}}" if tmdb_id else ""
    folder_name = f"{safe_t}{yr_part}{tmdb_part}"
    savepath = f"{_env_cloud_root().rstrip('/')}/{cat_zh}/{folder_name}"

    # Dedup against existing CASX tasks (same savepath, folder name, or tmdb_id column/tag)
    sc_t, existing_tasks = client.request("GET", "/tasks", timeout=15)
    if sc_t == 200 and isinstance(existing_tasks, list):
        for et in existing_tasks:
            esp = str(et.get("savepath") or "").rstrip("/")
            et_tmdb = et.get("tmdb_id")
            tmdb_eq = bool(tmdb_id and et_tmdb is not None and str(et_tmdb).strip() == str(tmdb_id).strip())
            if media_type == "movie":
                same = (
                    esp == savepath
                    or (tmdb_id and (f"{{tmdb-{tmdb_id}}}" in esp or tmdb_eq) and "/电影/" in esp)
                )
            else:
                same = (
                    esp == savepath
                    or (esp.rsplit("/", 1)[-1] == folder_name and any(sc in esp for sc in series_cats))
                    or (tmdb_id and (f"{{tmdb-{tmdb_id}}}" in esp or tmdb_eq) and any(sc in esp for sc in series_cats))
                )
            if same:
                return {
                    "ok": True,
                    "status": "ALREADY_IN_CASX",
                    "task_id": et.get("id"),
                    "savepath": esp,
                    "enabled": et.get("enabled"),
                }

    norm_cands: list[tuple[str, str]] = []
    seen_u: set[str] = set()
    for cand in (share_candidates or [])[:10]:
        raw_u = str(cand.get("url") or "").strip()
        note = str(cand.get("note") or "").strip()
        if not raw_u or "yun.139.com" not in raw_u:
            continue
        if re.search(r"(?:^|[^A-Za-z0-9])(?:HD)?(?:CAM|TS|TC|TELESYNC|TELECINE)|枪版|抢先版|尝鲜版|有声|小说|电子书|原声|OST|壁纸", note, re.I):
            continue
        norm_u = normalize_139_share_url(raw_u) or raw_u
        if norm_u in seen_u:
            continue
        seen_u.add(norm_u)
        norm_cands.append((norm_u, note))
    if not norm_cands:
        return {"ok": False, "reason": "no_clean_139_candidates"}

    note_by_url = dict(norm_cands)
    st_pb, pb_resp = cached_preview_batch(client, [u for u, _ in norm_cands[:8]], ttl=2700, timeout=120)
    pb_items = (pb_resp.get("items") or []) if (st_pb == 200 and isinstance(pb_resp, dict)) else []

    ranked_cands: list[tuple[float, dict]] = []
    for it in pb_items:
        if not isinstance(it, dict) or not it.get("ok"):
            continue
        u = str(it.get("shareurl") or "")
        mp = it.get("media_profile") or {}
        vids = int(mp.get("video_count") or 0)
        eps = int(mp.get("episode_count") or 0)
        tot_b = int(mp.get("total_size") or mp.get("max_file_size") or 0)
        max_b = int(mp.get("max_file_size") or tot_b)
        tot_gb = tot_b / (1024 ** 3)
        max_gb = max_b / (1024 ** 3)
        if vids <= 0:
            continue
        if media_type == "movie":
            if max_gb < 1.2 or tot_gb > 55.0 or vids > 6:
                continue
        else:
            if vids < 2 and tot_gb < 1.0:
                continue
        note = note_by_url.get(u, "")
        rfid = str(it.get("resolved_pdir_fid") or "").strip()
        task_url = u
        if rfid and rfid not in ("0", "root"):
            sep = "&" if ("?" in u) else "?"
            task_url = f"{u}{sep}fid={rfid}"
        # Score: prefer 4K/high-bitrate for movies, highest episode count + 4K for TV
        q_bonus = 10.0 if ("4K" in note.upper() or "2160" in note or "臻彩" in note or "HDR" in note.upper()) else 0.0
        if media_type == "movie":
            sc_val = min(max_gb, 35.0) + q_bonus
        else:
            sc_val = max(vids, eps) * 100.0 + min(tot_gb, 250.0) + q_bonus
        ranked_cands.append((
            sc_val,
            {
                "url": task_url,
                "base_url": u.split("?")[0],
                "rfid": (rfid if rfid and rfid not in ("0", "root") else None),
                "videos": vids,
                "episodes": eps,
                "total_gb": round(tot_gb, 2),
                "note": note[:80],
            },
        ))

    if not ranked_cands:
        return {"ok": False, "reason": "no_live_valid_139_share"}
    ranked_cands.sort(key=lambda pair: pair[0], reverse=True)

    # Fail-closed identity verification gate: inspect ACTUAL target subfolder (pdir_fid)
    # rather than stripping ?fid= to share root, and try top-3 ranked candidates in order.
    best = None
    last_gate_reason = "no_candidate_passed_identity_gate"
    try:
        from lib.ft_llm_gate import verify_candidate as _verify_cand
        from lib.ft_preview_cache import cached_preview as _cprev
        for _sc_val, cand_best in ranked_cands[:3]:
            _pv_fid = cand_best.get("rfid") or None
            _st_pv, _pv_d = _cprev(client, cand_best["base_url"], pdir_fid=_pv_fid, timeout=20)
            _top_names = [
                str(x.get("name") or "")
                for x in ((_pv_d or {}).get("items") or [])[:6]
            ] if (_st_pv == 200 and isinstance(_pv_d, dict)) else []
            _vg = _verify_cand(
                folder_name,
                share_url=cand_best["url"],
                share_note=cand_best.get("note") or "",
                files=_top_names,
                cat=cat_zh,
                use_llm=True,
            )
            if isinstance(_vg, dict) and _vg.get("match") is True:
                best = cand_best
                break
            last_gate_reason = f"identity_gate_rejected:{(_vg or {}).get('reason')}"
    except Exception as _vexc:
        return {"ok": False, "reason": f"identity_gate_error:{type(_vexc).__name__}"}

    if not best:
        return {"ok": False, "reason": last_gate_reason}

    if dry_run:
        return {"ok": True, "status": "DRY_RUN_TIER1", "savepath": savepath, "selected": best, "is_ongoing": is_ongoing}

    payload = {
        "taskname": folder_name,
        "shareurl": best["url"],
        "shareurls": [best["url"]],
        "savepath": savepath,
        "pattern": DEFAULT_MEDIA_GUARD_PATTERN,
        "replace": None,
        "account_choice": "__AUTO__",
        "task_type": "drama",
        "enabled": True,
        "skip_transferred_history": "follow",
        "ignore_extension": True,
        "sort_index": 1,
        "runweek_mode": "manual",
        "runweek": [],
    }
    st_c, resp = client.request("POST", "/tasks", payload, timeout=20)
    tid = created_task_id(resp) if 200 <= st_c < 300 else None
    if tid is None:
        return {"ok": False, "reason": f"casx_create_failed:http={st_c}"}

    run_status = "skipped"
    transferred = 0
    if trigger_run and not CircuitBreaker139().is_open() and api139_budget_level() == "ok":
        st_r, r_run = client.request("POST", f"/tasks/{tid}/run", {}, timeout=120)
        if 200 <= st_r < 300:
            run_status = "triggered"
            if isinstance(r_run, dict):
                cnt = ((r_run.get("result") or {}).get("counts") or {})
                transferred = int(cnt.get("transferred") or 0)
        else:
            run_status = f"http_{st_r}"

    return {
        "ok": True,
        "status": "TIER1_CREATED",
        "task_id": tid,
        "savepath": savepath,
        "is_ongoing": is_ongoing,
        "selected": best,
        "run_status": run_status,
        "transferred": transferred,
    }


def _parse_hhmm(s: str) -> tuple[int, int]:
    parts = str(s or "00:00").strip().split(":")
    return int(parts[0]), int(parts[1])


def in_night_window_cst(now_cst: datetime.datetime | None = None, policy: dict | None = None, *, for_admit: bool = True) -> tuple[bool, str]:
    """Check whether current CST time is inside the approved night low-peak window (default 00:15-06:30)."""
    cst = datetime.timezone(datetime.timedelta(hours=8))
    dt = now_cst or datetime.datetime.now(cst)
    aa = (policy or {}).get("auto_approve") or {}
    win = aa.get("night_window_cst") or ["00:15", "06:30"]
    start_h, start_m = _parse_hhmm(win[0])
    end_str = aa.get("night_admit_cutoff_cst", "06:15") if for_admit else win[1]
    end_h, end_m = _parse_hhmm(end_str)
    cur = dt.hour * 60 + dt.minute
    s_min = start_h * 60 + start_m
    e_min = end_h * 60 + end_m
    if s_min <= e_min:
        ok = s_min <= cur <= e_min
    else:
        ok = cur >= s_min or cur <= e_min
    return ok, f"{dt.strftime('%H:%M')} CST (window {win[0]}-{end_str})"


def select_next_approved_job(ledger: dict) -> dict | None:
    """Return highest-priority eligible queued/resumable job (high before normal, FIFO within tier)."""
    cands = [
        j for j in (ledger.get("jobs") or {}).values()
        if j.get("state") in ("APPROVED_QUEUED", "UPLOADING", "DOWNLOADING", "PAUSED_GATE")
    ]
    if not cands:
        return None
    def _sort_key(j: dict):
        # Always finish an in-progress UPLOADING/DOWNLOADING job first, then high priority, then created_at
        in_prog = 0 if j.get("state") in ("UPLOADING", "DOWNLOADING") else 1
        pr = 0 if str(j.get("priority") or "normal").lower() == "high" else 1
        return (in_prog, pr, str(j.get("created_at") or ""))
    cands.sort(key=_sort_key)
    return cands[0]


def enqueue_relay_job(
    ledger: dict,
    policy: dict,
    *,
    title: str,
    year: int | None,
    tmdb_id: int | None,
    media_type: str = "movie",
    source_mode: str = "auto",
    source_url: str = "",
    source_password: str = "",
    fallback_sources: list[dict] | None = None,
    estimated_gib: float = 15.0,
    priority: str = "normal",
    reason: str = "manual",
    episodes: list[int] | None = None,
    is_anime: bool | None = None,
    aliases: list[str] | None = None,
) -> dict:
    """Idempotently enqueue a Tier 2/3 relay job with multi-source fallback candidates.
    `episodes` scopes TV补齐 to the missing episode numbers only (no whole-season re-download)."""
    ep_list = sorted({int(x) for x in (episodes or []) if int(x) > 0})
    # Idempotent dedup on active/published jobs
    for existing in (ledger.get("jobs") or {}).values():
        if existing.get("state") in ("APPROVED_QUEUED", "UPLOADING", "DOWNLOADING", "PAUSED_GATE", "PUBLISHED"):
            same_tmdb = bool(tmdb_id and existing.get("tmdb_id") == tmdb_id and existing.get("media_type") == media_type)
            same_name = (str(existing.get("title") or "").strip() == str(title).strip() and existing.get("year") == year and existing.get("media_type") == media_type)
            if same_tmdb or same_name:
                old_eps = {int(x) for x in (existing.get("episodes") or []) if int(x) > 0}
                req_eps = set(ep_list)
                if ep_list and old_eps and not req_eps.issubset(old_eps) and existing.get("state") in ("APPROVED_QUEUED", "PAUSED_GATE"):
                    existing["episodes"] = sorted(old_eps | req_eps)
                    existing["updated_at"] = _now_iso()
                    if priority == "high":
                        existing["priority"] = "high"
                    save_ledger(ledger)
                elif priority == "high" and existing.get("priority") != "high" and existing.get("state") != "PUBLISHED":
                    existing["priority"] = "high"
                    existing["updated_at"] = _now_iso()
                    save_ledger(ledger)
                return {
                    "ok": True,
                    "dedup": True,
                    "job_id": existing["job_id"],
                    "state": existing["state"],
                    "priority": existing.get("priority", "normal"),
                    "title": title,
                    "episodes": existing.get("episodes") or [],
                }

    def _src_sig(url: str) -> str:
        u = str(url or "").strip()
        m_btih = re.search(r"xt=urn:btih:([A-Za-z0-9]+)", u, re.I)
        if m_btih:
            return "btih:" + m_btih.group(1).lower()
        return u.lower()

    # Exclude known-bad source URLs that failed permanently for this title within the last 14 days
    _bad_sigs: set[str] = set()
    _perm_fail_markers = (
        "movie_too_small", "guangya_share_no_valid_video", "no_valid_video",
        "wrong_media", "size_too_small", "invalid_share", "share_expired",
    )
    _cutoff_day = (datetime.date.today() - datetime.timedelta(days=14)).isoformat()
    for _ex in (ledger.get("jobs") or {}).values():
        if _ex.get("state") not in ("FAILED", "VERIFY_FAILED", "FINAL_VERIFY_FAILED"):
            continue
        _created = str(_ex.get("created_at") or _ex.get("updated_at") or "")[:10]
        if _created and _created < _cutoff_day:
            continue
        _same_t = bool(tmdb_id and _ex.get("tmdb_id") == tmdb_id and _ex.get("media_type") == media_type)
        _same_n = (str(_ex.get("title") or "").strip() == str(title).strip() and _ex.get("media_type") == media_type)
        if not (_same_t or _same_n):
            continue
        _rsn = str(_ex.get("last_error") or _ex.get("reason") or _ex.get("error") or "")
        if any(mk in _rsn for mk in _perm_fail_markers):
            if _ex.get("source_url"):
                _bad_sigs.add(_src_sig(_ex["source_url"]))
            for _ts in (_ex.get("tried_sources") or []):
                if isinstance(_ts, dict) and _ts.get("url"):
                    _bad_sigs.add(_src_sig(_ts["url"]))

    fb_list: list[dict] = [x for x in (fallback_sources or []) if _src_sig(x.get("url", "")) not in _bad_sigs]
    if source_mode == "auto":
        _eff_aliases = list(aliases) if aliases is not None else []
        if not _eff_aliases:
            try:
                from lib.ft_content_filter import expand_title_aliases as _exp_al
                _eff_aliases = _exp_al(title)[1:]
            except Exception:
                _eff_aliases = []
        ps = search_pansou_3drives(
            title,
            (policy.get("quality_gate") or {}).get("blocked_release_keywords"),
            aliases=_eff_aliases,
            year=year,
            media_type=media_type,
        )
        for g in ps.get("guangya", [])[:4]:
            if _src_sig(g.get("url", "")) not in _bad_sigs:
                fb_list.append({"mode": "guangya_share", "url": g["url"], "password": g.get("password", "")})
        for e in ps.get("ed2k", [])[:2]:
            if _src_sig(e.get("url", "")) not in _bad_sigs:
                fb_list.append({"mode": "115_offline", "url": e["url"], "password": ""})
        if not fb_list:
            for m in ps.get("magnet", [])[:4]:
                if _src_sig(m.get("url", "")) not in _bad_sigs:
                    fb_list.append({"mode": "guangya_offline", "url": m["url"], "password": ""})
        if not fb_list:
            for m in ps.get("magnet", [])[:2]:
                if _src_sig(m.get("url", "")) not in _bad_sigs:
                    fb_list.append({"mode": "115_offline", "url": m["url"], "password": ""})
        if not fb_list:
            err_code = "all_sources_previously_failed" if _bad_sigs else "no_tier2_or_tier3_source_found"
            return {"ok": False, "error": err_code, "title": title, "skipped_bad_sources": len(_bad_sigs)}
        first = fb_list.pop(0)
        source_mode = first["mode"]
        source_url = first["url"]
        source_password = first.get("password", "")
    elif source_url and _src_sig(source_url) in _bad_sigs:
        return {"ok": False, "error": "source_previously_failed", "title": title, "skipped_bad_sources": len(_bad_sigs)}

    jid = f"relay_{time.strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"
    job = {
        "job_id": jid,
        "title": title,
        "year": year,
        "tmdb_id": tmdb_id,
        "media_type": media_type,
        "is_anime": bool(is_anime) if is_anime is not None else (str(media_type or "").lower() == "anime"),
        "episodes": ep_list,
        "source_mode": source_mode,
        "source_url": source_url,
        "source_password": source_password,
        "fallback_sources": fb_list,
        "estimated_bytes": int(estimated_gib * (1024 ** 3)),
        "priority": "high" if str(priority).lower() == "high" else "normal",
        "enqueue_reason": reason,
        "state": "APPROVED_QUEUED",
        "created_at": _now_iso(),
        "updated_at": _now_iso(),
    }
    ledger["jobs"][jid] = job
    save_ledger(ledger)
    return {
        "ok": True,
        "dedup": False,
        "job_id": jid,
        "state": job["state"],
        "priority": job["priority"],
        "source_mode": source_mode,
        "fallbacks": len(fb_list),
        "title": title,
        "episodes": ep_list,
    }


def _verify_final_dir(c139, final_fid: str, expected: list[dict], *,
                      retries: int = FINAL_VERIFY_RETRIES, delay_s: float = FINAL_VERIFY_DELAY_S,
                      sleep_fn=time.sleep) -> tuple[bool, list[dict], dict | None]:
    """Wait for 139 move/list eventual consistency, then verify every file name+size."""
    items: list[dict] = []
    last_missing = None
    for attempt in range(max(1, int(retries))):
        try:
            items = c139.list_dir(final_fid)
        except Exception:
            items = []
        last_missing = None
        for up in expected:
            name = up.get("file_name") or up.get("name")
            size = int(up.get("size") or 0)
            if not any(x.get("name") == name and int(x.get("size") or 0) == size for x in items):
                last_missing = {"file_name": name, "size": size}
                break
        if last_missing is None:
            return True, items, None
        if attempt + 1 < max(1, int(retries)):
            sleep_fn(delay_s)
    return False, items, last_missing


def finalize_existing_job(job: dict, ledger: dict, policy: dict, *,
                          skip_publish: bool = False, log_fn=None) -> dict:
    """Recover a job whose files are already in final 139 dir (e.g. stale readback).

    Never re-downloads/re-uploads: verifies local clean receipt against the final
    139 directory with retries, publishes STRM, then cleans local+cloud transit.
    """
    log = log_fn or (lambda m: print(f"[relay] {m}", file=sys.stderr, flush=True))
    job_id = str(job["job_id"])
    media_type = str(job.get("media_type") or "movie")
    cat_zh = "电影" if media_type == "movie" else "电视剧"
    norm_folder = _norm_folder_name(str(job.get("title") or ""), job.get("year"), job.get("tmdb_id"))
    final_rel_dir = f"/家庭影院/{cat_zh}/{norm_folder}"
    local_job_dir = TRANSIT_ROOT / job_id
    clean_dir = local_job_dir / "clean" / norm_folder
    expected: list[dict] = []
    if clean_dir.is_dir():
        for fp in sorted(clean_dir.iterdir()):
            if fp.is_file() and fp.suffix.lower() in (VIDEO_EXTS | SUB_EXTS):
                expected.append({"file_name": fp.name, "size": fp.stat().st_size})
    if not expected:
        for u in (job.get("uploaded_files") or []):
            name = u.get("name") or u.get("file_name")
            if name:
                expected.append({"file_name": name, "size": int(u.get("size") or 0)})
    if not expected:
        job["state"] = "FINAL_VERIFY_FAILED"
        job["last_error"] = "finalize_missing_local_or_uploaded_receipt"
        job["updated_at"] = _now_iso()
        save_ledger(ledger)
        return {"ok": False, "job_id": job_id, "state": job["state"], "reason": job["last_error"]}
    c139 = Cloud139Client(log_fn=log)
    try:
        final_fid = c139.resolve_path("/139" + final_rel_dir, create_missing=False)
    except Exception as exc:
        job["state"] = "FINAL_VERIFY_FAILED"
        job["last_error"] = f"final_dir_missing:{type(exc).__name__}"
        job["updated_at"] = _now_iso()
        save_ledger(ledger)
        return {"ok": False, "job_id": job_id, "state": job["state"], "reason": job["last_error"]}
    ok, items, missing = _verify_final_dir(c139, final_fid, expected)
    if not ok:
        miss_name = (missing or {}).get("file_name") or "unknown"
        job["state"] = "FINAL_VERIFY_FAILED"
        job["last_error"] = f"final_dir_missing_or_size_mismatch:{miss_name}"
        job["updated_at"] = _now_iso()
        save_ledger(ledger)
        return {"ok": False, "job_id": job_id, "state": job["state"], "reason": job["last_error"]}
    pub_res = {"ok": True, "skipped": True} if skip_publish else publish_to_strm_safely(final_rel_dir)
    # Clean empty incoming wrapper if it still exists.
    try:
        incoming_base = str(policy.get("incoming_139_dir") or "/139/家庭影院/_incoming")
        incoming_vpath = f"{incoming_base.rstrip('/')}/{job_id}"
        try:
            incoming_fid = c139.resolve_path(incoming_vpath, create_missing=False)
            c139.trash_items([incoming_fid])
        except Exception:
            pass
    except Exception:
        pass
    local_cleaned = False
    if local_job_dir.exists() and TRANSIT_ROOT.resolve() in local_job_dir.resolve().parents:
        shutil.rmtree(local_job_dir)
        local_cleaned = True
    cloud_cleaned = False
    cloud_transit_dir = str(job.get("cloud_transit_dir") or "")
    if cloud_transit_dir:
        try:
            cloud_cleaned = safe_remove_cloud_transit(cloud_transit_dir)
        except Exception as exc:
            log(f"cloud cleanup failed for {job_id}: {type(exc).__name__}")
    job["state"] = "PUBLISHED" if pub_res.get("ok") else "UPLOADED_PENDING_PUBLISH"
    job["final_139_dir"] = "/139" + final_rel_dir
    job["uploaded_files"] = [{"name": x["file_name"], "size": x["size"]} for x in expected]
    job["local_cleaned"] = local_cleaned
    job["cloud_cleaned"] = cloud_cleaned
    job["publish"] = pub_res
    job.pop("resume_finalize", None)
    job.pop("last_error", None)
    job["updated_at"] = _now_iso()
    save_ledger(ledger)
    log(f"finalized {job_id}: verified={len(expected)} local_cleaned={local_cleaned} cloud_cleaned={cloud_cleaned} publish={pub_res.get('ok')}")
    return {"ok": bool(pub_res.get("ok")), "job_id": job_id, "state": job["state"],
            "final_139_dir": job["final_139_dir"], "verified_files": len(expected),
            "local_cleaned": local_cleaned, "cloud_cleaned": cloud_cleaned, "publish": pub_res}


def _execute_relay_job_unlocked(
    job: dict,
    ledger: dict,
    policy: dict,
    *,
    execute: bool = False,
    rate_mbps: float | None = None,
    yield_album: bool = True,
    skip_publish: bool = False,
    log_fn=None,
) -> dict:
    log = log_fn or (lambda m: print(f"[relay] {m}", file=sys.stderr, flush=True))
    job_id = str(job["job_id"])
    if job.get("resume_finalize"):
        if not execute:
            return {"ok": True, "mode": "dry_run", "job_id": job_id, "state": "FINALIZE_READY"}
        return finalize_existing_job(job, ledger, policy, skip_publish=skip_publish, log_fn=log)
    title = str(job["title"])
    year = job.get("year")
    tmdb_id = job.get("tmdb_id")
    media_type = str(job.get("media_type") or "movie")
    est_bytes = int(job.get("estimated_bytes") or (15 * 1024 ** 3))

    gate = check_disk_and_write_gates(est_bytes, ledger, policy)
    ledger["paused_low_disk"] = gate["paused_low_disk"]
    if not gate["admitted"]:
        job["state"] = "PAUSED_GATE"
        job["last_error"] = gate["reason"]
        job["updated_at"] = _now_iso()
        save_ledger(ledger)
        return {"ok": False, "job_id": job_id, "state": job["state"], "gate": gate}

    if not execute:
        return {"ok": True, "mode": "dry_run", "job_id": job_id, "gate": gate, "job": job}

    TRANSIT_ROOT.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(TRANSIT_ROOT, 0o700)
    local_job_dir = TRANSIT_ROOT / job_id
    raw_dir = local_job_dir / "raw"
    clean_dir = local_job_dir / "clean"
    ckpt_dir = local_job_dir / "ckpt"
    ckpt_dir.mkdir(parents=True, exist_ok=True)

    cloud_transit_dir = job.get("cloud_transit_dir") or ""
    provider_used = job.get("provider") or ""
    banned_hashes = set((ledger.get("banned_hashes_139") or {}).keys())

    # Step 1: Acquire source into cloud /_ft_transit/<job_id> with automatic multi-candidate fallback
    if not (job.get("local_raw_ready") and raw_dir.is_dir() and any(p.is_file() for p in raw_dir.rglob("*"))):
        primary_mode = str(job.get("source_mode") or "guangya_share")
        if primary_mode == "existing_cloud_transit":
            provider_used = "guangya" if cloud_transit_dir.startswith("/guangya/") else "115"
        else:
            attempts = [{"mode": primary_mode, "url": str(job.get("source_url") or ""), "password": str(job.get("source_password") or "")}]
            attempts.extend(job.get("fallback_sources") or [])
            acquired = False
            last_err = "no_source_candidates"
            for idx_a, cand in enumerate(attempts):
                src_mode = str(cand.get("mode") or "")
                src_url = str(cand.get("url") or "")
                src_pwd = str(cand.get("password") or "")
                if not src_mode or not src_url:
                    continue
                attempt_jid = job_id if idx_a == 0 else f"{job_id}_fb{idx_a}"
                job["state"] = "OFFLINE_RUNNING"
                job["updated_at"] = _now_iso()
                save_ledger(ledger)
                try:
                    if src_mode == "guangya_share":
                        provider_used = "guangya"
                        res_gy = guangya_restore_share_to_transit(src_url, src_pwd, attempt_jid, media_type=media_type, episodes=job.get("episodes") or None)
                        cloud_transit_dir = res_gy["cloud_transit_dir"]
                        acquired = True
                        break
                    elif src_mode == "guangya_offline":
                        provider_used = "guangya"
                        off = submit_and_wait_offline_with_timeout(
                            "guangya", src_url, attempt_jid, timeout_sec=int(policy.get("offline_timeout_sec", 900))
                        )
                        if off["ok"]:
                            cloud_transit_dir = off["cloud_transit_dir"]
                            acquired = True
                            break
                        last_err = str(off.get("status") or "guangya_offline_failed")
                    elif src_mode == "115_offline":
                        q_ok, q_msg = check_115_quota(ledger, policy)
                        if not q_ok:
                            last_err = f"115_quota:{q_msg}"
                            continue
                        lo, hi = policy.get("p115_backoff_sec") or [60, 180]
                        wait_s = random.randint(int(lo), int(hi))
                        log(f"115 random backoff {wait_s}s before offline submit")
                        time.sleep(wait_s)
                        provider_used = "115"
                        day = _today_cst()
                        ledger["daily_115_count"][day] = int(ledger["daily_115_count"].get(day, 0)) + 1
                        save_ledger(ledger)
                        off = submit_and_wait_offline_with_timeout(
                            "115", src_url, attempt_jid, timeout_sec=int(policy.get("offline_timeout_sec", 900))
                        )
                        if off["ok"]:
                            cloud_transit_dir = off["cloud_transit_dir"]
                            acquired = True
                            break
                        last_err = str(off.get("status") or "115_offline_failed")
                    else:
                        last_err = f"unsupported_source_mode:{src_mode}"
                except Exception as exc:
                    last_err = f"{src_mode}_err:{type(exc).__name__}:{str(exc)[:100]}"
                    log(f"candidate {idx_a} ({src_mode}) failed: {last_err}")
                    try:
                        safe_remove_cloud_transit(f"/{'guangya' if src_mode.startswith('guangya') else '115'}/_ft_transit/{attempt_jid}")
                    except Exception:
                        pass
            if not acquired:
                job["state"] = "PAUSED_115_QUOTA" if last_err.startswith("115_quota:") else "FAILED"
                job["last_error"] = last_err
                job["updated_at"] = _now_iso()
                save_ledger(ledger)
                return {"ok": False, "job_id": job_id, "state": job["state"], "reason": last_err}

        job["provider"] = provider_used
        job["cloud_transit_dir"] = cloud_transit_dir
        job["state"] = "DOWNLOADING"
        job["updated_at"] = _now_iso()
        save_ledger(ledger)

        dl = download_cloud_transit_to_local(cloud_transit_dir, raw_dir)
        day = _today_cst()
        ledger["daily_written_bytes"][day] = int(ledger["daily_written_bytes"].get(day, 0)) + int(dl["total_bytes"])
        job["downloaded_bytes"] = int(dl["total_bytes"])
        job["local_raw_ready"] = True
        save_ledger(ledger)

    # Step 2: Guardrail 2 — Sanitize & Normalize Package
    job["state"] = "SANITIZING"
    job["updated_at"] = _now_iso()
    save_ledger(ledger)
    job_is_anime = job.get("is_anime")
    if job_is_anime is None and media_type != "movie":
        try:
            import sqlite3 as _sq
            _dbp = PROJ / "data" / "app.db"
            if _dbp.exists():
                _c = _sq.connect(f"file:{_dbp}?mode=ro", uri=True, timeout=5)
                _row = None
                if tmdb_id:
                    _row = _c.execute("SELECT savepath FROM tasks WHERE tmdb_id=? LIMIT 1", (int(tmdb_id),)).fetchone()
                if not _row and title:
                    _row = _c.execute("SELECT savepath FROM tasks WHERE taskname LIKE ? LIMIT 1", (f"%{title}%",)).fetchone()
                _c.close()
                if _row and "/动漫/" in str(_row[0] or ""):
                    job_is_anime = True
        except Exception:
            job_is_anime = False
    san = sanitize_and_normalize_package(
        raw_dir, clean_dir, title=title, year=year, tmdb_id=tmdb_id, media_type=media_type,
        is_anime=bool(job_is_anime), episodes=job.get("episodes") or None,
    )
    if not san["ok"]:
        _fail_local_cleaned = False
        try:
            if local_job_dir.exists() and TRANSIT_ROOT.resolve() in local_job_dir.resolve().parents:
                shutil.rmtree(local_job_dir)
                _fail_local_cleaned = True
        except Exception as _ce:
            log(f"failed-job local cleanup err: {type(_ce).__name__}")
        _fail_cloud_cleaned = False
        if cloud_transit_dir:
            try:
                _fail_cloud_cleaned = safe_remove_cloud_transit(cloud_transit_dir)
            except Exception:
                _fail_cloud_cleaned = False
        job["state"] = "FAILED"
        job["last_error"] = san["reason"]
        job["local_cleaned"] = _fail_local_cleaned
        job["cloud_cleaned"] = _fail_cloud_cleaned
        job["updated_at"] = _now_iso()
        save_ledger(ledger)
        return {"ok": False, "job_id": job_id, "state": "FAILED", "sanitize": san, "local_cleaned": _fail_local_cleaned}

    # Step 3: 139 Native Multipart Upload to /139/家庭影院/_incoming/<job_id>/
    job["state"] = "UPLOADING"
    job["updated_at"] = _now_iso()
    save_ledger(ledger)
    c139 = Cloud139Client(log_fn=log)
    incoming_base = str(policy.get("incoming_139_dir") or "/139/家庭影院/_incoming")
    incoming_job_vpath = f"{incoming_base.rstrip('/')}/{job_id}"
    incoming_fid = c139.resolve_path(incoming_job_vpath, create_missing=True)

    rate_bps = select_rate_limit_bps(policy, override_mbps=rate_mbps)
    part_bytes = int(policy.get("upload_part_size_mib", 100)) * 1024 * 1024
    part_concurrency = max(1, min(3, int(policy.get("upload_part_concurrency", 1) or 1)))
    try:
        existing_incoming = {str(x.get("name") or ""): x for x in c139.list_dir(incoming_fid)}
    except Exception:
        existing_incoming = {}
    uploaded_receipts = []

    for fitem in san["kept_files"]:
        lpath = Path(fitem["local_path"])
        tname = fitem["target_name"]
        ckpt_file = ckpt_dir / f"{hashlib.sha256(tname.encode()).hexdigest()[:16]}.ckpt.json"
        existing_item = existing_incoming.get(tname)
        if (
            existing_item
            and not ckpt_file.is_file()
            and int(existing_item.get("size") or -1) == lpath.stat().st_size
            and existing_item.get("fileId")
        ):
            full_h, lsz = compute_file_sha256(lpath)
            log(f"[relay-resume] reusing already-uploaded {tname} in _incoming/{job_id} ({lsz} B)")
            up = {
                "status": "UPLOADED",
                "file_id": str(existing_item["fileId"]),
                "file_name": tname,
                "size": lsz,
                "sha256": full_h,
                "rapid_upload": True,
                "reused_incoming": True,
            }
            up["local_first64k_sha256"] = compute_first64k_sha256(lpath)
            up["kind"] = fitem["kind"]
            uploaded_receipts.append(up)
            continue
        try:
            up = c139.upload_file_resumable(
                lpath,
                incoming_fid,
                tname,
                checkpoint_path=ckpt_file,
                part_size_bytes=part_bytes,
                rate_limit_bps=rate_bps,
                banned_hashes=banned_hashes,
                yield_to_album_backup=bool(yield_album and policy.get("album_backup_yield_enabled", True)),
                part_concurrency=part_concurrency,
            )
        except HashBannedError as exc:
            job["state"] = "BLOCKED_HASH_BANNED"
            job["last_error"] = str(exc)
            job["updated_at"] = _now_iso()
            save_ledger(ledger)
            return {"ok": False, "job_id": job_id, "state": "BLOCKED_HASH_BANNED", "reason": str(exc)}
        up["local_first64k_sha256"] = compute_first64k_sha256(lpath)
        up["kind"] = fitem["kind"]
        uploaded_receipts.append(up)

    # Step 4: Strong Post-Upload Verification on 139 (Size + 64KiB Range + Guardrail 4 Restricted Detection)
    job["state"] = "VERIFYING"
    job["updated_at"] = _now_iso()
    save_ledger(ledger)
    verify_receipts = []
    for up in uploaded_receipts:
        ol_vpath = f"{incoming_job_vpath}/{up['file_name']}"
        vr = verify_139_uploaded_file(
            c139,
            incoming_fid,
            up["file_name"],
            up["size"],
            ol_vpath,
            expected_first64k_sha256=up["local_first64k_sha256"],
        )
        verify_receipts.append(vr)
        if vr.get("restricted"):
            # Guardrail 4: Record local_sha256 as 139_hash_banned and halt same-hash retry!
            ledger["banned_hashes_139"][up["sha256"]] = {
                "status": "139_hash_banned",
                "title": title,
                "job_id": job_id,
                "detected_at": _now_iso(),
                "reason": vr.get("reason"),
            }
            try:
                c139.trash_items([incoming_fid])
            except Exception:
                pass
            job["state"] = "HASH_BANNED_RESTRICTED"
            job["last_error"] = "cloud_restricted_266983B_detected"
            job["updated_at"] = _now_iso()
            save_ledger(ledger)
            return {"ok": False, "job_id": job_id, "state": "HASH_BANNED_RESTRICTED", "verify": vr}
        if not vr.get("ok"):
            job["state"] = "VERIFY_FAILED"
            job["last_error"] = str(vr.get("reason"))
            job["updated_at"] = _now_iso()
            save_ledger(ledger)
            return {"ok": False, "job_id": job_id, "state": "VERIFY_FAILED", "verify": vr}

    # Step 5: Move verified files from _incoming/<job_id> to final standard 139 directory & re-verify size
    cat_zh = "电影" if media_type == "movie" else "电视剧"
    final_rel_dir = f"/家庭影院/{cat_zh}/{san['norm_folder_name']}"
    final_fid = c139.resolve_path("/139" + final_rel_dir, create_missing=True)
    moved_ids = [up["file_id"] for up in uploaded_receipts]
    c139.move_items(moved_ids, final_fid)

    # Re-read final 139 directory (with bounded retry for 139 move/list propagation)
    # to guarantee byte-size match before any deletion!
    final_ok, final_items, final_missing = _verify_final_dir(c139, final_fid, uploaded_receipts)
    if not final_ok:
        miss_name = (final_missing or {}).get("file_name") or "unknown"
        job["state"] = "FINAL_VERIFY_FAILED"
        job["last_error"] = f"final_dir_missing_or_size_mismatch:{miss_name}"
        job["updated_at"] = _now_iso()
        save_ledger(ledger)
        return {"ok": False, "job_id": job_id, "state": "FINAL_VERIFY_FAILED"}

    # Clean empty _incoming/<job_id> wrapper folder
    try:
        c139.trash_items([incoming_fid])
    except Exception:
        pass

    # Step 6: Atomic Dual Cleanup (ONLY AFTER 139 final size + content verification passed!)
    local_cleaned = False
    if local_job_dir.exists() and TRANSIT_ROOT.resolve() in local_job_dir.resolve().parents:
        shutil.rmtree(local_job_dir)
        local_cleaned = True

    cloud_cleaned = False
    if cloud_transit_dir:
        cloud_cleaned = safe_remove_cloud_transit(cloud_transit_dir)

    # Step 7: Seamless STRM Publish via ft_mount_gate + CASX lsdir + ft_strm_publish.
    # Normalize any legacy/unordered names already in this directory first; the relay
    # sanitizer writes canonical SxxEyy names for newly uploaded episodes. If a legacy
    # rename happened, normalizer performs its own generate + full publish with old
    # STRM cleanup; otherwise use the standard additive publish path.
    pub_res = {"ok": True, "skipped": True} if skip_publish else None
    norm_res = {}
    if not skip_publish:
        try:
            from ft_episode_normalize import normalize_cloud_directory
            norm_res = normalize_cloud_directory("/" + str(final_rel_dir).lstrip("/"), publish=False, log_fn=log)
        except Exception as exc:
            log(f"normalize existing names skipped: {type(exc).__name__}")
            norm_res = {"ok": False, "reason": type(exc).__name__, "renamed_count": 0}
        if norm_res.get("renamed_count"):
            try:
                from ft_episode_normalize import _generate_and_publish
                pub_res = _generate_and_publish("/" + str(final_rel_dir).strip("/"), norm_res.get("renamed") or [], log_fn=log)
            except Exception as exc:
                pub_res = {"ok": False, "reason": "normalize_publish_exception:" + type(exc).__name__}
        else:
            pub_res = publish_to_strm_safely(final_rel_dir)
    job["normalize_result"] = {k: norm_res.get(k) for k in ("ok", "renamed_count", "skipped", "reason")} if norm_res else None

    job["state"] = "PUBLISHED" if pub_res.get("ok") else "UPLOADED_PENDING_PUBLISH"
    job["final_139_dir"] = "/139" + final_rel_dir
    job["uploaded_files"] = [{"name": u["file_name"], "size": u["size"], "sha256": u["sha256"][:16], "rapid": u.get("rapid_upload")} for u in uploaded_receipts]
    job["local_cleaned"] = local_cleaned
    job["cloud_cleaned"] = cloud_cleaned
    job["publish"] = pub_res
    job["updated_at"] = _now_iso()
    save_ledger(ledger)

    return {
        "ok": True,
        "job_id": job_id,
        "state": job["state"],
        "final_139_dir": job["final_139_dir"],
        "sanitize_kept": len(san["kept_files"]),
        "sanitize_filtered": len(san["filtered_out"]),
        "uploaded": uploaded_receipts,
        "verified": verify_receipts,
        "local_cleaned": local_cleaned,
        "cloud_cleaned": cloud_cleaned,
        "publish": pub_res,
    }


def execute_relay_job(
    job: dict,
    ledger: dict,
    policy: dict,
    *,
    execute: bool = False,
    rate_mbps: float | None = None,
    yield_album: bool = True,
    skip_publish: bool = False,
    log_fn=None,
) -> dict:
    """Run a relay job; mutating execution holds the global _fill/writer.lock."""
    if not execute:
        return _execute_relay_job_unlocked(
            job, ledger, policy, execute=False, rate_mbps=rate_mbps,
            yield_album=yield_album, skip_publish=skip_publish, log_fn=log_fn,
        )
    lock_cm = mutation_lock(timeout=0)
    try:
        lock_cm.__enter__()
    except WriterLockBusy:
        return {
            "ok": False,
            "job_id": str(job.get("job_id") or ""),
            "state": "WRITER_LOCK_BUSY",
            "error": "writer_lock_busy",
            "writer_lock_busy": True,
        }
    try:
        return _execute_relay_job_unlocked(
            job, ledger, policy, execute=True, rate_mbps=rate_mbps,
            yield_album=yield_album, skip_publish=skip_publish, log_fn=log_fn,
        )
    finally:
        lock_cm.__exit__(None, None, None)


# -------------------- Comprehensive Offline Self-Tests (V1) --------------------

def run_self_test() -> dict:
    """Offline unit tests verifying ALL Phase 2 guardrails (zero network, zero prod mutation)."""
    from ft_transit_gc import scan_and_clean
    from lib.ft_139_uploader import Cloud139Client, load_139_credentials_ro

    pol = load_relay_policy()
    assert pol.get("pause_below_gib") == 100 and pol.get("resume_at_gib") == 150
    assert int(pol.get("daily_write_limit_gib") or 0) == 0 and pol.get("p115_daily_quota") == 5

    # 1. Watermark pause/resume hysteresis (<100 GiB pause / >=150 GiB resume) + unlimited daily write
    class FakeVFS:
        def __init__(self, gib):
            self.f_frsize = 4096
            self.f_bavail = (gib * (1024 ** 3)) // 4096

    led = load_ledger(Path("/nonexistent/test_ledger.json"))
    g_ok = check_disk_and_write_gates(20 * 1024**3, led, pol, statvfs_fn=lambda _: FakeVFS(300), today_str="2026-12-16")
    assert g_ok["admitted"] is True and g_ok["daily_remaining_gib"] is None
    g_low = check_disk_and_write_gates(20 * 1024**3, led, pol, statvfs_fn=lambda _: FakeVFS(110), today_str="2026-12-16")
    assert g_low["admitted"] is False and g_low["paused_low_disk"] is True
    led["paused_low_disk"] = True
    g_hyst = check_disk_and_write_gates(0, led, pol, statvfs_fn=lambda _: FakeVFS(130), today_str="2026-12-16")
    assert g_hyst["admitted"] is False and g_hyst["paused_low_disk"] is True
    g_res = check_disk_and_write_gates(10 * 1024**3, led, pol, statvfs_fn=lambda _: FakeVFS(180), today_str="2026-12-16")
    assert g_res["admitted"] is True and g_res["paused_low_disk"] is False
    # High daily cumulative write (>150 GiB) must NOT trigger daily_write_cap_exceeded when daily_write_limit_gib=0
    led["paused_low_disk"] = False
    led["daily_written_bytes"]["2026-12-16"] = 300 * (1024 ** 3)
    g_unlim = check_disk_and_write_gates(20 * 1024**3, led, pol, statvfs_fn=lambda _: FakeVFS(400), today_str="2026-12-16")
    assert g_unlim["admitted"] is True and g_unlim["reason"] == "ok" and g_unlim["daily_remaining_gib"] is None
    # Disk <100 GiB hard pause must STILL block even with unlimited daily write
    g_low_unlim = check_disk_and_write_gates(20 * 1024**3, led, pol, statvfs_fn=lambda _: FakeVFS(95), today_str="2026-12-16")
    assert g_low_unlim["admitted"] is False and g_low_unlim["paused_low_disk"] is True and "low_disk_pause" in g_low_unlim["reason"]

    # 2. 115 daily quota <=5 & 429 cooldown
    led["daily_115_count"]["2026-12-16"] = 5
    q_ok, q_msg = check_115_quota(led, pol, today_str="2026-12-16", now_ts=1000.0)
    assert q_ok is False and "115_daily_quota_reached" in q_msg

    # 3. Guardrail 2: Package sanitizer (removes junk/ad video, keeps main video + .srt/.ass/.sup, normalizes names)
    with tempfile.TemporaryDirectory() as td:
        raw = Path(td) / "raw"
        clean = Path(td) / "clean"
        raw.mkdir()
        (raw / "推广扫码进群.url").write_text("http://spam")
        (raw / "index.html").write_text("<html>spam</html>")
        (raw / "宣传海报.jpg").write_bytes(b"jpg")
        (raw / "sample_trailer.mp4").write_bytes(b"0" * 1024)
        (raw / "澳门新葡京广告.mkv").write_bytes(b"0" * 2048)
        (raw / "Movie.2026.2160p.WEB-DL.mkv").write_bytes(b"1" * (5 * 1024 * 1024))
        (raw / "Movie.2026.chs.srt").write_text("1\n00:00:01,000 --> 00:00:02,000\n你好\n")
        (raw / "Movie.2026.cht.ass").write_text("[Script Info]\n")
        (raw / "Movie.2026.sup").write_bytes(b"PG\x00\x01")
        sres = sanitize_and_normalize_package(raw, clean, title="镖人：风起大漠", year=2026, tmdb_id=1305781, media_type="movie", min_movie_feature_bytes=4 * 1024 * 1024)
        assert sres["ok"] is True
        assert sres["norm_folder_name"] == "镖人：风起大漠 (2026) {tmdb-1305781}"
        kept_names = sorted(x["target_name"] for x in sres["kept_files"])
        assert "镖人：风起大漠 (2026).mkv" in kept_names
        assert any(n.endswith(".srt") for n in kept_names)
        assert any(n.endswith(".ass") for n in kept_names)
        assert any(n.endswith(".sup") for n in kept_names)
        assert len(sres["kept_files"]) == 4 and len(sres["filtered_out"]) == 5

    # 4. Guardrail 1: GC strictly forbids OpenList data/temp & cleans >24h orphans
    try:
        scan_and_clean(root=Path(os.environ.get("FT_OPENLIST_DIR") or (PROJ / "runtime" / "openlist")) / "data" / "temp", apply=False)
        raise AssertionError("GC must reject OpenList data/temp")
    except PermissionError:
        pass
    with tempfile.TemporaryDirectory() as td:
        tr = Path(td)
        old_d = tr / "job_old"
        new_d = tr / "job_new"
        old_d.mkdir(); new_d.mkdir()
        (old_d / "a.bin").write_bytes(b"x" * 100)
        (new_d / "b.bin").write_bytes(b"y" * 100)
        old_t = time.time() - 30 * 3600
        os.utime(old_d / "a.bin", (old_t, old_t))
        os.utime(old_d, (old_t, old_t))
        gc_res = scan_and_clean(root=tr, max_age_hours=24, apply=True, allow_custom_root_for_test=True, ledger_path=Path("/nonexistent/l.json"))
        assert len(gc_res["deleted"]) == 1 and gc_res["deleted"][0]["name"] == "job_old"
        assert not old_d.exists() and new_d.exists()

    # 5. Guardrail 3: Offline 15m timeout actively cancels & cleans cloud /_ft_transit/<job_id>
    calls = []
    def fake_ol(method, path, payload=None):
        calls.append((method, path))
        if path == "/api/fs/add_offline_download":
            return {"code": 200, "data": {"tasks": [{"id": "tid_stuck_1"}]}}
        if path == "/api/task/offline_download/undone":
            return {"code": 200, "data": [{"id": "tid_stuck_1", "progress": 12.0}]}
        return {"code": 200, "data": {}}
    t_off = submit_and_wait_offline_with_timeout("guangya", "magnet:?xt=urn:btih:deadbeef", "job_timeout_1", timeout_sec=1, ol_req_fn=fake_ol, sleep_fn=lambda _: time.sleep(1.1))
    assert t_off["status"] == "OFFLINE_TIMEOUT_CANCELLED" and t_off["cancelled"] is True and t_off["cloud_cleaned"] is True
    assert any("offline_download/cancel?tid=tid_stuck_1" in p for _, p in calls)

    # 6. Guardrail 4: 139_hash_banned blocks re-uploading same SHA-256
    with tempfile.TemporaryDirectory() as td:
        fp = Path(td) / "banned.bin"
        fp.write_bytes(b"banned-content")
        h_val, _ = compute_file_sha256(fp)
        c_mock = Cloud139Client.__new__(Cloud139Client)
        c_mock.log = lambda _m: None
        try:
            c_mock.upload_file_resumable(fp, "/", "banned.bin", checkpoint_path=Path(td) / "c.json", banned_hashes={h_val})
            raise AssertionError("HashBannedError expected")
        except HashBannedError:
            pass

    # 7. Safe cloud transit delete refuses non-/_ft_transit/ paths
    for bad_p in ("/guangya/相册备份", "/115/云下载", "/guangya/g-box/foo", "/139/家庭影院/电影"):
        try:
            safe_remove_cloud_transit(bad_p, ol_req_fn=lambda *a: {"code": 200})
            raise AssertionError(f"must reject {bad_p}")
        except PermissionError:
            pass

    # 8. Short-lived RO SQLite token read succeeds on live OpenList DB without printing secrets
    auth, acct, _ct = load_139_credentials_ro()
    assert len(auth) > 20 and len(acct) >= 5

    # 9. Multi-episode TV sanitizer preserves all SxxEyy episodes + aligns subtitles + deduplicates bitrate
    with tempfile.TemporaryDirectory() as td:
        raw_tv = Path(td) / "raw_tv"
        cln_tv = Path(td) / "clean_tv"
        raw_tv.mkdir()
        (raw_tv / "DemoShow.第01集.2160p.mkv").write_bytes(b"a" * 3000)
        (raw_tv / "DemoShow.S01E02.2160p.mkv").write_bytes(b"b" * 4000)
        (raw_tv / "DemoShow.S01E02.1080p.mkv").write_bytes(b"c" * 2000)  # dup lower bitrate
        (raw_tv / "DemoShow.EP03.4K.mp4").write_bytes(b"d" * 3500)
        (raw_tv / "DemoShow.第01集.chs.srt").write_text("1\n00:00:01,000 --> 00:00:02,000\nE1\n", encoding="utf-8")
        (raw_tv / "DemoShow.S01E02.zh-TW.ass").write_text("[Script Info]\n", encoding="utf-8")
        (raw_tv / "DemoShow.EP03.srt").write_text("1\n00:00:01,000 --> 00:00:02,000\nE3\n", encoding="utf-8")
        (raw_tv / "promo_sample.mp4").write_bytes(b"x" * 500)
        (raw_tv / "进群.url").write_text("spam", encoding="utf-8")
        stv = sanitize_and_normalize_package(raw_tv, cln_tv, title="演示热剧", year=2026, tmdb_id=88888, media_type="tv", min_main_video_bytes=1000, min_tv_episode_bytes=1000)
        assert stv["ok"], f"tv_san_fail:{stv}"
        v_names = sorted(x["target_name"] for x in stv["kept_files"] if x["kind"] == "video")
        s_names = sorted(x["target_name"] for x in stv["kept_files"] if x["kind"] == "subtitle")
        assert v_names == ["演示热剧 (2026) - S01E01.mkv", "演示热剧 (2026) - S01E02.mkv", "演示热剧 (2026) - S01E03.mp4"], v_names
        assert s_names == ["演示热剧 (2026) - S01E01.zh-CN.srt", "演示热剧 (2026) - S01E02.zh-TW.ass", "演示热剧 (2026) - S01E03.srt"], s_names

    # 9b. Tiered size floors: reject all-tiny packs; drop individual tiny clips while keeping valid eps;
    #     and allow 100-140 MiB HEVC anime episodes under anime_mode (55 MiB floor).
    with tempfile.TemporaryDirectory() as td:
        raw_m = Path(td) / "raw_m"; clean_m = Path(td) / "clean_m"; raw_m.mkdir()
        (raw_m / "小残片.mp4").write_bytes(b"x" * 2048)
        rm = sanitize_and_normalize_package(raw_m, clean_m, title="戏台", year=2025, tmdb_id=1406607, media_type="movie")
        assert not rm["ok"] and rm["reason"].startswith("movie_too_small"), rm
        raw_t = Path(td) / "raw_t"; clean_t = Path(td) / "clean_t"; raw_t.mkdir()
        (raw_t / "Demo.S01E01.mp4").write_bytes(b"x" * 2048)
        rt = sanitize_and_normalize_package(raw_t, clean_t, title="演示剧", year=2026, tmdb_id=1, media_type="tv")
        assert not rt["ok"] and rt["reason"].startswith("tv_episode_too_small"), rt
        # Mixed TV pack: 1 valid episode (>= floor) + 1 tiny clip (< floor) -> drops tiny clip, keeps valid episode!
        raw_mix = Path(td) / "raw_mix"; clean_mix = Path(td) / "clean_mix"; raw_mix.mkdir()
        (raw_mix / "Demo.S01E01.mkv").write_bytes(b"x" * 8000)
        (raw_mix / "Demo.S01E02.mkv").write_bytes(b"x" * 500)
        rmix = sanitize_and_normalize_package(raw_mix, clean_mix, title="混包剧", year=2026, tmdb_id=2, media_type="tv",
                                              min_main_video_bytes=2000, min_tv_episode_bytes=4000)
        assert rmix["ok"] and len([x for x in rmix["kept_files"] if x["kind"] == "video"]) == 1, rmix
        assert any(x["reason"] == "episode_too_small" for x in rmix["filtered_out"]), rmix
        # Anime mode (55 MiB default floor vs 150 MiB drama floor): 100 MiB-scaled episode passes under anime_mode!
        raw_an = Path(td) / "raw_an"; clean_an = Path(td) / "clean_an"; raw_an.mkdir()
        (raw_an / "Anime.S01E10.mkv").write_bytes(b"x" * 6000)
        ran_tv = sanitize_and_normalize_package(raw_an, Path(td) / "clean_an_tv", title="演示国漫", year=2026, tmdb_id=3,
                                                media_type="tv", is_anime=False, min_tv_episode_bytes=10000, min_anime_episode_bytes=4000)
        assert not ran_tv["ok"], ran_tv
        ran_ok = sanitize_and_normalize_package(raw_an, clean_an, title="演示国漫", year=2026, tmdb_id=3,
                                                media_type="tv", is_anime=True, min_tv_episode_bytes=10000, min_anime_episode_bytes=4000)
        assert ran_ok["ok"] and len(ran_ok["kept_files"]) == 1, ran_ok
        # Scoped episodes filter in sanitizer (e.g. magnet season pack requesting only [20, 21])
        raw_sc = Path(td) / "raw_sc"; clean_sc = Path(td) / "clean_sc"; raw_sc.mkdir()
        for epn in (19, 20, 21, 22):
            (raw_sc / f"Show.S01E{epn:02d}.mkv").write_bytes(b"x" * 5000)
        rsc = sanitize_and_normalize_package(raw_sc, clean_sc, title="精准补集", year=2026, tmdb_id=4, media_type="tv",
                                             min_main_video_bytes=1000, min_tv_episode_bytes=1000, episodes=[20, 21])
        sc_names = sorted(x["target_name"] for x in rsc["kept_files"] if x["kind"] == "video")
        assert rsc["ok"] and sc_names == ["精准补集 (2026) - S01E20.mkv", "精准补集 (2026) - S01E21.mkv"], (rsc, sc_names)

    # 10. Priority queue ordering (high before normal) + CST night window gate
    mock_l = {"jobs": {
        "j1": {"job_id": "j1", "state": "APPROVED_QUEUED", "priority": "normal", "created_at": "2026-12-16T01:00:00"},
        "j2": {"job_id": "j2", "state": "APPROVED_QUEUED", "priority": "high", "created_at": "2026-12-16T02:00:00"},
    }}
    nxt = select_next_approved_job(mock_l)
    assert nxt and nxt["job_id"] == "j2", f"prio_fail:{nxt}"
    cst = datetime.timezone(datetime.timedelta(hours=8))
    pol_t = load_relay_policy()
    ok_in, _ = in_night_window_cst(datetime.datetime(2026, 12, 17, 0, 30, tzinfo=cst), pol_t)
    ok_out, _ = in_night_window_cst(datetime.datetime(2026, 12, 17, 14, 0, tzinfo=cst), pol_t)
    assert ok_in and not ok_out, f"night_win_fail:{ok_in},{ok_out}"

    # 11. Unthrottled upload rate selector (0 = unlimited) + thread-safe concurrent part upload & URL refresh
    assert float(pol_t.get("day_rate_limit_mbps") or 0) == 0.0 and float(pol_t.get("night_rate_limit_mbps") or 0) == 0.0
    assert select_rate_limit_bps(pol_t, now_dt=datetime.datetime(2026, 12, 17, 22, 20, tzinfo=cst)) == 0.0
    assert select_rate_limit_bps(pol_t, now_dt=datetime.datetime(2026, 12, 17, 2, 0, tzinfo=cst)) == 0.0
    assert select_rate_limit_bps(pol_t, override_mbps=5.0) == 5.0 * 1024 * 1024
    assert select_rate_limit_bps(pol_t, override_mbps=0.0) == 0.0
    with tempfile.TemporaryDirectory() as td:
        fp_c = Path(td) / "conc.bin"
        with open(fp_c, "wb") as _f:
            _f.truncate(16 * 1024 * 1024)
        ckpt_c = Path(td) / "conc.ckpt.json"
        seen_parts = []
        class FakeConc139(Cloud139Client):
            def __init__(self):
                self.log = lambda _m: None
                self._expired_once = False
                self._renew_calls = 0
            def post(self, pathname, payload, *, _auth_retried=False):
                if pathname == "/file/create":
                    return {"data": {
                        "fileId": "fid_conc", "uploadId": "uid_conc", "fileName": "conc.bin",
                        "partInfos": [{"partNumber": p["partNumber"], "uploadUrl": f"https://mock/v1/{p['partNumber']}"} for p in payload["partInfos"]],
                    }}
                if pathname == "/file/complete":
                    return {"data": {"ok": True}}
                return {"data": {}}
            def get_upload_urls(self, fid, uid, part_infos):
                self._renew_calls += 1
                return [{"partNumber": p["partNumber"], "uploadUrl": f"https://mock/v2/{p['partNumber']}"} for p in part_infos]
            def _put_part_stream(self, upload_url, local_path, offset, part_size, bucket=None, timeout=300):
                from lib.ft_139_uploader import UploadURLExpiredError
                if "/v1/2" in upload_url and not self._expired_once:
                    self._expired_once = True
                    raise UploadURLExpiredError("expired")
                time.sleep(0.02)
                seen_parts.append((offset, part_size, upload_url))
        fc = FakeConc139()
        _ps = 5 * 1024 * 1024
        up_c = fc.upload_file_resumable(
            fp_c, "pfid", "conc.bin", checkpoint_path=ckpt_c, part_size_bytes=_ps,
            rate_limit_bps=0.0, yield_to_album_backup=False, part_concurrency=2,
        )
        assert up_c["status"] == "UPLOADED" and up_c["parts_total"] == 4 and up_c["parts_uploaded_now"] == 4, up_c
        assert up_c["part_concurrency"] == 2 and up_c["url_refreshes"] == 1 and not ckpt_c.exists(), up_c
        assert sorted(o for o, _, _ in seen_parts) == [0, _ps, 2 * _ps, 3 * _ps], seen_parts

    return {"self_test": "PASS", "checks_passed": 12}


# -------------------- CLI Entrypoint --------------------

def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd")

    sub.add_parser("self-test")

    p_plan = sub.add_parser("plan")
    p_plan.add_argument("--title", required=True)
    p_plan.add_argument("--year", type=int, default=None)
    p_plan.add_argument("--tmdb-id", type=int, default=None)
    p_plan.add_argument("--media-type", choices=("movie", "tv"), default="movie")
    p_plan.add_argument("--dry-run", action="store_true")
    p_plan.add_argument("--json", action="store_true")

    p_enq = sub.add_parser("enqueue")
    p_enq.add_argument("--gap-id", default=None)
    p_enq.add_argument("--title", default=None)
    p_enq.add_argument("--year", type=int, default=None)
    p_enq.add_argument("--tmdb-id", type=int, default=None)
    p_enq.add_argument("--media-type", choices=("movie", "tv"), default="movie")
    p_enq.add_argument("--source-mode", choices=("guangya_share", "guangya_offline", "115_offline", "auto"), default="auto")
    p_enq.add_argument("--source-url", default="")
    p_enq.add_argument("--source-password", default="")
    p_enq.add_argument("--estimated-gib", type=float, default=15.0)
    p_enq.add_argument("--priority", choices=("normal", "high"), default="normal")
    p_enq.add_argument("--json", action="store_true")

    p_run = sub.add_parser("run-once")
    p_run.add_argument("--job-id", default=None)
    p_run.add_argument("--execute", action="store_true")
    p_run.add_argument("--dry-run", action="store_true")
    p_run.add_argument("--rate-mbps", type=float, default=None)
    p_run.add_argument("--no-album-yield", action="store_true")
    p_run.add_argument("--json", action="store_true")

    p_night = sub.add_parser("run-night-window")
    p_night.add_argument("--execute", action="store_true")
    p_night.add_argument("--dry-run", action="store_true")
    p_night.add_argument("--ignore-window", action="store_true")
    p_night.add_argument("--max-jobs", type=int, default=None)
    p_night.add_argument("--rate-mbps", type=float, default=None)
    p_night.add_argument("--no-notify", action="store_true")
    p_night.add_argument("--json", action="store_true")

    p_st = sub.add_parser("status")
    p_st.add_argument("--json", action="store_true")

    args = ap.parse_args(argv)
    if args.cmd == "self-test":
        res = run_self_test()
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    policy = load_relay_policy()
    ledger = load_ledger()

    if args.cmd == "status":
        gate = check_disk_and_write_gates(0, ledger, policy)
        q115_ok, q115_msg = check_115_quota(ledger, policy)
        out = {
            "schema": "ft.relay_status.v1",
            "disk_gate": gate,
            "p115_quota": {"ok": q115_ok, "detail": q115_msg},
            "banned_hashes_count": len(ledger.get("banned_hashes_139") or {}),
            "jobs_total": len(ledger.get("jobs") or {}),
            "jobs": [
                {
                    "job_id": jid,
                    "title": j.get("title"),
                    "state": j.get("state"),
                    "provider": j.get("provider"),
                    "updated_at": j.get("updated_at"),
                }
                for jid, j in (ledger.get("jobs") or {}).items()
            ][-20:],
        }
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "plan":
        qgate = policy.get("quality_gate") or {}
        ps = search_pansou_3drives(args.title, qgate.get("blocked_release_keywords"))
        gate = check_disk_and_write_gates(15 * 1024**3, ledger, policy)
        q115_ok, q115_msg = check_115_quota(ledger, policy)
        rec = (
            "tier1_139_direct" if ps["mobile"]
            else ("tier2_guangya_share" if ps["guangya"]
                  else ("tier2_guangya_offline" if ps["magnet"]
                        else ("tier3_115_fallback" if (ps["115"] or ps["ed2k"]) else "no_source")))
        )
        out = {
            "mode": "dry_run",
            "title": args.title,
            "year": args.year,
            "tmdb_id": args.tmdb_id,
            "media_type": args.media_type,
            "recommended_tier": rec,
            "counts_3drive": {k: len(v) for k, v in ps.items()},
            "samples": {k: v[:2] for k, v in ps.items() if v},
            "disk_gate": gate,
            "p115_quota": {"ok": q115_ok, "detail": q115_msg},
        }
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "enqueue":
        title, year, tmdb_id, mtype = args.title, args.year, args.tmdb_id, args.media_type
        if args.gap_id and QUEUE_PATH.is_file():
            qdoc = json.loads(QUEUE_PATH.read_text(encoding="utf-8"))
            hit = next((x for x in (qdoc.get("items") or []) if x.get("gap_id") == args.gap_id), None)
            if not hit:
                print(json.dumps({"ok": False, "error": f"gap_id_not_found:{args.gap_id}"}, ensure_ascii=False))
                return 2
            title = title or hit.get("title")
            year = year or hit.get("year")
            tmdb_id = tmdb_id or hit.get("tmdb_id")
            mtype = hit.get("media_type") or mtype
        if not title:
            ap.error("--title or valid --gap-id required")

        # Resolve TMDB ID when enqueueing ad-hoc title without explicit --tmdb-id
        if not tmdb_id:
            try:
                from lib.ft_tmdb import TMDBHelper
                info = TMDBHelper().lookup(title, mtype)
                if info and info.get("tmdb_id"):
                    tmdb_id = int(info["tmdb_id"])
                    year = year or info.get("year")
            except Exception:
                pass
        res_enq = enqueue_relay_job(
            ledger, policy,
            title=title, year=year, tmdb_id=tmdb_id, media_type=mtype,
            source_mode=args.source_mode, source_url=args.source_url, source_password=args.source_password,
            estimated_gib=args.estimated_gib, priority=args.priority, reason="cli_enqueue",
        )
        print(json.dumps(res_enq, ensure_ascii=False, indent=2))
        return 0 if res_enq.get("ok") else 2

    if args.cmd == "run-night-window":
        do_exec = bool(args.execute and not args.dry_run)
        win_ok, win_info = in_night_window_cst(policy=policy, for_admit=True)
        if not win_ok and not args.ignore_window:
            print(json.dumps({"ok": True, "status": "OUTSIDE_NIGHT_WINDOW", "window": win_info}, ensure_ascii=False, indent=2))
            return 0
        lock_cm = acquire_lock_file(LOCK_PATH, timeout=0)
        try:
            lock_cm.__enter__()
        except (SharedLockBusy, OSError):
            print(json.dumps({"ok": False, "error": "pipeline_lock_busy_concurrency_1"}, ensure_ascii=False))
            return 3
        try:
            aa = policy.get("auto_approve") or {}
            max_jobs = int(args.max_jobs or aa.get("night_max_jobs_per_run") or 12)
            completed_items = []
            failed_items = []
            paused_reason = None
            for _ in range(max_jobs):
                if not args.ignore_window:
                    w_ok, w_inf = in_night_window_cst(policy=policy, for_admit=True)
                    if not w_ok:
                        paused_reason = f"night_window_closed:{w_inf}"
                        break
                ledger = load_ledger()
                job = select_next_approved_job(ledger)
                if not job:
                    break
                if not do_exec:
                    completed_items.append({"job_id": job["job_id"], "title": job["title"], "priority": job.get("priority", "normal"), "mode": "dry_run"})
                    break
                res = execute_relay_job(
                    job, ledger, policy,
                    execute=True, rate_mbps=args.rate_mbps, yield_album=True,
                )
                if res.get("writer_lock_busy"):
                    paused_reason = "writer_lock_busy"
                    break
                if res.get("ok"):
                    sz_gb = round(sum(int(u.get("size") or 0) for u in (res.get("uploaded") or [])) / (1024 ** 3), 2)
                    completed_items.append({"job_id": job["job_id"], "title": job["title"], "size_gib": sz_gb, "state": res.get("state")})
                else:
                    st_f = str(res.get("state") or "FAILED")
                    if st_f in ("PAUSED_GATE", "PAUSED_115_QUOTA"):
                        paused_reason = f"{st_f}:{res.get('reason') or (res.get('gate') or {}).get('reason')}"
                        if st_f == "PAUSED_GATE":
                            break
                    else:
                        failed_items.append({"job_id": job["job_id"], "title": job["title"], "state": st_f, "reason": str(res.get("reason") or job.get("last_error") or "")[:80]})

            ledger = load_ledger()
            rem_q = sum(1 for j in (ledger.get("jobs") or {}).values() if j.get("state") in ("APPROVED_QUEUED", "PAUSED_GATE"))
            gate_after = check_disk_and_write_gates(0, ledger, policy)
            q115_ok, q115_msg = check_115_quota(ledger, policy)
            notified = False
            if do_exec and not args.no_notify and (completed_items or failed_items or paused_reason):
                try:
                    from lib.ft_personal_outbox import enqueue as outbox_enqueue
                    day = _today_cst()
                    lines = [f"【家庭影院夜间补源战报 {day}】完成 {len(completed_items)} 部 | 异常 {len(failed_items)} 部 | 队列余 {rem_q} 部"]
                    for it in completed_items[:12]:
                        lines.append(f"  ✅ {it['title']} ({it.get('size_gib', '?')} GiB)")
                    for it in failed_items[:6]:
                        lines.append(f"  ⚠️ {it['title']} → {it['state']} ({it['reason']})")
                    if paused_reason:
                        lines.append(f"  ⏸️ 暂停原因: {paused_reason}")
                    _dlim = int(policy.get("daily_write_limit_gib") or 0)
                    _dlim_txt = f"{_dlim} GiB" if _dlim > 0 else "不限"
                    lines.append(
                        f"磁盘余量 {gate_after['available_gib']} GiB | 今日已写 {gate_after['daily_written_gib']} GiB (日限 {_dlim_txt}) | 115配额 {q115_msg}"
                    )
                    outbox_enqueue(str(PROJ), "\n".join(lines), category="relay_night_summary", event_key=f"relay_night_summary:{day}")
                    notified = True
                except Exception:
                    notified = False
            out_n = {
                "ok": True,
                "mode": "execute" if do_exec else "dry_run",
                "window": win_info,
                "completed": completed_items,
                "failed": failed_items,
                "paused_reason": paused_reason,
                "remaining_queued": rem_q,
                "disk_gate": gate_after,
                "p115_quota": q115_msg,
                "notified_outbox": notified,
            }
            print(json.dumps(out_n, ensure_ascii=False, indent=2))
            return 0
        finally:
            try:
                lock_cm.__exit__(None, None, None)
            except OSError:
                pass

    if args.cmd == "run-once":
        do_exec = bool(args.execute and not args.dry_run)
        lock_cm = acquire_lock_file(LOCK_PATH, timeout=0)
        try:
            lock_cm.__enter__()
        except (SharedLockBusy, OSError):
            print(json.dumps({"ok": False, "error": "pipeline_lock_busy_concurrency_1"}, ensure_ascii=False))
            return 3
        try:
            ledger = load_ledger()
            if args.job_id:
                job = (ledger.get("jobs") or {}).get(args.job_id)
            else:
                job = select_next_approved_job(ledger)
            if not job:
                print(json.dumps({"ok": True, "status": "NO_APPROVED_JOB"}, ensure_ascii=False))
                return 0
            res = execute_relay_job(
                job,
                ledger,
                policy,
                execute=do_exec,
                rate_mbps=args.rate_mbps,
                yield_album=not args.no_album_yield,
            )
            print(json.dumps(res, ensure_ascii=False, indent=2))
            if res.get("writer_lock_busy"):
                return 75
            return 0 if res.get("ok") else 1
        finally:
            try:
                lock_cm.__exit__(None, None, None)
            except OSError:
                pass

    ap.print_help()
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
