#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ft_env.py — Unified, stdlib-only environment & path configuration loader.

All server-side and client-side scripts import from this module instead of
hardcoding host paths, LAN/public IPs, domains, ports, or account names.
Designed to serve as the single configuration contract shared by CLI cron jobs
and the Phase-2 native Web Management Console.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Optional

_ENV_LOADED = False


def _repo_root() -> Path:
    # scripts/lib/ft_env.py -> repository root is two levels up
    return Path(__file__).resolve().parents[2]


def load_dotenv(env_path: Optional[str] = None, override: bool = False) -> Optional[Path]:
    """Load key=value pairs from .env without requiring third-party packages."""
    global _ENV_LOADED
    candidates = []
    if env_path:
        candidates.append(Path(env_path).expanduser())
    elif os.environ.get("FT_ENV_FILE"):
        candidates.append(Path(os.environ["FT_ENV_FILE"]).expanduser())
    else:
        candidates.append(_repo_root() / ".env")
        if os.environ.get("FT_BASE_DIR"):
            candidates.append(Path(os.environ["FT_BASE_DIR"]).expanduser() / ".env")

    loaded_path = None
    for path in candidates:
        if not path.is_file():
            continue
        try:
            for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
                line = raw.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                if line.startswith("export "):
                    line = line[7:].strip()
                key, val = line.split("=", 1)
                key = key.strip()
                val = val.strip()
                if not key:
                    continue
                if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
                    quote = val[0]
                    inner = val[1:-1]
                    if quote == '"':
                        inner = inner.replace('\\"', '"').replace("\\$", "$").replace("\\\\", "\\")
                    val = inner
                if override or key not in os.environ:
                    os.environ[key] = val
            loaded_path = path
            break
        except OSError:
            continue
    _ENV_LOADED = True
    return loaded_path


def _ensure_loaded() -> None:
    if not _ENV_LOADED:
        load_dotenv()


def env_str(key: str, default: str = "") -> str:
    _ensure_loaded()
    val = os.environ.get(key)
    if val is None or val == "":
        return default
    return val


def env_int(key: str, default: int) -> int:
    raw = env_str(key, "")
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


# --- Directory Paths ---

def base_dir() -> str:
    return env_str("FT_BASE_DIR", str(_repo_root()))


def state_dir() -> str:
    return env_str("FT_STATE_DIR", os.path.join(base_dir(), "_fill"))


def data_dir() -> str:
    return env_str("FT_DATA_DIR", os.path.join(base_dir(), "data"))


def strm_raw_dir() -> str:
    return env_str("FT_STRM_RAW_DIR", os.path.join(base_dir(), "strm_raw"))


def strm_pub_dir() -> str:
    return env_str("FT_STRM_PUB_DIR", os.path.join(base_dir(), "strm"))


def transit_dir() -> str:
    return env_str("FT_TRANSIT_DIR", os.path.join(base_dir(), "runtime", "_ft_transit"))


def relay_tmp_dir() -> str:
    return env_str("FT_RELAY_TMP_DIR", os.path.join(base_dir(), "_relay_tmp"))


def openlist_dir() -> str:
    return env_str("FT_OPENLIST_DIR", os.path.join(base_dir(), "runtime", "openlist"))


def pansou_dir() -> str:
    return env_str("FT_PANSOU_DIR", os.path.join(base_dir(), "runtime", "pansou"))


def lucky_dir() -> str:
    return env_str("FT_LUCKY_DIR", os.path.join(base_dir(), "runtime", "lucky"))


def data_volume() -> str:
    return env_str("FT_DATA_VOLUME", base_dir())


def client_home() -> Path:
    return Path(env_str("FT_CLIENT_HOME", str(Path.home() / ".cmcc-theater"))).expanduser()


# --- Network & Public Gateway ---

def host_lan_ip() -> str:
    return env_str("FT_HOST_LAN_IP", "127.0.0.1")


def casx_origin() -> str:
    return env_str("FT_CASX_ORIGIN", f"http://127.0.0.1:{env_int('FT_CASX_PORT', 5115)}").rstrip("/")


def casx_api_url() -> str:
    return env_str("FT_CASX_URL", f"{casx_origin()}/api").rstrip("/")


def openlist_url() -> str:
    return env_str("FT_OPENLIST_URL", f"http://127.0.0.1:{env_int('FT_OPENLIST_PORT', 5245)}").rstrip("/")


def webdav_url() -> str:
    return env_str("FT_WEBDAV_URL", f"http://127.0.0.1:{env_int('FT_WEBDAV_PORT', 5246)}").rstrip("/")


def pansou_url() -> str:
    return env_str("FT_PANSOU_URL", f"http://127.0.0.1:{env_int('FT_PANSOU_PORT', 17080)}").rstrip("/")


def pansou_edge_url() -> str:
    return env_str("FT_PANSOU_EDGE_URL", "").rstrip("/")


def proxy_admin_url() -> str:
    return env_str("FT_PROXY_ADMIN_URL", f"http://127.0.0.1:{env_int('FT_PROXY_ADMIN_PORT', 16601)}").rstrip("/")


def mv_domain() -> str:
    return env_str("FT_MV_DOMAIN", "mv.example.com")


def dav_domain() -> str:
    return env_str("FT_DAV_DOMAIN", "dav.example.com")


def public_port() -> int:
    return env_int("FT_PUBLIC_PORT", 8443)


def public_scheme() -> str:
    return env_str("FT_PUBLIC_SCHEME", "https")


def format_public_origin(domain: str, port: Optional[int] = None, scheme: Optional[str] = None) -> str:
    sc = scheme or public_scheme()
    pt = public_port() if port is None else int(port)
    if (sc == "https" and pt == 443) or (sc == "http" and pt == 80):
        return f"{sc}://{domain}"
    return f"{sc}://{domain}:{pt}"


def public_mv_base() -> str:
    return format_public_origin(mv_domain())


def public_dav_base() -> str:
    return format_public_origin(dav_domain())


def public_mv_host_header() -> str:
    pt = public_port()
    sc = public_scheme()
    if (sc == "https" and pt == 443) or (sc == "http" and pt == 80):
        return mv_domain()
    return f"{mv_domain()}:{pt}"


def webdav_readonly_user() -> str:
    return env_str("FT_WEBDAV_READONLY_USER", "media_reader")


def cloud_root() -> str:
    return env_str("FT_CLOUD_ROOT", "/家庭影院")


def cloud_mount_139() -> str:
    return env_str("FT_CLOUD_MOUNT_139", "/139")


def account_name_139() -> str:
    return env_str("FT_139_ACCOUNT_NAME", "CMCC-139-Main")


def ipv6_suffix() -> str:
    return env_str("FT_IPV6_SUFFIX", "")


def llm_url() -> str:
    return env_str("FT_LLM_URL", "https://api.openai.com/v1/chat/completions")


def llm_model() -> str:
    return env_str("FT_LLM_MODEL", "gpt-4o-mini")


# Convenient module-level snapshots (call functions above if env changes at runtime)
BASE_DIR = base_dir()
STATE_DIR = state_dir()
STRM_RAW_DIR = strm_raw_dir()
STRM_PUB_DIR = strm_pub_dir()
TRANSIT_DIR = transit_dir()
OPENLIST_DIR = openlist_dir()
PANSOU_DIR = pansou_dir()
LUCKY_DIR = lucky_dir()
MV_DOMAIN = mv_domain()
DAV_DOMAIN = dav_domain()
PUBLIC_PORT = public_port()
PUBLIC_MV_BASE = public_mv_base()
PUBLIC_DAV_BASE = public_dav_base()
