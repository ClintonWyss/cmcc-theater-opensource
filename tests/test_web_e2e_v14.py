#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""W11-7: Offline end-to-end smoke suite for the native Web Console (v1.4).

Exercises the real FastAPI application in-process through ``TestClient``:
- DEMO mode: SPA/static hosting, demo banner metadata, overview/topology,
  poster wall + status filters, 53-item health matrix, job history ledger,
  masked configuration + Nginx template rendering.
- LIVE sandbox mode: isolated TemporaryDirectory data root + fake snapshots +
  fake SQLite jobs.db, auth/session/logout, rate limit + trusted-proxy XFF
  boundary, fail-closed malformed JSON / boundary / traversal handling,
  read-only search and configuration validation round-trips, and strict
  sentinel-secret non-leakage assertions.

Every test is fully offline: Python sockets are blocked suite-wide and any
HTTP probe is satisfied by explicit in-process fakes.
"""
from __future__ import annotations

import contextlib
import json
import os
import pathlib
import re
import socket
import sqlite3
import sys
import tempfile
import time
import unittest
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"


def _prune_foreign_runtime_site_packages() -> None:
    """Ignore PYTHONPATH site-packages built for a different Python version.

    Some hosts inject another runtime's site-packages via PYTHONPATH; compiled
    extensions such as pydantic_core then fail to load for the active Python.
    Dropping only mismatched ``pythonX.Y/site-packages`` entries keeps the
    active venv/CI environment untouched while making this suite reproducible.
    """
    current = f"python{sys.version_info.major}.{sys.version_info.minor}"
    kept = []
    for entry in sys.path:
        p = pathlib.Path(entry)
        if "site-packages" in p.parts:
            py_dirs = [part for part in p.parts if part.startswith("python") and "." in part]
            if py_dirs and py_dirs[-1] != current:
                continue
        kept.append(entry)
    sys.path[:] = kept


_prune_foreign_runtime_site_packages()
for _p in (str(REPO_ROOT), str(SCRIPTS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from fastapi.testclient import TestClient  # noqa: E402

from web.backend import (  # noqa: E402
    action_runner,
    auth,
    config_service,
    demo_provider,
    exit_codes,
    state_reader,
)
from web.backend import main as main_module  # noqa: E402
from web.backend.main import app as web_app  # noqa: E402

# All sentinel values below are synthetic test-only fixtures (zero real secrets).
FAKE_ADMIN_PASSWORD = "W11test-admin-password-9f3a2c"
FAKE_SESSION_SECRET = "W11test-session-signing-secret-7c1e9e2b"
FAKE_TMDB_KEY = "W11test-tmdb-key-4a8b9c0d1e2f"
FAKE_LLM_KEY = "W11test-llm-key-5d02e3f4a6b7"
FAKE_NEW_TMDB_KEY = "W11test-new-tmdb-key-1a2b3c4d5e6f"
FAKE_BEARER = "W11testBearerFakeTokenA1b2C3d4E5f6G7h8"
FAKE_CDN_URL = (
    "https://cdn.cmecloud.cn/w11/media.mkv?Expires=1799999999&Signature=w11sentineldeadbeef"
)
FAKE_SK_KEY = "s" + "k-" + "W11FakeProviderKey9d8c7b6a5f4e"

EXIT_CODES = {0, 1, 2, 75, 78, 124}
DOMAIN_COUNTS = {"core": 20, "library": 9, "ops": 6, "platform": 18}


def _write_json(path: pathlib.Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _json_ok(resp, expected_status: int | None = None) -> dict:
    if expected_status is not None:
        if resp.status_code != expected_status:
            raise AssertionError(
                f"expected HTTP {expected_status}, got {resp.status_code}: {resp.text[:300]}"
            )
    ctype = resp.headers.get("content-type", "")
    if "application/json" not in ctype:
        raise AssertionError(f"expected JSON content-type, got {ctype!r}")
    return resp.json()


class FakeHttpResponse:
    """In-process fake for urllib responses used by action_runner probes/search."""

    def __init__(self, payload: object, status: int = 200):
        self._body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.status = status

    def read(self, _n: int = -1) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False


class OfflineWebE2EBase(unittest.TestCase):
    """Suite-wide guard: in-process ASGI only; real Python sockets are blocked."""

    def setUp(self) -> None:
        super().setUp()
        auth.reset_login_rate_limiter()
        demo_provider.reset_demo_state()
        config_service.reset_demo_overrides()
        self.addCleanup(auth.reset_login_rate_limiter)
        self.addCleanup(demo_provider.reset_demo_state)
        self.addCleanup(config_service.reset_demo_overrides)

        def _blocked(*_args, **_kwargs):
            raise AssertionError("external network access is forbidden in E2E tests")

        for target, kwargs in (
            ("socket.create_connection", {"side_effect": _blocked}),
            ("socket.socket.connect", {"side_effect": _blocked}),
        ):
            patcher = mock.patch(target, **kwargs)
            patcher.start()
            self.addCleanup(patcher.stop)

    def client(self, **kwargs) -> TestClient:
        kwargs.setdefault("raise_server_exceptions", False)
        return TestClient(web_app, **kwargs)

    @contextlib.contextmanager
    def demo_env(self, **overrides: str):
        env = {
            "FT_WEB_DEMO_MODE": "true",
            "FT_WEB_ADMIN_USER": "admin",
            "FT_WEB_ADMIN_PASSWORD": "",
            "FT_WEB_SESSION_SECRET": FAKE_SESSION_SECRET,
            "FT_TRUSTED_PROXY_IP": "",
            "FT_WEB_LOGIN_MAX_ATTEMPTS": "5",
            "FT_WEB_LOGIN_WINDOW_SEC": "60",
            "FT_WEB_LOGIN_LOCKOUT_SEC": "60",
        }
        env.update(overrides)
        with mock.patch.dict(os.environ, env, clear=False):
            yield

    @contextlib.contextmanager
    def live_env(
        self,
        td: str,
        *,
        password: str = FAKE_ADMIN_PASSWORD,
        session_secret: str = FAKE_SESSION_SECRET,
        env_content: str | None = None,
        extra: dict[str, str] | None = None,
    ):
        root = pathlib.Path(td)
        fill = root / "_fill"
        data = root / "data"
        nginx = root / "nginx"
        for d in (fill, data, nginx):
            d.mkdir(parents=True, exist_ok=True)
        env_path = root / ".env"
        if env_content is None:
            env_content = (
                "FT_MV_DOMAIN=mv-w11.example.com\n"
                "FT_DAV_DOMAIN=dav-w11.example.com\n"
                "FT_PUBLIC_PORT=8443\n"
                "FT_PUBLIC_SCHEME=https\n"
                "FT_WEBDAV_READONLY_USER=media_reader\n"
                "FT_TRUSTED_PROXY_IP=192.0.2.10\n"
                f"FT_TMDB_API_KEY={FAKE_TMDB_KEY}\n"
                f"FT_LLM_API_KEY={FAKE_LLM_KEY}\n"
            )
        env_path.write_text(env_content, encoding="utf-8")
        os.chmod(env_path, 0o600)
        env = {
            "FT_WEB_DEMO_MODE": "false",
            "FT_WEB_ADMIN_USER": "admin",
            "FT_WEB_ADMIN_PASSWORD": password,
            "FT_WEB_SESSION_SECRET": session_secret,
            "FT_TRUSTED_PROXY_IP": "",
            "FT_WEB_LOGIN_MAX_ATTEMPTS": "5",
            "FT_WEB_LOGIN_WINDOW_SEC": "60",
            "FT_WEB_LOGIN_LOCKOUT_SEC": "60",
            "FT_BASE_DIR": str(root),
            "FT_STATE_DIR": str(fill),
            "FT_DATA_DIR": str(data),
            "FT_ENV_FILE": str(env_path),
            "FT_NGINX_OUT_DIR": str(nginx),
            "FT_STRM_RAW_DIR": str(root / "strm_raw"),
            "FT_STRM_PUB_DIR": str(root / "strm"),
            "FT_MV_DOMAIN": "mv-w11.example.com",
            "FT_DAV_DOMAIN": "dav-w11.example.com",
            "FT_PUBLIC_PORT": "8443",
            "FT_PANSOU_URL": "http://127.0.0.1:17080",
        }
        if extra:
            env.update(extra)
        with mock.patch.dict(os.environ, env, clear=False):
            yield root, env_path

    def login_demo(self, client: TestClient) -> dict:
        resp = client.post(
            "/api/auth/login",
            json={"username": "admin", "password": auth.DEMO_DEFAULT_PASSWORD},
        )
        return _json_ok(resp, 200)

    def login_live(self, client: TestClient, password: str = FAKE_ADMIN_PASSWORD) -> dict:
        resp = client.post(
            "/api/auth/login",
            json={"username": "admin", "password": password},
        )
        return _json_ok(resp, 200)

    def assert_clean_error(self, resp, expected_status: int, *, expect_json: bool = True):
        self.assertEqual(resp.status_code, expected_status, resp.text[:300])
        self.assertLess(resp.status_code, 500)
        self.assertNotIn("Traceback", resp.text)
        self.assertNotIn("<html", resp.text.lower())
        if expect_json:
            self.assertIn("application/json", resp.headers.get("content-type", ""))
        return resp


class TestWebE2EDemoMode(OfflineWebE2EBase):
    def test_demo_health_session_flags_and_demo_hint_no_auth(self):
        with self.demo_env():
            c = self.client()
            health = _json_ok(c.get("/api/health"), 200)
            self.assertEqual(health, {"status": "ok", "mode": "demo", "version": "2.0.0"})
            self.assertEqual(set(health.keys()), {"status", "mode", "version"})

            sess = _json_ok(c.get("/api/auth/session"), 200)
            self.assertFalse(sess["authenticated"])
            self.assertIsNone(sess["username"])
            self.assertEqual(sess["mode"], "demo")
            self.assertFalse(sess["password_configured"])
            self.assertTrue(sess["writes_enabled"])
            self.assertEqual(
                sess["demo_hint"],
                {"username": "admin", "password": auth.DEMO_DEFAULT_PASSWORD},
            )
            self.assertEqual(set(sess["exit_code_catalog"].keys()), {str(x) for x in EXIT_CODES})
            self.assertEqual(len(sess["exit_code_catalog"]), 6)
            # No real credential configured: only the public demo hint is exposed.
            self.assertNotIn(FAKE_ADMIN_PASSWORD, c.get("/api/auth/session").text)
            self.assertNotIn(FAKE_SESSION_SECRET, c.get("/api/auth/session").text)
            self.assertNotIn("demo_configured_admin_pass_77e1", c.get("/api/auth/session").text)

    def test_demo_homepage_static_assets_and_spa_fallback_200(self):
        with self.demo_env():
            c = self.client()
            index = c.get("/")
            self.assertEqual(index.status_code, 200)
            self.assertIn("text/html", index.headers.get("content-type", ""))
            self.assertIn('lang="zh-CN"', index.text)
            self.assertIn('id="root"', index.text)
            self.assertIn("移动云盘家庭影院", index.text)

            scripts = re.findall(r'src="(/assets/[^"]+)"', index.text)
            styles = re.findall(r'href="(/assets/[^"]+)"', index.text)
            self.assertTrue(scripts, "built index.html must reference a compiled JS asset")
            self.assertTrue(styles, "built index.html must reference a compiled CSS asset")
            for asset_path in scripts + styles:
                asset = c.get(asset_path)
                self.assertEqual(asset.status_code, 200, asset_path)
                self.assertGreater(len(asset.content), 64, asset_path)
                if asset_path.endswith(".js"):
                    self.assertIn("javascript", asset.headers.get("content-type", ""))
                if asset_path.endswith(".css"):
                    self.assertIn("css", asset.headers.get("content-type", ""))
            deep = c.get("/dashboard/media/42")
            self.assertEqual(deep.status_code, 200)
            self.assertIn("text/html", deep.headers.get("content-type", ""))
            self.assertIn('id="root"', deep.text)

            # Demo badge is a real frontend contract backed by session.mode === "demo".
            topbar = (REPO_ROOT / "web" / "frontend" / "src" / "components" / "TopBar.tsx").read_text(
                encoding="utf-8"
            )
            self.assertIn('data-testid="mode-badge"', topbar)
            self.assertIn('session.mode === "demo" ? "演示模式" : "运行模式"', topbar)

    def test_demo_unauth_blocks_all_protected_endpoints_401_json_no_stack(self):
        with self.demo_env():
            c = self.client()
            reads = ["/api/overview", "/api/media", "/api/health-jobs", "/api/config"]
            for ep in reads:
                resp = c.get(ep)
                self.assertEqual(resp.status_code, 401, ep)
                body = _json_ok(resp)
                self.assertIn("登录状态已失效", body["detail"])
                self.assertNotIn("Traceback", resp.text)
                self.assertNotIn("<html", resp.text.lower())

            mutations = [
                ("POST", "/api/actions/healthcheck", None),
                ("POST", "/api/actions/vod", {"action": "search", "title": "星海测试"}),
                ("POST", "/api/actions/strm-publish", None),
                ("POST", "/api/actions/relay", {"dry_run": True}),
                ("POST", "/api/actions/pilot", {"enabled": True}),
                ("POST", "/api/actions/render-nginx", None),
                ("PUT", "/api/config", {"updates": {"FT_MV_DOMAIN": "mv-w11.example.com"}}),
                ("POST", "/api/demo/circuit-breaker", {"enabled": True}),
            ]
            for method, path, body in mutations:
                resp = c.request(method, path, json=body) if body is not None else c.request(method, path)
                self.assertEqual(resp.status_code, 401, path)
                self.assertIn("登录状态已失效", _json_ok(resp)["detail"])
                self.assertNotIn("Traceback", resp.text)
            # Unauthenticated mutations must not mutate demo state.
            self.assertIsNone(demo_provider.get_demo_overview()["strm_publish_paused"])

    def test_demo_overview_and_topology_contract(self):
        with self.demo_env():
            c = self.client()
            self.login_demo(c)
            ov = _json_ok(c.get("/api/overview"), 200)
            self.assertEqual(ov["mode"], "demo")
            self.assertTrue(ov["system_online"])
            self.assertIsNone(ov["strm_publish_paused"])
            self.assertGreater(ov["generated_at"], 0)
            self.assertTrue(ov["p0_probe"]["ok"])
            self.assertEqual(ov["p0_probe"]["latency_ms"], 38)
            self.assertEqual(len(ov["p0_probe"]["checks"]), 4)
            self.assertTrue(all(v["ok"] for v in ov["p0_probe"]["checks"].values()))

            budget = ov["api139_budget"]
            self.assertEqual(budget["used"], 6840)
            self.assertEqual(budget["limit"], 15000)
            self.assertEqual(budget["percent"], 45.6)
            self.assertEqual(len(budget["hourly_series"]), 24)
            self.assertEqual(sum(budget["by_caller"].values()), 6840)

            self.assertEqual(ov["strm_publish"]["status"], "ok")
            self.assertEqual(ov["strm_publish"]["total_strm"], 11842)
            self.assertEqual(ov["strm_publish"]["placeholders"], 64)
            self.assertEqual(ov["content_audit"]["coverage_pct"], 82.4)
            self.assertEqual(ov["content_audit"]["restricted_count"], 3)
            self.assertEqual(ov["backup"]["size_mb"], 2.34)
            self.assertEqual(ov["jobs_summary"]["total"], 288)
            self.assertEqual(ov["jobs_summary"]["success_rate"], 98.9)
            self.assertEqual(len(ov["jobs_hourly"]), 24)
            self.assertEqual(len(ov["outbox"]), 3)
            self.assertTrue(ov["pilot_enabled"])

            topo = ov["topology"]
            self.assertEqual(topo["mv_endpoint"], "mv.example.com:8443")
            self.assertEqual(topo["dav_endpoint"], "dav.example.com:8443")
            nodes = {n["id"]: n for n in topo["nodes"]}
            self.assertEqual(
                list(nodes.keys()),
                ["pansou", "openlist", "casx", "nginx", "cdn139", "strm", "pilot"],
            )
            for nid, node in nodes.items():
                for key in ("id", "label", "sub", "status", "metric"):
                    self.assertIn(key, node, nid)
                self.assertIn(node["status"], {"ok", "warn", "error", "unknown", "idle"}, nid)
                self.assertTrue(node["label"] and node["metric"], nid)
            self.assertEqual(nodes["pilot"]["status"], "ok")
            self.assertIsNone(exit_codes.EMOJI_RE.search(json.dumps(ov, ensure_ascii=False)))

    def test_demo_media_poster_wall_and_status_filter_tabs_no_ghost(self):
        with self.demo_env():
            c = self.client()
            self.login_demo(c)
            media = _json_ok(c.get("/api/media"), 200)
            self.assertEqual(media["mode"], "demo")
            items = media["media_items"]
            self.assertGreaterEqual(len(items), 8)
            self.assertEqual(len({it["id"] for it in items}), len(items))
            required = {
                "id", "title", "subtitle", "year", "category", "resolution", "source",
                "episodes_done", "episodes_total", "status", "audit", "size_gb", "theme",
            }
            for it in items:
                self.assertTrue(required.issubset(it.keys()), it.get("id"))
                self.assertIn(it["status"], media["available_statuses"], it["id"])
                self.assertGreaterEqual(it["episodes_total"], 1)
                self.assertLessEqual(it["episodes_done"], it["episodes_total"])

            self.assertEqual(
                set(media["available_statuses"]), {"airing", "relaying", "stalled", "completed"}
            )
            # No ghost tabs: every filter tab backed by at least one poster item.
            for status in media["available_statuses"]:
                matching = [it for it in items if it["status"] == status]
                self.assertGreater(len(matching), 0, f"ghost filter tab: {status}")
            # Client-side filter semantics: unknown status yields empty list cleanly.
            self.assertEqual([it for it in items if it["status"] == "ghost-status"], [])

            queue = media["relay_queue"]
            self.assertGreaterEqual(len(queue), 3)
            for q in queue:
                for key in ("job_id", "title", "provider", "status", "priority", "size_gb", "progress_pct"):
                    self.assertIn(key, q)
                self.assertGreaterEqual(q["progress_pct"], 0)
                self.assertLessEqual(q["progress_pct"], 100)
            self.assertEqual(media["strm_total"], 11842)
            self.assertEqual(media["restricted_count"], 3)
            self.assertIsNone(exit_codes.EMOJI_RE.search(json.dumps(media, ensure_ascii=False)))

    def test_demo_health_matrix_53_checks_structure_and_counts(self):
        with self.demo_env():
            c = self.client()
            self.login_demo(c)
            hj = _json_ok(c.get("/api/health-jobs"), 200)
            self.assertEqual(hj["mode"], "demo")
            checks = hj["checks"]
            self.assertEqual(len(checks), 53)
            self.assertEqual(hj["counts"], {"total": 53, "ok": 50, "warn": 3, "err": 0})
            self.assertEqual(hj["counts"]["total"], len(checks))
            self.assertEqual(
                sum(1 for x in checks if x["level"] == "ok"), hj["counts"]["ok"]
            )
            self.assertEqual(
                sum(1 for x in checks if x["level"] == "warn"), hj["counts"]["warn"]
            )
            self.assertEqual(
                sum(1 for x in checks if x["level"] == "err"), hj["counts"]["err"]
            )

            by_cat: dict[str, int] = {}
            for idx, chk in enumerate(checks, 1):
                self.assertEqual(chk["index"], idx)
                self.assertEqual(chk["id"], f"chk-{idx:02d}")
                self.assertIn(chk["category"], DOMAIN_COUNTS)
                by_cat[chk["category"]] = by_cat.get(chk["category"], 0) + 1
                self.assertIn(chk["level"], {"ok", "warn", "err"})
                for key in ("item", "tier", "verdict", "detail"):
                    self.assertIsInstance(chk[key], str)
                    self.assertTrue(chk[key].strip(), f"empty {key} on {chk['id']}")
            self.assertEqual(by_cat, DOMAIN_COUNTS)
            self.assertIsNone(exit_codes.EMOJI_RE.search(json.dumps(hj, ensure_ascii=False)))

    def test_demo_job_history_ledger_redaction_and_exit_codes(self):
        with self.demo_env():
            c = self.client()
            self.login_demo(c)
            hj = _json_ok(c.get("/api/health-jobs"), 200)
            jobs = hj["jobs"]
            self.assertGreaterEqual(len(jobs), 12)
            ids = [j["id"] for j in jobs]
            self.assertEqual(ids, sorted(ids, reverse=True))
            self.assertEqual(len(ids), len(set(ids)))
            self.assertEqual({j["rc"] for j in jobs}, EXIT_CODES)
            for j in jobs:
                self.assertEqual(j["exit_meta"]["rc"], j["rc"])
                self.assertTrue(j["display_name"])
                self.assertNotEqual(j["display_name"], j["name"])
                self.assertIsInstance(j["err_tail"], str)
                self.assertNotIn("Traceback", j["err_tail"])
            by_name = {j["name"]: j for j in jobs}
            self.assertIn("缺少第 9 集", by_name["stall_audit"]["err_tail"])
            self.assertIn("字幕", by_name["sub_fetcher"]["err_tail"])
            self.assertIn("安全只读保护", by_name["vod_delete_guard"]["err_tail"])
            self.assertIn("取消", by_name["lagwatch"]["err_tail"])
            self.assertIn("渠道", by_name["pansou_probe_retry"]["err_tail"])
            # Historical detail payloads must remain zero-emoji and credential-free.
            blob = json.dumps(jobs, ensure_ascii=False)
            self.assertIsNone(exit_codes.EMOJI_RE.search(blob))
            self.assertIsNone(exit_codes.SENSITIVE_RE.search(blob))
            self.assertEqual(hj["jobs_summary"]["total"], 288)
            self.assertEqual(hj["jobs_summary"]["success_rate"], 98.9)

    def test_demo_vod_search_enqueue_delete_pilot_and_circuit_breaker_actions(self):
        with self.demo_env():
            c = self.client()
            self.login_demo(c)

            search = _json_ok(
                c.post("/api/actions/vod", json={"action": "search", "title": "星海测试 2026"}),
                200,
            )
            self.assertEqual(search["rc"], 0)
            self.assertEqual(search["action"], "vod:search")
            self.assertEqual(search["action_label"], "搜索影片资源")
            self.assertIn("星海测试 2026", search["stdout"])

            enqueue = _json_ok(
                c.post(
                    "/api/actions/vod",
                    json={
                        "action": "enqueue",
                        "title": "星海测试 2026",
                        "media_type": "movie",
                        "priority": "high",
                    },
                ),
                200,
            )
            self.assertEqual(enqueue["rc"], 0)
            self.assertEqual(enqueue["queued_item"]["job_id"], "sync-904")
            self.assertEqual(enqueue["queued_item"]["priority"], "high")
            media = _json_ok(c.get("/api/media"), 200)
            self.assertEqual(media["relay_queue"][0]["job_id"], "sync-904")
            self.assertEqual(media["relay_queue"][0]["title"], "星海测试 2026")

            delete = _json_ok(
                c.post(
                    "/api/actions/vod",
                    json={"action": "delete", "title": "星海测试 2026", "confirm": True},
                ),
                200,
            )
            self.assertEqual(delete["rc"], 78)
            self.assertEqual(delete["exit_meta"]["en_label"], "SAFETY_BLOCKED")
            self.assertIn("ft_feishu_vod.py", delete["stderr"])

            pilot_off = _json_ok(
                c.post("/api/actions/pilot", json={"enabled": False}), 200
            )
            self.assertEqual(pilot_off["rc"], 0)
            self.assertFalse(pilot_off["pilot_enabled"])
            ov = _json_ok(c.get("/api/overview"), 200)
            self.assertFalse(ov["pilot_enabled"])
            pilot_node = {n["id"]: n for n in ov["topology"]["nodes"]}["pilot"]
            self.assertEqual(pilot_node["status"], "idle")
            self.assertFalse(_json_ok(c.get("/api/media"), 200)["pilot_enabled"])

            on = _json_ok(c.post("/api/demo/circuit-breaker", json={"enabled": True}), 200)
            self.assertTrue(on["strm_publish_paused"])
            paused_ov = _json_ok(c.get("/api/overview"), 200)
            paused = paused_ov["strm_publish_paused"]
            self.assertIsNotNone(paused)
            self.assertTrue(paused["paused"])
            self.assertIn("ft_strm_guard.py", paused["recovery_cmd"])
            self.assertGreater(paused["triggered_at"], 0)
            self.assertEqual(paused_ov["strm_publish"]["status"], "paused")
            strm_node = {n["id"]: n for n in paused_ov["topology"]["nodes"]}["strm"]
            self.assertEqual(strm_node["status"], "error")

            off = _json_ok(c.post("/api/demo/circuit-breaker", json={"enabled": False}), 200)
            self.assertFalse(off["strm_publish_paused"])
            self.assertIsNone(_json_ok(c.get("/api/overview"), 200)["strm_publish_paused"])

    def test_demo_config_validation_roundtrip_secret_masking_and_nginx_render(self):
        with self.demo_env():
            c = self.client()
            self.login_demo(c)
            cfg = _json_ok(c.get("/api/config"), 200)
            self.assertTrue(cfg["demo_mode"])
            self.assertIn("演示模式", cfg["source"])
            self.assertEqual(
                [g["id"] for g in cfg["groups"]],
                ["gateway", "web_and_alerts", "extensions", "directories", "internal"],
            )
            flat = {it["key"]: it for g in cfg["groups"] for it in g["items"]}
            for key in ("FT_WEB_PORT", "FT_WEB_ADMIN_PASSWORD", "FT_WEB_SESSION_SECRET", "FT_WEB_DEMO_MODE"):
                self.assertIn(key, flat)
            for key, item in flat.items():
                self.assertTrue(item["label"] and item["label"] != key, key)
                self.assertTrue(item["description"], key)
            secret = flat["FT_TMDB_API_KEY"]
            self.assertTrue(secret["is_secret"])
            self.assertEqual(secret["value"], config_service.MASK_PLACEHOLDER)
            self.assertTrue(secret["configured"])
            for demo_secret in (
                "demo_configured_tmdb_key_9f8a",
                "demo_configured_llm_key_4c21",
                "demo_configured_admin_pass_77e1",
                "demo_configured_session_sec_11b9",
                "demo_feishu_secret_88ab",
            ):
                self.assertNotIn(demo_secret, c.get("/api/config").text)

            invalid_updates = [
                {"FT_MV_DOMAIN": "bad domain; drop"},
                {"FT_MV_DOMAIN": ""},
                {"FT_PUBLIC_PORT": "0"},
                {"FT_PUBLIC_PORT": "70000"},
                {"FT_PUBLIC_PORT": "not-a-port"},
                {"FT_PUBLIC_SCHEME": "ftp"},
                {"FT_WEBDAV_READONLY_USER": "bad user name"},
                {"FT_UNKNOWN_W11_KEY": "1"},
            ]
            for updates in invalid_updates:
                resp = c.put("/api/config", json={"updates": updates})
                self.assert_clean_error(resp, 400)
                self.assertIn("detail", resp.json())

            placeholder = _json_ok(
                c.put(
                    "/api/config",
                    json={"updates": {"FT_TMDB_API_KEY": config_service.MASK_PLACEHOLDER}},
                ),
                200,
            )
            self.assertEqual(placeholder["updated"], [])

            upd = _json_ok(
                c.put(
                    "/api/config",
                    json={
                        "updates": {
                            "FT_MV_DOMAIN": "mv-w11.example.com",
                            "FT_PUBLIC_PORT": "9443",
                        }
                    },
                ),
                200,
            )
            self.assertEqual(set(upd["updated"]), {"FT_MV_DOMAIN", "FT_PUBLIC_PORT"})
            self.assertTrue(upd["gateway_render_recommended"])
            self.assertEqual(upd["mode"], "demo")
            after = _json_ok(c.get("/api/config"), 200)
            flat_after = {it["key"]: it for g in after["groups"] for it in g["items"]}
            self.assertEqual(flat_after["FT_MV_DOMAIN"]["value"], "mv-w11.example.com")
            self.assertEqual(flat_after["FT_PUBLIC_PORT"]["value"], "9443")

            new_secret = "W11test-demo-new-secret-6f5e4d3c2b1a"
            sec_upd = c.put("/api/config", json={"updates": {"FT_TMDB_API_KEY": new_secret}})
            sec_body = _json_ok(sec_upd, 200)
            self.assertIn("FT_TMDB_API_KEY", sec_body["updated"])
            self.assertNotIn(new_secret, sec_upd.text)
            after_secret = c.get("/api/config")
            self.assertNotIn(new_secret, after_secret.text)
            flat_secret = {it["key"]: it for g in after_secret.json()["groups"] for it in g["items"]}
            self.assertEqual(flat_secret["FT_TMDB_API_KEY"]["value"], config_service.MASK_PLACEHOLDER)
            self.assertTrue(flat_secret["FT_TMDB_API_KEY"]["configured"])

            ng = _json_ok(c.post("/api/actions/render-nginx"), 200)
            self.assertEqual(ng["rc"], 0)
            self.assertEqual(ng["action"], "render_nginx")
            self.assertTrue(ng["validation"]["syntax_ok"])
            self.assertFalse(ng["validation"]["unresolved_tokens"])
            self.assertGreater(ng["validation"]["rendered_bytes"], 0)
            self.assertTrue(any("server_name" in s for s in ng["validation"]["directives_preview"]))
            self.assertNotIn("${FT_", ng["stdout"])
            self.assertIsNone(exit_codes.EMOJI_RE.search(json.dumps(ng, ensure_ascii=False)))

    def test_demo_malformed_json_and_validation_boundaries_fail_closed(self):
        with self.demo_env():
            c = self.client()
            self.login_demo(c)

            malformed_cases = [
                ("POST", "/api/auth/login", None),
                ("POST", "/api/actions/vod", None),
                ("POST", "/api/actions/relay", None),
                ("POST", "/api/actions/pilot", None),
                ("POST", "/api/demo/circuit-breaker", None),
                ("PUT", "/api/config", None),
            ]
            for method, path, _ in malformed_cases:
                resp = c.request(
                    method,
                    path,
                    content=b'{"broken": ',
                    headers={"content-type": "application/json"},
                )
                self.assert_clean_error(resp, 422)
                self.assertIsInstance(resp.json()["detail"], list)

            boundary_cases = [
                ("POST", "/api/auth/login", {"username": "admin", "password": "x" * 257}),
                ("POST", "/api/auth/login", {"username": "", "password": "x"}),
                ("POST", "/api/auth/login", {"username": 123, "password": ["x"]}),
                ("POST", "/api/actions/vod", {"action": "bogus", "title": "x"}),
                ("POST", "/api/actions/vod", {"action": "search"}),
                ("POST", "/api/actions/vod", {"action": "search", "title": "片" * 121}),
                ("POST", "/api/actions/vod", {"action": "search", "title": "x", "media_type": "radio"}),
                ("POST", "/api/actions/vod", {"action": "search", "title": "x", "priority": "urgent"}),
                ("POST", "/api/actions/pilot", {"enabled": "not-a-bool"}),
                ("PUT", "/api/config", {"updates": ["not", "a", "dict"]}),
                ("PUT", "/api/config", {}),
            ]
            for method, path, payload in boundary_cases:
                resp = c.request(method, path, json=payload)
                self.assert_clean_error(resp, 422)

            # Valid UTF-8 boundary: exactly-maximum lengths stay accepted (not 422).
            ok_login = c.post(
                "/api/auth/login",
                json={"username": "admin", "password": auth.DEMO_DEFAULT_PASSWORD},
            )
            self.assertEqual(ok_login.status_code, 200)
            ok_title = c.post(
                "/api/actions/vod",
                json={"action": "search", "title": "片" * 120},
            )
            self.assertEqual(ok_title.status_code, 200)

    def test_demo_zero_emoji_and_no_credential_leak_in_all_demo_payloads(self):
        with self.demo_env():
            c = self.client()
            self.login_demo(c)
            blobs = []
            for ep in ("/api/health", "/api/auth/session", "/api/overview", "/api/media", "/api/health-jobs", "/api/config"):
                resp = c.get(ep)
                self.assertEqual(resp.status_code, 200, ep)
                blobs.append(resp.text)
            blob = "\n".join(blobs)
            self.assertIsNone(exit_codes.EMOJI_RE.search(blob))
            for secret in (
                "demo_configured_tmdb_key_9f8a",
                "demo_configured_llm_key_4c21",
                "demo_configured_admin_pass_77e1",
                "demo_configured_session_sec_11b9",
                "demo_feishu_secret_88ab",
                FAKE_ADMIN_PASSWORD,
                FAKE_SESSION_SECRET,
                FAKE_BEARER,
            ):
                self.assertNotIn(secret, blob)


class TestWebE2ELiveSandbox(OfflineWebE2EBase):
    def test_live_unauthenticated_health_minimal_and_session_truthful(self):
        with tempfile.TemporaryDirectory(prefix="w11-live-unauth-") as td:
            with self.live_env(td):
                c = self.client()
                health = _json_ok(c.get("/api/health"), 200)
                self.assertEqual(health, {"status": "ok", "mode": "live", "version": "2.0.0"})

                sess = _json_ok(c.get("/api/auth/session"), 200)
                self.assertFalse(sess["authenticated"])
                self.assertIsNone(sess["username"])
                self.assertEqual(sess["mode"], "live")
                self.assertTrue(sess["password_configured"])
                self.assertTrue(sess["writes_enabled"])
                self.assertIsNone(sess["demo_hint"])
                self.assertEqual(len(sess["exit_code_catalog"]), 6)
                sess_text = c.get("/api/auth/session").text
                self.assertNotIn(FAKE_ADMIN_PASSWORD, sess_text)
                self.assertNotIn(FAKE_SESSION_SECRET, sess_text)

                for ep in ("/api/overview", "/api/media", "/api/health-jobs", "/api/config"):
                    resp = c.get(ep)
                    self.assertEqual(resp.status_code, 401, ep)
                    self.assertIn("登录状态已失效", _json_ok(resp)["detail"])
                    self.assertNotIn("Traceback", resp.text)
                    self.assertNotIn("<html", resp.text.lower())

    def test_live_wrong_password_then_correct_login_cookie_and_logout_invalidates_session(self):
        with tempfile.TemporaryDirectory(prefix="w11-live-auth-") as td:
            with self.live_env(td):
                c = self.client()
                wrong = c.post(
                    "/api/auth/login",
                    json={"username": "admin", "password": "wrong-w11-pass"},
                )
                self.assertEqual(wrong.status_code, 401)
                self.assert_clean_error(wrong, 401)
                self.assertNotIn("wrong-w11-pass", wrong.text)
                self.assertFalse(_json_ok(c.get("/api/auth/session"), 200)["authenticated"])

                login = c.post(
                    "/api/auth/login",
                    json={"username": "admin", "password": FAKE_ADMIN_PASSWORD},
                )
                body = _json_ok(login, 200)
                self.assertTrue(body["authenticated"])
                self.assertEqual(body["username"], "admin")
                self.assertEqual(body["mode"], "live")
                self.assertTrue(body["writes_enabled"])
                self.assertNotIn(FAKE_ADMIN_PASSWORD, login.text)
                set_cookie = login.headers.get("set-cookie", "")
                self.assertIn("ft_web_session=", set_cookie)
                self.assertIn("HttpOnly", set_cookie)
                self.assertIn("SameSite=lax", set_cookie)
                self.assertIn("Path=/", set_cookie)
                self.assertIn("Max-Age=43200", set_cookie)
                self.assertNotIn("Secure", set_cookie)
                self.assertNotIn(FAKE_ADMIN_PASSWORD, set_cookie)

                sess = _json_ok(c.get("/api/auth/session"), 200)
                self.assertTrue(sess["authenticated"])
                self.assertEqual(sess["username"], "admin")
                self.assertTrue(_json_ok(c.get("/api/overview"), 200)["mode"] == "live")

                out = c.post("/api/auth/logout")
                out_body = _json_ok(out, 200)
                self.assertFalse(out_body["authenticated"])
                clear_cookie = out.headers.get("set-cookie", "")
                self.assertIn("Max-Age=0", clear_cookie)
                self.assertIn("HttpOnly", clear_cookie)
                self.assertFalse(_json_ok(c.get("/api/auth/session"), 200)["authenticated"])
                after = c.get("/api/overview")
                self.assertEqual(after.status_code, 401)
                self.assertNotIn("Traceback", after.text)

                # Tampered cookie signature must be rejected fail-closed.
                tampered = c.post(
                    "/api/auth/login",
                    json={"username": "admin", "password": FAKE_ADMIN_PASSWORD},
                )
                good_cookie = tampered.headers.get("set-cookie", "").split("ft_web_session=", 1)[1].split(";", 1)[0]
                c.cookies.set(auth.COOKIE_NAME, good_cookie + "tamper")
                self.assertEqual(c.get("/api/overview").status_code, 401)
                c.cookies.set(auth.COOKIE_NAME, "not-a-valid-token")
                self.assertEqual(c.get("/api/overview").status_code, 401)

    def test_live_login_rate_limit_429_retry_after_and_recovery(self):
        with tempfile.TemporaryDirectory(prefix="w11-live-ratelimit-") as td:
            with self.live_env(
                td,
                extra={
                    "FT_WEB_LOGIN_MAX_ATTEMPTS": "3",
                    "FT_WEB_LOGIN_LOCKOUT_SEC": "10",
                    "FT_WEB_LOGIN_WINDOW_SEC": "60",
                },
            ):
                auth.reset_login_rate_limiter()
                c = self.client()
                statuses = []
                for idx in range(3):
                    resp = c.post(
                        "/api/auth/login",
                        json={"username": "admin", "password": f"wrong-w11-{idx}"},
                    )
                    statuses.append(resp.status_code)
                    if resp.status_code == 429:
                        self.assertGreaterEqual(int(resp.headers.get("retry-after", "0")), 1)
                        self.assertIn("登录失败次数过多", _json_ok(resp)["detail"])
                self.assertEqual(statuses, [401, 401, 429])

                still_locked = c.post(
                    "/api/auth/login",
                    json={"username": "admin", "password": FAKE_ADMIN_PASSWORD},
                )
                self.assertEqual(still_locked.status_code, 429)
                self.assertNotIn(FAKE_ADMIN_PASSWORD, still_locked.text)

                auth.reset_login_rate_limiter()
                ok = c.post(
                    "/api/auth/login",
                    json={"username": "admin", "password": FAKE_ADMIN_PASSWORD},
                )
                self.assertEqual(ok.status_code, 200)

    def test_trusted_proxy_xff_boundary_controls_rate_limit_bucket_end_to_end(self):
        with tempfile.TemporaryDirectory(prefix="w11-live-xff-") as td:
            with self.live_env(
                td,
                extra={
                    "FT_TRUSTED_PROXY_IP": "172.16.0.0/12,10.0.0.0/8",
                    "FT_WEB_LOGIN_MAX_ATTEMPTS": "3",
                    "FT_WEB_LOGIN_LOCKOUT_SEC": "30",
                    "FT_WEB_LOGIN_WINDOW_SEC": "60",
                },
            ):
                auth.reset_login_rate_limiter()
                proxied = self.client(client=("172.18.0.2", 50000))
                statuses = []
                for idx in range(3):
                    resp = proxied.post(
                        "/api/auth/login",
                        json={"username": "admin", "password": f"wrong-xff-{idx}"},
                        headers={"X-Forwarded-For": f"{idx + 1}.{idx + 1}.{idx + 1}.{idx + 1}, 203.0.113.5"},
                    )
                    statuses.append(resp.status_code)
                self.assertEqual(statuses, [401, 401, 429])
                # Attacker rotating left-most XFF hop cannot bypass the same right-most client bucket.
                rotated = proxied.post(
                    "/api/auth/login",
                    json={"username": "admin", "password": FAKE_ADMIN_PASSWORD},
                    headers={"X-Forwarded-For": "9.9.9.9, 203.0.113.5"},
                )
                self.assertEqual(rotated.status_code, 429)
                # Different real client (right-most untrusted hop) gets an independent bucket.
                other = proxied.post(
                    "/api/auth/login",
                    json={"username": "admin", "password": "wrong-other-client"},
                    headers={"X-Forwarded-For": "1.1.1.1, 203.0.113.6"},
                )
                self.assertEqual(other.status_code, 401)
                self.assertIn("203.0.113.6", auth._FAILED_ATTEMPTS)
                self.assertIn("203.0.113.5", auth._LOCKED_UNTIL)
                # Malformed right-most XFF hop from trusted proxy falls back to direct peer key, never crash.
                malformed = proxied.post(
                    "/api/auth/login",
                    json={"username": "admin", "password": "wrong-malformed"},
                    headers={"X-Forwarded-For": "203.0.113.7, garbage"},
                )
                self.assertEqual(malformed.status_code, 401)
                self.assertIn("172.18.0.2", auth._FAILED_ATTEMPTS)
                self.assertNotIn("203.0.113.7", auth._FAILED_ATTEMPTS)
                # Left-most junk is ignored after the real right-most untrusted hop is resolved.
                left_junk = proxied.post(
                    "/api/auth/login",
                    json={"username": "admin", "password": "wrong-left-junk"},
                    headers={"X-Forwarded-For": "garbage, 203.0.113.8"},
                )
                self.assertEqual(left_junk.status_code, 401)
                self.assertIn("203.0.113.8", auth._FAILED_ATTEMPTS)

                # Untrusted peer must not be able to spoof XFF bucket key.
                untrusted = self.client(client=("192.0.2.50", 50000))
                spoof = untrusted.post(
                    "/api/auth/login",
                    json={"username": "admin", "password": "wrong-untrusted"},
                    headers={"X-Forwarded-For": "8.8.8.8"},
                )
                self.assertEqual(spoof.status_code, 401)
                self.assertIn("192.0.2.50", auth._FAILED_ATTEMPTS)
                self.assertNotIn("8.8.8.8", auth._FAILED_ATTEMPTS)

    def test_security_cookie_flags_secure_behind_https_and_edge_security_headers(self):
        with tempfile.TemporaryDirectory(prefix="w11-live-headers-") as td:
            with self.live_env(td):
                c = self.client()
                https_login = c.post(
                    "/api/auth/login",
                    json={"username": "admin", "password": FAKE_ADMIN_PASSWORD},
                    headers={"X-Forwarded-Proto": "https"},
                )
                self.assertEqual(https_login.status_code, 200)
                self.assertIn("Secure", https_login.headers.get("set-cookie", ""))
                self.assertIn("HttpOnly", https_login.headers.get("set-cookie", ""))

                # API responses are JSON; no wildcard CORS / server-version banner.
                health = c.get("/api/health")
                self.assertIn("application/json", health.headers.get("content-type", ""))
                headers_lower = {k.lower(): v for k, v in health.headers.items()}
                self.assertNotIn("x-powered-by", headers_lower)
                self.assertNotIn("access-control-allow-origin", headers_lower)
                self.assertNotIn("server", headers_lower)
                # If hardening headers are present they must carry safe values.
                if "x-content-type-options" in headers_lower:
                    self.assertEqual(headers_lower["x-content-type-options"].lower(), "nosniff")
                if "x-frame-options" in headers_lower:
                    self.assertIn(headers_lower["x-frame-options"].upper(), {"DENY", "SAMEORIGIN"})

            # Edge public gateway templates enforce nosniff/HSTS/Referrer-Policy.
            nginx_tpl = (REPO_ROOT / "configs" / "nginx" / "mv-public-only.conf.template").read_text(
                encoding="utf-8"
            )
            self.assertGreaterEqual(nginx_tpl.count("add_header X-Content-Type-Options nosniff always;"), 5)
            self.assertIn("add_header Strict-Transport-Security", nginx_tpl)
            self.assertIn("add_header Referrer-Policy", nginx_tpl)
            lucky = json.loads(
                (REPO_ROOT / "configs" / "reverse-proxy" / "lucky-rules.example.json").read_text(
                    encoding="utf-8"
                )
            )
            resp_headers = lucky["sub_rules"][0]["response_headers"]
            self.assertEqual(resp_headers["X-Content-Type-Options"], "nosniff")
            self.assertIn("Strict-Transport-Security", resp_headers)

    def test_live_overview_media_from_isolated_snapshots_and_pilot_registry(self):
        with tempfile.TemporaryDirectory(prefix="w11-live-snap-") as td:
            with self.live_env(td) as (root, _env_path):
                fill = root / "_fill"
                now = time.time()
                _write_json(
                    fill / "p0_probe_state.json",
                    {
                        "updated_at": now - 5,
                        "playback_latency_ms": 42,
                        "checks": {
                            "casx_health": {"ok": True, "detail": "ok"},
                            "playback": {"ok": True, "detail": "ok"},
                        },
                    },
                )
                _write_json(
                    fill / "strm_publish_state.json",
                    {
                        "publish_status": "ok",
                        "published_count": 12,
                        "raw_count": 10,
                        "placeholder_count": 2,
                        "published_at": now - 10,
                        "struct_signature": "abcdef0123456789",
                    },
                )
                _write_json(
                    fill / "api139_budget.json",
                    {"total": 1000, "soft_budget": 15000, "by_caller": {"w11_caller": 1000}},
                )
                _write_json(
                    fill / "content_audit.json",
                    {"coverage_stats": {"coverage_pct": 82.5, "checked": 100}, "findings": {"r1": {}}},
                )
                _write_json(
                    fill / "backup_export_state.json",
                    {"exported_at": now - 100, "bytes": 2340000, "cipher": "age-x25519"},
                )
                _write_json(
                    fill / "web_live_probe.json",
                    {
                        "updated_at": now,
                        "services": {
                            "pansou": {"ok": True, "latency_ms": 18},
                            "openlist": {"ok": False, "detail": "挂载服务异常"},
                            "webdav": {"ok": True},
                        },
                    },
                )
                _write_json(
                    fill / "personal_feishu_outbox.json",
                    {
                        "items": [
                            {
                                "id": "evt-w11",
                                "tier": "P2",
                                "title": f"告警事件 Bearer {FAKE_BEARER}",
                                "created_at": now - 50,
                                "acked": False,
                            }
                        ]
                    },
                )
                _write_json(
                    fill / "task_lifecycle.json",
                    {
                        "auto_stalled": {
                            "t1": {
                                "title": "测试剧集",
                                "year": 2026,
                                "media_type": "tv",
                                "resolution": "4K HDR",
                                "episodes_done": 3,
                                "episodes_total": 10,
                                "size_gb": 12.3,
                            }
                        },
                        "manual_abandoned": {"t2": {"title": "归档剧集"}},
                    },
                )
                _write_json(
                    fill / "relay_ledger.json",
                    {
                        "jobs": {
                            "job-1": {
                                "job_id": "job-1",
                                "title": "测试剧集",
                                "state": "UPLOADING",
                                "priority": "high",
                                "provider": "移动云盘直存",
                                "media_type": "tv",
                                "estimated_bytes": 4 * (1024 ** 3),
                                "episodes": ["e1", "e2"],
                            },
                            "job-2": {
                                "job_id": "job-2",
                                "title": "完成电影",
                                "state": "PUBLISHED",
                                "priority": "normal",
                                "media_type": "movie",
                                "estimated_bytes": 2 * (1024 ** 3),
                                "episodes": ["e1"],
                            },
                        }
                    },
                )
                _write_json(
                    fill / "relay_queue.json",
                    {
                        "items": [
                            {
                                "id": "q-1",
                                "title": "排队项",
                                "provider": "139",
                                "status": "queued",
                                "priority": "normal",
                                "size_gb": 1.2,
                                "progress_pct": 0,
                            }
                        ]
                    },
                )

                c = self.client()
                self.login_live(c)
                ov = _json_ok(c.get("/api/overview"), 200)
                self.assertEqual(ov["mode"], "live")
                self.assertTrue(ov["system_online"])
                self.assertIsNone(ov["strm_publish_paused"])
                self.assertTrue(ov["p0_probe"]["ok"])
                self.assertEqual(ov["p0_probe"]["latency_ms"], 42)
                self.assertEqual(len(ov["p0_probe"]["checks"]), 2)
                self.assertEqual(ov["api139_budget"]["used"], 1000)
                self.assertEqual(ov["api139_budget"]["limit"], 15000)
                self.assertEqual(ov["api139_budget"]["percent"], 6.7)
                self.assertEqual(ov["strm_publish"]["status"], "ok")
                self.assertEqual(ov["strm_publish"]["total_strm"], 12)
                self.assertEqual(ov["strm_publish"]["struct_signature"], "abcdef0123456789")
                self.assertEqual(ov["content_audit"]["coverage_pct"], 82.5)
                self.assertEqual(ov["content_audit"]["restricted_count"], 1)
                self.assertEqual(ov["backup"]["size_mb"], 2.34)
                self.assertEqual(ov["backup"]["cipher"], "age-x25519")
                self.assertFalse(ov["pilot_enabled"])
                self.assertEqual(ov["topology"]["mv_endpoint"], "mv-w11.example.com:8443")
                self.assertEqual(ov["topology"]["dav_endpoint"], "dav-w11.example.com:8443")
                nodes = {n["id"]: n for n in ov["topology"]["nodes"]}
                self.assertEqual(
                    {k: v["status"] for k, v in nodes.items()},
                    {
                        "pansou": "ok",
                        "openlist": "error",
                        "casx": "ok",
                        "nginx": "ok",
                        "cdn139": "ok",
                        "strm": "ok",
                        "pilot": "idle",
                    },
                )
                self.assertIn("18 ms", nodes["pansou"]["metric"])
                self.assertIn("挂载服务异常", nodes["openlist"]["metric"])
                self.assertIn("12 部影片", nodes["casx"]["metric"])
                self.assertIn("42 ms", nodes["nginx"]["metric"])
                self.assertIn("12 部只读目录", nodes["strm"]["metric"])
                self.assertEqual(len(ov["outbox"]), 1)
                self.assertNotIn(FAKE_BEARER, ov["outbox"][0]["title"])
                self.assertIn("[已隐藏敏感内容]", ov["outbox"][0]["title"])
                self.assertIsNone(exit_codes.EMOJI_RE.search(json.dumps(ov, ensure_ascii=False)))

                media = _json_ok(c.get("/api/media"), 200)
                self.assertEqual(media["mode"], "live")
                self.assertEqual(len(media["media_items"]), 4)
                statuses = {it["status"] for it in media["media_items"]}
                self.assertEqual(statuses, {"stalled", "archived", "relaying", "completed"})
                self.assertEqual(
                    set(media["available_statuses"]), {"relaying", "stalled", "archived", "completed"}
                )
                for status in media["available_statuses"]:
                    self.assertTrue(any(it["status"] == status for it in media["media_items"]), status)
                self.assertEqual(len(media["relay_queue"]), 3)
                q_by_id = {q["job_id"]: q for q in media["relay_queue"]}
                self.assertEqual(q_by_id["job-1"]["status"], "uploading")
                self.assertEqual(q_by_id["job-1"]["progress_pct"], 60)
                self.assertEqual(q_by_id["job-2"]["status"], "done")
                self.assertEqual(q_by_id["q-1"]["status"], "queued")
                self.assertEqual(media["strm_total"], 12)
                self.assertEqual(media["restricted_count"], 1)
                self.assertFalse(media["pilot_enabled"])

                registry = root / "playback-pilot" / "runtime" / "registry.json"
                _write_json(registry, {"devices": [{"id": "tv-1"}]})
                ov2 = _json_ok(c.get("/api/overview"), 200)
                self.assertTrue(ov2["pilot_enabled"])
                pilot_node = {n["id"]: n for n in ov2["topology"]["nodes"]}["pilot"]
                self.assertEqual(pilot_node["status"], "ok")
                self.assertTrue(_json_ok(c.get("/api/media"), 200)["pilot_enabled"])
                registry.unlink()
                self.assertFalse(_json_ok(c.get("/api/overview"), 200)["pilot_enabled"])

    def test_live_empty_sandbox_is_honest_unknown_without_fabricated_ok(self):
        with tempfile.TemporaryDirectory(prefix="w11-live-empty-") as td:
            with self.live_env(td):
                c = self.client()
                self.login_live(c)
                ov = _json_ok(c.get("/api/overview"), 200)
                self.assertEqual(ov["mode"], "live")
                self.assertFalse(ov["system_online"])
                self.assertFalse(ov["p0_probe"]["ok"])
                self.assertEqual(ov["p0_probe"]["checks"], {})
                self.assertEqual(ov["p0_probe"]["latency_ms"], 0)
                self.assertIsNone(ov["strm_publish_paused"])
                self.assertEqual(ov["strm_publish"]["status"], "unknown")
                self.assertEqual(ov["strm_publish"]["total_strm"], 0)
                self.assertEqual(ov["jobs_summary"]["total"], 0)
                self.assertEqual(ov["jobs_summary"]["success_rate"], 100.0)
                self.assertEqual(ov["outbox"], [])
                self.assertFalse(ov["pilot_enabled"])
                nodes = {n["id"]: n for n in ov["topology"]["nodes"]}
                for nid in ("pansou", "openlist", "casx", "nginx", "cdn139", "strm"):
                    self.assertEqual(nodes[nid]["status"], "unknown", nid)
                self.assertEqual(nodes["pilot"]["status"], "idle")

                media = _json_ok(c.get("/api/media"), 200)
                self.assertEqual(media["media_items"], [])
                self.assertEqual(media["relay_queue"], [])
                self.assertEqual(media["strm_total"], 0)
                self.assertEqual(media["restricted_count"], 0)
                self.assertFalse(media["pilot_enabled"])

                hj = _json_ok(c.get("/api/health-jobs"), 200)
                self.assertEqual(hj["checks"], [])
                self.assertEqual(hj["counts"], {"total": 0, "ok": 0, "warn": 0, "err": 0})
                self.assertEqual(hj["jobs"], [])
                self.assertEqual(hj["jobs_summary"]["total"], 0)
                self.assertEqual(hj["updated_at"], 0)

                cfg = _json_ok(c.get("/api/config"), 200)
                self.assertFalse(cfg["demo_mode"])
                self.assertEqual(len(cfg["groups"]), 5)

    def test_live_health_jobs_snapshot_53_checks_and_sqlite_history_redaction(self):
        with tempfile.TemporaryDirectory(prefix="w11-live-health-") as td:
            with self.live_env(td) as (root, _env_path):
                fill = root / "_fill"
                now = time.time()
                base_checks = demo_provider._demo_53_checks()
                results = []
                for idx, chk in enumerate(base_checks, 1):
                    level = "ok"
                    tier = "OK"
                    verdict = chk["verdict"]
                    detail = chk["detail"]
                    if idx == 1:
                        level = "warn"
                        tier = "P2"
                        verdict = f"异常来源 Bearer {FAKE_BEARER} 需复核"
                    elif idx == 2:
                        level = "err"
                        tier = "P1"
                        detail = f"签名直链 {FAKE_CDN_URL} 无法访问"
                    elif idx == 3:
                        detail = f"{detail} 测试 \U0001F680"
                    results.append(
                        {
                            "check_id": chk["id"],
                            "item": chk["item"],
                            "level": level,
                            "tier": tier,
                            "verdict": verdict,
                            "detail": detail,
                        }
                    )
                ts = now - 12
                _write_json(fill / "nas_alert_state.json", {"ts": ts, "results": results})

                db_path = fill / "jobs.db"
                con = sqlite3.connect(str(db_path))
                try:
                    con.execute(
                        "CREATE TABLE runs (id INTEGER PRIMARY KEY, name TEXT, started_at REAL, "
                        "ended_at REAL, rc INTEGER, status TEXT, seconds REAL, err_tail TEXT)"
                    )
                    rows = [
                        (108, "p0_probe", now - 100, now - 90, 0, "ok", 10.0, ""),
                        (107, "minute_guards", now - 200, now - 195, 75, "busy", 5.0, ""),
                        (106, "strm_guard", now - 300, now - 290, 2, "finding", 10.0, f"提醒 Bearer {FAKE_BEARER}"),
                        (105, "watchdog", now - 400, now - 390, 78, "blocked", 10.0, f"直链 {FAKE_CDN_URL}"),
                        (104, "custom_w11_job", now - 500, now - 490, 124, "timeout", 10.0, "超时 \U0001F680"),
                        (103, "gapscan", now - 600, now - 590, 1, "failed", 10.0, f"错误凭据 {FAKE_SK_KEY}"),
                        (102, "nas_alert", now - 700, now - 690, 0, "ok", 10.0, ""),
                        (101, "backup_export", now - 800, now - 790, 0, "ok", 10.0, ""),
                    ]
                    con.executemany("INSERT INTO runs VALUES (?, ?, ?, ?, ?, ?, ?, ?)", rows)
                    con.commit()
                finally:
                    con.close()

                c = self.client()
                self.login_live(c)
                resp = c.get("/api/health-jobs")
                hj = _json_ok(resp, 200)
                self.assertEqual(hj["mode"], "live")
                self.assertEqual(hj["updated_at"], ts)
                checks = hj["checks"]
                self.assertEqual(len(checks), 53)
                self.assertEqual(hj["counts"], {"total": 53, "ok": 51, "warn": 1, "err": 1})
                self.assertEqual(set(hj["counts"].keys()), {"total", "ok", "warn", "err"})
                cats: dict[str, int] = {}
                for idx, chk in enumerate(checks, 1):
                    self.assertEqual(chk["index"], idx)
                    cats[chk["category"]] = cats.get(chk["category"], 0) + 1
                    for key in ("id", "item", "level", "tier", "verdict", "detail"):
                        self.assertIn(key, chk)
                self.assertEqual(cats, DOMAIN_COUNTS)
                joined_checks = json.dumps(checks, ensure_ascii=False)
                self.assertNotIn(FAKE_BEARER, joined_checks)
                self.assertNotIn("cmecloud.cn", joined_checks)
                self.assertIn("[已隐藏敏感内容]", joined_checks)
                self.assertIsNone(exit_codes.EMOJI_RE.search(joined_checks))

                jobs = hj["jobs"]
                self.assertEqual(len(jobs), 8)
                self.assertEqual([j["id"] for j in jobs], [108, 107, 106, 105, 104, 103, 102, 101])
                by_id = {j["id"]: j for j in jobs}
                self.assertEqual(by_id[108]["display_name"], "播放线路自动检测")
                self.assertEqual(by_id[107]["display_name"], "每分钟防扫描与同步巡检")
                self.assertEqual(by_id[104]["display_name"], "custom_w11_job")
                self.assertEqual(by_id[105]["exit_meta"]["label"], "当前为只读保护模式")
                self.assertEqual(by_id[104]["exit_meta"]["label"], "运行超时已取消")
                self.assertEqual(by_id[106]["exit_meta"]["label"], "查出待处理项")
                self.assertEqual(by_id[107]["exit_meta"]["label"], "系统正忙，稍后再试")
                self.assertNotIn(FAKE_BEARER, by_id[106]["err_tail"])
                self.assertIn("[已隐藏敏感内容]", by_id[106]["err_tail"])
                self.assertNotIn("cmecloud.cn", by_id[105]["err_tail"])
                self.assertNotIn(FAKE_SK_KEY, by_id[103]["err_tail"])
                self.assertIsNone(exit_codes.EMOJI_RE.search(by_id[104]["err_tail"]))

                self.assertEqual(
                    hj["jobs_summary"],
                    {
                        "total": 8,
                        "ok": 3,
                        "finding": 1,
                        "failed": 1,
                        "busy": 1,
                        "blocked": 1,
                        "timeout": 1,
                        "success_rate": 62.5,
                    },
                )
                blob = resp.text
                for sentinel in (FAKE_BEARER, FAKE_CDN_URL, FAKE_SK_KEY):
                    self.assertNotIn(sentinel, blob)
                self.assertNotIn("cmecloud.cn", blob)
                self.assertIsNone(exit_codes.EMOJI_RE.search(blob))
                self.assertNotIn("Traceback", blob)

    def test_live_jobs_history_bounded_cap_and_pagination_params_fail_safe(self):
        with tempfile.TemporaryDirectory(prefix="w11-live-caphist-") as td:
            with self.live_env(td) as (root, _env_path):
                fill = root / "_fill"
                now = time.time()
                con = sqlite3.connect(str(fill / "jobs.db"))
                try:
                    con.execute(
                        "CREATE TABLE runs (id INTEGER PRIMARY KEY, name TEXT, started_at REAL, "
                        "ended_at REAL, rc INTEGER, status TEXT, seconds REAL, err_tail TEXT)"
                    )
                    rows = [
                        (
                            i,
                            "p0_probe",
                            now - 8000 + i * 50,
                            now - 8000 + i * 50 + 10,
                            0 if i % 2 else 2,
                            "ok" if i % 2 else "finding",
                            10.0,
                            "",
                        )
                        for i in range(1, 131)
                    ]
                    con.executemany("INSERT INTO runs VALUES (?, ?, ?, ?, ?, ?, ?, ?)", rows)
                    con.commit()
                finally:
                    con.close()

                c = self.client()
                self.login_live(c)
                url = "/api/health-jobs?limit=999999999999999999&offset=-999&page=0&page_size=-1"
                hj = _json_ok(c.get(url), 200)
                self.assertEqual(len(hj["jobs"]), 100)
                self.assertEqual(hj["jobs"][0]["id"], 130)
                self.assertEqual(hj["jobs"][-1]["id"], 31)
                ids = [j["id"] for j in hj["jobs"]]
                self.assertEqual(ids, sorted(ids, reverse=True))
                self.assertEqual(hj["jobs_summary"]["total"], 130)
                self.assertEqual(hj["jobs_summary"]["ok"], 65)
                self.assertEqual(hj["jobs_summary"]["finding"], 65)
                self.assertEqual(hj["jobs_summary"]["failed"], 0)
                self.assertEqual(hj["jobs_summary"]["success_rate"], 100.0)
                self.assertEqual(hj["checks"], [])
                self.assertEqual(hj["counts"]["total"], 0)

                ov = _json_ok(c.get("/api/overview?limit=999999999999&page=-5"), 200)
                self.assertEqual(len(ov["topology"]["nodes"]), 7)
                self.assertEqual(ov["jobs_summary"]["total"], 130)
                self.assertEqual(ov["jobs_summary"]["success_rate"], 100.0)

                # Unauthenticated requests with extreme query params still fail closed 401.
                anon = self.client()
                self.assertEqual(anon.get(url).status_code, 401)
                self.assertEqual(anon.get("/api/overview?limit=999999").status_code, 401)

    def test_live_config_read_masking_validation_and_atomic_update_roundtrip(self):
        with tempfile.TemporaryDirectory(prefix="w11-live-cfg-") as td:
            original_env = (
                "FT_MV_DOMAIN=mv-w11.example.com\n"
                "FT_DAV_DOMAIN=dav-w11.example.com\n"
                "FT_PUBLIC_PORT=8443\n"
                "FT_PUBLIC_SCHEME=https\n"
                "FT_WEBDAV_READONLY_USER=media_reader\n"
                "FT_TRUSTED_PROXY_IP=192.0.2.10\n"
                f"FT_TMDB_API_KEY={FAKE_TMDB_KEY}\n"
                f"FT_LLM_API_KEY={FAKE_LLM_KEY}\n"
            )
            with self.live_env(td, env_content=original_env) as (root, env_path):
                c = self.client()
                self.login_live(c)
                cfg_resp = c.get("/api/config")
                cfg = _json_ok(cfg_resp, 200)
                self.assertEqual(cfg["source"], str(env_path))
                self.assertFalse(cfg["demo_mode"])
                self.assertEqual(
                    [g["id"] for g in cfg["groups"]],
                    ["gateway", "web_and_alerts", "extensions", "directories", "internal"],
                )
                flat = {it["key"]: it for g in cfg["groups"] for it in g["items"]}
                for key, item in flat.items():
                    self.assertTrue(item["label"] and item["label"] != key, key)
                    self.assertTrue(item["description"], key)
                tmdb = flat["FT_TMDB_API_KEY"]
                self.assertTrue(tmdb["is_secret"])
                self.assertTrue(tmdb["configured"])
                self.assertEqual(tmdb["value"], config_service.MASK_PLACEHOLDER)
                self.assertTrue(tmdb["hint"].endswith(FAKE_TMDB_KEY[-4:]))
                self.assertEqual(flat["FT_LLM_API_KEY"]["value"], config_service.MASK_PLACEHOLDER)
                self.assertNotIn(FAKE_TMDB_KEY, cfg_resp.text)
                self.assertNotIn(FAKE_LLM_KEY, cfg_resp.text)
                self.assertNotIn(FAKE_ADMIN_PASSWORD, cfg_resp.text)
                self.assertNotIn(FAKE_SESSION_SECRET, cfg_resp.text)

                invalid_updates = [
                    {"FT_MV_DOMAIN": "bad domain; drop"},
                    {"FT_MV_DOMAIN": "../../etc/passwd"},
                    {"FT_PUBLIC_PORT": "70000"},
                    {"FT_PUBLIC_PORT": "abc"},
                    {"FT_WEB_ADMIN_PASSWORD": "line\nbreak"},
                    {"FT_LLM_URL": "file:///etc/passwd"},
                    {"FT_TRUSTED_PROXY_IP": "not-an-ip"},
                    {"FT_UNKNOWN_W10_KEY": "1"},
                ]
                for updates in invalid_updates:
                    resp = c.put("/api/config", json={"updates": updates})
                    self.assert_clean_error(resp, 400)
                    self.assertIn("detail", resp.json())
                    self.assertEqual(env_path.read_text(encoding="utf-8"), original_env)

                upd_resp = c.put(
                    "/api/config",
                    json={
                        "updates": {
                            "FT_MV_DOMAIN": "mv-w11-updated.example.com",
                            "FT_PUBLIC_PORT": "9443",
                            "FT_TMDB_API_KEY": config_service.MASK_PLACEHOLDER,
                        }
                    },
                )
                upd = _json_ok(upd_resp, 200)
                self.assertEqual(set(upd["updated"]), {"FT_MV_DOMAIN", "FT_PUBLIC_PORT"})
                self.assertTrue(upd["gateway_render_recommended"])
                self.assertEqual(upd["mode"], "live")
                self.assertNotIn(FAKE_TMDB_KEY, upd_resp.text)
                self.assertNotIn(FAKE_ADMIN_PASSWORD, upd_resp.text)
                self.assertEqual(env_path.stat().st_mode & 0o777, 0o600)
                backup = root / ".env.bak"
                self.assertTrue(backup.is_file())
                self.assertEqual(backup.read_text(encoding="utf-8"), original_env)
                self.assertEqual(backup.stat().st_mode & 0o777, 0o600)
                text = env_path.read_text(encoding="utf-8")
                self.assertIn("FT_MV_DOMAIN=mv-w11-updated.example.com", text)
                self.assertIn("FT_PUBLIC_PORT=9443", text)
                self.assertIn(f"FT_TMDB_API_KEY={FAKE_TMDB_KEY}", text)
                self.assertEqual(list(root.glob(".env.tmp.*")), [])

                after = _json_ok(c.get("/api/config"), 200)
                flat_after = {it["key"]: it for g in after["groups"] for it in g["items"]}
                self.assertEqual(flat_after["FT_MV_DOMAIN"]["value"], "mv-w11-updated.example.com")
                self.assertEqual(flat_after["FT_PUBLIC_PORT"]["value"], "9443")
                self.assertEqual(flat_after["FT_TMDB_API_KEY"]["value"], config_service.MASK_PLACEHOLDER)

                sec_resp = c.put(
                    "/api/config",
                    json={"updates": {"FT_TMDB_API_KEY": FAKE_NEW_TMDB_KEY}},
                )
                sec = _json_ok(sec_resp, 200)
                self.assertEqual(sec["updated"], ["FT_TMDB_API_KEY"])
                self.assertNotIn(FAKE_NEW_TMDB_KEY, sec_resp.text)
                after_secret = c.get("/api/config")
                self.assertNotIn(FAKE_NEW_TMDB_KEY, after_secret.text)
                flat_secret = {
                    it["key"]: it for g in after_secret.json()["groups"] for it in g["items"]
                }
                self.assertEqual(flat_secret["FT_TMDB_API_KEY"]["value"], config_service.MASK_PLACEHOLDER)
                self.assertIn(f"FT_TMDB_API_KEY={FAKE_NEW_TMDB_KEY}", env_path.read_text(encoding="utf-8"))

    def test_live_readonly_search_roundtrip_offline_and_sanitized(self):
        with tempfile.TemporaryDirectory(prefix="w11-live-search-") as td:
            with self.live_env(td):
                c = self.client()
                self.login_live(c)
                payload_hit = {
                    "data": {
                        "merged_by_type": {
                            "mobile": [
                                {"note": f"候选一 Bearer {FAKE_BEARER}", "datetime": "2026-12-24"},
                                {"note": "候选二", "datetime": "2026-12-23"},
                            ]
                        }
                    }
                }
                payload_empty = {"data": {"merged_by_type": {"mobile": []}}}
                responses = [
                    FakeHttpResponse(payload_hit),
                    FakeHttpResponse(payload_empty),
                    ConnectionError("w11-secret-boom"),
                ]
                with mock.patch.object(
                    action_runner, "_open_no_redirect", side_effect=responses
                ) as opener:
                    hit = c.post(
                        "/api/actions/vod",
                        json={"action": "search", "title": "星海测试", "media_type": "tv"},
                    )
                    hit_body = _json_ok(hit, 200)
                    self.assertEqual(hit_body["rc"], 0)
                    self.assertEqual(hit_body["action"], "vod:search")
                    self.assertEqual(hit_body["action_label"], "搜索影片资源")
                    self.assertEqual(len(hit_body["matches"]), 2)
                    self.assertEqual(hit_body["matches"][0]["index"], 1)
                    self.assertNotIn(FAKE_BEARER, json.dumps(hit_body, ensure_ascii=False))
                    self.assertIn("[已隐藏敏感内容]", hit_body["matches"][0]["note"])
                    self.assertIn("星海测试", hit_body["stdout"])
                    self.assertIsNone(exit_codes.EMOJI_RE.search(json.dumps(hit_body, ensure_ascii=False)))

                    req = opener.call_args_list[0][0][0]
                    self.assertTrue(req.full_url.startswith("http://127.0.0.1:17080/api/search?"))
                    self.assertIn("cloud_types=mobile", req.full_url)
                    self.assertIn("kw=", req.full_url)

                    empty = c.post(
                        "/api/actions/vod",
                        json={"action": "search", "title": "无结果片名"},
                    )
                    empty_body = _json_ok(empty, 200)
                    self.assertEqual(empty_body["rc"], 2)
                    self.assertEqual(empty_body["exit_meta"]["en_label"], "FINDING")
                    self.assertEqual(empty_body["matches"], [])
                    self.assertIn("未命中", empty_body["stdout"])

                    failed = c.post(
                        "/api/actions/vod",
                        json={"action": "search", "title": "断网片名"},
                    )
                    failed_body = _json_ok(failed, 200)
                    self.assertEqual(failed_body["rc"], 1)
                    self.assertEqual(failed_body["exit_meta"]["en_label"], "ERROR")
                    self.assertNotIn("w11-secret-boom", failed.text)
                    self.assertNotIn("Traceback", failed.text)
                    self.assertIn("连接本地找片引擎失败", failed_body["stderr"])
                    self.assertEqual(opener.call_count, 3)

    def test_live_write_gate_fail_closed_without_password_but_readonly_endpoints_allowed(self):
        with tempfile.TemporaryDirectory(prefix="w11-live-ro-") as td:
            with self.live_env(td, password="") as (root, _env_path):
                c = self.client()
                sess = _json_ok(c.get("/api/auth/session"), 200)
                self.assertEqual(sess["mode"], "live")
                self.assertFalse(sess["password_configured"])
                self.assertFalse(sess["writes_enabled"])
                self.assertIsNone(sess["demo_hint"])

                login = c.post(
                    "/api/auth/login",
                    json={"username": "admin", "password": "anything-w11"},
                )
                self.assertEqual(login.status_code, 401)
                self.assert_clean_error(login, 401)
                self.assertIn("FT_WEB_ADMIN_PASSWORD", login.json()["detail"])
                auth.reset_login_rate_limiter()

                token = auth.create_session_token("admin")
                c.cookies.set(auth.COOKIE_NAME, token)
                self.assertTrue(_json_ok(c.get("/api/auth/session"), 200)["authenticated"])
                ro_sess = _json_ok(c.get("/api/auth/session"), 200)
                self.assertFalse(ro_sess["writes_enabled"])
                self.assertEqual(_json_ok(c.get("/api/overview"), 200)["mode"], "live")
                self.assertEqual(_json_ok(c.get("/api/media"), 200)["mode"], "live")
                self.assertEqual(_json_ok(c.get("/api/health-jobs"), 200)["mode"], "live")
                self.assertEqual(_json_ok(c.get("/api/config"), 200)["demo_mode"], False)

                blocked_mutations = [
                    ("PUT", "/api/config", {"updates": {"FT_MV_DOMAIN": "mv-w11.example.com"}}),
                    ("POST", "/api/actions/vod", {"action": "enqueue", "title": "星海测试"}),
                    ("POST", "/api/actions/vod", {"action": "delete", "title": "星海测试", "confirm": True}),
                    ("POST", "/api/actions/strm-publish", None),
                    ("POST", "/api/actions/relay", {"dry_run": False}),
                    ("POST", "/api/actions/pilot", {"enabled": True}),
                    ("POST", "/api/actions/render-nginx", None),
                ]
                for method, path, body in blocked_mutations:
                    resp = c.request(method, path, json=body) if body is not None else c.request(method, path)
                    self.assert_clean_error(resp, 403)
                    detail = resp.json()["detail"]
                    self.assertTrue(
                        "安全只读模式" in detail or "FT_WEB_ADMIN_PASSWORD" in detail,
                        detail,
                    )

                # Read-only search is still allowed without write permission.
                with mock.patch.object(
                    action_runner,
                    "_open_no_redirect",
                    return_value=FakeHttpResponse({"data": {"merged_by_type": {"mobile": []}}}),
                ):
                    search = c.post(
                        "/api/actions/vod",
                        json={"action": "search", "title": "只读检索测试"},
                    )
                    search_body = _json_ok(search, 200)
                    self.assertEqual(search_body["rc"], 2)

                demo_only = c.post("/api/demo/circuit-breaker", json={"enabled": True})
                self.assert_clean_error(demo_only, 404)
                self.assertIn("演示模式", demo_only.json()["detail"])
                self.assertEqual(_json_ok(c.get("/api/config"), 200)["demo_mode"], False)

    def test_live_host_only_actions_fail_closed_rc78_with_host_cli_guide(self):
        with tempfile.TemporaryDirectory(prefix="w11-live-hostonly-") as td:
            with self.live_env(td):
                c = self.client()
                self.login_live(c)
                cases = [
                    ("/api/actions/strm-publish", None, "ft_strm_publish.py"),
                    ("/api/actions/pilot", {"enabled": True}, "docker-compose.playback-pilot.yml"),
                    ("/api/actions/relay", {"dry_run": False}, "ft_relay_pipeline.py"),
                    ("/api/actions/vod", {"action": "enqueue", "title": "星海测试"}, "ft_feishu_vod.py"),
                    (
                        "/api/actions/vod",
                        {"action": "delete", "title": "星海测试", "confirm": True},
                        "ft_feishu_vod.py",
                    ),
                ]
                for path, body, needle in cases:
                    resp = c.post(path, json=body) if body is not None else c.post(path)
                    payload = _json_ok(resp, 200)
                    self.assertEqual(payload["rc"], 78, path)
                    self.assertEqual(payload["exit_meta"]["en_label"], "SAFETY_BLOCKED")
                    self.assertIn(needle, payload["stderr"], path)
                    self.assertIsNone(exit_codes.EMOJI_RE.search(json.dumps(payload, ensure_ascii=False)))
                    self.assertNotIn("Traceback", resp.text)

    def test_live_healthcheck_container_probe_offline_rc2_no_500(self):
        with tempfile.TemporaryDirectory(prefix="w11-live-hc-") as td:
            with self.live_env(td) as (root, _env_path):
                c = self.client()
                self.login_live(c)
                with mock.patch.object(
                    action_runner, "_open_no_redirect", side_effect=ConnectionError("offline-w11")
                ) as opener:
                    resp = c.post("/api/actions/healthcheck")
                    payload = _json_ok(resp, 200)
                self.assertEqual(payload["rc"], 2)
                self.assertEqual(payload["exit_meta"]["severity"], "amber")
                self.assertEqual(payload["action"], "healthcheck")
                self.assertIn("容器在线连通性检测完成：0/4", payload["stdout"])
                self.assertEqual(set(payload["probe_services"].keys()), {"casx", "openlist", "webdav", "pansou"})
                for probe in payload["probe_services"].values():
                    self.assertFalse(probe["ok"])
                    self.assertEqual(probe["status_code"], 0)
                self.assertEqual(opener.call_count, 4)
                saved = root / "_fill" / "web_live_probe.json"
                self.assertTrue(saved.is_file())
                doc = json.loads(saved.read_text(encoding="utf-8"))
                self.assertEqual(set(doc["services"].keys()), {"casx", "openlist", "webdav", "pansou"})
                self.assertNotIn("Traceback", resp.text)
                self.assertIsNone(exit_codes.EMOJI_RE.search(json.dumps(payload, ensure_ascii=False)))

    def test_live_sentinel_secrets_never_echoed_across_all_api_responses(self):
        with tempfile.TemporaryDirectory(prefix="w11-live-leak-") as td:
            env_content = (
                "FT_MV_DOMAIN=mv-w11.example.com\n"
                "FT_DAV_DOMAIN=dav-w11.example.com\n"
                "FT_PUBLIC_PORT=8443\n"
                "FT_PUBLIC_SCHEME=https\n"
                "FT_WEBDAV_READONLY_USER=media_reader\n"
                "FT_TRUSTED_PROXY_IP=192.0.2.10\n"
                f"FT_TMDB_API_KEY={FAKE_TMDB_KEY}\n"
                f"FT_LLM_API_KEY={FAKE_LLM_KEY}\n"
            )
            with self.live_env(td, env_content=env_content) as (root, _env_path):
                fill = root / "_fill"
                now = time.time()
                base_checks = demo_provider._demo_53_checks()
                results = []
                for idx, chk in enumerate(base_checks, 1):
                    verdict = chk["verdict"]
                    detail = chk["detail"]
                    if idx == 1:
                        verdict = f"Bearer {FAKE_BEARER} {FAKE_SK_KEY}"
                    if idx == 2:
                        detail = f"{FAKE_CDN_URL} Bearer {FAKE_BEARER}"
                    results.append(
                        {
                            "check_id": chk["id"],
                            "item": chk["item"],
                            "level": "ok",
                            "tier": "OK",
                            "verdict": verdict,
                            "detail": detail,
                        }
                    )
                _write_json(fill / "nas_alert_state.json", {"ts": now - 5, "results": results})
                _write_json(
                    fill / "personal_feishu_outbox.json",
                    {
                        "items": [
                            {
                                "id": "evt-leak",
                                "tier": "P2",
                                "title": f"泄漏检查 Bearer {FAKE_BEARER} {FAKE_CDN_URL}",
                                "created_at": now - 20,
                                "acked": False,
                            }
                        ]
                    },
                )
                _write_json(
                    fill / "relay_ledger.json",
                    {
                        "jobs": {
                            "job-leak": {
                                "job_id": "job-leak",
                                "title": f"剧集 Bearer {FAKE_BEARER}",
                                "state": "UPLOADING",
                                "media_type": "tv",
                                "estimated_bytes": 1024 ** 3,
                            }
                        }
                    },
                )
                db_path = fill / "jobs.db"
                con = sqlite3.connect(str(db_path))
                try:
                    con.execute(
                        "CREATE TABLE runs (id INTEGER PRIMARY KEY, name TEXT, started_at REAL, "
                        "ended_at REAL, rc INTEGER, status TEXT, seconds REAL, err_tail TEXT)"
                    )
                    con.execute(
                        "INSERT INTO runs VALUES (1, 'p0_probe', ?, ?, 2, 'finding', 1.0, ?)",
                        (
                            now - 60,
                            now - 50,
                            f"err Bearer {FAKE_BEARER} {FAKE_CDN_URL} {FAKE_SK_KEY} \U0001F680",
                        ),
                    )
                    con.commit()
                finally:
                    con.close()

                c = self.client()
                responses = []
                login = c.post(
                    "/api/auth/login",
                    json={"username": "admin", "password": FAKE_ADMIN_PASSWORD},
                )
                responses.append(login)
                self.assertEqual(login.status_code, 200)
                responses.append(
                    c.post("/api/auth/login", json={"username": "admin", "password": "wrong-leak"})
                )
                responses.append(c.get("/api/health"))
                responses.append(c.get("/api/auth/session"))
                responses.append(c.get("/api/overview"))
                responses.append(c.get("/api/media"))
                responses.append(c.get("/api/health-jobs"))
                responses.append(c.get("/api/config"))
                with mock.patch.object(
                    action_runner,
                    "_open_no_redirect",
                    return_value=FakeHttpResponse(
                        {
                            "data": {
                                "merged_by_type": {
                                    "mobile": [
                                        {"note": f"候选 Bearer {FAKE_BEARER} {FAKE_CDN_URL}", "datetime": "2026-12-24"}
                                    ]
                                }
                            }
                        }
                    ),
                ):
                    responses.append(
                        c.post("/api/actions/vod", json={"action": "search", "title": "泄漏检查"})
                    )
                responses.append(c.post("/api/actions/relay", json={"dry_run": False}))
                responses.append(c.post("/api/actions/strm-publish"))
                responses.append(c.post("/api/actions/pilot", json={"enabled": True}))
                responses.append(
                    c.post("/api/actions/vod", json={"action": "enqueue", "title": "泄漏检查"})
                )
                responses.append(
                    c.post(
                        "/api/actions/vod",
                        json={"action": "delete", "title": "泄漏检查", "confirm": True},
                    )
                )
                responses.append(c.post("/api/demo/circuit-breaker", json={"enabled": True}))
                cfg_put = c.put(
                    "/api/config", json={"updates": {"FT_TMDB_API_KEY": FAKE_NEW_TMDB_KEY}}
                )
                responses.append(cfg_put)
                self.assertEqual(cfg_put.status_code, 200)
                responses.append(c.get("/api/config"))
                responses.append(c.post("/api/auth/logout"))

                blob_parts = []
                for resp in responses:
                    self.assertLess(resp.status_code, 500, resp.request.url)
                    self.assertNotIn("Traceback", resp.text)
                    for sentinel in (
                        FAKE_ADMIN_PASSWORD,
                        FAKE_SESSION_SECRET,
                        FAKE_TMDB_KEY,
                        FAKE_LLM_KEY,
                        FAKE_NEW_TMDB_KEY,
                        FAKE_BEARER,
                        FAKE_CDN_URL,
                        FAKE_SK_KEY,
                    ):
                        self.assertNotIn(
                            sentinel,
                            resp.text,
                            f"{resp.request.method} {resp.request.url} leaked sentinel",
                        )
                    blob_parts.append(resp.text)
                    blob_parts.extend(str(v) for v in resp.headers.values())
                blob = "\n".join(blob_parts)
                for sentinel in (
                    FAKE_ADMIN_PASSWORD,
                    FAKE_SESSION_SECRET,
                    FAKE_TMDB_KEY,
                    FAKE_LLM_KEY,
                    FAKE_NEW_TMDB_KEY,
                    FAKE_BEARER,
                    FAKE_CDN_URL,
                    FAKE_SK_KEY,
                ):
                    self.assertNotIn(sentinel, blob)
                self.assertNotIn("cmecloud.cn", blob)

    def test_path_traversal_dotfile_and_unknown_api_fail_closed(self):
        with self.demo_env():
            c = self.client()
            self.login_demo(c)
            source_markers = (
                "FastAPI server for CMCC",
                "def api_auth_login",
                "import errno",
                "root:x:0:0",
                "FT_WEB_ADMIN_PASSWORD=",
                "from fastapi import",
            )
            traversal_paths = [
                "/../web/backend/main.py",
                "/%2e%2e/web/backend/main.py",
                "/..%2f..%2fetc%2fpasswd",
                "/assets/..%2f..%2fweb/backend/main.py",
                "/assets/%2e%2e/%2e%2e/web/backend/main.py",
                "/.env",
                "/web/backend/main.py",
                "/web/backend/auth.py",
                "/web/frontend/package.json",
                "/api/../web/backend/main.py",
            ]
            for path in traversal_paths:
                resp = c.get(path)
                self.assertNotEqual(resp.status_code, 500, path)
                for marker in source_markers:
                    self.assertNotIn(marker, resp.text, f"{path} leaked {marker}")
                if resp.status_code == 200:
                    self.assertIn("text/html", resp.headers.get("content-type", ""), path)
                    self.assertIn('id="root"', resp.text, path)

            api_traversal_paths = [
                "/api/..%2fweb%2fbackend%2fmain.py",
                "/api/%2e%2e/health",
                "/api/unknown-w11-route",
            ]
            for path in api_traversal_paths:
                resp = c.get(path)
                self.assert_clean_error(resp, 404)
                self.assertEqual(resp.json()["detail"], "API endpoint not found", path)

    def test_static_method_and_api_404_boundaries(self):
        with self.demo_env():
            c = self.client()
            self.login_demo(c)
            for path in ("/api", "/api/", "/api/unknown-method-test"):
                resp = c.get(path)
                self.assert_clean_error(resp, 404)
                self.assertEqual(resp.json()["detail"], "API endpoint not found")

            method_not_allowed = c.post("/api/overview")
            self.assert_clean_error(method_not_allowed, 405)
            self.assertEqual(method_not_allowed.headers.get("allow"), "GET")
            self.assertEqual(c.delete("/api/health").status_code, 405)

            missing_asset = c.get("/assets/w11-missing-asset-xyz.js")
            self.assertEqual(missing_asset.status_code, 404)
            self.assertIn("application/json", missing_asset.headers.get("content-type", ""))
            self.assertNotIn('id="root"', missing_asset.text)

            spa = c.get("/some/deep/spa/route")
            self.assertEqual(spa.status_code, 200)
            self.assertIn("text/html", spa.headers.get("content-type", ""))
            self.assertIn('id="root"', spa.text)


if __name__ == "__main__":
    unittest.main()
