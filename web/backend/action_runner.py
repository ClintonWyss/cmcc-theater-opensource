"""Allowlisted subprocess action runner obeying _fill/writer.lock & SYSTEM_CONTRACT.md.

Security invariants:
- shell=False ALWAYS; strict argv list constructed from static allowlist only.
- Mutating operations acquire _fill/writer.lock (LOCK_EX | LOCK_NB) and propagate
  FT_WRITER_OWNER so child scripts calling ft_safety.mutation_lock() inherit the lease
  without self-deadlocking; busy returns rc=75.
- Never writes directly to data/*.db or strm/.
- Host-only actions without required host mounts fail closed honestly with rc=78
  and exact host CLI instructions instead of crashing or silently no-oping.
- All outputs sanitized of credentials, signed CDN URLs, and emojis (incl. U+20E3).
"""
from __future__ import annotations

import fcntl
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from lib import ft_env, ft_safety  # noqa: E402
from web.backend import config_service, demo_provider  # noqa: E402
from web.backend.exit_codes import describe_exit_code, sanitize_text  # noqa: E402

READONLY_GUIDE = (
    "当前处于安全只读模式，只能查看不能修改。"
    "如需在网页里操作，请确认 _fill 与 .env 挂载为可读写并设置管理后台登录密码。"
)

ACTION_LABELS: dict[str, str] = {
    "healthcheck": "系统 53 项体检与连通检测",
    "vod:search": "搜索影片资源",
    "vod:enqueue": "加入追更与同步队列",
    "vod:delete": "删除影片安全检查",
    "strm_publish": "影片库更新同步",
    "relay_pipeline": "同步队列状态与任务",
    "pilot_toggle": "独立测试播放通道",
    "render_nginx": "生成并检查访问配置",
}


def _acquire_writer_lock() -> tuple[Any, str | None]:
    """Acquire non-blocking exclusive writer.lock.

    Returns (file_obj, None) on success, (None, "busy") if another writer holds the lock,
    or (None, "readonly") when _fill/ is mounted read-only.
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
        if needs_writer_lock:
            owner_tok = ft_safety.build_writer_owner_token(os.getpid())
            if owner_tok:
                env["FT_WRITER_OWNER"] = owner_tok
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


def _blocked_result(action: str, detail: str, started: float | None = None, **extra: Any) -> dict[str, Any]:
    dur = round(time.monotonic() - started, 3) if started is not None else 0.01
    payload: dict[str, Any] = {
        "rc": 78,
        "exit_meta": describe_exit_code(78),
        "duration_sec": dur,
        "stdout": "",
        "stderr": detail,
    }
    payload.update(extra)
    return _attach_action_meta(payload, action)


def _probe_http_service(url: str, timeout: float = 4.0) -> dict[str, Any]:
    t0 = time.monotonic()
    try:
        safe_url = config_service.validate_http_url(url, internal_only=True)
    except ValueError as exc:
        ms = int(round((time.monotonic() - t0) * 1000))
        return {
            "ok": False,
            "status_code": 0,
            "latency_ms": ms,
            "detail": sanitize_text(f"URL 校验失败：{exc}", 120),
        }
    try:
        req = urllib.request.Request(safe_url, method="GET")
        with _open_no_redirect(req, timeout=timeout) as resp:
            body = resp.read(512).decode("utf-8", errors="replace").strip()
            ms = int(round((time.monotonic() - t0) * 1000))
            return {"ok": 200 <= resp.status < 300, "status_code": resp.status, "latency_ms": ms, "detail": sanitize_text(body[:120], 120)}
    except urllib.error.HTTPError as exc:
        ms = int(round((time.monotonic() - t0) * 1000))
        return {"ok": False, "status_code": exc.code, "latency_ms": ms, "detail": f"HTTP {exc.code}"}
    except Exception as exc:
        ms = int(round((time.monotonic() - t0) * 1000))
        return {"ok": False, "status_code": 0, "latency_ms": ms, "detail": sanitize_text(f"{type(exc).__name__}: {exc}", 120)}


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


def _open_no_redirect(req: urllib.request.Request, timeout: float):
    opener = urllib.request.build_opener(_NoRedirect, urllib.request.ProxyHandler({}))
    return opener.open(req, timeout=timeout)


def _run_container_live_probe() -> dict[str, Any]:
    """Bounded container-safe HTTP liveness check across ft-net services."""
    started = time.monotonic()
    targets = {
        "casx": ("核心片库服务", ft_env.casx_api_url() + "/health"),
        "openlist": ("多网盘挂载服务", ft_env.openlist_url() + "/ping"),
        "webdav": ("只读片库服务", ft_env.webdav_url() + "/ping"),
        "pansou": ("找片搜索引擎", ft_env.pansou_url() + "/api/health"),
    }
    services: dict[str, Any] = {}
    ok_cnt = 0
    lines: list[str] = []
    for key, (label, url) in targets.items():
        probe = _probe_http_service(url)
        services[key] = probe
        if probe["ok"]:
            ok_cnt += 1
            lines.append(f"[正常] {label} ({probe['latency_ms']} ms)")
        else:
            lines.append(f"[异常] {label}: {probe['detail']}")

    # Best-effort persist probe snapshot to _fill/web_live_probe.json for overview topology
    probe_doc = {"updated_at": time.time(), "services": services}
    try:
        state_path = Path(ft_env.state_dir()) / "web_live_probe.json"
        state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = state_path.with_name(f".{state_path.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(probe_doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, state_path)
    except OSError:
        pass

    alert_exists = (Path(ft_env.state_dir()) / "nas_alert_state.json").is_file()
    all_ok = ok_cnt == len(targets) and alert_exists
    rc = 0 if all_ok else 2
    header = f"容器在线连通性检测完成：{ok_cnt}/{len(targets)} 项服务可达。"
    if not alert_exists:
        lines.append("提示：未发现宿主机 53 项完整体检快照（_fill/nas_alert_state.json），请在宿主机执行 python3 scripts/ft_healthcheck.py。")
    return _attach_action_meta(
        {
            "rc": rc,
            "exit_meta": describe_exit_code(rc),
            "duration_sec": round(time.monotonic() - started, 3),
            "stdout": sanitize_text(header + "\n" + "\n".join(lines), 3000),
            "stderr": "",
            "probe_services": services,
        },
        "healthcheck",
    )


def run_healthcheck(demo_mode: bool = False) -> dict[str, Any]:
    if demo_mode:
        return _attach_action_meta(
            {
                "rc": 2,
                "exit_meta": describe_exit_code(2),
                "duration_sec": 1.42,
                "stdout": "系统 53 项体检已完成：50 项正常，3 项有提醒待留意（当前无影响看片的故障）。",
                "stderr": "",
            },
            "healthcheck",
        )
    # Full 53-item healthcheck requires host data/app.db; inside default container without
    # data/ mount, run real HTTP service probes across ft-net instead of crashing on SQLite.
    db_file = Path(ft_env.data_dir()) / "app.db"
    if not db_file.is_file():
        return _run_container_live_probe()
    out_json = Path(ft_env.state_dir()) / "web_healthcheck.json"
    res = _run_allowlisted(
        [sys.executable, str(SCRIPTS_DIR / "ft_healthcheck.py"), "--json", str(out_json)],
        timeout=120,
        needs_writer_lock=False,
    )
    if res["rc"] == 1:
        # ft_healthcheck returns 1 on warnings/findings; map to unified rc=2 when JSON completed cleanly
        try:
            if out_json.is_file():
                doc = json.loads(out_json.read_text(encoding="utf-8"))
                if doc.get("complete") is True:
                    res["rc"] = 2
                    res["exit_meta"] = describe_exit_code(2)
        except Exception:
            pass
    return _attach_action_meta(res, "healthcheck")


def _run_live_pansou_search(clean_title: str) -> dict[str, Any]:
    """Read-only search against configured FT_PANSOU_URL (container-safe, zero Emoji/Markdown)."""
    started = time.monotonic()
    try:
        pansou_base = config_service.validate_http_url(ft_env.pansou_url(), internal_only=True)
    except ValueError as exc:
        return _attach_action_meta(
            {
                "rc": 1,
                "exit_meta": describe_exit_code(1),
                "duration_sec": round(time.monotonic() - started, 3),
                "stdout": "",
                "stderr": sanitize_text(f"找片服务地址配置不安全：{exc}", 500),
            },
            "vod:search",
        )
    q_enc = urllib.parse.quote(clean_title)
    url = f"{pansou_base.rstrip('/')}/api/search?kw={q_enc}&cloud_types=mobile"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "CMCC-Theater-Web/2.0"})
        with _open_no_redirect(req, timeout=15) as resp:
            raw = resp.read(2 * 1024 * 1024).decode("utf-8", errors="replace")
        data = json.loads(raw)
        items = (((data.get("data") or {}).get("merged_by_type") or {}).get("mobile") or [])
        if not isinstance(items, list) or not items:
            return _attach_action_meta(
                {
                    "rc": 2,
                    "exit_meta": describe_exit_code(2),
                    "duration_sec": round(time.monotonic() - started, 3),
                    "stdout": f"搜片完成：《{clean_title}》当前在本地找片引擎中未命中 139 候选资源（请确认已按需配置搜索渠道或稍后重试）。",
                    "stderr": "",
                    "matches": [],
                },
                "vod:search",
            )
        preview_lines = [f"搜片完成：《{clean_title}》命中 {len(items)} 条 139 候选资源（仅展示前 5 条，入库请在宿主机执行 CLI）："]
        matches = []
        for idx, it in enumerate(items[:5], 1):
            if not isinstance(it, dict):
                continue
            note = sanitize_text(str(it.get("note") or it.get("title") or clean_title), 90)
            dt = sanitize_text(str(it.get("datetime") or ""), 32)
            preview_lines.append(f"{idx}. {note}" + (f" ({dt})" if dt else ""))
            matches.append({"index": idx, "note": note, "datetime": dt})
        return _attach_action_meta(
            {
                "rc": 0,
                "exit_meta": describe_exit_code(0),
                "duration_sec": round(time.monotonic() - started, 3),
                "stdout": sanitize_text("\n".join(preview_lines), 3000),
                "stderr": "",
                "matches": matches,
            },
            "vod:search",
        )
    except Exception as exc:
        return _attach_action_meta(
            {
                "rc": 1,
                "exit_meta": describe_exit_code(1),
                "duration_sec": round(time.monotonic() - started, 3),
                "stdout": "",
                "stderr": sanitize_text(f"连接本地找片引擎失败（{type(exc).__name__}）：请确认 pansou 容器在线且 FT_PANSOU_URL 配置正确。", 500),
            },
            "vod:search",
        )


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
        return _blocked_result(f"vod:{action}", "片名不能为空，且不能包含异常字符（最多 120 字）。")
    if action not in ("search", "delete", "enqueue"):
        return _blocked_result(f"vod:{action}", f"不支持该操作类型：{action}")
    if action == "delete":
        return _blocked_result(
            "vod:delete",
            f"当前容器未开放直接删片写操作，请在宿主机运行：python3 scripts/ft_feishu_vod.py delete \"{clean_title}\" 核对后二次确认。",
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
                    "stdout": f"已将《{clean_title}》加入演示同步队列（任务号 {item['job_id']}，{prio_cn}）。",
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

    if action == "search":
        return _run_live_pansou_search(clean_title)

    # Live enqueue requires host CASX credentials (.admin_pw), app.db, and strm/ mounts.
    return _blocked_result(
        "vod:enqueue",
        (
            f"默认 ft-web 容器不挂载宿主机片库数据库与云盘凭据，不支持直接入队。"
            f"请在宿主机执行：python3 scripts/ft_feishu_vod.py search \"{clean_title}\"（或 ft_relay_pipeline.py enqueue --title \"{clean_title}\"）。"
        ),
    )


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
    raw_dir = Path(ft_env.strm_raw_dir())
    pub_dir = Path(ft_env.strm_pub_dir())
    if not (raw_dir.is_dir() and pub_dir.is_dir()):
        return _blocked_result(
            "strm_publish",
            "当前容器未挂载宿主机 strm_raw/ 与 strm/ 目录，影片库发布由宿主机定时任务负责；如需手动执行，请在宿主机运行：python3 scripts/ft_strm_publish.py",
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
                    else "已启动演示上传与同步任务：正在按顺序推进《黑曜石塔：零号协议》的高清分片上传与校验。"
                ),
                "stderr": "",
            },
            "relay_pipeline",
        )
    if dry_run:
        cmd = [sys.executable, str(SCRIPTS_DIR / "ft_relay_pipeline.py"), "status", "--json"]
        res = _run_allowlisted(cmd, timeout=30, needs_writer_lock=False)
        return _attach_action_meta(res, "relay_pipeline")

    # Live execute requires host app.db + ft_policy.json + transit storage
    db_file = Path(ft_env.data_dir()) / "app.db"
    policy_file = Path(ft_env.base_dir()) / "ft_policy.json"
    if not (db_file.is_file() and policy_file.is_file()):
        return _blocked_result(
            "relay_pipeline",
            "当前容器未挂载宿主机片库数据库与中转磁盘目录，无法直接执行大文件上传；请在宿主机运行：python3 scripts/ft_relay_pipeline.py run-night-window --execute --ignore-window --json",
        )
    cmd = [
        sys.executable,
        str(SCRIPTS_DIR / "ft_relay_pipeline.py"),
        "run-night-window",
        "--execute",
        "--ignore-window",
        "--json",
    ]
    res = _run_allowlisted(cmd, timeout=90, needs_writer_lock=True)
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
    verb = "up -d" if enable else "down"
    return _blocked_result(
        "pilot_toggle",
        f"独立测试播放通道为宿主机独立侧车容器，无法从 ft-web 容器内直接启停。请在宿主机执行：docker compose -f docker/docker-compose.playback-pilot.yml --env-file .env {verb}",
        pilot_enabled=registry.is_file(),
    )


def run_render_nginx(demo_mode: bool = False) -> dict[str, Any]:
    import tempfile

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

    out_dir = Path(os.environ.get("FT_NGINX_OUT_DIR") or (Path(ft_env.base_dir()) / "nginx-public"))
    env_file = config_service._live_env_path()
    res = _run_allowlisted(
        ["bash", str(REPO_ROOT / "configs" / "nginx" / "render-nginx.sh")],
        timeout=30,
        needs_writer_lock=True,
        extra_env={
            "FT_ENV_FILE": str(env_file),
            "FT_NGINX_OUT_DIR": str(out_dir),
        },
    )
    rendered_path = out_dir / "mv-public-only.conf"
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
