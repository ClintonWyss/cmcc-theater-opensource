#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Offline tests for scripts/ft_setup_wizard.py (stdlib unittest, pytest compatible)."""
import base64
import contextlib
import io
import json
import os
import pathlib
import re
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import ft_setup_wizard as wiz  # noqa: E402

ENV_TEMPLATE = REPO_ROOT / ".env.example"
POLICY_TEMPLATE = REPO_ROOT / "configs" / "policy" / "ft_policy.example.json"
SCRIPT = SCRIPTS_DIR / "ft_setup_wizard.py"


def run_cli(argv):
    out = io.StringIO()
    err = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = wiz.main(argv)
    return rc, out.getvalue(), err.getvalue()


def run_with_stdin(argv, stdin_text):
    out = io.StringIO()
    err = io.StringIO()
    with mock.patch("sys.stdin", io.StringIO(stdin_text)):
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = wiz.main(argv)
    return rc, out.getvalue(), err.getvalue()


def generate_env(td, mode="demo", extra_args=None, policy=True):
    env_path = pathlib.Path(td) / ".env"
    policy_path = pathlib.Path(td) / "ft_policy.json"
    argv = [
        "--non-interactive",
        "--mode",
        mode,
        "--out",
        str(env_path),
        "--json",
    ]
    if policy:
        argv += ["--policy", str(policy_path)]
    else:
        argv += ["--no-policy"]
    if extra_args:
        argv += list(extra_args)
    rc, stdout, stderr = run_cli(argv)
    return rc, stdout, stderr, env_path, policy_path


def env_values(path):
    parsed = wiz.parse_env_text(pathlib.Path(path).read_text(encoding="utf-8"))
    return parsed["values"]


def set_env_line(path, key, value):
    path = pathlib.Path(path)
    lines = path.read_text(encoding="utf-8").splitlines()
    out = []
    replaced = False
    for line in lines:
        if line.startswith(key + "="):
            out.append(f"{key}={value}")
            replaced = True
        else:
            out.append(line)
    if not replaced:
        out.append(f"{key}={value}")
    path.write_text("\n".join(out) + "\n", encoding="utf-8")
    os.chmod(path, 0o600)


def remove_env_key(path, key):
    path = pathlib.Path(path)
    lines = [
        line
        for line in path.read_text(encoding="utf-8").splitlines()
        if not line.startswith(key + "=")
    ]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    os.chmod(path, 0o600)


def check_json(path, template=None):
    argv = ["--check", str(path), "--json"]
    if template is not None:
        argv += ["--env-template", str(template)]
    rc, stdout, stderr = run_cli(argv)
    data = json.loads(stdout)
    return rc, data, stdout, stderr


class TestTemplateAndValidators(unittest.TestCase):
    def test_parse_env_template_completeness(self):
        template = wiz.parse_env_template(ENV_TEMPLATE)
        expected = []
        for line in ENV_TEMPLATE.read_text(encoding="utf-8").splitlines():
            match = re.match(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$", line)
            if match:
                expected.append(match.group(1))
        self.assertEqual(template.keys(), expected)
        self.assertEqual(len(template.entries), len(set(expected)))
        self.assertGreaterEqual(len(template.entries), 70)
        self.assertEqual(len(template.optional_entries), 6)
        self.assertIn("FT_POLICY_PATH", [entry.key for entry in template.optional_entries])
        defaults = template.defaults()
        self.assertEqual(defaults["TZ"], "Asia/Shanghai")
        self.assertEqual(defaults["FT_CASX_PORT"], "5115")
        self.assertEqual(defaults["FT_PUBLIC_PORT"], "8443")
        self.assertEqual(defaults["FT_CLOUD_ROOT"], "/家庭影院")
        self.assertEqual(defaults["FT_WORKER_JOBS"], "healthcheck,transit_gc")
        for key in wiz.REQUIRED_KEYS:
            self.assertIn(key, defaults)
        for value in defaults.values():
            if wiz.is_placeholder_value(value):
                self.assertIn(
                    value,
                    {"your_tmdb_api_key_here", "your-github-username"},
                )

    def test_mask_sensitive_values_and_content(self):
        for key in (
            "FT_WEB_ADMIN_PASSWORD",
            "FT_WEB_SESSION_SECRET",
            "FEISHU_APP_SECRET",
            "FT_TG_BOT_TOKEN",
            "FT_LLM_API_KEY",
            "FT_AGE_KEY_CMD",
        ):
            self.assertTrue(wiz.is_sensitive_key(key), key)
        for key in ("FT_WEB_ADMIN_USER", "FT_HOST_LAN_IP", "FT_WORKER_JOBS", "FT_MV_DOMAIN"):
            self.assertFalse(wiz.is_sensitive_key(key), key)
        self.assertEqual(wiz.mask_value("FT_WEB_ADMIN_PASSWORD", "Abc1234567"), "***")
        self.assertEqual(wiz.mask_value("FT_WEB_ADMIN_PASSWORD", ""), "")
        self.assertEqual(wiz.mask_value("FT_WEB_ADMIN_USER", "admin"), "admin")
        content = (
            "FT_WEB_ADMIN_PASSWORD=MyRealPass123\n"
            "FT_WEB_ADMIN_USER=admin\n"
            "FT_TG_BOT_TOKEN=\n"
            "FT_LLM_API_KEY=llmSecretValue456\n"
            "# FT_WEB_ADMIN_PASSWORD=commented-out-value\n"
        )
        masked = wiz.mask_env_content(content)
        self.assertNotIn("MyRealPass123", masked)
        self.assertNotIn("llmSecretValue456", masked)
        self.assertIn("FT_WEB_ADMIN_PASSWORD=***", masked)
        self.assertIn("FT_LLM_API_KEY=***", masked)
        self.assertIn("FT_TG_BOT_TOKEN=\n", masked)
        self.assertIn("FT_WEB_ADMIN_USER=admin", masked)
        self.assertIn("# FT_WEB_ADMIN_PASSWORD=commented-out-value", masked)

    def test_generate_strong_password_and_session_secret(self):
        seen = set()
        for _ in range(40):
            password = wiz.generate_password(24)
            self.assertEqual(len(password), 24)
            self.assertRegex(password, r"[A-Z]")
            self.assertRegex(password, r"[a-z]")
            self.assertRegex(password, r"[0-9]")
            self.assertRegex(password, r"[^A-Za-z0-9]")
            self.assertFalse(any(ch.isspace() for ch in password))
            self.assertEqual(wiz.password_strength_issue(password), "")
            seen.add(password)
        self.assertEqual(len(seen), 40)
        secret_a = wiz.generate_session_secret()
        secret_b = wiz.generate_session_secret()
        self.assertGreaterEqual(len(secret_a), 32)
        self.assertNotEqual(secret_a, secret_b)
        self.assertRegex(secret_a, r"^[A-Za-z0-9_-]+$")
        with self.assertRaises(ValueError):
            wiz.generate_password(8)

    def test_validators_reject_bad_and_accept_good_values(self):
        port_cases = [("1", True), ("65535", True), ("0", False), ("65536", False), ("abc", False), ("", False)]
        for value, expected in port_cases:
            self.assertEqual(wiz.validate_port(value)[0], expected, value)
        for value, expected in (("true", True), ("false", True), ("TRUE", True), ("yes", False), ("1", False), ("", False)):
            self.assertEqual(wiz.validate_bool(value)[0], expected, value)
        url_cases = [
            ("http://127.0.0.1:5115/api", True),
            ("https://mv.example.com", True),
            ("ftp://mv.example.com", False),
            ("not-a-url", False),
            ("http://", False),
            ("http://bad host", False),
        ]
        for value, expected in url_cases:
            self.assertEqual(wiz.validate_url(value)[0], expected, value)
        path_cases = [
            ("/opt/cmcc-theater", True),
            ("relative/dir", False),
            ("/", False),
            ("/opt/../etc", False),
            ("", False),
        ]
        for value, expected in path_cases:
            self.assertEqual(wiz.validate_path(value)[0], expected, value)
        ip_cases = [("192.168.1.10", True), ("127.0.0.1", True), ("8.8.8.8", False), ("999.1.1.1", False)]
        for value, expected in ip_cases:
            self.assertEqual(wiz.validate_ipv4(value)[0], expected, value)
        hostname_cases = [
            ("mv.example.com", True),
            ("dav.home.test", True),
            ("http://mv.example.com", False),
            ("bad_domain.com", False),
            ("no-dot", False),
        ]
        for value, expected in hostname_cases:
            self.assertEqual(wiz.validate_hostname(value)[0], expected, value)
        self.assertTrue(wiz.validate_username("admin")[0])
        self.assertFalse(wiz.validate_username("bad user")[0])
        self.assertTrue(wiz.validate_scheduler_owner("worker")[0])
        self.assertFalse(wiz.validate_scheduler_owner("cron")[0])
        self.assertTrue(wiz.validate_worker_jobs("healthcheck,transit_gc")[0])
        self.assertFalse(wiz.validate_worker_jobs("healthcheck,bogus_job")[0])
        self.assertFalse(wiz.validate_env_value("line1\nline2")[0])

    def test_placeholder_detection(self):
        for value in (
            "CHANGE_ME",
            "change-me",
            "replace-me",
            "REPLACE_ME",
            "your_tmdb_api_key_here",
            "your-github-username",
            "<token>",
            "TODO",
        ):
            self.assertTrue(wiz.is_placeholder_value(value), value)
        for value in ("", "my-real-domain.cn", "aBc123", "admin", "mv.example.com", "tmdb_real_key"):
            self.assertFalse(wiz.is_placeholder_value(value), value)


class TestGeneration(unittest.TestCase):
    def test_noninteractive_demo_generation_and_policy(self):
        with tempfile.TemporaryDirectory() as td:
            rc, stdout, stderr, env_path, policy_path = generate_env(td, "demo")
            self.assertEqual(rc, 0, stderr)
            self.assertEqual(stderr, "")
            data = json.loads(stdout)
            self.assertEqual(data["schema"], "ft.setup_wizard.generate.v1")
            self.assertTrue(data["ok"])
            self.assertEqual(data["mode"], "demo")
            self.assertTrue(data["env_written"])
            self.assertTrue(data["policy_written"])
            self.assertIsNone(data["backup"])
            self.assertEqual(
                data["secrets_generated"],
                ["FT_WEB_ADMIN_PASSWORD", "FT_WEB_SESSION_SECRET"],
            )
            self.assertEqual(stat.S_IMODE(env_path.stat().st_mode), 0o600)
            values = env_values(env_path)
            self.assertEqual(values["FT_WEB_DEMO_MODE"], "true")
            self.assertEqual(values["FT_SCHEDULER_OWNER"], "disabled")
            self.assertEqual(values["FT_HOST_LAN_IP"], "127.0.0.1")
            self.assertEqual(values["FT_TRUSTED_PROXY_IP"], "127.0.0.1")
            self.assertGreaterEqual(len(values["FT_WEB_ADMIN_PASSWORD"]), 20)
            self.assertGreaterEqual(len(values["FT_WEB_SESSION_SECRET"]), 32)
            self.assertEqual(values["FT_TMDB_API_KEY"], "")
            self.assertEqual(values["FT_GITHUB_OWNER"], "")
            self.assertEqual(
                values["FT_WEBDAV_USER_B64_PREFIX"],
                base64.b64encode(b"media_reader:").decode("ascii"),
            )
            self.assertEqual(values["FT_OPENLIST_DIR"], "/opt/cmcc-theater/runtime/openlist")
            for key, value in values.items():
                self.assertFalse(wiz.is_placeholder_value(value), f"{key} still placeholder")
            self.assertNotIn(values["FT_WEB_ADMIN_PASSWORD"], stdout)
            self.assertNotIn(values["FT_WEB_SESSION_SECRET"], stdout)
            self.assertEqual(stat.S_IMODE(policy_path.stat().st_mode), 0o644)
            policy = json.loads(policy_path.read_text(encoding="utf-8"))
            expected_policy = json.loads(POLICY_TEMPLATE.read_text(encoding="utf-8"))
            self.assertEqual(policy, expected_policy)

    def test_noninteractive_core_generation(self):
        with tempfile.TemporaryDirectory() as td:
            rc, stdout, stderr, env_path, policy_path = generate_env(td, "core")
            self.assertEqual(rc, 0, stderr)
            values = env_values(env_path)
            self.assertEqual(values["FT_WEB_DEMO_MODE"], "false")
            self.assertEqual(values["FT_SCHEDULER_OWNER"], "worker")
            self.assertEqual(values["FT_CASX_URL"], "http://127.0.0.1:5115/api")
            self.assertEqual(values["FT_PANSOU_URL"], "http://127.0.0.1:17080")
            self.assertTrue(policy_path.is_file())
            report = wiz.check_env_file(env_path, ENV_TEMPLATE)
            self.assertTrue(report["ok"], report["errors"])
            self.assertEqual(report["errors"], [])
            self.assertEqual(report["mode"], "core")
            self.assertEqual(report["permissions"]["mode"], "0600")

    def test_noninteractive_full_generation_and_no_policy(self):
        with tempfile.TemporaryDirectory() as td:
            rc, stdout, stderr, env_path, policy_path = generate_env(td, "full", policy=False)
            self.assertEqual(rc, 0, stderr)
            data = json.loads(stdout)
            self.assertFalse(data["policy_written"])
            self.assertIsNone(data["policy_file"])
            self.assertFalse(policy_path.exists())
            values = env_values(env_path)
            self.assertEqual(values["FT_SCHEDULER_OWNER"], "host")
            self.assertEqual(values["FT_WEB_DEMO_MODE"], "false")
            report = wiz.check_env_file(env_path, ENV_TEMPLATE)
            self.assertTrue(report["ok"], report["errors"])
            self.assertEqual(report["mode"], "full")
            self.assertIn("host_cron_reminder", [item["code"] for item in report["warnings"]])

    def test_build_config_custom_paths_ports_and_domains(self):
        template = wiz.parse_env_template(ENV_TEMPLATE)
        overrides = {
            "FT_BASE_DIR": "/srv/theater",
            "FT_HOST_LAN_IP": "10.20.30.40",
            "FT_MV_DOMAIN": "mv.home.test",
            "FT_DAV_DOMAIN": "dav.home.test",
            "FT_PUBLIC_PORT": "9443",
            "FT_WEB_PORT": "9080",
            "FT_CASX_PORT": "6115",
            "FT_OPENLIST_PORT": "6245",
            "FT_WEBDAV_PORT": "6246",
            "FT_PANSOU_PORT": "18080",
            "FT_PLAYBACK_PILOT_PORT": "9012",
            "FT_PROXY_ADMIN_PORT": "16602",
            "FT_WEBDAV_READONLY_USER": "reader_one",
        }
        values, generated = wiz.build_config("core", template, overrides)
        self.assertEqual(generated, ["FT_WEB_ADMIN_PASSWORD", "FT_WEB_SESSION_SECRET"])
        self.assertEqual(values["FT_OPENLIST_DIR"], "/srv/theater/runtime/openlist")
        self.assertEqual(values["FT_PANSOU_DIR"], "/srv/theater/runtime/pansou")
        self.assertEqual(values["FT_LUCKY_DIR"], "/srv/theater/runtime/lucky")
        self.assertEqual(values["FT_TRANSIT_DIR"], "/srv/theater/runtime/_ft_transit")
        self.assertEqual(values["FT_DATA_VOLUME"], "/srv/theater")
        self.assertEqual(values["FT_TRUSTED_PROXY_IP"], "10.20.30.40")
        self.assertEqual(values["FT_NAS_SSH_TARGET"], "theater@10.20.30.40")
        self.assertEqual(values["FT_CASX_URL"], "http://127.0.0.1:6115/api")
        self.assertEqual(values["FT_CASX_ORIGIN"], "http://127.0.0.1:6115")
        self.assertEqual(values["FT_OPENLIST_URL"], "http://127.0.0.1:6245")
        self.assertEqual(
            values["FT_WEBDAV_USER_B64_PREFIX"],
            base64.b64encode(b"reader_one:").decode("ascii"),
        )
        errors, warnings, _meta = wiz.analyze_values(values, template)
        self.assertEqual(errors, [])
        self.assertFalse(any(item["code"] == "example_domain" for item in warnings))
        demo_values, _ = wiz.build_config("demo", template)
        self.assertEqual(demo_values["FT_WEB_DEMO_MODE"], "true")
        self.assertEqual(demo_values["FT_SCHEDULER_OWNER"], "disabled")
        self.assertEqual(demo_values["FT_HOST_LAN_IP"], "127.0.0.1")

    def test_refuse_overwrite_without_force(self):
        with tempfile.TemporaryDirectory() as td:
            env_path = pathlib.Path(td) / ".env"
            env_path.write_text("OLD_KEY=old_value\n", encoding="utf-8")
            os.chmod(env_path, 0o600)
            rc, stdout, stderr = run_cli(
                [
                    "--non-interactive",
                    "--mode",
                    "core",
                    "--out",
                    str(env_path),
                    "--policy",
                    str(pathlib.Path(td) / "ft_policy.json"),
                    "--json",
                ]
            )
            self.assertEqual(rc, 1)
            data = json.loads(stdout)
            self.assertFalse(data["ok"])
            self.assertEqual(data["error"]["code"], "target_exists")
            self.assertEqual(env_path.read_text(encoding="utf-8"), "OLD_KEY=old_value\n")
            self.assertEqual(list(pathlib.Path(td).glob(".env.bak.*")), [])
            self.assertFalse((pathlib.Path(td) / "ft_policy.json").exists())

    def test_force_backup_and_atomic_replace(self):
        with tempfile.TemporaryDirectory() as td:
            env_path = pathlib.Path(td) / ".env"
            env_path.write_text("OLD_KEY=old_value\n", encoding="utf-8")
            os.chmod(env_path, 0o644)
            rc, stdout, stderr, env_path, policy_path = generate_env(
                td, "core", extra_args=["--force"]
            )
            self.assertEqual(rc, 0, stderr)
            data = json.loads(stdout)
            self.assertTrue(data["env_written"])
            backup = pathlib.Path(data["backup"])
            self.assertTrue(backup.is_file())
            self.assertRegex(backup.name, r"^\.env\.bak\.\d{8}-\d{6}$")
            self.assertEqual(backup.read_text(encoding="utf-8"), "OLD_KEY=old_value\n")
            self.assertEqual(stat.S_IMODE(backup.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(env_path.stat().st_mode), 0o600)
            self.assertNotIn("OLD_KEY=old_value", env_path.read_text(encoding="utf-8"))
            self.assertTrue(policy_path.is_file())

    def test_atomic_write_mode_and_no_temp_leftovers(self):
        with tempfile.TemporaryDirectory() as td:
            target = pathlib.Path(td) / "nested" / ".env"
            wiz.atomic_write_text(target, "A=1\n", mode=0o600)
            self.assertEqual(target.read_text(encoding="utf-8"), "A=1\n")
            self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o600)
            leftovers = list(target.parent.glob(".*.tmp"))
            self.assertEqual(leftovers, [])
            wiz.atomic_write_text(target, "B=2\n中文=值\n", mode=0o600)
            self.assertEqual(target.read_text(encoding="utf-8"), "B=2\n中文=值\n")
            self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o600)

    def test_dry_run_writes_nothing_and_masks_secrets(self):
        with tempfile.TemporaryDirectory() as td:
            env_path = pathlib.Path(td) / ".env"
            policy_path = pathlib.Path(td) / "policy_dir" / "ft_policy.json"
            rc, stdout, stderr = run_cli(
                [
                    "--non-interactive",
                    "--mode",
                    "core",
                    "--out",
                    str(env_path),
                    "--policy",
                    str(policy_path),
                    "--dry-run",
                    "--json",
                ]
            )
            self.assertEqual(rc, 0, stderr)
            self.assertFalse(env_path.exists())
            self.assertFalse(policy_path.exists())
            self.assertFalse(policy_path.parent.exists())
            data = json.loads(stdout)
            self.assertTrue(data["dry_run"])
            self.assertFalse(data["env_written"])
            self.assertFalse(data["policy_written"])
            preview = data["masked_preview"]
            self.assertIn("FT_WEB_ADMIN_PASSWORD=***", preview)
            self.assertIn("FT_WEB_SESSION_SECRET=***", preview)
            self.assertIn("FT_WEB_ADMIN_USER=admin", preview)
            self.assertIn("FT_WEB_DEMO_MODE=false", preview)
            for line in preview.splitlines():
                match = re.match(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$", line)
                if match and wiz.is_sensitive_key(match.group(1)) and match.group(2):
                    self.assertEqual(match.group(2), "***", line)
            self.assertEqual(
                data["secrets_generated"],
                ["FT_WEB_ADMIN_PASSWORD", "FT_WEB_SESSION_SECRET"],
            )

    def test_dry_run_text_preview_and_secret_mask(self):
        with tempfile.TemporaryDirectory() as td:
            env_path = pathlib.Path(td) / ".env"
            rc, stdout, stderr = run_cli(
                [
                    "--non-interactive",
                    "--mode",
                    "demo",
                    "--out",
                    str(env_path),
                    "--no-policy",
                    "--dry-run",
                ]
            )
            self.assertEqual(rc, 0, stderr)
            self.assertIn("干跑预览", stdout)
            self.assertIn("FT_WEB_ADMIN_PASSWORD=***", stdout)
            self.assertFalse(env_path.exists())
            masked = wiz.mask_env_content("FT_LLM_API_KEY=userSecretValue123\nOTHER=ok\n")
            self.assertNotIn("userSecretValue123", masked)
            self.assertIn("FT_LLM_API_KEY=***", masked)
            self.assertIn("OTHER=ok", masked)

    def test_noninteractive_english_output_and_no_secrets(self):
        with tempfile.TemporaryDirectory() as td:
            env_path = pathlib.Path(td) / ".env"
            rc, stdout, stderr = run_cli(
                [
                    "--lang",
                    "en",
                    "--non-interactive",
                    "--mode",
                    "demo",
                    "--out",
                    str(env_path),
                    "--no-policy",
                ]
            )
            self.assertEqual(rc, 0, stderr)
            self.assertIn("Configuration generated", stdout)
            self.assertIn("Next steps", stdout)
            values = env_values(env_path)
            self.assertNotIn(values["FT_WEB_ADMIN_PASSWORD"], stdout)
            self.assertNotIn(values["FT_WEB_SESSION_SECRET"], stdout)

    def test_invalid_cli_usage(self):
        with tempfile.TemporaryDirectory() as td:
            rc, stdout, stderr = run_cli(["--non-interactive", "--out", str(pathlib.Path(td) / ".env")])
            self.assertEqual(rc, 2)
            self.assertIn("--mode", stderr)
            rc, stdout, stderr = run_cli(["--json", "--out", str(pathlib.Path(td) / ".env")])
            self.assertEqual(rc, 2)
            self.assertIn("--json", stderr)
            rc, stdout, stderr = run_cli(
                ["--check", str(pathlib.Path(td) / ".env"), "--non-interactive", "--mode", "demo"]
            )
            self.assertEqual(rc, 2)
            self.assertIn("--check", stderr)


class TestInteractive(unittest.TestCase):
    def test_interactive_demo_with_mock_stdin(self):
        with tempfile.TemporaryDirectory() as td:
            env_path = pathlib.Path(td) / ".env"
            policy_path = pathlib.Path(td) / "ft_policy.json"
            inputs = [
                "1",
                "",
                "",
                "",
                "",
                "",
                "",
                "",
                "",
                "",
                "",
                "",
                "",
                "y",
                "",
            ]
            rc, stdout, stderr = run_with_stdin(
                ["--out", str(env_path), "--policy", str(policy_path)],
                "\n".join(inputs) + "\n",
            )
            self.assertEqual(rc, 0, stderr)
            self.assertIn("第 1 步 / 共 4 步", stdout)
            self.assertIn("第 4 步 / 共 4 步", stdout)
            self.assertIn("配置生成完成", stdout)
            self.assertTrue(env_path.is_file())
            self.assertEqual(stat.S_IMODE(env_path.stat().st_mode), 0o600)
            values = env_values(env_path)
            self.assertEqual(values["FT_WEB_DEMO_MODE"], "true")
            self.assertEqual(values["FT_SCHEDULER_OWNER"], "disabled")
            self.assertEqual(values["FT_HOST_LAN_IP"], "127.0.0.1")
            self.assertGreaterEqual(len(values["FT_WEB_ADMIN_PASSWORD"]), 20)
            self.assertGreaterEqual(len(values["FT_WEB_SESSION_SECRET"]), 32)
            self.assertNotIn(values["FT_WEB_ADMIN_PASSWORD"], stdout)
            self.assertNotIn(values["FT_WEB_SESSION_SECRET"], stdout)
            policy = json.loads(policy_path.read_text(encoding="utf-8"))
            self.assertTrue(policy["content_filter"]["enabled"])

    def test_interactive_core_english_with_mock_input(self):
        with tempfile.TemporaryDirectory() as td:
            env_path = pathlib.Path(td) / ".env"
            policy_path = pathlib.Path(td) / "ft_policy.json"
            responses = [
                "",  # base dir
                "",  # host ip (template default)
                "",  # mv domain
                "",  # dav domain
                "",  # public port
                "",  # web port
                "n",  # custom internal ports
                "tmdb_interactive_key_1",
                "",  # admin user
                "",  # admin password auto
                "",  # session secret auto
                "",  # readonly user
                "n",  # no policy
            ]
            out = io.StringIO()
            err = io.StringIO()
            with mock.patch("sys.stdin", io.StringIO("")):
                with mock.patch("builtins.input", side_effect=responses):
                    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                        rc = wiz.main(
                        [
                            "--lang",
                            "en",
                            "--mode",
                            "core",
                            "--out",
                            str(env_path),
                            "--policy",
                            str(policy_path),
                        ]
                    )
            self.assertEqual(rc, 0, err.getvalue())
            stdout = out.getvalue()
            self.assertIn("Step 1 / 4", stdout)
            self.assertIn("Using deployment mode from command line: core", stdout)
            self.assertNotIn("tmdb_interactive_key_1", stdout)
            values = env_values(env_path)
            self.assertEqual(values["FT_SCHEDULER_OWNER"], "worker")
            self.assertEqual(values["FT_WEB_DEMO_MODE"], "false")
            self.assertEqual(values["FT_TMDB_API_KEY"], "tmdb_interactive_key_1")
            self.assertFalse(policy_path.exists())

    def test_interactive_rejects_invalid_inputs_and_reprompts(self):
        with tempfile.TemporaryDirectory() as td:
            env_path = pathlib.Path(td) / ".env"
            policy_path = pathlib.Path(td) / "ft_policy.json"
            responses = [
                "9",                    # invalid mode
                "2",                    # core
                "relative/dir",         # invalid path
                "/srv/app",             # valid base dir
                "8.8.8.8",              # public IP rejected
                "192.168.10.20",        # valid LAN IP
                "http://bad",           # invalid domain
                "mv.home.test",         # valid domain
                "",                     # dav default
                "70000",                # invalid public port
                "9443",                 # valid public port
                "9443",                 # conflicts with public port
                "9080",                 # valid web port
                "y",                    # customize internal ports
                "9080",                 # conflicts with web port
                "6115",                 # valid CASX port
                "",                     # openlist default
                "",                     # webdav default
                "",                     # pansou default
                "",                     # pilot default
                "",                     # proxy admin default
                "",                     # tmdb required
                "replace-me",           # placeholder rejected
                "tmdb_real_key_99",     # valid tmdb
                "admin",                # admin user
                "123",                  # weak password rejected
                "",                     # auto-generate password
                "short",                # short session secret rejected
                "",                     # auto-generate secret
                "admin",                # readonly conflicts with admin user
                "reader_ok",            # valid readonly user
                "y",                    # generate policy
                "maybe",                # invalid boolean
                "false",                # valid boolean
            ]
            rc, stdout, stderr = run_with_stdin(
                ["--out", str(env_path), "--policy", str(policy_path)],
                "\n".join(responses) + "\n",
            )
            self.assertEqual(rc, 0, stderr)
            self.assertGreaterEqual(stdout.count("输入无效"), 10)
            values = env_values(env_path)
            self.assertEqual(values["FT_BASE_DIR"], "/srv/app")
            self.assertEqual(values["FT_HOST_LAN_IP"], "192.168.10.20")
            self.assertEqual(values["FT_MV_DOMAIN"], "mv.home.test")
            self.assertEqual(values["FT_PUBLIC_PORT"], "9443")
            self.assertEqual(values["FT_WEB_PORT"], "9080")
            self.assertEqual(values["FT_CASX_PORT"], "6115")
            self.assertEqual(values["FT_OPENLIST_PORT"], "5245")
            self.assertEqual(values["FT_TMDB_API_KEY"], "tmdb_real_key_99")
            self.assertEqual(values["FT_WEB_ADMIN_USER"], "admin")
            self.assertEqual(values["FT_WEBDAV_READONLY_USER"], "reader_ok")
            self.assertGreaterEqual(len(values["FT_WEB_ADMIN_PASSWORD"]), 20)
            self.assertGreaterEqual(len(values["FT_WEB_SESSION_SECRET"]), 32)
            self.assertEqual(values["FT_SCHEDULER_OWNER"], "worker")
            self.assertNotIn("tmdb_real_key_99", stdout)
            self.assertNotIn(values["FT_WEB_ADMIN_PASSWORD"], stdout)
            policy = json.loads(policy_path.read_text(encoding="utf-8"))
            self.assertFalse(policy["content_filter"]["enabled"])

    def test_interactive_dry_run_writes_nothing(self):
        with tempfile.TemporaryDirectory() as td:
            env_path = pathlib.Path(td) / ".env"
            inputs = ["1"] + [""] * 12
            rc, stdout, stderr = run_with_stdin(
                ["--out", str(env_path), "--dry-run", "--no-policy"],
                "\n".join(inputs) + "\n",
            )
            self.assertEqual(rc, 0, stderr)
            self.assertFalse(env_path.exists())
            self.assertIn("干跑预览", stdout)
            self.assertIn("FT_WEB_ADMIN_PASSWORD=***", stdout)
            self.assertIn("FT_WEB_SESSION_SECRET=***", stdout)


class TestCheckMode(unittest.TestCase):
    def test_check_valid_env_passes_json_and_text(self):
        with tempfile.TemporaryDirectory() as td:
            rc, _stdout, _stderr, env_path, _policy_path = generate_env(td, "core")
            self.assertEqual(rc, 0)
            check_rc, report, stdout, stderr = check_json(env_path)
            self.assertEqual(check_rc, 0, stderr)
            self.assertTrue(report["ok"])
            self.assertEqual(report["schema"], "ft.setup_wizard.check.v1")
            self.assertEqual(report["errors"], [])
            self.assertEqual(report["mode"], "core")
            self.assertEqual(report["parsed_keys"], 72)
            self.assertEqual(report["template_keys"], 72)
            self.assertEqual(report["missing_required"], [])
            self.assertEqual(report["permissions"]["mode"], "0600")
            self.assertTrue(report["permissions"]["ok"])
            self.assertEqual(report["exit_code"], 0)
            text_rc, text_out, text_err = run_cli(["--check", str(env_path)])
            self.assertEqual(text_rc, 0, text_err)
            self.assertIn("结论: 通过", text_out)
            self.assertIn("0600，正常", text_out)

    def test_check_detects_missing_required_and_optional_keys(self):
        with tempfile.TemporaryDirectory() as td:
            rc, _stdout, _stderr, env_path, _policy_path = generate_env(td, "demo")
            self.assertEqual(rc, 0)
            remove_env_key(env_path, "FT_WEB_SESSION_SECRET")
            remove_env_key(env_path, "FT_HOST_LAN_IP")
            remove_env_key(env_path, "FT_PANSOU_CHANNELS")
            check_rc, report, stdout, stderr = check_json(env_path)
            self.assertEqual(check_rc, 1)
            self.assertFalse(report["ok"])
            self.assertIn("FT_WEB_SESSION_SECRET", report["missing_required"])
            self.assertIn("FT_HOST_LAN_IP", report["missing_required"])
            self.assertIn("FT_PANSOU_CHANNELS", report["missing_optional"])
            codes = [item["code"] for item in report["errors"]]
            self.assertIn("missing_key", codes)
            self.assertIn("missing_optional_keys", [item["code"] for item in report["warnings"]])
            self.assertEqual(report["exit_code"], 1)
            self.assertNotIn("Traceback", stderr)

    def test_check_detects_placeholders_and_never_echoes_secrets(self):
        with tempfile.TemporaryDirectory() as td:
            rc, _stdout, _stderr, env_path, _policy_path = generate_env(td, "demo")
            self.assertEqual(rc, 0)
            set_env_line(env_path, "FT_TMDB_API_KEY", "CHANGE_ME")
            set_env_line(env_path, "FT_WEB_ADMIN_PASSWORD", "replace-me")
            set_env_line(env_path, "FT_LLM_API_KEY", "mySuperSecretValue_987")
            check_rc, report, stdout, stderr = check_json(env_path)
            self.assertEqual(check_rc, 1)
            placeholder_keys = [
                item["key"]
                for item in report["errors"]
                if item["code"] == "placeholder_value"
            ]
            self.assertIn("FT_TMDB_API_KEY", placeholder_keys)
            self.assertIn("FT_WEB_ADMIN_PASSWORD", placeholder_keys)
            self.assertNotIn("CHANGE_ME", stdout)
            self.assertNotIn("replace-me", stdout)
            self.assertNotIn("mySuperSecretValue_987", stdout)
            text_rc, text_out, text_err = run_cli(["--check", str(env_path)])
            self.assertEqual(text_rc, 1, text_err)
            self.assertIn("占位符", text_out)
            self.assertNotIn("mySuperSecretValue_987", text_out)
            self.assertNotIn("replace-me", text_out)
            self.assertNotIn("CHANGE_ME", text_out)

    def test_check_detects_open_permissions_0644(self):
        with tempfile.TemporaryDirectory() as td:
            rc, _stdout, _stderr, env_path, _policy_path = generate_env(td, "core")
            self.assertEqual(rc, 0)
            os.chmod(env_path, 0o644)
            check_rc, report, stdout, stderr = check_json(env_path)
            self.assertEqual(check_rc, 1)
            self.assertFalse(report["ok"])
            self.assertEqual(report["permissions"]["mode"], "0644")
            self.assertFalse(report["permissions"]["ok"])
            errors = [item for item in report["errors"] if item["code"] == "invalid_permissions"]
            self.assertEqual(len(errors), 1)
            self.assertIn("0600", errors[0]["message"])
            self.assertEqual(report["exit_code"], 1)

    def test_check_detects_port_conflict_and_invalid_port(self):
        with tempfile.TemporaryDirectory() as td:
            rc, _stdout, _stderr, env_path, _policy_path = generate_env(td, "demo")
            self.assertEqual(rc, 0)
            set_env_line(env_path, "FT_WEB_PORT", "5115")
            set_env_line(env_path, "FT_OPENLIST_PORT", "70000")
            check_rc, report, stdout, stderr = check_json(env_path)
            self.assertEqual(check_rc, 1)
            conflict_errors = [
                item for item in report["errors"] if item["code"] == "port_conflict"
            ]
            self.assertEqual(len(conflict_errors), 1)
            self.assertIn("5115", conflict_errors[0]["message"])
            self.assertIn("FT_CASX_PORT", conflict_errors[0]["message"])
            self.assertIn("FT_WEB_PORT", conflict_errors[0]["message"])
            self.assertEqual(report["port_conflicts"][0]["port"], 5115)
            self.assertEqual(
                sorted(report["port_conflicts"][0]["keys"]),
                ["FT_CASX_PORT", "FT_WEB_PORT"],
            )
            invalid_port_errors = [
                item
                for item in report["errors"]
                if item["code"] == "invalid_port" and item.get("key") == "FT_OPENLIST_PORT"
            ]
            self.assertEqual(len(invalid_port_errors), 1)

    def test_check_detects_scheduler_conflicts(self):
        with tempfile.TemporaryDirectory() as td:
            rc, _stdout, _stderr, env_path, _policy_path = generate_env(td, "demo")
            self.assertEqual(rc, 0)
            set_env_line(env_path, "FT_WEB_DEMO_MODE", "true")
            set_env_line(env_path, "FT_SCHEDULER_OWNER", "worker")
            set_env_line(env_path, "FT_WORKER_INTERVAL_SEC", "10")
            set_env_line(env_path, "FT_WORKER_JOBS", "healthcheck,bogus_job")
            check_rc, report, _stdout, _stderr = check_json(env_path)
            self.assertEqual(check_rc, 1)
            codes = [item["code"] for item in report["errors"]]
            self.assertIn("scheduler_conflict", codes)
            self.assertIn("invalid_worker_interval", codes)
            self.assertIn("invalid_worker_jobs", codes)

    def test_check_detects_invalid_formats_and_readonly_conflict(self):
        with tempfile.TemporaryDirectory() as td:
            rc, _stdout, _stderr, env_path, _policy_path = generate_env(td, "core")
            self.assertEqual(rc, 0)
            set_env_line(env_path, "FT_WEB_DEMO_MODE", "maybe")
            set_env_line(env_path, "FT_SCHEDULER_OWNER", "cron")
            set_env_line(env_path, "FT_LLM_URL", "ftp://bad")
            set_env_line(env_path, "FT_BASE_DIR", "relative/dir")
            set_env_line(env_path, "FT_HOST_LAN_IP", "999.1.1.1")
            set_env_line(env_path, "FT_MV_DOMAIN", "http://bad/")
            set_env_line(env_path, "FT_PUBLIC_SCHEME", "ftp")
            set_env_line(env_path, "FT_WEBDAV_READONLY_USER", "admin")
            check_rc, report, _stdout, _stderr = check_json(env_path)
            self.assertEqual(check_rc, 1)
            pairs = {(item["code"], item.get("key")) for item in report["errors"]}
            self.assertIn(("invalid_bool", "FT_WEB_DEMO_MODE"), pairs)
            self.assertIn(("invalid_scheduler_owner", "FT_SCHEDULER_OWNER"), pairs)
            self.assertIn(("invalid_url", "FT_LLM_URL"), pairs)
            self.assertIn(("invalid_path", "FT_BASE_DIR"), pairs)
            self.assertIn(("invalid_ip", "FT_HOST_LAN_IP"), pairs)
            self.assertIn(("invalid_domain", "FT_MV_DOMAIN"), pairs)
            self.assertIn(("invalid_scheme", "FT_PUBLIC_SCHEME"), pairs)
            self.assertIn(("readonly_user_conflict", "FT_WEBDAV_READONLY_USER"), pairs)

    def test_check_detects_weak_credentials_and_demo_empty_password_warning(self):
        with tempfile.TemporaryDirectory() as td:
            rc, _stdout, _stderr, env_path, _policy_path = generate_env(td, "core")
            self.assertEqual(rc, 0)
            set_env_line(env_path, "FT_WEB_ADMIN_PASSWORD", "123456")
            set_env_line(env_path, "FT_WEB_SESSION_SECRET", "short")
            check_rc, report, _stdout, _stderr = check_json(env_path)
            self.assertEqual(check_rc, 1)
            codes = [item["code"] for item in report["errors"]]
            self.assertIn("weak_password", codes)
            self.assertIn("weak_session_secret", codes)
            # Demo mode with empty admin password is a warning, not a hard error.
            make_rc, _out, _err, env2, _pol = generate_env(td + "/demo2", "demo")
            self.assertEqual(make_rc, 0)
            set_env_line(env2, "FT_WEB_ADMIN_PASSWORD", "")
            check2_rc, report2, _stdout2, _stderr2 = check_json(env2)
            self.assertEqual(check2_rc, 0)
            self.assertTrue(report2["ok"])
            self.assertIn(
                "web_admin_password_empty_demo",
                [item["code"] for item in report2["warnings"]],
            )

    def test_check_corrupt_file_is_tolerated(self):
        with tempfile.TemporaryDirectory() as td:
            env_path = pathlib.Path(td) / ".env"
            env_path.write_bytes(
                b"\x00\xff\xfeGARBAGE WITHOUT EQUALS\nBROKENLINE\n=no_key\n"
                b"FT_WEB_DEMO_MODE=maybe\n\x00\n"
            )
            os.chmod(env_path, 0o600)
            check_rc, report, stdout, stderr = check_json(env_path)
            self.assertEqual(check_rc, 1)
            self.assertFalse(report["ok"])
            warning_codes = [item["code"] for item in report["warnings"]]
            self.assertIn("nul_bytes", warning_codes)
            self.assertIn("invalid_encoding", warning_codes)
            self.assertIn("malformed_line", warning_codes)
            self.assertGreaterEqual(len(report["malformed_lines"]), 2)
            self.assertIn("missing_key", [item["code"] for item in report["errors"]])
            self.assertNotIn("Traceback", stdout + stderr)
            self.assertEqual(report["exit_code"], 1)

    def test_check_missing_file_and_directory_are_clean_errors(self):
        with tempfile.TemporaryDirectory() as td:
            missing = pathlib.Path(td) / "no-such.env"
            check_rc, report, stdout, stderr = check_json(missing)
            self.assertEqual(check_rc, 2)
            self.assertFalse(report["ok"])
            self.assertEqual(report["errors"][0]["code"], "file_not_found")
            self.assertEqual(report["exit_code"], 2)
            self.assertNotIn("Traceback", stdout + stderr)
            dir_rc, dir_report, _out, _err = check_json(pathlib.Path(td))
            self.assertEqual(dir_rc, 2)
            self.assertEqual(dir_report["errors"][0]["code"], "not_a_file")
            text_rc, text_out, _text_err = run_cli(["--check", str(missing)])
            self.assertEqual(text_rc, 2)
            self.assertIn("不存在", text_out)

    def test_parse_env_text_tolerates_export_quotes_duplicates_and_garbage(self):
        parsed = wiz.parse_env_text(
            'export FOO="bar baz"\n'
            "QUOTED='single'\n"
            "DUP=1\n"
            "DUP=2\n"
            "BAD LINE\n"
            "=missing_key\n"
            "# comment=ignored\n"
        )
        self.assertEqual(parsed["values"]["FOO"], "bar baz")
        self.assertEqual(parsed["values"]["QUOTED"], "single")
        self.assertEqual(parsed["values"]["DUP"], "2")
        self.assertEqual(parsed["duplicates"], ["DUP"])
        self.assertEqual(len(parsed["malformed"]), 2)
        self.assertNotIn("# comment", parsed["values"])


class TestCliSubprocess(unittest.TestCase):
    def test_cli_roundtrip_with_subprocess(self):
        with tempfile.TemporaryDirectory() as td:
            env_path = pathlib.Path(td) / ".env"
            policy_path = pathlib.Path(td) / "ft_policy.json"
            gen = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    str(SCRIPT),
                    "--non-interactive",
                    "--mode",
                    "demo",
                    "--out",
                    str(env_path),
                    "--policy",
                    str(policy_path),
                    "--json",
                ],
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(gen.returncode, 0, gen.stderr)
            data = json.loads(gen.stdout)
            self.assertTrue(data["ok"])
            self.assertTrue(env_path.is_file())
            check = subprocess.run(
                [sys.executable, "-B", str(SCRIPT), "--check", str(env_path), "--json"],
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(check.returncode, 0, check.stderr)
            report = json.loads(check.stdout)
            self.assertTrue(report["ok"])
            self.assertEqual(report["permissions"]["mode"], "0600")

    def test_cli_interactive_with_piped_stdin(self):
        with tempfile.TemporaryDirectory() as td:
            env_path = pathlib.Path(td) / ".env"
            inputs = ["1"] + [""] * 12
            proc = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    str(SCRIPT),
                    "--out",
                    str(env_path),
                    "--no-policy",
                ],
                input="\n".join(inputs) + "\n",
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("配置生成完成", proc.stdout)
            self.assertTrue(env_path.is_file())
            self.assertEqual(stat.S_IMODE(env_path.stat().st_mode), 0o600)
            self.assertFalse((pathlib.Path(td) / "ft_policy.json").exists())


if __name__ == "__main__":
    unittest.main()
