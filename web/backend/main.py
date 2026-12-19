"""FastAPI server for CMCC Cloud Theater native Web Management Console.

Single-container, single-port server hosting both /api/* endpoints and the
compiled React+Vite frontend bundle from web/dist/.
"""
from __future__ import annotations

import errno
import os
import sys
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from lib import ft_env  # noqa: E402
from web.backend import (  # noqa: E402
    action_runner,
    auth,
    config_service,
    demo_provider,
    state_reader,
)
from web.backend.exit_codes import EXIT_CODE_CATALOG  # noqa: E402

ft_env.load_dotenv()

DIST_DIR = REPO_ROOT / "web" / "dist"

app = FastAPI(
    title="CMCC Cloud Theater Console API",
    version="2.0.0",
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)


class LoginRequest(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=256)


class VodActionRequest(BaseModel):
    action: str = Field(default="enqueue", pattern="^(search|delete|enqueue)$")
    title: str = Field(min_length=1, max_length=120)
    media_type: str = Field(default="tv", pattern="^(movie|tv|anime)$")
    priority: str = Field(default="normal", pattern="^(normal|high)$")
    confirm: bool = False


class RelayActionRequest(BaseModel):
    dry_run: bool = True


class PilotToggleRequest(BaseModel):
    enabled: bool


class ConfigUpdateRequest(BaseModel):
    updates: dict[str, str]


class DemoCircuitBreakerRequest(BaseModel):
    enabled: bool | None = None


@app.get("/api/health")
def api_health() -> dict[str, Any]:
    """Only unauthenticated endpoint: minimal liveness status, zero sensitive fields."""
    return {
        "status": "ok",
        "mode": "demo" if auth.is_demo_mode() else "live",
        "version": "2.0.0",
    }


@app.get("/api/auth/session")
def api_auth_session(request: Request) -> dict[str, Any]:
    token = request.cookies.get(auth.COOKIE_NAME)
    session = auth.verify_session_token(token)
    demo = auth.is_demo_mode()
    return {
        "authenticated": bool(session),
        "username": session.get("u") if session else None,
        "mode": "demo" if demo else "live",
        "password_configured": auth.password_is_configured(),
        "writes_enabled": auth.writes_enabled(),
        "demo_hint": (
            {
                "username": auth.configured_admin_user(),
                "password": auth.DEMO_DEFAULT_PASSWORD,
            }
            if demo and not auth.password_is_configured()
            else None
        ),
        "exit_code_catalog": EXIT_CODE_CATALOG,
    }


@app.post("/api/auth/login")
def api_auth_login(payload: LoginRequest, request: Request, response: Response) -> dict[str, Any]:
    client_ip = auth.extract_client_ip(request)
    retry_after = auth.check_login_rate_limit(client_ip)
    if retry_after > 0:
        raise HTTPException(
            status_code=429,
            detail=f"登录失败次数过多，请 {retry_after} 秒后再试",
            headers={"Retry-After": str(retry_after)},
        )
    ok, reason = auth.verify_credentials(payload.username, payload.password)
    if not ok:
        locked = auth.record_login_failure(client_ip)
        if locked > 0:
            raise HTTPException(
                status_code=429,
                detail=f"登录失败次数过多，已临时锁定 {locked} 秒，请稍后再试",
                headers={"Retry-After": str(locked)},
            )
        raise HTTPException(status_code=401, detail=reason)
    auth.clear_login_failures(client_ip)
    auth.set_session_cookie(response, payload.username.strip(), request)
    return {
        "authenticated": True,
        "username": payload.username.strip(),
        "mode": "demo" if auth.is_demo_mode() else "live",
        "writes_enabled": auth.writes_enabled(),
    }


@app.post("/api/auth/logout")
def api_auth_logout(response: Response) -> dict[str, Any]:
    auth.clear_session_cookie(response)
    return {"authenticated": False}


@app.get("/api/overview")
def api_overview(session: dict[str, Any] = Depends(auth.require_auth)) -> dict[str, Any]:
    if auth.is_demo_mode():
        return demo_provider.get_demo_overview()
    return state_reader.read_live_overview()


@app.get("/api/media")
def api_media(session: dict[str, Any] = Depends(auth.require_auth)) -> dict[str, Any]:
    if auth.is_demo_mode():
        return demo_provider.get_demo_media_pipeline()
    return state_reader.read_live_media_pipeline()


@app.get("/api/health-jobs")
def api_health_jobs(session: dict[str, Any] = Depends(auth.require_auth)) -> dict[str, Any]:
    if auth.is_demo_mode():
        return demo_provider.get_demo_health_and_jobs()
    return state_reader.read_live_health_and_jobs()


@app.get("/api/config")
def api_get_config(session: dict[str, Any] = Depends(auth.require_auth)) -> dict[str, Any]:
    return config_service.get_grouped_config(demo_mode=auth.is_demo_mode())


@app.put("/api/config")
def api_put_config(payload: ConfigUpdateRequest, session: dict[str, Any] = Depends(auth.require_auth)) -> dict[str, Any]:
    auth.require_write_permission(session)
    try:
        return config_service.update_config(payload.updates, demo_mode=auth.is_demo_mode())
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except OSError as exc:
        if exc.errno in (errno.EACCES, errno.EPERM, errno.EROFS):
            raise HTTPException(
                status_code=403,
                detail="当前处于安全只读模式，无法写入配置文件。请按说明挂载可读写权限的 .env 文件后重试。",
            ) from exc
        raise HTTPException(
            status_code=500,
            detail=f"写入配置文件失败（系统错误 {exc.errno or 'IO'}），请检查磁盘空间与挂载状态。",
        ) from exc


@app.post("/api/actions/healthcheck")
def api_action_healthcheck(session: dict[str, Any] = Depends(auth.require_auth)) -> dict[str, Any]:
    return action_runner.run_healthcheck(demo_mode=auth.is_demo_mode())


@app.post("/api/actions/vod")
def api_action_vod(payload: VodActionRequest, session: dict[str, Any] = Depends(auth.require_auth)) -> dict[str, Any]:
    if payload.action != "search":
        auth.require_write_permission(session)
    return action_runner.run_vod_request(
        action=payload.action,
        title=payload.title,
        media_type=payload.media_type,
        priority=payload.priority,
        confirm=payload.confirm,
        demo_mode=auth.is_demo_mode(),
    )


@app.post("/api/actions/strm-publish")
def api_action_strm_publish(session: dict[str, Any] = Depends(auth.require_auth)) -> dict[str, Any]:
    auth.require_write_permission(session)
    return action_runner.run_strm_publish(demo_mode=auth.is_demo_mode())


@app.post("/api/actions/relay")
def api_action_relay(payload: RelayActionRequest, session: dict[str, Any] = Depends(auth.require_auth)) -> dict[str, Any]:
    if not payload.dry_run:
        auth.require_write_permission(session)
    return action_runner.run_relay_pipeline(dry_run=payload.dry_run, demo_mode=auth.is_demo_mode())


@app.post("/api/actions/pilot")
def api_action_pilot(payload: PilotToggleRequest, session: dict[str, Any] = Depends(auth.require_auth)) -> dict[str, Any]:
    auth.require_write_permission(session)
    return action_runner.run_pilot_toggle(enable=payload.enabled, demo_mode=auth.is_demo_mode())


@app.post("/api/actions/render-nginx")
def api_action_render_nginx(session: dict[str, Any] = Depends(auth.require_auth)) -> dict[str, Any]:
    auth.require_write_permission(session)
    return action_runner.run_render_nginx(demo_mode=auth.is_demo_mode())


@app.post("/api/demo/circuit-breaker")
def api_demo_circuit_breaker(
    payload: DemoCircuitBreakerRequest,
    session: dict[str, Any] = Depends(auth.require_auth),
) -> dict[str, Any]:
    if not auth.is_demo_mode():
        raise HTTPException(status_code=404, detail="仅在演示模式下支持模拟防误删暂停")
    state = demo_provider.toggle_demo_circuit_breaker(payload.enabled)
    return {"strm_publish_paused": state}


# --- Static SPA hosting (single-port architecture) ---
if (DIST_DIR / "assets").is_dir():
    app.mount("/assets", StaticFiles(directory=str(DIST_DIR / "assets")), name="assets")


@app.get("/{full_path:path}")
def serve_spa(full_path: str) -> Response:
    if full_path.startswith("api/") or full_path == "api":
        return JSONResponse({"detail": "API endpoint not found"}, status_code=404)
    index_file = DIST_DIR / "index.html"
    if not index_file.is_file():
        return JSONResponse(
            {
                "detail": "Frontend bundle not built yet. Run: cd web/frontend && npm install && npm run build"
            },
            status_code=503,
        )
    if full_path:
        candidate = (DIST_DIR / full_path).resolve()
        if DIST_DIR.resolve() in candidate.parents and candidate.is_file():
            return FileResponse(str(candidate))
    return FileResponse(str(index_file))


if __name__ == "__main__":
    import uvicorn

    port = int(os.environ.get("FT_WEB_PORT", "8080"))
    host = os.environ.get("FT_WEB_BIND_HOST", "0.0.0.0")
    uvicorn.run("web.backend.main:app", host=host, port=port, reload=False)
