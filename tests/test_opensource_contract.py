#!/usr/bin/env python3
"""Open-source baseline contract & zero-leak regression tests (stdlib unittest)."""
import os
import pathlib
import py_compile
import re
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))


class TestOpenSourceContract(unittest.TestCase):
    def test_ft_env_defaults_and_formatting(self):
        from lib import ft_env

        self.assertEqual(ft_env.format_public_origin("mv.example.com", 443, "https"), "https://mv.example.com")
        self.assertEqual(ft_env.format_public_origin("mv.example.com", 8443, "https"), "https://mv.example.com:8443")
        self.assertTrue(pathlib.Path(ft_env.base_dir()).is_dir())

    def test_ft_common_self_tests(self):
        from lib import ft_common

        self.assertTrue(ft_common.run_self_tests())

    def test_offline_plan_dry_run(self):
        sys.path.insert(0, str(SCRIPTS_DIR / "client"))
        import ft_offline_plan

        plan = ft_offline_plan.build_plan("Sample Movie 2026")
        self.assertEqual(plan["schema"], "ft.offline.plan.v1")
        self.assertEqual(plan["mode"], "dry_run")
        self.assertFalse(plan["executed"])

    def test_nginx_template_renders_cleanly(self):
        with tempfile.TemporaryDirectory() as td:
            env = dict(os.environ, FT_ENV_FILE=str(REPO_ROOT / ".env.example"), FT_NGINX_OUT_DIR=td)
            res = subprocess.run(
                ["bash", str(REPO_ROOT / "configs" / "nginx" / "render-nginx.sh")],
                env=env,
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertIn("Rendered", res.stdout)
            conf = (pathlib.Path(td) / "mv-public-only.conf").read_text(encoding="utf-8")
            self.assertNotIn("${FT_", conf)
            self.assertIn("server_name mv.example.com;", conf)
            self.assertIn("server_name dav.example.com;", conf)
            self.assertTrue((pathlib.Path(td) / "public-deny.inc").is_file())

    def test_all_python_files_compile(self):
        for py_file in sorted(REPO_ROOT.rglob("*.py")):
            py_compile.compile(str(py_file), doraise=True)

    def test_zero_secret_leaks(self):
        secret_re = re.compile(
            r"(ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|sk-[A-Za-z0-9]{20,}|"
            r"AKIA[0-9A-Z]{16}|AGE-SECRET-KEY-1[0-9A-Z]{40,}|"
            r"-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----|"
            r"open\.feishu\.cn/open-apis/bot/v2/hook/[A-Za-z0-9-]+|"
            r"api\.telegram\.org/bot\d+:[A-Za-z0-9_-]+|"
            r"\boc_[0-9a-f]{24,}\b)"
        )
        # Skip test file & pre-commit hook which define detection regexes
        skip = {
            pathlib.Path("tests/test_opensource_contract.py"),
            pathlib.Path("scripts/git-hooks/pre-commit"),
            pathlib.Path("scripts/client/ft_offsite_sync.py"),
        }
        hits = []
        for f in sorted(REPO_ROOT.rglob("*")):
            if not f.is_file():
                continue
            rel = f.relative_to(REPO_ROOT)
            if rel in skip or ".git" in rel.parts or "__pycache__" in rel.parts:
                continue
            text = f.read_text(encoding="utf-8", errors="ignore")
            for idx, line in enumerate(text.splitlines(), 1):
                if secret_re.search(line):
                    hits.append(f"{rel}:{idx}")
        self.assertEqual(hits, [], f"Potential secret leak detected: {hits}")


if __name__ == "__main__":
    unittest.main()
