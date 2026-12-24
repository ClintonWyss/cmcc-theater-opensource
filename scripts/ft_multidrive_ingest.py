#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ft_multidrive_ingest.py — 光鸭 (Tier 2) / 115 (Tier 3) 零中转云端入库引擎（PR-4）.

核心设计:
1. 全程云端完成选片过滤、垃圾剔除、规范重命名与归档至 /guangya/家庭影院/ 或 /115open/家庭影院/，
   视频正片 0 字节写入飞牛 NAS 硬盘（仅外挂字幕 <=5 MiB 轻量落盘供爆米花自动加载）。
2. 64 KiB 纯内存验片：经本地 Nginx -> ft-multidrive-gateway 真实 302 链路取链，透传 Filmly UA
   校验 HTTP 206 + 非 266,983B + 合法视频容器魔数（MKV/MP4/TS/AVI），通过后才写入台账并出 STRM。
3. 115 防风控护栏：单并发锁 + 日写入防雪崩上限（默认 10 部/天）+ 60-120s 随机退避 +
   遇 429/405/911/风控/验证码秒级熔断 6h；目录整理与播放全走官方 115 Open。
"""
from __future__ import annotations

import argparse
import datetime
import fcntl
import json
import os
import random
import re
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any

PROJ = Path(__file__).resolve().parents[1]
if str(PROJ / "scripts") not in sys.path:
    sys.path.insert(0, str(PROJ / "scripts"))

from lib import ft_env as _ft_env  # noqa: E402
from lib import ft_multidrive_catalog as mc  # noqa: E402
from lib.ft_139_uploader import OPENLIST_DB, RESTRICTED_CLIP_BYTES, openlist_request  # noqa: E402
from lib.ft_naming import (  # noqa: E402
    ep_of,
    has_explicit_episode_tag,
    has_invalid_episode_year_tag,
    is_valid_episode_number,
    season_of,
)

POLICY_PATH = PROJ / "ft_policy.json"
INGEST_STATE_PATH = PROJ / "_fill" / "multidrive_ingest_state.json"
INGEST_LOCK_PATH = Path("/tmp/ft_multidrive_ingest.lock")
STRM_PUB_DIR = PROJ / "strm"

VIDEO_EXTS = frozenset({".mkv", ".mp4", ".m4v", ".mov", ".avi", ".ts", ".m2ts", ".webm", ".iso"})
SUB_EXTS = frozenset({".srt", ".ass", ".ssa", ".vtt", ".sup"})
MAX_SUBTITLE_BYTES = 5 * 1024 * 1024

MIN_MOVIE_BYTES = 800 * 1024 * 1024
MIN_TV_EP_BYTES = 150 * 1024 * 1024
MIN_ANIME_EP_BYTES = 55 * 1024 * 1024
MAX_MOVIE_PREFERRED_BYTES = 45 * (1024 ** 3)

AD_VIDEO_RE = re.compile(
    r"(?:^|[^A-Za-z0-9])(?:sample|trailer|preview|teaser|promo|intro|outro)(?:[^A-Za-z0-9]|$)"
    r"|(?:广告|推广|扫码|公众号|防失联|宣传片|预告|片花|澳门|新葡京|菠菜|福利群)",
    re.I,
)
P115_RISK_RE = re.compile(r"429|405|911|风控|验证|captcha|too many|rate limit|频繁|10019|40101012", re.I)

_NO_PROXY = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_NO_REDIR = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())


def _today_cst() -> str:
    cst = datetime.timezone(datetime.timedelta(hours=8))
    return datetime.datetime.now(cst).strftime("%Y-%m-%d")


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S+08:00")


def load_multidrive_policy(policy_path: Path = POLICY_PATH) -> dict[str, Any]:
    if not policy_path.is_file():
        return {}
    doc = json.loads(policy_path.read_text(encoding="utf-8"))
    return (doc.get("multidrive_strm") or {}) if isinstance(doc, dict) else {}


def _load_ingest_state(state_path: Path = INGEST_STATE_PATH) -> dict[str, Any]:
    if not state_path.is_file():
        return {"schema": 1, "daily_p115_writes": {}, "p115_circuit_until": 0.0, "p115_last_write_ts": 0.0}
    try:
        d = json.loads(state_path.read_text(encoding="utf-8"))
        if isinstance(d, dict):
            d.setdefault("daily_p115_writes", {})
            d.setdefault("p115_circuit_until", 0.0)
            d.setdefault("p115_last_write_ts", 0.0)
            return d
    except (OSError, ValueError):
        pass
    return {"schema": 1, "daily_p115_writes": {}, "p115_circuit_until": 0.0, "p115_last_write_ts": 0.0}


def _save_ingest_state(state: dict[str, Any], state_path: Path = INGEST_STATE_PATH) -> None:
    state_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = state_path.with_name(f".{state_path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, state_path)


def check_p115_write_gate(
    state: dict[str, Any],
    md_policy: dict[str, Any],
    *,
    today_str: str | None = None,
    now_ts: float | None = None,
) -> tuple[bool, str]:
    """Enforce 115 circuit breaker and daily write burst fuse (default 10/day)."""
    now = time.time() if now_ts is None else float(now_ts)
    until = float(state.get("p115_circuit_until") or 0.0)
    if now < until:
        return False, f"p115_circuit_open:{int(until - now)}s"
    p115_cfg = ((md_policy.get("providers") or {}).get("p115") or {})
    limit = int(p115_cfg.get("daily_write_limit", 10))
    day = today_str or _today_cst()
    used = int((state.get("daily_p115_writes") or {}).get(day) or 0)
    if limit > 0 and used >= limit:
        return False, f"p115_daily_burst_fuse:{used}/{limit}"
    return True, f"ok:{used}/{limit if limit > 0 else 'unlimited'}"


def record_p115_write(state: dict[str, Any], *, today_str: str | None = None, now_ts: float | None = None) -> None:
    day = today_str or _today_cst()
    counts = state.setdefault("daily_p115_writes", {})
    counts[day] = int(counts.get(day) or 0) + 1
    state["p115_last_write_ts"] = time.time() if now_ts is None else float(now_ts)


def trip_p115_circuit(state: dict[str, Any], md_policy: dict[str, Any], reason: str, *, now_ts: float | None = None) -> None:
    p115_cfg = ((md_policy.get("providers") or {}).get("p115") or {})
    sec = max(600, int(p115_cfg.get("circuit_breaker_sec", 21600)))
    now = time.time() if now_ts is None else float(now_ts)
    state["p115_circuit_until"] = now + sec
    state["p115_circuit_reason"] = str(reason)[:120]


def is_valid_media_magic(buf: bytes, ext: str = "") -> bool:
    """Verify 64 KiB header bytes look like a genuine video container (not HTML/JSON error page)."""
    if not buf or len(buf) < 16:
        return False
    low_head = buf[:64].lstrip().lower()
    if low_head.startswith((b"<html", b"<!doctype", b"{", b"<?xml")):
        return False
    if buf.startswith(b"\x1a\x45\xdf\xa3"):  # EBML / MKV / WebM
        return True
    if len(buf) >= 12 and buf[4:8] in (b"ftyp", b"moov", b"mdat", b"wide", b"free"):  # MP4 / MOV / M4V
        return True
    if buf.startswith(b"RIFF") and buf[8:12] == b"AVI ":  # AVI
        return True
    if buf[0] == 0x47 and (len(buf) >= 189 and buf[188] == 0x47 or len(buf) >= 193 and buf[192] == 0x47):  # TS / M2TS
        return True
    if buf[4:5] == b"\x47" and len(buf) >= 197 and buf[196] == 0x47:  # M2TS 192B packet
        return True
    if ext.lower() == ".iso" and (b"CD001" in buf[:40960] or b"BEA01" in buf[:40960]):
        return True
    return False


def sanitize_filename_component(name: str) -> str:
    s = re.sub(r'[\\/:*?"<>|\x00-\x1f]', " ", str(name or "")).strip()
    s = re.sub(r"\s+", " ", s)
    return s.strip(".") or "Untitled"


def build_canonical_rel_dir(
    *,
    title: str,
    year: int | None,
    tmdb_id: int | None,
    media_type: str,
    target_rel_dir: str = "",
) -> str:
    """Return canonical cinema-relative directory, e.g. '电影/片名 (2026) {tmdb-123}'."""
    if target_rel_dir:
        d = str(target_rel_dir).strip().replace("\\", "/").strip("/")
        if d.startswith("家庭影院/"):
            d = d[len("家庭影院/"):].strip("/")
        parts = d.split("/")
        if len(parts) >= 2 and parts[0] in ("电影", "电视剧", "动漫") and not any(p in ("", ".", "..") or p.startswith(".") for p in parts):
            return "/".join(parts)
    mt = str(media_type or "movie").strip().lower()
    cat = "电影" if mt == "movie" else ("动漫" if mt == "anime" else "电视剧")
    safe_title = sanitize_filename_component(title)
    parts_lbl = [safe_title]
    if year:
        parts_lbl.append(f"({int(year)})")
    if tmdb_id:
        parts_lbl.append(f"{{tmdb-{int(tmdb_id)}}}")
    return f"{cat}/" + " ".join(parts_lbl)


def select_and_plan_cloud_files(
    cloud_files: list[dict[str, Any]],
    *,
    title: str,
    year: int | None,
    tmdb_id: int | None,
    media_type: str,
    episodes: list[int] | None = None,
    target_rel_dir: str = "",
    rel_strm_map: dict[int | None, str] | None = None,
    min_movie_bytes: int = MIN_MOVIE_BYTES,
    min_tv_ep_bytes: int = MIN_TV_EP_BYTES,
    min_anime_ep_bytes: int = MIN_ANIME_EP_BYTES,
) -> dict[str, Any]:
    """Pure cloud-side filter + canonical naming planner (0 bytes downloaded).

    Each item in cloud_files must have: {"name", "size", "vpath" (or "id")}.
    """
    mt = str(media_type or "movie").strip().lower()
    is_anime = (mt == "anime")
    rel_dir = build_canonical_rel_dir(
        title=title, year=year, tmdb_id=tmdb_id, media_type=mt, target_rel_dir=target_rel_dir
    )
    safe_title = sanitize_filename_component(title)
    yr_suffix = f" ({int(year)})" if year else ""

    vids = []
    subs = []
    rejected = []
    for f in cloud_files:
        nm = str(f.get("name") or "").strip()
        sz = int(f.get("size") or 0)
        ext = Path(nm).suffix.lower()
        if not nm or nm.startswith("."):
            continue
        if ext in VIDEO_EXTS:
            if AD_VIDEO_RE.search(nm):
                rejected.append({"name": nm, "reason": "ad_or_sample"})
                continue
            vids.append(dict(f, name=nm, size=sz, ext=ext))
        elif ext in SUB_EXTS and 0 < sz <= MAX_SUBTITLE_BYTES:
            subs.append(dict(f, name=nm, size=sz, ext=ext))
        else:
            rejected.append({"name": nm, "reason": "junk_or_oversized_sub"})

    if not vids:
        return {"ok": False, "reason": "no_valid_video_in_cloud_package", "rejected": rejected}

    planned_videos: list[dict[str, Any]] = []
    planned_subs: list[dict[str, Any]] = []

    if mt == "movie":
        distinct_eps = {ep_of(v["name"]) for v in vids if ep_of(v["name"]) is not None}
        if len(vids) >= 6 and len(distinct_eps) >= 4:
            return {"ok": False, "reason": "tv_pack_rejected_for_movie", "rejected": rejected}
        non_iso = [v for v in vids if v["ext"] != ".iso" and v["size"] <= MAX_MOVIE_PREFERRED_BYTES]
        pool = non_iso or [v for v in vids if v["size"] <= 48 * (1024 ** 3)] or vids
        _m_seq = re.search(r"(\d+)\s*$", str(title or "").strip())
        _want_seq = _m_seq.group(1) if _m_seq else ""
        _want_yr = str(int(year)) if year else ""

        def _movie_rank(v: dict[str, Any]) -> tuple[int, int, int]:
            nm = str(v.get("name") or "")
            yr_hit = 1 if (_want_yr and _want_yr in nm) else 0
            if _want_yr and not yr_hit and re.search(r"(?:19|20)\d{2}", nm):
                yr_hit = -1
            seq_hit = 0
            if _want_seq and re.search(rf"(?:^|[^0-9]){re.escape(_want_seq)}(?:[^0-9]|$)", nm):
                seq_hit = 1
            return (yr_hit, seq_hit, int(v.get("size") or 0))

        pool.sort(key=_movie_rank, reverse=True)
        best = pool[0]
        if best["size"] < min_movie_bytes:
            return {"ok": False, "reason": f"movie_too_small:{best['size']}<{min_movie_bytes}", "rejected": rejected}
        target_name = f"{safe_title}{yr_suffix}{best['ext']}"
        mapped_rel = mc.normalize_rel_strm(rel_strm_map[None]) if (rel_strm_map and None in rel_strm_map) else f"{rel_dir}/{Path(target_name).stem}.strm"
        planned_videos.append({
            **best,
            "target_rel_dir": rel_dir,
            "target_name": target_name,
            "rel_strm": mapped_rel,
            "season": None,
            "episode": None,
        })
        for idx, s in enumerate(subs[:4]):
            tag = ".chs" if any(k in s["name"].lower() for k in ("chs", "sc", "简", "zh")) else (f".sub{idx+1}" if idx else "")
            planned_subs.append({**s, "target_rel_dir": rel_dir, "target_name": f"{safe_title}{yr_suffix}{tag}{s['ext']}"})
    else:
        want_eps = {int(x) for x in (episodes or []) if int(x) > 0}
        _donghua_hint = is_anime or bool(
            re.search(r"(?:国漫|动漫|动画|番剧)", f"{title} {rel_dir}")
        ) or any(e >= 50 for e in want_eps)
        if not _donghua_hint and len(vids) >= 5:
            _numbered_sz = sorted(
                v["size"] for v in vids
                if v["size"] >= min_anime_ep_bytes and ep_of(v["name"]) is not None
            )
            if len(_numbered_sz) >= 5 and _numbered_sz[len(_numbered_sz) // 2] < 350 * 1024 * 1024:
                _donghua_hint = True
        ep_floor = min_anime_ep_bytes if _donghua_hint else min_tv_ep_bytes
        explicit_dir_sn = season_of("", rel_dir)
        inferred_dir_sn = None
        if explicit_dir_sn is None:
            _ex_sns: set[int] = set()
            for _base_d in (PROJ / "strm_raw" / rel_dir, PROJ / "strm" / rel_dir):
                if _base_d.is_dir():
                    try:
                        for _fn in os.listdir(_base_d):
                            if _fn.endswith(".strm"):
                                _fsn = season_of(_fn)
                                if _fsn is not None:
                                    _ex_sns.add(int(_fsn))
                    except OSError:
                        pass
            if len(_ex_sns) == 1:
                inferred_dir_sn = next(iter(_ex_sns))
        _leaf_dir_name = Path(rel_dir).name
        _sequel_match = (
            inferred_dir_sn is not None
            and inferred_dir_sn > 1
            and bool(re.search(rf"(?:^|\D){inferred_dir_sn}(?:\s*$|\s*\(|\s*\{{)", _leaf_dir_name))
        )
        by_key: dict[tuple[int, int], dict[str, Any]] = {}
        for v in vids:
            nm = v["name"]
            if v["size"] < ep_floor:
                rejected.append({"name": nm, "reason": f"episode_too_small:{v['size']}"})
                continue
            if has_invalid_episode_year_tag(nm):
                rejected.append({"name": nm, "reason": "year_as_episode_blocked"})
                continue
            if len(vids) == 1 and mt == "tv" and not has_explicit_episode_tag(nm):
                rejected.append({"name": nm, "reason": "single_untagged_tv_blocked"})
                continue
            e = ep_of(nm)
            if e is None or not is_valid_episode_number(e, is_anime=is_anime):
                rejected.append({"name": nm, "reason": "no_valid_episode_num"})
                continue
            if want_eps and int(e) not in want_eps:
                continue
            dir_sn = explicit_dir_sn
            file_sn = season_of(nm)
            if dir_sn is not None and file_sn is not None and int(file_sn) != int(dir_sn):
                rejected.append({"name": nm, "reason": f"wrong_season_blocked:file=S{int(file_sn):02d}!=dir=S{int(dir_sn):02d}"})
                continue
            if dir_sn is None and inferred_dir_sn is not None:
                if file_sn is None:
                    sn = int(inferred_dir_sn)
                elif int(file_sn) == int(inferred_dir_sn):
                    sn = int(inferred_dir_sn)
                elif int(file_sn) == 1 and _sequel_match:
                    sn = int(inferred_dir_sn)
                else:
                    rejected.append({"name": nm, "reason": f"wrong_season_blocked:file=S{int(file_sn):02d}!=inferred_dir=S{int(inferred_dir_sn):02d}"})
                    continue
            else:
                sn = max(1, int(file_sn or dir_sn or 1))
            key = (sn, int(e))
            prev = by_key.get(key)
            if prev is None or v["size"] > prev["size"]:
                by_key[key] = v
        if not by_key:
            return {"ok": False, "reason": "no_matching_clean_episodes", "rejected": rejected}
        for (sn, ep), v in sorted(by_key.items()):
            target_name = f"{safe_title}{yr_suffix} - S{sn:02d}E{ep:02d}{v['ext']}"
            mapped_rel = mc.normalize_rel_strm(rel_strm_map[int(ep)]) if (rel_strm_map and int(ep) in rel_strm_map) else f"{rel_dir}/{Path(target_name).stem}.strm"
            planned_videos.append({
                **v,
                "target_rel_dir": rel_dir,
                "target_name": target_name,
                "rel_strm": mapped_rel,
                "season": sn,
                "episode": ep,
            })
        matched_ep_sn = {x["episode"]: x["season"] for x in planned_videos}
        for s in subs:
            se = ep_of(s["name"])
            if se in matched_ep_sn:
                sn = max(1, int(matched_ep_sn[se]))
                planned_subs.append({
                    **s,
                    "target_rel_dir": rel_dir,
                    "target_name": f"{safe_title}{yr_suffix} - S{sn:02d}E{int(se):02d}{s['ext']}",
                })

    return {
        "ok": True,
        "target_rel_dir": rel_dir,
        "videos": planned_videos,
        "subtitles": planned_subs,
        "rejected": rejected,
    }


def safe_remove_staging(staging_vpath: str, *, ol_req_fn=None) -> bool:
    """Strictly delete ONLY /<mount>/_ft_staging/<job_id>; never touch cinema or personal dirs."""
    p = str(staging_vpath or "").rstrip("/")
    if not re.fullmatch(r"/(?:guangya|115|115open)/_ft_staging/[A-Za-z0-9_.-]+", p):
        raise PermissionError(f"refuse_non_staging_cloud_delete:{p}")
    req = ol_req_fn or openlist_request
    r = req("POST", "/api/fs/remove", {"dir": os.path.dirname(p), "names": [os.path.basename(p)]}, timeout=20)
    return r.get("code") == 200


def verify_via_gateway(
    provider: str,
    rel_media_path: str,
    *,
    gateway_base: str = _ft_env.casx_origin(),
    host_header: str = _ft_env.mv_domain(),
    user_agent: str = "Filmly/2.10.4 (iPhone; iOS 18.0)",
    timeout: float = 15.0,
) -> dict[str, Any]:
    """64 KiB pure-memory verification through real Nginx -> ft-multidrive-gateway 302 -> CDN 206."""
    pfx = "/dl/gy/" if provider == "guangya" else ("/dl/115/" if provider == "p115" else "")
    if not pfx:
        return {"ok": False, "reason": f"unsupported_provider:{provider}"}
    url = gateway_base.rstrip("/") + pfx + urllib.parse.quote(rel_media_path.lstrip("/"), safe="/")
    req = urllib.request.Request(
        url,
        headers={"Host": host_header, "User-Agent": user_agent, "X-FT-Probe": "1"},
        method="GET",
    )
    try:
        with _NO_REDIR.open(req, timeout=timeout) as r:
            return {"ok": False, "reason": f"expected_302_got_{r.status}"}
    except urllib.error.HTTPError as e:
        if e.code != 302:
            return {"ok": False, "reason": f"gateway_http_{e.code}"}
        cdn_url = str(e.headers.get("Location") or "").strip()
    except Exception as exc:
        return {"ok": False, "reason": f"gateway_err:{type(exc).__name__}"}

    if not cdn_url.startswith("https://"):
        return {"ok": False, "reason": "cdn_url_not_https"}

    req_cdn = urllib.request.Request(cdn_url, headers={"User-Agent": user_agent, "Range": "bytes=0-65535"})
    try:
        with _NO_PROXY.open(req_cdn, timeout=timeout) as r_cdn:
            buf = r_cdn.read(65536)
            cr = str(r_cdn.headers.get("Content-Range") or "")
            total_sz = 0
            m_tot = re.search(r"/(\d+)$", cr)
            if m_tot:
                total_sz = int(m_tot.group(1))
            if r_cdn.status not in (200, 206):
                return {"ok": False, "reason": f"cdn_http_{r_cdn.status}"}
            if len(buf) < 4096:
                return {"ok": False, "reason": f"cdn_short_read:{len(buf)}"}
            if total_sz == RESTRICTED_CLIP_BYTES:
                return {"ok": False, "reason": "restricted_clip_266983"}
            if not is_valid_media_magic(buf, Path(rel_media_path).suffix):
                return {"ok": False, "reason": "invalid_media_container_magic"}
            return {"ok": True, "http_status": r_cdn.status, "bytes_probed": len(buf), "total_size": total_sz}
    except urllib.error.HTTPError as e:
        return {"ok": False, "reason": f"cdn_http_{e.code}"}
    except Exception as exc:
        return {"ok": False, "reason": f"cdn_err:{type(exc).__name__}"}


def _ensure_cloud_dir_chain(vdir: str, *, ol_req_fn=None) -> None:
    req = ol_req_fn or openlist_request
    parts = [p for p in vdir.strip("/").split("/") if p]
    if len(parts) < 2:
        raise ValueError(f"refuse_shallow_mkdir:{vdir}")
    cur = "/" + parts[0]
    for seg in parts[1:]:
        cur = cur + "/" + seg
        req("POST", "/api/fs/mkdir", {"path": cur}, timeout=20)


def _walk_openlist_files(vdir: str, *, ol_req_fn=None, max_depth: int = 3) -> list[dict[str, Any]]:
    req = ol_req_fn or openlist_request
    out: list[dict[str, Any]] = []
    def _rec(cur: str, depth: int) -> None:
        r = req("POST", "/api/fs/list", {"path": cur, "page": 1, "per_page": 200, "refresh": True}, timeout=25)
        if r.get("code") != 200:
            return
        for it in ((r.get("data") or {}).get("content") or []):
            nm = str(it.get("name") or "").strip()
            if not nm:
                continue
            vp = cur.rstrip("/") + "/" + nm
            if it.get("is_dir"):
                if depth < max_depth:
                    _rec(vp, depth + 1)
            else:
                out.append({"name": nm, "size": int(it.get("size") or 0), "vpath": vp, "dir": cur})
    _rec(vdir.rstrip("/"), 0)
    return out


def _organize_staged_files_in_cloud(
    provider: str,
    mount_root: str,
    staging_dir: str,
    plan: dict[str, Any],
    *,
    ol_req_fn=None,
) -> list[dict[str, Any]]:
    """Cloud-only rename + move from /<mount>/_ft_staging/<job_id> into /<mount>/家庭影院/<target_rel_dir>."""
    req = ol_req_fn or openlist_request
    target_vdir = f"{mount_root.rstrip('/')}/家庭影院/{plan['target_rel_dir']}"
    _ensure_cloud_dir_chain(target_vdir, ol_req_fn=req)
    lr = req("POST", "/api/fs/list", {"path": target_vdir, "page": 1, "per_page": 500, "refresh": True}, timeout=25)
    existing_sizes = {
        str(x.get("name") or ""): int(x.get("size") or 0)
        for x in ((lr.get("data") or {}).get("content") or [])
        if str(x.get("name") or "")
    }

    organized = []
    for item in plan["videos"]:
        src_vpath = str(item["vpath"])
        src_dir = os.path.dirname(src_vpath)
        src_name = os.path.basename(src_vpath)
        dst_name = str(item["target_name"])
        dst_vpath = f"{target_vdir}/{dst_name}"

        if dst_name in existing_sizes:
            actual_sz = existing_sizes[dst_name]
            rec = {**item, "final_vpath": dst_vpath, "existed": True}
            if actual_sz > 0:
                rec["size"] = actual_sz
            organized.append(rec)
            continue

        cur_name = src_name
        if src_name != dst_name:
            rr = req("POST", "/api/fs/rename", {"path": src_vpath, "name": dst_name}, timeout=25)
            if rr.get("code") == 200:
                cur_name = dst_name
            else:
                raise RuntimeError(f"cloud_rename_failed:{provider}:{rr.get('code')}:{rr.get('message')}")
        mr = req("POST", "/api/fs/move", {"src_dir": src_dir, "dst_dir": target_vdir, "names": [cur_name]}, timeout=30)
        if mr.get("code") != 200:
            raise RuntimeError(f"cloud_move_failed:{provider}:{mr.get('code')}:{mr.get('message')}")
        existing_sizes[dst_name] = int(item.get("size") or 0)
        organized.append({**item, "final_vpath": dst_vpath, "existed": False})
    return organized


def _mirror_small_subtitles(sub_plans: list[dict[str, Any]], *, strm_pub_dir: Path = STRM_PUB_DIR, ol_req_fn=None) -> list[str]:
    """Download ONLY tiny external subtitle files (<=5 MiB) into ./strm/ so Filmly auto-loads subtitles."""
    req = ol_req_fn or openlist_request
    saved: list[str] = []
    for s in sub_plans:
        vp = str(s.get("vpath") or "")
        if not vp or int(s.get("size") or 0) > MAX_SUBTITLE_BYTES:
            continue
        try:
            g = req("POST", "/api/fs/get", {"path": vp, "password": ""}, timeout=20)
            raw_url = str((g.get("data") or {}).get("raw_url") or "")
            if g.get("code") != 200 or not raw_url.startswith("https://"):
                continue
            r_sub = urllib.request.Request(raw_url, headers={"User-Agent": "Filmly/2.10.4"})
            with _NO_PROXY.open(r_sub, timeout=20) as resp:
                data = resp.read(MAX_SUBTITLE_BYTES + 1)
            if not data or len(data) > MAX_SUBTITLE_BYTES:
                continue
            rel_sub = f"{s['target_rel_dir']}/{s['target_name']}"
            dst = strm_pub_dir / rel_sub
            dst.parent.mkdir(parents=True, exist_ok=True)
            tmp = dst.with_name(f".{dst.name}.{os.getpid()}.tmp")
            tmp.write_bytes(data)
            os.chmod(tmp, 0o644)
            os.replace(tmp, dst)
            saved.append(rel_sub)
        except Exception:
            continue
    return saved


def _load_p115_cookie_ro(db_path: Path = OPENLIST_DB) -> str:
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5.0)
    try:
        con.execute("PRAGMA query_only=ON")
        row = con.execute("SELECT addition FROM x_storages WHERE mount_path='/115' AND disabled=0").fetchone()
    finally:
        con.close()
    if not row:
        raise RuntimeError("p115_cookie_storage_unavailable")
    return str(json.loads(row[0] or "{}").get("cookie") or "").strip()


def _load_p115_open_token_ro(db_path: Path = OPENLIST_DB) -> str:
    """Read official 115 Open OAuth access_token from OpenList DB (read-only, never logged)."""
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5.0)
    try:
        con.execute("PRAGMA query_only=ON")
        row = con.execute("SELECT addition FROM x_storages WHERE mount_path='/115open' AND disabled=0").fetchone()
    finally:
        con.close()
    if not row:
        raise RuntimeError("p115_open_storage_unavailable")
    tok = str(json.loads(row[0] or "{}").get("access_token") or "").strip()
    if not tok:
        raise RuntimeError("p115_open_token_missing")
    return tok


def _p115_open_api(
    method: str,
    endpoint: str,
    *,
    params: dict[str, Any] | None = None,
    form: dict[str, Any] | None = None,
    token: str = "",
    timeout: float = 20.0,
) -> dict[str, Any]:
    tok = token or _load_p115_open_token_ro()
    url = "https://proapi.115.com" + endpoint
    if params:
        url += ("&" if "?" in url else "?") + urllib.parse.urlencode(params)
    data = urllib.parse.urlencode(form).encode("utf-8") if form is not None else None
    headers = {"Authorization": f"Bearer {tok}", "User-Agent": "OpenList/3.0"}
    if data is not None:
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    req = urllib.request.Request(url, data=data, headers=headers, method=method.upper())
    with _NO_PROXY.open(req, timeout=timeout) as resp:
        return json.loads(resp.read(4 * 1024 * 1024).decode("utf-8", "replace"))


def _resolve_p115_open_cid(
    rel_segments: list[str],
    *,
    api_fn=None,
    token: str = "",
) -> str:
    """Resolve numeric 115 directory fid via official 115 Open API (OpenList fs/get omits id for 115 Open)."""
    call = api_fn or _p115_open_api
    cur_cid = "0"
    for seg in rel_segments:
        target = str(seg or "").strip()
        if not target:
            continue
        found = ""
        for offset in (0, 200, 400):
            doc = call(
                "GET",
                "/open/ufile/files",
                params={"cid": cur_cid, "limit": 200, "offset": offset, "show_dir": 1},
                token=token,
                timeout=20.0,
            )
            if not doc.get("state"):
                raise RuntimeError(f"p115_open_list_err:{doc.get('code')}:{doc.get('message')}")
            items = doc.get("data") or []
            for it in items:
                if str(it.get("fc") or "") == "0" and str(it.get("fn") or "") == target:
                    found = str(it.get("fid") or "").strip()
                    break
            if found or len(items) < 200:
                break
        if not found:
            raise RuntimeError(f"p115_open_cid_not_found:{target}")
        cur_cid = found
    return cur_cid


def _parse_p115_share_url(url: str, password: str = "") -> tuple[str, str]:
    parsed = urllib.parse.urlparse(str(url or "").strip())
    m = re.search(r"/s/([A-Za-z0-9]+)", parsed.path)
    if not m:
        raise RuntimeError("invalid_p115_share_url")
    q = urllib.parse.parse_qs(parsed.query)
    code = password or (q.get("password") or q.get("receive_code") or [""])[0]
    return m.group(1), str(code or "").strip()


def stage_p115_share(
    share_url: str,
    password: str,
    job_id: str,
    *,
    p115_open_mount: str = "/115open",
    media_type: str = "movie",
    episodes: list[int] | None = None,
    title: str = "precheck",
    year: int | None = None,
    target_rel_dir: str = "",
    ol_req_fn=None,
) -> tuple[str, list[dict[str, Any]]]:
    """Selectively receive clean videos+subs from a 115 share link into /115open/_ft_staging/<job_id>."""
    req = ol_req_fn or openlist_request
    share_code, recv_code = _parse_p115_share_url(share_url, password)
    cookie = _load_p115_cookie_ro()
    if not cookie:
        raise RuntimeError("p115_cookie_missing")

    headers = {
        "Cookie": cookie,
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/126.0.0.0 Safari/537.36",
        "Referer": f"https://115cdn.com/s/{share_code}",
    }

    all_files: list[dict[str, Any]] = []
    def _walk_snap(cid: str, depth: int) -> None:
        qs = urllib.parse.urlencode({
            "share_code": share_code, "receive_code": recv_code,
            "offset": 0, "limit": 200, "cid": cid,
        })
        r = urllib.request.Request("https://115cdn.com/webapi/share/snap?" + qs, headers=headers)
        with _NO_PROXY.open(r, timeout=20) as resp:
            doc = json.loads(resp.read(8 * 1024 * 1024).decode("utf-8", "replace"))
        if not doc.get("state"):
            errno = str(doc.get("errno") or doc.get("errNo") or "")
            err = str(doc.get("error") or errno or "snap_failed")
            if errno == "990001" or "登录超时" in err or "重新登录" in err:
                raise RuntimeError("p115_cookie_expired_990001")
            raise RuntimeError(f"p115_share_snap_err:{err}")
        for it in ((doc.get("data") or {}).get("list") or []):
            nm = str(it.get("n") or "").strip()
            if it.get("fid"):
                all_files.append({"id": str(it["fid"]), "name": nm, "size": int(it.get("s") or 0)})
            elif it.get("cid") and depth < 3:
                _walk_snap(str(it["cid"]), depth + 1)

    _walk_snap("0", 0)
    plan_pre = select_and_plan_cloud_files(
        all_files,
        title=title or "precheck",
        year=year,
        tmdb_id=None,
        media_type=media_type,
        episodes=episodes,
        target_rel_dir=target_rel_dir,
    )
    if not plan_pre.get("ok"):
        raise RuntimeError(f"p115_share_rejected:{plan_pre.get('reason')}")
    chosen_ids = [str(x["id"]) for x in plan_pre["videos"] + plan_pre["subtitles"]]

    staging_v = f"{p115_open_mount.rstrip('/')}/_ft_staging/{job_id}"
    _ensure_cloud_dir_chain(staging_v, ol_req_fn=req)
    g_dir = req("POST", "/api/fs/get", {"path": staging_v, "password": ""}, timeout=20)
    target_cid = str((g_dir.get("data") or {}).get("id") or "").strip()
    if not target_cid:
        target_cid = _resolve_p115_open_cid(["_ft_staging", job_id])

    body = urllib.parse.urlencode({
        "share_code": share_code,
        "receive_code": recv_code,
        "file_id": ",".join(chosen_ids),
        "cid": target_cid,
    }).encode("utf-8")
    r_rec = urllib.request.Request("https://webapi.115.com/share/receive", data=body, headers=headers, method="POST")
    with _NO_PROXY.open(r_rec, timeout=30) as resp:
        rec_doc = json.loads(resp.read(4 * 1024 * 1024).decode("utf-8", "replace"))
    if not rec_doc.get("state"):
        errno = str(rec_doc.get("errno") or rec_doc.get("errNo") or "")
        err = str(rec_doc.get("error") or errno or "receive_failed")
        if errno == "990001" or "登录超时" in err or "重新登录" in err:
            raise RuntimeError("p115_cookie_expired_990001")
        raise RuntimeError(f"p115_share_receive_err:{err}")

    for _ in range(10):
        got = _walk_openlist_files(staging_v, ol_req_fn=req)
        if len(got) >= len(plan_pre["videos"]):
            return staging_v, got
        time.sleep(2)
    raise RuntimeError("p115_staging_files_not_visible")


def stage_guangya_share(
    share_url: str,
    password: str,
    job_id: str,
    *,
    guangya_mount: str = "/guangya",
    media_type: str = "movie",
    episodes: list[int] | None = None,
    title: str = "precheck",
    year: int | None = None,
    target_rel_dir: str = "",
    alt_passwords: list[str] | None = None,
    ol_req_fn=None,
    deadline_mono: float | None = None,
) -> tuple[str, list[dict[str, Any]]]:
    """Selectively restore clean videos+subs from a GuangYa share into /guangya/_ft_staging/<job_id>."""
    import ft_relay_pipeline as rp

    req = ol_req_fn or openlist_request
    parsed = urllib.parse.urlparse(str(share_url or "").strip())
    sid = parsed.path.split("/s/")[-1].strip("/")
    q = urllib.parse.parse_qs(parsed.query)
    url_code = str((q.get("code") or [""])[0] or "").strip()
    cand_codes: list[str] = []
    for _c in [url_code, str(password or "").strip(), *(str(x or "").strip() for x in (alt_passwords or [])), ""]:
        if _c not in cand_codes:
            cand_codes.append(_c)
    tok_d: dict[str, Any] = {}
    last_tok_err: Exception | None = None
    for _c in cand_codes:
        try:
            tok_d = rp._gy_post("/userres/v1/get_share_access_token", {"shareId": sid, "code": _c})
            if tok_d.get("accessToken"):
                break
        except Exception as _exc:
            last_tok_err = _exc
            if "gy_api_err:209" in str(_exc):
                continue
            raise
    stoken = str(tok_d.get("accessToken") or "")
    if not stoken:
        if last_tok_err is not None:
            raise last_tok_err
        raise RuntimeError("guangya_share_token_missing")

    all_files: list[dict[str, Any]] = []
    def _walk(parent_id: str, depth: int) -> None:
        cursor = None
        for _ in range(20):
            if deadline_mono is not None and time.monotonic() >= deadline_mono:
                raise TimeoutError("guangya_share_budget_exceeded")
            body: dict[str, Any] = {"accessToken": stoken, "parentId": parent_id, "pageSize": 100, "orderBy": 3, "sortType": 1}
            if cursor:
                body["cursor"] = cursor
            d = rp._gy_post("/userres/v1/get_share_page_files_list", body)
            for f in (d.get("list") or []):
                if f.get("resType") == 2:
                    if depth < 3:
                        _walk(str(f["fileId"]), depth + 1)
                else:
                    all_files.append({"id": str(f["fileId"]), "name": str(f.get("fileName") or ""), "size": int(f.get("fileSize") or 0)})
            if not d.get("hasMore") or not d.get("cursor"):
                break
            cursor = d["cursor"]
    _walk("", 0)

    plan_pre = select_and_plan_cloud_files(
        all_files,
        title=title or "precheck",
        year=year,
        tmdb_id=None,
        media_type=media_type,
        episodes=episodes,
        target_rel_dir=target_rel_dir,
    )
    if not plan_pre.get("ok"):
        raise RuntimeError(f"guangya_share_rejected:{plan_pre.get('reason')}")
    chosen = plan_pre["videos"] + plan_pre["subtitles"]

    staging_root = f"{guangya_mount.rstrip('/')}/_ft_staging"
    staging_v = f"{staging_root}/{job_id}"
    _ensure_cloud_dir_chain(staging_v, ol_req_fn=req)

    # Resolve GuangYa native parentId for staging_v
    d_root = rp._gy_post("/userres/v1/file/get_file_list", {"parentId": "", "page": 0, "pageSize": 100, "orderBy": 3, "sortType": 1})
    st_hit = next((f for f in (d_root.get("list") or []) if f.get("resType") == 2 and f.get("fileName") == "_ft_staging"), None)
    if not st_hit:
        raise RuntimeError("guangya_staging_root_missing")
    d_sub = rp._gy_post("/userres/v1/file/get_file_list", {"parentId": st_hit["fileId"], "page": 0, "pageSize": 100, "orderBy": 3, "sortType": 1})
    job_hit = next((f for f in (d_sub.get("list") or []) if f.get("resType") == 2 and f.get("fileName") == job_id), None)
    if not job_hit:
        raise RuntimeError("guangya_staging_job_dir_missing")

    d_res = rp._gy_post("/userres/v1/restore_share", {
        "accessToken": stoken,
        "fileIds": [x["id"] for x in chosen],
        "parentId": str(job_hit["fileId"]),
    })
    tid = d_res.get("taskId")
    if not tid:
        raise RuntimeError("guangya_restore_taskid_missing")
    deadline = time.monotonic() + 300
    if deadline_mono is not None:
        deadline = min(deadline, deadline_mono)
    while time.monotonic() < deadline:
        t = rp._gy_post("/userres/v1/get_task_status", {"taskId": tid})
        st = t.get("status")
        detail = t.get("detail") or {}
        if st == 3 or (st == 2 and detail.get("code") not in (None, 0)):
            raise RuntimeError(f"guangya_restore_failed:status={st}")
        if st == 2:
            break
        time.sleep(2)
    else:
        raise TimeoutError("guangya_restore_timeout")

    for _ in range(10):
        got = _walk_openlist_files(staging_v, ol_req_fn=req)
        if len(got) >= len(plan_pre["videos"]):
            return staging_v, got
        time.sleep(2)
    raise RuntimeError("guangya_staging_files_not_visible")


def stage_p115_open_offline(
    url: str,
    job_id: str,
    *,
    p115_open_mount: str = "/115open",
    timeout_sec: int = 900,
    ol_req_fn=None,
    api_fn=None,
    sleep_fn=time.sleep,
) -> tuple[str, list[dict[str, Any]]]:
    """Submit magnet/ed2k offline task via official 115 Open API directly into /115open/_ft_staging/<job_id>."""
    req = ol_req_fn or openlist_request
    call = api_fn or _p115_open_api
    staging_v = f"{p115_open_mount.rstrip('/')}/_ft_staging/{job_id}"
    _ensure_cloud_dir_chain(staging_v, ol_req_fn=req)
    target_cid = _resolve_p115_open_cid(["_ft_staging", job_id], api_fn=call)

    add_doc = call("POST", "/open/offline/add_task_urls", form={"urls": url, "wp_path_id": target_cid}, timeout=30.0)
    if not add_doc.get("state"):
        safe_remove_staging(staging_v, ol_req_fn=req)
        raise RuntimeError(f"p115_open_offline_add_err:{add_doc.get('code')}:{add_doc.get('message')}")
    data_list = add_doc.get("data") or []
    first = data_list[0] if isinstance(data_list, list) and data_list else (data_list if isinstance(data_list, dict) else {})
    if isinstance(first, dict) and first.get("state") is False:
        safe_remove_staging(staging_v, ol_req_fn=req)
        raise RuntimeError(f"p115_open_offline_item_err:{first.get('code')}:{first.get('message')}")
    info_hash = str((first or {}).get("info_hash") or "").strip().lower()

    deadline = time.monotonic() + max(30, int(timeout_sec))
    while time.monotonic() < deadline:
        tl = call("GET", "/open/offline/get_task_list", params={"page": 1}, timeout=20.0)
        tasks = ((tl.get("data") or {}).get("tasks") or []) if isinstance(tl.get("data"), dict) else []
        matched = None
        for t in tasks:
            th = str(t.get("info_hash") or "").strip().lower()
            if (info_hash and th == info_hash) or (not info_hash and str(t.get("url") or "").strip() == url.strip()):
                matched = t
                break
        if matched is not None:
            st_i = int(matched.get("status") or 0)
            if st_i == 2:
                for _ in range(8):
                    got = _walk_openlist_files(staging_v, ol_req_fn=req)
                    if got:
                        return staging_v, got
                    sleep_fn(2)
                raise RuntimeError("p115_open_offline_done_files_not_visible")
            if st_i < 0:
                if info_hash:
                    try:
                        call("POST", "/open/offline/del_task", form={"info_hash": info_hash, "del_source_file": 1}, timeout=15.0)
                    except Exception:
                        pass
                safe_remove_staging(staging_v, ol_req_fn=req)
                raise RuntimeError(f"p115_open_offline_failed:status={st_i}")
        # Also check if files already appeared instantaneously (instant cloud hit)
        got_fast = _walk_openlist_files(staging_v, ol_req_fn=req)
        if got_fast:
            return staging_v, got_fast
        sleep_fn(min(15, max(2, deadline - time.monotonic())))

    if info_hash:
        try:
            call("POST", "/open/offline/del_task", form={"info_hash": info_hash, "del_source_file": 1}, timeout=15.0)
        except Exception:
            pass
    safe_remove_staging(staging_v, ol_req_fn=req)
    raise TimeoutError(f"p115_open_offline_timeout:{timeout_sec}s")


def stage_cloud_offline(
    provider: str,
    url: str,
    job_id: str,
    *,
    timeout_sec: int = 900,
    ol_req_fn=None,
) -> tuple[str, list[dict[str, Any]]]:
    """Submit magnet/ed2k offline download directly in cloud staging dir (0 NAS bytes)."""
    req = ol_req_fn or openlist_request
    if provider == "p115":
        return stage_p115_open_offline(url, job_id, timeout_sec=timeout_sec, ol_req_fn=req)
    if provider == "guangya":
        tool, mount = "GuangYaPan", "/guangya"
    else:
        raise ValueError(f"unsupported_offline_provider:{provider}")
    staging_v = f"{mount}/_ft_staging/{job_id}"
    _ensure_cloud_dir_chain(staging_v, ol_req_fn=req)
    add_res = req("POST", "/api/fs/add_offline_download", {
        "path": staging_v, "urls": [url], "tool": tool, "delete_policy": "delete_on_upload_succeed",
    }, timeout=30)
    if add_res.get("code") != 200:
        safe_remove_staging(staging_v, ol_req_fn=req)
        raise RuntimeError(f"offline_add_failed:{provider}:{add_res.get('code')}:{add_res.get('message')}")
    tasks = ((add_res.get("data") or {}).get("tasks") or [])
    tid = str(tasks[0].get("id") or "") if tasks else ""
    deadline = time.monotonic() + max(30, int(timeout_sec))
    while time.monotonic() < deadline:
        done = req("GET", "/api/task/offline_download/done", timeout=20)
        for t in (done.get("data") or []):
            if tid and str(t.get("id") or "") == tid:
                if int(t.get("state") or 0) == 2:
                    # Wait briefly for file list visibility (use /115open for p115 organize!)
                    read_v = f"/115open/_ft_staging/{job_id}" if provider == "p115" else staging_v
                    for _ in range(8):
                        got = _walk_openlist_files(read_v, ol_req_fn=req)
                        if got:
                            return read_v, got
                        time.sleep(2)
                    raise RuntimeError("offline_done_files_not_visible")
                safe_remove_staging(staging_v, ol_req_fn=req)
                raise RuntimeError(f"offline_failed:{provider}:state={t.get('state')}:{t.get('error')}")
        time.sleep(min(15, max(2, deadline - time.monotonic())))
    if tid:
        req("POST", f"/api/task/offline_download/cancel?tid={urllib.parse.quote(tid)}", timeout=15)
    safe_remove_staging(staging_v, ol_req_fn=req)
    raise TimeoutError(f"offline_timeout_cancelled:{provider}:{timeout_sec}s")


_RANGE_OR_ONGOING_NOTE_RE = re.compile(
    r"(?:更新至?|更至|连载至?|全\s*\d+|\d+\s*[集话]全|合集|更新中|连载中|[-~至到]\s*E?\d{1,4})",
    re.I,
)
_SINGLE_EP_NOTE_RE = re.compile(
    r"(?:S\d{1,2}[._ -]?E0*(\d{1,4})|(?<![A-Za-z])EP?0*(\d{1,4})|第\s*0*(\d{1,4})\s*[集话期])(?!\d)",
    re.I,
)
_ADV_CAP_NOTE_RE = re.compile(
    r"(?:更新至?|更至|连载至?)\s*第?\s*E?P?0*(\d{1,4})(?!\d)",
    re.I,
)


def _canonical_share_key(url: str) -> str:
    p = urllib.parse.urlparse(str(url or "").strip())
    return f"{p.scheme.lower()}://{p.netloc.lower()}{p.path.rstrip('/')}"


def _parse_iso_ts(val: str) -> float:
    s = str(val or "").strip()
    if not s:
        return 0.0
    try:
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        # Python 3.11+ handles fractional seconds cleanly; trim >6 fractional digits (e.g. Go nanoseconds)
        s = re.sub(r"(\.\d{6})\d+", r"\1", s)
        return datetime.datetime.fromisoformat(s).timestamp()
    except Exception:
        return 0.0


def _rank_and_filter_share_candidates(
    items: list[dict[str, Any]],
    *,
    episodes: list[int] | None = None,
    preferred_urls: list[str] | None = None,
    max_candidates: int = 8,
) -> list[tuple[str, str, list[str]]]:
    """Deduplicate shares by canonical URL, drop irrelevant single-ep posts, and prioritize continuing/fresh shares."""
    want_eps = {int(e) for e in (episodes or []) if int(e) > 0}
    min_want = min(want_eps) if want_eps else 0
    max_want = max(want_eps) if want_eps else 0

    pref_keys: dict[str, int] = {}
    merged: dict[str, dict[str, Any]] = {}
    for idx, pu in enumerate(preferred_urls or []):
        u = str(pu or "").strip()
        if not u:
            continue
        k = _canonical_share_key(u)
        if k not in pref_keys:
            pref_keys[k] = len(preferred_urls or []) - idx
        if k not in merged:
            merged[k] = {
                "url": u, "password": "", "alt_passwords": [], "note": "", "ts": 0.0,
                "pref_rank": pref_keys[k],
            }

    for it in (items or []):
        u = str((it or {}).get("url") or "").strip()
        if not u:
            continue
        k = _canonical_share_key(u)
        pwd = str((it or {}).get("password") or "").strip()
        note = str((it or {}).get("note") or "")
        ts = _parse_iso_ts(str((it or {}).get("datetime") or ""))
        if k not in merged:
            merged[k] = {
                "url": u, "password": pwd, "alt_passwords": [], "note": note, "ts": ts,
                "pref_rank": pref_keys.get(k, 0),
            }
        else:
            rec = merged[k]
            # Prefer URL carrying ?code= query parameter
            if "?code=" in u and "?code=" not in rec["url"]:
                rec["url"] = u
            if pwd and pwd != rec["password"] and pwd not in rec["alt_passwords"]:
                if not rec["password"]:
                    rec["password"] = pwd
                else:
                    rec["alt_passwords"].append(pwd)
            if ts > rec["ts"]:
                rec["ts"] = ts
            if note and len(note) > len(rec["note"]):
                rec["note"] = note

    scored: list[tuple[tuple[int, int, float, int], tuple[str, str, list[str]]]] = []
    for k, rec in merged.items():
        note = rec["note"]
        pref_rank = int(rec["pref_rank"])
        ep_score = 0
        if want_eps and pref_rank == 0 and note:
            is_range_or_ongoing = bool(_RANGE_OR_ONGOING_NOTE_RE.search(note))
            single_eps = []
            for m in _SINGLE_EP_NOTE_RE.finditer(note):
                for g in m.groups():
                    if g and g.isdigit():
                        single_eps.append(int(g))
            if single_eps and not is_range_or_ongoing:
                if not any(e in want_eps for e in single_eps):
                    # Drop single-episode share for an episode we do not want (prevents old S01E14/15/16 clogging!)
                    continue
                ep_score = 3
            else:
                adv_eps = [int(m.group(1)) for m in _ADV_CAP_NOTE_RE.finditer(note) if m.group(1).isdigit()]
                if adv_eps:
                    mx_adv = max(adv_eps)
                    if mx_adv >= max_want:
                        ep_score = 3
                    elif mx_adv >= min_want:
                        ep_score = 2
                    else:
                        ep_score = -2
                elif "更至最新" in note or "更新中" in note:
                    ep_score = 1
        nl = note.lower()
        q_score = 2 if any(w in nl for w in ("2160p", "4k", "hdr", "dv", "dovi")) else (1 if "1080p" in nl else 0)
        scored.append(((pref_rank, ep_score, rec["ts"], q_score), (rec["url"], rec["password"], rec["alt_passwords"])))

    scored.sort(key=lambda x: x[0], reverse=True)
    return [pair[1] for pair in scored[:max_candidates]]


def ingest_zero_relay(
    *,
    title: str,
    year: int | None,
    tmdb_id: int | None,
    media_type: str = "movie",
    episodes: list[int] | None = None,
    target_rel_dir: str = "",
    rel_strm_map: dict[int | None, str] | None = None,
    aliases: list[str] | None = None,
    preferred_urls: list[str] | None = None,
    ps_prefetched: dict[str, Any] | None = None,
    providers_order: tuple[str, ...] = ("guangya", "p115"),
    allow_offline: bool = True,
    offline_timeout_sec: int = 900,
    deadline_mono: float | None = None,
    execute: bool = True,
    publish_after: bool = True,
    catalog_path: Path = mc.CATALOG_PATH,
    state_path: Path = INGEST_STATE_PATH,
    policy_path: Path = POLICY_PATH,
    search_fn=None,
    stage_fn=None,
    organize_fn=None,
    verify_fn=None,
    ol_req_fn=None,
    sleep_fn=time.sleep,
) -> dict[str, Any]:
    """End-to-end Tier 2 (GuangYa) -> Tier 3 (115) zero-NAS-relay cloud ingest + 64KiB verify + catalog update."""
    import ft_relay_pipeline as rp

    md_pol = load_multidrive_policy(policy_path)
    p_cfg = md_pol.get("providers") or {}
    gy_mount = str((p_cfg.get("guangya") or {}).get("openlist_mount") or "/guangya")
    p115_mount = str((p_cfg.get("p115") or {}).get("openlist_mount") or "/115open")

    _search = search_fn or rp.search_pansou_3drives
    _verify = verify_fn or verify_via_gateway
    _req = ol_req_fn or openlist_request

    blocked_kw = None
    if policy_path.is_file():
        try:
            _full_pol = json.loads(policy_path.read_text(encoding="utf-8"))
            blocked_kw = ((_full_pol.get("relay_pipeline") or {}).get("quality_gate") or {}).get("blocked_release_keywords")
        except (OSError, ValueError):
            blocked_kw = None
    eff_aliases = aliases
    if eff_aliases is None and hasattr(rp, "expand_title_aliases"):
        try:
            eff_aliases = rp.expand_title_aliases(title)
        except Exception:
            eff_aliases = None

    if ps_prefetched is not None and search_fn is None:
        ps = ps_prefetched
    else:
        ps = _search(title, blocked_kw, aliases=eff_aliases, year=year, media_type=("tv" if media_type != "movie" else "movie"))

    def _rank_offline_item(it: dict[str, Any]) -> tuple[int, int, int]:
        raw_u = urllib.parse.unquote(str(it.get("url") or ""))
        txt = (str(it.get("note") or "") + " " + raw_u).lower()
        bad_pen = -2 if any(k in txt for k in ("机翻", "枪版", "cam", "hdts", "hdtc")) else 0
        res_score = 3 if any(k in txt for k in ("2160p", "4k", "remux", "uhd")) else (2 if "1080p" in txt else (1 if "hd" in txt else 0))
        sn_hit = 0
        if media_type != "movie" and target_rel_dir:
            _dsn = season_of("", target_rel_dir)
            if _dsn is not None:
                _fsn = season_of(txt)
                if _fsn is not None and int(_fsn) == int(_dsn):
                    sn_hit = 2
                elif _fsn is not None and int(_fsn) != int(_dsn):
                    sn_hit = -2
        return (bad_pen, sn_hit, res_score)

    ranked_magnets = sorted(list(ps.get("magnet") or []), key=_rank_offline_item, reverse=True)
    ranked_ed2ks = sorted(list(ps.get("ed2k") or []), key=_rank_offline_item, reverse=True)

    pref_gy = [u for u in (preferred_urls or []) if "guangyapan.com" in str(u)]
    pref_115 = [u for u in (preferred_urls or []) if "115" in str(u) and "guangyapan.com" not in str(u)]

    candidates: list[tuple[str, str, str, str, list[str]]] = []
    for prov in providers_order:
        if prov == "guangya":
            for u, pwd, alts in _rank_and_filter_share_candidates(
                ps.get("guangya") or [], episodes=episodes, preferred_urls=pref_gy, max_candidates=8,
            ):
                candidates.append(("guangya", "share", u, pwd, alts))
            if allow_offline:
                for it in ranked_magnets[:3]:
                    candidates.append(("guangya", "offline", str(it.get("url") or ""), "", []))
        elif prov == "p115":
            for u, pwd, alts in _rank_and_filter_share_candidates(
                ps.get("115") or [], episodes=episodes, preferred_urls=pref_115, max_candidates=6,
            ):
                candidates.append(("p115", "share", u, pwd, alts))
            if allow_offline:
                for it in ranked_ed2ks[:2]:
                    candidates.append(("p115", "offline", str(it.get("url") or ""), "", []))
                for it in ranked_magnets[:3]:
                    candidates.append(("p115", "offline", str(it.get("url") or ""), "", []))

    if not candidates:
        return {"ok": False, "status": "NO_SOURCE_GIVEN_UP", "title": title, "tried": []}

    if not execute:
        return {
            "ok": True,
            "mode": "dry_run",
            "title": title,
            "media_type": media_type,
            "candidates_found": len(candidates),
            "first_candidate": {"provider": candidates[0][0], "mode": candidates[0][1]},
        }

    tried = []
    state = _load_ingest_state(state_path)
    p115_backoff = (p_cfg.get("p115") or {}).get("write_backoff_sec") or [60, 120]
    p115_share_cookie_dead = False

    budget_exhausted = False
    for prov, mode, url, pwd, alt_pwds in candidates:
        if deadline_mono is not None and (deadline_mono - time.monotonic()) < 15.0:
            budget_exhausted = True
            break
        if prov == "p115" and mode == "share" and p115_share_cookie_dead:
            continue
        if prov == "p115":
            g_ok, g_msg = check_p115_write_gate(state, md_pol)
            if not g_ok:
                tried.append({"provider": prov, "mode": mode, "error": g_msg})
                continue
            last_w = float(state.get("p115_last_write_ts") or 0.0)
            if last_w > 0:
                min_gap = random.uniform(float(p115_backoff[0]), float(p115_backoff[-1]))
                wait_s = min_gap - (time.time() - last_w)
                if wait_s > 0:
                    if deadline_mono is not None and (time.monotonic() + wait_s + 20.0) >= deadline_mono:
                        tried.append({"provider": prov, "mode": mode, "error": "skipped_p115_backoff_budget"})
                        continue
                    sleep_fn(wait_s)

        job_id = f"md_{prov}_{time.strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"
        staging_v = ""
        organized: list[dict[str, Any]] = []
        try:
            if stage_fn is not None:
                staging_v, staged_files = stage_fn(prov, mode, url, pwd, job_id)
            elif prov == "guangya" and mode == "share":
                staging_v, staged_files = stage_guangya_share(
                    url, pwd, job_id, guangya_mount=gy_mount, media_type=media_type, episodes=episodes,
                    title=title, year=year, target_rel_dir=target_rel_dir, alt_passwords=alt_pwds,
                    ol_req_fn=_req, deadline_mono=deadline_mono
                )
            elif prov == "p115" and mode == "share":
                staging_v, staged_files = stage_p115_share(
                    url, pwd, job_id, p115_open_mount=p115_mount, media_type=media_type, episodes=episodes,
                    title=title, year=year, target_rel_dir=target_rel_dir, ol_req_fn=_req
                )
            else:
                eff_off_tmo = offline_timeout_sec
                if deadline_mono is not None:
                    rem_off = int(deadline_mono - time.monotonic() - 15.0)
                    if rem_off < 20:
                        tried.append({"provider": prov, "mode": mode, "error": "skipped_offline_budget_low"})
                        continue
                    eff_off_tmo = min(int(offline_timeout_sec), rem_off)
                staging_v, staged_files = stage_cloud_offline(prov, url, job_id, timeout_sec=eff_off_tmo, ol_req_fn=_req)

            plan = select_and_plan_cloud_files(
                staged_files,
                title=title, year=year, tmdb_id=tmdb_id, media_type=media_type,
                episodes=episodes, target_rel_dir=target_rel_dir,
                rel_strm_map=rel_strm_map,
            )
            if not plan.get("ok"):
                raise RuntimeError(f"plan_rejected:{plan.get('reason')}")

            mount_root = gy_mount if prov == "guangya" else p115_mount
            if organize_fn is not None:
                organized = organize_fn(prov, mount_root, staging_v, plan)
            else:
                organized = _organize_staged_files_in_cloud(prov, mount_root, staging_v, plan, ol_req_fn=_req)

            # 64 KiB pure-memory gateway verification (bound p115 to <=2 probes with spacing to avoid self-429 on burst=5)
            if prov == "p115":
                to_probe = organized if len(organized) <= 2 else [organized[0], organized[-1]]
            else:
                to_probe = organized if len(organized) <= 5 else (organized[:3] + organized[-2:])
            for idx_p, v in enumerate(to_probe):
                if prov == "p115" and idx_p > 0:
                    sleep_fn(0.5)
                rel_media = f"{v['target_rel_dir']}/{v['target_name']}"
                vr = _verify(prov, rel_media)
                if not vr.get("ok"):
                    raise RuntimeError(f"gateway_verify_failed:{v['target_name']}:{vr.get('reason')}")

            saved_subs = _mirror_small_subtitles(plan.get("subtitles") or [], ol_req_fn=_req) if stage_fn is None else []

            if prov == "p115":
                record_p115_write(state)
                _save_ingest_state(state, state_path)

            # Record all verified videos into multidrive_catalog atomically
            written_entries = []
            lock_p = catalog_path.parent / ".multidrive_catalog.lock"
            with mc.catalog_transaction(catalog_path, lock_path=lock_p) as cat:
                for v in organized:
                    rel_media = f"{v['target_rel_dir']}/{v['target_name']}"
                    logical_cpath = (
                        f"/guangya/家庭影院/{rel_media}" if prov == "guangya" else f"/115/家庭影院/{rel_media}"
                    )
                    res_up = mc.upsert_replica(
                        cat,
                        rel_strm=v["rel_strm"],
                        provider=prov,
                        cloud_path=logical_cpath,
                        status="healthy",
                        size_bytes=int(v.get("size") or 0),
                        media_type=media_type,
                        title=title,
                        year=year,
                        tmdb_id=tmdb_id,
                        season=v.get("season"),
                        episode=v.get("episode"),
                        source_url=url,
                        subtitles=saved_subs if media_type == "movie" else None,
                    )
                    written_entries.append(res_up)

            if staging_v and stage_fn is None:
                try:
                    safe_remove_staging(staging_v, ol_req_fn=_req)
                except Exception:
                    pass

            pub_rc = None
            if publish_after and md_pol.get("enabled", False):
                import ft_strm_publish as sp
                pub_rc = sp.publish(no_hooks=False)
                if pub_rc == 0 and plan.get("target_rel_dir"):
                    try:
                        import subprocess as _sp_nfo
                        _sp_nfo.run(
                            [sys.executable, str(PROJ / "scripts" / "ft_nfo_sidecar.py"), "--dir", plan["target_rel_dir"], "--budget", "25"],
                            cwd=str(PROJ), capture_output=True, text=True, timeout=35,
                        )
                    except Exception:
                        pass

            return {
                "ok": True,
                "status": "INGESTED_ZERO_RELAY",
                "provider": prov,
                "mode": mode,
                "title": title,
                "media_type": media_type,
                "target_rel_dir": plan["target_rel_dir"],
                "videos_count": len(organized),
                "subtitles_mirrored": len(saved_subs),
                "nas_media_bytes_written": 0,
                "catalog_updates": written_entries,
                "publish_rc": pub_rc,
                "tried": tried,
            }
        except Exception as exc:
            err_s = f"{type(exc).__name__}:{str(exc)[:140]}"
            tried.append({"provider": prov, "mode": mode, "error": err_s})
            # Roll back newly moved cloud files if post-move verification failed (never leave unverified junk in cinema dir)
            if organized and organize_fn is None:
                by_dir_rb: dict[str, list[str]] = {}
                for ov in organized:
                    if ov.get("existed"):
                        continue
                    fv = str(ov.get("final_vpath") or "")
                    if re.match(r"^/(?:guangya|115|115open)/家庭影院/(?:电影|电视剧|动漫)/.+/.+$", fv):
                        by_dir_rb.setdefault(os.path.dirname(fv), []).append(os.path.basename(fv))
                for rb_dir, rb_names in by_dir_rb.items():
                    try:
                        _req("POST", "/api/fs/remove", {"dir": rb_dir, "names": rb_names}, timeout=20)
                    except Exception:
                        pass
            if prov == "p115" and mode == "share" and ("p115_cookie_expired_990001" in err_s or "p115_cookie_missing" in err_s):
                p115_share_cookie_dead = True
            if prov == "p115" and "p115_cookie_expired_990001" not in err_s and P115_RISK_RE.search(err_s):
                trip_p115_circuit(state, md_pol, err_s)
                _save_ingest_state(state, state_path)
            if staging_v and stage_fn is None:
                try:
                    safe_remove_staging(staging_v, ol_req_fn=_req)
                except Exception:
                    pass

    return {"ok": False, "status": ("TIME_BUDGET_EXCEEDED" if budget_exhausted else "ALL_CANDIDATES_FAILED"), "title": title, "tried": tried}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Zero-NAS-relay cloud ingest for GuangYa (Tier 2) & 115 (Tier 3).")
    ap.add_argument("--title", required=True)
    ap.add_argument("--year", type=int, default=None)
    ap.add_argument("--tmdb-id", type=int, default=None)
    ap.add_argument("--media-type", choices=("movie", "tv", "anime"), default="movie")
    ap.add_argument("--episodes", default="", help="Comma-separated episode numbers for TV/anime")
    ap.add_argument("--target-rel-dir", default="")
    ap.add_argument("--providers", default="guangya,p115")
    ap.add_argument("--no-offline", action="store_true")
    ap.add_argument("--no-publish", action="store_true")
    ap.add_argument("--execute", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    eps = [int(x) for x in args.episodes.split(",") if x.strip().isdigit()] if args.episodes else None
    provs = tuple(p.strip() for p in args.providers.split(",") if p.strip() in ("guangya", "p115"))
    do_exec = bool(args.execute and not args.dry_run)

    INGEST_LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
    lf = open(INGEST_LOCK_PATH, "a+", encoding="utf-8")
    try:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        res = ingest_zero_relay(
            title=args.title,
            year=args.year,
            tmdb_id=args.tmdb_id,
            media_type=args.media_type,
            episodes=eps,
            target_rel_dir=args.target_rel_dir,
            providers_order=provs or ("guangya", "p115"),
            allow_offline=not args.no_offline,
            execute=do_exec,
            publish_after=not args.no_publish,
        )
    finally:
        fcntl.flock(lf.fileno(), fcntl.LOCK_UN)
        lf.close()

    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res.get("ok") else 2


if __name__ == "__main__":
    raise SystemExit(main())
