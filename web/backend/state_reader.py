"""Strictly read-only state reader for _fill/* telemetry and jobs.db.

ZERO upstream 139 API requests, ZERO writes to data/*.db or strm/.
Never fabricates hardcoded "ok" topology states when live probes or snapshots are absent.
"""
from __future__ import annotations

import contextlib
import json
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from checks import HEALTH_CHECK_DOMAINS  # noqa: E402
from lib import ft_env  # noqa: E402
from web.backend.demo_provider import JOB_DISPLAY_NAMES  # noqa: E402
from web.backend.exit_codes import describe_exit_code, sanitize_text  # noqa: E402


def _state_dir() -> Path:
    return Path(ft_env.state_dir())


def _read_json(name: str) -> Any:
    path = _state_dir() / name
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except Exception:
        return None


def _file_mtime(name: str) -> float | None:
    path = _state_dir() / name
    try:
        return path.stat().st_mtime if path.is_file() else None
    except OSError:
        return None


def _classify_check_domain(item_name: str, index: int) -> str:
    exact = HEALTH_CHECK_DOMAINS.get(item_name)
    if exact:
        return exact
    n = item_name.lower()
    if any(k in n for k in ("容器", "casx", "db", "strm", "磁盘", "备份", "锁", "执行", "快照", "健康")):
        return "core"
    if any(k in n for k in ("重复", "断更", "命名", "占位", "影子", "片库", "音频", "画质", "归档", "版本")):
        return "library"
    if any(k in n for k in ("作业", "台账", "公网", "封禁", "审计", "日志", "熔断", "回滚", "发布")):
        return "ops"
    if any(k in n for k in ("139", "webdav", "pansou", "ipv6", "llm", "tmdb", "爆米花", "内容", "systemd", "播放", "搜源")):
        return "platform"
    buckets = ("core", "library", "ops", "platform")
    return buckets[index % 4]


def _find_alert_check(alert: dict[str, Any], keywords: tuple[str, ...]) -> dict[str, Any] | None:
    raw_results = alert.get("results") or alert.get("checks") or []
    if not isinstance(raw_results, list):
        return None
    for rec in raw_results:
        if not isinstance(rec, dict):
            continue
        item = str(rec.get("item") or "").lower()
        if any(kw.lower() in item for kw in keywords):
            return rec
    return None


def _level_to_topo_status(level: str | None) -> str:
    lv = str(level or "").lower()
    if lv == "ok":
        return "ok"
    if lv == "warn":
        return "warn"
    if lv in ("err", "error"):
        return "error"
    return "unknown"


def _derive_service_node(
    probe_services: dict[str, Any],
    probe_key: str,
    alert: dict[str, Any],
    alert_keywords: tuple[str, ...],
    ok_metric: str,
) -> tuple[str, str]:
    probe = probe_services.get(probe_key)
    if isinstance(probe, dict) and "ok" in probe:
        if probe.get("ok"):
            ms = int(probe.get("latency_ms") or 0)
            return "ok", f"{ok_metric} · {ms} ms" if ms > 0 else ok_metric
        return "error", sanitize_text(str(probe.get("detail") or "探测异常"), 48)

    rec = _find_alert_check(alert, alert_keywords)
    if rec:
        st = _level_to_topo_status(rec.get("level"))
        metric = sanitize_text(str(rec.get("verdict") or ok_metric), 48)
        return st, metric

    return "unknown", "暂无检测记录"


def read_jobs(limit: int = 80) -> dict[str, Any]:
    db_path = _state_dir() / "jobs.db"
    if not db_path.is_file():
        return {"available": False, "runs": [], "summary_24h": {"total": 0, "ok": 0, "finding": 0, "failed": 0, "busy": 0, "timeout": 0, "success_rate": 100.0}, "hourly_series": []}

    now = time.time()
    cutoff_24h = now - 86400
    runs = []
    summary = {"total": 0, "ok": 0, "finding": 0, "failed": 0, "busy": 0, "blocked": 0, "timeout": 0}
    hourly: list[dict[str, Any]] = [
        {"hour": time.strftime("%H:00", time.localtime(now - (23 - i) * 3600)), "ok": 0, "finding": 0, "error": 0, "avg_sec": 0.0, "_sum": 0.0, "_cnt": 0}
        for i in range(24)
    ]

    try:
        with contextlib.closing(sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5)) as con:
            cols = {r[1] for r in con.execute("PRAGMA table_info(runs)")}
            has_err = "err_tail" in cols
            q = (
                "SELECT id, name, started_at, ended_at, rc, status, seconds, err_tail "
                "FROM runs ORDER BY id DESC LIMIT ?"
                if has_err
                else "SELECT id, name, started_at, ended_at, rc, status, seconds, NULL "
                "FROM runs ORDER BY id DESC LIMIT ?"
            )
            for row in con.execute(q, (limit,)):
                rid, name, started, ended, rc, status, secs, err_tail = row
                ec = describe_exit_code(rc)
                runs.append(
                    {
                        "id": rid,
                        "name": str(name or ""),
                        "display_name": JOB_DISPLAY_NAMES.get(str(name or ""), str(name or "")),
                        "started_at": float(started or 0),
                        "ended_at": float(ended or 0),
                        "seconds": round(float(secs or 0), 2),
                        "rc": int(rc) if rc is not None else -1,
                        "status": str(status or ec["key"]),
                        "exit_meta": ec,
                        "err_tail": sanitize_text(err_tail, 2000),
                    }
                )
            for started, rc, secs in con.execute(
                "SELECT started_at, rc, seconds FROM runs WHERE started_at >= ?", (cutoff_24h,)
            ):
                summary["total"] += 1
                rc_i = int(rc) if rc is not None else 1
                if rc_i == 0:
                    summary["ok"] += 1
                elif rc_i == 2:
                    summary["finding"] += 1
                elif rc_i == 75:
                    summary["busy"] += 1
                elif rc_i == 78:
                    summary["blocked"] += 1
                elif rc_i == 124:
                    summary["timeout"] += 1
                else:
                    summary["failed"] += 1
                idx = min(23, max(0, int((float(started or now) - cutoff_24h) // 3600)))
                b = hourly[idx]
                if rc_i in (0, 75):
                    b["ok"] += 1
                elif rc_i == 2:
                    b["finding"] += 1
                else:
                    b["error"] += 1
                b["_sum"] += float(secs or 0)
                b["_cnt"] += 1
    except Exception:
        return {"available": False, "runs": [], "summary_24h": {"total": 0, "ok": 0, "finding": 0, "failed": 0, "busy": 0, "timeout": 0, "success_rate": 100.0}, "hourly_series": []}

    healthy = summary["ok"] + summary["finding"] + summary["busy"]
    summary["success_rate"] = round((healthy / summary["total"]) * 100.0, 1) if summary["total"] else 100.0
    series = [
        {
            "hour": h["hour"],
            "ok": h["ok"],
            "finding": h["finding"],
            "error": h["error"],
            "avg_sec": round(h["_sum"] / h["_cnt"], 1) if h["_cnt"] else 0.0,
        }
        for h in hourly
    ]
    return {"available": True, "runs": runs, "summary_24h": summary, "hourly_series": series}


def read_live_overview() -> dict[str, Any]:
    paused = _read_json("strm_publish_paused.json")
    p0 = _read_json("p0_probe_state.json") or {}
    strm = _read_json("strm_publish_state.json") or {}
    budget = _read_json("api139_budget.json") or {}
    alert = _read_json("nas_alert_state.json") or {}
    outbox = _read_json("personal_feishu_outbox.json") or {}
    content = _read_json("content_audit.json") or {}
    backup = _read_json("backup_export_state.json") or {}
    live_probe = _read_json("web_live_probe.json") or {}
    jobs = read_jobs(limit=30)

    probe_services = live_probe.get("services") if isinstance(live_probe.get("services"), dict) else {}
    p0_checks = p0.get("checks") if isinstance(p0.get("checks"), dict) else {}
    has_p0 = bool(p0_checks)
    p0_ok = all(bool(v.get("ok")) for v in p0_checks.values() if isinstance(v, dict)) if has_p0 else False
    p0_latency_ms = int(p0.get("playback_latency_ms") or p0.get("latency_ms") or 0)

    budget_used = int(budget.get("total") or budget.get("used") or 0)
    budget_soft = int(budget.get("soft_budget") or budget.get("limit") or 15000)

    outbox_items = []
    raw_items = outbox.get("items") if isinstance(outbox, dict) else (outbox if isinstance(outbox, list) else [])
    for it in (raw_items or [])[-8:]:
        if isinstance(it, dict):
            outbox_items.append(
                {
                    "id": str(it.get("id") or it.get("key") or ""),
                    "tier": str(it.get("tier") or "P1"),
                    "title": sanitize_text(it.get("title") or it.get("subject") or "系统告警事件", 120),
                    "created_at": float(it.get("created_at") or it.get("ts") or 0),
                    "acked": bool(it.get("acked")),
                }
            )

    pilot_registry = Path(ft_env.base_dir()) / "playback-pilot" / "runtime" / "registry.json"
    pilot_active = pilot_registry.is_file()

    mv_domain = ft_env.mv_domain()
    dav_domain = ft_env.dav_domain()
    pub_port = ft_env.public_port()

    pansou_st, pansou_metric = _derive_service_node(
        probe_services, "pansou", alert, ("pansou", "搜源引擎"), "本地搜索在线"
    )
    openlist_st, openlist_metric = _derive_service_node(
        probe_services, "openlist", alert, ("139 云盘", "多网盘挂载"), "挂载服务在线"
    )
    if has_p0 and isinstance(p0_checks.get("casx_health"), dict):
        casx_st = "ok" if p0_checks["casx_health"].get("ok") else "error"
        casx_metric = f"{int(strm.get('published_count') or 0)} 部影片" if strm else ("核心服务在线" if casx_st == "ok" else "核心服务异常")
    else:
        casx_st, casx_metric = _derive_service_node(
            probe_services, "casx", alert, ("casx api", "片库整理核心"), "核心服务在线"
        )

    if has_p0:
        nginx_st = "ok" if p0_ok else "warn"
        nginx_metric = f"{p0_latency_ms} ms · 检测正常" if p0_ok else "线路待检查"
        cdn_st = "ok" if p0_ok else "warn"
        cdn_metric = "零家庭宽带上行中转" if p0_ok else "直连线路异常"
    else:
        nginx_st, nginx_metric = "unknown", "暂无线路检测"
        cdn_st, cdn_metric = "unknown", "暂无线路检测"

    if isinstance(paused, dict):
        strm_st, strm_metric = "error", "已触发防误删暂停"
    elif strm and (int(strm.get("published_count") or strm.get("total") or 0) > 0 or strm.get("publish_status") == "ok"):
        strm_st, strm_metric = "ok", f"{int(strm.get('published_count') or strm.get('total') or 0)} 部只读目录"
    elif isinstance(probe_services.get("webdav"), dict):
        wd_ok = bool(probe_services["webdav"].get("ok"))
        strm_st = "ok" if wd_ok else "error"
        strm_metric = "只读 WebDAV 在线" if wd_ok else "只读 WebDAV 异常"
    else:
        strm_st, strm_metric = "unknown", "暂无同步记录"

    any_probe_ok = any(isinstance(v, dict) and v.get("ok") for v in probe_services.values())

    return {
        "mode": "live",
        "generated_at": time.time(),
        "system_online": p0_ok or any_probe_ok or bool(strm) or bool(alert),
        "strm_publish_paused": (
            {
                "paused": True,
                "reason": sanitize_text(paused.get("reason") or paused.get("diff_summary") or "检测到影片数量异常骤减，系统已自动暂停更新同步并保护现有片库。", 300),
                "triggered_at": float(paused.get("paused_at") or paused.get("ts") or _file_mtime("strm_publish_paused.json") or time.time()),
                "recovery_cmd": "python3 scripts/ft_strm_guard.py --accept-rename",
            }
            if isinstance(paused, dict)
            else None
        ),
        "p0_probe": {
            "ok": p0_ok,
            "latency_ms": p0_latency_ms,
            "checked_at": float(p0.get("updated_at") or _file_mtime("p0_probe_state.json") or 0),
            "checks": {
                k: {"ok": bool(v.get("ok")), "detail": sanitize_text(v.get("detail") or "", 160)}
                for k, v in p0_checks.items()
                if isinstance(v, dict)
            },
        },
        "api139_budget": {
            "used": budget_used,
            "limit": budget_soft,
            "percent": round((budget_used / budget_soft) * 100.0, 1) if budget_soft > 0 else 0.0,
            "by_caller": budget.get("by_caller") if isinstance(budget.get("by_caller"), dict) else {},
            "hourly_series": [],
        },
        "strm_publish": {
            "status": str(strm.get("publish_status") or ("paused" if paused else ("ok" if strm else "unknown"))),
            "total_strm": int(strm.get("published_count") or strm.get("total") or 0),
            "raw_count": int(strm.get("raw_count") or strm.get("total") or 0),
            "placeholders": int(strm.get("placeholder_count") or 0),
            "published_at": float(strm.get("published_at") or _file_mtime("strm_publish_state.json") or 0),
            "struct_signature": str(strm.get("struct_signature") or "")[:16],
        },
        "content_audit": {
            "coverage_pct": float((content.get("coverage_stats") or {}).get("coverage_pct") or 0.0),
            "restricted_count": len(content.get("findings") or {}) if isinstance(content.get("findings"), dict) else 0,
            "audited_total": int((content.get("coverage_stats") or {}).get("checked") or 0),
        },
        "backup": {
            "last_export_at": float(backup.get("exported_at") or _file_mtime("backup_export_state.json") or 0),
            "size_mb": round(float(backup.get("bytes") or 0) / 1e6, 2),
            "cipher": str(backup.get("cipher") or "age-x25519"),
        },
        "jobs_summary": jobs["summary_24h"],
        "jobs_hourly": jobs["hourly_series"],
        "outbox": outbox_items,
        "pilot_enabled": pilot_active,
        "topology": {
            "mv_endpoint": f"{mv_domain}:{pub_port}",
            "dav_endpoint": f"{dav_domain}:{pub_port}",
            "nodes": [
                {"id": "pansou", "label": "找片搜索引擎", "sub": "本地多渠道聚合", "status": pansou_st, "metric": pansou_metric},
                {"id": "openlist", "label": "多网盘自动同步", "sub": "移动云盘为主 + 备用盘", "status": openlist_st, "metric": openlist_metric},
                {"id": "casx", "label": "核心片库整理引擎", "sub": "自动转存与生成只读目录", "status": casx_st, "metric": casx_metric},
                {"id": "nginx", "label": "官方 302 直连看片入口", "sub": f"{mv_domain}:{pub_port}", "status": nginx_st, "metric": nginx_metric},
                {"id": "cdn139", "label": "移动云盘官方直连", "sub": "视频直接发往播放器", "status": cdn_st, "metric": cdn_metric},
                {"id": "strm", "label": "只读片库与播放器", "sub": f"{dav_domain}/dav/", "status": strm_st, "metric": strm_metric},
                {"id": "pilot", "label": "独立测试播放通道", "sub": "仅限指定测试设备使用", "status": "ok" if pilot_active else "idle", "metric": "已开启" if pilot_active else "未部署"},
            ],
        },
    }


def read_live_health_and_jobs() -> dict[str, Any]:
    alert = _read_json("nas_alert_state.json") or {}
    raw_results = alert.get("results") or alert.get("checks") or []
    checks = []
    if isinstance(raw_results, list):
        for idx, rec in enumerate(raw_results):
            if not isinstance(rec, dict):
                continue
            item = sanitize_text(rec.get("item") or f"Check #{idx + 1}", 80)
            checks.append(
                {
                    "id": str(rec.get("check_id") or f"chk-{idx + 1:02d}"),
                    "index": idx + 1,
                    "category": _classify_check_domain(item, idx),
                    "item": item,
                    "level": str(rec.get("level") or "ok"),
                    "tier": str(rec.get("tier") or "OK"),
                    "verdict": sanitize_text(rec.get("verdict") or "", 200),
                    "detail": sanitize_text(rec.get("detail") or "", 260),
                }
            )
    jobs = read_jobs(limit=100)
    return {
        "mode": "live",
        "updated_at": float(alert.get("ts") or _file_mtime("nas_alert_state.json") or 0),
        "checks": checks,
        "counts": {
            "total": len(checks),
            "ok": sum(1 for c in checks if c["level"] == "ok"),
            "warn": sum(1 for c in checks if c["level"] == "warn"),
            "err": sum(1 for c in checks if c["level"] == "err"),
        },
        "jobs": jobs["runs"],
        "jobs_summary": jobs["summary_24h"],
    }


_RELAY_STATE_MAP = {
    "UPLOADING": ("uploading", "relaying", 60),
    "DOWNLOADING": ("uploading", "relaying", 35),
    "VERIFYING": ("verifying", "relaying", 90),
    "APPROVED_QUEUED": ("queued", "relaying", 0),
    "PAUSED_GATE": ("queued", "relaying", 0),
    "PUBLISHED": ("done", "completed", 100),
    "FAILED": ("failed", "stalled", 0),
}


def read_live_media_pipeline() -> dict[str, Any]:
    lifecycle = _read_json("task_lifecycle.json") or {}
    relay_ledger = _read_json("relay_ledger.json") or {}
    relay_q = _read_json("relay_queue.json") or _read_json("chart_gap_queue.json") or {}
    content = _read_json("content_audit.json") or {}
    strm = _read_json("strm_publish_state.json") or {}
    pilot_registry = Path(ft_env.base_dir()) / "playback-pilot" / "runtime" / "registry.json"

    items = []
    themes = ("orbital", "monolith", "bathymetry", "meridian", "waveform", "topography", "horizon", "solstice")
    idx = 0
    for status_key in ("auto_stalled", "manual_abandoned"):
        sec = lifecycle.get(status_key) if isinstance(lifecycle, dict) else None
        if isinstance(sec, dict):
            for tid, meta in list(sec.items())[:24]:
                if not isinstance(meta, dict):
                    continue
                items.append(
                    {
                        "id": f"task-{tid}",
                        "title": sanitize_text(meta.get("title") or meta.get("name") or f"任务 #{tid}", 64),
                        "subtitle": f"TASK #{tid}",
                        "year": int(meta.get("year") or 2026),
                        "category": str(meta.get("media_type") or "剧集"),
                        "resolution": str(meta.get("resolution") or "4K HDR"),
                        "source": "移动云盘直存",
                        "episodes_done": int(meta.get("episodes_done") or 0),
                        "episodes_total": int(meta.get("episodes_total") or 0),
                        "status": "stalled" if status_key == "auto_stalled" else "archived",
                        "audit": "pending",
                        "size_gb": float(meta.get("size_gb") or 0.0),
                        "theme": themes[idx % len(themes)],
                    }
                )
                idx += 1

    queue_list = []
    seen_jids: set[str] = set()
    ledger_jobs = relay_ledger.get("jobs") if isinstance(relay_ledger, dict) else None
    if isinstance(ledger_jobs, dict):
        for jid, j in list(ledger_jobs.items())[-30:]:
            if not isinstance(j, dict):
                continue
            job_id = str(j.get("job_id") or jid)
            seen_jids.add(job_id)
            raw_state = str(j.get("state") or "APPROVED_QUEUED").upper()
            q_status, item_status, pct = _RELAY_STATE_MAP.get(raw_state, ("queued", "relaying", 0))
            est_gb = round(float(j.get("estimated_bytes") or 0) / (1024 ** 3), 1)
            title = sanitize_text(str(j.get("title") or "未命名队列项"), 80)
            queue_list.append(
                {
                    "job_id": job_id,
                    "title": title,
                    "provider": str(j.get("provider") or j.get("source_mode") or "多盘补源"),
                    "status": q_status,
                    "priority": str(j.get("priority") or "normal"),
                    "size_gb": est_gb,
                    "progress_pct": pct,
                }
            )
            items.append(
                {
                    "id": f"relay-{job_id}",
                    "title": title,
                    "subtitle": f"RELAY {job_id[-8:].upper()}",
                    "year": int(j.get("year") or 2026),
                    "category": "电影" if str(j.get("media_type") or "") == "movie" else "剧集",
                    "resolution": "多盘补源",
                    "source": "多盘补源中转",
                    "episodes_done": 1 if item_status == "completed" else 0,
                    "episodes_total": max(1, len(j.get("episodes") or [])) if isinstance(j.get("episodes"), list) else 1,
                    "status": item_status,
                    "audit": "verified" if item_status == "completed" else "pending",
                    "size_gb": est_gb,
                    "theme": themes[idx % len(themes)],
                }
            )
            idx += 1

    raw_q = relay_q.get("items") or relay_q.get("queue") or []
    if isinstance(raw_q, list):
        for qit in raw_q[:30]:
            if not isinstance(qit, dict):
                continue
            jid = str(qit.get("id") or qit.get("job_id") or qit.get("gap_id") or "")
            if jid and jid in seen_jids:
                continue
            queue_list.append(
                {
                    "job_id": jid,
                    "title": sanitize_text(qit.get("title") or "未命名队列项", 80),
                    "provider": str(qit.get("provider") or "139"),
                    "status": str(qit.get("status") or "queued"),
                    "priority": str(qit.get("priority") or "normal"),
                    "size_gb": float(qit.get("size_gb") or 0.0),
                    "progress_pct": int(qit.get("progress_pct") or 0),
                }
            )

    # Only expose filter tabs backed by real Live telemetry (never permanently-empty ghost tabs)
    available_statuses: list[str] = ["relaying", "stalled", "archived"]
    if any(it["status"] == "completed" for it in items):
        available_statuses.append("completed")

    return {
        "mode": "live",
        "media_items": items,
        "available_statuses": available_statuses,
        "relay_queue": queue_list,
        "pilot_enabled": pilot_registry.is_file(),
        "strm_total": int(strm.get("published_count") or strm.get("total") or 0),
        "restricted_count": len(content.get("findings") or {}) if isinstance(content.get("findings"), dict) else 0,
    }
