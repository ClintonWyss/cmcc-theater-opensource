"""High-fidelity DEMO_MODE=true data provider (zero Emoji, zero PII, zero copyrighted assets)."""
from __future__ import annotations

import copy
import time
from typing import Any

from web.backend.exit_codes import describe_exit_code

_DEMO_CIRCUIT_BREAKER_ON: bool = False
_DEMO_PILOT_ENABLED: bool = True
_DEMO_VOD_QUEUE: list[dict[str, Any]] = []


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
    job_id = f"relay-{len(_DEMO_VOD_QUEUE) + 904}"
    entry = {
        "job_id": job_id,
        "title": title,
        "provider": "139 DIRECT",
        "status": "queued",
        "priority": priority,
        "size_gb": 18.4 if media_type == "movie" else 42.0,
        "progress_pct": 0,
    }
    _DEMO_VOD_QUEUE.insert(0, entry)
    return entry


def _demo_50_checks() -> list[dict[str, Any]]:
    """50 realistic modular checks split across core(15), library(12), ops(8), platform(15)."""
    raw: list[tuple[str, str, str, str, str, str]] = [
        # --- CORE (15) ---
        ("core", "CASX 容器与健康接口", "ok", "OK", "HTTP 200 | db_connected=true | 进程健康", "127.0.0.1:5115/api/health 响应 4 ms"),
        ("core", "OpenList 后端容器", "ok", "OK", "HTTP 200 pong | /139 与辅助盘挂载在线", "127.0.0.1:5245 内存 214 MiB / 1024 MiB"),
        ("core", "STRM 数量与完整性", "ok", "OK", "11,842 条已发布 STRM 格式校验 100% 通过", "电影 2,418 | 剧集 6,120 | 动漫 3,304"),
        ("core", "双缓冲发布一致性", "ok", "OK", "strm_raw 与 strm 差量 0 | 保留 64 条前瞻占位", "最近零重写短路，mtime 完整保留"),
        ("core", "CASX SQLite WAL 体积", "ok", "OK", "app.db 21.4 MB | dl302.db 3.8 MB", "最近 VACUUM 于 05:12 CST 完成"),
        ("core", "任务执行失败率 (24h)", "ok", "OK", "失败率 1.8% (远低于 25% 告警阈值)", "最近 24h 共 278 次执行，273 次健康"),
        ("core", "数据库留存瘦身", "ok", "OK", "EXEC 留存 8d / PLAYBACK 14d / 探针 2d", "casx_db_retention 正常执行"),
        ("core", "writer.lock 锁健康", "ok", "OK", "无死锁残留 | 最近持锁最大 6.2s", "_fill/writer.lock 活跃正常"),
        ("core", "云端快照完整性", "ok", "OK", "sizes139.json 更新于 3.4h 前 | 覆盖 11,778 文件", "3 并发 BFS 快照无截断"),
        ("core", "加密配置导出 (age)", "ok", "OK", "最新导出 06:20 CST | 2.34 MB | noswap tmpfs", "X25519 + ChaCha20-Poly1305 公钥校验通过"),
        ("core", "异机同步与恢复演练", "ok", "OK", "推送 2.1h 前 | 7 天端到端解密演练 2.4d 前通过", "4 个 SQLite integrity_check=ok"),
        ("core", "数据卷磁盘水位", "ok", "OK", "FT_DATA_VOLUME 已用 41.2% | 可用 542.8 GiB", "远高于 100 GiB 中转暂停红线"),
        ("core", "隔离中转目录权限", "ok", "OK", "_ft_transit 模式 0700 | 0 个超 24h 孤儿残留", "ft_transit_gc 每日 04:50 巡检干净"),
        ("core", "晨间维护 DAG 时效", "ok", "OK", "05:10 启动，耗时 412s 全部 12 阶段通过", "无孤儿写进程残留"),
        ("core", "工作流钩子联动同步", "ok", "OK", "hook_task_uids 与全部 48 个启用任务一致", "ft_workflow_sync 每小时对齐"),
        # --- LIBRARY (12) ---
        ("library", "全库同体积重复检测", "ok", "OK", "0 组同体积重复文件 | 0 组跨目录冲突", "dup3_audit 晨间只读扫描干净"),
        ("library", "异体积多版本待核对", "warn", "P2", "检出 2 组 4K/1080P 共存待人工确认保留策略", "归入 P2 周报汇总，不触发自动删片"),
        ("library", "非视频音频误入库拦截", "ok", "OK", "0 个 MP3/FLAC/压缩分卷误入库", "DEFAULT_MEDIA_GUARD_PATTERN 生效"),
        ("library", "追更静默断更审计", "ok", "OK", "活跃连载 48 部 | 0 部超 14 天无源断更", "已排除 manual_abandoned 归档项"),
        ("library", "官方已播集数停滞核验", "warn", "P2", "1 部连载剧存在 1 集中间缺口，已自动排入夜间中转队列", "ft_stall_audit 已调度 ft_stall_remediate"),
        ("library", "目录与剧集命名规范", "ok", "OK", "99.8% 符合 片名 (年份) {tmdb-id} - S01E## 规范", "ft_episode_normalize 0 字节重命名待办 0"),
        ("library", "前瞻占位影子审计", "ok", "OK", "64 条前瞻占位均已声明 | 0 条未声明孤儿占位", "ft_shadow_audit 一致性校验通过"),
        ("library", "删后回弹守门校验", "ok", "OK", "过去 24h 拦截 0 次旧规则回拉", "ft_rebound_guard 守护正常"),
        ("library", "年份与综艺策略门禁", "ok", "OK", "策略开关生效，0 条越界资源入库", "ft_yeargate / ft_varietygate 巡检正常"),
        ("library", "已完结任务自动归档", "ok", "OK", "3 部本周完结且集齐剧集已平滑归档休眠", "降低 139 高频轮转压力"),
        ("library", "本地 NFO 与海报侧车", "ok", "OK", "覆盖率 98.6% | 本轮增量补全 14 个目录", "零云盘 API 消耗，适配主流播放器"),
        ("library", "外挂中文字幕补全", "ok", "OK", "新增 9 条 .zh.srt / .zh.ass 外挂字幕", "保留既有中字防覆写"),
        # --- OPS (8) ---
        ("ops", "调度作业台账 (jobs.db)", "ok", "OK", "26 条定时作业按周期健康运行 | 24h 超时 0 次", "最新心跳 38 秒前"),
        ("ops", "STRM 误删熔断守卫", "ok", "OK", "SHA-256 指纹稳定 | 24h/7d 高水位锚点正常", "ft_strm_guard 5 分钟周期守护中"),
        ("ops", "公网审计日志扫描封禁", "ok", "OK", "过去 24h 自动封禁 3 个恶意扫描 IPv6 /64 段", "无内部网桥探针误报"),
        ("ops", "Nginx 公网安全头与 Phase", "ok", "OK", "try_files PRECONTENT 生效 | 管理路径严格 404", "limit_req 与 public-deny.inc 顺序校验通过"),
        ("ops", "隔离播放侧车 (/pilot/)", "ok", "OK", "ft-playback-pilot:9011 /healthz=200 | 仅内部桥接", "当前已签发 3 台可撤销测试设备"),
        ("ops", "日志体积自动轮转瘦身", "ok", "OK", "所有日志文件均 < 5 MB | Nginx reopen 无丢行", "ft_log_trim 04:19 正常完成"),
        ("ops", "告警发件箱积压监控", "ok", "OK", "0 条未确认 P0 事件 | 1 条 P2 周报待投递", "服务端零外部凭据隔离完好"),
        ("ops", "长期可观测性滚动账本", "ok", "OK", "14 天连续观测窗口完整 | 0 缺失采样日", "ft_longterm_metrics 账本只增不改"),
        # --- PLATFORM (15) ---
        ("platform", "139 云盘令牌有效期", "ok", "OK", "主账号签发余量 27.4 天 | CASX 与 OpenList 已对齐", "脱敏账号 100****0000"),
        ("platform", "139 API 日调用预算", "ok", "OK", "今日已用 6,840 / 15,000 (45.6%) | 处于绿区", "watchdog 维持标准 10 分钟频次"),
        ("platform", "139 全局限流熔断器", "ok", "OK", "CircuitBreaker139 状态 CLOSED | 0 次 9596 触发", "过去 24h 无上游限流退避"),
        ("platform", "5 分钟 P0 探活 (302 Range 206)", "ok", "OK", "302 -> *.cmecloud.cn HTTP 206 64 KiB 验真通过", "端到端延迟 38 ms | 非受限提示片"),
        ("platform", "未播占位提示短片闭环", "ok", "OK", "/_unaired_notice.mp4 HTTP 206 | 字幕/NFO 透传 404", "无错误重定向污染字幕请求"),
        ("platform", "专职只读 WebDAV (ft-webdav)", "ok", "OK", "容器 /ping=pong | /dav/ 鉴权门控 401 | PROPFIND 207", "仅放行只读账号 media_reader，点文件 404"),
        ("platform", "公网 IPv6 TLS 入口", "ok", "OK", "mv 与 dav 双域名公开 AAAA 对齐 | TLSv1.3 证书有效", "剩余有效期 68 天"),
        ("platform", "正片内容轮检可用性", "ok", "OK", "30d 覆盖率 82.4% | 今日抽测 180 条均 206 可播", "已登记受限指纹 3 条均已入替换队列"),
        ("platform", "全网进度轮检覆盖", "warn", "P2", "本轮检查 48 部，待续查 4 部（预算内正常断点）", "下次定时窗自动续查"),
        ("platform", "PanSou 搜源引擎健康", "ok", "OK", "status=ok | 13 插件全部正常 | 0 异常插件", "内存 48 MiB / 640 MiB"),
        ("platform", "Bangumi + TMDB 排播同步", "ok", "OK", "airing_schedule.json 4.2h 前更新 | 高频窗 11 部", "非排播日自动降频至 12h"),
        ("platform", "三盘补源中转流水线", "ok", "OK", "夜间窗消化 3 部 (68.4 GiB) | 115 今日配额 1/5", "100 MiB 分片直传 100% 校验通过"),
        ("platform", "受限片指纹拦截与复测", "ok", "OK", "266,983B SHA-256 指纹拦截生效 | 本周复测 0 解封", "自动转入 ft.replacement.v1 替换队列"),
        ("platform", "LLM 名实校验门控", "ok", "OK", "已配置独立 .llm_env | 累计成功 142 / 降级 3", "超时自动 Fail-Open 回落确定性规则"),
        ("platform", "宿主机可选守护定时", "ok", "OK", "ipv6-guard.timer active | ft-backup-memory mounted", "noswap 512 MiB 内存区就绪"),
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
        (1038, "stall_audit", 980, 2, 38.4, "finding: 1 series detected with middle episode gap (S01E09 missing); queued into relay_night window."),
        (1037, "strm_recover", 1320, 0, 4.1, ""),
        (1036, "gapscan", 1840, 75, 0.04, "flock busy: /tmp/gapscan.lock held by active watchdog cycle; skipped safely (rc=75)."),
        (1035, "multisrc", 2460, 0, 22.8, ""),
        (1034, "nfo_sidecar", 3900, 0, 18.2, ""),
        (1033, "sub_fetcher", 5420, 2, 11.5, "finding: 2 episodes pending upstream subtitle release; 9 subtitles aligned cleanly."),
        (1032, "nas_alert", 7200, 0, 27.1, ""),
        (1031, "content_audit", 11400, 0, 142.3, ""),
        (1030, "relay_night", 19800, 0, 1842.0, ""),
        (1029, "morning_pipeline", 24200, 0, 412.6, ""),
        (1028, "backup_export", 28100, 0, 34.5, ""),
        (1027, "vod_delete_guard", 31500, 78, 0.08, "SAFETY_BLOCKED (rc=78): explicit confirmation token missing for delete request; no mutation performed."),
        (1026, "lagwatch", 36900, 124, 1200.0, "TIMEOUT (rc=124): process group terminated cleanly via SIGTERM after 1200s budget during upstream jitter."),
        (1025, "pansou_probe_retry", 43200, 1, 8.7, "ERROR (rc=1): ConnectionResetError on upstream plugin #14; auto-recovered on next scheduled cycle."),
    ]
    runs = []
    for rid, name, ago, rc, secs, err in specs:
        ec = describe_exit_code(rc)
        runs.append(
            {
                "id": rid,
                "name": name,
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
            "reason": "检测到 strm_raw 相比基线骤减 48 条 (>2% 批量误删红线)，已自动中止发布并从 last_good 快照保留现网可播目录。",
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
                "casx_health": {"ok": True, "detail": "HTTP 200 db_connected=true"},
                "ft_webdav": {"ok": True, "detail": "ping=pong gw=/dav/(401) PROPFIND=207 Range-GET=ok"},
                "ipv6_tls": {"ok": True, "detail": "per-host-public-AAAA mv=206+dav=401 TLS=ok"},
                "playback_302": {"ok": True, "detail": "302 -> *.cmecloud.cn HTTP 206 65536B (38 ms)"},
            },
        },
        "api139_budget": {
            "used": 6840,
            "limit": 15000,
            "percent": 45.6,
            "by_caller": {
                "watchdog": 2410,
                "snapshot139": 1620,
                "multisrc": 1180,
                "dl302_probe": 910,
                "relay_upload": 720,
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
            "cipher": "age-x25519-chacha20poly1305",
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
                "title": "stall_audit: 1 部剧集检测到中间缺集，已自动排入夜间三盘中转队列",
                "created_at": now - 980,
                "acked": True,
            },
            {
                "id": "evt-20261217-02",
                "tier": "P2",
                "title": "public_ban: 拦截 1 个高频 404 枚举 IPv6 /64 段并自动封禁 24h",
                "created_at": now - 4820,
                "acked": True,
            },
            {
                "id": "evt-20261217-03",
                "tier": "P2",
                "title": "relay_night: 夜间窗口完成 3 部 4K 资源 100 MiB 分片直传与 64 KiB Range 验真",
                "created_at": now - 19800,
                "acked": True,
            },
        ],
        "pilot_enabled": _DEMO_PILOT_ENABLED,
        "topology": {
            "mv_endpoint": "mv.example.com:8443",
            "dav_endpoint": "dav.example.com:8443",
            "nodes": [
                {"id": "pansou", "label": "PanSou 搜源聚合", "sub": "127.0.0.1:17080", "status": "ok", "metric": "13 插件 · 18 ms"},
                {"id": "openlist", "label": "OpenList / 三盘中转", "sub": "139 + 辅助盘 + 115", "status": "ok", "metric": "100 MiB 分片直传"},
                {"id": "casx", "label": "CASX + ft-webdav", "sub": "5115 / 5246 (rootless)", "status": "ok", "metric": "11,842 STRM · 0 误删"},
                {"id": "nginx", "label": "Nginx 302 免流网关", "sub": "IPv6 /64 限流 · PRECONTENT", "status": "ok", "metric": "38 ms · Range 206"},
                {"id": "cdn139", "label": "139 官方 CDN 直连", "sub": "*.cmecloud.cn (HTTP 302)", "status": "ok", "metric": "0 B/s 家庭上行中转"},
                {"id": "strm", "label": "双缓冲 STRM / 播放端", "sub": "dav.example.com/dav/", "status": "error" if paused else "ok", "metric": "只读 WebDAV · 64 占位"},
                {"id": "pilot", "label": "隔离侧车 /pilot/", "sub": "ft-net:9011 (无宿主端口)", "status": "ok" if _DEMO_PILOT_ENABLED else "idle", "metric": "3 设备已签发" if _DEMO_PILOT_ENABLED else "已停用"},
            ],
        },
    }


def get_demo_health_and_jobs() -> dict[str, Any]:
    checks = _demo_50_checks()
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
            "source": "139 DIRECT",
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
            "source": "139 DIRECT",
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
            "source": "139 DIRECT",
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
            "source": "3-DRIVE RELAY",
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
            "source": "139 DIRECT",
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
            "source": "3-DRIVE RELAY",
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
            "source": "139 DIRECT",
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
            "source": "PILOT",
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
            "job_id": "relay-903",
            "title": "黑曜石塔：零号协议 S01E09-E10",
            "provider": "SECONDARY -> 139",
            "status": "uploading",
            "priority": "high",
            "size_gb": 9.8,
            "progress_pct": 68,
        },
        {
            "job_id": "relay-902",
            "title": "脉冲回声：无线电史诗 S01E09 (缺集补齐)",
            "provider": "115 -> 139",
            "status": "queued",
            "priority": "high",
            "size_gb": 4.9,
            "progress_pct": 0,
        },
        {
            "job_id": "relay-901",
            "title": "星历零年：漂流观测 S01E17 (受限片替换)",
            "provider": "139 DIRECT",
            "status": "verifying",
            "priority": "normal",
            "size_gb": 3.2,
            "progress_pct": 94,
        },
    ]
    return {
        "mode": "demo",
        "media_items": media_items,
        "relay_queue": copy.deepcopy(_DEMO_VOD_QUEUE) + base_queue,
        "pilot_enabled": _DEMO_PILOT_ENABLED,
        "strm_total": 11842,
        "restricted_count": 3,
    }
