#!/usr/bin/env python3
"""Unit and API integration tests for the native CMCC Cloud Theater Web Console."""
from __future__ import annotations

import json
import os
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from web.backend import action_runner, config_service, demo_provider, exit_codes  # noqa: E402

try:
    from fastapi.testclient import TestClient
    from web.backend.main import app as web_app

    HAS_FASTAPI = True
except Exception:
    HAS_FASTAPI = False
    TestClient = None  # type: ignore[assignment]
    web_app = None  # type: ignore[assignment]


class TestWebConsoleCore(unittest.TestCase):
    def test_six_exit_codes_and_sanitization(self):
        expected_labels = {
            0: "执行成功",
            1: "运行出错",
            2: "查出待处理项",
            75: "系统正忙，稍后再试",
            78: "当前为只读保护模式",
            124: "运行超时已取消",
        }
        for code, expected_label in expected_labels.items():
            meta = exit_codes.describe_exit_code(code)
            self.assertEqual(meta["rc"], code)
            self.assertEqual(meta["label"], expected_label)
            self.assertIn(meta["severity"], {"emerald", "amber", "crimson"})
            self.assertFalse(exit_codes.EMOJI_RE.search(meta["label"]))

        unknown = exit_codes.describe_exit_code(42)
        self.assertEqual(unknown["rc"], 42)
        self.assertEqual(unknown["en_label"], "EXIT_42")

        # Verify Emoji stripping and secret redaction without embedding literal tokens
        fake_bearer = "Bearer " + ("A" * 24)
        fake_cdn = "https://cdn.cmecloud.cn/media/video.mkv?Expires=1799999999&Signature=deadbeef"
        raw = f"\U0001F680 Status OK {fake_bearer} {fake_cdn} \u2705"
        cleaned = exit_codes.sanitize_text(raw)
        self.assertNotIn("A" * 20, cleaned)
        self.assertNotIn("cmecloud.cn", cleaned)
        self.assertFalse(exit_codes.EMOJI_RE.search(cleaned))
        self.assertIn("[已隐藏敏感内容]", cleaned)

    def test_demo_provider_contract_53_checks_and_zero_emoji(self):
        demo_provider.reset_demo_state()
        overview = demo_provider.get_demo_overview()
        media = demo_provider.get_demo_media_pipeline()
        hj = demo_provider.get_demo_health_and_jobs()

        # Exactly 53 healthcheck items across the 4 contract categories matching real ft_healthcheck.py output
        self.assertEqual(hj["counts"]["total"], 53)
        self.assertEqual(len(hj["checks"]), 53)
        self.assertEqual({c["category"] for c in hj["checks"]}, {"core", "library", "ops", "platform"})

        # All 6 exit codes represented in demo job ledger
        job_rcs = {j["rc"] for j in hj["jobs"]}
        for code in (0, 1, 2, 75, 78, 124):
            self.assertIn(code, job_rcs, f"Exit code {code} missing from demo job ledger")

        # 8 curated cinema items for the 2:3 poster wall
        self.assertGreaterEqual(len(media["media_items"]), 8)

        # Zero Unicode Emojis across the entire serialized demo payload
        blob = json.dumps({"overview": overview, "media": media, "hj": hj}, ensure_ascii=False)
        self.assertIsNone(exit_codes.EMOJI_RE.search(blob), "Emoji found in demo provider payload")

        # Toggle circuit breaker on and off
        self.assertTrue(demo_provider.toggle_demo_circuit_breaker(True))
        paused = demo_provider.get_demo_overview()["strm_publish_paused"]
        self.assertIsNotNone(paused)
        self.assertTrue(paused["paused"])
        self.assertFalse(demo_provider.toggle_demo_circuit_breaker(False))
        self.assertIsNone(demo_provider.get_demo_overview()["strm_publish_paused"])

    def test_config_service_masking_and_allowlist(self):
        config_service.reset_demo_overrides()
        cfg = config_service.get_grouped_config(demo_mode=True)
        all_items = {it["key"]: it for grp in cfg["groups"] for it in grp["items"]}

        # Ensure FT_WEB_* keys from .env.example are present
        for key in (
            "FT_WEB_PORT",
            "FT_WEB_ADMIN_USER",
            "FT_WEB_ADMIN_PASSWORD",
            "FT_WEB_SESSION_SECRET",
            "FT_WEB_DEMO_MODE",
        ):
            self.assertIn(key, all_items, f"Missing {key} in grouped config")

        # Ensure every config item carries a plain-Chinese label and one-sentence explanation
        for key, item in all_items.items():
            self.assertTrue(item.get("label") and item["label"] != key, f"Missing plain-Chinese label for {key}")
            self.assertTrue(item.get("description"), f"Missing explanation for {key}")

        # Secret fields must NEVER return plaintext values
        secret_item = all_items["FT_TMDB_API_KEY"]
        self.assertTrue(secret_item["is_secret"])
        self.assertEqual(secret_item["value"], config_service.MASK_PLACEHOLDER)
        self.assertTrue(secret_item["configured"])

        # Verify Docker hygiene (.dockerignore + Dockerfile PYTHONPATH)
        self.assertTrue((REPO_ROOT / ".dockerignore").is_file())
        dockerfile = (REPO_ROOT / "docker" / "web" / "Dockerfile").read_text(encoding="utf-8")
        self.assertIn("PYTHONPATH=/app", dockerfile)
        self.assertIn("python3 -m uvicorn", dockerfile)

        with self.assertRaises(ValueError):
            config_service.update_config({"FT_UNEXPECTED_INJECTED_KEY": "bad"}, demo_mode=True)

    def test_readonly_state_dir_blocks_writer_lock_with_rc_78(self):
        with tempfile.TemporaryDirectory() as td:
            ro_dir = pathlib.Path(td) / "_fill"
            ro_dir.mkdir(mode=0o555)
            try:
                with mock.patch("web.backend.action_runner.ft_env.state_dir", return_value=str(ro_dir)):
                    res = action_runner._run_allowlisted([sys.executable, "-c", "print('hi')"], needs_writer_lock=True)
                self.assertEqual(res["rc"], 78)
                self.assertEqual(res["exit_meta"]["en_label"], "SAFETY_BLOCKED")
            finally:
                ro_dir.chmod(0o755)


@unittest.skipUnless(HAS_FASTAPI, "FastAPI/httpx installed only in .venv runtime")
class TestWebConsoleAPI(unittest.TestCase):
    def setUp(self):
        from web.backend import auth as _auth

        _auth.reset_login_rate_limiter()
        demo_provider.reset_demo_state()
        config_service.reset_demo_overrides()
        self._env_patch = mock.patch.dict(
            os.environ,
            {
                "FT_WEB_DEMO_MODE": "true",
                "FT_WEB_ADMIN_USER": "admin",
                "FT_WEB_ADMIN_PASSWORD": "",
                "FT_WEB_SESSION_SECRET": "unit-test-ephemeral-signing-key-2026",
            },
            clear=False,
        )
        self._env_patch.start()
        self.client = TestClient(web_app)

    def tearDown(self):
        self._env_patch.stop()

    def _login_demo(self) -> None:
        resp = self.client.post(
            "/api/auth/login",
            json={"username": "admin", "password": "demo-preview-2026"},
        )
        self.assertEqual(resp.status_code, 200)
        set_cookie = resp.headers.get("set-cookie", "")
        self.assertIn("ft_web_session=", set_cookie)
        self.assertIn("httponly", set_cookie.lower())

    def test_health_open_and_api_requires_auth(self):
        r = self.client.get("/api/health")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["status"], "ok")
        self.assertEqual(r.json()["mode"], "demo")

        for ep in ("/api/overview", "/api/media", "/api/health-jobs", "/api/config"):
            unauth = self.client.get(ep)
            self.assertEqual(unauth.status_code, 401, f"{ep} should reject unauthenticated requests")

        bad = self.client.post("/api/auth/login", json={"username": "admin", "password": "wrong"})
        self.assertEqual(bad.status_code, 401)

    def test_demo_authenticated_flows_and_controlled_actions(self):
        self._login_demo()

        ov = self.client.get("/api/overview")
        self.assertEqual(ov.status_code, 200)
        self.assertEqual(ov.json()["mode"], "demo")
        self.assertEqual(len(ov.json()["topology"]["nodes"]), 7)

        media = self.client.get("/api/media")
        self.assertEqual(media.status_code, 200)
        self.assertGreaterEqual(len(media.json()["media_items"]), 8)

        # Enqueue VOD item
        vod_ok = self.client.post(
            "/api/actions/vod",
            json={"action": "enqueue", "title": "星海纪元 2026", "media_type": "movie", "priority": "high"},
        )
        self.assertEqual(vod_ok.status_code, 200)
        self.assertEqual(vod_ok.json()["rc"], 0)

        # Destructive delete confirm must be blocked with rc=78
        vod_del = self.client.post(
            "/api/actions/vod",
            json={"action": "delete", "title": "任意片名", "confirm": True},
        )
        self.assertEqual(vod_del.status_code, 200)
        self.assertEqual(vod_del.json()["rc"], 78)

        # Healthcheck action returns rc=2 (amber finding, NOT 500 error)
        hc = self.client.post("/api/actions/healthcheck")
        self.assertEqual(hc.status_code, 200)
        self.assertEqual(hc.json()["rc"], 2)
        self.assertEqual(hc.json()["exit_meta"]["severity"], "amber")

        # Render Nginx templates validates cleanly without unresolved tokens
        ng = self.client.post("/api/actions/render-nginx")
        self.assertEqual(ng.status_code, 200)
        self.assertEqual(ng.json()["rc"], 0)
        self.assertTrue(ng.json()["validation"]["syntax_ok"])
        self.assertFalse(ng.json()["validation"]["unresolved_tokens"])

        # Update config preserves masked secrets and never echoes raw secrets back
        upd = self.client.put(
            "/api/config",
            json={
                "updates": {
                    "FT_MV_DOMAIN": "mv-demo.example.com",
                    "FT_TMDB_API_KEY": config_service.MASK_PLACEHOLDER,
                }
            },
        )
        self.assertEqual(upd.status_code, 200)
        self.assertEqual(upd.json()["updated"], ["FT_MV_DOMAIN"])
        cfg_after = self.client.get("/api/config").json()
        flat = {it["key"]: it for grp in cfg_after["groups"] for it in grp["items"]}
        self.assertEqual(flat["FT_MV_DOMAIN"]["value"], "mv-demo.example.com")
        self.assertEqual(flat["FT_TMDB_API_KEY"]["value"], config_service.MASK_PLACEHOLDER)

    def test_live_mode_without_password_blocks_writes_fail_closed(self):
        from web.backend import auth

        auth.reset_login_rate_limiter()
        with mock.patch.dict(
            os.environ,
            {
                "FT_WEB_DEMO_MODE": "false",
                "FT_WEB_ADMIN_PASSWORD": "",
            },
            clear=False,
        ):
            live_client = TestClient(web_app)
            sess = live_client.get("/api/auth/session")
            self.assertEqual(sess.status_code, 200)
            self.assertEqual(sess.json()["mode"], "live")
            self.assertFalse(sess.json()["writes_enabled"])

            # Login must fail closed with 401 + clear guidance when password unset in LIVE mode
            login_resp = live_client.post("/api/auth/login", json={"username": "admin", "password": "anything"})
            self.assertEqual(login_resp.status_code, 401)
            self.assertIn("FT_WEB_ADMIN_PASSWORD", login_resp.json()["detail"])

            # Even with a valid session cookie, mutating endpoints must fail closed with 403
            from web.backend import auth

            token = auth.create_session_token("admin")
            live_client.cookies.set(auth.COOKIE_NAME, token)
            write_resp = live_client.post("/api/actions/strm-publish")
            self.assertEqual(write_resp.status_code, 403)
            self.assertIn("FT_WEB_ADMIN_PASSWORD", write_resp.json()["detail"])

    def test_spa_single_port_serves_built_frontend(self):
        idx = self.client.get("/")
        self.assertEqual(idx.status_code, 200)
        self.assertIn("text/html", idx.headers.get("content-type", ""))
        self.assertIn("id=\"root\"", idx.text)


if __name__ == "__main__":
    unittest.main()
