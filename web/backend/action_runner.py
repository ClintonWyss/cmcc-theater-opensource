"""Allowlisted subprocess action runner obeying _fill/writer.lock & SYSTEM_CONTRACT.md.

Security invariants:
- shell=False ALWAYS; strict argv list constructed from static allowlist only.
- Mutating operations acquire _fill/writer.lock (LOCK_EX | LOCK_NB); busy returns rc=75.
- Never writes directly to data/*.db or strm/.
- All outputs sanitized of credentials, signed CDN URLs, and emojis.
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
                "stderr": "安全门禁阻断 (rc=78)：_fill/ 当前为只读挂载，已拒绝写动作；如需启用受控写入，请在 docker-compose.yml 按需开启写挂载。",
            }
        if lock_fd is None:
            return {
                "rc": 75,
                "exit_meta": describe_exit_code(75),
                "duration_sec": round(time.monotonic() - started, 3),
                "stdout": "",
                "stderr": "writer.lock busy: another theater mutation is in progress",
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
            "stderr": f"Command exceeded {timeout}s timeout and was terminated.",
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


def run_healthcheck(demo_mode: bool = False) -> dict[str, Any]:
    if demo_mode:
        return {
            "action": "healthcheck",
            "rc": 2,
            "exit_meta": describe_exit_code(2),
            "duration_sec": 1.42,
            "stdout": "50 项模块化健康巡检完成：47 正常 / 3 项 P2 待关注（无 P0/P1 故障）",
            "stderr": "",
        }
    res = _run_allowlisted(
        [sys.executable, str(SCRIPTS_DIR / "ft_healthcheck.py"), "--json"],
        timeout=120,
        needs_writer_lock=False,
    )
    res["action"] = "healthcheck"
    return res


def run_vod_request(action: str, title: str, media_type: str = "tv", priority: str = "normal", confirm: bool = False, demo_mode: bool = False) -> dict[str, Any]:
    clean_title = title.strip()
    if not clean_title or len(clean_title) > 120 or any(ord(c) < 32 for c in clean_title):
        return {
            "action": f"vod:{action}",
            "rc": 78,
            "exit_meta": describe_exit_code(78),
            "duration_sec": 0.01,
            "stdout": "",
            "stderr": "片名参数非法（需 1-120 可见字符）",
        }
    if action not in ("search", "delete", "enqueue"):
        return {
            "action": f"vod:{action}",
            "rc": 78,
            "exit_meta": describe_exit_code(78),
            "duration_sec": 0.01,
            "stdout": "",
            "stderr": f"不支持的操作类型: {action}",
        }
    if action == "delete" and confirm:
        # Per SYSTEM_CONTRACT.md: destructive confirmation requires explicit two-step binding
        return {
            "action": "vod:delete",
            "rc": 78,
            "exit_meta": describe_exit_code(78),
            "duration_sec": 0.01,
            "stdout": "",
            "stderr": "门禁阻断 (rc=78)：危险删片确认必须先完成预览并绑定有效 operation_id，当前已安全拒绝。",
        }

    if demo_mode:
        if action == "enqueue":
            item = demo_provider.append_demo_vod(clean_title, media_type, priority)
            return {
                "action": "vod:enqueue",
                "rc": 0,
                "exit_meta": describe_exit_code(0),
                "duration_sec": 0.24,
                "stdout": f"已通过 ft_feishu_vod --stdin-json 校验并排入中转队列：{item['job_id']} ({clean_title}, 优先级={priority})",
                "stderr": "",
                "queued_item": item,
            }
        return {
            "action": f"vod:{action}",
            "rc": 0,
            "exit_meta": describe_exit_code(0),
            "duration_sec": 0.31,
            "stdout": f"[DEMO] ft_feishu_vod.py --stdin-json action={action} 检索《{clean_title}》：匹配到 3 条 4K 139 候选源（已过滤非视频与低码源）",
            "stderr": "",
        }

    payload = json.dumps({"action": "search" if action == "enqueue" else action, "arg": clean_title, "confirm": False}, ensure_ascii=False) + "\n"
    res = _run_allowlisted(
        [sys.executable, str(SCRIPTS_DIR / "ft_feishu_vod.py"), "--stdin-json"],
        timeout=60,
        stdin_text=payload,
        needs_writer_lock=(action != "search"),
    )
    res["action"] = f"vod:{action}"
    return res


def run_strm_publish(demo_mode: bool = False) -> dict[str, Any]:
    if demo_mode:
        return {
            "action": "strm_publish",
            "rc": 0,
            "exit_meta": describe_exit_code(0),
            "duration_sec": 0.56,
            "stdout": "双缓冲 STRM 发布完成：检查 11,842 条，增量变更 0 条（保留 mtime，防误删门控 PASS）",
            "stderr": "",
        }
    res = _run_allowlisted(
        [sys.executable, str(SCRIPTS_DIR / "ft_strm_publish.py")],
        timeout=90,
        needs_writer_lock=True,
    )
    res["action"] = "strm_publish"
    return res


def run_relay_pipeline(dry_run: bool = True, demo_mode: bool = False) -> dict[str, Any]:
    if demo_mode:
        return {
            "action": "relay_pipeline",
            "rc": 0,
            "exit_meta": describe_exit_code(0),
            "duration_sec": 0.84,
            "stdout": (
                "三盘补源中转流水线预检通过：可用磁盘 542.8 GiB (>=150 GiB 恢复线)，"
                "当前待消化队列 3 项，115 今日配额 1/5。"
                if dry_run
                else "三盘补源中转流水线已按单任务 flock 串行调度：已推进高优任务 relay-903 分片验真。"
            ),
            "stderr": "",
        }
    cmd = [sys.executable, str(SCRIPTS_DIR / "ft_relay_pipeline.py"), "status", "--json"]
    if not dry_run:
        cmd = [sys.executable, str(SCRIPTS_DIR / "ft_relay_pipeline.py"), "run-night-window", "--json"]
    res = _run_allowlisted(cmd, timeout=90, needs_writer_lock=(not dry_run))
    res["action"] = "relay_pipeline"
    return res


def run_pilot_toggle(enable: bool, demo_mode: bool = False) -> dict[str, Any]:
    if demo_mode:
        state = demo_provider.toggle_demo_pilot(enable)
        return {
            "action": "pilot_toggle",
            "rc": 0,
            "exit_meta": describe_exit_code(0),
            "duration_sec": 0.19,
            "pilot_enabled": state,
            "stdout": f"隔离播放侧车 /pilot/ 状态已切换为：{'已启用 (ft-net:9011)' if state else '已停用（正式片库 /dl/ 不受影响）'}",
            "stderr": "",
        }
    registry = Path(ft_env.base_dir()) / "playback-pilot" / "runtime" / "registry.json"
    cmd = [sys.executable, str(SCRIPTS_DIR / "ft_playback_pilot.py"), "--registry", str(registry), "status"]
    res = _run_allowlisted(cmd, timeout=30, needs_writer_lock=True)
    res["action"] = "pilot_toggle"
    res["pilot_enabled"] = registry.is_file()
    return res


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
            res["action"] = "render_nginx"
            return res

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
    res["action"] = "render_nginx"
    return res
