#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ft_setup_wizard.py - Interactive first-run deployment wizard (stdlib only).

Zero third-party dependencies (Python 3.9+). Provides:
  * Interactive 4-step setup wizard (zh / en prompts) driven by .env.example.
  * Non-interactive mode for CI / automation (--non-interactive --mode ...).
  * Read-only environment health check (--check <path-to-.env>) with --json.
  * Masked dry-run preview (--dry-run) that never writes secrets to disk.
  * Atomic 0600 writes, timestamped backups, strong random secret generation,
    and optional ft_policy.json generation from the shipped policy example.
"""
from __future__ import annotations

import argparse
import base64
import getpass
import ipaddress
import json
import os
import re
import secrets
import stat
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Dict, List, Optional, Sequence, Tuple
from urllib.parse import urlparse

VERSION = "1.4.0"
REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_ENV_TEMPLATE = REPO_ROOT / ".env.example"
DEFAULT_POLICY_TEMPLATE = REPO_ROOT / "configs" / "policy" / "ft_policy.example.json"

SCHEMA_GENERATE = "ft.setup_wizard.generate.v1"
SCHEMA_CHECK = "ft.setup_wizard.check.v1"

MODES = ("demo", "core", "full")
MODE_OWNER = {"demo": "disabled", "core": "worker", "full": "host"}

SENSITIVE_KEY_TOKENS = (
    "PASSWORD",
    "PASSWD",
    "SECRET",
    "TOKEN",
    "COOKIE",
    "API_KEY",
    "PRIVATE_KEY",
    "AGE_KEY",
)

PLACEHOLDER_RE = re.compile(
    r"(?:change[-_ ]?me|replace[-_ ]?me|^your[-_].+$|^<[^>]+>$|^todo(?:[-_].*)?$|^x{3,}$)",
    re.IGNORECASE,
)

KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
ACTIVE_LINE_RE = re.compile(r"^\s*([A-Za-z_][A-Za-z0-9_]*)=(.*)$")
OPTIONAL_LINE_RE = re.compile(r"^\s*#\s*([A-Z][A-Z0-9_]*)=(.*)$")
USERNAME_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
HOSTNAME_LABEL_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?$")

PORT_KEYS = [
    "FT_CASX_PORT",
    "FT_OPENLIST_PORT",
    "FT_WEBDAV_PORT",
    "FT_PANSOU_PORT",
    "FT_PLAYBACK_PILOT_PORT",
    "FT_PROXY_ADMIN_PORT",
    "FT_PUBLIC_PORT",
    "FT_WEB_PORT",
    "FT_NAS_SSH_PORT",
]

INTERNAL_PORT_KEYS = [
    "FT_CASX_PORT",
    "FT_OPENLIST_PORT",
    "FT_WEBDAV_PORT",
    "FT_PANSOU_PORT",
    "FT_PLAYBACK_PILOT_PORT",
    "FT_PROXY_ADMIN_PORT",
]

REQUIRED_KEYS = [
    "TZ",
    "PUID",
    "PGID",
    "UMASK",
    "FT_BASE_DIR",
    "FT_OPENLIST_DIR",
    "FT_PANSOU_DIR",
    "FT_LUCKY_DIR",
    "FT_TRANSIT_DIR",
    "FT_DATA_VOLUME",
    "FT_HOST_LAN_IP",
    "FT_DNS_PRIMARY",
    "FT_DNS_SECONDARY",
    "FT_CASX_PORT",
    "FT_OPENLIST_PORT",
    "FT_WEBDAV_PORT",
    "FT_PANSOU_PORT",
    "FT_PLAYBACK_PILOT_PORT",
    "FT_PROXY_ADMIN_PORT",
    "FT_CASX_URL",
    "FT_CASX_ORIGIN",
    "FT_OPENLIST_URL",
    "FT_WEBDAV_URL",
    "FT_PANSOU_URL",
    "FT_MV_DOMAIN",
    "FT_DAV_DOMAIN",
    "FT_PUBLIC_PORT",
    "FT_PUBLIC_SCHEME",
    "FT_WEBDAV_READONLY_USER",
    "FT_WEBDAV_USER_B64_PREFIX",
    "FT_TRUSTED_PROXY_IP",
    "FT_CLOUD_ROOT",
    "FT_CLOUD_MOUNT_139",
    "FT_WEB_PORT",
    "FT_WEB_ADMIN_USER",
    "FT_WEB_ADMIN_PASSWORD",
    "FT_WEB_SESSION_SECRET",
    "FT_WEB_DEMO_MODE",
    "FT_SCHEDULER_OWNER",
    "FT_WORKER_INTERVAL_SEC",
    "FT_WORKER_JOBS",
]

ABS_PATH_KEYS = [
    "FT_BASE_DIR",
    "FT_OPENLIST_DIR",
    "FT_PANSOU_DIR",
    "FT_LUCKY_DIR",
    "FT_TRANSIT_DIR",
    "FT_DATA_VOLUME",
    "FT_BACKUP_MEMORY_ROOT",
]

URL_PORT_MAP = {
    "FT_CASX_URL": "FT_CASX_PORT",
    "FT_CASX_ORIGIN": "FT_CASX_PORT",
    "FT_OPENLIST_URL": "FT_OPENLIST_PORT",
    "FT_WEBDAV_URL": "FT_WEBDAV_PORT",
    "FT_PANSOU_URL": "FT_PANSOU_PORT",
}

ALLOWED_WORKER_JOBS = {
    "healthcheck",
    "transit_gc",
    "hash_dedup",
    "chart_sync",
    "strm_publish",
    "naming_audit",
}

COMMON_WEAK_PASSWORDS = {
    "password",
    "password123",
    "123456",
    "12345678",
    "123456789",
    "1234567890",
    "admin",
    "admin123",
    "admin@123",
    "qwerty",
    "qwerty123",
    "letmein",
    "111111",
    "000000",
    "abc123",
    "changeme",
    "change_me",
    "replace-me",
    "replace_me",
    "root",
    "toor",
}

TEST_NETWORKS = [
    ipaddress.ip_network("192.0.2.0/24"),
    ipaddress.ip_network("198.51.100.0/24"),
    ipaddress.ip_network("203.0.113.0/24"),
]

FATAL_CHECK_CODES = {"file_not_found", "file_unreadable", "not_a_file", "template_error"}


TEXTS: Dict[str, Dict[str, str]] = {
    "zh": {
        "welcome": "CMCC Cloud Theater 首次部署配置向导 v{version}",
        "step1_title": "[第 1 步 / 共 4 步] 选择部署模式",
        "step1_desc": (
            "  1) Demo 体验：仅 Web 控制台演示（零 NAS、零真实云盘）\n"
            "  2) Core + Worker 容器：Docker Compose 核心栈 + ft-worker 调度（推荐）\n"
            "  3) 完整宿主机 Cron + 扩展：宿主机 Cron 调度 + 可选反代/多盘/通知/备份"
        ),
        "step1_prompt": "请选择部署模式 [1-3]",
        "mode_prechosen": "使用命令行指定部署模式: {mode}",
        "step2_title": "[第 2 步 / 共 4 步] 解析配置模板",
        "step2_summary": "已从 {path} 解析 {count} 个配置项（另有 {optional} 个注释可选扩展项）。",
        "step3_title": "[第 3 步 / 共 4 步] 填写必填配置（回车采用方括号默认值）",
        "prompt_base_dir": "部署根目录 FT_BASE_DIR（绝对路径）",
        "prompt_host_ip": "宿主机局域网 IPv4 地址 FT_HOST_LAN_IP",
        "prompt_mv_domain": "公网 302/边缘域名 FT_MV_DOMAIN（不含 http:// 与路径）",
        "prompt_dav_domain": "只读 WebDAV 域名 FT_DAV_DOMAIN（不含 http:// 与路径）",
        "prompt_public_port": "公网反代 HTTPS 端口 FT_PUBLIC_PORT",
        "prompt_web_port": "Web 控制台端口 FT_WEB_PORT",
        "prompt_custom_ports": "是否自定义内部服务端口（CASX/OpenList/WebDAV/PanSou/Pilot/ProxyAdmin）？",
        "prompt_internal_port": "内部端口 {key}",
        "prompt_tmdb_optional": "TMDB API Key FT_TMDB_API_KEY（Demo 可留空）",
        "prompt_tmdb_required": "TMDB API Key FT_TMDB_API_KEY（必填）",
        "prompt_admin_user": "Web 控制台管理员账号 FT_WEB_ADMIN_USER",
        "prompt_admin_password": "Web 控制台管理员密码 FT_WEB_ADMIN_PASSWORD（留空自动生成 24 位强随机密码）",
        "prompt_session_secret": "会话签名密钥 FT_WEB_SESSION_SECRET（留空自动生成 48 位强随机密钥）",
        "prompt_readonly_user": "只读 WebDAV 账号 FT_WEBDAV_READONLY_USER（不得与管理员账号相同）",
        "step4_title": "[第 4 步 / 共 4 步] 生成策略文件并写入配置",
        "prompt_policy_yn": "是否基于 configs/policy/ft_policy.example.json 生成 ft_policy.json？",
        "prompt_content_filter": "是否启用内容过滤 content_filter.enabled? [true/false]",
        "policy_skipped": "已按 --no-policy 跳过策略文件生成。",
        "invalid_input": "输入无效：{msg}，请重新输入。",
        "aborted": "输入已中断，未写入任何文件。",
        "err_env_exists": "目标 .env 已存在：{path}。为避免覆盖，请加 --force（会先备份为 .env.bak.<timestamp>）。",
        "policy_exists_skipped": "ft_policy.json 已存在且未指定 --force，已跳过覆盖：{path}",
        "dry_run_header": "===== 干跑预览（秘密值已打码为 ***，不会写入任何文件） =====",
        "dry_run_footer": "干跑结束：未写入任何文件。",
        "gen_done": "配置生成完成（模式: {mode}）",
        "gen_env_path": "  .env: {path}（原子写入，权限 0600）",
        "gen_policy_path": "  ft_policy.json: {path}（原子写入，权限 0644）",
        "gen_policy_skipped": "  ft_policy.json: 未生成",
        "gen_backup": "  已备份原文件: {path}",
        "gen_policy_backup": "  已备份原策略文件: {path}",
        "gen_secrets": "  已自动生成秘密项（明文仅存于 0600 的 .env，不在屏幕回显）: {keys}",
        "gen_warnings": "  配置提醒：",
        "gen_not_written": "  未写入 .env（干跑）",
        "gen_plan_policy": "  干跑计划生成策略文件: {path}",
        "next_steps": "后续步骤：",
        "next_render": "  bash configs/nginx/render-nginx.sh",
        "next_compose_demo": "  docker compose -f docker/docker-compose.yml --env-file .env up -d --build ft-web",
        "next_compose_core": "  docker compose -f docker/docker-compose.yml --env-file .env --profile worker up -d --build",
        "next_compose_full": "  docker compose -f docker/docker-compose.yml --env-file .env up -d --build",
        "next_full_cron": "  安装并核对宿主机 Crontab（FT_SCHEDULER_OWNER=host，勿启用 ft-worker 调度）",
        "next_tmdb": "  在 .env 中补充 FT_TMDB_API_KEY 后重启相关服务",
        "next_web_console": "  浏览器访问 http://{host}:{port} 登录 Web 控制台",
        "err_template": "无法读取配置模板 {path}: {msg}",
        "err_policy_template": "无法读取策略模板 {path}: {msg}",
        "err_internal_check": "内部自检失败：生成的配置未通过校验（{count} 个错误）。",
        "err_json_mode": "--json 仅支持 --check 或 --non-interactive 模式",
        "err_noninteractive_mode": "非交互模式必须指定 --mode demo|core|full",
        "err_check_conflict": "--check 不能与 --non-interactive 同时使用",
        "err_write_failed": "写入配置失败: {msg}",
        "err_target_exists_code": "目标文件已存在，未覆盖（如需覆盖请加 --force）",
        "val_port_range": "端口必须是 1-65535 的整数",
        "val_bool_invalid": "布尔值只能是 true 或 false",
        "val_url_invalid": "URL 必须是合法的 http:// 或 https:// 地址",
        "val_path_empty": "路径不能为空",
        "val_path_not_absolute": "路径必须是绝对路径（以 / 开头）",
        "val_path_root": "路径不能为根目录 /",
        "val_path_traversal": "路径不能包含 .. 回溯段",
        "val_path_invalid": "路径包含非法字符",
        "val_ip_invalid": "IP 地址格式无效",
        "val_ip_not_lan": "请填写局域网/回环 IPv4 地址（如 192.168.x.x 或 127.0.0.1）",
        "val_hostname_invalid": "域名格式无效（不要包含 http://、端口、路径或空格）",
        "val_username_invalid": "账号只能包含字母、数字、下划线和 .-，长度 1-64",
        "val_scheduler_invalid": "FT_SCHEDULER_OWNER 只能是 host、worker 或 disabled",
        "val_worker_jobs_invalid": "FT_WORKER_JOBS 包含未知任务",
        "val_placeholder": "不能使用模板占位符，请填写真实值",
        "val_required": "此项必填",
        "val_password_weak": "密码过弱：至少 12 位，避免常见密码、占位符和重复字符",
        "val_secret_short": "会话签名密钥至少 32 个字符（建议使用随机字符）",
        "val_env_value_invalid": "值不能包含换行、NUL 或首尾空白",
        "val_readonly_conflict": "只读账号不得与管理员账号相同",
        "val_port_conflict": "端口已被其他服务占用：{keys}",
        "val_yes_no": "请输入 y 或 n",
        "val_mode_invalid": "请输入 1、2、3 或 demo/core/full",
        "val_tmdb_invalid": "TMDB API Key 不能包含空白字符",
    },
    "en": {
        "welcome": "CMCC Cloud Theater first-run setup wizard v{version}",
        "step1_title": "[Step 1 / 4] Choose deployment mode",
        "step1_desc": (
            "  1) Demo: Web console preview only (no NAS, no real cloud drive)\n"
            "  2) Core + Worker containers: Docker Compose core stack + ft-worker scheduler (recommended)\n"
            "  3) Full host Cron + extensions: host Cron scheduler + optional edge/multi-drive/notify/backup"
        ),
        "step1_prompt": "Select deployment mode [1-3]",
        "mode_prechosen": "Using deployment mode from command line: {mode}",
        "step2_title": "[Step 2 / 4] Parse configuration template",
        "step2_summary": "Parsed {count} config keys from {path} (plus {optional} commented optional extensions).",
        "step3_title": "[Step 3 / 4] Fill required settings (press Enter to accept [default])",
        "prompt_base_dir": "Deployment root directory FT_BASE_DIR (absolute path)",
        "prompt_host_ip": "Host LAN IPv4 address FT_HOST_LAN_IP",
        "prompt_mv_domain": "Public 302/edge domain FT_MV_DOMAIN (no http:// or path)",
        "prompt_dav_domain": "Read-only WebDAV domain FT_DAV_DOMAIN (no http:// or path)",
        "prompt_public_port": "Public HTTPS reverse-proxy port FT_PUBLIC_PORT",
        "prompt_web_port": "Web console port FT_WEB_PORT",
        "prompt_custom_ports": "Customize internal service ports (CASX/OpenList/WebDAV/PanSou/Pilot/ProxyAdmin)?",
        "prompt_internal_port": "Internal port {key}",
        "prompt_tmdb_optional": "TMDB API Key FT_TMDB_API_KEY (optional for Demo)",
        "prompt_tmdb_required": "TMDB API Key FT_TMDB_API_KEY (required)",
        "prompt_admin_user": "Web console admin user FT_WEB_ADMIN_USER",
        "prompt_admin_password": "Web console admin password FT_WEB_ADMIN_PASSWORD (blank = auto-generate 24-char strong password)",
        "prompt_session_secret": "Session signing secret FT_WEB_SESSION_SECRET (blank = auto-generate 48-char strong secret)",
        "prompt_readonly_user": "Read-only WebDAV user FT_WEBDAV_READONLY_USER (must differ from admin user)",
        "step4_title": "[Step 4 / 4] Generate policy file and write configuration",
        "prompt_policy_yn": "Generate ft_policy.json from configs/policy/ft_policy.example.json?",
        "prompt_content_filter": "Enable content filter content_filter.enabled? [true/false]",
        "policy_skipped": "Policy file generation skipped (--no-policy).",
        "invalid_input": "Invalid input: {msg}. Please try again.",
        "aborted": "Input aborted; nothing was written.",
        "err_env_exists": "Target .env already exists: {path}. Refusing to overwrite; use --force to back it up to .env.bak.<timestamp> first.",
        "policy_exists_skipped": "ft_policy.json already exists and --force was not given; skipped overwrite: {path}",
        "dry_run_header": "===== Dry-run preview (secrets masked as ***, nothing is written) =====",
        "dry_run_footer": "Dry-run finished: no files were written.",
        "gen_done": "Configuration generated (mode: {mode})",
        "gen_env_path": "  .env: {path} (atomic write, mode 0600)",
        "gen_policy_path": "  ft_policy.json: {path} (atomic write, mode 0644)",
        "gen_policy_skipped": "  ft_policy.json: not generated",
        "gen_backup": "  Backed up previous file: {path}",
        "gen_policy_backup": "  Backed up previous policy file: {path}",
        "gen_secrets": "  Auto-generated secrets (plaintext only stored in 0600 .env, never echoed): {keys}",
        "gen_warnings": "  Configuration notes:",
        "gen_not_written": "  .env not written (dry-run)",
        "gen_plan_policy": "  Dry-run would generate policy file: {path}",
        "next_steps": "Next steps:",
        "next_render": "  bash configs/nginx/render-nginx.sh",
        "next_compose_demo": "  docker compose -f docker/docker-compose.yml --env-file .env up -d --build ft-web",
        "next_compose_core": "  docker compose -f docker/docker-compose.yml --env-file .env --profile worker up -d --build",
        "next_compose_full": "  docker compose -f docker/docker-compose.yml --env-file .env up -d --build",
        "next_full_cron": "  Install and verify host crontab (FT_SCHEDULER_OWNER=host; do not run ft-worker scheduling)",
        "next_tmdb": "  Fill FT_TMDB_API_KEY in .env and restart related services",
        "next_web_console": "  Open http://{host}:{port} in a browser to log in to the Web console",
        "err_template": "Cannot read config template {path}: {msg}",
        "err_policy_template": "Cannot read policy template {path}: {msg}",
        "err_internal_check": "Internal self-check failed: generated config did not validate ({count} errors).",
        "err_json_mode": "--json is only supported with --check or --non-interactive",
        "err_noninteractive_mode": "Non-interactive mode requires --mode demo|core|full",
        "err_check_conflict": "--check cannot be combined with --non-interactive",
        "err_write_failed": "Failed to write configuration: {msg}",
        "err_target_exists_code": "Target file exists; refusing to overwrite (use --force)",
        "val_port_range": "Port must be an integer between 1 and 65535",
        "val_bool_invalid": "Boolean value must be true or false",
        "val_url_invalid": "URL must be a valid http:// or https:// address",
        "val_path_empty": "Path must not be empty",
        "val_path_not_absolute": "Path must be absolute (start with /)",
        "val_path_root": "Path must not be the root directory /",
        "val_path_traversal": "Path must not contain .. segments",
        "val_path_invalid": "Path contains invalid characters",
        "val_ip_invalid": "Invalid IP address",
        "val_ip_not_lan": "Enter a private/loopback IPv4 address (e.g. 192.168.x.x or 127.0.0.1)",
        "val_hostname_invalid": "Invalid domain name (no http://, port, path or spaces)",
        "val_username_invalid": "Username must be 1-64 chars of letters, digits, underscore, dot or dash",
        "val_scheduler_invalid": "FT_SCHEDULER_OWNER must be host, worker or disabled",
        "val_worker_jobs_invalid": "FT_WORKER_JOBS contains unknown job names",
        "val_placeholder": "Template placeholder is not allowed; enter a real value",
        "val_required": "This field is required",
        "val_password_weak": "Password too weak: at least 12 chars, avoid common passwords/placeholders/repeats",
        "val_secret_short": "Session secret must be at least 32 characters (random recommended)",
        "val_env_value_invalid": "Value must not contain newlines, NUL or leading/trailing spaces",
        "val_readonly_conflict": "Read-only account must differ from the admin account",
        "val_port_conflict": "Port already used by other services: {keys}",
        "val_yes_no": "Please answer y or n",
        "val_mode_invalid": "Enter 1, 2, 3 or demo/core/full",
        "val_tmdb_invalid": "TMDB API Key must not contain whitespace",
    },
}


class WizardError(Exception):
    """User-facing wizard error."""


class InputAbort(Exception):
    """Raised when interactive stdin reaches EOF."""


def t(lang: str, text_key: str, **kwargs: Any) -> str:
    text = TEXTS.get(lang, TEXTS["zh"]).get(text_key, text_key)
    try:
        return text.format(**kwargs)
    except (KeyError, IndexError, ValueError):
        return text


def vmsg(lang: str, code: str) -> str:
    key = "val_" + code
    table = TEXTS.get(lang, TEXTS["zh"])
    if key in table:
        return table[key]
    return TEXTS["zh"].get(key, code)


# ---------------------------------------------------------------------------
# Validators & secret helpers
# ---------------------------------------------------------------------------


def is_sensitive_key(key: str) -> bool:
    upper = str(key).upper()
    return any(token in upper for token in SENSITIVE_KEY_TOKENS)


def mask_value(key: str, value: Optional[str]) -> str:
    if value is None:
        return ""
    if is_sensitive_key(key) and value != "":
        return "***"
    return value


def is_placeholder_value(value: Optional[str]) -> bool:
    if value is None:
        return False
    text = str(value).strip()
    if not text:
        return False
    return bool(PLACEHOLDER_RE.search(text))


def validate_env_value(value: str) -> Tuple[bool, str]:
    if "\x00" in value or "\n" in value or "\r" in value:
        return False, "env_value_invalid"
    if value != value.strip():
        return False, "env_value_invalid"
    return True, ""


def validate_port(value: str) -> Tuple[bool, str]:
    raw = str(value).strip()
    if not raw.isdigit():
        return False, "port_range"
    port = int(raw)
    if port < 1 or port > 65535:
        return False, "port_range"
    return True, ""


def normalize_bool(value: str) -> str:
    return str(value).strip().lower()


def validate_bool(value: str) -> Tuple[bool, str]:
    if normalize_bool(value) in ("true", "false"):
        return True, ""
    return False, "bool_invalid"


def validate_url(value: str) -> Tuple[bool, str]:
    text = str(value).strip()
    if not text or any(ch.isspace() for ch in text):
        return False, "url_invalid"
    try:
        parsed = urlparse(text)
        _ = parsed.port
    except ValueError:
        return False, "url_invalid"
    if parsed.scheme not in ("http", "https") or not parsed.netloc or not parsed.hostname:
        return False, "url_invalid"
    return True, ""


def validate_path(value: str) -> Tuple[bool, str]:
    text = str(value).strip()
    if not text:
        return False, "path_empty"
    if any(ch in text for ch in ("\x00", "\n", "\r")):
        return False, "path_invalid"
    if not text.startswith("/"):
        return False, "path_not_absolute"
    if text == "/":
        return False, "path_root"
    if ".." in PurePosixPath(text).parts:
        return False, "path_traversal"
    return True, ""


def validate_ipv4(value: str) -> Tuple[bool, str]:
    text = str(value).strip()
    try:
        addr = ipaddress.ip_address(text)
    except ValueError:
        return False, "ip_invalid"
    if addr.version != 4:
        return False, "ip_invalid"
    allowed = addr.is_private or addr.is_loopback or addr.is_link_local
    if not allowed:
        for net in TEST_NETWORKS:
            if addr in net:
                allowed = True
                break
    if not allowed:
        return False, "ip_not_lan"
    return True, ""


def validate_hostname(value: str) -> Tuple[bool, str]:
    text = str(value).strip().lower()
    if not text or len(text) > 253 or "." not in text:
        return False, "hostname_invalid"
    if any(ch.isspace() for ch in text) or "/" in text or ":" in text:
        return False, "hostname_invalid"
    if text.startswith(".") or text.endswith("."):
        return False, "hostname_invalid"
    labels = text.split(".")
    for label in labels:
        if not HOSTNAME_LABEL_RE.match(label):
            return False, "hostname_invalid"
    if all(label.isdigit() for label in labels):
        return False, "hostname_invalid"
    return True, ""


def validate_username(value: str) -> Tuple[bool, str]:
    if USERNAME_RE.match(str(value).strip()):
        return True, ""
    return False, "username_invalid"


def validate_scheduler_owner(value: str) -> Tuple[bool, str]:
    if str(value).strip().lower() in ("host", "worker", "disabled"):
        return True, ""
    return False, "scheduler_invalid"


def unknown_worker_jobs(value: str) -> List[str]:
    bad: List[str] = []
    for item in str(value).split(","):
        job = item.strip()
        if not job:
            continue
        if job not in ALLOWED_WORKER_JOBS and job not in bad:
            bad.append(job)
    return bad


def validate_worker_jobs(value: str) -> Tuple[bool, str]:
    if unknown_worker_jobs(value):
        return False, "worker_jobs_invalid"
    return True, ""


def password_strength_issue(value: str) -> str:
    if not value:
        return "required"
    ok, code = validate_env_value(value)
    if not ok:
        return code
    if is_placeholder_value(value):
        return "placeholder"
    lower = value.lower()
    if len(value) < 8 or lower in COMMON_WEAK_PASSWORDS or len(set(value)) < 3:
        return "weak"
    if len(value) < 12:
        return "short"
    return ""


def generate_password(length: int = 24) -> str:
    if length < 12:
        raise ValueError("password length must be >= 12")
    upper = "ABCDEFGHJKLMNPQRSTUVWXYZ"
    lower = "abcdefghijkmnopqrstuvwxyz"
    digits = "23456789"
    special = "!@%+-_"
    alphabet = upper + lower + digits + special
    chars = [
        secrets.choice(upper),
        secrets.choice(lower),
        secrets.choice(digits),
        secrets.choice(special),
    ]
    chars.extend(secrets.choice(alphabet) for _ in range(length - len(chars)))
    secrets.SystemRandom().shuffle(chars)
    return "".join(chars)


def generate_session_secret() -> str:
    # 36 random bytes -> 48 URL-safe characters (>= 32 chars required by web console)
    return secrets.token_urlsafe(36)


# ---------------------------------------------------------------------------
# .env parsing / template rendering
# ---------------------------------------------------------------------------


@dataclass
class EnvEntry:
    key: str
    default: str
    line_number: int
    optional: bool = False


@dataclass
class EnvTemplate:
    path: Path
    entries: List[EnvEntry]
    optional_entries: List[EnvEntry]
    raw_lines: List[str]

    def defaults(self) -> Dict[str, str]:
        out: Dict[str, str] = {}
        for entry in self.entries:
            out[entry.key] = entry.default
        return out

    def keys(self) -> List[str]:
        return [entry.key for entry in self.entries]


def unquote_env_value(raw: str) -> str:
    val = raw.strip()
    if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
        quote = val[0]
        inner = val[1:-1]
        if quote == '"':
            inner = inner.replace('\\"', '"').replace("\\$", "$").replace("\\\\", "\\")
        return inner
    return val


def parse_env_template(path: Path) -> EnvTemplate:
    p = Path(path)
    try:
        raw_text = p.read_text(encoding="utf-8-sig")
    except OSError as exc:
        raise WizardError(str(exc)) from exc
    except UnicodeDecodeError as exc:
        raise WizardError(f"invalid UTF-8: {exc}") from exc
    raw_lines = raw_text.splitlines()
    entries: List[EnvEntry] = []
    optional_entries: List[EnvEntry] = []
    seen_active = set()
    seen_optional = set()
    for lineno, line in enumerate(raw_lines, 1):
        active = ACTIVE_LINE_RE.match(line)
        if active:
            key = active.group(1)
            default = unquote_env_value(active.group(2))
            entries.append(EnvEntry(key=key, default=default, line_number=lineno, optional=False))
            seen_active.add(key)
            continue
        optional = OPTIONAL_LINE_RE.match(line)
        if optional:
            key = optional.group(1)
            if key in seen_active or key in seen_optional:
                continue
            default = unquote_env_value(optional.group(2))
            optional_entries.append(EnvEntry(key=key, default=default, line_number=lineno, optional=True))
            seen_optional.add(key)
    if not entries:
        raise WizardError("no KEY=VALUE entries found in template")
    return EnvTemplate(path=p, entries=entries, optional_entries=optional_entries, raw_lines=raw_lines)


def parse_env_text(text: str) -> Dict[str, Any]:
    if text.startswith("\ufeff"):
        text = text[1:]
    values: Dict[str, str] = {}
    duplicates: List[str] = []
    malformed: List[Dict[str, Any]] = []
    for lineno, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        if "=" not in line:
            malformed.append({"line": lineno, "reason": "missing '='"})
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if not KEY_RE.match(key):
            malformed.append({"line": lineno, "reason": "invalid key"})
            continue
        val = unquote_env_value(val)
        if key in values and key not in duplicates:
            duplicates.append(key)
        values[key] = val
    return {"values": values, "duplicates": duplicates, "malformed": malformed}


def format_env_value(value: Optional[str]) -> str:
    if value is None:
        return ""
    text = str(value)
    if any(ch in text for ch in ("\n", "\r", "\x00")):
        raise WizardError("environment value contains newline or NUL")
    if text == "":
        return ""
    if re.search(r"[\s#\"'$\\]", text):
        escaped = text.replace("\\", "\\\\").replace('"', '\\"').replace("$", "\\$")
        return f'"{escaped}"'
    return text


def render_env(template: EnvTemplate, values: Dict[str, str]) -> str:
    out: List[str] = []
    seen = set()
    for raw in template.raw_lines:
        match = ACTIVE_LINE_RE.match(raw)
        if match:
            key = match.group(1)
            if key in values:
                out.append(f"{key}={format_env_value(values[key])}")
                seen.add(key)
            else:
                out.append(raw)
        else:
            out.append(raw)
    missing = [key for key in values if key not in seen]
    if missing:
        out.append("")
        out.append("# Added by ft_setup_wizard.py (keys not present in template)")
        for key in missing:
            out.append(f"{key}={format_env_value(values[key])}")
    return "\n".join(out).rstrip("\n") + "\n"


def mask_env_content(content: str) -> str:
    out: List[str] = []
    for line in content.splitlines():
        match = re.match(r"^(\s*(?:export\s+)?)([A-Za-z_][A-Za-z0-9_]*)=(.*)$", line)
        if match and is_sensitive_key(match.group(2)):
            prefix, key, raw_val = match.groups()
            if unquote_env_value(raw_val) != "":
                out.append(f"{prefix}{key}=***")
            else:
                out.append(line)
        else:
            out.append(line)
    text = "\n".join(out)
    if content.endswith("\n"):
        text += "\n"
    return text


# ---------------------------------------------------------------------------
# Config composition
# ---------------------------------------------------------------------------


def build_config(
    mode: str,
    template: EnvTemplate,
    overrides: Optional[Dict[str, str]] = None,
) -> Tuple[Dict[str, str], List[str]]:
    if mode not in MODES:
        raise WizardError(f"unknown mode: {mode}")
    overrides = dict(overrides or {})
    values: Dict[str, str] = {}
    for entry in template.entries:
        default = entry.default
        if is_placeholder_value(default):
            default = ""
        values[entry.key] = default
    for key, val in overrides.items():
        values[key] = "" if val is None else str(val)

    # --- derived paths ---
    base_dir = values.get("FT_BASE_DIR") or "/opt/cmcc-theater"
    values["FT_BASE_DIR"] = base_dir
    for key, suffix in (
        ("FT_OPENLIST_DIR", "runtime/openlist"),
        ("FT_PANSOU_DIR", "runtime/pansou"),
        ("FT_LUCKY_DIR", "runtime/lucky"),
        ("FT_TRANSIT_DIR", "runtime/_ft_transit"),
    ):
        if key not in overrides:
            values[key] = f"{base_dir}/{suffix}"
    if "FT_DATA_VOLUME" not in overrides:
        values["FT_DATA_VOLUME"] = base_dir
    puid = values.get("PUID") or "1000"
    if "FT_BACKUP_MEMORY_ROOT" not in overrides:
        values["FT_BACKUP_MEMORY_ROOT"] = f"/run/ft-backup-{puid}"

    # --- host & domains ---
    if "FT_HOST_LAN_IP" not in overrides:
        if mode == "demo":
            values["FT_HOST_LAN_IP"] = "127.0.0.1"
    host_ip = values.get("FT_HOST_LAN_IP") or "127.0.0.1"
    values["FT_HOST_LAN_IP"] = host_ip
    if "FT_TRUSTED_PROXY_IP" not in overrides:
        values["FT_TRUSTED_PROXY_IP"] = host_ip
    if "FT_NAS_SSH_TARGET" not in overrides:
        values["FT_NAS_SSH_TARGET"] = f"theater@{host_ip}"
    if not values.get("FT_MV_DOMAIN"):
        values["FT_MV_DOMAIN"] = "mv.example.com"
    if not values.get("FT_DAV_DOMAIN"):
        values["FT_DAV_DOMAIN"] = "dav.example.com"

    # --- ports & internal URLs ---
    for key in PORT_KEYS:
        if key not in values:
            values[key] = ""
    if "FT_CASX_ORIGIN" not in overrides:
        values["FT_CASX_ORIGIN"] = f"http://127.0.0.1:{values.get('FT_CASX_PORT', '')}"
    if "FT_CASX_URL" not in overrides:
        values["FT_CASX_URL"] = f"{values['FT_CASX_ORIGIN']}/api"
    if "FT_OPENLIST_URL" not in overrides:
        values["FT_OPENLIST_URL"] = f"http://127.0.0.1:{values.get('FT_OPENLIST_PORT', '')}"
    if "FT_WEBDAV_URL" not in overrides:
        values["FT_WEBDAV_URL"] = f"http://127.0.0.1:{values.get('FT_WEBDAV_PORT', '')}"
    if "FT_PANSOU_URL" not in overrides:
        values["FT_PANSOU_URL"] = f"http://127.0.0.1:{values.get('FT_PANSOU_PORT', '')}"

    # --- read-only WebDAV account & derived Basic Auth prefix ---
    ro_user = values.get("FT_WEBDAV_READONLY_USER") or "media_reader"
    values["FT_WEBDAV_READONLY_USER"] = ro_user
    if "FT_WEBDAV_USER_B64_PREFIX" not in overrides:
        values["FT_WEBDAV_USER_B64_PREFIX"] = base64.b64encode(
            (ro_user + ":").encode("utf-8")
        ).decode("ascii")

    # --- mode-driven scheduler / demo flags ---
    values["FT_WEB_DEMO_MODE"] = "true" if mode == "demo" else "false"
    values["FT_SCHEDULER_OWNER"] = MODE_OWNER[mode]

    # --- secrets (generated when missing/blank) ---
    generated: List[str] = []
    if not values.get("FT_WEB_ADMIN_PASSWORD"):
        values["FT_WEB_ADMIN_PASSWORD"] = generate_password(24)
        generated.append("FT_WEB_ADMIN_PASSWORD")
    if not values.get("FT_WEB_SESSION_SECRET"):
        values["FT_WEB_SESSION_SECRET"] = generate_session_secret()
        generated.append("FT_WEB_SESSION_SECRET")

    if "FT_WEB_ADMIN_USER" not in values or not values.get("FT_WEB_ADMIN_USER"):
        values["FT_WEB_ADMIN_USER"] = "admin"

    return values, generated


# ---------------------------------------------------------------------------
# Validation / check analysis
# ---------------------------------------------------------------------------


def _effective_url_port(url: str) -> Optional[int]:
    try:
        parsed = urlparse(url)
        if parsed.port is not None:
            return parsed.port
    except ValueError:
        return None
    if parsed.scheme == "https":
        return 443
    if parsed.scheme == "http":
        return 80
    return None


def analyze_values(
    values: Dict[str, str],
    template: EnvTemplate,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], Dict[str, Any]]:
    errors: List[Dict[str, Any]] = []
    warnings: List[Dict[str, Any]] = []

    def err(code: str, message: str, key: Optional[str] = None) -> None:
        errors.append({"code": code, "key": key, "message": message})

    def warn(code: str, message: str, key: Optional[str] = None) -> None:
        warnings.append({"code": code, "key": key, "message": message})

    meta: Dict[str, Any] = {}
    template_keys = [entry.key for entry in template.entries]
    template_key_set = set(template_keys)

    missing_required = [key for key in REQUIRED_KEYS if key not in values]
    for key in missing_required:
        err("missing_key", f"缺少必需配置项 {key}", key)
    optional_keys = [key for key in template_keys if key not in REQUIRED_KEYS]
    missing_optional = [key for key in optional_keys if key not in values]
    if missing_optional:
        warn("missing_optional_keys", "缺少可选配置项: " + ", ".join(missing_optional))
    meta["missing_required"] = missing_required
    meta["missing_optional"] = missing_optional
    known_keys = template_key_set | {entry.key for entry in template.optional_entries}
    meta["unknown_keys"] = sorted(key for key in values if key not in known_keys)

    # Placeholder detection across every present key (secrets never echoed).
    for key in values:
        if is_placeholder_value(values[key]):
            err("placeholder_value", f"配置项 {key} 仍是未替换的占位符，请填写真实值", key)

    for key in REQUIRED_KEYS:
        if key in values and values[key] == "" and key not in (
            "FT_WEB_ADMIN_PASSWORD",
            "FT_WEB_SESSION_SECRET",
        ):
            err("empty_value", f"必需配置项 {key} 为空", key)

    # --- simple numeric / umask sanity ---
    for key in ("PUID", "PGID"):
        val = values.get(key, "").strip()
        if val and not val.isdigit():
            err("invalid_uid_gid", f"{key} 必须是非负整数", key)
    umask = values.get("UMASK", "").strip()
    if umask and not re.fullmatch(r"0?[0-7]{3}", umask):
        warn("invalid_umask", "UMASK 建议使用 3 位八进制（如 022）", "UMASK")

    # --- host IP ---
    host_ip = values.get("FT_HOST_LAN_IP", "").strip()
    if host_ip:
        try:
            addr = ipaddress.ip_address(host_ip)
        except ValueError:
            err("invalid_ip", "FT_HOST_LAN_IP 不是合法 IPv4 地址", "FT_HOST_LAN_IP")
        else:
            if addr.version != 4:
                err("invalid_ip", "FT_HOST_LAN_IP 必须是 IPv4 地址", "FT_HOST_LAN_IP")
            elif any(addr in net for net in TEST_NETWORKS):
                warn(
                    "example_ip",
                    f"FT_HOST_LAN_IP={host_ip} 属于文档示例网段，部署前请改为真实局域网 IP",
                    "FT_HOST_LAN_IP",
                )
            elif not (addr.is_private or addr.is_loopback or addr.is_link_local):
                err(
                    "invalid_ip",
                    f"FT_HOST_LAN_IP={host_ip} 不是局域网/回环地址",
                    "FT_HOST_LAN_IP",
                )

    trusted = values.get("FT_TRUSTED_PROXY_IP", "").strip()
    if trusted:
        valid_trusted = False
        try:
            ipaddress.ip_address(trusted)
            valid_trusted = True
        except ValueError:
            try:
                ipaddress.ip_network(trusted, strict=False)
                valid_trusted = True
            except ValueError:
                valid_trusted = False
        if not valid_trusted:
            err("invalid_ip", "FT_TRUSTED_PROXY_IP 应为合法 IP 或 CIDR", "FT_TRUSTED_PROXY_IP")

    # --- domains ---
    for key in ("FT_MV_DOMAIN", "FT_DAV_DOMAIN"):
        value = values.get(key, "").strip()
        if not value:
            continue
        ok, _ = validate_hostname(value)
        if not ok:
            err("invalid_domain", f"{key} 不是合法域名（不要带 http://、端口或路径）", key)
        elif value.lower() == "example.com" or value.lower().endswith(".example.com"):
            warn("example_domain", f"{key}={value} 仍是示例域名，公网部署前请替换为真实域名", key)

    # --- URLs & URL/port consistency ---
    url_keys = [
        entry.key
        for entry in template.entries
        if entry.key.endswith("_URL") or entry.key == "FT_CASX_ORIGIN"
    ]
    for key in url_keys:
        value = values.get(key, "").strip()
        if not value:
            continue
        ok, _ = validate_url(value)
        if not ok:
            err("invalid_url", f"{key} 不是合法的 http(s) URL", key)
            continue
        port_key = URL_PORT_MAP.get(key)
        if port_key and values.get(port_key, "").strip():
            port_ok, _ = validate_port(values[port_key])
            if port_ok:
                url_port = _effective_url_port(value)
                if url_port is not None and str(url_port) != str(int(values[port_key].strip())):
                    warn(
                        "url_port_mismatch",
                        f"{key} 的端口 {url_port} 与 {port_key}={values[port_key].strip()} 不一致",
                        key,
                    )

    # --- paths ---
    for key in ABS_PATH_KEYS:
        value = values.get(key, "").strip()
        if not value:
            continue
        ok, _ = validate_path(value)
        if not ok:
            err("invalid_path", f"{key} 必须是绝对路径、不能为根目录且不能包含 ..", key)
    transit = values.get("FT_TRANSIT_DIR", "").strip()
    openlist = values.get("FT_OPENLIST_DIR", "").strip()
    if transit and (transit == "/tmp" or transit.startswith("/tmp/")):
        warn(
            "transit_volatile",
            "FT_TRANSIT_DIR 位于 /tmp 系统临时目录，占用系统盘且重启可能丢失",
            "FT_TRANSIT_DIR",
        )
    if transit and openlist and (
        transit == openlist or transit.startswith(openlist.rstrip("/") + "/")
    ):
        warn(
            "transit_in_openlist",
            "FT_TRANSIT_DIR 不应位于 FT_OPENLIST_DIR 内",
            "FT_TRANSIT_DIR",
        )

    # --- ports ---
    parsed_ports: Dict[int, List[str]] = {}
    for key in PORT_KEYS:
        if key not in values:
            continue
        raw = values[key].strip()
        if raw == "":
            continue
        ok, _ = validate_port(raw)
        if not ok:
            err("invalid_port", f"{key}={raw} 无效（端口必须是 1-65535 的整数）", key)
            continue
        parsed_ports.setdefault(int(raw), []).append(key)
    port_conflicts: List[Dict[str, Any]] = []
    for port, keys in sorted(parsed_ports.items()):
        if len(keys) > 1:
            port_conflicts.append({"port": port, "keys": keys})
            err(
                "port_conflict",
                f"端口 {port} 冲突：{', '.join(keys)} 不能共用同一宿主机端口",
                ",".join(keys),
            )
    meta["port_conflicts"] = port_conflicts

    # --- scheduler owner / worker settings ---
    demo_raw = values.get("FT_WEB_DEMO_MODE", "").strip().lower()
    demo_mode = demo_raw == "true"
    if "FT_WEB_DEMO_MODE" in values and demo_raw not in ("", "true", "false"):
        err("invalid_bool", "FT_WEB_DEMO_MODE 必须为 true 或 false", "FT_WEB_DEMO_MODE")

    interval_raw = values.get("FT_WORKER_INTERVAL_SEC", "").strip()
    if interval_raw and (not interval_raw.isdigit() or int(interval_raw) < 30):
        err(
            "invalid_worker_interval",
            "FT_WORKER_INTERVAL_SEC 必须是 >= 30 的整数（秒）",
            "FT_WORKER_INTERVAL_SEC",
        )
    jobs_raw = values.get("FT_WORKER_JOBS", "").strip()
    if jobs_raw:
        bad_jobs = unknown_worker_jobs(jobs_raw)
        if bad_jobs:
            err(
                "invalid_worker_jobs",
                "FT_WORKER_JOBS 含未知任务: " + ", ".join(bad_jobs),
                "FT_WORKER_JOBS",
            )

    owner_raw = values.get("FT_SCHEDULER_OWNER", "").strip().lower()
    if "FT_SCHEDULER_OWNER" in values and owner_raw != "":
        if owner_raw not in ("host", "worker", "disabled"):
            err(
                "invalid_scheduler_owner",
                "FT_SCHEDULER_OWNER 只能是 host / worker / disabled",
                "FT_SCHEDULER_OWNER",
            )
        else:
            if demo_mode and owner_raw != "disabled":
                err(
                    "scheduler_conflict",
                    f"Demo 模式 (FT_WEB_DEMO_MODE=true) 需设置 FT_SCHEDULER_OWNER=disabled，当前为 {owner_raw}",
                    "FT_SCHEDULER_OWNER",
                )
            if not demo_mode and owner_raw == "disabled":
                warn(
                    "scheduler_disabled",
                    "FT_SCHEDULER_OWNER=disabled：主机 Cron 与 ft-worker 均不会执行调度任务",
                    "FT_SCHEDULER_OWNER",
                )
            if not demo_mode and owner_raw == "host":
                warn(
                    "host_cron_reminder",
                    "FT_SCHEDULER_OWNER=host：请确认未启用 ft-worker 调度，并已安装宿主机 crontab",
                    "FT_SCHEDULER_OWNER",
                )
            if owner_raw == "worker" and jobs_raw == "":
                warn(
                    "worker_jobs_empty",
                    "FT_WORKER_JOBS 为空，ft-worker 不会执行任何任务",
                    "FT_WORKER_JOBS",
                )

    # --- public scheme ---
    scheme = values.get("FT_PUBLIC_SCHEME", "").strip().lower()
    if scheme and scheme not in ("http", "https"):
        err("invalid_scheme", "FT_PUBLIC_SCHEME 只能是 http 或 https", "FT_PUBLIC_SCHEME")
    elif scheme == "http":
        warn(
            "insecure_scheme",
            "FT_PUBLIC_SCHEME=http 明文传输，公网部署建议使用 https",
            "FT_PUBLIC_SCHEME",
        )

    # --- web console credentials ---
    admin_user = values.get("FT_WEB_ADMIN_USER", "").strip()
    if admin_user:
        ok, _ = validate_username(admin_user)
        if not ok:
            err(
                "invalid_username",
                "FT_WEB_ADMIN_USER 只能包含字母、数字、下划线和 .-，长度 1-64",
                "FT_WEB_ADMIN_USER",
            )

    pw = values.get("FT_WEB_ADMIN_PASSWORD", "")
    pw_placeholder = is_placeholder_value(pw)
    if pw == "":
        if demo_mode:
            warn(
                "web_admin_password_empty_demo",
                "Demo 模式下 FT_WEB_ADMIN_PASSWORD 为空，Web 控制台将保持只读锁定",
                "FT_WEB_ADMIN_PASSWORD",
            )
        else:
            err(
                "web_admin_password_empty",
                "未设置 FT_WEB_ADMIN_PASSWORD，Web 控制台登录将被锁定（fail-closed）",
                "FT_WEB_ADMIN_PASSWORD",
            )
    elif not pw_placeholder:
        issue = password_strength_issue(pw)
        if issue == "weak":
            err(
                "weak_password",
                "FT_WEB_ADMIN_PASSWORD 过弱（至少 12 位且避免常见密码/重复字符）",
                "FT_WEB_ADMIN_PASSWORD",
            )
        elif issue == "short":
            warn(
                "weak_password",
                "FT_WEB_ADMIN_PASSWORD 长度不足 12 位，建议使用更长随机密码",
                "FT_WEB_ADMIN_PASSWORD",
            )

    session_secret = values.get("FT_WEB_SESSION_SECRET", "")
    secret_placeholder = is_placeholder_value(session_secret)
    if session_secret == "":
        err(
            "web_session_secret_empty",
            "未设置 FT_WEB_SESSION_SECRET，Web 会话签名密钥缺失",
            "FT_WEB_SESSION_SECRET",
        )
    elif not secret_placeholder:
        if len(session_secret) < 16:
            err(
                "weak_session_secret",
                "FT_WEB_SESSION_SECRET 长度不足 16 字符（LIVE 模式将拒绝写入）",
                "FT_WEB_SESSION_SECRET",
            )
        elif len(session_secret) < 32:
            warn(
                "weak_session_secret",
                "FT_WEB_SESSION_SECRET 建议使用 32 位以上随机字符",
                "FT_WEB_SESSION_SECRET",
            )

    readonly_user = values.get("FT_WEBDAV_READONLY_USER", "").strip()
    if readonly_user:
        ok, _ = validate_username(readonly_user)
        if not ok:
            err(
                "invalid_username",
                "FT_WEBDAV_READONLY_USER 只能包含字母、数字、下划线和 .-，长度 1-64",
                "FT_WEBDAV_READONLY_USER",
            )
        if admin_user and readonly_user == admin_user:
            err(
                "readonly_user_conflict",
                "FT_WEBDAV_READONLY_USER 不得与 FT_WEB_ADMIN_USER 相同（只读账号必须独立）",
                "FT_WEBDAV_READONLY_USER",
            )
        prefix = values.get("FT_WEBDAV_USER_B64_PREFIX", "").strip()
        if prefix:
            expected = base64.b64encode((readonly_user + ":").encode("utf-8")).decode("ascii")
            if prefix != expected:
                warn(
                    "webdav_b64_prefix_mismatch",
                    "FT_WEBDAV_USER_B64_PREFIX 与 FT_WEBDAV_READONLY_USER 不一致（render-nginx.sh 会重新计算，建议更新）",
                    "FT_WEBDAV_USER_B64_PREFIX",
                )

    tmdb = values.get("FT_TMDB_API_KEY", "").strip()
    if "FT_TMDB_API_KEY" in values and tmdb == "" and not is_placeholder_value(values.get("FT_TMDB_API_KEY", "")):
        warn("tmdb_key_empty", "未配置 FT_TMDB_API_KEY，元数据刮削/TMDB 校验不可用", "FT_TMDB_API_KEY")

    if demo_raw == "true":
        detected_mode = "demo"
    elif owner_raw == "worker":
        detected_mode = "core"
    elif owner_raw in ("host", "disabled"):
        detected_mode = "full"
    else:
        detected_mode = None
    meta["mode"] = detected_mode
    meta["demo_mode"] = demo_mode

    return errors, warnings, meta


def check_env_file(env_path: Path, template_path: Path = DEFAULT_ENV_TEMPLATE) -> Dict[str, Any]:
    p = Path(env_path).expanduser()
    tpl_path = Path(template_path).expanduser()
    report: Dict[str, Any] = {
        "schema": SCHEMA_CHECK,
        "ok": False,
        "env_file": str(p),
        "template_file": str(tpl_path),
        "mode": None,
        "parsed_keys": 0,
        "template_keys": 0,
        "missing_required": [],
        "missing_optional": [],
        "unknown_keys": [],
        "duplicates": [],
        "malformed_lines": [],
        "port_conflicts": [],
        "permissions": {"mode": None, "expected": "0600", "ok": False, "checked": False},
        "errors": [],
        "warnings": [],
        "summary": {"errors": 0, "warnings": 0},
    }
    try:
        template = parse_env_template(tpl_path)
    except WizardError as exc:
        report["errors"].append(
            {"code": "template_error", "key": None, "message": f"无法读取配置模板 {tpl_path}: {exc}"}
        )
        report["summary"] = {"errors": 1, "warnings": 0}
        return report
    report["template_keys"] = len(template.entries)

    if not p.exists():
        report["errors"].append(
            {"code": "file_not_found", "key": None, "message": f"配置文件不存在: {p}"}
        )
        report["summary"] = {"errors": len(report["errors"]), "warnings": 0}
        return report
    if not p.is_file():
        report["errors"].append(
            {"code": "not_a_file", "key": None, "message": f"路径不是普通文件: {p}"}
        )
        report["summary"] = {"errors": len(report["errors"]), "warnings": 0}
        return report
    try:
        st = p.stat()
        raw_bytes = p.read_bytes()
    except OSError as exc:
        report["errors"].append(
            {"code": "file_unreadable", "key": None, "message": f"无法读取配置文件: {exc}"}
        )
        report["summary"] = {"errors": len(report["errors"]), "warnings": 0}
        return report

    mode = stat.S_IMODE(st.st_mode)
    mode_text = f"{mode:04o}"
    report["permissions"] = {
        "mode": mode_text,
        "expected": "0600",
        "ok": mode == 0o600,
        "checked": True,
    }
    if mode != 0o600:
        report["errors"].append(
            {
                "code": "invalid_permissions",
                "key": None,
                "message": f".env 权限为 {mode_text}，应为 0600（请执行 chmod 600 {p.name}）",
            }
        )

    text = raw_bytes.decode("utf-8", errors="replace")
    if b"\x00" in raw_bytes:
        report["warnings"].append(
            {"code": "nul_bytes", "key": None, "message": "文件中包含 NUL 字节，文件可能已损坏"}
        )
    if "\ufffd" in text:
        report["warnings"].append(
            {"code": "invalid_encoding", "key": None, "message": "文件包含无法按 UTF-8 解码的字节，已容错跳过"}
        )

    parsed = parse_env_text(text)
    values = parsed["values"]
    report["parsed_keys"] = len(values)
    report["duplicates"] = parsed["duplicates"]
    report["malformed_lines"] = parsed["malformed"]
    for dup in parsed["duplicates"]:
        report["warnings"].append(
            {"code": "duplicate_key", "key": dup, "message": f"配置项 {dup} 重复出现，后出现的值生效"}
        )
    for item in parsed["malformed"]:
        report["warnings"].append(
            {
                "code": "malformed_line",
                "key": None,
                "message": f"第 {item['line']} 行格式异常（{item['reason']}），已忽略",
            }
        )

    errors, warnings, meta = analyze_values(values, template)
    report["errors"].extend(errors)
    report["warnings"].extend(warnings)
    report["missing_required"] = meta.get("missing_required", [])
    report["missing_optional"] = meta.get("missing_optional", [])
    report["unknown_keys"] = meta.get("unknown_keys", [])
    report["port_conflicts"] = meta.get("port_conflicts", [])
    report["mode"] = meta.get("mode")
    report["summary"] = {"errors": len(report["errors"]), "warnings": len(report["warnings"])}
    report["ok"] = len(report["errors"]) == 0
    return report


def format_check_text(report: Dict[str, Any]) -> str:
    lines: List[str] = []
    lines.append(f"配置体检: {report['env_file']}")
    lines.append(f"模板文件: {report['template_file']}（{report['template_keys']} 个配置项）")
    perms = report["permissions"]
    if perms["checked"]:
        if perms["ok"]:
            lines.append(f"文件权限: {perms['mode']}，正常")
        else:
            lines.append(f"文件权限: 异常（当前 {perms['mode']}，应为 {perms['expected']}）")
    else:
        lines.append("文件权限: 未检查")
    if report["mode"]:
        lines.append(f"检测到的部署模式: {report['mode']}")
    lines.append(f"已解析配置项: {report['parsed_keys']}")
    if report["errors"]:
        lines.append(f"错误 ({len(report['errors'])}):")
        for item in report["errors"]:
            key = f"[{item['key']}] " if item.get("key") else ""
            lines.append(f"  - {key}{item['message']}")
    if report["warnings"]:
        lines.append(f"警告 ({len(report['warnings'])}):")
        for item in report["warnings"]:
            key = f"[{item['key']}] " if item.get("key") else ""
            lines.append(f"  - {key}{item['message']}")
    if report["ok"]:
        lines.append(f"结论: 通过（0 个错误，{len(report['warnings'])} 个警告）")
    else:
        lines.append(f"结论: 未通过（{len(report['errors'])} 个错误，{len(report['warnings'])} 个警告）")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Atomic IO
# ---------------------------------------------------------------------------


def atomic_write_bytes(path: Path, data: bytes, mode: int = 0o600) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd: Optional[int] = None
    tmp_path: Optional[Path] = None
    try:
        fd, tmp_name = tempfile.mkstemp(
            prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent)
        )
        tmp_path = Path(tmp_name)
        os.fchmod(fd, mode)
        with os.fdopen(fd, "wb") as handle:
            fd = None
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(str(tmp_path), str(target))
        tmp_path = None
        os.chmod(str(target), mode)
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        if tmp_path is not None:
            try:
                tmp_path.unlink()
            except OSError:
                pass


def atomic_write_text(path: Path, text: str, mode: int = 0o600) -> None:
    atomic_write_bytes(path, text.encode("utf-8"), mode=mode)


def backup_file(src: Path, mode: int = 0o600) -> Path:
    timestamp = time.strftime("%Y%m%d-%H%M%S")
    candidate = src.with_name(f"{src.name}.bak.{timestamp}")
    counter = 2
    while candidate.exists():
        candidate = src.with_name(f"{src.name}.bak.{timestamp}.{counter}")
        counter += 1
    data = src.read_bytes()
    atomic_write_bytes(candidate, data, mode=mode)
    return candidate


# ---------------------------------------------------------------------------
# Interactive wizard helpers
# ---------------------------------------------------------------------------


def _ask(prompt: str, secret: bool = False) -> str:
    try:
        if secret and sys.stdin.isatty():
            return getpass.getpass(prompt)
        return input(prompt)
    except EOFError as exc:
        raise InputAbort() from exc


def _ask_with_validator(
    lang: str,
    prompt: str,
    default: Optional[str],
    validator: Any,
    *,
    secret: bool = False,
    required: bool = False,
) -> str:
    while True:
        suffix = f" [{default}]" if default else ""
        raw = _ask(f"{prompt}{suffix}: ", secret=secret)
        value = raw if raw != "" else (default or "")
        if value == "" and required:
            print(t(lang, "invalid_input", msg=vmsg(lang, "required")))
            continue
        ok, code = validator(value)
        if ok:
            return value
        print(t(lang, "invalid_input", msg=vmsg(lang, code)))


def _ask_yes_no(lang: str, prompt: str, default_yes: bool = True) -> bool:
    hint = "[Y/n]" if default_yes else "[y/N]"
    while True:
        raw = _ask(f"{prompt} {hint}: ").strip().lower()
        if raw == "":
            return default_yes
        if raw in ("y", "yes", "是"):
            return True
        if raw in ("n", "no", "否"):
            return False
        print(t(lang, "invalid_input", msg=vmsg(lang, "yes_no")))


def _validate_optional_tmdb(value: str) -> Tuple[bool, str]:
    if value == "":
        return True, ""
    ok, code = validate_env_value(value)
    if not ok:
        return False, code
    if is_placeholder_value(value):
        return False, "placeholder"
    if any(ch.isspace() for ch in value):
        return False, "tmdb_invalid"
    return True, ""


def _make_password_validator() -> Any:
    def validator(value: str) -> Tuple[bool, str]:
        issue = password_strength_issue(value)
        if issue == "":
            return True, ""
        if issue == "short":
            return False, "password_weak"
        return False, issue

    return validator


def _make_secret_validator() -> Any:
    def validator(value: str) -> Tuple[bool, str]:
        if value == "":
            return False, "required"
        ok, code = validate_env_value(value)
        if not ok:
            return False, code
        if is_placeholder_value(value):
            return False, "placeholder"
        if len(value) < 32:
            return False, "secret_short"
        return True, ""

    return validator


def ask_port_with_conflict(
    lang: str,
    prompt: str,
    key: str,
    default: str,
    current_values: Dict[str, str],
    port_map: Dict[int, set],
    validator: Any,
) -> str:
    while True:
        suffix = f" [{default}]" if default else ""
        raw = _ask(f"{prompt}{suffix}: ")
        value = raw if raw != "" else default
        ok, code = validator(value)
        if not ok:
            print(t(lang, "invalid_input", msg=vmsg(lang, code)))
            continue
        port = int(value)
        others = sorted(k for k in port_map.get(port, set()) if k != key)
        if others:
            print(t(lang, "invalid_input", msg=vmsg(lang, "port_conflict").format(keys=", ".join(others))))
            continue
        old = current_values.get(key, "")
        if old.isdigit() and key in port_map.get(int(old), set()):
            port_map[int(old)].discard(key)
            if not port_map[int(old)]:
                port_map.pop(int(old), None)
        current_values[key] = str(port)
        port_map.setdefault(port, set()).add(key)
        return str(port)


def _parse_mode_choice(raw: str) -> Optional[str]:
    value = raw.strip().lower()
    mapping = {"1": "demo", "2": "core", "3": "full", "demo": "demo", "core": "core", "full": "full"}
    return mapping.get(value)


def next_steps(mode: str, lang: str, host: str, web_port: str, tmdb_missing: bool) -> List[str]:
    steps: List[str] = []
    if mode == "demo":
        steps.append(t(lang, "next_compose_demo"))
    elif mode == "core":
        steps.append(t(lang, "next_render"))
        steps.append(t(lang, "next_compose_core"))
    else:
        steps.append(t(lang, "next_render"))
        steps.append(t(lang, "next_compose_full"))
        steps.append(t(lang, "next_full_cron"))
    if host and web_port:
        steps.append(t(lang, "next_web_console", host=host, port=web_port))
    if tmdb_missing:
        steps.append(t(lang, "next_tmdb"))
    return steps


# ---------------------------------------------------------------------------
# Generation finalizer
# ---------------------------------------------------------------------------


def _emit_generation_error(
    json_output: bool,
    code: str,
    message: str,
    exit_code: int,
    lang: str = "zh",
) -> int:
    if json_output:
        payload = {
            "schema": SCHEMA_GENERATE,
            "ok": False,
            "error": {"code": code, "message": message},
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(message, file=sys.stderr)
    return exit_code


def finalize_generation(
    *,
    mode: str,
    lang: str,
    template: EnvTemplate,
    values: Dict[str, str],
    generated_keys: List[str],
    env_path: Path,
    policy_path: Path,
    policy_template_path: Path,
    want_policy: bool,
    content_filter_enabled: Optional[bool],
    dry_run: bool,
    force: bool,
    json_output: bool,
    analysis_warnings: Optional[List[Dict[str, Any]]] = None,
) -> int:
    analysis_warnings = analysis_warnings or []
    try:
        env_content = render_env(template, values)
    except WizardError as exc:
        return _emit_generation_error(json_output, "render_failed", str(exc), 1, lang)

    policy_content: Optional[str] = None
    if want_policy:
        try:
            raw = policy_template_path.read_text(encoding="utf-8")
            policy_data = json.loads(raw)
            if not isinstance(policy_data, dict):
                raise ValueError("policy template must be a JSON object")
        except (OSError, ValueError) as exc:
            message = t(lang, "err_policy_template", path=policy_template_path, msg=exc)
            return _emit_generation_error(json_output, "policy_template_error", message, 2, lang)
        if content_filter_enabled is not None:
            content_filter = policy_data.get("content_filter")
            if isinstance(content_filter, dict):
                content_filter["enabled"] = bool(content_filter_enabled)
        policy_content = json.dumps(policy_data, ensure_ascii=False, indent=2) + "\n"

    steps = next_steps(
        mode,
        lang,
        str(values.get("FT_HOST_LAN_IP", "")),
        str(values.get("FT_WEB_PORT", "")),
        tmdb_missing=values.get("FT_TMDB_API_KEY", "").strip() == "",
    )

    if dry_run:
        masked = mask_env_content(env_content)
        payload: Dict[str, Any] = {
            "schema": SCHEMA_GENERATE,
            "ok": True,
            "mode": mode,
            "lang": lang,
            "dry_run": True,
            "env_file": str(env_path),
            "env_written": False,
            "backup": None,
            "policy_file": str(policy_path) if want_policy else None,
            "policy_written": False,
            "policy_backup": None,
            "template_file": str(template.path),
            "env_template_keys": len(template.entries),
            "secrets_generated": generated_keys,
            "masked_preview": masked,
            "warnings": analysis_warnings,
            "next_steps": steps,
        }
        if json_output:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            print(t(lang, "dry_run_header"))
            print(masked.rstrip("\n"))
            if want_policy:
                print(t(lang, "gen_plan_policy", path=policy_path))
            if analysis_warnings:
                print(t(lang, "gen_warnings"))
                for item in analysis_warnings:
                    print(f"  - {item['message']}")
            print(t(lang, "dry_run_footer"))
        return 0

    if env_path.exists() and not force:
        message = t(lang, "err_env_exists", path=env_path)
        return _emit_generation_error(json_output, "target_exists", message, 1, lang)

    backup_path: Optional[Path] = None
    policy_backup: Optional[Path] = None
    notices: List[str] = []
    policy_written = False
    try:
        if env_path.exists():
            backup_path = backup_file(env_path)
        policy_to_write = False
        if want_policy:
            if policy_path.exists():
                if force:
                    policy_backup = backup_file(policy_path)
                    policy_to_write = True
                else:
                    notices.append(t(lang, "policy_exists_skipped", path=policy_path))
                    policy_to_write = False
            else:
                policy_to_write = True
        atomic_write_text(env_path, env_content, mode=0o600)
        if want_policy and policy_to_write and policy_content is not None:
            atomic_write_text(policy_path, policy_content, mode=0o644)
            policy_written = True
    except OSError as exc:
        message = t(lang, "err_write_failed", msg=exc)
        return _emit_generation_error(json_output, "write_failed", message, 2, lang)

    payload = {
        "schema": SCHEMA_GENERATE,
        "ok": True,
        "mode": mode,
        "lang": lang,
        "dry_run": False,
        "env_file": str(env_path),
        "env_written": True,
        "backup": str(backup_path) if backup_path else None,
        "policy_file": str(policy_path) if want_policy else None,
        "policy_written": policy_written,
        "policy_backup": str(policy_backup) if policy_backup else None,
        "template_file": str(template.path),
        "env_template_keys": len(template.entries),
        "secrets_generated": generated_keys,
        "warnings": analysis_warnings,
        "notices": notices,
        "next_steps": steps,
    }
    if json_output:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(t(lang, "gen_done", mode=mode))
        print(t(lang, "gen_env_path", path=env_path))
        if backup_path:
            print(t(lang, "gen_backup", path=backup_path))
        if want_policy and policy_written:
            print(t(lang, "gen_policy_path", path=policy_path))
            if policy_backup:
                print(t(lang, "gen_policy_backup", path=policy_backup))
        elif not want_policy:
            print(t(lang, "gen_policy_skipped"))
        else:
            print(t(lang, "gen_policy_skipped"))
        for notice in notices:
            print(f"  {notice}")
        if generated_keys:
            print(t(lang, "gen_secrets", keys=", ".join(generated_keys)))
        if analysis_warnings:
            print(t(lang, "gen_warnings"))
            for item in analysis_warnings:
                print(f"  - {item['message']}")
        print(t(lang, "next_steps"))
        for step in steps:
            print(step)
    return 0


# ---------------------------------------------------------------------------
# Interactive flow / main
# ---------------------------------------------------------------------------


def run_interactive(
    *,
    lang: str,
    template: EnvTemplate,
    env_path: Path,
    policy_path: Path,
    policy_template_path: Path,
    args: argparse.Namespace,
) -> int:
    print(t(lang, "welcome", version=VERSION))

    # Step 1: mode selection
    print(t(lang, "step1_title"))
    print(t(lang, "step1_desc"))
    if args.mode:
        mode = args.mode
        print(t(lang, "mode_prechosen", mode=mode))
    else:
        while True:
            raw = _ask(f"{t(lang, 'step1_prompt')}: ")
            mode = _parse_mode_choice(raw)
            if mode:
                break
            print(t(lang, "invalid_input", msg=vmsg(lang, "mode_invalid")))

    # Step 2: template parse summary
    print(t(lang, "step2_title"))
    print(
        t(
            lang,
            "step2_summary",
            path=template.path,
            count=len(template.entries),
            optional=len(template.optional_entries),
        )
    )

    # Step 3: required settings
    print(t(lang, "step3_title"))
    defaults = template.defaults()
    overrides: Dict[str, str] = {}

    base_default = defaults.get("FT_BASE_DIR") or "/opt/cmcc-theater"
    base_dir = _ask_with_validator(
        lang, t(lang, "prompt_base_dir"), base_default, validate_path, required=True
    )
    overrides["FT_BASE_DIR"] = base_dir

    host_default = "127.0.0.1" if mode == "demo" else (defaults.get("FT_HOST_LAN_IP") or "127.0.0.1")
    host_ip = _ask_with_validator(
        lang, t(lang, "prompt_host_ip"), host_default, validate_ipv4, required=True
    )
    overrides["FT_HOST_LAN_IP"] = host_ip

    mv_domain = _ask_with_validator(
        lang,
        t(lang, "prompt_mv_domain"),
        defaults.get("FT_MV_DOMAIN") or "mv.example.com",
        validate_hostname,
        required=True,
    )
    overrides["FT_MV_DOMAIN"] = mv_domain
    dav_domain = _ask_with_validator(
        lang,
        t(lang, "prompt_dav_domain"),
        defaults.get("FT_DAV_DOMAIN") or "dav.example.com",
        validate_hostname,
        required=True,
    )
    overrides["FT_DAV_DOMAIN"] = dav_domain

    port_values: Dict[str, str] = {}
    port_map: Dict[int, set] = {}
    for key in PORT_KEYS:
        val = defaults.get(key, "")
        port_values[key] = val
        if val.isdigit():
            port_map.setdefault(int(val), set()).add(key)

    public_port = ask_port_with_conflict(
        lang,
        t(lang, "prompt_public_port"),
        "FT_PUBLIC_PORT",
        port_values.get("FT_PUBLIC_PORT", "8443"),
        port_values,
        port_map,
        validate_port,
    )
    overrides["FT_PUBLIC_PORT"] = public_port
    web_port = ask_port_with_conflict(
        lang,
        t(lang, "prompt_web_port"),
        "FT_WEB_PORT",
        port_values.get("FT_WEB_PORT", "8080"),
        port_values,
        port_map,
        validate_port,
    )
    overrides["FT_WEB_PORT"] = web_port

    if _ask_yes_no(lang, t(lang, "prompt_custom_ports"), default_yes=False):
        for key in INTERNAL_PORT_KEYS:
            value = ask_port_with_conflict(
                lang,
                t(lang, "prompt_internal_port", key=key),
                key,
                port_values.get(key, ""),
                port_values,
                port_map,
                validate_port,
            )
            overrides[key] = value
    else:
        # Keep template defaults; they were already checked against chosen public/web ports.
        for key in INTERNAL_PORT_KEYS:
            overrides[key] = port_values.get(key, defaults.get(key, ""))

    if mode == "demo":
        tmdb_key = _ask_with_validator(
            lang,
            t(lang, "prompt_tmdb_optional"),
            "",
            _validate_optional_tmdb,
            secret=True,
            required=False,
        )
    else:
        tmdb_key = _ask_with_validator(
            lang,
            t(lang, "prompt_tmdb_required"),
            "",
            _validate_optional_tmdb,
            secret=True,
            required=True,
        )
    overrides["FT_TMDB_API_KEY"] = tmdb_key

    admin_user = _ask_with_validator(
        lang,
        t(lang, "prompt_admin_user"),
        defaults.get("FT_WEB_ADMIN_USER") or "admin",
        validate_username,
        required=True,
    )
    overrides["FT_WEB_ADMIN_USER"] = admin_user

    while True:
        raw_pw = _ask(f"{t(lang, 'prompt_admin_password')}: ", secret=True)
        if raw_pw == "":
            break
        ok, code = _make_password_validator()(raw_pw)
        if ok:
            overrides["FT_WEB_ADMIN_PASSWORD"] = raw_pw
            break
        print(t(lang, "invalid_input", msg=vmsg(lang, code)))

    while True:
        raw_secret = _ask(f"{t(lang, 'prompt_session_secret')}: ", secret=True)
        if raw_secret == "":
            break
        ok, code = _make_secret_validator()(raw_secret)
        if ok:
            overrides["FT_WEB_SESSION_SECRET"] = raw_secret
            break
        print(t(lang, "invalid_input", msg=vmsg(lang, code)))

    while True:
        readonly_user = _ask_with_validator(
            lang,
            t(lang, "prompt_readonly_user"),
            defaults.get("FT_WEBDAV_READONLY_USER") or "media_reader",
            validate_username,
            required=True,
        )
        if readonly_user == admin_user:
            print(t(lang, "invalid_input", msg=vmsg(lang, "readonly_conflict")))
            continue
        break
    overrides["FT_WEBDAV_READONLY_USER"] = readonly_user

    values, generated_keys = build_config(mode, template, overrides)
    errors, warnings, _meta = analyze_values(values, template)
    if errors:
        print(t(lang, "err_internal_check", count=len(errors)), file=sys.stderr)
        for item in errors:
            print(f"  - {item['message']}", file=sys.stderr)
        return 1

    # Step 4: policy file + finalize
    print(t(lang, "step4_title"))
    want_policy = False
    content_filter_enabled: Optional[bool] = None
    if args.no_policy:
        print(t(lang, "policy_skipped"))
    elif args.dry_run:
        want_policy = True
    else:
        want_policy = _ask_yes_no(lang, t(lang, "prompt_policy_yn"), default_yes=True)
        if want_policy:
            while True:
                raw_cf = _ask(f"{t(lang, 'prompt_content_filter')}: ")
                value_cf = raw_cf if raw_cf.strip() != "" else "true"
                ok, code = validate_bool(value_cf)
                if ok:
                    content_filter_enabled = normalize_bool(value_cf) == "true"
                    break
                print(t(lang, "invalid_input", msg=vmsg(lang, code)))

    return finalize_generation(
        mode=mode,
        lang=lang,
        template=template,
        values=values,
        generated_keys=generated_keys,
        env_path=env_path,
        policy_path=policy_path,
        policy_template_path=policy_template_path,
        want_policy=want_policy,
        content_filter_enabled=content_filter_enabled,
        dry_run=args.dry_run,
        force=args.force,
        json_output=False,
        analysis_warnings=warnings,
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ft_setup_wizard.py",
        description="CMCC Cloud Theater interactive first-run setup wizard (stdlib only).",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {VERSION}")
    parser.add_argument("--lang", choices=("zh", "en"), default="zh", help="prompt language (default: zh)")
    parser.add_argument("--mode", choices=MODES, help="deployment mode: demo / core / full")
    parser.add_argument(
        "--non-interactive",
        action="store_true",
        help="non-interactive generation (requires --mode)",
    )
    parser.add_argument("--out", help="target .env path (default: ./.env or <out-dir>/.env)")
    parser.add_argument("--out-dir", help="output directory for .env and ft_policy.json")
    parser.add_argument("--policy", help="target ft_policy.json path (default: <out-dir>/ft_policy.json)")
    parser.add_argument("--no-policy", action="store_true", help="do not generate ft_policy.json")
    parser.add_argument("--dry-run", action="store_true", help="masked preview only; never write files")
    parser.add_argument(
        "--force",
        action="store_true",
        help="overwrite existing .env after backing it up to .env.bak.<timestamp>",
    )
    parser.add_argument("--check", metavar="ENV_FILE", help="read-only health check of an existing .env")
    parser.add_argument("--json", action="store_true", help="structured JSON output (check/non-interactive)")
    parser.add_argument("--env-template", help="override .env.example path")
    parser.add_argument("--policy-template", help="override ft_policy.example.json path")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    lang = args.lang

    template_path = Path(args.env_template).expanduser() if args.env_template else DEFAULT_ENV_TEMPLATE
    policy_template_path = (
        Path(args.policy_template).expanduser() if args.policy_template else DEFAULT_POLICY_TEMPLATE
    )

    if args.check is not None:
        if args.non_interactive:
            print(t(lang, "err_check_conflict"), file=sys.stderr)
            return 2
        report = check_env_file(Path(args.check).expanduser(), template_path)
        fatal = any(item.get("code") in FATAL_CHECK_CODES for item in report["errors"])
        exit_code = 2 if fatal else (1 if report["errors"] else 0)
        report["exit_code"] = exit_code
        if args.json:
            print(json.dumps(report, ensure_ascii=False, indent=2))
        else:
            print(format_check_text(report))
        return exit_code

    if args.json and not args.non_interactive:
        print(t(lang, "err_json_mode"), file=sys.stderr)
        return 2
    if args.non_interactive and not args.mode:
        message = t(lang, "err_noninteractive_mode")
        return _emit_generation_error(args.json, "mode_required", message, 2, lang)

    try:
        template = parse_env_template(template_path)
    except WizardError as exc:
        message = t(lang, "err_template", path=template_path, msg=exc)
        return _emit_generation_error(args.json, "template_error", message, 2, lang)

    out_dir = Path(args.out_dir).expanduser() if args.out_dir else None
    if args.out:
        env_path = Path(args.out).expanduser()
    else:
        env_path = (out_dir if out_dir is not None else Path.cwd()) / ".env"
    policy_dir = out_dir if out_dir is not None else env_path.parent
    policy_path = Path(args.policy).expanduser() if args.policy else policy_dir / "ft_policy.json"

    if args.non_interactive:
        try:
            values, generated_keys = build_config(args.mode or "core", template)
        except WizardError as exc:
            return _emit_generation_error(args.json, "build_failed", str(exc), 1, lang)
        errors, warnings, _meta = analyze_values(values, template)
        if errors:
            message = t(lang, "err_internal_check", count=len(errors))
            if args.json:
                payload = {
                    "schema": SCHEMA_GENERATE,
                    "ok": False,
                    "error": {
                        "code": "self_check_failed",
                        "message": message,
                        "details": errors,
                    },
                }
                print(json.dumps(payload, ensure_ascii=False, indent=2))
            else:
                print(message, file=sys.stderr)
                for item in errors:
                    print(f"  - {item['message']}", file=sys.stderr)
            return 1
        return finalize_generation(
            mode=args.mode or "core",
            lang=lang,
            template=template,
            values=values,
            generated_keys=generated_keys,
            env_path=env_path,
            policy_path=policy_path,
            policy_template_path=policy_template_path,
            want_policy=not args.no_policy,
            content_filter_enabled=None,
            dry_run=args.dry_run,
            force=args.force,
            json_output=args.json,
            analysis_warnings=warnings,
        )

    try:
        return run_interactive(
            lang=lang,
            template=template,
            env_path=env_path,
            policy_path=policy_path,
            policy_template_path=policy_template_path,
            args=args,
        )
    except InputAbort:
        print(t(lang, "aborted"), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
