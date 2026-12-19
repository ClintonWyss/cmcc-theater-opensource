#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ft_transit_gc.py — 独立中转目录孤儿残缺文件定时回收器（Phase 2 防坑约束 1）.

严格安全红线:
- 仅允许扫描清理 ${FT_TRANSIT_DIR} 下 mtime 超过阈值（默认 24h）且非活跃运行中的孤儿文件/目录；
- 严禁触碰 OpenList data/temp 或任何其他目录，杜绝误伤其他并发复制任务。
"""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import shutil
import sys
import time
from pathlib import Path

PROJ = Path(os.environ.get("FT_BASE_DIR") or Path(__file__).resolve().parents[1])
ALLOWED_GC_ROOT = Path(os.environ.get("FT_TRANSIT_DIR") or (PROJ / "runtime" / "_ft_transit"))
LEDGER_PATH = PROJ / "_fill/relay_ledger.json"
PIPELINE_LOCK = Path("/tmp/ft_relay_pipeline.lock")
FORBIDDEN_SEGMENTS = ("openlist", "data/temp", "strm", "dav-data")


def _assert_safe_target(target: Path, root: Path) -> None:
    root_res = root.resolve()
    if root_res != ALLOWED_GC_ROOT.resolve():
        raise PermissionError(f"gc_root_forbidden:{root_res}")
    t_res = target.resolve()
    t_str = str(t_res)
    for bad in FORBIDDEN_SEGMENTS:
        if bad in t_str:
            raise PermissionError(f"gc_path_forbidden_segment:{bad}")
    if t_res == root_res or root_res not in t_res.parents:
        raise PermissionError(f"gc_path_escapes_root:{t_res}")


def _tree_stats(entry: Path) -> tuple[float, int]:
    """Return (latest_mtime, total_bytes) across entry and all descendants."""
    try:
        st = entry.lstat()
    except OSError:
        return time.time(), 0
    latest = float(st.st_mtime)
    total = int(st.st_size) if entry.is_file() or entry.is_symlink() else 0
    if entry.is_dir() and not entry.is_symlink():
        for dp, _dns, fns in os.walk(entry):
            try:
                latest = max(latest, float(os.lstat(dp).st_mtime))
            except OSError:
                pass
            for fn in fns:
                fp = os.path.join(dp, fn)
                try:
                    fst = os.lstat(fp)
                    latest = max(latest, float(fst.st_mtime))
                    total += int(fst.st_size)
                except OSError:
                    pass
    return latest, total


def _active_job_ids(ledger_path: Path = LEDGER_PATH) -> set[str]:
    active: set[str] = set()
    if not ledger_path.is_file():
        return active
    try:
        d = json.loads(ledger_path.read_text(encoding="utf-8"))
        for jid, job in (d.get("jobs") or {}).items():
            if str(job.get("state") or "") in ("OFFLINE_RUNNING", "DOWNLOADING", "SANITIZING", "UPLOADING", "VERIFYING"):
                active.add(str(jid))
    except Exception:
        # Fail-closed: if ledger unreadable, treat lock-held run as protecting all
        pass
    return active


def _terminal_job_ids(ledger_path: Path = LEDGER_PATH) -> dict[str, str]:
    term: dict[str, str] = {}
    if not ledger_path.is_file():
        return term
    try:
        d = json.loads(ledger_path.read_text(encoding="utf-8"))
        for jid, job in (d.get("jobs") or {}).items():
            st = str(job.get("state") or "")
            if st in ("FAILED", "PUBLISHED", "DONE", "COMPLETED", "CANCELLED"):
                term[str(jid)] = st
    except Exception:
        pass
    return term


def _pipeline_lock_busy() -> bool:
    if not PIPELINE_LOCK.exists():
        return False
    fd = os.open(str(PIPELINE_LOCK), os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    except BlockingIOError:
        return True
    finally:
        os.close(fd)


def scan_and_clean(
    *,
    root: Path = ALLOWED_GC_ROOT,
    max_age_hours: float = 24.0,
    apply: bool = False,
    now_ts: float | None = None,
    ledger_path: Path = LEDGER_PATH,
    allow_custom_root_for_test: bool = False,
) -> dict:
    now = float(now_ts if now_ts is not None else time.time())
    cutoff = now - max(0.0, float(max_age_hours)) * 3600.0
    root_res = root.resolve()
    if not allow_custom_root_for_test and root_res != ALLOWED_GC_ROOT.resolve():
        raise PermissionError(f"gc_root_must_be_ft_transit:{root_res}")
    for bad in FORBIDDEN_SEGMENTS:
        if bad in str(root_res):
            raise PermissionError(f"gc_forbidden_root:{bad}")

    if not root_res.is_dir():
        return {"ok": True, "root": str(root_res), "apply": apply, "candidates": [], "deleted": [], "reclaimed_bytes": 0}

    active_ids = _active_job_ids(ledger_path)
    terminal_ids = _terminal_job_ids(ledger_path)
    lock_busy = _pipeline_lock_busy()
    candidates = []
    deleted = []
    skipped_active = []
    reclaimed = 0

    for entry in sorted(root_res.iterdir()):
        if not allow_custom_root_for_test:
            _assert_safe_target(entry, root_res)
        latest_mtime, nbytes = _tree_stats(entry)
        age_h = round(max(0.0, (now - latest_mtime) / 3600.0), 2)
        if entry.name in active_ids or (lock_busy and age_h < max_age_hours * 2):
            skipped_active.append({"name": entry.name, "age_h": age_h, "bytes": nbytes})
            continue
        term_state = terminal_ids.get(entry.name) if not lock_busy else None
        if latest_mtime < cutoff or term_state:
            rec = {
                "name": entry.name,
                "path": str(entry),
                "age_h": age_h,
                "bytes": nbytes,
                "reason": f"terminal_state:{term_state}" if (term_state and latest_mtime >= cutoff) else "expired_age",
            }
            candidates.append(rec)
            if apply:
                if entry.is_dir() and not entry.is_symlink():
                    shutil.rmtree(entry)
                else:
                    entry.unlink(missing_ok=True)
                deleted.append(rec)
                reclaimed += nbytes

    return {
        "ok": True,
        "root": str(root_res),
        "apply": apply,
        "max_age_hours": max_age_hours,
        "lock_busy": lock_busy,
        "skipped_active": skipped_active,
        "candidates": candidates,
        "deleted": deleted,
        "reclaimed_bytes": reclaimed,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--dry-run", action="store_true", help="dry-run only (default)")
    ap.add_argument("--apply", action="store_true", help="actually delete expired orphan files inside FT_TRANSIT_DIR")
    ap.add_argument("--max-age-hours", type=float, default=24.0)
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    do_apply = bool(args.apply and not args.dry_run)
    res = scan_and_clean(max_age_hours=args.max_age_hours, apply=do_apply)
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print(
            f"[ft_transit_gc] root={res['root']} apply={do_apply} "
            f"candidates={len(res['candidates'])} deleted={len(res['deleted'])} "
            f"reclaimed_mb={res['reclaimed_bytes'] / (1024**2):.2f}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
