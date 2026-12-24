"""Signed HttpOnly Session Cookie authentication & fail-closed write gate."""
from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import json
import os
import secrets
import threading
import time
from collections import deque
from typing import Any

from fastapi import Cookie, HTTPException, Request, Response

COOKIE_NAME = "ft_web_session"
SESSION_TTL_SECONDS = 12 * 3600
DEMO_DEFAULT_PASSWORD = "demo-preview-2026"
MIN_SESSION_SECRET_BYTES = 16

_EPHEMERAL_SECRET = secrets.token_hex(32)
_RATE_LOCK = threading.Lock()
_FAILED_ATTEMPTS: dict[str, deque[float]] = {}
_LOCKED_UNTIL: dict[str, float] = {}


def _const_eq(left: str, right: str) -> bool:
    """Constant-time UTF-8 comparison (handles non-ASCII/Chinese credentials safely)."""
    return hmac.compare_digest(left.encode("utf-8"), right.encode("utf-8"))


def _login_max_attempts() -> int:
    try:
        return max(1, int(os.environ.get("FT_WEB_LOGIN_MAX_ATTEMPTS", "5")))
    except ValueError:
        return 5


def _login_window_seconds() -> int:
    try:
        return max(10, int(os.environ.get("FT_WEB_LOGIN_WINDOW_SEC", "60")))
    except ValueError:
        return 60


def _login_lockout_seconds() -> int:
    try:
        return max(10, int(os.environ.get("FT_WEB_LOGIN_LOCKOUT_SEC", "60")))
    except ValueError:
        return 60


def _rate_limit_max_keys() -> int:
    try:
        return max(1, int(os.environ.get("FT_WEB_RATE_LIMIT_MAX_KEYS", "4096")))
    except ValueError:
        return 4096


def _prune_rate_limiter_locked(ts: float) -> None:
    """Prune expired rate-limit records and enforce a strict upper bound to prevent memory growth."""
    window = _login_window_seconds()
    cutoff = ts - window
    max_keys = _rate_limit_max_keys()

    expired_locks = [k for k, until in _LOCKED_UNTIL.items() if until <= ts]
    for k in expired_locks:
        _LOCKED_UNTIL.pop(k, None)

    empty_keys = []
    for k, bucket in _FAILED_ATTEMPTS.items():
        while bucket and bucket[0] < cutoff:
            bucket.popleft()
        if not bucket:
            empty_keys.append(k)
    for k in empty_keys:
        _FAILED_ATTEMPTS.pop(k, None)

    if len(_LOCKED_UNTIL) > max_keys:
        overflow = len(_LOCKED_UNTIL) - max_keys
        for k, _ in sorted(_LOCKED_UNTIL.items(), key=lambda kv: kv[1])[:overflow]:
            _LOCKED_UNTIL.pop(k, None)

    if len(_FAILED_ATTEMPTS) > max_keys:
        overflow = len(_FAILED_ATTEMPTS) - max_keys
        for k, _ in sorted(
            _FAILED_ATTEMPTS.items(),
            key=lambda kv: kv[1][-1] if kv[1] else 0.0,
        )[:overflow]:
            _FAILED_ATTEMPTS.pop(k, None)


def reset_login_rate_limiter() -> None:
    """Clear in-memory login failure windows (for deterministic tests)."""
    with _RATE_LOCK:
        _FAILED_ATTEMPTS.clear()
        _LOCKED_UNTIL.clear()


def _trusted_proxy_networks() -> list[ipaddress.IPv4Network | ipaddress.IPv6Network]:
    """Parse FT_TRUSTED_PROXY_IP as comma-separated IPs/CIDRs; ignore invalid entries."""
    raw = os.environ.get("FT_TRUSTED_PROXY_IP", "").strip()
    if not raw:
        return []
    networks: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = []
    for item in raw.split(","):
        token = item.strip()
        if not token:
            continue
        try:
            networks.append(ipaddress.ip_network(token, strict=False))
        except ValueError:
            continue
    return networks


def _parse_ip(raw: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    token = raw.strip()
    if not token:
        return None
    try:
        return ipaddress.ip_address(token)
    except ValueError:
        return None


def _ip_matches_networks(
    addr: ipaddress.IPv4Address | ipaddress.IPv6Address,
    networks: list[ipaddress.IPv4Network | ipaddress.IPv6Network],
) -> bool:
    return any(addr.version == net.version and addr in net for net in networks)


def extract_client_ip(request: Request) -> str:
    """Resolve the rate-limit key from the right-most untrusted XFF hop.

    Only peers matching a configured trusted proxy IP/CIDR may supply
    X-Forwarded-For. Proxy chains are traversed right-to-left, skipping trusted
    proxy hops, so attacker-controlled left-most hops cannot rotate the bucket.
    Malformed/empty/all-trusted XFF safely falls back to the direct peer IP.
    """
    peer = (request.client.host if request.client else "") or "unknown"
    trusted_networks = _trusted_proxy_networks()
    peer_ip = _parse_ip(peer)
    if not trusted_networks or peer_ip is None or not _ip_matches_networks(peer_ip, trusted_networks):
        return peer

    xff = request.headers.get("x-forwarded-for", "").strip()
    if not xff:
        return peer
    for raw_hop in reversed(xff.split(",")):
        hop = raw_hop.strip()
        if not hop:
            return peer
        hop_ip = _parse_ip(hop)
        if hop_ip is None:
            return peer
        if _ip_matches_networks(hop_ip, trusted_networks):
            continue
        return str(hop_ip)
    return peer


def check_login_rate_limit(client_key: str, now: float | None = None) -> int:
    """Return remaining retry-after seconds (>0) if blocked, or 0 if allowed."""
    ts = float(now if now is not None else time.monotonic())
    with _RATE_LOCK:
        _prune_rate_limiter_locked(ts)
        until = _LOCKED_UNTIL.get(client_key, 0.0)
        if until > ts:
            return max(1, int(until - ts + 0.999))
        return 0


def record_login_failure(client_key: str, now: float | None = None) -> int:
    """Record a failed login attempt; return lockout seconds if threshold reached."""
    ts = float(now if now is not None else time.monotonic())
    window = _login_window_seconds()
    max_attempts = _login_max_attempts()
    lockout = _login_lockout_seconds()
    with _RATE_LOCK:
        _prune_rate_limiter_locked(ts)
        bucket = _FAILED_ATTEMPTS.setdefault(client_key, deque())
        cutoff = ts - window
        while bucket and bucket[0] < cutoff:
            bucket.popleft()
        bucket.append(ts)
        if len(bucket) >= max_attempts:
            _LOCKED_UNTIL[client_key] = ts + lockout
            _FAILED_ATTEMPTS.pop(client_key, None)
            _prune_rate_limiter_locked(ts)
            return lockout
        _prune_rate_limiter_locked(ts)
        return 0


def clear_login_failures(client_key: str) -> None:
    with _RATE_LOCK:
        _FAILED_ATTEMPTS.pop(client_key, None)
        _LOCKED_UNTIL.pop(client_key, None)


def is_demo_mode() -> bool:
    return os.environ.get("FT_WEB_DEMO_MODE", "false").strip().lower() in ("1", "true", "yes", "on")


def configured_admin_user() -> str:
    return os.environ.get("FT_WEB_ADMIN_USER", "admin").strip() or "admin"


def configured_admin_password() -> str:
    return os.environ.get("FT_WEB_ADMIN_PASSWORD", "").strip()


def password_is_configured() -> bool:
    return bool(configured_admin_password())


def session_secret_error() -> str | None:
    """In LIVE mode, an explicitly configured FT_WEB_SESSION_SECRET must be >= 16 bytes."""
    if is_demo_mode():
        return None
    raw = os.environ.get("FT_WEB_SESSION_SECRET", "").strip()
    if raw and len(raw.encode("utf-8")) < MIN_SESSION_SECRET_BYTES:
        return (
            f"FT_WEB_SESSION_SECRET 长度不足 {MIN_SESSION_SECRET_BYTES} 字节，"
            "请在 .env 中改用至少 16 字节（建议 openssl rand -hex 32）后重启容器。"
        )
    return None


def writes_enabled() -> bool:
    """Fail-closed write gate: LIVE mode requires FT_WEB_ADMIN_PASSWORD and valid session secret."""
    if is_demo_mode():
        return True
    if session_secret_error():
        return False
    return password_is_configured()


def _session_secret() -> bytes:
    err = session_secret_error()
    if err:
        raise ValueError(err)
    raw = os.environ.get("FT_WEB_SESSION_SECRET", "").strip()
    if raw:
        return raw.encode("utf-8")
    return _EPHEMERAL_SECRET.encode("utf-8")


def _sign(payload_b64: str) -> str:
    return hmac.new(_session_secret(), payload_b64.encode("ascii"), hashlib.sha256).hexdigest()


def create_session_token(username: str) -> str:
    now = int(time.time())
    payload = {"u": username, "iat": now, "exp": now + SESSION_TTL_SECONDS, "m": "demo" if is_demo_mode() else "live"}
    raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    b64 = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
    return f"{b64}.{_sign(b64)}"


def verify_session_token(token: str | None) -> dict[str, Any] | None:
    if not token or "." not in token:
        return None
    b64, sig = token.split(".", 1)
    try:
        expected = _sign(b64)
    except ValueError:
        return None
    if not _const_eq(sig, expected):
        return None
    try:
        padded = b64 + "=" * (-len(b64) % 4)
        data = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
        if not isinstance(data, dict):
            return None
        if int(data.get("exp", 0)) <= int(time.time()):
            return None
        expected_mode = "demo" if is_demo_mode() else "live"
        if data.get("m") != expected_mode:
            return None
        return data
    except Exception:
        return None


def verify_credentials(username: str, password: str) -> tuple[bool, str]:
    secret_err = session_secret_error()
    if secret_err:
        return False, secret_err

    expected_user = configured_admin_user()
    if not _const_eq(username.strip(), expected_user):
        return False, "管理员账号或登录密码不对，请核对后再试"

    configured_pw = configured_admin_password()
    if configured_pw:
        if _const_eq(password, configured_pw):
            return True, "ok"
        return False, "管理员账号或登录密码不对，请核对后再试"

    if is_demo_mode():
        if _const_eq(password, DEMO_DEFAULT_PASSWORD):
            return True, "demo_ok"
        return False, "演示模式密码不对，请输入页面上方显示的默认体验密码"

    return (
        False,
        "当前还未设置管理后台登录密码（FT_WEB_ADMIN_PASSWORD），为了安全已禁止登录和修改。请先在 .env 里填好登录密码后重启容器。",
    )


def set_session_cookie(response: Response, username: str, request: Request) -> None:
    token = create_session_token(username)
    is_https = request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https"
    response.set_cookie(
        key=COOKIE_NAME,
        value=token,
        max_age=SESSION_TTL_SECONDS,
        httponly=True,
        samesite="lax",
        secure=is_https,
        path="/",
    )


def clear_session_cookie(response: Response) -> None:
    response.delete_cookie(key=COOKIE_NAME, path="/", httponly=True, samesite="lax")


def require_auth(ft_web_session: str | None = Cookie(default=None, alias=COOKIE_NAME)) -> dict[str, Any]:
    session = verify_session_token(ft_web_session)
    if not session:
        raise HTTPException(status_code=401, detail="登录状态已失效，请重新输入账号和密码")
    return session


def require_write_permission(session: dict[str, Any]) -> None:
    if not writes_enabled():
        raise HTTPException(
            status_code=403,
            detail=(
                "当前处于安全只读模式，只能查看不能修改。"
                "如需在网页里操作，请按说明把挂载权限改成可读写，并在 .env 中设置管理后台登录密码（FT_WEB_ADMIN_PASSWORD）后重启。"
            ),
        )
