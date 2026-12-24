#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ft_multidrive_catalog.py — 三盘分级直连 STRM 主备领域模型与原子台账基座（PR-1）.

核心不变量:
1. 固定优先级: cloud139 (Tier 1) > guangya (Tier 2) > p115 (Tier 3)。
2. 状态分离: 139 归 CASX app.db / strm_raw；光鸭/115 与多盘主备关系独立存 _fill/multidrive_catalog.json，
   仅在唯一写手 ft_strm_publish.py 合并发布至 ./strm/。
3. 热备保留: 当条目从光鸭/115 自动升级回迁至 139 时，严禁删除或降级光鸭/115 已有健康副本。
4. 突发和谐容灾: 任意历史 139 正常片突然变为 cloud_restricted (266,983B) 时：
   - 已有光鸭/115 健康热备 -> 立即切换 active_provider (switched_to_hot_standby)
   - 尚未保存过热备 -> 置为 failover_pending_source (needs_backup_acquire)，触发按 光鸭->115 自动补存。
5. 路径牢笼: 云端路径严格限制在各盘 /<provider>/家庭影院/{电影,电视剧,动漫}/ 内，拒绝穿越/点文件/非视频。
"""
from __future__ import annotations

import contextlib
import copy
import fcntl
import json
import os
import stat
import tempfile
import time
from pathlib import Path
from typing import Any
from urllib.parse import quote

try:
    from lib import ft_env as _ft_env
except Exception:
    _ft_env = None

SCHEMA_VERSION = 1
PROVIDER_ORDER = ("cloud139", "guangya", "p115")
VALID_PROVIDERS = frozenset(PROVIDER_ORDER)
VALID_REPLICA_STATUSES = frozenset({"healthy", "restricted", "missing", "unverified"})
VALID_MEDIA_TYPES = frozenset({"movie", "tv", "anime"})
ALLOWED_CATEGORIES = ("电影", "电视剧", "动漫")
ALLOWED_VIDEO_EXTS = frozenset({
    ".mkv", ".mp4", ".m4v", ".mov", ".avi", ".ts", ".m2ts", ".mts", ".webm", ".iso",
})
ALLOWED_SUBTITLE_EXTS = frozenset({".srt", ".ass", ".ssa", ".vtt", ".sub", ".idx", ".sup"})

PROVIDER_URL_PREFIX = {
    "cloud139": "/dl/auto/",
    "guangya": "/dl/gy/",
    "p115": "/dl/115/",
}
PROVIDER_LOGICAL_ROOT = {
    "cloud139": "/139/家庭影院",
    "guangya": "/guangya/家庭影院",
    "p115": "/115/家庭影院",
}
DEFAULT_STRM_BASE_URL = _ft_env.public_mv_base() if _ft_env else os.environ.get("FT_PUBLIC_MV_BASE", "https://mv.example.com:8443")

_DEFAULT_PROJ = Path(__file__).resolve().parents[2]
CATALOG_PATH = _DEFAULT_PROJ / "_fill" / "multidrive_catalog.json"
CATALOG_LOCK_PATH = Path("/tmp/ft_multidrive_catalog.lock")


class CatalogError(ValueError):
    """Domain validation error for multidrive catalog invariants."""


class CatalogCorruptError(RuntimeError):
    """Raised when catalog JSON on disk is unreadable or structurally invalid."""


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S+08:00")


def _has_controls(text: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in text)


def _validate_rel_segments(rel_path: str, *, kind: str) -> str:
    if not isinstance(rel_path, str):
        raise CatalogError(f"invalid_{kind}_type")
    raw = rel_path.strip()
    if not raw or _has_controls(raw) or any(ch in raw for ch in ("\\", "?", "#")):
        raise CatalogError(f"invalid_{kind}_chars")
    cleaned = raw.lstrip("/")
    while "//" in cleaned:
        cleaned = cleaned.replace("//", "/")
    parts = cleaned.split("/")
    if len(parts) < 2:
        raise CatalogError(f"invalid_{kind}_depth")
    if parts[0] not in ALLOWED_CATEGORIES:
        raise CatalogError(f"invalid_{kind}_category:{parts[0]}")
    for seg in parts:
        if not seg or seg in (".", "..") or seg.startswith("."):
            raise CatalogError(f"invalid_{kind}_segment:{seg}")
    return "/".join(parts)


def normalize_rel_strm(rel_strm: str) -> str:
    """Validate and canonicalize relative STRM path (e.g. '电影/片名 (2026) {tmdb-1}/片名 (2026).strm')."""
    norm = _validate_rel_segments(rel_strm, kind="rel_strm")
    if not norm.lower().endswith(".strm"):
        raise CatalogError("rel_strm_must_end_with_strm")
    return norm


def normalize_cloud_path(provider: str, cloud_path: str) -> str:
    """Validate and canonicalize provider cloud media path strictly inside its 家庭影院 cage."""
    prov = str(provider or "").strip().lower()
    if prov not in VALID_PROVIDERS:
        raise CatalogError(f"invalid_provider:{provider}")
    if not isinstance(cloud_path, str) or not cloud_path.strip():
        raise CatalogError("empty_cloud_path")
    raw = cloud_path.strip()
    if _has_controls(raw) or any(ch in raw for ch in ("\\", "?", "#")):
        raise CatalogError("invalid_cloud_path_chars")
    while "//" in raw:
        raw = raw.replace("//", "/")

    accepted_prefixes = {
        "cloud139": ("/139/家庭影院/", "/家庭影院/"),
        "guangya": ("/guangya/家庭影院/",),
        "p115": ("/115/家庭影院/", "/115open/家庭影院/"),
    }[prov]
    rel = None
    for pfx in accepted_prefixes:
        if raw.startswith(pfx):
            rel = raw[len(pfx):]
            break
    if rel is None:
        raise CatalogError(f"cloud_path_outside_cinema_cage:{prov}:{raw}")

    rel_norm = _validate_rel_segments(rel, kind="cloud_media")
    ext = Path(rel_norm).suffix.lower()
    if ext not in ALLOWED_VIDEO_EXTS:
        raise CatalogError(f"cloud_path_non_video_ext:{ext}")
    return PROVIDER_LOGICAL_ROOT[prov] + "/" + rel_norm


def extract_media_rel_path(provider: str, cloud_path: str) -> str:
    """Return path relative to 家庭影院/ from a validated logical cloud path."""
    norm = normalize_cloud_path(provider, cloud_path)
    root = PROVIDER_LOGICAL_ROOT[provider] + "/"
    return norm[len(root):]


def infer_media_type_from_rel(rel_strm: str) -> str:
    norm = normalize_rel_strm(rel_strm)
    top = norm.split("/", 1)[0]
    if top == "电影":
        return "movie"
    if top == "动漫":
        return "anime"
    return "tv"


def new_empty_catalog(*, now_iso: str | None = None) -> dict[str, Any]:
    return {
        "schema": SCHEMA_VERSION,
        "updated_at": now_iso or _now_iso(),
        "entries": {},
    }


def resolve_active_provider(entry: dict[str, Any]) -> str | None:
    """Pure reducer: strictly pick first healthy replica in PROVIDER_ORDER (cloud139 > guangya > p115)."""
    if not isinstance(entry, dict):
        return None
    replicas = entry.get("replicas")
    if not isinstance(replicas, dict):
        return None
    for prov in PROVIDER_ORDER:
        rep = replicas.get(prov)
        if not isinstance(rep, dict):
            continue
        if rep.get("status") != "healthy":
            continue
        cpath = rep.get("cloud_path")
        if not cpath:
            continue
        try:
            normalize_cloud_path(prov, str(cpath))
        except CatalogError:
            continue
        return prov
    return None


def list_hot_standby_providers(entry: dict[str, Any]) -> list[str]:
    """Return healthy non-active providers currently retained as hot standbys."""
    active = resolve_active_provider(entry)
    replicas = (entry.get("replicas") or {}) if isinstance(entry, dict) else {}
    out = []
    for prov in PROVIDER_ORDER:
        if prov == active:
            continue
        rep = replicas.get(prov)
        if isinstance(rep, dict) and rep.get("status") == "healthy" and rep.get("cloud_path"):
            out.append(prov)
    return out


def build_strm_url(
    entry: dict[str, Any],
    *,
    base_url: str = DEFAULT_STRM_BASE_URL,
    provider_override: str | None = None,
) -> str | None:
    """Build canonical percent-encoded STRM playback URL for the active (or specified) provider."""
    prov = provider_override or resolve_active_provider(entry)
    if prov not in VALID_PROVIDERS:
        return None
    rep = ((entry.get("replicas") or {}).get(prov)) if isinstance(entry, dict) else None
    if not isinstance(rep, dict) or not rep.get("cloud_path"):
        return None
    rel_media = extract_media_rel_path(prov, str(rep["cloud_path"]))
    encoded = quote(rel_media, safe="/")
    return base_url.rstrip("/") + PROVIDER_URL_PREFIX[prov] + encoded


def _recompute_entry_state(entry: dict[str, Any], *, base_url: str = DEFAULT_STRM_BASE_URL) -> None:
    active = resolve_active_provider(entry)
    entry["active_provider"] = active
    entry["active_url"] = build_strm_url(entry, base_url=base_url, provider_override=active) if active else None
    entry["hot_standbys"] = list_hot_standby_providers(entry)
    rep139 = (entry.get("replicas") or {}).get("cloud139") or {}
    is_139_restricted = (rep139.get("status") == "restricted")
    if active == "cloud139":
        entry["failover_state"] = "primary_139"
    elif active in ("guangya", "p115"):
        entry["failover_state"] = "failover_active" if is_139_restricted else "standby_primary"
    else:
        entry["failover_state"] = "failover_pending_source" if is_139_restricted else "unavailable"


def upsert_replica(
    catalog: dict[str, Any],
    *,
    rel_strm: str,
    provider: str,
    cloud_path: str,
    status: str = "healthy",
    size_bytes: int = 0,
    media_type: str | None = None,
    title: str = "",
    year: int | None = None,
    tmdb_id: int | None = None,
    season: int | None = None,
    episode: int | None = None,
    source_url: str = "",
    source_sha256: str = "",
    subtitles: list[str] | None = None,
    base_url: str = DEFAULT_STRM_BASE_URL,
    now_iso: str | None = None,
) -> dict[str, Any]:
    """Idempotently upsert one provider replica without touching other providers' replicas."""
    rel = normalize_rel_strm(rel_strm)
    prov = str(provider or "").strip().lower()
    if prov not in VALID_PROVIDERS:
        raise CatalogError(f"invalid_provider:{provider}")
    st = str(status or "").strip().lower()
    if st not in VALID_REPLICA_STATUSES:
        raise CatalogError(f"invalid_replica_status:{status}")
    cpath = normalize_cloud_path(prov, cloud_path)
    ts = now_iso or _now_iso()

    entries = catalog.setdefault("entries", {})
    entry = entries.get(rel)
    prev_active = entry.get("active_provider") if isinstance(entry, dict) else None
    if not isinstance(entry, dict):
        mtype = str(media_type or infer_media_type_from_rel(rel)).strip().lower()
        if mtype not in VALID_MEDIA_TYPES:
            raise CatalogError(f"invalid_media_type:{mtype}")
        entry = {
            "rel_strm": rel,
            "media_type": mtype,
            "title": str(title or "").strip(),
            "year": int(year) if year is not None else None,
            "tmdb_id": int(tmdb_id) if tmdb_id is not None else None,
            "season": int(season) if season is not None else None,
            "episode": int(episode) if episode is not None else None,
            "replicas": {},
            "subtitles": [],
            "restricted_fingerprints": [],
            "active_provider": None,
            "active_url": None,
            "hot_standbys": [],
            "failover_state": "unavailable",
            "created_at": ts,
            "updated_at": ts,
        }
        entries[rel] = entry
    else:
        if media_type:
            mtype = str(media_type).strip().lower()
            if mtype not in VALID_MEDIA_TYPES:
                raise CatalogError(f"invalid_media_type:{mtype}")
            entry["media_type"] = mtype
        if title:
            entry["title"] = str(title).strip()
        if year is not None:
            entry["year"] = int(year)
        if tmdb_id is not None:
            entry["tmdb_id"] = int(tmdb_id)
        if season is not None:
            entry["season"] = int(season)
        if episode is not None:
            entry["episode"] = int(episode)

    prev_rep = (entry.get("replicas") or {}).get(prov) or {}
    rep_rec: dict[str, Any] = {
        "cloud_path": cpath,
        "status": st,
        "size_bytes": max(0, int(size_bytes or 0)),
        "source_url": str(source_url or prev_rep.get("source_url") or "").strip(),
        "source_sha256": str(source_sha256 or prev_rep.get("source_sha256") or "").strip().lower(),
        "verified_at": ts if st == "healthy" else prev_rep.get("verified_at"),
        "updated_at": ts,
    }
    entry.setdefault("replicas", {})[prov] = rep_rec

    if subtitles is not None:
        clean_subs = []
        for s in subtitles:
            s_norm = _validate_rel_segments(str(s), kind="subtitle")
            if Path(s_norm).suffix.lower() not in ALLOWED_SUBTITLE_EXTS:
                raise CatalogError(f"invalid_subtitle_ext:{s_norm}")
            if s_norm not in clean_subs:
                clean_subs.append(s_norm)
        entry["subtitles"] = clean_subs

    _recompute_entry_state(entry, base_url=base_url)
    entry["updated_at"] = ts
    catalog["updated_at"] = ts
    return {
        "rel_strm": rel,
        "prev_active_provider": prev_active,
        "active_provider": entry["active_provider"],
        "active_url": entry["active_url"],
        "switched": prev_active != entry["active_provider"],
        "hot_standbys": list(entry["hot_standbys"]),
        "failover_state": entry["failover_state"],
    }


def promote_to_139(
    catalog: dict[str, Any],
    *,
    rel_strm: str,
    cloud139_path: str,
    size_bytes: int = 0,
    source_url: str = "",
    source_sha256: str = "",
    base_url: str = DEFAULT_STRM_BASE_URL,
    now_iso: str | None = None,
) -> dict[str, Any]:
    """Promote an entry to cloud139 while strictly preserving guangya/p115 hot standbys."""
    rel = normalize_rel_strm(rel_strm)
    entry = (catalog.get("entries") or {}).get(rel)
    if not isinstance(entry, dict):
        raise CatalogError(f"entry_not_found:{rel}")

    sha_norm = str(source_sha256 or "").strip().lower()
    url_norm = str(source_url or "").strip()
    banned = set(entry.get("restricted_fingerprints") or [])
    if sha_norm and f"sha256:{sha_norm}" in banned:
        return {"promoted": False, "reason": "restricted_sha256_blocked", "rel_strm": rel}
    if url_norm and f"url:{url_norm}" in banned:
        return {"promoted": False, "reason": "restricted_source_url_blocked", "rel_strm": rel}

    # Snapshot existing non-139 replicas to guarantee hot-standby retention invariant
    standby_before = {
        p: copy.deepcopy(rep)
        for p, rep in (entry.get("replicas") or {}).items()
        if p in ("guangya", "p115") and isinstance(rep, dict) and rep.get("status") == "healthy"
    }
    res = upsert_replica(
        catalog,
        rel_strm=rel,
        provider="cloud139",
        cloud_path=cloud139_path,
        status="healthy",
        size_bytes=size_bytes,
        source_url=url_norm,
        source_sha256=sha_norm,
        base_url=base_url,
        now_iso=now_iso,
    )
    # Invariant check: non-139 backups must never be removed or downgraded on promote
    for p, snap in standby_before.items():
        cur_rep = (entry.get("replicas") or {}).get(p)
        if cur_rep != snap:
            raise AssertionError(f"promote_to_139_mutated_backup:{p}")

    return {
        "promoted": res["active_provider"] == "cloud139",
        "rel_strm": rel,
        "prev_active_provider": res["prev_active_provider"],
        "active_provider": res["active_provider"],
        "active_url": res["active_url"],
        "preserved_standbys": sorted(standby_before.keys()),
    }


def mark_139_restricted(
    catalog: dict[str, Any],
    *,
    rel_strm: str,
    cloud139_path: str | None = None,
    restricted_sha256: str = "",
    restricted_source_url: str = "",
    media_type: str | None = None,
    title: str = "",
    year: int | None = None,
    tmdb_id: int | None = None,
    season: int | None = None,
    episode: int | None = None,
    reason: str = "cloud_restricted_266983",
    base_url: str = DEFAULT_STRM_BASE_URL,
    now_iso: str | None = None,
) -> dict[str, Any]:
    """Handle sudden 139 censorship for BOTH cataloged and legacy pure-139 entries.

    - If a healthy guangya or p115 replica exists -> immediately switches active_provider (switched_to_hot_standby).
    - If neither guangya nor p115 has a copy -> marks failover_pending_source (needs_backup_acquire=True).
    """
    rel = normalize_rel_strm(rel_strm)
    ts = now_iso or _now_iso()
    entries = catalog.setdefault("entries", {})
    entry = entries.get(rel)
    prev_active = entry.get("active_provider") if isinstance(entry, dict) else "cloud139"

    if not isinstance(entry, dict):
        mtype = str(media_type or infer_media_type_from_rel(rel)).strip().lower()
        if mtype not in VALID_MEDIA_TYPES:
            raise CatalogError(f"invalid_media_type:{mtype}")
        entry = {
            "rel_strm": rel,
            "media_type": mtype,
            "title": str(title or "").strip(),
            "year": int(year) if year is not None else None,
            "tmdb_id": int(tmdb_id) if tmdb_id is not None else None,
            "season": int(season) if season is not None else None,
            "episode": int(episode) if episode is not None else None,
            "replicas": {},
            "subtitles": [],
            "restricted_fingerprints": [],
            "active_provider": None,
            "active_url": None,
            "hot_standbys": [],
            "failover_state": "failover_pending_source",
            "created_at": ts,
            "updated_at": ts,
        }
        entries[rel] = entry
    else:
        if title and not entry.get("title"):
            entry["title"] = str(title).strip()
        if year is not None and entry.get("year") is None:
            entry["year"] = int(year)
        if tmdb_id is not None and entry.get("tmdb_id") is None:
            entry["tmdb_id"] = int(tmdb_id)
        if season is not None and entry.get("season") is None:
            entry["season"] = int(season)
        if episode is not None and entry.get("episode") is None:
            entry["episode"] = int(episode)

    prev139 = (entry.get("replicas") or {}).get("cloud139") or {}
    cpath_139 = None
    if cloud139_path:
        cpath_139 = normalize_cloud_path("cloud139", cloud139_path)
    elif prev139.get("cloud_path"):
        cpath_139 = str(prev139["cloud_path"])

    entry.setdefault("replicas", {})["cloud139"] = {
        "cloud_path": cpath_139 or "",
        "status": "restricted",
        "size_bytes": int(prev139.get("size_bytes") or 0),
        "source_url": str(restricted_source_url or prev139.get("source_url") or "").strip(),
        "source_sha256": str(restricted_sha256 or prev139.get("source_sha256") or "").strip().lower(),
        "restricted_reason": str(reason or "cloud_restricted_266983"),
        "restricted_at": ts,
        "updated_at": ts,
    }

    fps = list(entry.get("restricted_fingerprints") or [])
    sha_norm = str(restricted_sha256 or prev139.get("source_sha256") or "").strip().lower()
    url_norm = str(restricted_source_url or prev139.get("source_url") or "").strip()
    if sha_norm and f"sha256:{sha_norm}" not in fps:
        fps.append(f"sha256:{sha_norm}")
    if url_norm and f"url:{url_norm}" not in fps:
        fps.append(f"url:{url_norm}")
    entry["restricted_fingerprints"] = fps

    _recompute_entry_state(entry, base_url=base_url)
    entry["updated_at"] = ts
    catalog["updated_at"] = ts

    active = entry["active_provider"]
    if active in ("guangya", "p115"):
        action = "switched_to_hot_standby"
        needs_acquire = False
    else:
        action = "needs_backup_acquire"
        needs_acquire = True
    return {
        "rel_strm": rel,
        "prev_active_provider": prev_active,
        "active_provider": active,
        "active_url": entry["active_url"],
        "action": action,
        "needs_backup_acquire": needs_acquire,
        "failover_state": entry["failover_state"],
    }


def list_promotion_candidates(catalog: dict[str, Any]) -> list[dict[str, Any]]:
    """Entries currently playing from guangya/p115 that should periodically check 139 for upgrade."""
    out = []
    for rel in sorted((catalog.get("entries") or {}).keys()):
        entry = catalog["entries"][rel]
        if not isinstance(entry, dict):
            continue
        active = resolve_active_provider(entry)
        if active not in ("guangya", "p115"):
            continue
        rep139 = (entry.get("replicas") or {}).get("cloud139") or {}
        if rep139.get("status") == "restricted":
            # Do not blindly spam 139 promotion for censored titles unless explicitly cleared
            continue
        out.append(entry)
    return out


def list_failover_acquire_candidates(catalog: dict[str, Any]) -> list[dict[str, Any]]:
    """Entries where 139 turned restricted and neither guangya nor p115 has a healthy backup yet."""
    out = []
    for rel in sorted((catalog.get("entries") or {}).keys()):
        entry = catalog["entries"][rel]
        if not isinstance(entry, dict):
            continue
        if entry.get("failover_state") == "failover_pending_source" and resolve_active_provider(entry) is None:
            out.append(entry)
    return out


def list_active_non139_entries(catalog: dict[str, Any], *, base_url: str = DEFAULT_STRM_BASE_URL) -> dict[str, dict[str, Any]]:
    """Return {rel_strm: {provider, url, cloud_path, subtitles, entry}} for ft_strm_publish merge layer."""
    out: dict[str, dict[str, Any]] = {}
    for rel, entry in (catalog.get("entries") or {}).items():
        if not isinstance(entry, dict):
            continue
        active = resolve_active_provider(entry)
        if active not in ("guangya", "p115"):
            continue
        url = build_strm_url(entry, base_url=base_url, provider_override=active)
        if not url:
            continue
        rep = (entry.get("replicas") or {}).get(active) or {}
        out[rel] = {
            "provider": active,
            "url": url,
            "cloud_path": rep.get("cloud_path", ""),
            "size_bytes": int(rep.get("size_bytes") or 0),
            "subtitles": list(entry.get("subtitles") or []),
            "failover_state": entry.get("failover_state", ""),
        }
    return out


def list_owned_identities(catalog: dict[str, Any]) -> tuple[set[tuple[str, int]], set[str]]:
    """Return active owned (media_type, tmdb_id) and titles for chart_sync deduplication."""
    tmdb_set: set[tuple[str, int]] = set()
    title_set: set[str] = set()
    for entry in (catalog.get("entries") or {}).values():
        if not isinstance(entry, dict):
            continue
        if resolve_active_provider(entry) is None:
            continue
        mt = "movie" if entry.get("media_type") == "movie" else "tv"
        tid = entry.get("tmdb_id")
        if tid is not None and str(tid).isdigit():
            tmdb_set.add((mt, int(tid)))
        t = str(entry.get("title") or "").strip()
        if t:
            title_set.add(t)
    return tmdb_set, title_set


def summarize_catalog(catalog: dict[str, Any]) -> dict[str, Any]:
    """Return concise health/telemetry counts by active provider and failover state."""
    by_active = {"cloud139": 0, "guangya": 0, "p115": 0, "none": 0}
    by_failover = {"primary_139": 0, "standby_primary": 0, "failover_active": 0, "failover_pending_source": 0, "unavailable": 0}
    hot_standby_entries = 0
    for entry in (catalog.get("entries") or {}).values():
        if not isinstance(entry, dict):
            continue
        active = resolve_active_provider(entry)
        by_active[active or "none"] = by_active.get(active or "none", 0) + 1
        fs = str(entry.get("failover_state") or "unavailable")
        by_failover[fs] = by_failover.get(fs, 0) + 1
        if list_hot_standby_providers(entry):
            hot_standby_entries += 1
    return {
        "schema": int(catalog.get("schema") or SCHEMA_VERSION),
        "total_entries": len(catalog.get("entries") or {}),
        "by_active_provider": by_active,
        "by_failover_state": by_failover,
        "entries_with_hot_standby": hot_standby_entries,
        "updated_at": catalog.get("updated_at"),
    }


def validate_catalog_doc(doc: Any) -> dict[str, Any]:
    if not isinstance(doc, dict):
        raise CatalogCorruptError("catalog_root_not_object")
    if doc.get("schema") != SCHEMA_VERSION:
        raise CatalogCorruptError(f"unsupported_catalog_schema:{doc.get('schema')}")
    entries = doc.get("entries")
    if not isinstance(entries, dict):
        raise CatalogCorruptError("catalog_entries_not_object")
    for k, v in entries.items():
        if not isinstance(k, str) or not isinstance(v, dict):
            raise CatalogCorruptError(f"invalid_catalog_entry:{k}")
        if not isinstance(v.get("replicas"), dict):
            raise CatalogCorruptError(f"invalid_catalog_replicas:{k}")
    return doc


def load_catalog(path: Path | str = CATALOG_PATH) -> dict[str, Any]:
    """Load catalog from disk; returns empty catalog only if file does not exist.

    Malformed or unreadable files raise CatalogCorruptError instead of silently wiping state.
    """
    p = Path(path)
    if not p.exists():
        return new_empty_catalog()
    if p.is_symlink():
        raise CatalogCorruptError("catalog_path_must_not_be_symlink")
    try:
        raw = p.read_text(encoding="utf-8")
        doc = json.loads(raw)
    except (OSError, ValueError) as exc:
        raise CatalogCorruptError(f"catalog_unreadable:{type(exc).__name__}") from exc
    return validate_catalog_doc(doc)


def save_catalog_atomic(catalog: dict[str, Any], path: Path | str = CATALOG_PATH, *, mode: int = 0o640) -> None:
    """Atomically write catalog JSON with fsync and explicit fd chmod (FNOS ACL-safe)."""
    validate_catalog_doc(catalog)
    p = Path(path)
    if p.is_symlink():
        raise CatalogCorruptError("catalog_path_must_not_be_symlink")
    p.parent.mkdir(parents=True, exist_ok=True)
    payload = (json.dumps(catalog, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(prefix=f".{p.name}.", suffix=".tmp", dir=str(p.parent))
    try:
        try:
            os.fchmod(fd, mode)
            os.write(fd, payload)
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp_name, str(p))
        # Re-verify mode in case host ACL altered it
        st_mode = stat.S_IMODE(os.stat(str(p)).st_mode)
        if st_mode != mode:
            os.chmod(str(p), mode)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


@contextlib.contextmanager
def catalog_transaction(
    path: Path | str = CATALOG_PATH,
    *,
    lock_path: Path | str = CATALOG_LOCK_PATH,
    mode: int = 0o640,
):
    """Serialized read-modify-write transaction using flock + atomic replace."""
    lp = Path(lock_path)
    lp.parent.mkdir(parents=True, exist_ok=True)
    lf = open(lp, "a+", encoding="utf-8")
    try:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        catalog = load_catalog(path)
        yield catalog
        save_catalog_atomic(catalog, path, mode=mode)
    finally:
        try:
            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)
        finally:
            lf.close()
