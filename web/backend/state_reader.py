"""Strictly read-only state reader for _fill/* telemetry and jobs.db.

ZERO upstream 139 API requests, ZERO writes to data/*.db or strm/.
"""
from __future__ import annotations

import contextlib
import json
import os
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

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
    jobs = read_jobs(limit=30)

    p0_checks = p0.get("checks") if isinstance(p0.get("checks"), dict) else {}
    p0_ok = all(bool(v.get("ok")) for v in p0_checks.values() if isinstance(v, dict)) if p0_checks else False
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

    return {
        "mode": "live",
        "generated_at": time.time(),
        "system_online": p0_ok or bool(strm) or bool(alert),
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
            "status": str(strm.get("publish_status") or ("paused" if paused else "ok")),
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
                {"id": "pansou", "label": "找片搜索引擎", "sub": "本地多渠道聚合", "status": "ok", "metric": "本地搜索在线"},
                {"id": "openlist", "label": "多网盘自动同步", "sub": "移动云盘为主 + 备用盘", "status": "ok", "metric": "大文件分片上传"},
                {"id": "casx", "label": "核心片库整理引擎", "sub": "自动转存与生成只读目录", "status": "ok" if p0_ok else "warn", "metric": f"{int(strm.get('published_count') or 0)} 部影片"},
                {"id": "nginx", "label": "免流直连看片入口", "sub": f"{mv_domain}:{pub_port}", "status": "ok" if p0_ok else "warn", "metric": f"{p0_latency_ms} ms · 检测正常" if p0_ok else "线路待检查"},
                {"id": "cdn139", "label": "移动云盘官方直连", "sub": "视频直接发往播放器", "status": "ok" if p0_ok else "warn", "metric": "不占家里宽带上传"},
                {"id": "strm", "label": "只读片库与播放器", "sub": f"{dav_domain}/dav/", "status": "error" if paused else "ok", "metric": "只读防误删目录"},
                {"id": "pilot", "label": "独立测试播放通道", "sub": "仅限指定测试设备使用", "status": "ok" if pilot_active else "idle", "metric": "已开启" if pilot_active else "当前已关闭"},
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


def read_live_media_pipeline() -> dict[str, Any]:
    lifecycle = _read_json("task_lifecycle.json") or {}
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
    raw_q = relay_q.get("items") or relay_q.get("queue") or []
    if isinstance(raw_q, list):
        for qit in raw_q[:30]:
            if isinstance(qit, dict):
                queue_list.append(
                    {
                        "job_id": str(qit.get("id") or qit.get("job_id") or ""),
                        "title": sanitize_text(qit.get("title") or "未命名队列项", 80),
                        "provider": str(qit.get("provider") or "139"),
                        "status": str(qit.get("status") or "queued"),
                        "priority": str(qit.get("priority") or "normal"),
                        "size_gb": float(qit.get("size_gb") or 0.0),
                        "progress_pct": int(qit.get("progress_pct") or 0),
                    }
                )

    return {
        "mode": "live",
        "media_items": items,
        "relay_queue": queue_list,
        "pilot_enabled": pilot_registry.is_file(),
        "strm_total": int(strm.get("published_count") or strm.get("total") or 0),
        "restricted_count": len(content.get("findings") or {}) if isinstance(content.get("findings"), dict) else 0,
    }
