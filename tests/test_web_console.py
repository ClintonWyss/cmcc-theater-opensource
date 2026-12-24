#!/usr/bin/env python3
"""Unit and API integration tests for the native CMCC Cloud Theater Web Console."""
from __future__ import annotations

import json
import os
import pathlib
import re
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


FRONTEND_SRC = REPO_ROOT / "web" / "frontend" / "src"
FEATURE_MAP_PATH = REPO_ROOT / "FEATURE_MAP.md"
EMOJI_STRICT_RE = re.compile(
    "[\U0001F000-\U0001FAFF\u2600-\u27BF\u2300-\u23FF\u2B00-\u2BFF\u20E3\uFE0F\u200D]"
)

_DYNAMIC_TESTID_DECLS = {
    "nav-media": ("nav-${item.id}", "media"),
    "nav-health": ("nav-${item.id}", "health"),
    "nav-config": ("nav-${item.id}", "config"),
    "health-group-core": ("health-group-${dom.id}", "core"),
    "health-group-library": ("health-group-${dom.id}", "library"),
    "health-group-ops": ("health-group-${dom.id}", "ops"),
    "health-group-platform": ("health-group-${dom.id}", "platform"),
    "health-filter-all": ("health-filter-${id}", "all"),
    "health-filter-warn": ("health-filter-${id}", "warn"),
    "config-tab-gateway": ("config-tab-${grp.id}", "gateway"),
    "config-tab-extensions": ("config-tab-${grp.id}", "extensions"),
    "cfg-input-FT_TMDB_API_KEY": ("cfg-input-${item.key}", "FT_TMDB_API_KEY"),
    "job-row-*": ("job-row-${job.id}", None),
    "media-filter-*": ("media-filter-${f.id}", None),
}


def _frontend_source_files() -> list[pathlib.Path]:
    files: list[pathlib.Path] = []
    for pattern in ("*.ts", "*.tsx", "*.css"):
        files.extend(sorted(FRONTEND_SRC.rglob(pattern)))
    return files


def _feature_map_selectors() -> set[str]:
    text = FEATURE_MAP_PATH.read_text(encoding="utf-8")
    section = text.split("## 1.", 1)[1].split("## 2.", 1)[0]
    tokens: set[str] = set()
    for line in section.splitlines():
        if not line.strip().startswith("|"):
            continue
        cols = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cols) < 5 or "View / Flow" in cols[0] or "Entry Component" in cols[1]:
            continue
        if set(cols[0]) <= {"-", ":", " "}:
            continue
        for col in (cols[2], cols[3]):
            for tok in re.findall(r"`([^`]+)`", col):
                if tok in {"overview", "mv_endpoint", "dav_endpoint", "data-testid"}:
                    continue
                if re.fullmatch(r"[a-z][a-z0-9-]*(?:\*)?", tok):
                    tokens.add(tok)
    return tokens


def _extract_async_handler(src: str, name: str) -> str:
    match = re.search(rf"const {re.escape(name)} = async[\s\S]*?\n  \}};", src)
    if not match:
        raise AssertionError(f"Could not locate async handler {name}")
    return match.group(0)


class TestFrontendStaticContract(unittest.TestCase):
    def test_feature_map_testids_complete_and_unique(self):
        selectors = _feature_map_selectors()
        self.assertGreaterEqual(len(selectors), 30, f"Unexpectedly few selectors parsed: {sorted(selectors)}")
        src_text = "\n".join(p.read_text(encoding="utf-8") for p in _frontend_source_files())
        missing = []
        duplicated = []
        for token in sorted(selectors):
            if token in _DYNAMIC_TESTID_DECLS:
                decl, _anchor = _DYNAMIC_TESTID_DECLS[token]
                needle = "data-testid={`" + decl + "`}"
            else:
                needle = f'data-testid="{token}"'
            count = src_text.count(needle)
            if count == 0:
                missing.append(token)
            elif count > 1:
                duplicated.append(f"{token} x{count}")
        self.assertEqual(missing, [], f"FEATURE_MAP testids missing from frontend source: {missing}")
        self.assertEqual(duplicated, [], f"Duplicate data-testid declarations: {duplicated}")
        literal_decls = re.findall(r'data-testid="([^"]+)"', src_text)
        self.assertEqual(len(literal_decls), len(set(literal_decls)), "Duplicate literal data-testid values")

    def test_frontend_src_zero_emoji_strict(self):
        targets = _frontend_source_files() + [
            REPO_ROOT / "web" / "frontend" / "index.html",
            REPO_ROOT / "web" / "e2e" / "verify_and_capture.py",
        ]
        actual_hits: list[str] = []
        escape_hits: list[str] = []
        for path in targets:
            text = path.read_text(encoding="utf-8")
            for match in EMOJI_STRICT_RE.finditer(text):
                line = text.count("\n", 0, match.start()) + 1
                actual_hits.append(f"{path.relative_to(REPO_ROOT)}:{line}:U+{ord(match.group(0)):04X}")
            if path.suffix in {".ts", ".tsx", ".css"} or path.name == "index.html":
                for match in re.finditer(r"\\u(?:20[eE]3|[fF][eE]0[fF]|200[dD]|2600|27[fF][fF])", text):
                    line = text.count("\n", 0, match.start()) + 1
                    escape_hits.append(f"{path.relative_to(REPO_ROOT)}:{line}")
        self.assertEqual(actual_hits, [], f"Forbidden Emoji characters found: {actual_hits}")
        self.assertEqual(escape_hits, [], f"Forbidden Emoji escape sequences found: {escape_hits}")

    def test_frontend_no_dangerous_html_or_console_logging(self):
        src_text = "\n".join(p.read_text(encoding="utf-8") for p in _frontend_source_files())
        for pattern in (
            "dangerouslySetInnerHTML",
            "innerHTML",
            "outerHTML",
            "document.write",
            "eval(",
            "new Function(",
            "window.open(",
        ):
            self.assertNotIn(pattern, src_text, f"Dangerous frontend pattern present: {pattern}")
        self.assertIsNone(
            re.search(r"console\.(?:log|error|warn|info|debug)\s*\(", src_text),
            "Frontend must not write to console",
        )

    def test_frontend_secret_masking_contract(self):
        login = (FRONTEND_SRC / "components" / "LoginView.tsx").read_text(encoding="utf-8")
        self.assertIn('data-testid="login-password"', login)
        self.assertRegex(login, r'data-testid="login-password"[\s\S]{0,160}?type="password"')
        self.assertIn("session.demo_hint &&", login)
        cfg = (FRONTEND_SRC / "pages" / "ConfigGatewayPage.tsx").read_text(encoding="utf-8")
        self.assertIn('type={item.is_secret ? "password" : "text"}', cfg)
        self.assertIn('value={draft[item.key] ?? ""}', cfg)
        self.assertNotIn(">{item.value}", cfg)
        self.assertNotIn("demo-preview-2026", login + cfg)

    def test_frontend_async_handlers_catch_rejections(self):
        app_src = (FRONTEND_SRC / "App.tsx").read_text(encoding="utf-8")
        for name in (
            "handleLogout",
            "handleRunHealthcheck",
            "handleVodSearch",
            "handleRelayStatusCheck",
            "handleSaveConfig",
            "handleRenderNginx",
            "handleToggleDemoBreaker",
        ):
            block = _extract_async_handler(app_src, name)
            self.assertIn("catch", block, f"{name} must catch rejected promises")
        self.assertRegex(app_src, r"api\s*\.\s*getSession\(\)[\s\S]{0,600}?\.catch\(")
        self.assertIn("bootError", app_src)
        cfg = (FRONTEND_SRC / "pages" / "ConfigGatewayPage.tsx").read_text(encoding="utf-8")
        for name in ("handleSave", "handleRender"):
            self.assertIn("catch", _extract_async_handler(cfg, name), f"{name} must catch rejected promises")
        media = (FRONTEND_SRC / "pages" / "MediaPipelinePage.tsx").read_text(encoding="utf-8")
        self.assertIn("catch", _extract_async_handler(media, "submitSearch"))

    def test_frontend_empty_and_loading_states_present(self):
        src_text = "\n".join(p.read_text(encoding="utf-8") for p in _frontend_source_files())
        for token in (
            'data-testid="poster-wall-empty"',
            "正在加载当前页面数据...",
            "当前页面暂无数据",
            "当前暂无历史运行记录",
            "暂无线路检测明细",
            "当前没有可展示的配置项",
            "当前筛选条件下暂无影片记录",
            "当前暂无排队或进行中的中转同步任务",
            "近期没有异常提醒",
        ):
            self.assertIn(token, src_text, f"Missing empty/loading state token: {token}")

    def test_frontend_honest_unknown_loading_states(self):
        topbar = (FRONTEND_SRC / "components" / "TopBar.tsx").read_text(encoding="utf-8")
        self.assertNotIn("overview ? overview.system_online : true", topbar)
        self.assertNotIn("overview?.p0_probe.ok ?? true", topbar)
        self.assertIn("状态加载中", topbar)
        self.assertIn("待检测", topbar)
        overview = (FRONTEND_SRC / "pages" / "OverviewPage.tsx").read_text(encoding="utf-8")
        self.assertIn('data.backup.last_export_at > 0 ? "ok" : "warn"', overview)
        self.assertIn("data.content_audit.audited_total === 0", overview)
        self.assertIn("data.p0_probe.checked_at > 0", overview)
        self.assertIn("已暂停保护", overview)

    def test_frontend_live_filter_tabs_have_no_ghost_tabs(self):
        media = (FRONTEND_SRC / "pages" / "MediaPipelinePage.tsx").read_text(encoding="utf-8")
        self.assertIn('data.mode === "live"', media)
        self.assertIn("available.filter((st) => data.media_items.some((m) => m.status === st))", media)

    def test_frontend_nav_domain_and_config_anchors(self):
        sidebar = (FRONTEND_SRC / "components" / "Sidebar.tsx").read_text(encoding="utf-8")
        for nav_id in ("overview", "media", "health", "config"):
            self.assertIn(f'id: "{nav_id}"', sidebar)
        health = (FRONTEND_SRC / "pages" / "HealthJobsPage.tsx").read_text(encoding="utf-8")
        for domain in ("core", "library", "ops", "platform"):
            self.assertIn(f'id: "{domain}"', health)
        self.assertIn("系统 53 项体检", health)
        config_backend = (REPO_ROOT / "web" / "backend" / "config_service.py").read_text(encoding="utf-8")
        for gid in ("gateway", "extensions"):
            self.assertIn(f'"{gid}"', config_backend)
        self.assertIn('"FT_TMDB_API_KEY"', config_backend)

    def test_frontend_index_html_contract(self):
        html = (REPO_ROOT / "web" / "frontend" / "index.html").read_text(encoding="utf-8")
        self.assertIn('lang="zh-CN"', html)
        self.assertIn('id="root"', html)
        self.assertIn("/src/main.tsx", html)
        self.assertIsNone(EMOJI_STRICT_RE.search(html))

    def test_frontend_no_hardcoded_secrets_or_private_paths(self):
        targets = _frontend_source_files() + [
            REPO_ROOT / "web" / "frontend" / "index.html",
            REPO_ROOT / "web" / "e2e" / "verify_and_capture.py",
        ]
        secret_re = re.compile(
            r"(gh" + r"p_[A-Za-z0-9]{20,}|github_" + r"pat_[A-Za-z0-9_]{20,}|sk" + r"-[A-Za-z0-9]{20,}|"
            r"AK" + r"IA[0-9A-Z]{16}|-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----|"
            r"open\.feishu\.cn/open-apis/bot/v2/hook/[A-Za-z0-9-]+|"
            r"api\.telegram\.org/bot\d+:[A-Za-z0-9_-]+)"
        )
        private_re = re.compile(r"/Us" + r"ers/[A-Za-z0-9._-]+/|/vol" + r"1/1000")
        hits: list[str] = []
        for path in targets:
            text = path.read_text(encoding="utf-8")
            for idx, line in enumerate(text.splitlines(), 1):
                if secret_re.search(line) or private_re.search(line):
                    hits.append(f"{path.relative_to(REPO_ROOT)}:{idx}")
        self.assertEqual(hits, [], f"Secret/private path pattern in frontend: {hits}")
        src_text = "\n".join(p.read_text(encoding="utf-8") for p in _frontend_source_files())
        self.assertNotIn("demo-preview-2026", src_text)

    def test_frontend_api_client_error_detail_handling(self):
        api_src = (FRONTEND_SRC / "api.ts").read_text(encoding="utf-8")
        self.assertIn("提交的参数格式不正确，请检查后重试", api_src)
        self.assertIn("请求失败（HTTP ${res.status}）", api_src)
        self.assertIn("Array.isArray(raw)", api_src)
        self.assertIn("err.status = res.status", api_src)


@unittest.skipUnless(HAS_FASTAPI, "FastAPI/httpx installed only in .venv runtime")
class TestWebConsoleBoundaryHardening(unittest.TestCase):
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
        from web.backend import auth as _auth

        _auth.reset_login_rate_limiter()
        demo_provider.reset_demo_state()
        config_service.reset_demo_overrides()

    def _login_demo(self) -> None:
        resp = self.client.post(
            "/api/auth/login",
            json={"username": "admin", "password": "demo-preview-2026"},
        )
        self.assertEqual(resp.status_code, 200)

    def test_spa_fallback_does_not_leak_api_404_or_source(self):
        for path in ("/api", "/api/", "/api/unknown-route"):
            resp = self.client.get(path)
            self.assertEqual(resp.status_code, 404, path)
            self.assertIn("application/json", resp.headers.get("content-type", ""))
            self.assertEqual(resp.json()["detail"], "API endpoint not found")
            self.assertNotIn('id="root"', resp.text)
        for path in ("/dashboard/media/42", "/web/backend/main.py", "/.env", "/%2e%2e/web/backend/main.py"):
            resp = self.client.get(path)
            self.assertEqual(resp.status_code, 200, path)
            self.assertIn("text/html", resp.headers.get("content-type", ""))
            self.assertIn('id="root"', resp.text)
            self.assertNotIn("FastAPI server for CMCC", resp.text)
            self.assertNotIn("FT_WEB_ADMIN_PASSWORD=", resp.text)

    def test_security_cookie_headers_and_static_asset_404(self):
        resp = self.client.post(
            "/api/auth/login",
            json={"username": "admin", "password": "demo-preview-2026"},
        )
        self.assertEqual(resp.status_code, 200)
        set_cookie = resp.headers.get("set-cookie", "")
        self.assertIn("ft_web_session=", set_cookie)
        self.assertIn("HttpOnly", set_cookie)
        self.assertIn("SameSite=lax", set_cookie)
        self.assertIn("Path=/", set_cookie)
        self.assertIn("Max-Age=43200", set_cookie)
        self.assertNotIn("demo-preview-2026", resp.text)
        cookie_value = set_cookie.split("ft_web_session=", 1)[1].split(";", 1)[0]
        self.assertNotIn(cookie_value, resp.text)

        out = self.client.post("/api/auth/logout")
        self.assertEqual(out.status_code, 200)
        clear_cookie = out.headers.get("set-cookie", "")
        self.assertIn("Max-Age=0", clear_cookie)
        self.assertIn("HttpOnly", clear_cookie)

        unauth = self.client.get("/api/overview")
        self.assertEqual(unauth.status_code, 401)
        self.assertIn("application/json", unauth.headers.get("content-type", ""))
        self.assertIn("登录状态已失效", unauth.json()["detail"])
        self.assertNotIn("Traceback", unauth.text)

        asset = self.client.get("/assets/does-not-exist-12345.js")
        self.assertEqual(asset.status_code, 404)
        self.assertIn("application/json", asset.headers.get("content-type", ""))
        self.assertNotIn('id="root"', asset.text)

    def test_unauthenticated_mutations_all_rejected_401(self):
        cases = [
            ("POST", "/api/actions/healthcheck", None),
            ("POST", "/api/actions/vod", {"action": "search", "title": "星海纪元"}),
            ("POST", "/api/actions/strm-publish", None),
            ("POST", "/api/actions/relay", {"dry_run": True}),
            ("POST", "/api/actions/pilot", {"enabled": True}),
            ("POST", "/api/actions/render-nginx", None),
            ("PUT", "/api/config", {"updates": {"FT_MV_DOMAIN": "mv.example.com"}}),
            ("POST", "/api/demo/circuit-breaker", {"enabled": True}),
        ]
        for method, path, body in cases:
            resp = self.client.request(method, path, json=body) if body is not None else self.client.request(method, path)
            self.assertEqual(resp.status_code, 401, path)
            self.assertIn("登录状态已失效", resp.json().get("detail", ""))
        self.assertIsNone(demo_provider.get_demo_overview()["strm_publish_paused"])

    def test_demo_circuit_breaker_toggle_and_live_404_boundary(self):
        self._login_demo()
        on = self.client.post("/api/demo/circuit-breaker", json={"enabled": True})
        self.assertEqual(on.status_code, 200)
        self.assertTrue(on.json()["strm_publish_paused"])
        paused = self.client.get("/api/overview").json()["strm_publish_paused"]
        self.assertIsNotNone(paused)
        self.assertIn("ft_strm_guard.py", paused["recovery_cmd"])
        off = self.client.post("/api/demo/circuit-breaker", json={"enabled": False})
        self.assertFalse(off.json()["strm_publish_paused"])
        self.assertIsNone(self.client.get("/api/overview").json()["strm_publish_paused"])

        from web.backend import auth

        auth.reset_login_rate_limiter()
        with mock.patch.dict(
            os.environ,
            {
                "FT_WEB_DEMO_MODE": "false",
                "FT_WEB_ADMIN_PASSWORD": "LivePass$2026",
                "FT_WEB_SESSION_SECRET": "unit-test-ephemeral-signing-key-2026",
            },
            clear=False,
        ):
            live = TestClient(web_app)
            self.assertEqual(live.post("/api/demo/circuit-breaker", json={"enabled": True}).status_code, 401)
            login = live.post("/api/auth/login", json={"username": "admin", "password": "LivePass$2026"})
            self.assertEqual(login.status_code, 200)
            blocked = live.post("/api/demo/circuit-breaker", json={"enabled": True})
            self.assertEqual(blocked.status_code, 404)
            self.assertIn("演示模式", blocked.json()["detail"])

    def test_demo_live_session_token_mode_isolation(self):
        from web.backend import auth

        demo_token = auth.create_session_token("admin")
        self.assertTrue(auth.verify_session_token(demo_token))
        with mock.patch.dict(
            os.environ,
            {
                "FT_WEB_DEMO_MODE": "false",
                "FT_WEB_ADMIN_PASSWORD": "LivePass$2026",
                "FT_WEB_SESSION_SECRET": "unit-test-ephemeral-signing-key-2026",
            },
            clear=False,
        ):
            self.assertIsNone(auth.verify_session_token(demo_token))
            live_token = auth.create_session_token("admin")
            self.assertTrue(auth.verify_session_token(live_token))
            live = TestClient(web_app)
            live.cookies.set(auth.COOKIE_NAME, demo_token)
            self.assertEqual(live.get("/api/overview").status_code, 401)
            live.cookies.set(auth.COOKIE_NAME, live_token)
            self.assertEqual(live.get("/api/overview").status_code, 200)
        self.assertIsNone(auth.verify_session_token(live_token))

    def test_validation_errors_return_clean_json_without_500(self):
        self._login_demo()
        bad_vod = self.client.post("/api/actions/vod", json={"action": "bogus", "title": "x"})
        self.assertEqual(bad_vod.status_code, 422)
        self.assertIsInstance(bad_vod.json().get("detail"), list)
        missing_title = self.client.post("/api/actions/vod", json={"action": "search"})
        self.assertEqual(missing_title.status_code, 422)
        long_title = self.client.post("/api/actions/vod", json={"action": "search", "title": "片" * 121})
        self.assertEqual(long_title.status_code, 422)
        bad_cfg = self.client.put("/api/config", json={"updates": {"FT_UNKNOWN_KEY_XYZ": "1"}})
        self.assertEqual(bad_cfg.status_code, 400)
        self.assertIn("不支持的配置项", bad_cfg.json()["detail"])
        bad_login = self.client.post("/api/auth/login", json={"username": "admin", "password": "x" * 257})
        self.assertEqual(bad_login.status_code, 422)
        for resp in (bad_vod, missing_title, long_title, bad_cfg, bad_login):
            self.assertIn("application/json", resp.headers.get("content-type", ""))
            self.assertNotIn("Traceback", resp.text)
            self.assertNotIn("<html", resp.text.lower())

    def test_live_empty_state_is_honest_unknown_and_no_fabricated_ok(self):
        from web.backend import auth

        auth.reset_login_rate_limiter()
        with tempfile.TemporaryDirectory() as td:
            tdp = pathlib.Path(td)
            (tdp / "_fill").mkdir()
            (tdp / "data").mkdir()
            env = {
                "FT_WEB_DEMO_MODE": "false",
                "FT_WEB_ADMIN_USER": "admin",
                "FT_WEB_ADMIN_PASSWORD": "LivePass$2026",
                "FT_WEB_SESSION_SECRET": "unit-test-ephemeral-signing-key-2026",
                "FT_BASE_DIR": td,
                "FT_STATE_DIR": str(tdp / "_fill"),
                "FT_DATA_DIR": str(tdp / "data"),
                "FT_ENV_FILE": str(tdp / ".env"),
                "FT_NGINX_OUT_DIR": str(tdp / "nginx"),
            }
            with mock.patch.dict(os.environ, env, clear=False):
                live = TestClient(web_app)
                self.assertEqual(
                    live.post("/api/auth/login", json={"username": "admin", "password": "LivePass$2026"}).status_code,
                    200,
                )
                ov = live.get("/api/overview").json()
                self.assertEqual(ov["mode"], "live")
                self.assertFalse(ov["system_online"])
                self.assertFalse(ov["p0_probe"]["ok"])
                self.assertEqual(ov["p0_probe"]["checks"], {})
                statuses = {n["id"]: n["status"] for n in ov["topology"]["nodes"]}
                for nid in ("pansou", "openlist", "casx", "nginx", "cdn139", "strm"):
                    self.assertEqual(statuses[nid], "unknown", nid)
                self.assertEqual(statuses["pilot"], "idle")
                media = live.get("/api/media").json()
                self.assertEqual(media["media_items"], [])
                self.assertEqual(media["relay_queue"], [])
                hj = live.get("/api/health-jobs").json()
                self.assertEqual(hj["checks"], [])
                self.assertEqual(hj["counts"]["total"], 0)
                self.assertEqual(hj["jobs"], [])
                self.assertNotIn("demo_configured_tmdb_key", live.get("/api/config").text)

    def test_live_host_only_actions_fail_closed_with_host_cli_guide(self):
        from web.backend import auth

        auth.reset_login_rate_limiter()
        with tempfile.TemporaryDirectory() as td:
            tdp = pathlib.Path(td)
            (tdp / "_fill").mkdir()
            (tdp / "data").mkdir()
            env = {
                "FT_WEB_DEMO_MODE": "false",
                "FT_WEB_ADMIN_USER": "admin",
                "FT_WEB_ADMIN_PASSWORD": "LivePass$2026",
                "FT_WEB_SESSION_SECRET": "unit-test-ephemeral-signing-key-2026",
                "FT_BASE_DIR": td,
                "FT_STATE_DIR": str(tdp / "_fill"),
                "FT_DATA_DIR": str(tdp / "data"),
                "FT_ENV_FILE": str(tdp / ".env"),
                "FT_NGINX_OUT_DIR": str(tdp / "nginx"),
            }
            with mock.patch.dict(os.environ, env, clear=False):
                live = TestClient(web_app)
                self.assertEqual(
                    live.post("/api/auth/login", json={"username": "admin", "password": "LivePass$2026"}).status_code,
                    200,
                )
                cases = [
                    ("/api/actions/strm-publish", None, "ft_strm_publish.py"),
                    ("/api/actions/pilot", {"enabled": True}, "docker-compose.playback-pilot.yml"),
                    ("/api/actions/relay", {"dry_run": False}, "ft_relay_pipeline.py"),
                    ("/api/actions/vod", {"action": "enqueue", "title": "星海纪元"}, "ft_feishu_vod.py"),
                    ("/api/actions/vod", {"action": "delete", "title": "星海纪元", "confirm": True}, "ft_feishu_vod.py"),
                ]
                for path, body, needle in cases:
                    resp = live.post(path, json=body) if body is not None else live.post(path)
                    self.assertEqual(resp.status_code, 200, path)
                    payload = resp.json()
                    self.assertEqual(payload["rc"], 78, path)
                    self.assertEqual(payload["exit_meta"]["en_label"], "SAFETY_BLOCKED")
                    self.assertIn(needle, payload["stderr"])
                    self.assertIsNone(EMOJI_STRICT_RE.search(json.dumps(payload, ensure_ascii=False)))

    def test_config_secret_never_echoed_and_placeholder_noop(self):
        self._login_demo()
        cfg_resp = self.client.get("/api/config")
        self.assertEqual(cfg_resp.status_code, 200)
        self.assertNotIn("demo_configured_tmdb_key", cfg_resp.text)
        flat = {it["key"]: it for grp in cfg_resp.json()["groups"] for it in grp["items"]}
        secret = flat["FT_TMDB_API_KEY"]
        self.assertTrue(secret["is_secret"])
        self.assertEqual(secret["value"], config_service.MASK_PLACEHOLDER)
        self.assertTrue(secret["configured"])

        placeholder_put = self.client.put(
            "/api/config",
            json={"updates": {"FT_TMDB_API_KEY": config_service.MASK_PLACEHOLDER}},
        )
        self.assertEqual(placeholder_put.status_code, 200)
        self.assertEqual(placeholder_put.json()["updated"], [])

        new_secret = "unit-test-new-secret-value-2026"
        upd = self.client.put("/api/config", json={"updates": {"FT_TMDB_API_KEY": new_secret}})
        self.assertEqual(upd.status_code, 200)
        self.assertIn("FT_TMDB_API_KEY", upd.json()["updated"])
        self.assertNotIn(new_secret, upd.text)
        after = self.client.get("/api/config")
        self.assertNotIn(new_secret, after.text)
        flat_after = {it["key"]: it for grp in after.json()["groups"] for it in grp["items"]}
        self.assertEqual(flat_after["FT_TMDB_API_KEY"]["value"], config_service.MASK_PLACEHOLDER)
        self.assertNotIn(new_secret, json.dumps(after.json(), ensure_ascii=False))

    def test_login_rate_limit_429_retry_after_and_recovery(self):
        from web.backend import auth

        auth.reset_login_rate_limiter()
        with mock.patch.dict(
            os.environ,
            {
                "FT_WEB_LOGIN_MAX_ATTEMPTS": "3",
                "FT_WEB_LOGIN_LOCKOUT_SEC": "10",
                "FT_WEB_LOGIN_WINDOW_SEC": "60",
            },
            clear=False,
        ):
            auth.reset_login_rate_limiter()
            codes = []
            for idx in range(3):
                resp = self.client.post(
                    "/api/auth/login",
                    json={"username": "admin", "password": f"wrong-{idx}"},
                )
                codes.append(resp.status_code)
                if resp.status_code == 429:
                    self.assertGreaterEqual(int(resp.headers.get("retry-after", "0")), 1)
                    self.assertIn("登录失败次数过多", resp.json()["detail"])
            self.assertEqual(codes[:2], [401, 401])
            self.assertEqual(codes[2], 429)
            locked = self.client.post(
                "/api/auth/login",
                json={"username": "admin", "password": "demo-preview-2026"},
            )
            self.assertEqual(locked.status_code, 429)
            auth.reset_login_rate_limiter()
            ok = self.client.post(
                "/api/auth/login",
                json={"username": "admin", "password": "demo-preview-2026"},
            )
            self.assertEqual(ok.status_code, 200)


if __name__ == "__main__":
    unittest.main()
