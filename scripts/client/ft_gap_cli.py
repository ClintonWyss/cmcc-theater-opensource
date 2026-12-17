#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Controlled CLI wrapper for CMCC Cloud Theater gap sync & 3-drive relay.

Strictly read-only by default; enqueue/run require explicit --confirm.
No credentials or signed URLs are stored, logged, or transmitted.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import signal
import subprocess
import sys
from pathlib import Path

CLIENT_HOME = Path(os.environ.get("FT_CLIENT_HOME") or (Path.home() / ".cmcc-theater")).expanduser()
CFG_PATH = Path(os.environ.get("FT_CLIENT_CONFIG") or (CLIENT_HOME / "config" / "client-ops.json")).expanduser()


def _ssh_config() -> tuple[str, str, str, str]:
    c = {}
    if CFG_PATH.is_file():
        try:
            c = json.loads(CFG_PATH.read_text(encoding="utf-8"))
        except Exception:
            c = {}
    host = str(os.environ.get("FT_NAS_SSH_TARGET") or c.get("nas_user_host") or "")
    port = str(os.environ.get("FT_NAS_SSH_PORT") or c.get("nas_ssh_port") or "22")
    remote = str(os.environ.get("FT_BASE_DIR") or c.get("casx_dir") or "/opt/cmcc-theater")
    key = str(Path(os.environ.get("FT_NAS_SSH_KEY") or c.get("nas_ssh_key") or (Path.home() / ".ssh/id_ed25519")).expanduser())
    if not re.fullmatch(r"[A-Za-z0-9_.-]+@[A-Za-z0-9_.-]+", host) or not port.isdigit():
        raise ValueError("invalid_ssh_config: set FT_NAS_SSH_TARGET or configure client-ops.json")
    return host, port, remote, key


def _run_remote(script_cmd: str, timeout: int = 300) -> int:
    host, port, remote, key = _ssh_config()
    remote_cmd = f"cd -- {shlex.quote(remote)} && PYTHONUTF8=1 /usr/bin/python3 {script_cmd}"
    cmd = [
        "/usr/bin/ssh", "-i", key, "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes",
        "-o", "ConnectTimeout=15", "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=3",
        "-p", port, host, remote_cmd,
    ]
    p = subprocess.Popen(cmd, start_new_session=True)
    try:
        return p.wait(timeout=timeout)
    except (subprocess.TimeoutExpired, KeyboardInterrupt):
        try:
            os.killpg(p.pid, signal.SIGTERM)
            p.wait(timeout=5)
        except Exception:
            try:
                os.killpg(p.pid, signal.SIGKILL)
            except Exception:
                pass
        print('{"ok": false, "error": "ssh_timeout_or_cancelled"}', file=sys.stderr)
        return 124


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd")

    p_scan = sub.add_parser("gap-scan", help="Read-only chart gap scan")
    p_scan.add_argument("--type", default="movie,tv")
    p_scan.add_argument("--year", default="2025,2026")
    p_scan.add_argument("--limit", type=int, default=20)
    p_scan.add_argument("--dry-run", action="store_true")

    sub.add_parser("queue-list", help="Show pending gap queue & read-only manual review list")

    p_plan = sub.add_parser("plan", help="Dry-run 3-drive source plan for a title")
    p_plan.add_argument("title")
    p_plan.add_argument("--year", type=int, default=None)
    p_plan.add_argument("--media-type", choices=("movie", "tv"), default="movie")

    p_app = sub.add_parser("approve", help="Enqueue an explicitly confirmed gap item (requires --confirm)")
    p_app.add_argument("--id", required=True, dest="gap_id")
    p_app.add_argument("--priority", choices=("normal", "high"), default="normal")
    p_app.add_argument("--confirm", action="store_true")

    p_add = sub.add_parser("add-title", help="Ad-hoc enqueue or prioritize a movie/TV title (requires --confirm)")
    p_add.add_argument("title")
    p_add.add_argument("--year", type=int, default=None)
    p_add.add_argument("--media-type", choices=("movie", "tv"), default="movie")
    p_add.add_argument("--priority", choices=("normal", "high"), default="normal")
    p_add.add_argument("--confirm", action="store_true")

    p_run = sub.add_parser("run-approved", help="Run 1 approved relay job (requires --confirm)")
    p_run.add_argument("--job-id", default=None)
    p_run.add_argument("--rate-mbps", type=float, default=None)
    p_run.add_argument("--confirm", action="store_true")

    sub.add_parser("status", help="Show relay ledger, disk watermark, 115 quota, banned hashes")

    p_gc = sub.add_parser("gc-check", help="Dry-run orphan transit check (FT_TRANSIT_DIR only)")
    p_gc.add_argument("--max-age-hours", type=float, default=24.0)

    args = ap.parse_args(argv)
    if args.cmd == "gap-scan":
        parts = ["scripts/ft_chart_sync.py", "--json", "--type", args.type, "--year", args.year, "--limit", str(args.limit)]
        if args.dry_run:
            parts.append("--dry-run")
        return _run_remote(shlex.join(parts), timeout=240)

    if args.cmd == "queue-list":
        code = (
            "import json, pathlib; "
            "q=pathlib.Path('_fill/chart_gap_queue.json'); "
            "r=pathlib.Path('_fill/pending_manual_review_20261216.json'); "
            "print(json.dumps({'gap_queue': json.loads(q.read_text()) if q.is_file() else None, "
            "'manual_review': json.loads(r.read_text()) if r.is_file() else None}, ensure_ascii=False, indent=2))"
        )
        return _run_remote("-c " + shlex.quote(code), timeout=30)

    if args.cmd == "plan":
        parts = ["scripts/ft_relay_pipeline.py", "plan", "--title", args.title, "--media-type", args.media_type, "--dry-run", "--json"]
        if args.year:
            parts.extend(["--year", str(args.year)])
        return _run_remote(shlex.join(parts), timeout=60)

    if args.cmd == "approve":
        if not args.confirm:
            print('{"ok": false, "error": "confirmation_required", "hint": "pass --confirm after user approval"}', file=sys.stderr)
            return 2
        if not re.fullmatch(r"[A-Za-z0-9_.:-]{3,80}", args.gap_id):
            print('{"ok": false, "error": "invalid_gap_id"}', file=sys.stderr)
            return 2
        return _run_remote(shlex.join(["scripts/ft_relay_pipeline.py", "enqueue", "--gap-id", args.gap_id, "--priority", args.priority, "--json"]), timeout=60)

    if args.cmd == "add-title":
        if not args.confirm:
            print('{"ok": false, "error": "confirmation_required", "hint": "pass --confirm after user approval"}', file=sys.stderr)
            return 2
        parts = [
            "scripts/ft_relay_pipeline.py", "enqueue",
            "--title", args.title,
            "--media-type", args.media_type,
            "--source-mode", "auto",
            "--priority", args.priority,
            "--json",
        ]
        if args.year:
            parts.extend(["--year", str(args.year)])
        return _run_remote(shlex.join(parts), timeout=90)

    if args.cmd == "run-approved":
        if not args.confirm:
            print('{"ok": false, "error": "confirmation_required", "hint": "pass --confirm after user approval"}', file=sys.stderr)
            return 2
        parts = ["scripts/ft_relay_pipeline.py", "run-once", "--execute", "--json"]
        if args.job_id:
            if not re.fullmatch(r"[A-Za-z0-9_.-]{3,64}", args.job_id):
                print('{"ok": false, "error": "invalid_job_id"}', file=sys.stderr)
                return 2
            parts.extend(["--job-id", args.job_id])
        if args.rate_mbps:
            parts.extend(["--rate-mbps", str(args.rate_mbps)])
        return _run_remote(shlex.join(parts), timeout=7200)

    if args.cmd == "status":
        return _run_remote("scripts/ft_relay_pipeline.py status --json", timeout=30)

    if args.cmd == "gc-check":
        return _run_remote(shlex.join(["scripts/ft_transit_gc.py", "--dry-run", "--max-age-hours", str(args.max_age_hours), "--json"]), timeout=30)

    ap.print_help()
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
