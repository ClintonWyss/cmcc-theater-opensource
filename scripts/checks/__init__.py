#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Modular healthcheck subpackage (53 normal-run checks: 20 core, 9 library, 6 ops, 18 platform)."""
import json
import sqlite3
import subprocess


class CountedVerdict(str):
    """Display text carrying an independent, current issue count.

    A str subclass preserves existing collectors and JSON output unchanged.
    Resolved/acknowledged entries must be excluded by the producing check.
    """

    def __new__(cls, text, issue_count):
        if isinstance(issue_count, bool) or not isinstance(issue_count, int) or issue_count < 0:
            raise ValueError("issue_count must be a non-negative integer")
        obj = super().__new__(cls, text)
        obj.issue_count = issue_count
        return obj


class HealthContext:
    """Shared read-only context passed to modular healthcheck runners."""

    def __init__(
        self,
        *,
        proj,
        strm,
        db,
        ol,
        casx,
        snap,
        add,
        in_morning_pipe=False,
        queue_limit=1800,
        recovery_limit=3600,
    ):
        self.proj = proj
        self.strm = strm
        self.db = db
        self.ol = ol
        self.casx = casx
        self.snap = snap
        self.add = add
        self.in_morning_pipe = in_morning_pipe
        self.queue_limit = queue_limit
        self.recovery_limit = recovery_limit

    def load_json(self, path):
        with open(path, encoding="utf-8") as f:
            return json.load(f)

    def sh(self, cmd, t=120):
        try:
            p = subprocess.run(cmd, capture_output=True, text=True, timeout=t)
            return (p.stdout or "") + (p.stderr or "")
        except Exception as e:
            return "ERR " + str(e)[:100]

    def ro_conn(self):
        c = sqlite3.connect("file:%s?mode=ro" % self.db, uri=True, timeout=20)
        c.row_factory = sqlite3.Row
        return c


# Canonical mapping from real ft_healthcheck.py item names to UI/module domains.
HEALTH_CHECK_DOMAINS = {
    # core_checks.py (20 normal-run items + 3 alternative backup branch items)
    "STRM 生成器": "core",
    "CASX API 健康": "core",
    "CASX 可服务性": "core",
    "STRM 内容": "core",
    "孤儿 STRM": "core",
    "占位 STRM 重放": "core",
    "任务封禁(shareurl_ban)": "core",
    "任务连续失败": "core",
    "执行失败率(24h)": "core",
    "空壳目录": "core",
    "缓存体积回填": "core",
    "批量建任务回弹面": "core",
    "2020 前残留": "core",
    "重复任务/同源多目录": "core",
    "追剧联动名单": "core",
    "回弹转存(12h)": "core",
    "去重回弹循环": "core",
    "播放探针(24h新增)": "core",
    "异机配置备份": "core",
    "备份策略配置": "core",
    "备份策略": "core",
    "DB 备份": "core",
    "磁盘水位": "core",
    # library_checks.py (9 items)
    "跨季同大小重复": "library",
    "同集同大小重名重复": "library",
    "音频/有声书误入库": "library",
    "追更静默断更": "library",
    "外部源停滞巡检": "library",
    "追更体检": "library",
    "片源名实与集号规范": "library",
    "占位影子/孤儿": "library",
    "重复/多版本审计": "library",
    # ops_checks.py (6 items)
    "作业台账": "ops",
    "STRM 批量误删护栏": "ops",
    "139 调用预算": "ops",
    "公网入口异常审计": "ops",
    "追更滞后监控": "ops",
    "追更重试闭环": "ops",
    # platform_checks.py (18 items)
    "139 云盘容量与令牌": "platform",
    "139 限流熔断器": "platform",
    "影院库纯净度": "platform",
    "网易爆米花体验闭环": "platform",
    "云端快照完整性": "platform",
    "正片内容可用性": "platform",
    "晨间编排状态": "platform",
    "全网进度轮检": "platform",
    "IPv6播放入口": "platform",
    "自动搜片队列": "platform",
    "高清择优自动化": "platform",
    "STRM生成与自动回补": "platform",
    "媒体身份待核队列": "platform",
    "LD源RSS监听": "platform",
    "LLM名实校验门控": "platform",
    "专职 WebDAV(ft-webdav)": "platform",
    "PanSou 搜源引擎": "platform",
    "宿主机守护定时(systemd)": "platform",
}
