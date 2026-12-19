#!/usr/bin/env python3
"""Playwright end-to-end verification, zero-Emoji DOM gate, and 4x HD screenshot capture.

Requirements enforced:
- Full auth flow (unauthenticated login view -> rejected bad password -> valid demo login).
- All 5 functional modules exercised (TopBar + Circuit-Breaker Banner, Overview Topology,
  Media & Poster Wall + controlled VOD/STRM/Relay/Pilot actions, 50-item Health Matrix +
  Job Detail Drawer, Masked Config + Nginx template rendering/validation).
- 0 console errors, 0 uncaught page errors, 0 HTTP 5xx responses across entire run.
- Strict full-page DOM zero-Emoji regex assertion (hits == 0 on every view).
- 4 crisp 1440x900 (device_scale_factor=2) PNG screenshots saved under docs/screenshots/.
"""
from __future__ import annotations

import os
import pathlib
import re
import sys
import time
from typing import Any

from playwright.sync_api import Page, sync_playwright

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
SCREENSHOT_DIR = pathlib.Path(os.environ.get("FT_E2E_SCREENSHOT_DIR", str(REPO_ROOT / "docs" / "screenshots")))
BASE_URL = os.environ.get("FT_E2E_URL", "http://127.0.0.1:18088")

# Comprehensive Unicode Emoji & pictograph detection regex
EMOJI_RE = re.compile(
    "["
    "\U0001F300-\U0001FAFF"
    "\U00002600-\U000027BF"
    "\U00002300-\U000023FF"
    "\U00002B00-\U00002BFF"
    "\uFE0F"
    "\u200D"
    "]",
    flags=re.UNICODE,
)


def _find_chromium_executable() -> str | None:
    cache_root = pathlib.Path.home() / "Library" / "Caches" / "ms-playwright"
    candidates = [
        cache_root / "chromium_headless_shell-1228" / "chrome-headless-shell-mac-arm64" / "chrome-headless-shell",
        cache_root / "chromium_headless_shell-1208" / "chrome-headless-shell-mac-arm64" / "chrome-headless-shell",
        cache_root / "chromium-1228" / "chrome-mac-arm64" / "Google Chrome for Testing.app" / "Contents" / "MacOS" / "Google Chrome for Testing",
    ]
    for path in candidates:
        if path.is_file():
            return str(path)
    return None


def assert_zero_emoji_in_dom(page: Page, stage: str) -> None:
    """Inspect all visible text + innerHTML attributes across the entire DOM for Emojis."""
    dom_text: str = page.evaluate(
        """() => {
            const parts = [document.title, document.body ? document.body.innerText : ""];
            document.querySelectorAll("[aria-label],[title],[placeholder]").forEach((el) => {
                ["aria-label", "title", "placeholder"].forEach((attr) => {
                    const v = el.getAttribute(attr);
                    if (v) parts.push(v);
                });
            });
            return parts.join("\\n");
        }"""
    )
    hits = EMOJI_RE.findall(dom_text)
    if hits:
        raise AssertionError(f"[{stage}] Forbidden Emoji detected in DOM ({len(hits)} hits): {hits[:10]!r}")


def dismiss_toast_if_visible(page: Page) -> None:
    toast = page.locator('[data-testid="action-toast"]')
    if toast.count() > 0 and toast.first.is_visible():
        close_btn = toast.first.locator("button")
        if close_btn.count() > 0:
            close_btn.first.click()
            page.wait_for_timeout(150)


def main() -> int:
    SCREENSHOT_DIR.mkdir(parents=True, exist_ok=True)
    console_errors: list[str] = []
    page_errors: list[str] = []
    server_5xx: list[str] = []

    exec_path = _find_chromium_executable()
    launch_kwargs: dict[str, Any] = {"headless": True}
    if exec_path:
        launch_kwargs["executable_path"] = exec_path

    with sync_playwright() as p:
        browser = p.chromium.launch(**launch_kwargs)
        context = browser.new_context(
            viewport={"width": 1440, "height": 900},
            device_scale_factor=2,
            color_scheme="dark",
            locale="zh-CN",
        )
        page = context.new_page()

        page.on(
            "console",
            lambda msg: console_errors.append(f"{msg.type}: {msg.text}")
            if msg.type == "error"
            else None,
        )
        page.on("pageerror", lambda err: page_errors.append(str(err)))
        page.on(
            "response",
            lambda resp: server_5xx.append(f"{resp.status} {resp.url}")
            if resp.status >= 500
            else None,
        )

        # 1. Login Page Authentication Flow
        print("[1/5] Loading login page and validating auth flow...")
        page.goto(BASE_URL, wait_until="networkidle")
        page.locator('[data-testid="login-submit"]').wait_for(state="visible", timeout=10000)
        assert_zero_emoji_in_dom(page, "login-page")

        # Verify rejected login shows error message
        page.fill('[data-testid="login-username"]', "admin")
        page.fill('[data-testid="login-password"]', "wrong-pass-000")
        page.click('[data-testid="login-submit"]')
        page.locator('[data-testid="login-error"]').wait_for(state="visible", timeout=5000)
        # Clear the expected 401 console error emitted by Chromium on failed fetch
        console_errors[:] = [e for e in console_errors if "401" not in e]

        # Valid demo login
        page.fill('[data-testid="login-password"]', "demo-preview-2026")
        page.click('[data-testid="login-submit"]')
        page.locator('[data-testid="mode-badge"]').wait_for(state="visible", timeout=10000)
        mode_text = page.locator('[data-testid="mode-badge"]').inner_text().strip()
        assert "演示模式" in mode_text, f"Expected 演示模式 badge, got: {mode_text!r}"

        # 2. Overview & Topology + STRM Circuit-Breaker Banner Verification
        print("[2/5] Verifying Overview topology, telemetry charts, and circuit-breaker banner...")
        page.wait_for_timeout(400)
        assert_zero_emoji_in_dom(page, "overview-normal")

        # Toggle STRM Circuit-Breaker Banner ON to verify it renders cleanly
        page.click('[data-testid="toggle-demo-breaker-btn"]')
        page.locator('[data-testid="strm-circuit-breaker-banner"]').wait_for(state="visible", timeout=5000)
        banner_text = page.locator('[data-testid="strm-circuit-breaker-banner"]').inner_text()
        assert "自动暂停保护" in banner_text, f"Expected plain-Chinese pause notice in banner: {banner_text!r}"
        assert_zero_emoji_in_dom(page, "overview-circuit-breaker")

        # Toggle Circuit-Breaker OFF for clean primary topology screenshot
        page.click('[data-testid="toggle-demo-breaker-btn"]')
        page.locator('[data-testid="strm-circuit-breaker-banner"]').wait_for(state="detached", timeout=5000)
        page.wait_for_timeout(350)
        page.screenshot(path=str(SCREENSHOT_DIR / "overview-topology.png"), full_page=False)
        print("      Saved docs/screenshots/overview-topology.png")

        # 3. Media & Pipeline (2:3 Poster Wall + Controlled Actions)
        print("[3/5] Verifying Media poster wall, VOD enqueue, STRM publish, Relay & Pilot toggle...")
        page.click('[data-testid="nav-media"]')
        page.locator('[data-testid="poster-wall"]').wait_for(state="visible", timeout=10000)
        page.wait_for_timeout(350)
        poster_svgs = page.locator('[data-testid="poster-wall"] svg').count()
        assert poster_svgs >= 8, f"Expected >= 8 SVG posters, got {poster_svgs}"
        assert_zero_emoji_in_dom(page, "media-initial")

        # Enqueue a demo VOD task
        page.fill('[data-testid="vod-title-input"]', "星海纪元 2026")
        page.click('[data-testid="vod-enqueue-btn"]')
        page.locator('[data-testid="action-toast"]').wait_for(state="visible", timeout=5000)
        toast_txt = page.locator('[data-testid="action-toast"]').inner_text()
        assert "执行成功" in toast_txt, f"Expected 执行成功 toast on VOD enqueue, got: {toast_txt!r}"
        dismiss_toast_if_visible(page)

        # Trigger STRM publish & Relay dry-run & Pilot toggle (then restore Pilot ON)
        page.click('[data-testid="action-strm-publish"]')
        page.locator('[data-testid="action-toast"]').wait_for(state="visible", timeout=5000)
        dismiss_toast_if_visible(page)

        page.click('[data-testid="action-relay-run"]')
        page.locator('[data-testid="action-toast"]').wait_for(state="visible", timeout=5000)
        dismiss_toast_if_visible(page)

        page.click('[data-testid="action-pilot-toggle"]')
        page.locator('[data-testid="action-toast"]').wait_for(state="visible", timeout=5000)
        dismiss_toast_if_visible(page)
        page.click('[data-testid="action-pilot-toggle"]')
        page.locator('[data-testid="action-toast"]').wait_for(state="visible", timeout=5000)
        dismiss_toast_if_visible(page)

        page.wait_for_timeout(300)
        assert_zero_emoji_in_dom(page, "media-after-actions")
        page.screenshot(path=str(SCREENSHOT_DIR / "media-pipeline.png"), full_page=False)
        print("      Saved docs/screenshots/media-pipeline.png")

        # 4. 50-Item Health Matrix + Job Detail Drawer
        print("[4/5] Verifying 50-item Health Matrix, filters, healthcheck action & Job Drawer...")
        page.click('[data-testid="nav-health"]')
        page.locator('[data-testid="health-group-core"]').wait_for(state="visible", timeout=10000)
        for cat in ("core", "library", "ops", "platform"):
            assert page.locator(f'[data-testid="health-group-{cat}"]').is_visible(), f"Missing {cat} matrix group"

        # Test filter button (warn) and switch back to all
        page.click('[data-testid="health-filter-warn"]')
        page.wait_for_timeout(150)
        page.click('[data-testid="health-filter-all"]')
        page.wait_for_timeout(150)

        # Trigger controlled healthcheck (returns rc=2 amber finding: 查出待处理项)
        page.click('[data-testid="run-healthcheck-btn"]')
        page.locator('[data-testid="action-toast"]').wait_for(state="visible", timeout=5000)
        hc_toast = page.locator('[data-testid="action-toast"]').inner_text()
        assert "查出待处理项" in hc_toast, f"Expected 查出待处理项 toast for healthcheck finding, got: {hc_toast!r}"
        dismiss_toast_if_visible(page)

        # Open slide-over Job Detail Drawer for a finding/error job with sanitized err_tail
        job_rows = page.locator('[data-testid^="job-row-"]')
        assert job_rows.count() >= 6, f"Expected >= 6 job ledger rows, got {job_rows.count()}"
        target_row = page.locator('[data-testid^="job-row-"][data-rc="2"]').first
        if target_row.count() == 0:
            target_row = job_rows.first
        target_row.click()
        page.locator('[data-testid="job-detail-drawer"]').wait_for(state="visible", timeout=5000)
        # Keep the 50-item matrix + jobs table top framed cleanly behind the non-blur drawer
        page.evaluate("window.scrollTo(0, 0)")
        page.wait_for_timeout(300)
        assert_zero_emoji_in_dom(page, "health-jobs-with-drawer")
        page.screenshot(path=str(SCREENSHOT_DIR / "health-jobs.png"), full_page=False)
        print("      Saved docs/screenshots/health-jobs.png")

        page.click('[data-testid="close-job-drawer"]')
        page.locator('[data-testid="job-detail-drawer"]').wait_for(state="detached", timeout=5000)

        # 5. Configuration & Gateway Rendering (Masked Secrets + Nginx Syntax Check)
        print("[5/5] Verifying Configuration secret masking and Nginx gateway rendering...")
        page.click('[data-testid="nav-config"]')
        page.locator('[data-testid="config-tab-gateway"]').wait_for(state="visible", timeout=10000)

        # Check secret masking in extensions tab first
        page.click('[data-testid="config-tab-extensions"]')
        tmdb_input = page.locator('[data-testid="cfg-input-FT_TMDB_API_KEY"]')
        tmdb_input.wait_for(state="visible", timeout=5000)
        assert tmdb_input.get_attribute("type") == "password", "Secret input must be masked as type=password"
        assert "demo_configured_tmdb_key" not in tmdb_input.input_value(), "Raw secret must NEVER be returned to UI"

        # Switch to gateway tab and render Nginx templates
        page.click('[data-testid="config-tab-gateway"]')
        page.wait_for_timeout(200)
        page.click('[data-testid="render-nginx-btn"]')
        page.locator('[data-testid="nginx-validation-status"]').wait_for(state="visible", timeout=8000)
        val_txt = page.locator('[data-testid="nginx-validation-status"]').inner_text()
        assert "检查通过" in val_txt, f"Expected 检查通过 badge, got: {val_txt!r}"
        preview_txt = page.locator('[data-testid="nginx-preview-output"]').inner_text()
        assert "server_name" in preview_txt and "${FT_" not in preview_txt
        dismiss_toast_if_visible(page)

        page.wait_for_timeout(300)
        assert_zero_emoji_in_dom(page, "config-gateway")
        page.screenshot(path=str(SCREENSHOT_DIR / "config-gateway.png"), full_page=False)
        print("      Saved docs/screenshots/config-gateway.png")

        browser.close()

    # Final hard error gates
    if console_errors:
        raise AssertionError(f"Console errors detected ({len(console_errors)}): {console_errors}")
    if page_errors:
        raise AssertionError(f"Uncaught page errors detected ({len(page_errors)}): {page_errors}")
    if server_5xx:
        raise AssertionError(f"HTTP 5xx responses detected ({len(server_5xx)}): {server_5xx}")

    print("\nALL E2E ASSERTIONS PASSED:")
    print("  - Console errors : 0")
    print("  - Page errors    : 0")
    print("  - HTTP 5xx       : 0")
    print("  - DOM Emoji hits : 0")
    print("  - Screenshots    : 4 HD PNGs @ 1440x900 (2x) in docs/screenshots/")
    return 0


if __name__ == "__main__":
    sys.exit(main())
