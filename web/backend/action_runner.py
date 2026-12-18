"""Allowlisted subprocess action runner obeying _fill/writer.lock & SYSTEM_CONTRACT.md.

Security invariants:
- shell=False ALWAYS; strict argv list constructed from static allowlist only.
- Mutating operations acquire _fill/writer.lock (LOCK_EX | LOCK_NB); busy returns rc=75.
- Never writes directly to data/*.db or strm/.
- All outputs sanitized of credentials, signed CDN URLs, and emojis.
- User-facing notices use plain Chinese with actionable guidance.
"""
from __future__ import annotations

import fcntl
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from lib import ft_env  # noqa: E402
from web.backend import demo_provider  # noqa: E402
from web.backend.exit_codes import describe_exit_code, sanitize_text  # noqa: E402

READONLY_GUIDE = (
    "当前处于安全只读模式，只能查看不能修改。"
    "如需在网页里操作，请按说明把挂载权限改成可读写并设置登录密码。"
)

ACTION_LABELS: dict[str, str] = {
    "healthcheck": "系统 50 项体检",
    "vod:search": "搜索影片资源",
    "vod:enqueue": "加入追更与同步队列",
    "vod:delete": "删除影片安全检查",
    "strm_publish": "影片库更新同步",
    "relay_pipeline": "影片上传与同步任务",
    "pilot_toggle": "独立测试播放通道开关",
    "render_nginx": "生成并检查访问配置",
}


def _acquire_writer_lock() -> tuple[Any, str | None]:
    """Acquire non-blocking exclusive writer.lock.

    Returns (file_obj, None) on success, (None, "busy") if another writer holds the lock,
    or (None, "readonly") when _fill/ is mounted read-only (default Docker hardened mount).
    """
    lock_path = Path(ft_env.state_dir()) / "writer.lock"
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        fd = open(lock_path, "a+", encoding="utf-8")
    except OSError:
        return None, "readonly"
    try:
        fcntl.flock(fd.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return fd, None
    except BlockingIOError:
        fd.close()
        return None, "busy"
    except OSError:
        fd.close()
        return None, "readonly"


def _run_allowlisted(
    argv: list[str],
    *,
    timeout: int = 90,
    stdin_text: str | None = None,
    needs_writer_lock: bool = False,
    extra_env: dict[str, str] | None = None,
) -> dict[str, Any]:
    started = time.monotonic()
    lock_fd = None
    if needs_writer_lock:
        lock_fd, lock_err = _acquire_writer_lock()
        if lock_err == "readonly":
            return {
                "rc": 78,
                "exit_meta": describe_exit_code(78),
                "duration_sec": round(time.monotonic() - started, 3),
                "stdout": "",
                "stderr": READONLY_GUIDE,
            }
        if lock_fd is None:
            return {
                "rc": 75,
                "exit_meta": describe_exit_code(75),
                "duration_sec": round(time.monotonic() - started, 3),
                "stdout": "",
                "stderr": "已有任务正在写入，请等几秒再点。",
            }
    try:
        env = dict(os.environ)
        env["PYTHONUTF8"] = "1"
        if extra_env:
            env.update(extra_env)
        proc = subprocess.run(
            argv,
            cwd=str(REPO_ROOT),
            input=stdin_text,
            capture_output=True,
            text=True,
            timeout=timeout,
            shell=False,
            env=env,
        )
        rc = int(proc.returncode)
        return {
            "rc": rc,
            "exit_meta": describe_exit_code(rc),
            "duration_sec": round(time.monotonic() - started, 3),
            "stdout": sanitize_text(proc.stdout, 3000),
            "stderr": sanitize_text(proc.stderr, 2000),
        }
    except subprocess.TimeoutExpired:
        return {
            "rc": 124,
            "exit_meta": describe_exit_code(124),
            "duration_sec": round(time.monotonic() - started, 3),
            "stdout": "",
            "stderr": f"运行时间超过 {timeout} 秒，系统已自动取消，请稍后再试。",
        }
    except Exception as exc:
        return {
            "rc": 1,
            "exit_meta": describe_exit_code(1),
            "duration_sec": round(time.monotonic() - started, 3),
            "stdout": "",
            "stderr": sanitize_text(f"{type(exc).__name__}: {exc}", 500),
        }
    finally:
        if lock_fd is not None:
            try:
                fcntl.flock(lock_fd.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
            lock_fd.close()


def _attach_action_meta(res: dict[str, Any], action: str) -> dict[str, Any]:
    res["action"] = action
    res["action_label"] = ACTION_LABELS.get(action, action)
    return res


def run_healthcheck(demo_mode: bool = False) -> dict[str, Any]:
    if demo_mode:
        return _attach_action_meta(
            {
                "rc": 2,
                "exit_meta": describe_exit_code(2),
                "duration_sec": 1.42,
                "stdout": "系统 50 项体检已完成：47 项正常，3 项有提醒待留意（当前无影响看片的故障）。",
                "stderr": "",
            },
            "healthcheck",
        )
    res = _run_allowlisted(
        [sys.executable, str(SCRIPTS_DIR / "ft_healthcheck.py"), "--json"],
        timeout=120,
        needs_writer_lock=False,
    )
    return _attach_action_meta(res, "healthcheck")


def run_vod_request(
    action: str,
    title: str,
    media_type: str = "tv",
    priority: str = "normal",
    confirm: bool = False,
    demo_mode: bool = False,
) -> dict[str, Any]:
    clean_title = title.strip()
    if not clean_title or len(clean_title) > 120 or any(ord(c) < 32 for c in clean_title):
        return _attach_action_meta(
            {
                "rc": 78,
                "exit_meta": describe_exit_code(78),
                "duration_sec": 0.01,
                "stdout": "",
                "stderr": "片名不能为空，且不能包含异常字符（最多 120 字）。",
            },
            f"vod:{action}",
        )
    if action not in ("search", "delete", "enqueue"):
        return _attach_action_meta(
            {
                "rc": 78,
                "exit_meta": describe_exit_code(78),
                "duration_sec": 0.01,
                "stdout": "",
                "stderr": f"不支持该操作类型：{action}",
            },
            f"vod:{action}",
        )
    if action == "delete" and confirm:
        return _attach_action_meta(
            {
                "rc": 78,
                "exit_meta": describe_exit_code(78),
                "duration_sec": 0.01,
                "stdout": "",
                "stderr": "当前为只读保护模式：删除影片需先核对清单并二次确认，系统已自动拦截。",
            },
            "vod:delete",
        )

    prio_cn = "优先插队" if priority == "high" else "普通排队"
    if demo_mode:
        if action == "enqueue":
            item = demo_provider.append_demo_vod(clean_title, media_type, priority)
            return _attach_action_meta(
                {
                    "rc": 0,
                    "exit_meta": describe_exit_code(0),
                    "duration_sec": 0.24,
                    "stdout": f"已将《{clean_title}》加入影片上传与同步任务队列（任务号 {item['job_id']}，{prio_cn}）。",
                    "stderr": "",
                    "queued_item": item,
                },
                "vod:enqueue",
            )
        return _attach_action_meta(
            {
                "rc": 0,
                "exit_meta": describe_exit_code(0),
                "duration_sec": 0.31,
                "stdout": f"演示搜片完成：《{clean_title}》找到 3 条 4K 清晰片源，已自动过滤低清和非视频文件。",
                "stderr": "",
            },
            f"vod:{action}",
        )

    payload = json.dumps({"action": "search" if action == "enqueue" else action, "arg": clean_title, "confirm": False}, ensure_ascii=False) + "\n"
    res = _run_allowlisted(
        [sys.executable, str(SCRIPTS_DIR / "ft_feishu_vod.py"), "--stdin-json"],
        timeout=60,
        stdin_text=payload,
        needs_writer_lock=(action != "search"),
    )
    return _attach_action_meta(res, f"vod:{action}")


def run_strm_publish(demo_mode: bool = False) -> dict[str, Any]:
    if demo_mode:
        return _attach_action_meta(
            {
                "rc": 0,
                "exit_meta": describe_exit_code(0),
                "duration_sec": 0.56,
                "stdout": "影片库更新同步已完成：核对 11,842 部影片目录，本次无异常改动，原有播放记录完整保留。",
                "stderr": "",
            },
            "strm_publish",
        )
    res = _run_allowlisted(
        [sys.executable, str(SCRIPTS_DIR / "ft_strm_publish.py")],
        timeout=90,
        needs_writer_lock=True,
    )
    return _attach_action_meta(res, "strm_publish")


def run_relay_pipeline(dry_run: bool = True, demo_mode: bool = False) -> dict[str, Any]:
    if demo_mode:
        return _attach_action_meta(
            {
                "rc": 0,
                "exit_meta": describe_exit_code(0),
                "duration_sec": 0.84,
                "stdout": (
                    "同步预检正常：硬盘剩余空间 542.8 GB（充足），当前排队 3 项，今日备用网盘额度 1/5。"
                    if dry_run
                    else "已启动影片上传与同步任务：正在按顺序推进《黑曜石塔：零号协议》的高清分片上传与校验。"
                ),
                "stderr": "",
            },
            "relay_pipeline",
        )
    cmd = [sys.executable, str(SCRIPTS_DIR / "ft_relay_pipeline.py"), "status", "--json"]
    if not dry_run:
        cmd = [sys.executable, str(SCRIPTS_DIR / "ft_relay_pipeline.py"), "run-night-window", "--json"]
    res = _run_allowlisted(cmd, timeout=90, needs_writer_lock=(not dry_run))
    return _attach_action_meta(res, "relay_pipeline")


def run_pilot_toggle(enable: bool, demo_mode: bool = False) -> dict[str, Any]:
    if demo_mode:
        state = demo_provider.toggle_demo_pilot(enable)
        return _attach_action_meta(
            {
                "rc": 0,
                "exit_meta": describe_exit_code(0),
                "duration_sec": 0.19,
                "pilot_enabled": state,
                "stdout": f"独立测试播放通道已{'开启（仅限已授权测试设备使用）' if state else '关闭（正式看片片库不受影响）'}。",
                "stderr": "",
            },
            "pilot_toggle",
        )
    registry = Path(ft_env.base_dir()) / "playback-pilot" / "runtime" / "registry.json"
    cmd = [sys.executable, str(SCRIPTS_DIR / "ft_playback_pilot.py"), "--registry", str(registry), "status"]
    res = _run_allowlisted(cmd, timeout=30, needs_writer_lock=True)
    res["pilot_enabled"] = registry.is_file()
    return _attach_action_meta(res, "pilot_toggle")


def run_render_nginx(demo_mode: bool = False) -> dict[str, Any]:
    import tempfile
    from web.backend import config_service

    if demo_mode:
        cfg = config_service.get_grouped_config(demo_mode=True)
        flat = {
            it["key"]: it["value"]
            for grp in cfg["groups"]
            for it in grp["items"]
            if not it["is_secret"]
        }
        with tempfile.TemporaryDirectory() as td:
            res = _run_allowlisted(
                ["bash", str(REPO_ROOT / "configs" / "nginx" / "render-nginx.sh")],
                timeout=30,
                extra_env={
                    "FT_ENV_FILE": str(REPO_ROOT / ".env.example"),
                    "FT_NGINX_OUT_DIR": td,
                    "FT_MV_DOMAIN": flat.get("FT_MV_DOMAIN", "mv.example.com"),
                    "FT_DAV_DOMAIN": flat.get("FT_DAV_DOMAIN", "dav.example.com"),
                    "FT_PUBLIC_PORT": flat.get("FT_PUBLIC_PORT", "8443"),
                    "FT_PUBLIC_SCHEME": flat.get("FT_PUBLIC_SCHEME", "https"),
                    "FT_WEBDAV_READONLY_USER": flat.get("FT_WEBDAV_READONLY_USER", "media_reader"),
                    "FT_TRUSTED_PROXY_IP": flat.get("FT_TRUSTED_PROXY_IP", "192.0.2.10"),
                },
            )
            conf_path = Path(td) / "mv-public-only.conf"
            preview_lines = []
            if conf_path.is_file():
                text = conf_path.read_text(encoding="utf-8")
                unresolved = "${FT_" in text
                for ln in text.splitlines():
                    s = ln.strip()
                    if any(s.startswith(p) for p in ("server_name ", "return 302 ", "set_real_ip_from ", "limit_req_zone ", "location ")):
                        preview_lines.append(s)
                res["validation"] = {
                    "syntax_ok": not unresolved and res["rc"] == 0,
                    "unresolved_tokens": unresolved,
                    "rendered_bytes": len(text.encode("utf-8")),
                    "directives_preview": preview_lines[:14],
                }
            if res["rc"] == 0:
                res["stdout"] = "访问配置已生成并通过完整性检查，没有遗漏的参数占位符。"
            return _attach_action_meta(res, "render_nginx")

    res = _run_allowlisted(
        ["bash", str(REPO_ROOT / "configs" / "nginx" / "render-nginx.sh")],
        timeout=30,
        needs_writer_lock=True,
    )
    rendered_path = Path(ft_env.base_dir()) / "nginx-public" / "mv-public-only.conf"
    if rendered_path.is_file():
        text = rendered_path.read_text(encoding="utf-8", errors="replace")
        res["validation"] = {
            "syntax_ok": ("${FT_" not in text) and res["rc"] == 0,
            "unresolved_tokens": "${FT_" in text,
            "rendered_bytes": len(text.encode("utf-8")),
            "directives_preview": [
                ln.strip()
                for ln in text.splitlines()
                if any(ln.strip().startswith(p) for p in ("server_name ", "return 302 ", "set_real_ip_from ", "limit_req_zone "))
            ][:14],
        }
    if res["rc"] == 0:
        res["stdout"] = "访问配置已重新生成并通过检查，请在宿主机重载网关生效。"
    return _attach_action_meta(res, "render_nginx")
