#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""W8-4 security P2 regressions: W3-1-F07/F08/F09.

All tests are isolated and fail-closed: every network primitive is blocked in setUp;
HTTP paths are exercised through explicit in-process fakes only.
"""
from __future__ import annotations

import contextlib
import errno
import io
import json
import os
import pathlib
import socket
import stat
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"
for _p in (str(REPO_ROOT), str(SCRIPTS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from lib import ft_clients, ft_llm_gate  # noqa: E402
import ft_relay_pipeline  # noqa: E402
from web.backend import action_runner, config_service  # noqa: E402


class FailClosedCase(unittest.TestCase):
    """Block urlopen/opener/socket for every test; fakes must be patched explicitly."""

    def setUp(self) -> None:
        super().setUp()

        def _blocked(*_args, **_kwargs):
            raise AssertionError("network access is forbidden in unit tests")

        patches = [
            mock.patch("urllib.request.urlopen", side_effect=_blocked),
            mock.patch("urllib.request.OpenerDirector.open", side_effect=_blocked),
            mock.patch.object(socket, "create_connection", side_effect=_blocked),
            mock.patch.object(socket.socket, "connect", side_effect=_blocked),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)


@contextlib.contextmanager
def isolated_config_env(root: pathlib.Path, content: str):
    fill = root / "_fill"
    fill.mkdir(parents=True, exist_ok=True)
    envp = root / ".env"
    envp.write_text(content, encoding="utf-8")
    os.chmod(envp, 0o600)
    with mock.patch.dict(
        os.environ,
        {
            "FT_BASE_DIR": str(root),
            "FT_STATE_DIR": str(fill),
            "FT_ENV_FILE": str(envp),
        },
        clear=False,
    ):
        yield envp, fill


class FakeResponse:
    def __init__(self, body: bytes = b"ok", status: int = 200):
        self._body = body
        self.status = status

    def read(self, _n: int = -1) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False


class TestW3F07UrlSsrfAndRedirects(FailClosedCase):
    def test_config_url_validation_matrix(self):
        bad_schemes = (
            "file:///etc/passwd",
            "ftp://example.com/x",
            "javascript:alert(1)",
            "gopher://example.com/x",
            "http://user:pass@example.com/x",
            "http:///missing-host",
            "http://example.com/bad path",
            "http://example.com/x#frag",
        )
        for key in sorted(config_service._URL_KEYS):
            for bad in bad_schemes:
                with self.assertRaises(ValueError, msg=f"{key}={bad!r}"):
                    config_service.validate_config_value(key, bad)

        for good in (
            "http://127.0.0.1:5115/api",
            "http://casx:5115/api",
            "https://10.0.0.5:5245",
            "http://openlist:5245",
            "http://[::1]:5245",
        ):
            config_service.validate_config_value("FT_CASX_URL", good)

        for bad in (
            "http://evil.example.com/api",
            "http://169.254.169.254/latest/meta-data",
            "http://0.0.0.0:5115",
        ):
            with self.assertRaises(ValueError, msg=bad):
                config_service.validate_config_value("FT_CASX_URL", bad)

        config_service.validate_config_value("FT_LLM_URL", "https://api.openai.com/v1/chat/completions")
        config_service.validate_config_value("FT_PANSOU_EDGE_URL", "")
        for bad in (
            "http://127.0.0.1:5245/api",
            "http://10.0.0.5:5245",
            "http://169.254.169.254/latest/meta-data",
            "http://localhost:8080/x",
            "http://internal.local/x",
        ):
            with self.assertRaises(ValueError, msg=bad):
                config_service.validate_config_value("FT_LLM_URL", bad)

    def test_update_config_blocks_internal_url_rewrite_and_llm_host_switch(self):
        with tempfile.TemporaryDirectory(prefix="ft-w84-f07-") as td:
            root = pathlib.Path(td)
            content = (
                "FT_MV_DOMAIN=mv.example.com\n"
                "FT_LLM_URL=https://api.openai.com/v1/chat/completions\n"
                "FT_LLM_API_KEY=unit-test-ephemeral-key\n"
            )
            with isolated_config_env(root, content) as (envp, _fill):
                with self.assertRaises(ValueError):
                    config_service.update_config(
                        {"FT_CASX_URL": "http://127.0.0.1:9999/api"}, demo_mode=False
                    )
                with self.assertRaises(ValueError):
                    config_service.update_config(
                        {"FT_LLM_URL": "https://evil.example.com/v1/chat/completions"},
                        demo_mode=False,
                    )
                self.assertIn("https://api.openai.com/v1/chat/completions", envp.read_text(encoding="utf-8"))

                same_host = config_service.update_config(
                    {"FT_LLM_URL": "https://api.openai.com/v1/chat/completions?api-version=2026"},
                    demo_mode=False,
                )
                self.assertEqual(same_host["updated"], ["FT_LLM_URL"])

                switched = config_service.update_config(
                    {
                        "FT_LLM_URL": "https://api2.example.com/v1/chat/completions",
                        "FT_LLM_API_KEY": "unit-test-new-ephemeral-key",
                    },
                    demo_mode=False,
                )
                self.assertEqual(set(switched["updated"]), {"FT_LLM_URL", "FT_LLM_API_KEY"})
                self.assertIn("api2.example.com", envp.read_text(encoding="utf-8"))

    def test_action_runner_rejects_unsafe_urls_and_uses_no_redirect_opener(self):
        with mock.patch.object(
            action_runner, "_open_no_redirect", side_effect=AssertionError("must not open")
        ):
            res = action_runner._probe_http_service("file:///etc/passwd")
            self.assertFalse(res["ok"])
            self.assertEqual(res["status_code"], 0)
            res = action_runner._probe_http_service("http://evil.example.com/health")
            self.assertFalse(res["ok"])
            with mock.patch.dict(os.environ, {"FT_PANSOU_URL": "file:///etc/passwd"}):
                out = action_runner._run_live_pansou_search("测试影片")
                self.assertEqual(out["rc"], 1)

        self.assertIsNone(action_runner._NoRedirect().redirect_request(None, None, None, None, None, None))

        with mock.patch.object(action_runner, "_open_no_redirect", return_value=FakeResponse(b"ok")) as opener:
            res = action_runner._probe_http_service("http://127.0.0.1:5115/api/health")
            self.assertTrue(res["ok"])
            self.assertEqual(res["status_code"], 200)
            opener.assert_called_once()

    def test_llm_gate_rejects_unsafe_url_and_blocks_redirect_leak(self):
        files = [{"name": "奥德赛.2026.2160p.mkv", "size": 20 * 1024 ** 3}]
        with tempfile.TemporaryDirectory(prefix="ft-w84-llm-") as td:
            root = pathlib.Path(td)
            with mock.patch.multiple(
                ft_llm_gate,
                CACHE_FILE=str(root / "cache.json"),
                STATS_FILE=str(root / "stats.json"),
                LLM_ENV_FILE=str(root / "llm_env"),
            ):
                for bad in (
                    "file:///etc/passwd",
                    "http://127.0.0.1:5245/api",
                    "http://169.254.169.254/latest/meta-data",
                    "https://user:pass@api.example.com/v1",
                ):
                    with mock.patch.object(
                        ft_llm_gate,
                        "_load_llm_config",
                        return_value=("unit-test-ephemeral-bearer", bad, "model"),
                    ), mock.patch.object(
                        ft_llm_gate, "_open_no_redirect", side_effect=AssertionError("must not call")
                    ):
                        res = ft_llm_gate.verify_candidate(
                            "奥德赛",
                            share_url="https://yun.139.com/shareweb/#/w/i/TESTW84",
                            share_note="奥德赛 (2026)",
                            files=files,
                            year=2026,
                            cat="电影",
                            use_llm=True,
                        )
                        self.assertEqual(res.get("llm_status"), "invalid_llm_url")
                        self.assertNotIn(
                            "unit-test-ephemeral-bearer", json.dumps(res, ensure_ascii=False)
                        )

                good_url = "https://api.example.com/v1/chat/completions"
                redirect = urllib.error.HTTPError(
                    good_url, 302, "Found", {"Location": "https://evil.example.net/steal"}, None
                )
                with mock.patch.object(
                    ft_llm_gate,
                    "_load_llm_config",
                    return_value=("unit-test-ephemeral-bearer", good_url, "model"),
                ), mock.patch.object(
                    ft_llm_gate, "_open_no_redirect", side_effect=redirect
                ) as opener:
                    res = ft_llm_gate.verify_candidate(
                        "奥德赛",
                        share_url="https://yun.139.com/shareweb/#/w/i/TESTW84",
                        share_note="奥德赛 (2026)",
                        files=files,
                        year=2026,
                        cat="电影",
                        use_llm=True,
                    )
                    self.assertEqual(res.get("llm_status"), "HTTPError")
                    self.assertNotIn(
                        "unit-test-ephemeral-bearer", json.dumps(res, ensure_ascii=False)
                    )
                    req = opener.call_args[0][0]
                    self.assertEqual(req.full_url, good_url)
                    self.assertEqual(
                        req.get_header("Authorization"), "Bearer unit-test-ephemeral-bearer"
                    )

                self.assertIsNone(ft_llm_gate._NoRedirect().redirect_request(None, None, None, None, None, None))

    def test_ft_clients_validate_internal_base_and_no_redirect(self):
        for cls in (ft_clients.CasxClient, ft_clients.OpenListClient):
            for bad in (
                "file:///etc/passwd",
                "ftp://127.0.0.1/api",
                "http://evil.example.com/api",
                "http://169.254.169.254/api",
                "http://user:pass@127.0.0.1:5115/api",
            ):
                with self.assertRaises(ValueError, msg=f"{cls.__name__}:{bad}"):
                    cls(base=bad)

        with tempfile.TemporaryDirectory(prefix="ft-w84-clients-") as td:
            root = pathlib.Path(td)
            tok = root / "token"
            tok.write_text("unit-test-ephemeral-token", encoding="utf-8")
            client = ft_clients.CasxClient(
                base="http://127.0.0.1:5115/api",
                token_file=str(tok),
                pw_file=str(root / "pw"),
            )
            with mock.patch.object(
                ft_clients, "_open_no_redirect", return_value=FakeResponse(b'{"ok": true}')
            ) as opener:
                status, data = client.request("GET", "/health", _retry=False)
                self.assertEqual(status, 200)
                self.assertEqual(data, {"ok": True})
                req = opener.call_args[0][0]
                self.assertEqual(req.full_url, "http://127.0.0.1:5115/api/health")
                self.assertEqual(req.get_header("Authorization"), "Bearer unit-test-ephemeral-token")

            with self.assertRaises(ValueError):
                client.request("GET", "http://evil.example.com/x", _retry=False)

            redirect = urllib.error.HTTPError(
                "http://127.0.0.1:5115/api/health",
                302,
                "Found",
                {"Location": "https://evil.example.net/steal"},
                io.BytesIO(b""),
            )
            with mock.patch.object(ft_clients, "_open_no_redirect", side_effect=redirect):
                status, _body = client.request("GET", "/health", _retry=False)
                self.assertEqual(status, 302)

            ol = ft_clients.OpenListClient(
                base="http://127.0.0.1:5245",
                token_file=str(tok),
                pw_file=str(root / "pw"),
            )
            with self.assertRaises(ValueError):
                ol.request("POST", "//evil.example.com/api/fs/list")

        self.assertIsNone(ft_clients._NoRedirect().redirect_request(None, None, None, None, None, None))


class TestW3F08EnvAtomicPermissions(FailClosedCase):
    def test_atomic_write_creates_0600_backup_and_replaces(self):
        with tempfile.TemporaryDirectory(prefix="ft-w84-env-") as td:
            root = pathlib.Path(td)
            original = "FT_MV_DOMAIN=mv.example.com\nFT_PUBLIC_PORT=8443\n"
            with isolated_config_env(root, original) as (envp, _fill):
                res = config_service.update_config(
                    {"FT_MV_DOMAIN": "mv-atomic.example.com"}, demo_mode=False
                )
                self.assertEqual(res["updated"], ["FT_MV_DOMAIN"])
                self.assertEqual(stat.S_IMODE(envp.stat().st_mode), 0o600)
                text = envp.read_text(encoding="utf-8")
                self.assertIn("FT_MV_DOMAIN=mv-atomic.example.com", text)
                self.assertIn("FT_PUBLIC_PORT=8443", text)
                backup = root / ".env.bak"
                self.assertTrue(backup.is_file())
                self.assertEqual(stat.S_IMODE(backup.stat().st_mode), 0o600)
                self.assertEqual(backup.read_text(encoding="utf-8"), original)
                self.assertEqual(list(root.glob(".env.tmp.*")), [])

    def test_fchmod_failure_on_atomic_temp_file_fails_closed(self):
        with tempfile.TemporaryDirectory(prefix="ft-w84-env-") as td:
            root = pathlib.Path(td)
            original = "FT_MV_DOMAIN=mv.example.com\n"
            with isolated_config_env(root, original) as (envp, _fill):
                real_fchmod = os.fchmod
                calls = {"n": 0}

                def flaky_fchmod(fd, mode):
                    calls["n"] += 1
                    # 1: lock file (tolerated), 2: backup file (must succeed), 3: .env temp (must fail)
                    if calls["n"] >= 3:
                        raise OSError(errno.EPERM, "fchmod denied")
                    return real_fchmod(fd, mode)

                with mock.patch("web.backend.config_service.os.fchmod", side_effect=flaky_fchmod):
                    with self.assertRaises(PermissionError):
                        config_service.update_config(
                            {"FT_MV_DOMAIN": "mv-denied.example.com"}, demo_mode=False
                        )
                self.assertEqual(envp.read_text(encoding="utf-8"), original)
                self.assertEqual(stat.S_IMODE(envp.stat().st_mode), 0o600)
                self.assertEqual(list(root.glob(".env.tmp.*")), [])

    def test_inplace_fallback_fchmod_failure_fails_closed_and_never_truncates_zero(self):
        with tempfile.TemporaryDirectory(prefix="ft-w84-env-") as td:
            root = pathlib.Path(td)
            original = "FT_MV_DOMAIN=mv.example.com\nFT_PUBLIC_PORT=8443\n"
            with isolated_config_env(root, original) as (envp, _fill):
                real_replace = os.replace
                real_fchmod = os.fchmod
                calls = {"fchmod": 0, "truncate": []}

                def fake_replace(src, dst):
                    if pathlib.Path(dst).resolve() == envp.resolve():
                        raise OSError(errno.EBUSY, "Device or resource busy", str(src), str(dst))
                    return real_replace(src, dst)

                def flaky_fchmod(fd, mode):
                    calls["fchmod"] += 1
                    if calls["fchmod"] >= 3:
                        raise OSError(errno.EPERM, "fchmod denied on bind mount")
                    return real_fchmod(fd, mode)

                with mock.patch("web.backend.config_service.os.replace", side_effect=fake_replace), \
                     mock.patch("web.backend.config_service.os.fchmod", side_effect=flaky_fchmod):
                    with self.assertRaises(PermissionError):
                        config_service.update_config(
                            {"FT_MV_DOMAIN": "mv-fallback-denied.example.com"}, demo_mode=False
                        )
                self.assertEqual(envp.read_text(encoding="utf-8"), original)
                self.assertEqual(stat.S_IMODE(envp.stat().st_mode), 0o600)
                self.assertEqual(list(root.glob(".env.tmp.*")), [])

                # Now succeed through the bind-mount fallback; verify no ftruncate(0) window.
                def record_ftruncate(fd, length):
                    calls["truncate"].append(length)
                    return real_ftruncate(fd, length)

                real_ftruncate = os.ftruncate
                with mock.patch("web.backend.config_service.os.replace", side_effect=fake_replace), \
                     mock.patch("web.backend.config_service.os.ftruncate", side_effect=record_ftruncate):
                    res = config_service.update_config(
                        {"FT_MV_DOMAIN": "mv-fallback-ok.example.com"}, demo_mode=False
                    )
                self.assertEqual(res["updated"], ["FT_MV_DOMAIN"])
                self.assertNotIn(0, calls["truncate"])
                self.assertTrue(calls["truncate"])
                self.assertIn("mv-fallback-ok.example.com", envp.read_text(encoding="utf-8"))
                self.assertEqual(stat.S_IMODE(envp.stat().st_mode), 0o600)
                backup = root / ".env.bak"
                self.assertTrue(backup.is_file())
                self.assertEqual(backup.read_text(encoding="utf-8"), original)

    def test_concurrent_updates_are_serialized_by_same_flock(self):
        with tempfile.TemporaryDirectory(prefix="ft-w84-env-") as td:
            root = pathlib.Path(td)
            original = "FT_MV_DOMAIN=mv.example.com\nFT_PUBLIC_PORT=8443\n"
            with isolated_config_env(root, original) as (envp, _fill):
                real_read = config_service._read_env_file
                first_read = threading.Event()
                release_first = threading.Event()
                count_lock = threading.Lock()
                calls = {"n": 0}

                def slow_first_read(path):
                    with count_lock:
                        calls["n"] += 1
                        idx = calls["n"]
                    if idx == 1:
                        first_read.set()
                        release_first.wait(3)
                    return real_read(path)

                results = {}

                def worker(name, key, value):
                    results[name] = config_service.update_config({key: value}, demo_mode=False)

                with mock.patch.object(config_service, "_read_env_file", side_effect=slow_first_read):
                    t1 = threading.Thread(
                        target=worker, args=("t1", "FT_MV_DOMAIN", "mv-concurrent-a.example.com")
                    )
                    t2 = threading.Thread(
                        target=worker, args=("t2", "FT_PUBLIC_PORT", "9443")
                    )
                    t1.start()
                    self.assertTrue(first_read.wait(3))
                    t2.start()
                    time.sleep(0.2)
                    release_first.set()
                    t1.join(5)
                    t2.join(5)
                self.assertFalse(t1.is_alive())
                self.assertFalse(t2.is_alive())
                self.assertEqual(results["t1"]["updated"], ["FT_MV_DOMAIN"])
                self.assertEqual(results["t2"]["updated"], ["FT_PUBLIC_PORT"])
                text = envp.read_text(encoding="utf-8")
                self.assertIn("FT_MV_DOMAIN=mv-concurrent-a.example.com", text)
                self.assertIn("FT_PUBLIC_PORT=9443", text)


class TestW3F09RelayDownloadSanitization(FailClosedCase):
    def test_transit_name_and_contained_child_reject_escape(self):
        for bad in ("", ".", "..", "../evil.mkv", "/etc/passwd", "a/b.mkv", "a\\b.mkv", "\x00x", "x\ny"):
            with self.assertRaises(ValueError, msg=repr(bad)):
                ft_relay_pipeline._safe_transit_name(bad)
        with tempfile.TemporaryDirectory(prefix="ft-w84-relay-") as td:
            root = pathlib.Path(td)
            base = root / "raw"
            base.mkdir()
            self.assertEqual(
                ft_relay_pipeline._contained_child(base, "movie.mkv"),
                (base / "movie.mkv").resolve(),
            )
            outside = root / "outside.mkv"
            outside.write_text("sentinel", encoding="utf-8")
            os.symlink(outside, base / "link.mkv")
            with self.assertRaises(ValueError):
                ft_relay_pipeline._contained_child(base, "link.mkv")

    def test_download_rejects_malicious_cloud_names(self):
        with tempfile.TemporaryDirectory(prefix="ft-w84-relay-") as td:
            raw = pathlib.Path(td) / "raw"
            calls = []

            def fake_ol(method, path, payload=None, timeout=30):
                calls.append((method, path, payload))
                if path == "/api/fs/list":
                    return {"code": 200, "data": {"content": [{"name": "..", "is_dir": True}]}}
                return {"code": 200, "data": {}}

            with mock.patch.object(ft_relay_pipeline, "openlist_request", side_effect=fake_ol):
                with self.assertRaises(ValueError):
                    ft_relay_pipeline.download_cloud_transit_to_local("/115/_ft_transit/job1", raw)
            self.assertEqual(list(raw.iterdir()), [])

    def test_raw_url_allowlist_and_curl_proto_flags(self):
        for good in (
            "https://cdn.115.com/path/movie.mkv?sig=abc",
            "https://x.115cdn.net/path/movie.mkv",
            "https://api.guangyapan.com/v1/file",
            "https://mcloud.139.com/file",
            "https://download4.caiyun.feixin.10086.cn/file",
        ):
            self.assertTrue(ft_relay_pipeline._is_allowed_transit_raw_url(good), good)
        for bad in (
            "file:///etc/passwd",
            "http://cdn.115.com/x",
            "https://evil.example.com/x",
            "https://115.com.evil.com/x",
            "https://user:pass@cdn.115.com/x",
            "https://cdn.115.com:8443/x",
            "https://cdn.115.com/x\n",
        ):
            self.assertFalse(ft_relay_pipeline._is_allowed_transit_raw_url(bad), bad)

        with tempfile.TemporaryDirectory(prefix="ft-w84-relay-") as td:
            raw = pathlib.Path(td) / "raw"

            def fake_bad(method, path, payload=None, timeout=30):
                if path == "/api/fs/list":
                    return {
                        "code": 200,
                        "data": {"content": [{"name": "movie.mkv", "is_dir": False, "size": 4}]},
                    }
                if path == "/api/fs/get":
                    return {"code": 200, "data": {"raw_url": "file:///etc/passwd"}}
                return {"code": 200, "data": {}}

            with mock.patch.object(ft_relay_pipeline, "openlist_request", side_effect=fake_bad), \
                 mock.patch.object(
                     ft_relay_pipeline.subprocess,
                     "run",
                     side_effect=AssertionError("curl must not run for unsafe URL"),
                 ) as run_mock:
                with self.assertRaises(ValueError):
                    ft_relay_pipeline.download_cloud_transit_to_local("/115/_ft_transit/job1", raw)
                run_mock.assert_not_called()

            raw_url = "https://cdn.115.com/path/movie.mkv?sig=abc"

            def fake_good(method, path, payload=None, timeout=30):
                if path == "/api/fs/list":
                    return {
                        "code": 200,
                        "data": {"content": [{"name": "movie.mkv", "is_dir": False, "size": 4}]},
                    }
                if path == "/api/fs/get":
                    return {"code": 200, "data": {"raw_url": raw_url}}
                return {"code": 200, "data": {}}

            captured = {}

            def fake_run(cmd, **_kwargs):
                captured["cmd"] = list(cmd)
                out_idx = cmd.index("-o") + 1
                pathlib.Path(cmd[out_idx]).write_bytes(b"DATA")
                return mock.Mock(returncode=0, stdout="", stderr="")

            with mock.patch.object(ft_relay_pipeline, "openlist_request", side_effect=fake_good), \
                 mock.patch.object(ft_relay_pipeline.subprocess, "run", side_effect=fake_run):
                res = ft_relay_pipeline.download_cloud_transit_to_local("/115/_ft_transit/job1", raw)
            self.assertTrue(res["ok"])
            self.assertEqual(res["total_bytes"], 4)
            cmd = captured["cmd"]
            self.assertIn("--proto", cmd)
            self.assertEqual(cmd[cmd.index("--proto") + 1], "=https")
            self.assertIn("--proto-redir", cmd)
            self.assertEqual(cmd[cmd.index("--proto-redir") + 1], "=https")
            self.assertEqual(cmd[cmd.index("--max-redirs") + 1], "0")
            self.assertEqual(cmd[-1], raw_url)


if __name__ == "__main__":
    unittest.main()
