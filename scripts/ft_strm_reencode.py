#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ft_strm_reencode: 全库 STRM 全编码标准化（2026-11-18 增量水位版）

改进：
- 默认增量模式：读取 /tmp/strm_reencode.stamp 的水位时间戳，仅打开并检查 st_mtime >= watermark - 10s 的文件，
  将日常每分钟 cron 的文件 open/read 次数从 11,922 次（1,717 万次/天）降至 0~数次！
- 每 6 小时自动做一次全量兜底扫描，或支持 `--full` 强制全量、`--dry` 空跑。
- 幂等：unquote → quote(safe='/')，重复运行无副作用。
"""
import fcntl
import os
import sys
import time
from urllib.parse import quote, unquote

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from lib.ft_env import base_dir as _env_base_dir, public_mv_base as _env_public_mv_base  # noqa: E402

PROJ = _env_base_dir()
ROOT = PROJ + "/strm"
LOG = PROJ + "/strm_reencode.log"
STAMP = "/tmp/strm_reencode.stamp"
PREFIX = _env_public_mv_base()
DRY = "--dry" in sys.argv
FORCE_FULL = "--full" in sys.argv
FULL_SCAN_INTERVAL = 6 * 3600  # 每 6 小时兜底全扫一次


def log(m):
    line = "[%s] %s" % (time.strftime("%F %T"), m)
    print(line, flush=True)
    try:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def load_stamp():
    try:
        parts = open(STAMP, encoding="utf-8").read().strip().split()
        return float(parts[0]), float(parts[1]) if len(parts) > 1 else 0.0
    except Exception:
        return 0.0, 0.0


def save_stamp(last_ts, last_full_ts):
    try:
        tmp = f"{STAMP}.tmp.{os.getpid()}"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(f"{last_ts:.3f} {last_full_ts:.3f}\n")
        os.replace(tmp, STAMP)
    except OSError:
        pass


from lib.ft_safety import serialized_main

@serialized_main
def main():
    lock = open("/tmp/strm_reencode.lock", "w")
    deadline = time.time() + 20
    got = False
    while time.time() < deadline:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            got = True
            break
        except BlockingIOError:
            time.sleep(0.4)
    if not got:
        return 75

    now = time.time()
    last_ts, last_full_ts = load_stamp()
    do_full = FORCE_FULL or DRY or (last_ts <= 0) or (now - last_full_ts >= FULL_SCAN_INTERVAL)
    cutoff = 0.0 if do_full else (last_ts - 10.0)

    visited = inspected = changed = skipped = bad = 0
    changes = []

    for dp, _dirs, files in os.walk(ROOT):
        for fn in files:
            if not fn.endswith(".strm"):
                continue
            visited += 1
            p = os.path.join(dp, fn)
            if not do_full:
                try:
                    if os.stat(p).st_mtime < cutoff:
                        continue
                except OSError:
                    continue
            inspected += 1
            try:
                with open(p, encoding="utf-8") as f:
                    cur = f.read().strip()
            except Exception:
                bad += 1
                continue
            if not cur.startswith(PREFIX + "/"):
                skipped += 1
                continue
            path = cur[len(PREFIX):]
            try:
                dec = unquote(path, encoding="utf-8", errors="strict")
            except Exception:
                bad += 1
                continue
            enc = quote(dec, safe="/")
            new = PREFIX + enc
            if new != cur:
                changed += 1
                if len(changes) < 5:
                    changes.append((os.path.relpath(p, ROOT), cur[:60], new[:60]))
                if not DRY:
                    try:
                        temporary = p + ".tmp." + str(os.getpid())
                        with open(temporary, "w", encoding="utf-8") as f:
                            f.write(new)
                        os.replace(temporary, p)
                    except Exception:
                        bad += 1
                        continue

    if not DRY and bad == 0:
        save_stamp(now, now if do_full else last_full_ts)

    if changed > 0 or bad > 0 or DRY:
        mode = "DRY" if DRY else ("FULL" if do_full else "INCR")
        log(f"==== reencode {mode}: visited={visited} inspected={inspected} changed={changed} skipped={skipped} bad={bad} ====")
        for rel, old, new in changes:
            log(f"  例: {rel}\n     old: {old}\n     new: {new}")

    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
