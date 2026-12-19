#!/usr/bin/env python3
"""Deterministic contract lint gate for cmcc-theater-opensource.

Enforces 4 repository-wide invariants with actionable fix instructions:
1. SYNTAX_WARNING: Zero SyntaxError / SyntaxWarning / invalid escape sequences across all Python files.
2. HARDCODED_PRIVATE_PATH: Zero private NAS mount paths (e.g. /vol1/1000) in tracked files.
3. SECRET_LEAK: Zero plaintext tokens, webhooks, or private keys in tracked files.
4. FORBIDDEN_EMOJI: Zero Unicode Emoji characters in docs, web UI, web backend, or CI configs.
"""
from __future__ import annotations

import argparse
import os
import pathlib
import re
import sys
import warnings

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
IGNORED_DIRS = {".git", "__pycache__", ".venv", "venv", "node_modules", "dist", ".mypy_cache", ".pytest_cache"}
BINARY_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp", ".ico", ".woff", ".woff2", ".gz", ".zip", ".db", ".sqlite"}

_P_GH = "gh" + "p_"
_P_GHPAT = "github_" + "pat_"
_P_SK = "sk" + "-"
_P_AKIA = "AK" + "IA"
_P_AGE = "AGE-SECRET-" + "KEY-1"
_P_VOL = "/vol" + "1/1000"

SECRET_RE = re.compile(
    rf"({_P_GH}[A-Za-z0-9]{{20,}}|{_P_GHPAT}[A-Za-z0-9_]{{20,}}|{_P_SK}[A-Za-z0-9]{{20,}}|"
    rf"{_P_AKIA}[0-9A-Z]{{16}}|{_P_AGE}[0-9A-Z]{{40,}}|"
    r"-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----|"
    r"open\.feishu\.cn/open-apis/bot/v2/hook/[A-Za-z0-9-]+|"
    r"api\.telegram\.org/bot\d+:[A-Za-z0-9_-]+|"
    r"\boc_[0-9a-f]{24,}\b)"
)

EMOJI_RE = re.compile(
    "["
    "\U0001F300-\U0001FAFF"
    "\U00002600-\U000027BF"
    "\U00002300-\U000023FF"
    "\U00002B00-\U00002BFF"
    "\u20E3"
    "\uFE0F"
    "\u200D"
    "]",
    flags=re.UNICODE,
)

SECRET_SKIP = {
    pathlib.Path("tests/test_opensource_contract.py"),
    pathlib.Path("scripts/git-hooks/pre-commit"),
    pathlib.Path("scripts/client/ft_offsite_sync.py"),
    pathlib.Path("scripts/ft_contract_lint.py"),
}


def _iter_files(root: pathlib.Path):
    for dirpath, dirnames, filenames in os.walk(root):
        rel_dir = pathlib.Path(dirpath).relative_to(root)
        dirnames[:] = sorted(d for d in dirnames if d not in IGNORED_DIRS)
        if any(part in IGNORED_DIRS for part in rel_dir.parts):
            continue
        for fn in sorted(filenames):
            p = pathlib.Path(dirpath) / fn
            yield p, p.relative_to(root)


def lint_repo(root: pathlib.Path = REPO_ROOT) -> list[str]:
    violations: list[str] = []
    emoji_targets: list[tuple[pathlib.Path, pathlib.Path]] = []

    for abs_p, rel in _iter_files(root):
        if abs_p.suffix.lower() in BINARY_SUFFIXES:
            continue

        # 1. Strict Python syntax & SyntaxWarning check
        if abs_p.suffix == ".py":
            try:
                src = abs_p.read_text(encoding="utf-8", errors="replace")
                with warnings.catch_warnings():
                    warnings.simplefilter("error", SyntaxWarning)
                    warnings.simplefilter("error", DeprecationWarning)
                    compile(src, str(rel), "exec")
            except SyntaxError as exc:
                violations.append(
                    f"[SYNTAX_WARNING] {rel}:{exc.lineno or 0} ({exc.msg}) "
                    "-- fix invalid escape sequence using raw string r\"\"\"...\"\"\" or fix syntax."
                )
            except Warning as exc:
                violations.append(
                    f"[SYNTAX_WARNING] {rel} ({exc}) -- use raw string r\"\"\"...\"\"\" for regex/backslash literals."
                )

        # 2 & 3. Private path & secret scan
        if rel not in SECRET_SKIP:
            text = abs_p.read_text(encoding="utf-8", errors="ignore")
            for lineno, line in enumerate(text.splitlines(), 1):
                if _P_VOL in line:
                    violations.append(
                        f"[HARDCODED_PRIVATE_PATH] {rel}:{lineno} contains private host path "
                        "-- use ft_env.base_dir() or Path(__file__).resolve().parents[1]."
                    )
                if SECRET_RE.search(line):
                    violations.append(
                        f"[SECRET_LEAK] {rel}:{lineno} matches credential pattern (redacted) "
                        "-- inject via runtime environment variables / .env (gitignored)."
                    )

        # Collect zero-emoji targets (README, FEATURE_MAP, docs, .github, web/backend, web/frontend/src)
        parts = rel.parts
        if (
            rel in (pathlib.Path("README.md"), pathlib.Path("FEATURE_MAP.md"), pathlib.Path("THIRD_PARTY_NOTICES.md"), pathlib.Path("web/frontend/index.html"))
            or (len(parts) >= 2 and parts[0] == "docs" and abs_p.suffix == ".md")
            or (len(parts) >= 2 and parts[0] == ".github" and abs_p.suffix in {".yml", ".yaml", ".md"})
            or (len(parts) >= 3 and parts[:2] == ("web", "backend") and abs_p.suffix == ".py" and abs_p.name != "exit_codes.py")
            or (len(parts) >= 4 and parts[:3] == ("web", "frontend", "src") and abs_p.suffix in {".ts", ".tsx", ".css"})
        ):
            emoji_targets.append((abs_p, rel))

    # 4. Zero-emoji gate
    for abs_p, rel in emoji_targets:
        text = abs_p.read_text(encoding="utf-8", errors="ignore")
        for lineno, line in enumerate(text.splitlines(), 1):
            if EMOJI_RE.search(line):
                violations.append(
                    f"[FORBIDDEN_EMOJI] {rel}:{lineno} contains Unicode Emoji "
                    "-- replace with plain text or Lucide icons per docs/SYSTEM_CONTRACT.md."
                )

    return violations


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--root", default=str(REPO_ROOT), help="Repository root to lint")
    args = ap.parse_args(argv)
    root = pathlib.Path(args.root).resolve()
    violations = lint_repo(root)
    if violations:
        print(f"[FAIL] ft_contract_lint found {len(violations)} violation(s) under {root}:")
        for v in violations[:50]:
            print("  -", v)
        return 1
    print(f"[PASS] ft_contract_lint OK under {root} (0 syntax warnings, 0 private paths, 0 secrets, 0 forbidden emojis)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
