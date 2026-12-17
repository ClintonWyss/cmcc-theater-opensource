#!/usr/bin/env python3
"""Detect and optionally repair missing STRMs for successful recent transfers.

Default is --dry: read-only metadata/cloud listing, plus local diagnostic state.
--apply can refresh the existing cache and regenerate STRMs once; it never
transfers, renames, deletes cloud files, invokes a normalizer or sends messages.
"""
import argparse
import datetime
import inspect
import json
import os
from pathlib import Path, PurePosixPath
import sqlite3
import subprocess
import sys
import time
import urllib.request
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from lib.ft_common import PROJ, DB_PATH, VIDEO_EXTS, CasxClient, OpenListClient, atomic_write_json
from lib.ft_guards import norm_lib_path, refresh_lsdir_and_wait
from lib.ft_safety import morning_pipeline_busy, mutation_lock
from casx_maintain import refresh_cache, generate_strm

STATE = os.path.join(PROJ, "_fill", "strm_recover.json")
GRACE_SECONDS = 300
MAX_DIRECTORIES = 4
CHECK_BUDGET_SECONDS = 20
MIN_BACKOFF = 15 * 60
MAX_BACKOFF = 2 * 3600
LOCAL_TZ = ZoneInfo("Asia/Shanghai")


class ReadOnlyOpenListClient(OpenListClient):
    """Use an existing token only; 401 is unknown, not a 45s login retry.

    The generic client can reauthenticate with its own timeout. Recovery must
    keep the entire live-confirmation phase inside its 20-second budget.
    """
    def request(self, method, path, payload=None, timeout=20, **kwargs):
        if method != "POST" or path != "/api/fs/list" or not self._token:
            raise RuntimeError("bounded read-only listing requires an existing token")
        request = urllib.request.Request(self.base + path,
            data=json.dumps(payload).encode("utf-8"), method="POST",
            headers={"Content-Type":"application/json", "Authorization":self._token})
        with urllib.request.urlopen(request, timeout=max(.1, timeout)) as response:
            return json.load(response)


def read_state():
    try:
        with open(STATE, encoding="utf-8") as f:
            state = json.load(f)
        if not isinstance(state, dict):
            raise ValueError("state must be an object")
        return state, None
    except FileNotFoundError:
        return {}, None
    except (OSError, ValueError) as e:
        return {}, type(e).__name__


def transfer_time(value):
    try:
        dt = datetime.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=LOCAL_TZ)
        return dt.timestamp()
    except (TypeError, ValueError):
        return None


def target_paths(savepath, relative_dir, target_name):
    """No traversal, another project root, or ambiguous absolute child paths."""
    savepath = str(savepath or "").rstrip("/")
    if savepath.startswith("/139/"):
        savepath = savepath[4:]
    if not savepath.startswith("/家庭影院/"):
        raise ValueError("outside project savepath")
    name = str(target_name or "")
    relative = str(relative_dir or "").strip("/")
    if not name or name in (".", "..") or "/" in name or "\\" in name:
        raise ValueError("target_name is not a filename")
    pieces = savepath.split("/") + relative.split("/")
    if ".." in pieces or "." in pieces or "\\" in relative:
        raise ValueError("unsafe relative directory")
    if relative.startswith("家庭影院/") or relative.startswith("139/"):
        raise ValueError("relative_dir is an absolute cloud path")
    cloud = PurePosixPath(savepath) / relative / name
    if not str(cloud).startswith("/家庭影院/"):
        raise ValueError("outside cloud root")
    suffix = cloud.suffix.lower()
    if suffix not in VIDEO_EXTS:
        return None
    rel = cloud.relative_to("/家庭影院").with_suffix(".strm")
    root = Path(PROJ) / "strm"
    local = root.joinpath(*rel.parts)
    if not local.resolve().is_relative_to(root.resolve()):
        raise ValueError("local STRM escapes project root")
    return {"cloud_path": "/139" + str(cloud), "local_path": str(local),
            "strm": str(rel), "filename": name}


def recent_successes(now):
    # CASX stores these timestamp fields in local Asia/Shanghai wall time.
    cutoff = datetime.datetime.fromtimestamp(now - 86400, LOCAL_TZ).strftime("%F %T")
    with sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=5) as c:
        c.execute("PRAGMA query_only=ON")
        c.row_factory = sqlite3.Row
        rows = c.execute("""
            SELECT f.id, f.target_name, f.relative_dir, f.created_at,
                   t.id task_id, t.savepath
            FROM task_execution_files f
            JOIN task_executions e ON e.id=f.task_execution_id
            JOIN tasks t ON t.id=e.task_id
            WHERE f.status='success' AND f.created_at >= ?
            ORDER BY f.created_at DESC, f.id DESC
        """, (cutoff,)).fetchall()
    return [dict(r) for r in rows]


def live_listing(client, directory, deadline):
    """One counted directory may need pages, all inside the same 20s budget."""
    if not directory.startswith("/139/家庭影院/"):
        raise ValueError("listing outside project")
    found = {}
    page = 1
    received = 0
    total = None
    while total is None or received < total:
        remaining = deadline - time.monotonic()
        if remaining <= .1:
            raise TimeoutError("listing budget exhausted")
        response = client.fs_list(directory, page=page, per_page=5000,
                                  refresh=(page == 1), timeout=remaining)
        if not isinstance(response, dict) or response.get("code") != 200:
            msg = str((response or {}).get("message") or "").lower() if isinstance(response, dict) else ""
            if page == 1 and "object not found" in msg:
                parent, _, leaf = directory.rstrip("/").rpartition("/")
                rem2 = deadline - time.monotonic()
                if parent.startswith("/139/家庭影院") and leaf and rem2 > 0.5:
                    presp = client.fs_list(parent, page=1, per_page=5000, refresh=True, timeout=rem2)
                    if isinstance(presp, dict) and presp.get("code") == 200:
                        pitems = ((presp.get("data") or {}).get("content")) or []
                        if not any(str(x.get("name") or "") == leaf for x in pitems if isinstance(x, dict)):
                            return {}
            raise RuntimeError("live listing failed")
        data = response.get("data")
        if not isinstance(data, dict):
            raise ValueError("missing listing body")
        items = data.get("content")
        if items is None:
            items = []
        if not isinstance(items, list):
            raise ValueError("invalid listing items")
        total = int(data.get("total") if data.get("total") is not None else len(items))
        if total < 0 or (not items and received < total):
            raise ValueError("incomplete listing")
        for item in items:
            if not isinstance(item, dict):
                raise ValueError("invalid listing entry")
            if not item.get("is_dir"):
                found[str(item.get("name") or "")] = item
        received += len(items)
        if received >= total:
            break
        page += 1
    return found


def inspect_recent(now=None):
    now = time.time() if now is None else now
    deadline = time.monotonic() + CHECK_BUDGET_SECONDS
    report = {"checked_at": now, "complete": True, "recent_success_count": 0,
              "grace_count": 0, "non_video_count": 0, "present_count": 0,
              "excluded_hidden_count": 0,
              "cloud_absent_count": 0, "directories_checked": 0,
              "missing": [], "unknown": []}
    try:
        rows = recent_successes(now)
    except Exception as e:
        report.update(complete=False, reason="db_read:" + type(e).__name__)
        report["unknown"].append({"reason": report["reason"]})
        return report
    report["recent_success_count"] = len(rows)
    candidates = {}
    for row in rows:
        when = transfer_time(row.get("created_at"))
        if when is None or when > now:
            report["unknown"].append({"task_id": row.get("task_id"), "reason": "invalid_transfer_timestamp"})
            continue
        if now - when < GRACE_SECONDS:
            report["grace_count"] += 1
            continue
        try:
            target = target_paths(row.get("savepath"), row.get("relative_dir"), row.get("target_name"))
        except ValueError as e:
            report["unknown"].append({"task_id": row.get("task_id"), "reason": str(e)})
            continue
        if target is None:
            report["non_video_count"] += 1
            continue
        # The publisher skips dot directories and dot files at every depth.
        # Private staging transfers therefore cannot require public references
        # or trigger regeneration of the production library.
        if any(part.startswith(".") for part in PurePosixPath(target["strm"]).parts):
            report["excluded_hidden_count"] += 1
            continue
        target.update(task_id=row.get("task_id"), transferred_at=when)
        if Path(target["local_path"]).is_file():
            report["present_count"] += 1
            continue
        candidates.setdefault(target["cloud_path"], target)
    directories = {}
    for target in candidates.values():
        directories.setdefault(str(PurePosixPath(target["cloud_path"]).parent), []).append(target)
    client = None
    for directory, targets in directories.items():
        if report["directories_checked"] >= MAX_DIRECTORIES or time.monotonic() >= deadline-.1:
            report["unknown"].extend(dict(t, reason="live_confirmation_budget") for t in targets)
            continue
        report["directories_checked"] += 1
        try:
            if client is None:
                client = ReadOnlyOpenListClient()
            listing = live_listing(client, directory, deadline)
            for target in targets:
                # An in-flight hook may have filled the hole during the listing.
                if Path(target["local_path"]).is_file():
                    report["present_count"] += 1
                elif target["filename"] in listing:
                    report["missing"].append(target)
                else:
                    # It may have been deliberately cleaned after transfer; never
                    # rebuild from historical DB success alone.
                    report["cloud_absent_count"] += 1
        except Exception as e:
            report["unknown"].extend(dict(t, reason="live_confirmation:" + type(e).__name__) for t in targets)
    report["complete"] = not report["unknown"]
    return report


def attempt_delay(failure_streak):
    return min(MAX_BACKOFF, MIN_BACKOFF * (2 ** min(max(0, failure_streak-1), 4)))


def _normalize_leaf_dirs(target_dirs):
    out = []
    seen = set()
    for raw in (target_dirs or []):
        p = norm_lib_path(raw)
        if p and p.startswith("/家庭影院/") and len([x for x in p.split("/") if x]) >= 3 and p not in seen:
            seen.add(p)
            out.append(p)
    return out


def rebuild_once(target_dirs=None):
    """Regenerate references only. Prefer targeted leaf lsdir refresh to avoid >300s full-library timeouts."""
    leaf_dirs = _normalize_leaf_dirs(target_dirs)
    if leaf_dirs:
        casx = CasxClient()
        for leaf in leaf_dirs:
            if not refresh_lsdir_and_wait(casx, leaf, timeout=180):
                return False, "refresh_leaf_failed:" + leaf
    else:
        if not refresh_cache():
            return False, "refresh_cache_failed"
    if not generate_strm():
        return False, "generate_strm_failed"
    for cmd, timeout in (
        ([sys.executable, os.path.join(PROJ, "scripts", "ft_strm_publish.py")], 180),
    ):
        result = subprocess.run(cmd, cwd=PROJ, capture_output=True, text=True, timeout=timeout)
        if result.returncode != 0:
            return False, os.path.basename(cmd[1]) + ":rc=" + str(result.returncode)
    return True, "regenerated"


def _recover_locked(apply=False):
    old, state_error = read_state()
    now = time.time()
    report = inspect_recent(now)
    state = dict(report, mode="apply" if apply else "dry", status="checked",
                 confirmed_missing_count=len(report["missing"]), unknown_count=len(report["unknown"]),
                 last_attempt_at=old.get("last_attempt_at"), next_attempt_at=old.get("next_attempt_at", 0),
                 attempt_number=int(old.get("attempt_number") or 0),
                 failure_streak=int(old.get("failure_streak") or 0),
                 last_attempt_status=old.get("last_attempt_status"))
    if state_error:
        state.update(status="unknown", complete=False, state_read_error=state_error)
        state["unknown"].append({"reason":"previous_state_unreadable"})
        state["unknown_count"] = len(state["unknown"])
    elif not report["missing"]:
        state["status"] = "unknown" if report["unknown"] else "ok"
        if apply and not report["unknown"]:
            state["failure_streak"] = 0
            if state.get("last_attempt_status") == "failed":
                state["last_attempt_status"] = "ok"
    elif not apply:
        state["status"] = "missing_detected"
    elif now < float(old.get("next_attempt_at") or 0):
        state["status"] = "retry_deferred"
    else:
        # Persist the attempt and its next permitted retry before triggering any
        # regeneration, so interruption cannot cause a tight reconstruction loop.
        streak = min(20, int(old.get("failure_streak") or 0)+1)
        state.update(status="rebuilding", attempt_number=state["attempt_number"]+1,
                     last_attempt_at=now, last_attempt_status="in_progress", failure_streak=streak,
                     next_attempt_at=now+attempt_delay(streak))
        atomic_write_json(STATE, state)
        missing_dirs = sorted({str(PurePosixPath(item["cloud_path"]).parent) for item in report["missing"] if item.get("cloud_path")})
        try:
            try:
                sig = inspect.signature(rebuild_once)
                accepts_targets = (
                    getattr(rebuild_once, "side_effect", None) is None
                    and "target_dirs" in sig.parameters
                )
            except (TypeError, ValueError):
                accepts_targets = False
            if accepts_targets and missing_dirs:
                success, reason = rebuild_once(target_dirs=missing_dirs)
            else:
                success, reason = rebuild_once()
        except TimeoutError:
            success, reason = False, "writer_lock_busy"
        except Exception as e:
            success, reason = False, type(e).__name__
        remaining = [item for item in report["missing"] if not Path(item["local_path"]).is_file()]
        if success and remaining:
            reason = "references_still_missing_after_generation"
        success = success and not remaining
        finished = time.time()
        state.update(status="recovered" if success else "failed", finished_at=finished,
                     last_attempt_status="success" if success else "failed", reason=reason,
                     remaining_missing_count=len(remaining), remaining_missing=remaining,
                     failure_streak=0 if success else streak,
                     next_attempt_at=finished+(MIN_BACKOFF if success else attempt_delay(streak)))
    state["updated_at"] = time.time()
    if state_error:
        # Preserve unreadable control evidence; a diagnostic must not turn it
        # into an empty, apparently valid retry history on the next invocation.
        atomic_write_json(STATE + ".diagnostic.json", state)
    elif not apply and old:
        # A dry observation must never replace backoff, attempt or apply status.
        atomic_write_json(STATE, {**old, "dry_run": state, "last_dry_checked_at": state["updated_at"]})
    else:
        atomic_write_json(STATE, state)
    print("STRM自动回补: 状态=%s / 已证实缺失%d / 待核实%d / 本轮重建%d" % (
        state["status"], state["confirmed_missing_count"], state["unknown_count"],
        1 if state.get("last_attempt_at") == now and state["status"] in ("recovered","failed") else 0))
    return 1 if state["status"] in ("failed", "unknown") else (2 if state["status"] in ("missing_detected", "retry_deferred") else 0)


def recover(apply=False):
    try:
        # State read, inspection, reservation, rebuild, acceptance and commit share
        # one lease. A waiting instance rereads both state and filesystem evidence.
        with mutation_lock(timeout=90):
            return _recover_locked(apply=apply)
    except TimeoutError:
        print("STRM自动回补: writer_lock_busy", flush=True)
        return 75


def _main_impl(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true")
    mode.add_argument("--dry", action="store_true")
    args = parser.parse_args(argv)
    if args.apply and morning_pipeline_busy():
        return 0
    return recover(apply=args.apply)


def main(argv=None):
    return _main_impl(argv)


main.__wrapped__ = _main_impl


if __name__ == "__main__":
    sys.exit(main())
