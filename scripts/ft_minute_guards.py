#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ft_minute_guards.py — 每分钟毫秒级本地护栏（2026-12-01 stderr 透传加固版）

负责：
  1. 公网入口认证爆破防护（ft_public_ban.py，24h 全天候运行）
  2. 双缓冲增量 STRM 发布与占位回放（ft_strm_publish.py，晨间编排活跃期间自动让行）
失败或异常时将子进程错误摘要透传至 stderr，确保 ft_job.py 落库完整 err_tail。
"""
import os
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from lib.ft_common import PROJ  # noqa: E402
from lib.ft_safety import morning_pipeline_busy  # noqa: E402


def _emit_child_err(tag, proc):
    raw = (proc.stderr or b"") if isinstance(proc.stderr, (bytes, bytearray)) else (proc.stderr or "").encode("utf-8", "replace")
    if not raw.strip():
        raw = (proc.stdout or b"") if isinstance(proc.stdout, (bytes, bytearray)) else (proc.stdout or "").encode("utf-8", "replace")
    txt = raw.decode("utf-8", "replace").strip()
    tail = " | ".join(ln.strip() for ln in txt.splitlines()[-4:] if ln.strip())[-300:]
    print(f"[minute_guards/{tag}] rc={proc.returncode} {tail or '(no output)'}", file=sys.stderr, flush=True)


def main():
    rc = 0
    try:
        pb = subprocess.run(
            [sys.executable, os.path.join(PROJ, "scripts", "ft_public_ban.py")],
            cwd=PROJ, timeout=25, capture_output=True,
        )
        if pb.returncode != 0:
            _emit_child_err("public_ban", pb)
            rc = pb.returncode
    except Exception as e:
        print(f"[minute_guards/public_ban] {type(e).__name__}: {str(e)[:200]}", file=sys.stderr, flush=True)
        rc = 1

    # Reuse this cron even while publishing yields to the morning pipeline.
    # tick is local-only, idempotent and writes at most one hourly snapshot.
    try:
        from ft_longterm_metrics import tick
        tick(project=PROJ)
    except Exception as exc:
        print("[minute_guards/metrics] " + type(exc).__name__, file=sys.stderr, flush=True)
        rc = rc or 1

    try:
        from ft_rolling_metrics import tick as rolling_tick
        rolling_tick(project=PROJ)
    except Exception as exc:
        print("[minute_guards/rolling_metrics] " + type(exc).__name__, file=sys.stderr, flush=True)
        rc = rc or 1

    if "--force" not in sys.argv and morning_pipeline_busy():
        return rc

    try:
        p = subprocess.run(
            [sys.executable, os.path.join(PROJ, "scripts", "ft_strm_publish.py")],
            cwd=PROJ, timeout=150, capture_output=True,
        )
        if p.returncode not in (0, 75):
            _emit_child_err("strm_publish", p)
            rc = p.returncode
    except Exception as e:
        print(f"[minute_guards/strm_publish] {type(e).__name__}: {str(e)[:200]}", file=sys.stderr, flush=True)
        rc = 1
    return rc


if __name__ == "__main__":
    sys.exit(main())
