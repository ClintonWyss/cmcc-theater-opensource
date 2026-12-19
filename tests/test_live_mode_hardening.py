#!/usr/bin/env python3
"""Red-to-Green regression tests for Live mode hardening (S1/S2/S3).

Verifies every confirmed audit defect with real execution against isolated
temporary directories and local stubs (zero host/NAS mutation).
"""
from __future__ import annotations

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

from web.backend import action_runner, exit_codes, state_reader  # noqa: E402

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


class TestS1DeploymentConfigAndAuth(unittest.TestCase):
    def test_compose_pins_casx_v109_no_duplicate_ports_and_clean_plugins(self):
        compose_text = (REPO_ROOT / "docker" / "docker-compose.yml").read_text(encoding="utf-8")
        self.assertNotIn("ozoo0/cloud-auto-save-x:latest", compose_text)
        self.assertIn("ozoo0/cloud-auto-save-x:v1.0.9", compose_text)

        # Default ft-web mounts must support retained live features (.env & _fill:rw)
        self.assertIn("../_fill:/app/_fill:rw", compose_text)
        self.assertIn("../.env:/app/.env:rw", compose_text)

        # No hardcoded third-party resource-site plugin defaults
        for site in ("dygang", "ikantv", "meitizy", "aipan"):
            self.assertNotIn(site, compose_text, f"Third-party plugin {site} must not be enabled by default")

        # Validate zero duplicate port bindings for both unset and custom FT_HOST_LAN_IP
        try:
            import yaml

            doc = yaml.safe_load(compose_text)
            svc_ports = {svc: (cfg.get("ports") or []) for svc, cfg in (doc.get("services") or {}).items()}
        except ImportError:
            # Pure-stdlib fallback when system python3 runs without PyYAML (e.g., pre-commit)
            svc_ports = {}
            cur_svc = None
            in_ports = False
            for raw_ln in compose_text.splitlines():
                m_svc = re.match(r"^  ([a-zA-Z0-9_-]+):\s*$", raw_ln)
                if m_svc:
                    cur_svc = m_svc.group(1)
                    svc_ports[cur_svc] = []
                    in_ports = False
                    continue
                if cur_svc and re.match(r"^    ports:\s*$", raw_ln):
                    in_ports = True
                    continue
                if cur_svc and in_ports:
                    m_port = re.match(r'^      -\s*["\']?([^"\']+)["\']?\s*$', raw_ln)
                    if m_port:
                        svc_ports[cur_svc].append(m_port.group(1))
                    elif not raw_ln.strip().startswith("#"):
                        in_ports = False

        for lan_ip in ("127.0.0.1", "192.0.2.10"):
            for svc, ports in svc_ports.items():
                expanded = []
                for p in ports:
                    s = str(p)
                    s = re.sub(r"\$\{FT_HOST_LAN_IP:-[^}]*\}", lan_ip, s)
                    s = re.sub(r"\$\{[A-Za-z0-9_]+:-([^}]*)\}", r"\1", s)
                    expanded.append(s)
                dups = [x for x in set(expanded) if expanded.count(x) > 1]
                self.assertEqual(dups, [], f"Duplicate port binding in {svc} (lan_ip={lan_ip}): {dups}")

    def test_render_nginx_handles_dollar_password_without_shell_expansion(self):
        with tempfile.TemporaryDirectory(prefix="ft-test-nginx-dollar-") as td:
            env_file = pathlib.Path(td) / ".env"
            out_dir = pathlib.Path(td) / "out"
            env_file.write_text(
                "\n".join([
                    "FT_MV_DOMAIN=mv.example.com",
                    "FT_DAV_DOMAIN=dav.example.com",
                    "FT_PUBLIC_PORT=8443",
                    "FT_WEBDAV_READONLY_USER=media_reader",
                    "FT_WEB_ADMIN_PASSWORD=Pass$var123$(id)`uname`",
                ]) + "\n",
                encoding="utf-8",
            )
            env = {
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "FT_ENV_FILE": str(env_file),
                "FT_NGINX_OUT_DIR": str(out_dir),
            }
            proc = subprocess.run(
                ["bash", str(REPO_ROOT / "configs" / "nginx" / "render-nginx.sh")],
                env=env,
                capture_output=True,
                text=True,
                timeout=20,
            )
            self.assertEqual(proc.returncode, 0, f"render-nginx.sh crashed on $ password: {proc.stderr}")
            conf = (out_dir / "mv-public-only.conf").read_text(encoding="utf-8")
            self.assertNotIn("${FT_", conf)
            self.assertIn("server_name mv.example.com;", conf)

    @unittest.skipUnless(HAS_FASTAPI, "FastAPI/httpx installed only in .venv runtime")
    def test_auth_verify_credentials_supports_utf8_chinese_password(self):
        with mock.patch.dict(
            os.environ,
            {
                "FT_WEB_DEMO_MODE": "false",
                "FT_WEB_ADMIN_USER": "管理员",
                "FT_WEB_ADMIN_PASSWORD": "测试密码$2026",
            },
            clear=False,
        ):
            ok, reason = auth.verify_credentials("管理员", "测试密码$2026")
            self.assertTrue(ok, f"UTF-8 login failed: {reason}")
            bad_ok, _ = auth.verify_credentials("管理员", "错误密码")
            self.assertFalse(bad_ok)

    @unittest.skipUnless(HAS_FASTAPI, "FastAPI/httpx installed only in .venv runtime")
    def test_login_endpoint_utf8_password_and_rate_limit_429(self):
        if hasattr(auth, "reset_login_rate_limiter"):
            auth.reset_login_rate_limiter()
        with mock.patch.dict(
            os.environ,
            {
                "FT_WEB_DEMO_MODE": "false",
                "FT_WEB_ADMIN_USER": "admin",
                "FT_WEB_ADMIN_PASSWORD": "中文密码$888",
                "FT_WEB_SESSION_SECRET": "test-secret-utf8-ratelimit-2026",
            },
            clear=False,
        ):
            client = TestClient(web_app, raise_server_exceptions=False)
            # UTF-8 login must succeed with 200 (never 500 TypeError)
            r_ok = client.post("/api/auth/login", json={"username": "admin", "password": "中文密码$888"})
            self.assertEqual(r_ok.status_code, 200, f"Expected 200 on UTF-8 password, got {r_ok.status_code}: {r_ok.text}")

            # Burst wrong passwords must trigger 429 Too Many Requests
            codes = []
            last_resp = None
            for idx in range(10):
                last_resp = client.post("/api/auth/login", json={"username": "admin", "password": f"wrong-{idx}"})
                codes.append(last_resp.status_code)
            self.assertIn(429, codes, f"Expected HTTP 429 rate limit in burst attempts, got: {codes}")
            assert last_resp is not None
            if last_resp.status_code == 429:
                self.assertIn("retry-after", {k.lower() for k in last_resp.headers})

    def test_watchdog_native_preview_has_no_hardcoded_host_hashes_and_fails_closed(self):
        src = (SCRIPTS_DIR / "ft_watchdog_native_preview.py").read_text(encoding="utf-8")
        self.assertNotIn("c380eb2469e6613cf5dc7b7787e711f8", src)
        self.assertNotIn("2bee2c510aeae27ed49e0f3b39eb27f5", src)
        self.assertNotIn("bb21ababc6a08e1a2a23323790edf770", src)
        self.assertNotIn("useDramaTaskLauncher-BmJ0wbUS.js", src)

        import ft_watchdog_native_preview as np

        with mock.patch.dict(
            os.environ,
            {
                "FT_NATIVE_PREVIEW_IMAGE": "",
                "FT_NATIVE_PREVIEW_IMAGE_ID": "",
                "FT_NATIVE_PREVIEW_BINARY_SHA256": "",
                "FT_NATIVE_PREVIEW_BUNDLE_SHA256": "",
                "FT_NATIVE_PREVIEW_BUNDLE_PATH": "",
            },
            clear=False,
        ):
            with self.assertRaises(np.NativePreviewError) as ctx:
                np.check_fingerprint(
                    {
                        "containerId": "a" * 64,
                        "imageId": "sha256:" + "b" * 64,
                        "configuredImage": "ozoo0/cloud-auto-save-x:v1.0.9",
                        "binarySha256": "c" * 64,
                        "frontendBundleSha256": "d" * 64,
                        "apiOrigin": "http://127.0.0.1:5115",
                    }
                )
            self.assertEqual(ctx.exception.code, "native_preview_fingerprint_unconfigured")


class TestS2LiveModeLocksUrlsAndHonestUI(unittest.TestCase):
    def test_action_runner_writer_lock_inherits_owner_to_child_mutation_lock(self):
        with tempfile.TemporaryDirectory(prefix="ft-test-lock-inherit-") as td:
            child_code = "\n".join([
                "import os, sys",
                f"sys.path.insert(0, {str(SCRIPTS_DIR)!r})",
                "from lib.ft_safety import mutation_lock",
                "owner = os.environ.get('FT_WRITER_OWNER')",
                "assert owner, 'FT_WRITER_OWNER missing in child env'",
                "with mutation_lock(timeout=2):",
                "    print('LOCK_INHERITED_OK')",
            ])
            with mock.patch.dict(
                os.environ,
                {"FT_BASE_DIR": td, "FT_STATE_DIR": os.path.join(td, "_fill"), "FT_PROJECT_ROOT": td},
                clear=False,
            ):
                t0 = time.monotonic()
                res = action_runner._run_allowlisted(
                    [sys.executable, "-c", child_code],
                    timeout=8,
                    needs_writer_lock=True,
                    extra_env={"FT_BASE_DIR": td, "FT_PROJECT_ROOT": td},
                )
                elapsed = time.monotonic() - t0
            self.assertEqual(res["rc"], 0, f"Child deadlocked or failed: {res}")
            self.assertIn("LOCK_INHERITED_OK", res["stdout"])
            self.assertLess(elapsed, 4.0)

    def test_healthcheck_cli_json_flag_without_path_succeeds(self):
        import ft_healthcheck as hc

        with tempfile.TemporaryDirectory(prefix="ft-test-hc-json-") as td:
            out_json = os.path.join(td, "default_health.json")
            with mock.patch.dict(os.environ, {"_FT_HC_NO_LOCK": "1", "FT_HEALTH_JSON_DEFAULT": out_json}, clear=False), \
                 mock.patch.object(hc, "run_core_checks", lambda ctx: None), \
                 mock.patch.object(hc, "run_library_checks", lambda ctx: None), \
                 mock.patch.object(hc, "run_platform_checks", lambda ctx: None), \
                 mock.patch.object(hc, "run_ops_checks", lambda add, proj: None):
                rc = hc.main(["--json"])
            self.assertEqual(rc, 0)
            self.assertTrue(os.path.isfile(out_json))

    def test_core_scripts_do_not_hardcode_127_0_0_1_service_urls(self):
        core_scripts = [
            "scripts/ft_healthcheck.py",
            "scripts/ft_p0_probe.py",
            "scripts/ft_feishu_vod.py",
            "scripts/ft_relay_pipeline.py",
            "scripts/ft_strm_guard.py",
            "scripts/ft_multisrc.py",
            "scripts/ft_stall_audit.py",
            "scripts/ft_gapscan.py",
            "scripts/ft_patrol.py",
            "scripts/ft_chart_sync.py",
            "scripts/ft_offline_waterfall.py",
            "scripts/ft_restricted_recheck.py",
            "scripts/casx_autopilot.py",
            "scripts/casx_bulk.py",
            "scripts/ft_completed_scan.py",
            "scripts/ft_varietygate.py",
            "scripts/ft_yeargate.py",
            "scripts/lagwatch.py",
            "scripts/stale_scan.py",
            "scripts/ft_watchdog_native_preview.py",
        ]
        bad = []
        rx = re.compile(r"127\.0\.0\.1:(?:5115|5245|5246|17080)")
        for rel in core_scripts:
            text = (REPO_ROOT / rel).read_text(encoding="utf-8")
            for idx, ln in enumerate(text.splitlines(), 1):
                stripped = ln.strip()
                if stripped.startswith("#"):
                    continue
                if rx.search(ln):
                    bad.append(f"{rel}:{idx}: {stripped[:80]}")
        self.assertEqual(bad, [], f"Hardcoded loopback service URLs remain: {bad}")

    def test_emoji_sanitizer_strips_combining_keycap_u20e3(self):
        raw = "1\uFE0F\u20E3 \U0001F3AC 测试结果 \u2705"
        cleaned = exit_codes.sanitize_text(raw)
        self.assertNotIn("\u20E3", cleaned)
        self.assertNotIn("\uFE0F", cleaned)
        self.assertIsNone(exit_codes.EMOJI_RE.search(cleaned))
        self.assertIn("测试结果", cleaned)

    def test_live_overview_never_hardcodes_ok_without_probe_data(self):
        with tempfile.TemporaryDirectory(prefix="ft-test-empty-live-") as td:
            with mock.patch.dict(
                os.environ,
                {"FT_BASE_DIR": td, "FT_STATE_DIR": os.path.join(td, "_fill")},
                clear=False,
            ):
                ov = state_reader.read_live_overview()
            by_id = {n["id"]: n for n in ov["topology"]["nodes"]}
            for nid in ("pansou", "openlist", "casx", "nginx", "cdn139", "strm"):
                self.assertEqual(
                    by_id[nid]["status"],
                    "unknown",
                    f"Node {nid} must be 'unknown' without telemetry, got {by_id[nid]}",
                )

    def test_live_media_pipeline_reads_relay_ledger_and_no_ghost_tabs(self):
        with tempfile.TemporaryDirectory(prefix="ft-test-media-live-") as td:
            fill = pathlib.Path(td) / "_fill"
            fill.mkdir(parents=True)
            (fill / "relay_ledger.json").write_text(
                json.dumps(
                    {
                        "schema": "ft.relay_ledger.v1",
                        "jobs": {
                            "job-1": {
                                "job_id": "job-1",
                                "title": "测试剧集",
                                "state": "UPLOADING",
                                "priority": "high",
                                "media_type": "tv",
                                "estimated_bytes": 4 * (1024 ** 3),
                            }
                        },
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            with mock.patch.dict(
                os.environ,
                {"FT_BASE_DIR": td, "FT_STATE_DIR": str(fill)},
                clear=False,
            ):
                media = state_reader.read_live_media_pipeline()
            self.assertIn("available_statuses", media)
            self.assertNotIn("airing", media["available_statuses"])
            self.assertEqual(len(media["relay_queue"]), 1)
            self.assertEqual(media["relay_queue"][0]["job_id"], "job-1")
            self.assertTrue(any(m["status"] == "relaying" for m in media["media_items"]))

    def test_live_host_only_actions_fail_closed_honestly_without_host_mounts(self):
        with tempfile.TemporaryDirectory(prefix="ft-test-honest-live-") as td:
            fill = pathlib.Path(td) / "_fill"
            fill.mkdir(parents=True)
            with mock.patch.dict(
                os.environ,
                {"FT_BASE_DIR": td, "FT_STATE_DIR": str(fill), "FT_DATA_DIR": os.path.join(td, "data")},
                clear=False,
            ):
                r_pilot_on = action_runner.run_pilot_toggle(True, demo_mode=False)
                r_pilot_off = action_runner.run_pilot_toggle(False, demo_mode=False)
                r_strm = action_runner.run_strm_publish(demo_mode=False)
                r_relay_exec = action_runner.run_relay_pipeline(dry_run=False, demo_mode=False)
                r_vod_enq = action_runner.run_vod_request("enqueue", "星海测试", demo_mode=False)

            for name, res in (
                ("pilot_on", r_pilot_on),
                ("pilot_off", r_pilot_off),
                ("strm_publish", r_strm),
                ("relay_exec", r_relay_exec),
                ("vod_enqueue", r_vod_enq),
            ):
                self.assertEqual(res["rc"], 78, f"{name} must fail closed with rc=78 without host prerequisites, got {res}")

    def test_compliance_no_zero_rating_contradiction_in_docs_and_ui(self):
        targets = [
            REPO_ROOT / "README.md",
            REPO_ROOT / ".env.example",
            REPO_ROOT / "docs" / "ARCHITECTURE.md",
            REPO_ROOT / "configs" / "nginx" / "mv-public-only.conf.template",
            REPO_ROOT / "web" / "backend" / "demo_provider.py",
            REPO_ROOT / "web" / "backend" / "state_reader.py",
            REPO_ROOT / "web" / "frontend" / "src" / "components" / "TopologyGraph.tsx",
        ]
        rx = re.compile(r"免流|zero-?rat", re.I)
        hits = []
        for path in targets:
            for idx, ln in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                if rx.search(ln):
                    hits.append(f"{path.relative_to(REPO_ROOT)}:{idx}")
        self.assertEqual(hits, [], f"Contradictory zero-rating terms remain: {hits}")


if __name__ == "__main__":
    unittest.main()
