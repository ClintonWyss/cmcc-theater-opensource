#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ft_scheduler_guard.py — Single-owner scheduler coordination between host cron and ft-worker.

Prevents host cron and the containerized `ft-worker` profile from running duplicate
overlapping automation jobs simultaneously.

Configuration:
  FT_SCHEDULER_OWNER=host     (default; host crontab owns scheduled jobs, ft-worker stays passive)
  FT_SCHEDULER_OWNER=worker   (ft-worker container owns scheduled jobs; host cron yields)
  FT_SCHEDULER_OWNER=disabled (all scheduled runs yield cleanly with rc=0)
"""
from __future__ import annotations

import contextlib
import fcntl
import json
import os
import sys
import time
from pathlib import Path
from typing import Iterator

sys.path.insert(0, str(Path(__file__).resolve().parent))
from lib import ft_env  # noqa: E402

VALID_OWNERS = frozenset({"host", "worker", "disabled"})


def configured_owner() -> str:
    raw = str(os.environ.get("FT_SCHEDULER_OWNER") or ft_env.env_str("FT_SCHEDULER_OWNER", "host")).strip().lower()
    return raw if raw in VALID_OWNERS else "host"


def is_owner_allowed(caller: str) -> tuple[bool, str]:
    """Return (allowed, reason) for caller ('host' or 'worker')."""
    owner = configured_owner()
    c = str(caller or "").strip().lower()
    if owner == "disabled":
        return False, "scheduler_disabled"
    if c != owner:
        return False, f"scheduler_owned_by_{owner}"
    return True, f"owner_match:{owner}"


@contextlib.contextmanager
def acquire_scheduler_lock(
    caller: str,
    *,
    state_dir: str | os.PathLike[str] | None = None,
    blocking: bool = False,
) -> Iterator[tuple[bool, str]]:
    """Acquire non-blocking exclusive scheduler lock under _fill/scheduler.lock."""
    allowed, reason = is_owner_allowed(caller)
    if not allowed:
        yield False, reason
        return

    sdir = Path(state_dir) if state_dir is not None else Path(ft_env.state_dir())
    sdir.mkdir(parents=True, exist_ok=True)
    lock_path = sdir / "scheduler.lock"
    meta_path = sdir / "scheduler_owner.json"

    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o640)
    try:
        flags = fcntl.LOCK_EX if blocking else (fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            fcntl.flock(fd, flags)
        except BlockingIOError:
            yield False, "scheduler_lock_busy"
            return

        payload = {
            "owner": caller,
            "configured_owner": configured_owner(),
            "pid": os.getpid(),
            "acquired_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        }
        try:
            tmp = meta_path.with_name(f".{meta_path.name}.{os.getpid()}.tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            os.replace(tmp, meta_path)
        except OSError:
            pass
        try:
            yield True, "acquired"
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
    finally:
        os.close(fd)


def main(argv: list[str] | None = None) -> int:
    import argparse

    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--caller", choices=("host", "worker"), default="host")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    allowed, reason = is_owner_allowed(args.caller)
    res = {"caller": args.caller, "configured_owner": configured_owner(), "allowed": allowed, "reason": reason}
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print(f"[ft_scheduler_guard] caller={args.caller} owner={res['configured_owner']} allowed={allowed} reason={reason}")
    return 0 if allowed else 78


if __name__ == "__main__":
    raise SystemExit(main())
