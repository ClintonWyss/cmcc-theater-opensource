#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ft_hash_dedup.py — 3-Layer Content-Hash Full-Tree Dedup & Cloud Staging TTL GC CLI.

Scans the entire CMCC 139 theater root via native 139 API (`contentHash` SHA-256 + `size`),
executes safe Layer 1/2/3 reclamation when `--apply` is given, and records any cross-TMDB
formal library conflicts to `_fill/hash_dedup_conflicts.json` without blind deletion.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import fcntl
import json
import os
import sqlite3
import sys
import threading
import time
from pathlib import Path
from typing import Any

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from lib.ft_hash_dedup import (  # noqa: E402
    norm_rel_path,
    plan_cloud_staging_gc,
    plan_hash_dedup,
)
from lib.ft_safety import (  # noqa: E402
    SharedLockBusy,
    WriterLockBusy,
    acquire_lock_file,
    mutation_lock,
    shared_lock_busy,
    shared_lock_path,
)

PROJ = Path(os.environ.get("FT_BASE_DIR") or SCRIPTS_DIR.parent)
STATE_DIR = Path(os.environ.get("FT_STATE_DIR") or (PROJ / "_fill"))
POLICY_PATH = PROJ / "ft_policy.json"
LEDGER_PATH = STATE_DIR / "relay_ledger.json"
CASX_DB_PATH = PROJ / "data" / "app.db"
REPORT_PATH = STATE_DIR / "hash_dedup_report.json"
CONFLICTS_PATH = STATE_DIR / "hash_dedup_conflicts.json"
LOCK_PATH = Path(shared_lock_path("ft_hash_dedup.lock", create=False))
PIPELINE_LOCK_PATH = Path(shared_lock_path("ft_relay_pipeline.lock", create=False))


def _default_cloud_root() -> str:
    raw = os.environ.get("FT_CLOUD_ROOT") or "/家庭影院"
    raw = "/" + raw.strip("/")
    return raw if raw.startswith("/139/") else "/139" + raw


def _atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _load_hash_dedup_policy(policy_path: Path = POLICY_PATH) -> dict[str, Any]:
    defaults: dict[str, Any] = {
        "enabled": True,
        "staging_ttl_days": 7.0,
        "protect_restricted_review": True,
        "include_non_video": False,
        "workers": 4,
    }
    if not policy_path.is_file():
        return defaults
    try:
        raw = json.loads(policy_path.read_text(encoding="utf-8"))
        sub = raw.get("hash_dedup") if isinstance(raw, dict) else None
        if isinstance(sub, dict):
            defaults.update(sub)
    except Exception:
        pass
    return defaults


def _active_relay_job_ids(ledger_path: Path = LEDGER_PATH) -> set[str]:
    active: set[str] = set()
    if not ledger_path.is_file():
        return active
    try:
        data = json.loads(ledger_path.read_text(encoding="utf-8"))
        for jid, job in (data.get("jobs") or {}).items():
            if str(job.get("state") or "") in (
                "OFFLINE_RUNNING", "DOWNLOADING", "SANITIZING", "UPLOADING", "VERIFYING",
            ):
                active.add(str(jid))
    except Exception:
        pass
    return active


def _active_casx_savepaths(db_path: Path = CASX_DB_PATH) -> set[str]:
    out: set[str] = set()
    if not db_path.is_file():
        return out
    try:
        with sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5) as conn:
            for (sp,) in conn.execute("SELECT savepath FROM tasks WHERE enabled=1"):
                if sp:
                    out.add(str(sp))
    except Exception:
        pass
    return out


def _pipeline_lock_busy() -> bool:
    try:
        return shared_lock_busy(PIPELINE_LOCK_PATH)
    except OSError:
        return False


def scan_139_full_tree(
    cloud_root: str | None = None,
    *,
    workers: int = 4,
) -> dict[str, Any]:
    """Recursively scan the full 139 theater root via native Cloud139Client (`contentHash` + `size`)."""
    from lib.ft_139_uploader import Cloud139Client

    root_vpath = cloud_root or _default_cloud_root()
    t0 = time.time()
    tls = threading.local()

    def _client() -> Cloud139Client:
        c = getattr(tls, "client", None)
        if c is None:
            c = Cloud139Client()
            tls.client = c
        return c

    root_fid = _client().resolve_path(root_vpath, create_missing=False)
    if not root_fid:
        raise RuntimeError(f"cloud_root_not_found:{root_vpath}")

    all_files: list[dict[str, Any]] = []
    all_dirs: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []
    lock = threading.Lock()

    def _scan_dir(fid: str, rel_path: str) -> list[tuple[str, str]]:
        c = _client()
        items: list[dict[str, Any]] = []
        for attempt in range(3):
            try:
                items = c.list_dir(fid)
                break
            except Exception as exc:
                if attempt == 2:
                    with lock:
                        errors.append({"path": rel_path, "error": f"{type(exc).__name__}: {exc}"})
                    return []
                time.sleep(0.5 * (attempt + 1))

        next_dirs: list[tuple[str, str]] = []
        local_dirs: list[dict[str, Any]] = []
        local_files: list[dict[str, Any]] = []
        for it in items:
            name = str(it.get("name") or "")
            it_fid = str(it.get("fileId") or "")
            child_rel = f"{rel_path}/{name}" if rel_path else name
            if it.get("type") == "folder":
                local_dirs.append({
                    "fileId": it_fid,
                    "parentFileId": fid,
                    "path": child_rel,
                    "name": name,
                    "createdAt": it.get("createdAt"),
                    "updatedAt": it.get("updatedAt"),
                })
                next_dirs.append((it_fid, child_rel))
            else:
                meta = it.get("mediaMetaInfo") or {}
                local_files.append({
                    "fileId": it_fid,
                    "parentFileId": fid,
                    "path": child_rel,
                    "dir": rel_path,
                    "name": name,
                    "ext": str(it.get("fileExtension") or "").lower(),
                    "category": it.get("category"),
                    "size": int(it.get("size") or 0),
                    "contentHash": str(it.get("contentHash") or "").lower(),
                    "contentHashAlgorithm": str(it.get("contentHashAlgorithm") or ""),
                    "createdAt": it.get("createdAt"),
                    "updatedAt": it.get("updatedAt"),
                    "duration": meta.get("duration"),
                    "width": meta.get("width"),
                    "height": meta.get("height"),
                })
        with lock:
            all_dirs.extend(local_dirs)
            all_files.extend(local_files)
        return next_dirs

    queue: list[tuple[str, str]] = [(root_fid, "")]
    max_w = max(1, min(6, int(workers or 4)))
    with concurrent.futures.ThreadPoolExecutor(max_workers=max_w) as ex:
        while queue:
            futs = [ex.submit(_scan_dir, fid, rp) for fid, rp in queue]
            queue = []
            for fut in concurrent.futures.as_completed(futs):
                queue.extend(fut.result())

    return {
        "scanned_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "elapsed_sec": round(time.time() - t0, 2),
        "cloud_root": root_vpath,
        "root_fid": root_fid,
        "total_dirs": len(all_dirs),
        "total_files": len(all_files),
        "errors": errors,
        "dirs": all_dirs,
        "files": all_files,
    }


def execute_reclamation(
    dedup_plan: dict[str, Any],
    gc_plan: dict[str, Any],
    *,
    apply: bool = False,
    resolve_delete_fids: list[str] | None = None,
    purge_units: list[str] | None = None,
    trash_fn=None,
) -> dict[str, Any]:
    """Execute safe Layer 1/2/3 file & staging directory trashing (dry-run unless apply=True)."""
    file_ids_to_trash: list[str] = []
    file_records: list[dict[str, Any]] = []
    seen_fids: set[str] = set()

    def _add_fid(fid: str, rec: dict[str, Any]) -> None:
        if fid and fid not in seen_fids:
            seen_fids.add(fid)
            file_ids_to_trash.append(fid)
            file_records.append(rec)

    # 1. Layer 1/2 safe duplicate files (never includes conflict_review!)
    for rec in dedup_plan.get("auto_delete") or []:
        _add_fid(str(rec.get("fileId") or ""), rec)

    # 2. Explicitly adjudicated conflict file IDs (must verify surviving formal keeper in same conflict group!)
    resolved_conflicts: list[dict[str, Any]] = []
    if resolve_delete_fids:
        req_set = {str(x).strip() for x in resolve_delete_fids if str(x).strip()}
        for cg in dedup_plan.get("conflicts") or []:
            all_items = cg.get("all_items") or []
            matches = [it for it in all_items if str(it.get("fileId") or "") in req_set]
            survivors = [it for it in all_items if str(it.get("fileId") or "") not in req_set and it.get("is_formal")]
            if matches and survivors:
                for m in matches:
                    rec = {**m, "action": "resolved_conflict_delete", "reason": "explicit_adjudication", "surviving_formal": survivors[0]["path"]}
                    _add_fid(str(m.get("fileId") or ""), rec)
                    resolved_conflicts.append(rec)

    # 3. Layer 3 whole-unit staging GC + explicitly approved non-active purge units + empty staging subdirs
    dir_ids_to_trash: list[str] = []
    dir_records: list[dict[str, Any]] = []
    seen_dids: set[str] = set()
    extra_unit_bytes = 0
    purged_unit_paths: set[str] = set()

    units_to_delete: list[dict[str, Any]] = list(gc_plan.get("auto_delete_units") or [])
    if purge_units:
        req_units = {norm_rel_path(u) for u in purge_units if str(u).strip()}
        for bucket in ("within_ttl_units", "protected_review_units"):
            for unit in gc_plan.get(bucket) or []:
                if unit.get("unit_path") in req_units:
                    units_to_delete.append({**unit, "action": "explicit_purge_unit", "reason": "explicit_operator_purge"})

    for unit in units_to_delete:
        purged_unit_paths.add(str(unit.get("unit_path") or ""))
        ufid = str(unit.get("fileId") or "")
        extra_unit_bytes += int(unit.get("remaining_bytes") or 0)
        if ufid and ufid not in seen_dids and ufid not in seen_fids:
            seen_dids.add(ufid)
            dir_ids_to_trash.append(ufid)
            dir_records.append(unit)
        elif not ufid:
            for fid in unit.get("file_ids") or []:
                _add_fid(str(fid), {"fileId": fid, "path": unit["unit_path"], "size": 0, "reason": unit["reason"]})

    for sub in gc_plan.get("empty_staging_subdirs") or []:
        if str(sub.get("unit_path") or "") in purged_unit_paths:
            continue
        sfid = str(sub.get("fileId") or "")
        if sfid and sfid not in seen_dids and sfid not in seen_fids:
            seen_dids.add(sfid)
            dir_ids_to_trash.append(sfid)
            dir_records.append(sub)

    reclaimed_bytes = sum(int(r.get("size") or 0) for r in file_records) + extra_unit_bytes

    trashed_files = 0
    trashed_dirs = 0
    if apply and (file_ids_to_trash or dir_ids_to_trash):
        if trash_fn is None:
            from lib.ft_139_uploader import Cloud139Client
            c139 = Cloud139Client()
            trash_fn = c139.trash_items
        lock_cm = mutation_lock(timeout=0)
        try:
            lock_cm.__enter__()
        except WriterLockBusy:
            raise
        try:
            for i in range(0, len(file_ids_to_trash), 50):
                batch = file_ids_to_trash[i:i + 50]
                trash_fn(batch)
                trashed_files += len(batch)
            for i in range(0, len(dir_ids_to_trash), 50):
                batch = dir_ids_to_trash[i:i + 50]
                trash_fn(batch)
                trashed_dirs += len(batch)
        finally:
            lock_cm.__exit__(None, None, None)

    return {
        "apply": bool(apply),
        "planned_file_deletes": len(file_ids_to_trash),
        "planned_dir_deletes": len(dir_ids_to_trash),
        "trashed_files": trashed_files,
        "trashed_dirs": trashed_dirs,
        "reclaimed_bytes": reclaimed_bytes,
        "resolved_conflicts": resolved_conflicts,
        "file_records": file_records,
        "dir_records": dir_records,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--dry-run", action="store_true", help="scan & plan only (default)")
    ap.add_argument("--apply", action="store_true", help="trash verified safe duplicates & expired staging units")
    ap.add_argument("--cloud-root", default=None, help="override cloud root (default FT_CLOUD_ROOT or /139/家庭影院)")
    ap.add_argument("--ttl-days", type=float, default=None, help="staging TTL in days (default from policy or 7)")
    ap.add_argument("--include-non-video", action="store_true", help="include non-video exact-hash duplicates")
    ap.add_argument("--no-protect-restricted-review", action="store_true", help="allow TTL GC on unique restricted-review files")
    ap.add_argument("--scan-json", default=None, help="reuse pre-captured full-tree scan JSON instead of live 139 scan")
    ap.add_argument("--resolve-delete-fid", action="append", default=[], help="explicitly adjudicated conflict fileId to trash")
    ap.add_argument("--purge-unit", action="append", default=[], help="explicitly approved non-active staging unit path to purge")
    ap.add_argument("--finding-rc", action="store_true", help="exit 2 when actionable items or conflicts exist")
    ap.add_argument("--json", action="store_true", help="print full JSON report")
    args = ap.parse_args(argv)

    do_apply = bool(args.apply and not args.dry_run)
    pol = _load_hash_dedup_policy()
    if not pol.get("enabled", True) and not args.scan_json:
        out = {"ok": True, "skipped": True, "reason": "hash_dedup_disabled_in_policy"}
        print(json.dumps(out, ensure_ascii=False, indent=2) if args.json else "[ft_hash_dedup] disabled in policy")
        return 0

    lock_cm = acquire_lock_file(LOCK_PATH, timeout=0)
    try:
        lock_cm.__enter__()
    except (SharedLockBusy, OSError):
        print("[ft_hash_dedup] busy (lock held), exiting 75", file=sys.stderr)
        return 75
    try:
        cloud_root = args.cloud_root or _default_cloud_root()
        if args.scan_json:
            scan = json.loads(Path(args.scan_json).read_text(encoding="utf-8"))
        else:
            scan = scan_139_full_tree(cloud_root, workers=int(pol.get("workers", 4)))

        if scan.get("errors"):
            # Fail-closed if tree scan had listing errors!
            err_report = {"ok": False, "reason": "scan_errors_fail_closed", "errors": scan["errors"]}
            if args.json:
                print(json.dumps(err_report, ensure_ascii=False, indent=2))
            else:
                print(f"[ft_hash_dedup] FAIL-CLOSED: {len(scan['errors'])} scan errors", file=sys.stderr)
            return 1

        ttl_days = float(args.ttl_days if args.ttl_days is not None else pol.get("staging_ttl_days", 7.0))
        protect_rr = bool(pol.get("protect_restricted_review", True)) and not args.no_protect_restricted_review
        include_nv = bool(args.include_non_video or pol.get("include_non_video", False))

        dedup_plan = plan_hash_dedup(
            scan.get("files") or [],
            cloud_root=cloud_root,
            include_non_video=include_nv,
        )
        auto_fids = {str(x.get("fileId") or "") for x in dedup_plan.get("auto_delete") or [] if x.get("fileId")}
        gc_plan = plan_cloud_staging_gc(
            scan.get("files") or [],
            scan.get("dirs") or [],
            cloud_root=cloud_root,
            ttl_days=ttl_days,
            active_job_ids=_active_relay_job_ids(),
            active_task_savepaths=_active_casx_savepaths(),
            pipeline_lock_busy=_pipeline_lock_busy(),
            protect_restricted_review=protect_rr,
            already_deleted_fids=auto_fids,
        )
        try:
            exec_res = execute_reclamation(
                dedup_plan,
                gc_plan,
                apply=do_apply,
                resolve_delete_fids=args.resolve_delete_fid,
                purge_units=args.purge_unit,
            )
        except WriterLockBusy:
            print("[ft_hash_dedup] writer lock busy, exiting 75", file=sys.stderr)
            return 75

        report = {
            "ok": True,
            "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "apply": do_apply,
            "cloud_root": cloud_root,
            "scan_summary": {
                "total_dirs": scan.get("total_dirs", len(scan.get("dirs") or [])),
                "total_files": scan.get("total_files", len(scan.get("files") or [])),
                "elapsed_sec": scan.get("elapsed_sec", 0.0),
            },
            "dedup": dedup_plan,
            "staging_gc": gc_plan,
            "execution": exec_res,
        }
        try:
            _atomic_write_json(REPORT_PATH, report)
            _atomic_write_json(CONFLICTS_PATH, {
                "generated_at": report["generated_at"],
                "conflict_count": dedup_plan["conflict_group_count"],
                "conflicts": dedup_plan["conflicts"],
                "protected_staging_review": gc_plan["protected_review_units"],
            })
        except OSError:
            pass

        if args.json:
            print(json.dumps(report, ensure_ascii=False, indent=2))
        else:
            print(
                f"[ft_hash_dedup] apply={do_apply} files={report['scan_summary']['total_files']} "
                f"dup_groups={dedup_plan['video_duplicate_group_count']} "
                f"auto_del_files={exec_res['planned_file_deletes']} auto_del_dirs={exec_res['planned_dir_deletes']} "
                f"conflicts={dedup_plan['conflict_group_count']} "
                f"protected_staging={gc_plan['protected_review_unit_count']} "
                f"reclaim_gib={exec_res['reclaimed_bytes'] / (1024**3):.2f}"
            )

        has_findings = bool(
            dedup_plan["conflict_group_count"] > 0
            or (not do_apply and (exec_res["planned_file_deletes"] > 0 or exec_res["planned_dir_deletes"] > 0))
        )
        return 2 if (args.finding_rc and has_findings) else 0
    finally:
        try:
            lock_cm.__exit__(None, None, None)
        except OSError:
            pass


if __name__ == "__main__":
    raise SystemExit(main())
