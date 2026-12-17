#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ft_watchdog_gov.py — 家庭影院低频治理三件套（年份后置 + 综艺后置 + 智能解封/死链转切源）

原由 ft_watchdog.py 以黑盒 Popen + /dev/null 触发；2026-11-26 独立收编至 ft_job.py 台账并落盘日志。
深夜休眠窗或晨间编排活跃期自动跳过。
"""
import os
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from lib.ft_common import PROJ, schedule_tier  # noqa: E402
from lib.ft_safety import morning_pipeline_busy  # noqa: E402


def main():
    force = "--force" in sys.argv
    if not force:
        if schedule_tier() == "sleep" or morning_pipeline_busy():
            return 0
    rc = 0
    steps = (
        ("yeargate_post", [sys.executable, os.path.join(PROJ, "scripts", "ft_yeargate_post.py"), "--minutes", "90"], 180),
        ("varietygate", [sys.executable, os.path.join(PROJ, "scripts", "ft_varietygate.py"), "--audit", "--minutes", "90"], 180),
        ("unban", [sys.executable, os.path.join(PROJ, "scripts", "ft_unban.py"), "--limit", "30"], 240),
    )
    for name, cmd, tmo in steps:
        t0 = time.monotonic()
        try:
            p = subprocess.run(cmd, cwd=PROJ, capture_output=True, text=True, timeout=tmo)
            tail = ((p.stdout or "") + " " + (p.stderr or "")).strip().splitlines()
            summary = tail[-1][:140] if tail else "ok"
            print(f"[{time.strftime('%F %T')}] [{name}] rc={p.returncode} ({time.monotonic()-t0:.1f}s) {summary}", flush=True)
            if p.returncode not in (0, 2, 75):
                rc = p.returncode
        except subprocess.TimeoutExpired:
            print(f"[{time.strftime('%F %T')}] [{name}] TIMEOUT>{tmo}s", flush=True)
            rc = 124
        except Exception as e:
            print(f"[{time.strftime('%F %T')}] [{name}] EXC {type(e).__name__}: {e}", flush=True)
            rc = 1
    return rc


if __name__ == "__main__":
    sys.exit(main())
