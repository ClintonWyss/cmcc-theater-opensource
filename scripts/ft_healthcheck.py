#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ft_healthcheck.py —— 家庭影院系统一键健康巡检（只读 · 53 项模块化编排）

模块划分（scripts/checks/）：
  - core_checks.py     核心设施、STRM/孤儿/占位、任务执行、播放探针、备份与磁盘
  - library_checks.py  重复核对、音频误入库、断更体检、名实规范与占位影子审计
  - platform_checks.py 139 云盘/熔断器、爆米花闭环、内容轮检、IPv6、队列/回补与 LLM 门控
  - ops_checks.py      作业台账、STRM 护栏、139 预算、公网异常审计与追更滞后

用法：python3 scripts/ft_healthcheck.py [--json /tmp/ft_health.json]
退出码：0 = 全绿；1 = 有 ⚠️/❌
"""
import fcntl
import hashlib
import os
import re
import sys
import time

# 非 UTF-8 locale 下（crontab/patrol 调用）os.walk/open 中文路径会抛 UnicodeEncodeError，
# 导致"播放探针"把中文名文件全部误判为异常。统一强制 UTF-8。
if sys.getfilesystemencoding().lower().replace("-", "") != "utf8" and not os.environ.get("_FT_HC_REEXEC"):
    os.environ["_FT_HC_REEXEC"] = "1"
    os.execv(sys.executable, [sys.executable, "-X", "utf8"] + sys.argv)
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

_SCRIPTS_DIR = os.path.dirname(os.path.abspath(__file__))
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

from checks import HealthContext  # noqa: E402
from checks.core_checks import run_core_checks  # noqa: E402
from checks.library_checks import run_library_checks  # noqa: E402
from checks.ops_checks import run_ops_checks  # noqa: E402
from checks.platform_checks import run_platform_checks  # noqa: E402
from lib.ft_common import atomic_write_json  # noqa: E402
from lib.ft_env import casx_api_url as _env_casx_api_url, openlist_url as _env_openlist_url  # noqa: E402
from lib.ft_safety import morning_pipeline_busy  # noqa: E402

PROJ = os.environ.get("FT_BASE_DIR") or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STRM = PROJ + "/strm"
DB = PROJ + "/data/app.db"
OL = _env_openlist_url()
CASX = _env_casx_api_url()
SNAP = PROJ + "/_fill/sizes139.json"

_P0_IMMEDIATE_ITEMS = frozenset({
    "CASX API 健康",
    "139 云盘容量与令牌",
    "磁盘水位",
    "STRM 生成器",
    "播放探针(24h新增)",
})
_P0_DEBOUNCED_ITEMS = frozenset({
    "CASX 可服务性",
    "IPv6播放入口",
    "云端快照完整性",
    "专职 WebDAV(ft-webdav)",
})


def _infer_tier(level, item, verdict, explicit_tier=None):
    if level == "ok":
        return "OK"
    if explicit_tier in ("P0", "P1", "P2"):
        return explicit_tier
    if level == "err" or item in _P0_IMMEDIATE_ITEMS or item in _P0_DEBOUNCED_ITEMS:
        return "P0"
    text = str(verdict or "")
    if (
        item == "正片内容可用性"
        and "其他已知异常0" in text
        and "本轮待核实0" in text
        and "轮检已过期" not in text
        and "最新轮检未完成" not in text
        and "不可用" not in text
    ):
        return "P2"
    if item == "全网进度轮检" and "待核实" in text and "不可用" not in text:
        return "P2"
    if (
        item == "重复/多版本审计"
        and "无同体积重复" in text
        and "未更新" not in text
        and "缺少" not in text
        and "异常" not in text
    ):
        return "P2"
    if item in ("LD源RSS监听", "LLM名实校验门控"):
        return "P2"
    return "P1"


def _severity_bucket(level, issue_count=None):
    """Bucket structured counts; unknown warnings represent one check event.

    Legacy single label/count/unit input is supported without business keywords.
    main() supplies structured counts; arbitrary display text is not a count.
    """
    if level == "ok":
        return "0"
    issue_count = getattr(issue_count, "issue_count", issue_count)
    if isinstance(issue_count, str):
        legacy = re.fullmatch(r"[^\d]+\s+(\d+)\s+个", issue_count)
        issue_count = int(legacy.group(1)) if legacy else None
    if isinstance(issue_count, bool) or not isinstance(issue_count, int) or issue_count < 0:
        issue_count = 1
    if issue_count == 0:
        # A warning without affected entries is still one check-level event.
        issue_count = 1
    if issue_count <= 3:
        return "1-3"
    if issue_count <= 20:
        return "4-20"
    return "20+"


def main(argv=None):
    argv = sys.argv[1:] if argv is None else list(argv)
    lock_fd = None
    locked = False
    try:
        if not os.environ.get("_FT_HC_NO_LOCK"):
            try:
                lock_fd = open("/tmp/ft_healthcheck.lock", "a+")
                deadline = time.monotonic() + 90
                while not locked:
                    if time.monotonic() >= deadline:
                        print("健康巡检未获锁：等待超时，保留原快照", file=sys.stderr)
                        return 1
                    try:
                        fcntl.flock(lock_fd.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                        locked = True
                    except BlockingIOError:
                        if time.monotonic() >= deadline:
                            print("健康巡检未获锁：等待超时，保留原快照", file=sys.stderr)
                            return 1
                        time.sleep(1)
            except OSError as exc:
                print("健康巡检锁操作失败：%s；保留原快照" % exc, file=sys.stderr)
                return 1

        results = []

        def add(level, item, verdict, detail="", tier=None):
            resolved_tier = _infer_tier(level, item, verdict, explicit_tier=tier)
            issue_count = getattr(verdict, "issue_count", 1 if level != "ok" else 0)
            bucket = _severity_bucket(level, issue_count)
            check_id = hashlib.md5(str(item).encode("utf-8")).hexdigest()[:8]
            results.append({
                "check_id": check_id,
                "level": level,
                "tier": resolved_tier,
                "severity_bucket": bucket,
                "issue_count": issue_count,
                "item": item,
                "verdict": verdict,
                "detail": detail,
            })
            print(
                "%s %-26s %s" % ({"ok": "✅", "warn": "⚠️", "err": "❌"}[level], item, verdict)
                + (("  | " + detail[:160]) if detail else "")
            )

        _in_morning_pipe = (os.environ.get("FT_PIPELINE_ACTIVE") == "1") or morning_pipeline_busy()
        _queue_limit = 7200 if _in_morning_pipe else 1800
        _recovery_in_pipe = _in_morning_pipe
        _recovery_limit = 7200 if _recovery_in_pipe else 3600

        ctx = HealthContext(
            proj=PROJ,
            strm=STRM,
            db=DB,
            ol=OL,
            casx=CASX,
            snap=SNAP,
            add=add,
            in_morning_pipe=_in_morning_pipe,
            queue_limit=_queue_limit,
            recovery_limit=_recovery_limit,
        )

        print("=== 家庭影院健康巡检 %s ===" % time.strftime("%F %T"))
        run_core_checks(ctx)
        run_library_checks(ctx)
        run_platform_checks(ctx)
        run_ops_checks(add, proj=PROJ)

        warn = [r for r in results if r["level"] != "ok"]
        print("\n=== 小结：%d 项检查，%d 项需关注 ===" % (len(results), len(warn)))
        for w in warn:
            print("  %s %s: %s" % ("⚠️" if w["level"] == "warn" else "❌", w["item"], w["verdict"]))

        jf = os.environ.get("FT_HEALTH_JSON_DEFAULT") or "/tmp/ft_health.json"
        if "--json" in argv:
            j_idx = argv.index("--json")
            if j_idx + 1 < len(argv) and not str(argv[j_idx + 1]).startswith("-"):
                jf = argv[j_idx + 1]
        _sha_files = (
            "ft_healthcheck.py",
            "checks/core_checks.py",
            "checks/library_checks.py",
            "checks/ops_checks.py",
            "checks/platform_checks.py",
        )
        _source_sha = {}
        for _rel in _sha_files:
            with open(os.path.join(os.path.dirname(__file__), _rel), "rb") as _sf:
                _source_sha[_rel] = hashlib.sha256(_sf.read()).hexdigest()
        atomic_write_json(
            jf,
            {
                "schema": 2,
                "ts": time.strftime("%FT%T"),
                "generated_at": time.time(),
                "complete": True,
                "results": results,
                "source_sha256": _source_sha,
            },
        )
        print("\n明细已写", jf)
        return 0 if not warn else 1
    finally:
        if lock_fd is not None:
            try:
                if locked:
                    fcntl.flock(lock_fd.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
            finally:
                lock_fd.close()


if __name__ == "__main__":
    sys.exit(main())
