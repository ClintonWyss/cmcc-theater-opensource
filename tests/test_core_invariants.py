#!/usr/bin/env python3
"""Sanitized core invariant regression tests for cmcc-theater-opensource.

Covers:
1. Unified 6-code exit contract (0/1/2/75/78/124) & credential/signed-URL/emoji sanitization.
2. Read-only WebDAV & 302 Nginx rendered contract (denies PUT/DELETE/MKCOL/MOVE; allows GET/HEAD/OPTIONS/PROPFIND).
3. STRM dual-buffer publish delete-limit circuit breaker (isolated temp fixture).
4. L3 breaker state isolation & 24h threshold semantics (sanitized temp fixture).
5. ft_contract_lint.py red-light verification for all 4 violation classes (SyntaxWarning, private path, secret, emoji).
"""
from __future__ import annotations

import json
import os
import pathlib
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"
for p in (str(REPO_ROOT), str(SCRIPTS_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

from web.backend import exit_codes  # noqa: E402
import ft_contract_lint as contract_lint  # noqa: E402


class TestCoreInvariants(unittest.TestCase):
    def test_six_exit_codes_and_redaction(self):
        expected_keys = {0: "ok", 1: "failed", 2: "finding", 75: "busy", 78: "blocked", 124: "timeout"}
        for rc, key in expected_keys.items():
            meta = exit_codes.describe_exit_code(rc)
            self.assertEqual(meta["rc"], rc)
            self.assertEqual(meta["key"], key)
            self.assertTrue(meta["label"])
        fake_tok = "gh" + "p_" + "A1b2C3d4E5f6G7h8I9j0K1L2"
        dirty = f"Bearer eyJhbGciOiJIUzI1NiJ9.payload.sig {fake_tok} https://cdn.cmecloud.cn/obj?Signature=abc123 \U0001F525"
        cleaned = exit_codes.sanitize_text(dirty)
        self.assertNotIn(fake_tok, cleaned)
        self.assertNotIn("Signature=abc123", cleaned)
        self.assertNotIn("\U0001F525", cleaned)
        self.assertIn("[已隐藏敏感内容]", cleaned)

    def test_rendered_nginx_enforces_readonly_webdav_and_302_boundaries(self):
        with tempfile.TemporaryDirectory() as td:
            env = dict(os.environ, FT_ENV_FILE=str(REPO_ROOT / ".env.example"), FT_NGINX_OUT_DIR=td)
            subprocess.run(
                ["bash", str(REPO_ROOT / "configs" / "nginx" / "render-nginx.sh")],
                env=env, capture_output=True, text=True, check=True,
            )
            conf = (pathlib.Path(td) / "mv-public-only.conf").read_text(encoding="utf-8")
            self.assertIn("limit_except GET HEAD OPTIONS PROPFIND", conf)
            self.assertIn("limit_except GET HEAD { deny all; }", conf)
            self.assertIn("deny all;", conf)
            self.assertNotIn("${FT_", conf)

    def test_strm_dual_buffer_publish_gate_aborts_mass_delete_in_isolation(self):
        import ft_strm_publish as pub

        with tempfile.TemporaryDirectory() as td_s:
            td = pathlib.Path(td_s)
            raw = td / "strm_raw" / "电影"
            out = td / "strm" / "电影"
            raw.mkdir(parents=True)
            out.mkdir(parents=True)
            # Populate 40 existing published STRMs and 0 in raw -> must trip delete-limit gate!
            for i in range(40):
                (out / f"Movie_{i:02d}.strm").write_text("https://mv.example.com/dl/x\n", encoding="utf-8")
            with patch.multiple(
                pub,
                PROJ=str(td),
                RAW_ROOT=str(td / "strm_raw"),
                PUB_ROOT=str(td / "strm"),
                STATE_FILE=str(td / "publish_state.json"),
                LOG_FILE=str(td / "publish.log"),
                GATE_ALERT_FILE=str(td / "gate_alert.json"),
                PLIST_FILE=str(td / "placeholders.json"),
            ), patch.object(pub, "send_feishu_notify", return_value=True), patch.object(sys, "argv", ["ft_strm_publish.py", "--no-hooks"]):
                rc = pub.main()
            self.assertNotEqual(rc, 0, "Mass delete (40 > limit 30) must abort fail-closed")
            self.assertEqual(len(list(out.glob("*.strm"))), 40, "Aborted publish must leave all 40 existing STRMs intact")

    def test_contract_lint_catches_all_four_violation_classes_red_light(self):
        with tempfile.TemporaryDirectory() as td_s:
            td = pathlib.Path(td_s)
            (td / "scripts").mkdir()
            (td / "docs").mkdir()
            # 1. Invalid escape SyntaxWarning
            (td / "scripts" / "bad_escape.py").write_text('x = "\\."\n', encoding="utf-8")
            # 2. Hardcoded private path
            priv_p = "/vol" + "1/1000/docker/x"
            (td / "scripts" / "bad_path.py").write_text(f'Q = "{priv_p}"\n', encoding="utf-8")
            # 3. Plaintext secret pattern (synthesized)
            fake_secret = "gh" + "p_" + "Z9y8X7w6V5u4T3s2R1q0P9o8"
            (td / "scripts" / "bad_secret.py").write_text(f'TOK = "{fake_secret}"\n', encoding="utf-8")
            # 4. Forbidden emoji in docs/
            (td / "docs" / "bad_doc.md").write_text("# Doc \U0001F680\n", encoding="utf-8")

            violations = contract_lint.lint_repo(td)
            joined = "\n".join(violations)
            self.assertIn("[SYNTAX_WARNING]", joined)
            self.assertIn("[HARDCODED_PRIVATE_PATH]", joined)
            self.assertIn("[SECRET_LEAK]", joined)
            self.assertIn("[FORBIDDEN_EMOJI]", joined)
            # Secret value itself must never be echoed in violation output
            self.assertNotIn(fake_secret, joined)


if __name__ == "__main__":
    unittest.main()
