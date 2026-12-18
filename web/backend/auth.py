"""Signed HttpOnly Session Cookie authentication & fail-closed write gate."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import time
from typing import Any

from fastapi import Cookie, HTTPException, Request, Response

COOKIE_NAME = "ft_web_session"
SESSION_TTL_SECONDS = 12 * 3600
DEMO_DEFAULT_PASSWORD = "demo-preview-2026"

_EPHEMERAL_SECRET = secrets.token_hex(32)


def is_demo_mode() -> bool:
    return os.environ.get("FT_WEB_DEMO_MODE", "false").strip().lower() in ("1", "true", "yes", "on")


def configured_admin_user() -> str:
    return os.environ.get("FT_WEB_ADMIN_USER", "admin").strip() or "admin"


def configured_admin_password() -> str:
    return os.environ.get("FT_WEB_ADMIN_PASSWORD", "").strip()


def password_is_configured() -> bool:
    return bool(configured_admin_password())


def writes_enabled() -> bool:
    """Fail-closed write gate: LIVE mode requires FT_WEB_ADMIN_PASSWORD."""
    if is_demo_mode():
        return True
    return password_is_configured()


def _session_secret() -> bytes:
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
    expected = _sign(b64)
    if not hmac.compare_digest(sig, expected):
        return None
    try:
        padded = b64 + "=" * (-len(b64) % 4)
        data = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
        if not isinstance(data, dict):
            return None
        if int(data.get("exp", 0)) <= int(time.time()):
            return None
        return data
    except Exception:
        return None


def verify_credentials(username: str, password: str) -> tuple[bool, str]:
    expected_user = configured_admin_user()
    if not hmac.compare_digest(username.strip(), expected_user):
        return False, "管理员账号或登录密码不对，请核对后再试"

    configured_pw = configured_admin_password()
    if configured_pw:
        if hmac.compare_digest(password, configured_pw):
            return True, "ok"
        return False, "管理员账号或登录密码不对，请核对后再试"

    if is_demo_mode():
        if hmac.compare_digest(password, DEMO_DEFAULT_PASSWORD):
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
