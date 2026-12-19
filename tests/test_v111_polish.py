#!/usr/bin/env python3
"""Red-to-Green regression tests for v1.1.1 final polish items."""
from __future__ import annotations

import ast
import hashlib
import json
import os
import pathlib
import re
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"
for _p in (str(REPO_ROOT), str(SCRIPTS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from web.backend import config_service, demo_provider, state_reader  # noqa: E402

try:
    from fastapi.testclient import TestClient
    from web.backend import auth
    from web.backend.main import app as web_app

    HAS_FASTAPI = True
except Exception:
    HAS_FASTAPI = False
    auth = None  # type: ignore[assignment]
    TestClient = None  # type: ignore[assignment]
    web_app = None  # type: ignore[assignment]


def _extract_real_check_items_by_module() -> list[tuple[str, str]]:
    """Extract canonical normal-run check (category, item_name) pairs directly from scripts/checks/."""
    # Check #14 in core_checks.py has 4 mutually-exclusive/error branches; normal ft_policy.example.json emits '异机配置备份'.
    alt_backup_branches = {"备份策略配置", "备份策略", "DB 备份"}
    # Resolve _WATCHDOG_PENDING_ITEM constant from ops_checks.py
    ops_src = (SCRIPTS_DIR / "checks" / "ops_checks.py").read_text(encoding="utf-8")
    m_wp = re.search(r'_WATCHDOG_PENDING_ITEM\s*=\s*"([^"]+)"', ops_src)
    watchdog_item = m_wp.group(1) if m_wp else "_WATCHDOG_PENDING_ITEM"

    class _Visitor(ast.NodeVisitor):
        def __init__(self) -> None:
            self.seen: list[str] = []

        def visit_Call(self, node: ast.Call) -> None:
            fn = node.func
            is_add = (isinstance(fn, ast.Name) and fn.id == "add") or (
                isinstance(fn, ast.Attribute) and fn.attr == "add"
            )
            if is_add and len(node.args) >= 2:
                arg1 = node.args[1]
                if isinstance(arg1, ast.Constant) and isinstance(arg1.value, str):
                    name = arg1.value
                elif isinstance(arg1, ast.Name) and arg1.id == "_WATCHDOG_PENDING_ITEM":
                    name = watchdog_item
                else:
                    name = ast.unparse(arg1)
                if name not in self.seen and name not in alt_backup_branches:
                    self.seen.append(name)
            self.generic_visit(node)

    out: list[tuple[str, str]] = []
    for cat, fname in (
        ("core", "core_checks.py"),
        ("library", "library_checks.py"),
        ("ops", "ops_checks.py"),
        ("platform", "platform_checks.py"),
    ):
        tree = ast.parse((SCRIPTS_DIR / "checks" / fname).read_text(encoding="utf-8"))
        v = _Visitor()
        v.visit(tree)
        for name in v.seen:
            out.append((cat, name))
    return out


class TestV111Polish(unittest.TestCase):
    def test_upstream_notices_and_no_closed_source_misstatement(self):
        notices = REPO_ROOT / "THIRD_PARTY_NOTICES.md"
        self.assertTrue(notices.is_file(), "THIRD_PARTY_NOTICES.md must exist")
        txt = notices.read_text(encoding="utf-8")
        for expected in (
            "OzoO0/cloud-auto-save-x",
            "AGPL-3.0",
            "OpenListTeam/OpenList",
            "fish2018/pansou",
            "gdy666/lucky",
            "MIT",
        ):
            self.assertIn(expected, txt, f"Missing {expected} in THIRD_PARTY_NOTICES.md")

        rx_closed = re.compile(r"闭源|closed-?source", re.I)
        for rel in ("README.md", "docs/DEPLOYMENT.md", "docs/ARCHITECTURE.md"):
            content = (REPO_ROOT / rel).read_text(encoding="utf-8")
            self.assertIsNone(rx_closed.search(content), f"Stale closed-source misstatement found in {rel}")

    def test_healthcheck_core_checks_handles_spaces_in_proj_path(self):
        core_src = (SCRIPTS_DIR / "checks" / "core_checks.py").read_text(encoding="utf-8")
        self.assertNotRegex(
            core_src,
            r'bash",\s*"-c",\s*"grep\b[^"]*%s',
            "Unquoted bash -c grep interpolation breaks paths containing spaces",
        )

        from checks import core_checks

        self.assertTrue(hasattr(core_checks, "_tail_matching_line"), "Expected pure-Python _tail_matching_line helper")
        with tempfile.TemporaryDirectory(prefix="WorkBuddy Space Dir ") as td:
            log_p = pathlib.Path(td) / "maintain.log"
            log_p.write_text("unrelated line\n2026-12-19 STRM 状态 completed ok=10\n", encoding="utf-8")
            found = core_checks._tail_matching_line(str(log_p), "STRM 状态")
            self.assertIn("STRM 状态 completed", found)
            self.assertEqual(core_checks._tail_matching_line(str(pathlib.Path(td) / "missing.log"), "x"), "")

    def test_healthcheck_source_sha256_covers_all_five_modules(self):
        import ft_healthcheck as hc

        with tempfile.TemporaryDirectory(prefix="ft-hc-sha-") as td:
            out_json = pathlib.Path(td) / "health.json"
            with mock.patch.dict(os.environ, {"_FT_HC_NO_LOCK": "1"}, clear=False), \
                 mock.patch.object(hc, "run_core_checks", lambda ctx: None), \
                 mock.patch.object(hc, "run_library_checks", lambda ctx: None), \
                 mock.patch.object(hc, "run_platform_checks", lambda ctx: None), \
                 mock.patch.object(hc, "run_ops_checks", lambda add, proj: None):
                rc = hc.main(["--json", str(out_json)])
            self.assertEqual(rc, 0)
            doc = json.loads(out_json.read_text(encoding="utf-8"))
            sha_map = doc.get("source_sha256") or {}
            expected_files = {
                "ft_healthcheck.py",
                "checks/core_checks.py",
                "checks/library_checks.py",
                "checks/ops_checks.py",
                "checks/platform_checks.py",
            }
            self.assertEqual(set(sha_map.keys()), expected_files)
            for rel, digest in sha_map.items():
                actual = hashlib.sha256((SCRIPTS_DIR / rel).read_bytes()).hexdigest()
                self.assertEqual(digest, actual, f"SHA-256 mismatch for {rel}")

    @unittest.skipUnless(HAS_FASTAPI, "FastAPI/httpx installed only in .venv runtime")
    def test_auth_rate_limiter_prunes_expired_and_caps_memory(self):
        auth.reset_login_rate_limiter()
        with mock.patch.dict(
            os.environ,
            {
                "FT_WEB_LOGIN_MAX_ATTEMPTS": "3",
                "FT_WEB_LOGIN_WINDOW_SEC": "60",
                "FT_WEB_LOGIN_LOCKOUT_SEC": "60",
                "FT_WEB_RATE_LIMIT_MAX_KEYS": "16",
            },
            clear=False,
        ):
            t0 = 1000.0
            for idx in range(40):
                auth.record_login_failure(f"198.51.100.{idx}", now=t0 + idx * 0.1)
            self.assertLessEqual(len(auth._FAILED_ATTEMPTS), 16, "Failed attempts map exceeded memory cap")

            # After window + lockout expire, pruning must clear all stale keys
            auth.check_login_rate_limit("203.0.113.1", now=t0 + 500.0)
            self.assertEqual(len(auth._FAILED_ATTEMPTS), 0, "Expired failed attempts must be pruned")
            self.assertEqual(len(auth._LOCKED_UNTIL), 0, "Expired lockouts must be pruned")

    @unittest.skipUnless(HAS_FASTAPI, "FastAPI/httpx installed only in .venv runtime")
    def test_auth_session_token_rejects_cross_mode_reuse(self):
        secret = "cross-mode-test-signing-secret-2026"
        with mock.patch.dict(
            os.environ,
            {"FT_WEB_DEMO_MODE": "true", "FT_WEB_SESSION_SECRET": secret},
            clear=False,
        ):
            demo_token = auth.create_session_token("admin")
            self.assertIsNotNone(auth.verify_session_token(demo_token))

        with mock.patch.dict(
            os.environ,
            {"FT_WEB_DEMO_MODE": "false", "FT_WEB_SESSION_SECRET": secret},
            clear=False,
        ):
            self.assertIsNone(
                auth.verify_session_token(demo_token),
                "Demo-mode session token MUST be rejected in Live mode",
            )
            live_token = auth.create_session_token("admin")
            self.assertIsNotNone(auth.verify_session_token(live_token))

        with mock.patch.dict(
            os.environ,
            {"FT_WEB_DEMO_MODE": "true", "FT_WEB_SESSION_SECRET": secret},
            clear=False,
        ):
            self.assertIsNone(
                auth.verify_session_token(live_token),
                "Live-mode session token MUST be rejected in Demo mode",
            )

    @unittest.skipUnless(HAS_FASTAPI, "FastAPI/httpx installed only in .venv runtime")
    def test_auth_session_secret_min_length_enforced_in_live_mode(self):
        auth.reset_login_rate_limiter()
        with mock.patch.dict(
            os.environ,
            {
                "FT_WEB_DEMO_MODE": "false",
                "FT_WEB_ADMIN_USER": "admin",
                "FT_WEB_ADMIN_PASSWORD": "ValidPassword123",
                "FT_WEB_SESSION_SECRET": "short_123",
            },
            clear=False,
        ):
            self.assertTrue(hasattr(auth, "session_secret_error"))
            self.assertIsNotNone(auth.session_secret_error())
            self.assertFalse(auth.writes_enabled())
            client = TestClient(web_app, raise_server_exceptions=False)
            resp = client.post("/api/auth/login", json={"username": "admin", "password": "ValidPassword123"})
            self.assertEqual(resp.status_code, 401)
            self.assertIn("FT_WEB_SESSION_SECRET", resp.json().get("detail", ""))

        with self.assertRaises(ValueError):
            config_service.update_config({"FT_WEB_SESSION_SECRET": "short_123"}, demo_mode=True)

    def test_config_service_and_render_nginx_reject_nginx_injection_chars(self):
        config_service.reset_demo_overrides()
        bad_payloads = [
            {"FT_MV_DOMAIN": "mv.example.com; return 200 pwned"},
            {"FT_MV_DOMAIN": "mv.example.com { }"},
            {"FT_DAV_DOMAIN": "dav.example.com`id`"},
            {"FT_PUBLIC_PORT": "8443;"},
            {"FT_PUBLIC_PORT": "99999"},
            {"FT_PUBLIC_SCHEME": "ftp"},
            {"FT_TRUSTED_PROXY_IP": "192.0.2.10; allow all"},
            {"FT_HOST_LAN_IP": "not-an-ip;"},
            {"FT_WEBDAV_READONLY_USER": "reader;evil"},
            {"FT_WEBDAV_USER_B64_PREFIX": "abc;def"},
            {"FT_PLAYBACK_PILOT_PORT": "9011 }"},
            {"FT_CLOUD_ROOT": "/家庭影院;evil"},
        ]
        for payload in bad_payloads:
            with self.assertRaises(ValueError, msg=f"Expected ValueError for {payload}"):
                config_service.update_config(payload, demo_mode=True)

        # Valid values must still succeed
        res = config_service.update_config(
            {
                "FT_MV_DOMAIN": "mv-clean.example.com",
                "FT_DAV_DOMAIN": "dav-clean.example.com",
                "FT_PUBLIC_PORT": "8443",
                "FT_PUBLIC_SCHEME": "https",
                "FT_TRUSTED_PROXY_IP": "192.0.2.0/24",
                "FT_WEBDAV_READONLY_USER": "media_reader_01",
            },
            demo_mode=True,
        )
        self.assertIn("FT_MV_DOMAIN", res["updated"])

        # Defense-in-depth: render-nginx.sh must also reject hand-edited injection in .env
        with tempfile.TemporaryDirectory(prefix="ft-nginx-inject-") as td:
            env_file = pathlib.Path(td) / ".env"
            env_file.write_text("FT_MV_DOMAIN=mv.example.com; return 200 hi\n", encoding="utf-8")
            proc = subprocess.run(
                ["bash", str(REPO_ROOT / "configs" / "nginx" / "render-nginx.sh")],
                env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "FT_ENV_FILE": str(env_file), "FT_NGINX_OUT_DIR": td},
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertNotEqual(proc.returncode, 0, "render-nginx.sh must reject semicolon injection in FT_MV_DOMAIN")

    def test_demo_health_checks_100_percent_aligned_with_real_checks(self):
        real_pairs = _extract_real_check_items_by_module()
        self.assertEqual(len(real_pairs), 53, f"Unexpected real check count: {len(real_pairs)}")

        demo_checks = demo_provider.get_demo_health_and_jobs()["checks"]
        demo_pairs = [(c["category"], c["item"]) for c in demo_checks]
        self.assertEqual(
            demo_pairs,
            real_pairs,
            "Demo health checks drifted from real scripts/checks/*.py check names/domains",
        )

        # Verify state_reader classifies every real check name into its exact module domain
        for idx, (expected_cat, item_name) in enumerate(real_pairs):
            got_cat = state_reader._classify_check_domain(item_name, idx)
            self.assertEqual(
                got_cat,
                expected_cat,
                f"state_reader misclassified real check {item_name!r}: expected {expected_cat}, got {got_cat}",
            )

    def test_compose_pins_verified_stable_image_tags(self):
        compose = (REPO_ROOT / "docker" / "docker-compose.yml").read_text(encoding="utf-8")
        self.assertIn("image: ozoo0/cloud-auto-save-x:v1.0.9", compose)
        self.assertEqual(compose.count("image: openlistteam/openlist:v4.2.10"), 2)
        self.assertNotIn("openlistteam/openlist:latest", compose)
        self.assertIn("image: gdy666/lucky:v3.8.1", compose)
        self.assertNotIn("gdy666/lucky:v3\n", compose)
        # PanSou GHCR publishes only latest/main/sha-* tags; comment must document why latest is kept
        self.assertIn("ghcr.io/fish2018/pansou-web:latest", compose)
        self.assertIn("sha-", compose)


if __name__ == "__main__":
    unittest.main()
