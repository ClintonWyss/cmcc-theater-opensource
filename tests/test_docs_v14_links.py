#!/usr/bin/env python3
"""v1.4 documentation contract tests.

Validates the bilingual README + troubleshooting FAQ:
- all relative Markdown links and image paths resolve (0 broken links);
- privacy redline scan finds no personal paths, private domains, real public IPs,
  email addresses, or credential-shaped secrets;
- fenced code blocks are balanced and Mermaid diagrams are closed and contain no
  raw HTML tags;
- FAQ has exactly 15 numbered entries across 5 groups, each with symptom, root
  cause, one verification command, and minimal fix.
"""
from __future__ import annotations

import ipaddress
import pathlib
import re
import unittest
from urllib.parse import unquote

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
DOC_PATHS = (
    REPO_ROOT / "README.md",
    REPO_ROOT / "README_EN.md",
    REPO_ROOT / "docs" / "FAQ_TROUBLESHOOTING.md",
)
SCREENSHOTS = (
    "docs/screenshots/overview-topology.png",
    "docs/screenshots/media-pipeline.png",
    "docs/screenshots/health-jobs.png",
    "docs/screenshots/config-gateway.png",
)

# Construct sensitive patterns from fragments so this test file itself never
# trips the repository-wide secret/host-path linters.
_PRIV_PATH_RE = re.compile(
    r"(?:"
    + "/" + r"Us" + r"ers/[A-Za-z0-9._-]+"
    + r"|/" + r"ho" + r"me/[A-Za-z0-9._-]+"
    + r"|/" + r"vol" + r"1/1000"
    + r"|/" + r"volume" + r"1/"
    + r")"
)
_PRIV_DOMAIN_RE = re.compile(r"(?i)\b" + "0u" + r"uu\.cn\b")
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_IPV4_RE = re.compile(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?![\d.])")
_SECRET_PATTERNS = (
    re.compile(r"gh" + r"p_[A-Za-z0-9]{20,}"),
    re.compile(r"github_" + r"pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"s" + r"k-[A-Za-z0-9]{20,}"),
    re.compile(r"AK" + r"IA[0-9A-Z]{16}"),
    re.compile(r"AGE-SECRET-" + r"KEY-1[0-9A-Z]{40,}"),
    re.compile("-----BEGIN " + r"(?:[A-Z0-9 ]+ )?PRIVATE KEY-----"),
    re.compile(r"open\.feishu\.cn/open-apis/bot/v2/hook/" + r"[A-Za-z0-9-]+"),
    re.compile(r"api\.telegram\.org/bot" + r"\d+:[A-Za-z0-9_-]+"),
    re.compile(r"\boc_" + r"[0-9a-f]{24,}\b"),
)
_HTML_TAG_RE = re.compile(r"<\s*/?\s*[A-Za-z][A-Za-z0-9-]*(?:\s[^<>]*)?/?>")
_LINK_RE = re.compile(r"\]\(([^)]+)\)")


def _read(path: pathlib.Path) -> str:
    return path.read_text(encoding="utf-8")


def _iter_non_fenced_lines(text: str):
    in_fence = False
    for lineno, line in enumerate(text.splitlines(), 1):
        if line.lstrip().startswith("```"):
            in_fence = not in_fence
            continue
        if not in_fence:
            yield lineno, line


def collect_broken_links() -> list[str]:
    broken: list[str] = []
    for doc in DOC_PATHS:
        text = _read(doc)
        for lineno, line in _iter_non_fenced_lines(text):
            for match in _LINK_RE.finditer(line):
                raw = match.group(1).strip()
                if raw.startswith("<") and ">" in raw:
                    raw = raw[1:raw.index(">")].strip()
                else:
                    raw = raw.split()[0] if raw else ""
                if not raw:
                    continue
                low = raw.lower()
                if low.startswith(("http://", "https://", "mailto:", "tel:", "//", "#")):
                    continue
                target = raw.split("#", 1)[0].split("?", 1)[0]
                if not target:
                    continue
                target = unquote(target)
                candidate = (
                    REPO_ROOT / target.lstrip("/") if target.startswith("/") else doc.parent / target
                )
                if not candidate.exists():
                    broken.append(f"{doc.relative_to(REPO_ROOT)}:{lineno} -> {raw}")
    return broken


def _is_public_ip(candidate: str) -> bool:
    try:
        addr = ipaddress.ip_address(candidate)
    except ValueError:
        return False
    return not (
        addr.is_private
        or addr.is_loopback
        or addr.is_link_local
        or addr.is_multicast
        or addr.is_reserved
        or addr.is_unspecified
    )


def collect_privacy_hits() -> list[str]:
    hits: list[str] = []
    for doc in DOC_PATHS:
        rel = doc.relative_to(REPO_ROOT)
        for lineno, line in enumerate(_read(doc).splitlines(), 1):
            if _PRIV_PATH_RE.search(line):
                hits.append(f"{rel}:{lineno}:personal_path")
            if _PRIV_DOMAIN_RE.search(line):
                hits.append(f"{rel}:{lineno}:private_domain")
            if _EMAIL_RE.search(line):
                hits.append(f"{rel}:{lineno}:email")
            for match in _IPV4_RE.finditer(line):
                if _is_public_ip(match.group(0)):
                    hits.append(f"{rel}:{lineno}:public_ip")
            for pat in _SECRET_PATTERNS:
                if pat.search(line):
                    hits.append(f"{rel}:{lineno}:secret_shape")
                    break
    return hits


def collect_mermaid_issues() -> tuple[list[str], int]:
    issues: list[str] = []
    mermaid_blocks = 0
    for doc in DOC_PATHS:
        rel = doc.relative_to(REPO_ROOT)
        lines = _read(doc).splitlines()
        open_idx: int | None = None
        lang = ""
        block_lines: list[str] = []
        for idx, line in enumerate(lines, 1):
            if line.lstrip().startswith("```"):
                if open_idx is None:
                    open_idx = idx
                    lang = line.lstrip()[3:].strip().lower()
                    block_lines = []
                else:
                    if lang == "mermaid":
                        mermaid_blocks += 1
                        body = "\n".join(block_lines)
                        if not re.search(r"^\s*flowchart\s+LR\s*$", body, re.M):
                            issues.append(f"{rel}:{open_idx}:mermaid_not_flowchart_LR")
                        if len(re.findall(r"^\s*subgraph\b", body, re.M)) != len(
                            re.findall(r"^\s*end\s*$", body, re.M)
                        ):
                            issues.append(f"{rel}:{open_idx}:mermaid_subgraph_unbalanced")
                        if _HTML_TAG_RE.search(body):
                            issues.append(f"{rel}:{open_idx}:mermaid_html_tag")
                    open_idx = None
                    lang = ""
                    block_lines = []
                continue
            if open_idx is not None:
                block_lines.append(line)
        if open_idx is not None:
            issues.append(f"{rel}:{open_idx}:unclosed_code_fence")
    return issues, mermaid_blocks


def collect_faq_stats() -> tuple[int, int, list[str]]:
    faq = _read(REPO_ROOT / "docs" / "FAQ_TROUBLESHOOTING.md")
    entries = re.findall(r"^###\s+(\d+)\.", faq, re.M)
    groups = re.findall(r"^##\s+[一二三四五]、", faq, re.M)
    missing: list[str] = []
    parts = re.split(r"^###\s+\d+\.", faq, flags=re.M)
    for idx, part in enumerate(parts[1:], 1):
        for label in ("现象", "真实根因", "核验命令", "最小修法"):
            if label not in part:
                missing.append(f"entry#{idx}:missing:{label}")
    return len(entries), len(groups), missing


class TestDocsV14Contract(unittest.TestCase):
    def test_required_docs_and_language_switch(self):
        for doc in DOC_PATHS:
            self.assertTrue(doc.is_file(), f"missing {doc.relative_to(REPO_ROOT)}")
            self.assertGreater(doc.stat().st_size, 500, f"doc too small: {doc.name}")
        zh = _read(REPO_ROOT / "README.md")
        en = _read(REPO_ROOT / "README_EN.md")
        self.assertIn("[English](README_EN.md)", zh)
        self.assertIn("[中文](README.md)", en)
        self.assertIn("docs/FAQ_TROUBLESHOOTING.md", zh)
        self.assertIn("docs/FAQ_TROUBLESHOOTING.md", en)
        self.assertIn("scripts/ft_setup_wizard.py", zh)
        self.assertIn("scripts/ft_setup_wizard.py", en)

    def test_relative_markdown_links_and_images_have_zero_dead_links(self):
        broken = collect_broken_links()
        self.assertEqual(broken, [], f"Broken relative links/images: {broken}")

    def test_readme_requirements_screenshots_and_faq_links(self):
        for rel in ("README.md", "README_EN.md"):
            text = _read(REPO_ROOT / rel)
            self.assertIn("```mermaid", text, f"{rel} must contain a Mermaid block")
            self.assertIn("flowchart LR", text, f"{rel} must use flowchart LR")
            for shot in SCREENSHOTS:
                self.assertIn(shot, text, f"{rel} missing screenshot {shot}")

    def test_privacy_redlines_have_zero_hits(self):
        hits = collect_privacy_hits()
        self.assertEqual(hits, [], f"Privacy redline hits: {hits}")

    def test_code_fences_mermaid_closure_and_no_html_tags(self):
        issues, blocks = collect_mermaid_issues()
        self.assertEqual(issues, [], f"Markdown/Mermaid issues: {issues}")
        self.assertGreaterEqual(blocks, 2, "Both README files must contain a Mermaid diagram")

    def test_faq_has_15_entries_in_5_groups_with_four_part_structure(self):
        count, groups, missing = collect_faq_stats()
        self.assertEqual(count, 15, f"FAQ entry count must be 15, got {count}")
        self.assertEqual(groups, 5, f"FAQ group count must be 5, got {groups}")
        self.assertEqual(missing, [], f"FAQ structure gaps: {missing}")


if __name__ == "__main__":
    unittest.main()
