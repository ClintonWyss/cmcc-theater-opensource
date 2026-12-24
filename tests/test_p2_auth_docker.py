#!/usr/bin/env python3
"""Deterministic regression tests for P2-4: trusted-proxy XFF parsing and Docker secret hygiene."""
from __future__ import annotations

import os
import pathlib
import re
import sys
import unittest
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from starlette.requests import Request as StarletteRequest  # noqa: E402

from fastapi.testclient import TestClient  # noqa: E402

from web.backend import auth, config_service  # noqa: E402
from web.backend.main import app as web_app  # noqa: E402


def _make_request(peer: str | None, xff: str | None = None) -> StarletteRequest:
    headers: list[tuple[bytes, bytes]] = []
    if xff is not None:
        headers.append((b"x-forwarded-for", xff.encode("utf-8")))
    scope = {
        "type": "http",
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": "/",
        "raw_path": b"/",
        "query_string": b"",
        "root_path": "",
        "headers": headers,
        "client": (peer, 1234) if peer else None,
        "server": ("testserver", 80),
    }
    return StarletteRequest(scope)


def _dockerignore_pattern_regex(pattern: str) -> re.Pattern[str]:
    """Translate a gitignore-style .dockerignore pattern (subset used by this repo) to regex."""
    pat = pattern.strip().lstrip("/")
    if pat.endswith("/"):
        pat = pat.rstrip("/")
    has_slash = "/" in pat
    out: list[str] = []
    idx = 0
    while idx < len(pat):
        ch = pat[idx]
        if ch == "*":
            if idx + 1 < len(pat) and pat[idx + 1] == "*":
                idx += 2
                if idx < len(pat) and pat[idx] == "/":
                    idx += 1
                    out.append("(?:.*/)?")
                else:
                    out.append(".*")
                continue
            out.append("[^/]*")
        elif ch == "?":
            out.append("[^/]")
        else:
            out.append(re.escape(ch))
        idx += 1
    body = "".join(out)
    if has_slash:
        return re.compile(rf"^{body}$")
    return re.compile(rf"^(?:.*/)?{body}$")


def _dockerignore_ignored(rel_path: str, lines: list[str]) -> bool:
    """Evaluate last-match-wins .dockerignore semantics including parent-directory matches."""
    rel = rel_path.strip("/")
    parts = rel.split("/")
    candidates = [rel] + ["/".join(parts[:i]) for i in range(1, len(parts))]
    ignored = False
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        negated = line.startswith("!")
        pattern = line[1:] if negated else line
        regex = _dockerignore_pattern_regex(pattern)
        if any(regex.match(candidate) for candidate in candidates):
            ignored = not negated
    return ignored


class TestTrustedProxyXffParsing(unittest.TestCase):
    def test_forged_first_hop_rotation_is_ignored(self):
        with mock.patch.dict(
            os.environ,
            {"FT_TRUSTED_PROXY_IP": "172.16.0.0/12,10.0.0.0/8"},
            clear=False,
        ):
            headers = [
                "1.1.1.1, 203.0.113.5",
                "2.2.2.2, 203.0.113.5",
                "3.3.3.3, 203.0.113.5",
                "4.4.4.4, 203.0.113.5, 172.18.0.2",
                "attacker.example, 203.0.113.5, 10.0.0.7, 172.18.0.2",
            ]
            for xff in headers:
                self.assertEqual(
                    auth.extract_client_ip(_make_request("172.18.0.2", xff)),
                    "203.0.113.5",
                    xff,
                )

    def test_multilevel_trusted_proxy_chain_right_to_left(self):
        with mock.patch.dict(
            os.environ,
            {"FT_TRUSTED_PROXY_IP": "172.16.0.0/12,10.0.0.0/8"},
            clear=False,
        ):
            self.assertEqual(
                auth.extract_client_ip(
                    _make_request("172.18.0.2", "evil, 203.0.113.5, 172.18.0.2")
                ),
                "203.0.113.5",
            )
            self.assertEqual(
                auth.extract_client_ip(
                    _make_request("10.0.0.2", "1.1.1.1, 203.0.113.9, 10.0.0.5, 172.18.0.3")
                ),
                "203.0.113.9",
            )

    def test_cidr_ipv4_ipv6_and_untrusted_peer_ignores_xff(self):
        with mock.patch.dict(
            os.environ,
            {
                "FT_TRUSTED_PROXY_IP": (
                    "127.0.0.1,10.0.0.0/8,172.16.0.0/12,::1/128,fd00::/8"
                )
            },
            clear=False,
        ):
            # IPv4 single IP, IPv4 CIDR, IPv6 single IP and IPv6 CIDR peers are trusted.
            self.assertEqual(
                auth.extract_client_ip(_make_request("127.0.0.1", "198.51.100.1, 10.1.2.3")),
                "198.51.100.1",
            )
            self.assertEqual(
                auth.extract_client_ip(_make_request("10.9.8.7", "198.51.100.2, 172.20.0.1")),
                "198.51.100.2",
            )
            self.assertEqual(
                auth.extract_client_ip(_make_request("::1", "2001:db8::5, fd00::2")),
                "2001:db8::5",
            )
            self.assertEqual(
                auth.extract_client_ip(_make_request("fd00::1", "192.0.2.9")),
                "192.0.2.9",
            )
            # IPv6 output is normalized to compressed lowercase form.
            self.assertEqual(
                auth.extract_client_ip(
                    _make_request("::1", "2001:0db8:0000:0000:0000:0000:0000:0001")
                ),
                "2001:db8::1",
            )
            # Non-trusted peers must ignore XFF completely.
            self.assertEqual(
                auth.extract_client_ip(_make_request("192.0.2.50", "1.2.3.4")),
                "192.0.2.50",
            )
            self.assertEqual(
                auth.extract_client_ip(_make_request("testclient", "1.2.3.4")),
                "testclient",
            )

    def test_invalid_trusted_proxy_entries_are_ignored_without_crashing(self):
        with mock.patch.dict(
            os.environ,
            {"FT_TRUSTED_PROXY_IP": "not-an-ip, 10.0.0.0/8, 300.300.300.300/24"},
            clear=False,
        ):
            self.assertEqual(
                auth.extract_client_ip(_make_request("10.1.1.1", "203.0.113.7, 10.1.1.2")),
                "203.0.113.7",
            )
        with mock.patch.dict(
            os.environ,
            {"FT_TRUSTED_PROXY_IP": "garbage, ,"},
            clear=False,
        ):
            self.assertEqual(
                auth.extract_client_ip(_make_request("10.0.0.2", "1.2.3.4")),
                "10.0.0.2",
            )
        with mock.patch.dict(os.environ, {"FT_TRUSTED_PROXY_IP": ""}, clear=False):
            self.assertEqual(
                auth.extract_client_ip(_make_request("10.0.0.2", "1.2.3.4")),
                "10.0.0.2",
            )

    def test_malformed_empty_and_all_trusted_xff_falls_back_to_peer(self):
        with mock.patch.dict(
            os.environ,
            {"FT_TRUSTED_PROXY_IP": "10.0.0.0/8,172.16.0.0/12"},
            clear=False,
        ):
            cases = [
                "",
                "   ",
                "not-an-ip",
                "203.0.113.5, garbage",
                "203.0.113.5,,172.18.0.1",
                "10.1.1.1, 172.18.0.1",
                "1.2.3.4:80",
            ]
            for xff in cases:
                self.assertEqual(
                    auth.extract_client_ip(_make_request("10.0.0.2", xff)),
                    "10.0.0.2",
                    f"malformed XFF should fall back to peer: {xff!r}",
                )


class TestLoginRateLimitXffApi(unittest.TestCase):
    def setUp(self):
        auth.reset_login_rate_limiter()
        self._env_patch = mock.patch.dict(
            os.environ,
            {
                "FT_WEB_DEMO_MODE": "true",
                "FT_WEB_ADMIN_USER": "admin",
                "FT_WEB_ADMIN_PASSWORD": "",
                "FT_WEB_SESSION_SECRET": "p2-4-unit-test-signing-key-2026",
                "FT_TRUSTED_PROXY_IP": "172.16.0.0/12,10.0.0.0/8",
                "FT_WEB_LOGIN_MAX_ATTEMPTS": "5",
                "FT_WEB_LOGIN_WINDOW_SEC": "60",
                "FT_WEB_LOGIN_LOCKOUT_SEC": "60",
            },
            clear=False,
        )
        self._env_patch.start()
        self.client = TestClient(web_app, client=("172.18.0.2", 50000))

    def tearDown(self):
        self._env_patch.stop()
        auth.reset_login_rate_limiter()

    def test_forged_xff_first_hop_rotation_still_locks_same_client_bucket(self):
        statuses: list[int] = []
        for idx in range(5):
            resp = self.client.post(
                "/api/auth/login",
                json={"username": "admin", "password": f"wrong-{idx}"},
                headers={"X-Forwarded-For": f"{idx + 1}.{idx + 1}.{idx + 1}.{idx + 1}, 203.0.113.5"},
            )
            statuses.append(resp.status_code)
            if resp.status_code == 429:
                self.assertGreaterEqual(int(resp.headers.get("retry-after", "0")), 1)
                self.assertIn("登录失败次数过多", resp.json()["detail"])
        self.assertEqual(statuses[:4], [401, 401, 401, 401])
        self.assertEqual(statuses[4], 429)

        # Rotating the forged left-most hop again cannot bypass the lockout.
        still_locked = self.client.post(
            "/api/auth/login",
            json={"username": "admin", "password": auth.DEMO_DEFAULT_PASSWORD},
            headers={"X-Forwarded-For": "9.9.9.9, 203.0.113.5"},
        )
        self.assertEqual(still_locked.status_code, 429)

        # A different real client (right-most untrusted hop) gets its own bucket.
        other_client = self.client.post(
            "/api/auth/login",
            json={"username": "admin", "password": "wrong-other"},
            headers={"X-Forwarded-For": "1.1.1.1, 203.0.113.6"},
        )
        self.assertEqual(other_client.status_code, 401)

    def test_multilevel_trusted_chain_uses_real_client_for_limiter_key(self):
        resp = self.client.post(
            "/api/auth/login",
            json={"username": "admin", "password": "wrong-chain"},
            headers={"X-Forwarded-For": "evil, 203.0.113.8, 172.18.0.9"},
        )
        self.assertEqual(resp.status_code, 401)
        self.assertEqual(list(auth._FAILED_ATTEMPTS.keys()), ["203.0.113.8"])


class TestTrustedProxyConfigValidation(unittest.TestCase):
    def test_accepts_single_multi_ip_and_cidr_values(self):
        for value in (
            "",
            "192.0.2.10",
            "192.0.2.0/24",
            "::1",
            "::1/128",
            "127.0.0.1,10.0.0.0/8,172.16.0.0/12,::1/128",
            " 127.0.0.1 , 172.16.0.0/12 , ",
        ):
            config_service.validate_config_value("FT_TRUSTED_PROXY_IP", value)

    def test_rejects_invalid_entries(self):
        for value in (
            "not-an-ip",
            "192.0.2.10; allow all",
            "127.0.0.1,not-an-ip",
            "127.0.0.1,10.0.0.0/99",
            ",,",
        ):
            with self.assertRaises(ValueError, msg=value):
                config_service.validate_config_value("FT_TRUSTED_PROXY_IP", value)


class TestDockerSecretHygieneContracts(unittest.TestCase):
    def test_dockerignore_excludes_all_gitignored_secrets_and_runtime_state(self):
        lines = (REPO_ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
        joined = "\n".join(lines)
        for required_pattern in (
            "configs/llm.env",
            "configs/client/client-ops.json",
            "configs/policy/ft_policy.json",
            "configs/nginx/mv-public-only.conf",
            ".admin_pw",
            ".session_token",
            ".openlist_token",
            ".backup_passphrase",
            "*.key",
            "*.pem",
            "*.p12",
            "*.pfx",
            ".env",
            ".env.*",
            "!.env.example",
            "_fill/",
            "data/",
            "logs/",
            ".venv/",
            "node_modules/",
        ):
            self.assertIn(required_pattern, joined, f"missing .dockerignore pattern: {required_pattern}")

        ignored_paths = [
            "configs/llm.env",
            "configs/client/client-ops.json",
            "configs/policy/ft_policy.json",
            "configs/nginx/mv-public-only.conf",
            "configs/nginx/public-deny.inc",
            ".admin_pw",
            ".admin-password",
            ".session_token",
            ".openlist_token",
            ".webdav_probe_auth",
            ".backup_passphrase",
            ".backup_age_recipient",
            ".panel_pw",
            ".llm_env",
            "secrets.json",
            "host.key",
            "certs/server.pem",
            "client.p12",
            "client.pfx",
            "bundle.crt",
            "backup.age",
            "payload.enc",
            "private.secret",
            ".env",
            ".env.local",
            ".env.production",
            "nested/.env",
            "_fill/writer.lock",
            "data/app.db",
            "logs/app.log",
            ".venv/bin/python",
            "node_modules/pkg/index.js",
            "web/frontend/node_modules/pkg/index.js",
            "runtime/openlist/data.db",
            "nginx-public/mv-public-only.conf",
            "ft_policy.json",
            "web/dist/index.html",
            "tests/test_web_console.py",
            "docs/README.md",
        ]
        for path in ignored_paths:
            self.assertTrue(
                _dockerignore_ignored(path, lines),
                f".dockerignore must exclude {path}",
            )

        allowed_paths = [
            ".env.example",
            "configs/llm.env.example",
            "configs/client/client-ops.example.json",
            "configs/policy/ft_policy.example.json",
            "configs/nginx/mv-public-only.conf.template",
            "configs/nginx/render-nginx.sh",
            "configs/nginx/nginx-public-loader.conf",
            "configs/nginx/public-deny.inc.example",
            "web/frontend/package.json",
            "web/backend/auth.py",
            "scripts/ft_verify.py",
        ]
        for path in allowed_paths:
            self.assertFalse(
                _dockerignore_ignored(path, lines),
                f".dockerignore must NOT exclude {path}",
            )

    def test_dockerfiles_use_explicit_config_whitelist_not_broad_copy(self):
        dockerfiles = {
            "web": REPO_ROOT / "docker" / "web" / "Dockerfile",
            "worker": REPO_ROOT / "docker" / "worker" / "Dockerfile",
        }
        expected_sources = {
            "web": {
                "configs/nginx/render-nginx.sh",
                "configs/nginx/mv-public-only.conf.template",
            },
            "worker": {
                "configs/policy/ft_policy.example.json",
                "configs/llm.env.example",
            },
        }
        forbidden_exact = {
            "configs/llm.env",
            "configs/client/client-ops.json",
            "configs/policy/ft_policy.json",
            "configs/nginx/mv-public-only.conf",
            "configs/nginx/public-deny.inc",
        }
        for kind, path in dockerfiles.items():
            text = path.read_text(encoding="utf-8")
            self.assertNotRegex(
                text,
                r"(?m)^\s*COPY\s+configs/?\s+/app/configs/?\s*$",
                f"{kind} Dockerfile still has broad COPY configs/ /app/configs/",
            )
            copy_sources = set(
                re.findall(r"(?m)^\s*COPY\s+(configs/\S+)\s+/app/configs/\S+\s*$", text)
            )
            self.assertEqual(
                copy_sources,
                expected_sources[kind],
                f"{kind} Dockerfile config whitelist mismatch",
            )
            self.assertFalse(copy_sources & forbidden_exact)
            for rel in copy_sources:
                self.assertTrue((REPO_ROOT / rel).is_file(), f"COPY source missing: {rel}")
                self.assertFalse(
                    _dockerignore_ignored(
                        rel,
                        (REPO_ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines(),
                    ),
                    f"COPY source unexpectedly ignored by .dockerignore: {rel}",
                )

        web_text = dockerfiles["web"].read_text(encoding="utf-8")
        self.assertIn("COPY configs/nginx/render-nginx.sh /app/configs/nginx/render-nginx.sh", web_text)
        self.assertIn(
            "COPY configs/nginx/mv-public-only.conf.template /app/configs/nginx/mv-public-only.conf.template",
            web_text,
        )


if __name__ == "__main__":
    unittest.main()
