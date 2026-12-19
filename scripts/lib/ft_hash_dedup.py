#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ft_hash_dedup.py — Pure-stdlib 3-Layer Content-Hash Dedup & Cloud Staging TTL GC Engine.

Layer 1 — Full-Tree Content Fingerprint Aggregation:
  Aggregates every file across the entire cloud theater tree (formal library + all staging,
  quarantine, and restricted-review directories) by `(contentHash, size)`.

Layer 2 — Theater-Specific Keep Priority & Conflict Protection Red Line:
  Priority (highest kept):
    Formal Canonical (电影/电视剧/动漫 + {tmdb-xxx} + canonical SxxExx)
    > Formal Standard (电影/电视剧/动漫)
    > Non-Formal Staging / Quarantine (_incoming, .去重隔离_*, .受限补源复核, _quarantine, stall-dup-*)
  Auto-delete rules:
    - Formal vs Non-Formal exact-hash match -> keep Formal, auto-delete Non-Formal.
    - Non-Formal vs Non-Formal exact-hash match -> keep shallower/cleaner, auto-delete redundant.
    - Formal vs Formal within SAME directory OR SAME TMDB ID -> keep canonical, auto-delete redundant.
  Conflict Protection Red Line:
    - Formal vs Formal across DIFFERENT directories without a shared TMDB ID -> NEVER auto-delete!
      Emit `conflict_review` for explicit human or verified-evidence adjudication.

Layer 3 — Cloud Staging & Quarantine Directory TTL Automatic GC:
  - Immediately reclaims staging units whose files are 100% hash-covered in the formal library (or empty).
  - Reclaims expired staging units (`age_days >= ttl_days`) with zero active job/task references.
  - Protects unique unpromoted files under restricted-review staging (`.受限补源复核` / `受限补源暂存`)
    by default (`protect_restricted_review=True`) so playable replacements for restricted formal episodes
    are never blindly lost.
"""
from __future__ import annotations

import datetime
import re
import time
import unicodedata
from collections import defaultdict
from dataclasses import dataclass
from typing import Any

SCHEMA_VERSION = 1

FORMAL_CATEGORIES = frozenset(("电影", "电视剧", "动漫"))
VIDEO_EXTS = frozenset((
    "mp4", "mkv", "iso", "ts", "avi", "mov", "flv", "wmv", "m2ts", "webm", "rmvb", "m4v", "mpg", "mpeg",
))

_TMDB_ID_RE = re.compile(r"[{\[]\s*tmdb(?:id)?[-:=\s]*(\d{1,10})\s*[}\]]", re.I)
_CANONICAL_SE_RE = re.compile(r"(?<![A-Za-z0-9])S\d{1,2}E\d{2,4}(?![A-Za-z0-9])", re.I)
_YEAR_RE = re.compile(r"(?<!\d)(?:19|20)\d{2}(?!\d)")
_FULLWIDTH_PUNCT_RE = re.compile(r"[（）【】]")

# Non-formal container roots that hold child units (never delete the container root itself unless empty non-_incoming)
STAGING_CONTAINER_ROOTS = frozenset((
    "_incoming",
    "_quarantine",
    ".quarantine",
    ".受限补源复核",
    "受限补源复核",
    ".受限补源暂存",
    "受限补源暂存",
    ".受限源备份",
))


def norm_rel_path(path: str, cloud_root: str = "") -> str:
    """Normalize any cloud file/dir path into a clean relative POSIX path under the theater root."""
    p = unicodedata.normalize("NFC", str(path or "").replace("\\", "/")).strip()
    if cloud_root:
        cr = unicodedata.normalize("NFC", str(cloud_root).replace("\\", "/")).strip().rstrip("/")
        if cr and p.startswith(cr + "/"):
            p = p[len(cr) + 1:]
        elif cr and p == cr:
            return ""
    for prefix in ("/139/家庭影院/", "/家庭影院/", "139/家庭影院/", "家庭影院/"):
        if p.startswith(prefix):
            p = p[len(prefix):]
            break
    return p.strip("/")


def parse_iso_ts(raw: Any) -> float | None:
    """Parse ISO-8601 timestamp string or numeric epoch into POSIX seconds."""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        v = float(raw)
        return v if v > 0 else None
    s = str(raw).strip()
    if not s:
        return None
    try:
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        return datetime.datetime.fromisoformat(s).timestamp()
    except ValueError:
        return None


def _staging_kind_for_segment(seg: str) -> str | None:
    low = seg.lower()
    if low == "_incoming":
        return "incoming"
    if low.startswith((".去重隔离", "去重隔离")):
        return "dedup_quarantine"
    if low.startswith((".受限补源", "受限补源", ".受限源备份")):
        return "restricted_review"
    if low.startswith(("_quarantine", ".quarantine")):
        return "quarantine"
    if low.startswith("stall-dup-"):
        return "stall_dup"
    if low.startswith("."):
        return "other_non_formal"
    return None


@dataclass(frozen=True)
class PathInfo:
    rel_path: str
    is_formal: bool
    tier: int
    category: str
    work_dir: str
    tmdb_id: int | None
    has_canonical_se: bool
    has_fullwidth_punct: bool
    depth: int
    filename: str
    ext: str
    is_video: bool
    staging_kind: str | None


def classify_path(rel_path: str, *, cloud_root: str = "") -> PathInfo:
    """Classify a relative path into Formal Canonical / Formal Standard / Non-Formal Staging."""
    rp = norm_rel_path(rel_path, cloud_root=cloud_root)
    parts = [p for p in rp.split("/") if p]
    if not parts:
        return PathInfo(
            rel_path="",
            is_formal=False,
            tier=100,
            category="",
            work_dir="",
            tmdb_id=None,
            has_canonical_se=False,
            has_fullwidth_punct=False,
            depth=0,
            filename="",
            ext="",
            is_video=False,
            staging_kind="other_non_formal",
        )

    top = parts[0]
    filename = parts[-1]
    ext = filename.rsplit(".", 1)[1].lower() if "." in filename else ""
    is_video = ext in VIDEO_EXTS

    staging_kind: str | None = None
    for seg in parts[:-1] or parts:
        sk = _staging_kind_for_segment(seg)
        if sk is not None:
            staging_kind = sk
            break
    if staging_kind is None and top not in FORMAL_CATEGORIES:
        staging_kind = _staging_kind_for_segment(top) or "other_non_formal"

    is_formal = (top in FORMAL_CATEGORIES) and (staging_kind is None)
    category = top if is_formal else ""
    work_dir = f"{parts[0]}/{parts[1]}" if is_formal and len(parts) >= 2 else (parts[0] if is_formal else "")

    tmdb_id: int | None = None
    for seg in parts:
        m = _TMDB_ID_RE.search(seg)
        if m:
            try:
                tmdb_id = int(m.group(1))
                break
            except ValueError:
                pass

    has_canonical_se = bool(_CANONICAL_SE_RE.search(filename))
    has_year = bool(_YEAR_RE.search(filename) or (len(parts) >= 2 and _YEAR_RE.search(parts[1])))
    has_fullwidth = bool(_FULLWIDTH_PUNCT_RE.search(filename))

    if not is_formal:
        tier = 100
    else:
        if category == "电影":
            if tmdb_id is not None and has_year:
                tier = 300
            elif tmdb_id is not None:
                tier = 250
            else:
                tier = 200
        else:
            if tmdb_id is not None and has_canonical_se:
                tier = 300
            elif tmdb_id is not None or has_canonical_se:
                tier = 250
            else:
                tier = 200

    return PathInfo(
        rel_path=rp,
        is_formal=is_formal,
        tier=tier,
        category=category,
        work_dir=work_dir,
        tmdb_id=tmdb_id,
        has_canonical_se=has_canonical_se,
        has_fullwidth_punct=has_fullwidth,
        depth=len(parts),
        filename=filename,
        ext=ext,
        is_video=is_video,
        staging_kind=staging_kind,
    )


def extract_file_fingerprint(item: dict[str, Any]) -> tuple[str, int]:
    """Extract normalized `(content_hash, size)` from a 139 / OpenList file record."""
    raw_hash = (
        item.get("contentHash")
        or item.get("content_hash")
        or item.get("sha256")
        or item.get("md5")
        or item.get("digest")
        or ""
    )
    if not raw_hash and isinstance(item.get("hash_info"), dict):
        hi = item["hash_info"]
        raw_hash = hi.get("sha256") or hi.get("md5") or hi.get("sha1") or ""
    h = str(raw_hash or "").strip().lower()
    try:
        sz = int(item.get("size") or 0)
    except (TypeError, ValueError):
        sz = 0
    return h, sz


def keep_priority_key(item: dict[str, Any], info: PathInfo) -> tuple[Any, ...]:
    """Theater-specific retention priority key (higher value wins).

    Replaces naive "keep newest" with:
      1. Formal Canonical (300) > Formal Tagged (250) > Formal Standard (200) > Non-Formal Staging (100)
      2. Has {tmdb-xxx} directory tag
      3. Canonical SxxExx filename
      4. Clean ASCII punctuation over full-width CJK parentheses
      5. Shallower directory depth (avoids keeping nested retry/backup subfolders)
      6. Shorter cleaner filename
      7. Older established timestamp (avoids churn & preserves player watch progress)
      8. Lexicographically smaller path (deterministic tie-breaker)
    """
    ts = parse_iso_ts(item.get("updatedAt") or item.get("createdAt") or item.get("modified"))
    # Prefer older established copies (smaller ts -> larger -ts); unknown ts loses to known ts
    age_score = -ts if ts is not None else float("-inf")
    return (
        info.tier,
        1 if info.tmdb_id is not None else 0,
        1 if info.has_canonical_se else 0,
        0 if info.has_fullwidth_punct else 1,
        -info.depth,
        -len(info.filename),
        age_score,
        # Invert path string comparison via tuple of negated codepoints? Keep simple separate tie-break in sort!
    )


def _rank_files_for_keep(entries: list[tuple[dict[str, Any], PathInfo]]) -> list[tuple[dict[str, Any], PathInfo]]:
    # Sort ascending by rel_path first (stable), then descending by keep_priority_key
    pre = sorted(entries, key=lambda pair: pair[1].rel_path)
    return sorted(pre, key=lambda pair: keep_priority_key(pair[0], pair[1]), reverse=True)


def _same_formal_work(a: PathInfo, b: PathInfo) -> bool:
    if not (a.is_formal and b.is_formal):
        return False
    if a.work_dir and b.work_dir and a.work_dir == b.work_dir:
        return True
    if a.tmdb_id is not None and b.tmdb_id is not None and a.tmdb_id == b.tmdb_id and a.category == b.category:
        return True
    return False


def _serialize_item(item: dict[str, Any], info: PathInfo) -> dict[str, Any]:
    return {
        "fileId": str(item.get("fileId") or item.get("id") or ""),
        "parentFileId": str(item.get("parentFileId") or ""),
        "path": info.rel_path,
        "name": info.filename,
        "size": int(item.get("size") or 0),
        "contentHash": extract_file_fingerprint(item)[0],
        "updatedAt": item.get("updatedAt") or item.get("modified"),
        "tier": info.tier,
        "is_formal": info.is_formal,
        "category": info.category,
        "work_dir": info.work_dir,
        "tmdb_id": info.tmdb_id,
        "staging_kind": info.staging_kind,
        "is_video": info.is_video,
    }


def plan_hash_dedup(
    files: list[dict[str, Any]],
    *,
    cloud_root: str = "",
    include_non_video: bool = False,
) -> dict[str, Any]:
    """Layer 1 + Layer 2: Group all files by `(contentHash, size)` and classify safe deletes vs conflicts."""
    by_fp: dict[tuple[str, int], list[tuple[dict[str, Any], PathInfo]]] = defaultdict(list)
    skipped_no_hash = 0

    for item in files:
        h, sz = extract_file_fingerprint(item)
        if not h or sz <= 0:
            skipped_no_hash += 1
            continue
        info = classify_path(str(item.get("path") or ""), cloud_root=cloud_root)
        if not info.rel_path:
            continue
        by_fp[(h, sz)].append((item, info))

    auto_delete: list[dict[str, Any]] = []
    conflicts: list[dict[str, Any]] = []
    non_video_groups: list[dict[str, Any]] = []
    video_groups: list[dict[str, Any]] = []

    sorted_groups = sorted(
        ((fp, grp) for fp, grp in by_fp.items() if len(grp) > 1),
        key=lambda kv: kv[0][1] * (len(kv[1]) - 1),
        reverse=True,
    )

    for (h, sz), grp in sorted_groups:
        has_video = any(info.is_video for _, info in grp)
        ranked = _rank_files_for_keep(grp)
        keeper_raw, keeper_info = ranked[0]
        keeper_ser = _serialize_item(keeper_raw, keeper_info)

        if not has_video and not include_non_video:
            non_video_groups.append({
                "contentHash": h,
                "size": sz,
                "copies": len(ranked),
                "reclaimable_bytes": sz * (len(ranked) - 1),
                "keeper": keeper_ser,
                "others": [_serialize_item(it, inf) for it, inf in ranked[1:]],
            })
            continue

        group_auto: list[dict[str, Any]] = []
        group_conflict: list[dict[str, Any]] = []

        for other_raw, other_info in ranked[1:]:
            other_ser = _serialize_item(other_raw, other_info)
            if keeper_info.is_formal and not other_info.is_formal:
                rec = {
                    **other_ser,
                    "action": "auto_delete",
                    "reason": "formal_copy_exists",
                    "keeper_path": keeper_info.rel_path,
                    "keeper_fileId": keeper_ser["fileId"],
                }
                group_auto.append(rec)
                auto_delete.append(rec)
            elif not keeper_info.is_formal and not other_info.is_formal:
                rec = {
                    **other_ser,
                    "action": "auto_delete",
                    "reason": "intra_staging_duplicate",
                    "keeper_path": keeper_info.rel_path,
                    "keeper_fileId": keeper_ser["fileId"],
                }
                group_auto.append(rec)
                auto_delete.append(rec)
            elif _same_formal_work(keeper_info, other_info):
                rec = {
                    **other_ser,
                    "action": "auto_delete",
                    "reason": "same_work_exact_hash",
                    "keeper_path": keeper_info.rel_path,
                    "keeper_fileId": keeper_ser["fileId"],
                }
                group_auto.append(rec)
                auto_delete.append(rec)
            else:
                # CONFLICT PROTECTION RED LINE: different formal directories / different TMDB IDs
                rec = {
                    **other_ser,
                    "action": "conflict_review",
                    "reason": "cross_formal_dir_conflict",
                    "keeper_path": keeper_info.rel_path,
                    "keeper_fileId": keeper_ser["fileId"],
                    "keeper_tmdb_id": keeper_info.tmdb_id,
                }
                group_conflict.append(rec)

        if group_conflict:
            conflicts.append({
                "contentHash": h,
                "size": sz,
                "copies": len(ranked),
                "reclaimable_bytes": sz * len(group_conflict),
                "keeper_candidate": keeper_ser,
                "conflicting_items": group_conflict,
                "all_items": [_serialize_item(it, inf) for it, inf in ranked],
            })

        video_groups.append({
            "contentHash": h,
            "size": sz,
            "copies": len(ranked),
            "reclaimable_bytes": sz * (len(ranked) - 1),
            "keeper": keeper_ser,
            "auto_delete": group_auto,
            "conflicts": group_conflict,
        })

    return {
        "schema": SCHEMA_VERSION,
        "total_files_scanned": len(files),
        "skipped_no_hash": skipped_no_hash,
        "duplicate_group_count": len(video_groups) + len(non_video_groups),
        "video_duplicate_group_count": len(video_groups),
        "non_video_duplicate_group_count": len(non_video_groups),
        "auto_delete_count": len(auto_delete),
        "auto_delete_bytes": sum(int(x["size"]) for x in auto_delete),
        "conflict_group_count": len(conflicts),
        "conflict_bytes": sum(int(x["reclaimable_bytes"]) for x in conflicts),
        "total_reclaimable_bytes": (
            sum(int(g["reclaimable_bytes"]) for g in video_groups)
            + sum(int(g["reclaimable_bytes"]) for g in non_video_groups)
        ),
        "video_groups": video_groups,
        "non_video_groups": non_video_groups,
        "auto_delete": auto_delete,
        "conflicts": conflicts,
    }


def _staging_unit_key(rel_path: str) -> tuple[str, str] | None:
    """Map a non-formal path to `(unit_path, staging_kind)` or None if formal / container root itself."""
    parts = [p for p in rel_path.split("/") if p]
    if not parts:
        return None
    top = parts[0]
    if top in FORMAL_CATEGORIES:
        return None
    sk = _staging_kind_for_segment(top) or "other_non_formal"
    if top in STAGING_CONTAINER_ROOTS:
        if len(parts) < 2:
            return None  # container root itself (e.g. `_incoming`) is never a deletable unit
        return f"{parts[0]}/{parts[1]}", sk
    return top, sk


def plan_cloud_staging_gc(
    files: list[dict[str, Any]],
    dirs: list[dict[str, Any]],
    *,
    cloud_root: str = "",
    now_ts: float | None = None,
    ttl_days: float = 7.0,
    active_job_ids: set[str] | frozenset[str] | list[str] = (),
    active_task_savepaths: set[str] | frozenset[str] | list[str] = (),
    pipeline_lock_busy: bool = False,
    protect_restricted_review: bool = True,
    already_deleted_fids: set[str] | frozenset[str] = frozenset(),
) -> dict[str, Any]:
    """Layer 3: Plan automatic cloud staging/quarantine directory TTL GC & empty-dir reclamation."""
    now = float(now_ts if now_ts is not None else time.time())
    active_jobs = {str(x).strip() for x in active_job_ids if str(x).strip()}
    active_saves = [norm_rel_path(str(x), cloud_root=cloud_root) for x in active_task_savepaths if str(x).strip()]
    active_saves = [x for x in active_saves if x]
    del_fids = {str(x) for x in already_deleted_fids if str(x)}

    # Build formal hash index
    formal_fps: set[tuple[str, int]] = set()
    dir_by_path: dict[str, dict[str, Any]] = {}
    for d in dirs:
        rp = norm_rel_path(str(d.get("path") or ""), cloud_root=cloud_root)
        if rp:
            dir_by_path[rp] = {**d, "path": rp}

    unit_files: dict[str, list[dict[str, Any]]] = defaultdict(list)
    unit_dirs: dict[str, list[dict[str, Any]]] = defaultdict(list)
    unit_kinds: dict[str, str] = {}

    for item in files:
        rp = norm_rel_path(str(item.get("path") or ""), cloud_root=cloud_root)
        if not rp:
            continue
        info = classify_path(rp)
        h, sz = extract_file_fingerprint(item)
        if info.is_formal:
            if h and sz > 0:
                formal_fps.add((h, sz))
            continue
        uk = _staging_unit_key(rp)
        if uk is None:
            continue
        upath, sk = uk
        unit_kinds[upath] = sk
        unit_files[upath].append({
            **item,
            "path": rp,
            "fileId": str(item.get("fileId") or item.get("id") or ""),
            "size": sz,
            "contentHash": h,
        })

    for rp, drec in dir_by_path.items():
        uk = _staging_unit_key(rp)
        if uk is None:
            continue
        upath, sk = uk
        unit_kinds[upath] = sk
        unit_dirs[upath].append(drec)

    auto_delete_units: list[dict[str, Any]] = []
    protected_review_units: list[dict[str, Any]] = []
    skipped_active_units: list[dict[str, Any]] = []
    within_ttl_units: list[dict[str, Any]] = []
    empty_staging_subdirs: list[dict[str, Any]] = []

    all_units = sorted(set(unit_kinds.keys()))
    for upath in all_units:
        sk = unit_kinds[upath]
        ufiles = unit_files.get(upath, [])
        udirs = unit_dirs.get(upath, [])
        unit_leaf = upath.rsplit("/", 1)[-1]
        unit_dir_rec = dir_by_path.get(upath)
        unit_fid = str((unit_dir_rec or {}).get("fileId") or (unit_dir_rec or {}).get("id") or "")
        if not unit_fid and len(ufiles) == 1 and ufiles[0]["path"] == upath:
            unit_fid = ufiles[0]["fileId"]

        timestamps = []
        for x in ufiles:
            t = parse_iso_ts(x.get("updatedAt") or x.get("createdAt") or x.get("modified"))
            if t is not None:
                timestamps.append(t)
        for x in udirs:
            t = parse_iso_ts(x.get("updatedAt") or x.get("createdAt") or x.get("modified"))
            if t is not None:
                timestamps.append(t)
        latest_ts = max(timestamps) if timestamps else now
        age_days = round(max(0.0, (now - latest_ts) / 86400.0), 2)

        remaining = [f for f in ufiles if f["fileId"] not in del_fids]
        uncovered = [f for f in remaining if not (f["contentHash"] and (f["contentHash"], f["size"]) in formal_fps)]
        total_bytes = sum(int(f["size"]) for f in ufiles)
        remaining_bytes = sum(int(f["size"]) for f in remaining)

        # Active check
        is_active = (
            unit_leaf in active_jobs
            or any(sp == upath or sp.startswith(upath + "/") or upath.startswith(sp + "/") for sp in active_saves)
            or (pipeline_lock_busy and age_days < 1.0)
        )

        unit_summary = {
            "unit_path": upath,
            "fileId": unit_fid,
            "staging_kind": sk,
            "age_days": age_days,
            "total_files": len(ufiles),
            "remaining_files": len(remaining),
            "uncovered_files": len(uncovered),
            "total_bytes": total_bytes,
            "remaining_bytes": remaining_bytes,
            "file_ids": [f["fileId"] for f in remaining if f["fileId"]],
        }

        if is_active:
            skipped_active_units.append({**unit_summary, "action": "skip_active", "reason": "active_job_or_task"})
            continue

        if len(uncovered) == 0:
            auto_delete_units.append({
                **unit_summary,
                "action": "auto_delete_unit",
                "reason": "all_files_covered_by_formal_or_empty",
            })
            continue

        if age_days >= float(ttl_days):
            if sk == "restricted_review" and protect_restricted_review:
                protected_review_units.append({
                    **unit_summary,
                    "action": "review_protected_staging",
                    "reason": "restricted_review_unique_files_protected",
                })
            else:
                auto_delete_units.append({
                    **unit_summary,
                    "action": "auto_delete_unit",
                    "reason": f"staging_ttl_expired:{age_days}d>={ttl_days}d",
                })
        else:
            within_ttl_units.append({
                **unit_summary,
                "action": "keep_within_ttl",
                "reason": f"within_ttl:{age_days}d<{ttl_days}d",
            })

        # For retained units (protected or within_ttl), detect subdirs that become 100% empty after Layer 1/2 deletes
        surviving_paths = [f["path"] for f in remaining]
        for drec in sorted(udirs, key=lambda x: x["path"].count("/"), reverse=True):
            dp = drec["path"]
            if dp == upath:
                continue
            has_survivor = any(sp.startswith(dp + "/") for sp in surviving_paths)
            if not has_survivor:
                empty_staging_subdirs.append({
                    "path": dp,
                    "fileId": str(drec.get("fileId") or drec.get("id") or ""),
                    "unit_path": upath,
                    "reason": "empty_after_dedup",
                })

    return {
        "schema": SCHEMA_VERSION,
        "ttl_days": float(ttl_days),
        "protect_restricted_review": bool(protect_restricted_review),
        "auto_delete_unit_count": len(auto_delete_units),
        "auto_delete_unit_bytes": sum(int(u["remaining_bytes"]) for u in auto_delete_units),
        "protected_review_unit_count": len(protected_review_units),
        "protected_review_unit_bytes": sum(int(u["remaining_bytes"]) for u in protected_review_units),
        "within_ttl_unit_count": len(within_ttl_units),
        "skipped_active_unit_count": len(skipped_active_units),
        "empty_staging_subdir_count": len(empty_staging_subdirs),
        "auto_delete_units": auto_delete_units,
        "protected_review_units": protected_review_units,
        "within_ttl_units": within_ttl_units,
        "skipped_active_units": skipped_active_units,
        "empty_staging_subdirs": empty_staging_subdirs,
    }
