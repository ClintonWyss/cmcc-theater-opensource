"""Environment configuration service built on scripts/lib/ft_env.py & .env.example.

Security guarantees:
- Strict key allowlist parsed from .env.example (arbitrary keys rejected).
- Secret fields are NEVER returned in plaintext; API exposes configured/hint/masked only.
- Atomic temp-file write (0600) on LIVE updates; in-memory state in DEMO_MODE.
"""
from __future__ import annotations

import os
import re
import sys
import tempfile
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from lib import ft_env  # noqa: E402

SECRET_KEY_PATTERN = re.compile(
    r"(PASSWORD|SECRET|TOKEN|API_KEY|KEY_CMD|COOKIE|AUTH|B64_PREFIX|PASS)",
    re.IGNORECASE,
)

GROUP_MAP: list[tuple[str, str, str, list[str]]] = [
    (
        "directories",
        "目录与存储布局",
        "宿主机根目录、隔离中转盘与数据卷路径配置",
        [
            "TZ", "PUID", "PGID", "UMASK",
            "FT_BASE_DIR", "FT_OPENLIST_DIR", "FT_PANSOU_DIR",
            "FT_LUCKY_DIR", "FT_TRANSIT_DIR", "FT_DATA_VOLUME",
            "FT_BACKUP_MEMORY_ROOT",
        ],
    ),
    (
        "internal",
        "内部服务与端口绑定",
        "容器内网绑定地址、DNS 与本地回环 API 端点",
        [
            "FT_HOST_LAN_IP", "FT_DNS_PRIMARY", "FT_DNS_SECONDARY",
            "FT_CASX_PORT", "FT_OPENLIST_PORT", "FT_WEBDAV_PORT",
            "FT_PANSOU_PORT", "FT_PLAYBACK_PILOT_PORT", "FT_PROXY_ADMIN_PORT",
            "FT_CASX_URL", "FT_CASX_ORIGIN", "FT_OPENLIST_URL",
            "FT_WEBDAV_URL", "FT_PANSOU_URL", "FT_PANSOU_EDGE_URL",
        ],
    ),
    (
        "gateway",
        "公网免流 302 与只读 WebDAV 网关",
        "Nginx 公网收口域名、端口与只读 WebDAV 鉴权配置（变更后需重新渲染网关）",
        [
            "FT_MV_DOMAIN", "FT_DAV_DOMAIN", "FT_PUBLIC_PORT", "FT_PUBLIC_SCHEME",
            "FT_WEBDAV_READONLY_USER", "FT_WEBDAV_USER_B64_PREFIX", "FT_TRUSTED_PROXY_IP",
            "FT_CLOUD_ROOT", "FT_CLOUD_MOUNT_139", "FT_CLOUD_MOUNT_SECONDARY",
            "FT_CLOUD_MOUNT_TERTIARY", "FT_139_ACCOUNT_NAME",
        ],
    ),
    (
        "extensions",
        "元数据刮削、搜源与 LLM 扩展",
        "TMDB API、PanSou 搜源插件、可选 LLM 校验门控与 IPv6 守护",
        [
            "FT_TMDB_API_KEY", "FT_PANSOU_IMAGE", "FT_PANSOU_CHANNELS", "FT_PANSOU_PLUGINS",
            "FT_LLM_URL", "FT_LLM_MODEL", "FT_LLM_API_KEY",
            "FT_NET_IFACE", "FT_IPV6_SUFFIX", "FT_IPV6_PROBE_TARGETS",
        ],
    ),
    (
        "web_and_alerts",
        "Web 管理台鉴权与外部通知",
        "控制台端口、Session 鉴权及可选告警与异机灾备参数",
        [
            "FT_WEB_PORT", "FT_WEB_ADMIN_USER", "FT_WEB_ADMIN_PASSWORD",
            "FT_WEB_SESSION_SECRET", "FT_WEB_DEMO_MODE",
            "FT_NOTIFY_TARGET", "FEISHU_APP_ID", "FEISHU_APP_SECRET", "FT_FEISHU_CHAT_ID",
            "FT_TG_BOT_TOKEN", "FT_TG_CHAT_ID",
            "FT_GITHUB_OWNER", "FT_GITHUB_CODE_REPO", "FT_GITHUB_BACKUP_REPO",
        ],
    ),
]

MASK_PLACEHOLDER = "••••••••"


def is_secret_key(key: str) -> bool:
    return bool(SECRET_KEY_PATTERN.search(key))


def mask_secret_hint(value: str) -> str:
    if not value:
        return ""
    if len(value) >= 10:
        return f"••••{value[-4:]}"
    return MASK_PLACEHOLDER


def _parse_env_example() -> dict[str, dict[str, str]]:
    example_path = REPO_ROOT / ".env.example"
    schema: dict[str, dict[str, str]] = {}
    if not example_path.is_file():
        return schema
    last_comment = ""
    for raw in example_path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line:
            last_comment = ""
            continue
        if line.startswith("#"):
            clean = line.lstrip("#").strip()
            if clean and not clean.startswith("===") and not clean.startswith("---"):
                last_comment = clean
            continue
        if "=" in line:
            k, v = line.split("=", 1)
            k = k.strip()
            v = v.strip()
            if k:
                schema[k] = {"default": v, "description": last_comment}
                last_comment = ""
    return schema


def _read_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        k, v = line.split("=", 1)
        k = k.strip()
        v = v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in ("'", '"'):
            v = v[1:-1]
        if k:
            values[k] = v
    return values


def _live_env_path() -> Path:
    custom = os.environ.get("FT_ENV_FILE", "").strip()
    if custom:
        return Path(custom).expanduser()
    return Path(ft_env.base_dir()) / ".env"


# In-memory overrides for DEMO mode so users can test editing/saving without mutating disk
_DEMO_ENV_OVERRIDES: dict[str, str] = {
    "FT_BASE_DIR": "/opt/cmcc-theater",
    "FT_HOST_LAN_IP": "192.0.2.10",
    "FT_MV_DOMAIN": "mv.example.com",
    "FT_DAV_DOMAIN": "dav.example.com",
    "FT_PUBLIC_PORT": "8443",
    "FT_PUBLIC_SCHEME": "https",
    "FT_WEBDAV_READONLY_USER": "media_reader",
    "FT_WEBDAV_USER_B64_PREFIX": "bWVkaWFfcmVhZGVyOg",
    "FT_TRUSTED_PROXY_IP": "192.0.2.10",
    "FT_CLOUD_ROOT": "/家庭影院",
    "FT_TMDB_API_KEY": "demo_configured_tmdb_key_9f8a",
    "FT_LLM_MODEL": "gpt-4o-mini",
    "FT_LLM_API_KEY": "demo_configured_llm_key_4c21",
    "FT_WEB_PORT": "8080",
    "FT_WEB_ADMIN_USER": "admin",
    "FT_WEB_ADMIN_PASSWORD": "demo_configured_admin_pass_77e1",
    "FT_WEB_SESSION_SECRET": "demo_configured_session_sec_11b9",
    "FT_WEB_DEMO_MODE": "true",
    "FEISHU_APP_ID": "cli_demo_app_0042",
    "FEISHU_APP_SECRET": "demo_feishu_secret_88ab",
}
_INITIAL_DEMO_OVERRIDES: dict[str, str] = dict(_DEMO_ENV_OVERRIDES)


def reset_demo_overrides() -> None:
    """Restore default in-memory DEMO overrides (for tests)."""
    _DEMO_ENV_OVERRIDES.clear()
    _DEMO_ENV_OVERRIDES.update(_INITIAL_DEMO_OVERRIDES)


def get_grouped_config(demo_mode: bool = False) -> dict[str, Any]:
    schema = _parse_env_example()
    if demo_mode:
        current = {k: v["default"] for k, v in schema.items()}
        current.update(_DEMO_ENV_OVERRIDES)
        source_path = "demo://virtual/.env"
    else:
        env_path = _live_env_path()
        file_vals = _read_env_file(env_path)
        current = {}
        for k, meta in schema.items():
            if k in file_vals:
                current[k] = file_vals[k]
            elif k in os.environ:
                current[k] = os.environ[k]
            else:
                current[k] = meta["default"]
        source_path = str(env_path)

    groups_out = []
    for gid, title, subtitle, keys in GROUP_MAP:
        items = []
        for k in keys:
            if k not in schema:
                continue
            secret = is_secret_key(k)
            raw_val = current.get(k, "")
            # Treat obvious placeholder strings in .env.example as unconfigured
            is_placeholder = raw_val in ("", "your_tmdb_api_key_here", "your-github-username")
            if secret:
                items.append(
                    {
                        "key": k,
                        "value": MASK_PLACEHOLDER if (raw_val and not is_placeholder) else "",
                        "is_secret": True,
                        "configured": bool(raw_val and not is_placeholder),
                        "hint": mask_secret_hint(raw_val) if (raw_val and not is_placeholder) else "未配置",
                        "description": schema[k]["description"],
                        "default": "" if secret else schema[k]["default"],
                    }
                )
            else:
                items.append(
                    {
                        "key": k,
                        "value": raw_val,
                        "is_secret": False,
                        "configured": bool(raw_val and not is_placeholder),
                        "hint": "",
                        "description": schema[k]["description"],
                        "default": schema[k]["default"],
                    }
                )
        groups_out.append({"id": gid, "title": title, "subtitle": subtitle, "items": items})

    return {
        "source": source_path,
        "demo_mode": demo_mode,
        "groups": groups_out,
        "gateway_keys": [
            "FT_MV_DOMAIN",
            "FT_DAV_DOMAIN",
            "FT_PUBLIC_PORT",
            "FT_PUBLIC_SCHEME",
            "FT_WEBDAV_READONLY_USER",
            "FT_TRUSTED_PROXY_IP",
        ],
    }


def update_config(updates: dict[str, str], demo_mode: bool = False) -> dict[str, Any]:
    schema = _parse_env_example()
    allowed_keys = set(schema.keys())
    unknown = [k for k in updates if k not in allowed_keys]
    if unknown:
        raise ValueError(f"包含未在 .env.example 中声明的配置项: {', '.join(unknown[:5])}")

    changed_keys: list[str] = []
    gateway_touched = False
    gateway_set = {
        "FT_MV_DOMAIN", "FT_DAV_DOMAIN", "FT_PUBLIC_PORT",
        "FT_PUBLIC_SCHEME", "FT_WEBDAV_READONLY_USER", "FT_TRUSTED_PROXY_IP",
    }

    for k, v in updates.items():
        if not isinstance(v, str):
            raise ValueError(f"配置项 {k} 必须为字符串")
        if "\n" in v or "\r" in v or "\x00" in v:
            raise ValueError(f"配置项 {k} 包含非法控制字符")

    if demo_mode:
        for k, v in updates.items():
            if is_secret_key(k) and (v == MASK_PLACEHOLDER or v == ""):
                # Keep existing secret untouched unless user enters a new value
                continue
            if _DEMO_ENV_OVERRIDES.get(k) != v:
                _DEMO_ENV_OVERRIDES[k] = v
                changed_keys.append(k)
                if k in gateway_set:
                    gateway_touched = True
        return {
            "updated": changed_keys,
            "gateway_render_recommended": gateway_touched,
            "mode": "demo",
        }

    env_path = _live_env_path()
    existing = _read_env_file(env_path)
    merged = dict(existing)
    for k, v in updates.items():
        if is_secret_key(k) and (v == MASK_PLACEHOLDER or v == ""):
            continue
        if merged.get(k) != v:
            merged[k] = v
            changed_keys.append(k)
            if k in gateway_set:
                gateway_touched = True

    if not changed_keys:
        return {"updated": [], "gateway_render_recommended": False, "mode": "live"}

    # Preserve existing lines & comments if file exists, otherwise render clean key=value list
    lines_out: list[str] = []
    seen: set[str] = set()
    if env_path.is_file():
        for raw in env_path.read_text(encoding="utf-8", errors="replace").splitlines():
            stripped = raw.strip()
            if stripped and not stripped.startswith("#") and "=" in stripped:
                key = stripped.split("=", 1)[0].strip()
                if key in merged:
                    lines_out.append(f"{key}={merged[key]}")
                    seen.add(key)
                    continue
            lines_out.append(raw)
    else:
        lines_out.append("# Generated by CMCC Cloud Theater Web Console")

    for k in changed_keys:
        if k not in seen:
            lines_out.append(f"{k}={merged[k]}")

    env_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".env.tmp.", dir=str(env_path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            os.fchmod(fh.fileno(), 0o600)
            fh.write("\n".join(lines_out) + "\n")
        os.replace(tmp, env_path)
    finally:
        if os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass

    return {
        "updated": changed_keys,
        "gateway_render_recommended": gateway_touched,
        "mode": "live",
    }
