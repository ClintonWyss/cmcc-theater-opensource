#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ft_worker.py — Decoupled container scheduler & job worker (optional `--profile worker`).

Runs allowlisted maintenance and discovery scripts outside the `ft-web` HTTP console
container so web requests stay lightweight and read-mostly while periodic jobs execute
under an exclusive scheduler lock (`ft_scheduler_guard.py`) with zero Docker socket access.
"""
from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS_DIR))

from lib import ft_env  # noqa: E402
import ft_scheduler_guard  # noqa: E402

# Strict command allowlist (shell=False, no user-controlled args)
JOB_ALLOWLIST: dict[str, list[str]] = {
    "healthcheck": [sys.executable, str(SCRIPTS_DIR / "ft_healthcheck.py"), "--json"],
    "transit_gc": [sys.executable, str(SCRIPTS_DIR / "ft_transit_gc.py"), "--apply", "--json"],
    "hash_dedup": [sys.executable, str(SCRIPTS_DIR / "ft_hash_dedup.py"), "--apply", "--json"],
    "chart_sync": [sys.executable, str(SCRIPTS_DIR / "ft_chart_sync.py"), "--dry-run", "--json"],
    "strm_publish": [sys.executable, str(SCRIPTS_DIR / "ft_strm_publish.py"), "--full", "--no-hooks"],
    "naming_audit": [sys.executable, str(SCRIPTS_DIR / "ft_naming_audit.py")],
}

DEFAULT_JOBS = ("healthcheck", "transit_gc")
_STOP_REQUESTED = False


def _handle_signal(_signum: int, _frame: object) -> None:
    global _STOP_REQUESTED
    _STOP_REQUESTED = True


def heartbeat_path(state_dir: str | os.PathLike[str] | None = None) -> Path:
    sdir = Path(state_dir) if state_dir is not None else Path(ft_env.state_dir())
    return sdir / "worker_heartbeat.json"


def write_heartbeat(
    payload: dict,
    *,
    state_dir: str | os.PathLike[str] | None = None,
) -> Path:
    hp = heartbeat_path(state_dir)
    hp.parent.mkdir(parents=True, exist_ok=True)
    tmp = hp.with_name(f".{hp.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, hp)
    return hp


def check_health(
    *,
    state_dir: str | os.PathLike[str] | None = None,
    max_stale_sec: int = 3600,
) -> tuple[bool, dict]:
    hp = heartbeat_path(state_dir)
    if not hp.is_file():
        return False, {"ok": False, "reason": "heartbeat_missing", "path": str(hp)}
    try:
        data = json.loads(hp.read_text(encoding="utf-8"))
        age = time.time() - float(data.get("ts") or 0)
        if age > max_stale_sec:
            return False, {"ok": False, "reason": f"heartbeat_stale:{round(age, 1)}s", "data": data}
        return True, {"ok": True, "age_sec": round(age, 1), "data": data}
    except Exception as exc:
        return False, {"ok": False, "reason": f"heartbeat_invalid:{type(exc).__name__}"}


def parse_jobs(raw: str | None) -> list[str]:
    if not raw:
        return list(DEFAULT_JOBS)
    out = []
    for item in str(raw).split(","):
        name = item.strip()
        if not name:
            continue
        if name not in JOB_ALLOWLIST:
            raise ValueError(f"unsupported_worker_job:{name}")
        if name not in out:
            out.append(name)
    return out or list(DEFAULT_JOBS)


def run_cycle(
    jobs: list[str],
    *,
    dry_run: bool = False,
    timeout_sec: int = 300,
    state_dir: str | os.PathLike[str] | None = None,
) -> dict:
    started = time.time()
    results: list[dict] = []
    with ft_scheduler_guard.acquire_scheduler_lock("worker", state_dir=state_dir) as (ok, reason):
        if not ok:
            summary = {
                "ts": time.time(),
                "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                "status": "yielded",
                "reason": reason,
                "configured_owner": ft_scheduler_guard.configured_owner(),
                "jobs": [],
            }
            write_heartbeat(summary, state_dir=state_dir)
            return summary

        for job in jobs:
            cmd = JOB_ALLOWLIST[job]
            if dry_run:
                results.append({"job": job, "rc": 0, "mode": "dry_run", "cmd": [Path(cmd[1]).name] + cmd[2:]})
                continue
            t0 = time.time()
            try:
                proc = subprocess.run(
                    cmd,
                    cwd=ft_env.base_dir(),
                    timeout=timeout_sec,
                    capture_output=True,
                    text=True,
                )
                results.append({
                    "job": job,
                    "rc": proc.returncode,
                    "duration_sec": round(time.time() - t0, 2),
                })
            except subprocess.TimeoutExpired:
                results.append({"job": job, "rc": 124, "duration_sec": round(time.time() - t0, 2), "error": "timeout"})
            except Exception as exc:
                results.append({"job": job, "rc": 1, "duration_sec": round(time.time() - t0, 2), "error": type(exc).__name__})

    summary = {
        "ts": time.time(),
        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "status": "ok" if all(r.get("rc", 1) == 0 for r in results) else "degraded",
        "duration_sec": round(time.time() - started, 2),
        "configured_owner": ft_scheduler_guard.configured_owner(),
        "jobs": results,
    }
    write_heartbeat(summary, state_dir=state_dir)
    return summary


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--once", action="store_true", help="Run a single worker cycle and exit")
    ap.add_argument("--dry-run", action="store_true", help="Validate schedule/lock without spawning job commands")
    ap.add_argument("--health", action="store_true", help="Check worker heartbeat freshness and exit 0/1")
    ap.add_argument("--jobs", default=os.environ.get("FT_WORKER_JOBS", ",".join(DEFAULT_JOBS)))
    ap.add_argument("--interval", type=int, default=int(os.environ.get("FT_WORKER_INTERVAL_SEC", "900")))
    ap.add_argument("--timeout", type=int, default=300)
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    if args.health:
        max_stale = max(120, args.interval * 3)
        ok, info = check_health(max_stale_sec=max_stale)
        if args.json:
            print(json.dumps(info, ensure_ascii=False, indent=2))
        else:
            print(f"[ft_worker] health ok={ok} reason={info.get('reason', 'fresh')}")
        return 0 if ok else 1

    jobs = parse_jobs(args.jobs)
    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    if args.once:
        res = run_cycle(jobs, dry_run=args.dry_run, timeout_sec=args.timeout)
        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        else:
            print(f"[ft_worker] cycle status={res['status']} jobs={len(res['jobs'])}")
        return 0 if res["status"] in ("ok", "yielded") else 1

    interval = max(30, int(args.interval))
    while not _STOP_REQUESTED:
        res = run_cycle(jobs, dry_run=args.dry_run, timeout_sec=args.timeout)
        print(f"[ft_worker] cycle status={res['status']} jobs={len(res['jobs'])}", flush=True)
        slept = 0
        while slept < interval and not _STOP_REQUESTED:
            time.sleep(min(5, interval - slept))
            slept += 5
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
