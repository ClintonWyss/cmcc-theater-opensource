#!/usr/bin/env python3
"""Red->Green regression tests for v1.1.2 real bugs.

Covers:
1. Linux Docker single-file bind-mount .env save (EBUSY / EXDEV / read-only parent dir) + OSError handling in API.
2. Standalone import of scripts/client/ft_webhook_notify.py, ft_health_guard.py, ft_offsite_sync.py (zero private deps)
   + AST internal/private import validation in scripts/ft_contract_lint.py.
3. Removal of hardcoded Mac Playwright cache paths in web/e2e/verify_and_capture.py
   + personal/Mac path interception in scripts/ft_contract_lint.py.
4. FT_CLOUD_ROOT / FT_CLOUD_MOUNT_139 dynamic write-scope enforcement in scripts/lib/ft_safety.py.
5. Transparent disclosure of optional GuangYa relay, credential init steps, and clean README tone.
"""
from __future__ import annotations

import errno
import importlib
import os
import pathlib
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"
for _p in (str(REPO_ROOT), str(SCRIPTS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

try:
    from fastapi.testclient import TestClient  # type: ignore
    HAS_FASTAPI = True
except ImportError:
    TestClient = None  # type: ignore
    HAS_FASTAPI = False

import ft_contract_lint as contract_lint  # noqa: E402
from lib import ft_env, ft_safety  # noqa: E402


class TestBindMountEnvSave(unittest.TestCase):
    def test_update_config_falls_back_on_ebusy_and_cleans_temp_file(self):
        from web.backend import config_service

        with tempfile.TemporaryDirectory(prefix="ft-ebusy-") as td:
            td_p = pathlib.Path(td)
            env_p = td_p / ".env"
            fill_p = td_p / "_fill"
            fill_p.mkdir()
            env_p.write_text("FT_MV_DOMAIN=mv.example.com\nFT_PUBLIC_PORT=8443\n", encoding="utf-8")
            os.chmod(env_p, 0o600)

            real_replace = os.replace

            def fake_replace(src, dst):
                if pathlib.Path(dst).resolve() == env_p.resolve():
                    raise OSError(errno.EBUSY, "Device or resource busy", str(src), str(dst))
                return real_replace(src, dst)

            with patch.dict(
                os.environ,
                {"FT_ENV_FILE": str(env_p), "FT_STATE_DIR": str(fill_p), "FT_BASE_DIR": td},
                clear=False,
            ), patch("web.backend.config_service.os.replace", side_effect=fake_replace):
                res = config_service.update_config({"FT_MV_DOMAIN": "mv-ebusy.example.com"}, demo_mode=False)

            self.assertEqual(res["updated"], ["FT_MV_DOMAIN"])
            self.assertIn("FT_MV_DOMAIN=mv-ebusy.example.com", env_p.read_text(encoding="utf-8"))
            self.assertEqual(stat.S_IMODE(env_p.stat().st_mode), 0o600)
            leftovers = list(td_p.glob(".env.tmp.*"))
            self.assertEqual(leftovers, [], f"Leftover temp files not cleaned: {leftovers}")

    def test_update_config_succeeds_when_parent_dir_readonly_but_env_writable(self):
        """Simulates Docker USER 1000:1000 with root-owned /app (0555) and bind-mounted /app/.env:rw."""
        if os.geteuid() == 0:
            self.skipTest("Root ignores directory 0555 permission checks")
        from web.backend import config_service

        with tempfile.TemporaryDirectory(prefix="ft-ro-parent-") as td:
            td_p = pathlib.Path(td)
            app_dir = td_p / "app"
            fill_p = td_p / "_fill"
            app_dir.mkdir()
            fill_p.mkdir()
            env_p = app_dir / ".env"
            env_p.write_text("FT_MV_DOMAIN=mv.example.com\n", encoding="utf-8")
            os.chmod(env_p, 0o600)
            os.chmod(app_dir, 0o555)
            try:
                with patch.dict(
                    os.environ,
                    {"FT_ENV_FILE": str(env_p), "FT_STATE_DIR": str(fill_p), "FT_BASE_DIR": td},
                    clear=False,
                ):
                    res = config_service.update_config({"FT_MV_DOMAIN": "mv-ro-parent.example.com"}, demo_mode=False)
                self.assertEqual(res["updated"], ["FT_MV_DOMAIN"])
                self.assertIn("FT_MV_DOMAIN=mv-ro-parent.example.com", env_p.read_text(encoding="utf-8"))
            finally:
                os.chmod(app_dir, 0o755)

    @unittest.skipUnless(HAS_FASTAPI, "FastAPI not installed in current interpreter")
    def test_put_config_catches_unexpected_oserror_cleanly(self):
        from web.backend import auth, config_service
        from web.backend.main import app

        auth.reset_login_rate_limiter()
        with patch.dict(
            os.environ,
            {
                "FT_WEB_DEMO_MODE": "false",
                "FT_WEB_ADMIN_USER": "admin",
                "FT_WEB_ADMIN_PASSWORD": "StrongPassword2026!",
                "FT_WEB_SESSION_SECRET": "test-hmac-secret-at-least-32-chars-long",
            },
            clear=False,
        ):
            client = TestClient(app, raise_server_exceptions=False)
            r_login = client.post("/api/auth/login", json={"username": "admin", "password": "StrongPassword2026!"})
            self.assertEqual(r_login.status_code, 200)
            with patch.object(config_service, "update_config", side_effect=OSError(errno.EROFS, "Read-only file system")):
                r_ro = client.put("/api/config", json={"updates": {"FT_MV_DOMAIN": "mv-ro.example.com"}})
            self.assertEqual(r_ro.status_code, 403, r_ro.text)
            self.assertIn("detail", r_ro.json())

            with patch.object(config_service, "update_config", side_effect=OSError(errno.ENOSPC, "No space left on device")):
                r_io = client.put("/api/config", json={"updates": {"FT_MV_DOMAIN": "mv-io.example.com"}})
            self.assertEqual(r_io.status_code, 500, r_io.text)
            body = r_io.json()
            self.assertIn("detail", body)
            self.assertNotIn("Traceback", r_io.text)


class TestBrokenImportsAndContractLint(unittest.TestCase):
    def test_client_notification_modules_import_standalone_without_private_deps(self):
        for rel in (
            "scripts/client/ft_webhook_notify.py",
            "scripts/client/ft_health_guard.py",
            "scripts/client/ft_offsite_sync.py",
        ):
            mod_path = REPO_ROOT / rel
            code = (
                "import importlib.util, pathlib, sys; "
                f"p = pathlib.Path({str(mod_path)!r}); "
                "sys.path.insert(0, str(p.parent)); "
                "sys.path.insert(0, str(p.parents[1])); "
                "spec = importlib.util.spec_from_file_location('standalone_mod', p); "
                "mod = importlib.util.module_from_spec(spec); "
                "spec.loader.exec_module(mod); "
                "print('IMPORT_OK')"
            )
            proc = subprocess.run(
                [sys.executable, "-B", "-S", "-c", "import site; site.main(); " + code],
                capture_output=True,
                text=True,
                timeout=20,
            )
            self.assertEqual(proc.returncode, 0, f"Standalone import failed for {rel}:\n{proc.stderr}")
            self.assertIn("IMPORT_OK", proc.stdout)

    def test_stale_gap_review_broken_import_removed(self):
        stale = REPO_ROOT / "scripts" / "ft_stale_gap_review.py"
        if stale.is_file():
            self.assertNotIn("ft_watchdog_collect_native", stale.read_text(encoding="utf-8"))

    def test_contract_lint_catches_broken_imports_and_personal_paths_red_light(self):
        with tempfile.TemporaryDirectory(prefix="ft-lint-v112-") as td_s:
            td = pathlib.Path(td_s)
            (td / "scripts").mkdir()
            (td / "web" / "e2e").mkdir(parents=True)
            (td / "scripts" / "bad_internal_import.py").write_text(
                "import " + "ft_nonexistent_helper\n", encoding="utf-8"
            )
            (td / "scripts" / "bad_private_import.py").write_text(
                "from " + "personal_card_runtime import atomic_write_json\n", encoding="utf-8"
            )
            bad_user_path = "/Us" + "ers/alice/project"
            bad_pw_cache = "Library/" + "Caches/ms-" + "playwright"
            (td / "web" / "e2e" / "bad_paths.py").write_text(
                f'P1 = "{bad_user_path}"\nP2 = "{bad_pw_cache}"\n', encoding="utf-8"
            )

            violations = contract_lint.lint_repo(td)
            joined = "\n".join(violations)
            self.assertIn("[BROKEN_IMPORT]", joined)
            self.assertIn("ft_nonexistent_helper", joined)
            self.assertIn("personal_card_runtime", joined)
            self.assertIn("[HARDCODED_PRIVATE_PATH]", joined)
            self.assertIn("bad_paths.py:1", joined)
            self.assertIn("bad_paths.py:2", joined)

    def test_verify_and_capture_has_no_hardcoded_mac_playwright_paths(self):
        src = (REPO_ROOT / "web" / "e2e" / "verify_and_capture.py").read_text(encoding="utf-8")
        for forbidden in (
            "ms-" + "playwright",
            "chrome-mac-" + "arm64",
            "chrome-headless-shell-mac-" + "arm64",
            "Library" + '", "Caches"',
            "/Us" + "ers/",
        ):
            self.assertNotIn(forbidden, src, f"Hardcoded host path residue found: {forbidden}")


class TestCloudRootScopeAndDocs(unittest.TestCase):
    def test_validate_cloud_write_scope_respects_ft_cloud_root_env(self):
        with patch.dict(
            os.environ,
            {"FT_CLOUD_ROOT": "/自定义片库", "FT_CLOUD_MOUNT_139": "/cmcc139"},
            clear=False,
        ):
            ft_safety.validate_cloud_write_scope({"dir": "/cmcc139/自定义片库/电影"}, ("dir",))
            ft_safety.validate_cloud_write_scope({"dir": "/cmcc139/自定义片库"}, ("dir",))
            with self.assertRaises(ValueError):
                ft_safety.validate_cloud_write_scope({"dir": "/139/家庭影院/电影"}, ("dir",))
            with self.assertRaises(ValueError):
                ft_safety.validate_cloud_write_scope({"dir": "/cmcc139/自定义片库/../其他"}, ("dir",))

        # Also support FT_CLOUD_ROOT including the mount prefix directly
        with patch.dict(
            os.environ,
            {"FT_CLOUD_ROOT": "/139/我的片库", "FT_CLOUD_MOUNT_139": "/139"},
            clear=False,
        ):
            ft_safety.validate_cloud_write_scope({"dir": "/139/我的片库/剧集"}, ("dir",))
            with self.assertRaises(ValueError):
                ft_safety.validate_cloud_write_scope({"dir": "/139/家庭影院/剧集"}, ("dir",))

    def test_docs_disclose_guangya_credentials_and_clean_readme_tone(self):
        readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
        notices = (REPO_ROOT / "THIRD_PARTY_NOTICES.md").read_text(encoding="utf-8")
        deploy = (REPO_ROOT / "docs" / "DEPLOYMENT.md").read_text(encoding="utf-8")
        env_example = (REPO_ROOT / ".env.example").read_text(encoding="utf-8")

        # 1. Optional GuangYa relay transparently disclosed
        self.assertTrue("光鸭" in readme or "guangya" in readme.lower(), "README must disclose optional GuangYa relay")
        self.assertIn("guangya", notices.lower(), "THIRD_PARTY_NOTICES must disclose optional GuangYa relay")
        self.assertIn("guangya", deploy.lower(), "DEPLOYMENT.md must disclose optional GuangYa relay")

        # 2. Credential init instructions for .openlist_token and .admin_pw in DEPLOYMENT.md
        self.assertIn(".openlist_token", deploy)
        self.assertIn(".admin_pw", deploy)
        self.assertIn("/api/auth/login", deploy)

        # 3. Honest FT_CLOUD_ROOT scope note in .env.example
        self.assertIn("ft_safety.py", env_example)

        # 4. Natural engineering prose in README (no internal process jargon)
        for jargon in ("红灯", "门禁", "契约", "确定性验收", "硬化", "S1", "S2", "S3"):
            self.assertNotIn(jargon, readme, f"Process jargon {jargon!r} still present in README.md")


if __name__ == "__main__":
    unittest.main()
