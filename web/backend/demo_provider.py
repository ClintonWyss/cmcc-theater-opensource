"""High-fidelity DEMO_MODE=true data provider (plain Chinese, zero Emoji, zero PII, zero copyrighted assets)."""
from __future__ import annotations

import copy
import time
from typing import Any

from web.backend.exit_codes import describe_exit_code

_DEMO_CIRCUIT_BREAKER_ON: bool = False
_DEMO_PILOT_ENABLED: bool = True
_DEMO_VOD_QUEUE: list[dict[str, Any]] = []

JOB_DISPLAY_NAMES: dict[str, str] = {
    "p0_probe": "播放线路自动检测",
    "minute_guards": "每分钟防扫描与同步巡检",
    "strm_guard": "影片库防误删守卫",
    "watchdog": "追更剧集新集检查",
    "stall_audit": "追更缺集自动排查",
    "strm_recover": "漏生成影片索引补救",
    "gapscan": "全库缺集例行扫描",
    "multisrc": "失效片源自动换源",
    "nfo_sidecar": "本地海报与简介补全",
    "sub_fetcher": "外挂中文字幕补全",
    "nas_alert": "系统 53 项体检汇总",
    "content_audit": "片库可播性轮流抽测",
    "relay_night": "夜间影片上传与同步",
    "morning_pipeline": "清晨全套例行维护",
    "backup_export": "配置与片库加密备份",
    "vod_delete_guard": "删片安全保护拦截",
    "lagwatch": "云盘延迟与同步监控",
    "pansou_probe_retry": "找片渠道异常重试",
}


def reset_demo_state() -> None:
    """Reset in-memory demo toggles and transient queue items (for deterministic tests)."""
    global _DEMO_CIRCUIT_BREAKER_ON, _DEMO_PILOT_ENABLED
    _DEMO_CIRCUIT_BREAKER_ON = False
    _DEMO_PILOT_ENABLED = True
    _DEMO_VOD_QUEUE.clear()


def toggle_demo_circuit_breaker(enabled: bool | None = None) -> bool:
    global _DEMO_CIRCUIT_BREAKER_ON
    if enabled is None:
        _DEMO_CIRCUIT_BREAKER_ON = not _DEMO_CIRCUIT_BREAKER_ON
    else:
        _DEMO_CIRCUIT_BREAKER_ON = bool(enabled)
    return _DEMO_CIRCUIT_BREAKER_ON


def toggle_demo_pilot(enabled: bool | None = None) -> bool:
    global _DEMO_PILOT_ENABLED
    if enabled is None:
        _DEMO_PILOT_ENABLED = not _DEMO_PILOT_ENABLED
    else:
        _DEMO_PILOT_ENABLED = bool(enabled)
    return _DEMO_PILOT_ENABLED


def append_demo_vod(title: str, media_type: str, priority: str) -> dict[str, Any]:
    job_id = f"sync-{len(_DEMO_VOD_QUEUE) + 904}"
    entry = {
        "job_id": job_id,
        "title": title,
        "provider": "移动云盘直存",
        "status": "queued",
        "priority": priority,
        "size_gb": 18.4 if media_type == "movie" else 42.0,
        "progress_pct": 0,
    }
    _DEMO_VOD_QUEUE.insert(0, entry)
    return entry


def _demo_53_checks() -> list[dict[str, Any]]:
    """53 realistic modular checks aligned 1:1 with real scripts/checks/*.py runtime items.

    Domain split matches normal ft_healthcheck.py output: core(20), library(9), ops(6), platform(18).
    """
    raw: list[tuple[str, str, str, str, str, str]] = [
        # --- CORE (20): 基础服务 (scripts/checks/core_checks.py) ---
        ("core", "STRM 生成器", "ok", "OK", "近 3 小时无写盘失败记录", "最近维护状态 completed"),
        ("core", "CASX API 健康", "ok", "OK", "status=ok db=True", "核心服务响应时间 4 ms"),
        ("core", "CASX 可服务性", "ok", "OK", "连续 3 次接口探针全部通过", "连接池运行平稳"),
        ("core", "STRM 内容", "ok", "OK", "11,842 个文件 / 2,418 目录，异常 0", "全部为标准单行 HTTPS 302 链接"),
        ("core", "孤儿 STRM", "ok", "OK", "云端快照与本地 STRM 一致，孤儿 0", "已与最新云端快照核对"),
        ("core", "占位 STRM 重放", "ok", "OK", "64 条未播集数预告状态正常，failed=0", "开播后会自动替换成正片"),
        ("core", "任务封禁(shareurl_ban)", "ok", "OK", "启用中被 ban 0", "活跃追更任务链接正常"),
        ("core", "任务连续失败", "ok", "OK", "连续 3 次失败任务 0", "活跃任务运行平稳"),
        ("core", "执行失败率(24h)", "ok", "OK", "近 24 小时异常率 1.8%（低于 25% 告警线）", "过去一天共跑 278 次，273 次顺利完成"),
        ("core", "空壳目录", "ok", "OK", "全库无视频空壳目录 0", "目录结构整洁"),
        ("core", "缓存体积回填", "ok", "OK", "全部视频条目体积元数据完整", "便于重复项精准识别"),
        ("core", "批量建任务回弹面", "ok", "OK", "历史批量拆目录任务均已收口", "无异常回弹风险"),
        ("core", "2020 前残留", "ok", "OK", "年份过滤策略生效中，未混入超范围内容", "连载保护正常运行"),
        ("core", "重复任务/同源多目录", "ok", "OK", "未发现同分享源重复建任务", "目录映射唯一"),
        ("core", "追剧联动名单", "ok", "OK", "48 个启用追更任务全部纳入工作流联动", "每 20 分钟自动核对一致"),
        ("core", "回弹转存(12h)", "ok", "OK", "未设防反复转存 0 任务", "删片防复拉护栏生效"),
        ("core", "去重回弹循环", "ok", "OK", "24h 内无目录被反复清理", "任务状态收敛稳定"),
        ("core", "播放探针(24h新增)", "ok", "OK", "抽样新增影片 302 跳转探针全部通过，异常 0", "前瞻占位已自动排除"),
        ("core", "异机配置备份", "ok", "OK", "今日 06:20 加密导出 2.34 MB / 异机推送 2.1h 前", "仅用公钥加密，恢复演练通过"),
        ("core", "磁盘水位", "ok", "OK", "已用 41.2%，剩余 542.8 GB 可用空间", "远高于 100 GB 自动暂停下载线"),
        # --- LIBRARY (9): 影片库 (scripts/checks/library_checks.py) ---
        ("library", "跨季同大小重复", "ok", "OK", "全库未发现跨季同体积重复文件", "清晨只读排查干净"),
        ("library", "同集同大小重名重复", "ok", "OK", "未发现同集重复版本文件", "片库目录唯一"),
        ("library", "音频/有声书误入库", "ok", "OK", "未混入有声书、压缩包或广告文件", "入库过滤规则生效中"),
        ("library", "追更静默断更", "ok", "OK", "48 部连载剧均在正常更新，无长期静默断更", "已排除手动放弃追更的剧集"),
        ("library", "外部源停滞巡检", "warn", "P2", "发现 1 部连载剧中间少了 1 集，已自动排进今晚补齐", "无需手动操作，夜间会自动补上"),
        ("library", "追更体检", "ok", "OK", "所有活跃追更任务均在计划窗口内刷新", "更新延迟正常"),
        ("library", "片源名实与集号规范", "ok", "OK", "99.8% 影片已自动整理成标准片名和集数格式", "方便播放器精准刮削"),
        ("library", "占位影子/孤儿", "ok", "OK", "所有前瞻占位均与剧集状态一致，无残留", "占位清单干净"),
        ("library", "重复/多版本审计", "warn", "P2", "无同体积重复；发现 2 部影片同时存了 4K 和 1080P 版本", "已记入每周提醒，不会擅自删片"),
        # --- OPS (6): 自动任务 (scripts/checks/ops_checks.py) ---
        ("ops", "作业台账", "ok", "OK", "26 项定时维护任务按点正常运转，近一天零超时", "38 秒前刚更新心跳"),
        ("ops", "STRM 批量误删护栏", "ok", "OK", "片库总数平稳，防批量误删守卫正常值守", "每 5 分钟自动核对安全指纹"),
        ("ops", "139 调用预算", "ok", "OK", "今日还剩 8,160 次可用（已用 45.6%，处于安全绿区）", "追更保持每 10 分钟标准频率"),
        ("ops", "公网入口异常审计", "ok", "OK", "过去一天自动拦截并封禁了 3 个恶意扫描来源", "仅放行播放与只读目录，隐藏后台"),
        ("ops", "追更滞后监控", "ok", "OK", "活跃追更剧集无明显滞后堆积", "自动换源队列畅通"),
        ("ops", "追更重试闭环", "ok", "OK", "待重试追更队列无积压超限任务", "防并发写入锁运转正常"),
        # --- PLATFORM (18): 运行环境 (scripts/checks/platform_checks.py) ---
        ("platform", "139 云盘容量与令牌", "ok", "OK", "主账号登录凭证还剩 27.4 天，各组件已同步对齐", "脱敏账号 100****0000"),
        ("platform", "139 限流熔断器", "ok", "OK", "云盘接口响应顺畅，近一天未触发限流退避", "访问频率控制平稳"),
        ("platform", "影院库纯净度", "ok", "OK", "片库内无推广小视频或广告残留文件", "清洗过滤生效中"),
        ("platform", "网易爆米花体验闭环", "ok", "OK", "未播预告短片与外挂中文字幕均可正常读取", "本地海报与简介覆盖率 98.6%"),
        ("platform", "云端快照完整性", "ok", "OK", "3.4 小时前已核对云盘 11,778 个视频文件", "SHA-256 校验通过"),
        ("platform", "正片内容可用性", "ok", "OK", "近 30 天已抽测 82.4% 影片，今日 180 部均可播", "3 部异常受限文件已自动排入替换"),
        ("platform", "晨间编排状态", "ok", "OK", "今日 05:10 启动，耗时约 7 分钟全部通过", "无卡住的后台残留任务"),
        ("platform", "全网进度轮检", "warn", "P2", "本轮已查 48 部，还有 4 部待核实留到下个时段继续查", "为了控制云盘调用次数，属于正常分批"),
        ("platform", "IPv6播放入口", "ok", "OK", "看片与挂库双域名解析一致，HTTPS 证书有效", "证书剩余有效期 68 天"),
        ("platform", "自动搜片队列", "ok", "OK", "自动搜片队列运转顺畅，无死循环条目", "近 24 小时无异常阻塞"),
        ("platform", "高清择优自动化", "ok", "OK", "4K 高清洗版策略正常，不降级覆盖", "按计划夜间窗口执行"),
        ("platform", "STRM生成与自动回补", "ok", "OK", "新入库影片均已自动生成并同步 STRM", "无遗漏条目"),
        ("platform", "媒体身份待核队列", "ok", "OK", "无积压人工待核对片名条目", "规则与资料库匹配准确"),
        ("platform", "LD源RSS监听", "ok", "OK", "已按策略默认关闭，仅在主动配置源地址时启用", "不绕过任何站点反爬机制"),
        ("platform", "LLM名实校验门控", "ok", "OK", "独立 .llm_env 已隔离配置（累计成功 142 次）", "超时自动回落内置规则"),
        ("platform", "专职 WebDAV(ft-webdav)", "ok", "OK", "容器 /ping=pong | nginx 到 ft-webdav /dav/ 鉴权门控=401", "仅放行专用只读账号，防止误删"),
        ("platform", "PanSou 搜源引擎", "ok", "OK", "本地搜源服务在线，内存占用 48 MB / 640 MB", "搜索渠道由用户按需自行配置"),
        ("platform", "宿主机守护定时(systemd)", "ok", "OK", "宿主机可选定时守护与内存安全备份目录均已就绪", "内存保护区 512 MB 可用"),
    ]
    out = []
    for idx, (cat, item, level, tier, verdict, detail) in enumerate(raw, 1):
        out.append(
            {
                "id": f"chk-{idx:02d}",
                "index": idx,
                "category": cat,
                "item": item,
                "level": level,
                "tier": tier,
                "verdict": verdict,
                "detail": detail,
            }
        )
    return out


def _demo_jobs() -> list[dict[str, Any]]:
    now = time.time()
    specs = [
        (1042, "p0_probe", 42, 0, 2.4, ""),
        (1041, "minute_guards", 75, 0, 0.38, ""),
        (1040, "strm_guard", 210, 0, 1.92, ""),
        (1039, "watchdog", 420, 0, 14.6, ""),
        (1038, "stall_audit", 980, 2, 38.4, "查出 1 部连载剧中间缺少第 9 集（S01E09），已自动排入今晚的影片上传与同步队列，无需手动处理。"),
        (1037, "strm_recover", 1320, 0, 4.1, ""),
        (1036, "gapscan", 1840, 75, 0.04, "已有追更任务正在写入片库，本次例行缺集扫描已自动跳过，几秒后下轮再试。"),
        (1035, "multisrc", 2460, 0, 22.8, ""),
        (1034, "nfo_sidecar", 3900, 0, 18.2, ""),
        (1033, "sub_fetcher", 5420, 2, 11.5, "已自动配好 9 条外挂中文字幕；另有 2 集新播内容暂时还没有中文字幕，下轮会自动补齐。"),
        (1032, "nas_alert", 7200, 0, 27.1, ""),
        (1031, "content_audit", 11400, 0, 142.3, ""),
        (1030, "relay_night", 19800, 0, 1842.0, ""),
        (1029, "morning_pipeline", 24200, 0, 412.6, ""),
        (1028, "backup_export", 28100, 0, 34.5, ""),
        (1027, "vod_delete_guard", 31500, 78, 0.08, "当前处于安全只读保护模式或缺少二次确认，系统已拦截本次删片操作，影片库未做任何改动。"),
        (1026, "lagwatch", 36900, 124, 1200.0, "上游云盘当时响应偏慢，任务等待超过 20 分钟已自动取消并释放资源，随后已恢复正常。"),
        (1025, "pansou_probe_retry", 43200, 1, 8.7, "第 14 号找片渠道当时临时断开连接，下一轮定时检查已自动恢复正常。"),
    ]
    runs = []
    for rid, name, ago, rc, secs, err in specs:
        ec = describe_exit_code(rc)
        runs.append(
            {
                "id": rid,
                "name": name,
                "display_name": JOB_DISPLAY_NAMES.get(name, name),
                "started_at": now - ago - secs,
                "ended_at": now - ago,
                "seconds": secs,
                "rc": rc,
                "status": ec["key"],
                "exit_meta": ec,
                "err_tail": err,
            }
        )
    return runs


def _demo_hourly_jobs() -> list[dict[str, Any]]:
    now = time.time()
    pattern = [
        (12, 0, 0, 14.2), (11, 1, 0, 28.4), (10, 0, 0, 34.1), (12, 0, 0, 19.8),
        (13, 1, 0, 46.5), (14, 0, 0, 82.0), (12, 0, 0, 21.4), (11, 0, 0, 9.2),
        (12, 0, 0, 7.8),  (12, 0, 0, 11.3), (11, 1, 0, 16.4), (12, 0, 0, 8.9),
        (13, 0, 1, 24.7), (12, 0, 0, 10.1), (11, 0, 0, 9.5),  (12, 1, 0, 18.6),
        (12, 0, 0, 12.0), (13, 0, 0, 26.8), (11, 0, 0, 10.4), (12, 0, 0, 8.7),
        (12, 1, 0, 14.9), (12, 0, 0, 9.1),  (13, 0, 0, 11.2), (12, 0, 0, 6.4),
    ]
    out = []
    for i, (ok, finding, err, avg_s) in enumerate(pattern):
        out.append(
            {
                "hour": time.strftime("%H:00", time.localtime(now - (23 - i) * 3600)),
                "ok": ok,
                "finding": finding,
                "error": err,
                "avg_sec": avg_s,
            }
        )
    return out


def _demo_hourly_api139() -> list[dict[str, Any]]:
    now = time.time()
    counts = [
        210, 185, 160, 140, 290, 640, 410, 260,
        240, 220, 310, 280, 250, 230, 295, 340,
        380, 310, 275, 290, 360, 320, 245, 220,
    ]
    return [
        {
            "hour": time.strftime("%H:00", time.localtime(now - (23 - i) * 3600)),
            "calls": c,
        }
        for i, c in enumerate(counts)
    ]


def get_demo_overview() -> dict[str, Any]:
    now = time.time()
    paused = (
        {
            "paused": True,
            "reason": "检测到影片数量比平时突然少了 48 部（触发防误删红线），系统已自动暂停更新同步，并保留了上一次正常可看的完整片库。确认无误后再执行恢复命令。",
            "triggered_at": now - 420,
            "recovery_cmd": "python3 scripts/ft_strm_guard.py --accept-rename",
        }
        if _DEMO_CIRCUIT_BREAKER_ON
        else None
    )
    hourly_jobs = _demo_hourly_jobs()
    return {
        "mode": "demo",
        "generated_at": now,
        "system_online": True,
        "strm_publish_paused": paused,
        "p0_probe": {
            "ok": True,
            "latency_ms": 38,
            "checked_at": now - 42,
            "checks": {
                "片库整理核心服务": {"ok": True, "detail": "服务在线，数据库读写正常"},
                "播放器只读目录入口": {"ok": True, "detail": "账号验证与目录读取全部正常"},
                "外网加密访问通道": {"ok": True, "detail": "双域名解析一致，HTTPS 证书有效"},
                "云盘直连看片实测": {"ok": True, "detail": "起播延迟 38 ms，支持拖动进度条正常播放"},
            },
        },
        "api139_budget": {
            "used": 6840,
            "limit": 15000,
            "percent": 45.6,
            "by_caller": {
                "追更剧集检查": 2410,
                "云盘目录核对": 1620,
                "失效片源换源": 1180,
                "播放线路抽测": 910,
                "影片上传校验": 720,
            },
            "hourly_series": _demo_hourly_api139(),
        },
        "strm_publish": {
            "status": "paused" if paused else "ok",
            "total_strm": 11842,
            "raw_count": 11778,
            "placeholders": 64,
            "published_at": now - 75,
            "struct_signature": "9f4c2a8e1b07d63f",
        },
        "content_audit": {
            "coverage_pct": 82.4,
            "restricted_count": 3,
            "audited_total": 9758,
        },
        "backup": {
            "last_export_at": now - 14400,
            "size_mb": 2.34,
            "cipher": "无私钥加密打包",
        },
        "jobs_summary": {
            "total": 288,
            "ok": 274,
            "finding": 8,
            "failed": 2,
            "busy": 3,
            "blocked": 0,
            "timeout": 1,
            "success_rate": 98.9,
        },
        "jobs_hourly": hourly_jobs,
        "outbox": [
            {
                "id": "evt-20261217-01",
                "tier": "P2",
                "title": "缺集排查提醒：发现 1 部追更剧中间少了 1 集，已自动排进今晚补齐任务",
                "created_at": now - 980,
                "acked": True,
            },
            {
                "id": "evt-20261217-02",
                "tier": "P2",
                "title": "外网安全拦截：发现 1 个异常扫描来源并已自动封禁 24 小时",
                "created_at": now - 4820,
                "acked": True,
            },
            {
                "id": "evt-20261217-03",
                "tier": "P2",
                "title": "夜间同步完成：3 部 4K 影片已传至移动云盘并通过播放抽测",
                "created_at": now - 19800,
                "acked": True,
            },
        ],
        "pilot_enabled": _DEMO_PILOT_ENABLED,
        "topology": {
            "mv_endpoint": "mv.example.com:8443",
            "dav_endpoint": "dav.example.com:8443",
            "nodes": [
                {"id": "pansou", "label": "找片搜索引擎", "sub": "本地可配置多渠道聚合", "status": "ok", "metric": "本地搜索在线 · 18 ms"},
                {"id": "openlist", "label": "多网盘自动同步", "sub": "移动云盘为主 + 备用盘", "status": "ok", "metric": "大文件分片稳定上传"},
                {"id": "casx", "label": "核心片库整理引擎", "sub": "自动转存与生成只读目录", "status": "ok", "metric": "11,842 部影片 · 零误删"},
                {"id": "nginx", "label": "官方 302 直连看片入口", "sub": "防扫描限速 · 隐藏后台", "status": "ok", "metric": "38 ms · 拖动进度正常"},
                {"id": "cdn139", "label": "移动云盘官方直连", "sub": "视频直接发往播放器", "status": "ok", "metric": "不占家里宽带上传流量"},
                {"id": "strm", "label": "只读片库与播放器", "sub": "dav.example.com/dav/", "status": "error" if paused else "ok", "metric": "只读防误删 · 64 集预告"},
                {"id": "pilot", "label": "独立测试播放通道", "sub": "仅限指定测试设备使用", "status": "ok" if _DEMO_PILOT_ENABLED else "idle", "metric": "已授权 3 台测试设备" if _DEMO_PILOT_ENABLED else "当前已关闭"},
            ],
        },
    }


def get_demo_health_and_jobs() -> dict[str, Any]:
    checks = _demo_53_checks()
    jobs = _demo_jobs()
    return {
        "mode": "demo",
        "updated_at": time.time() - 42,
        "checks": checks,
        "counts": {
            "total": len(checks),
            "ok": sum(1 for c in checks if c["level"] == "ok"),
            "warn": sum(1 for c in checks if c["level"] == "warn"),
            "err": sum(1 for c in checks if c["level"] == "err"),
        },
        "jobs": jobs,
        "jobs_summary": {
            "total": 288,
            "ok": 274,
            "finding": 8,
            "failed": 2,
            "busy": 3,
            "blocked": 1,
            "timeout": 1,
            "success_rate": 98.9,
        },
    }


def get_demo_media_pipeline() -> dict[str, Any]:
    media_items = [
        {
            "id": "demo-01",
            "title": "深空观测站：轨道纪元",
            "subtitle": "ORBITAL MERIDIAN",
            "year": 2026,
            "category": "科幻剧集",
            "resolution": "4K HDR10+",
            "source": "移动云盘直存",
            "episodes_done": 10,
            "episodes_total": 12,
            "status": "airing",
            "audit": "verified",
            "size_gb": 54.2,
            "theme": "orbital",
        },
        {
            "id": "demo-02",
            "title": "静默海沟：万米声呐",
            "subtitle": "ABYSSAL BATHYMETRY",
            "year": 2026,
            "category": "自然纪录片",
            "resolution": "4K REMUX",
            "source": "移动云盘直存",
            "episodes_done": 6,
            "episodes_total": 6,
            "status": "completed",
            "audit": "verified",
            "size_gb": 86.4,
            "theme": "bathymetry",
        },
        {
            "id": "demo-03",
            "title": "极昼子午线",
            "subtitle": "SOLSTICE PROTOCOL",
            "year": 2025,
            "category": "科幻电影",
            "resolution": "4K DV Atmos",
            "source": "移动云盘直存",
            "episodes_done": 1,
            "episodes_total": 1,
            "status": "completed",
            "audit": "verified",
            "size_gb": 61.8,
            "theme": "solstice",
        },
        {
            "id": "demo-04",
            "title": "黑曜石塔：零号协议",
            "subtitle": "OBSIDIAN MONOLITH",
            "year": 2026,
            "category": "悬疑剧集",
            "resolution": "4K WEB-DL",
            "source": "多盘补源中转",
            "episodes_done": 8,
            "episodes_total": 16,
            "status": "relaying",
            "audit": "verified",
            "size_gb": 39.6,
            "theme": "monolith",
        },
        {
            "id": "demo-05",
            "title": "北纬七十度气象志",
            "subtitle": "ARCTIC TOPOGRAPHY",
            "year": 2025,
            "category": "人文纪录片",
            "resolution": "4K UHD",
            "source": "移动云盘直存",
            "episodes_done": 4,
            "episodes_total": 4,
            "status": "completed",
            "audit": "verified",
            "size_gb": 44.1,
            "theme": "topography",
        },
        {
            "id": "demo-06",
            "title": "脉冲回声：无线电史诗",
            "subtitle": "CARRIER WAVEFORM",
            "year": 2026,
            "category": "科技剧集",
            "resolution": "4K HDR",
            "source": "多盘补源中转",
            "episodes_done": 9,
            "episodes_total": 10,
            "status": "stalled",
            "audit": "gap_queued",
            "size_gb": 47.5,
            "theme": "waveform",
        },
        {
            "id": "demo-07",
            "title": "赤道天梯建造档案",
            "subtitle": "EQUATORIAL HORIZON",
            "year": 2026,
            "category": "工程纪录片",
            "resolution": "4K 60FPS",
            "source": "移动云盘直存",
            "episodes_done": 5,
            "episodes_total": 8,
            "status": "airing",
            "audit": "verified",
            "size_gb": 36.9,
            "theme": "horizon",
        },
        {
            "id": "demo-08",
            "title": "星历零年：漂流观测",
            "subtitle": "CELESTIAL MERIDIAN",
            "year": 2025,
            "category": "动画剧集",
            "resolution": "4K 10Bit",
            "source": "测试通道片源",
            "episodes_done": 24,
            "episodes_total": 24,
            "status": "completed",
            "audit": "restricted_queued",
            "size_gb": 72.3,
            "theme": "meridian",
        },
    ]
    base_queue = [
        {
            "job_id": "sync-903",
            "title": "黑曜石塔：零号协议 第 9-10 集",
            "provider": "备用盘 -> 移动云盘",
            "status": "uploading",
            "priority": "high",
            "size_gb": 9.8,
            "progress_pct": 68,
        },
        {
            "job_id": "sync-902",
            "title": "脉冲回声：无线电史诗 第 9 集（缺集补齐）",
            "provider": "第三盘 -> 移动云盘",
            "status": "queued",
            "priority": "high",
            "size_gb": 4.9,
            "progress_pct": 0,
        },
        {
            "job_id": "sync-901",
            "title": "星历零年：漂流观测 第 17 集（受限片源替换）",
            "provider": "移动云盘直存",
            "status": "verifying",
            "priority": "normal",
            "size_gb": 3.2,
            "progress_pct": 94,
        },
    ]
    return {
        "mode": "demo",
        "media_items": media_items,
        "available_statuses": ["airing", "relaying", "stalled", "completed"],
        "relay_queue": copy.deepcopy(_DEMO_VOD_QUEUE) + base_queue,
        "pilot_enabled": _DEMO_PILOT_ENABLED,
        "strm_total": 11842,
        "restricted_count": 3,
    }
