#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Regression & architecture tests for cmcc-theater-opensource v1.2.0 upgrades."""
from __future__ import annotations

import datetime
import json
import os
import pathlib
import sys
import tempfile
import unittest
from unittest.mock import patch

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from lib.ft_content_filter import evaluate_content, expand_title_aliases, parse_genre_ids
import ft_chart_sync
import ft_relay_pipeline
import ft_scheduler_guard
import ft_strm_publish
import ft_transit_gc
import ft_varietygate
import ft_worker


class TestV120Upgrades(unittest.TestCase):
    def test_content_filter_blocks_docs_reality_short_ai_and_compilations(self):
        # Documentary / Reality by TMDB genre_ids
        blk, rsn = evaluate_content(
            title="Police Doc Special",
            meta={"tmdb_id": 103397, "media_type": "tv", "genre_ids": [10764, 99, 80]},
            policy={"content_filter": {"enabled": True, "blocked_genre_ids": [99, 10763, 10764, 10767]}},
        )
        self.assertTrue(blk)
        self.assertIn("blocked_genre", rsn)

        # Short drama + compilation
        blk2, rsn2 = evaluate_content(
            title="Short Drama Demo",
            note="【2026抖音爆火短剧】Demo 八合一完整版",
            policy={"content_filter": {"enabled": True}},
        )
        self.assertTrue(blk2)
        self.assertIn("blocked_pattern", rsn2)

        # AI comic drama
        blk3, rsn3 = evaluate_content(title="Sample AI漫剧 全集", policy={"content_filter": {"enabled": True}})
        self.assertTrue(blk3)
        self.assertIn("ai_drama", rsn3)

    def test_content_filter_no_false_positives_and_whitelist_override(self):
        # Legitimate movie with [AI简中] subtitle tag and 完整版 must NOT be blocked
        blk, rsn = evaluate_content(
            title="Epic Movie (2025)",
            note="Epic Movie 4K [AI简中] 完整版",
            meta={"tmdb_id": 100001, "media_type": "movie", "genre_ids": [14, 28]},
            media_type="movie",
            policy={"content_filter": {"enabled": True}},
        )
        self.assertFalse(blk, f"unexpected block: {rsn}")

        # Anime (16) without 10764/10767 is preserved
        blk_a, _ = evaluate_content(
            title="Anime Sample",
            meta={"tmdb_id": 100002, "media_type": "tv", "genre_ids": [16, 99]},
            policy={"content_filter": {"enabled": True, "blocked_genre_ids": [99, 10764, 10767]}},
        )
        self.assertFalse(blk_a)

        # Explicit whitelist overrides blacklist and genre blocks
        blk_w, rsn_w = evaluate_content(
            title="Allowed Doc",
            meta={"tmdb_id": 99999, "media_type": "tv", "genre_ids": [99]},
            policy={
                "content_filter": {
                    "enabled": True,
                    "whitelist_tmdb_ids": ["tv:99999"],
                    "blacklist_titles": ["Allowed Doc"],
                }
            },
        )
        self.assertFalse(blk_w)
        self.assertEqual(rsn_w, "whitelist_tmdb")

    def test_parse_genre_ids_and_bidirectional_aliases(self):
        self.assertEqual(parse_genre_ids([99, "10764", "10767:Talk", "18:Drama"]), {99, 10764, 10767, 18})
        pol = {"title_aliases": {"Canonical Drama": ["Working Alias"]}}
        self.assertEqual(expand_title_aliases("Canonical Drama", policy=pol), ["Canonical Drama", "Working Alias"])
        self.assertEqual(expand_title_aliases("Working Alias", policy=pol), ["Working Alias", "Canonical Drama"])

    def test_chart_sync_fresh_unrated_cn_tv_admission_bounds(self):
        qgate = {"allow_unrated_hot_cn_tv": True, "allow_unrated_movie": False, "tv_cn_min_rating": 6.8}
        auto = {"allow_unrated_hot_cn_tv": True, "tv_cn_min_rating": 7.2}
        ok, rsn = ft_chart_sync.evaluate_candidate(
            "Fresh CN Drama", "tv", 2026, 0.0, "2026 / 中国大陆 / 剧情", qgate, {2026}, current_year=2026
        )
        self.assertTrue(ok, rsn)
        dec, _ = ft_chart_sync.classify_auto_approve(
            "tv", 0.0, 0, "2026 / 中国大陆 / 剧情", auto,
            year=2026, first_air_date="2026-12-16", today=datetime.date(2026, 12, 19),
        )
        self.assertEqual(dec, "auto_approved")

        # Unrated movie still blocked
        ok_m, _ = ft_chart_sync.evaluate_candidate(
            "Unrated Movie", "movie", 2026, 0.0, "2026 / 中国大陆 / 剧情", qgate, {2026}, current_year=2026
        )
        self.assertFalse(ok_m)

        # Documentary blocked even with high rating
        ok_d, _ = ft_chart_sync.evaluate_candidate(
            "High Rated Doc", "tv", 2026, 9.5, "2026 / 中国大陆 / 纪录片", qgate, {2026}, current_year=2026
        )
        self.assertFalse(ok_d)

    def test_relay_excludes_failed_last_error_sources_within_14_days(self):
        bad_mag = "magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567"
        ledger = {
            "jobs": {
                "relay_old_fail": {
                    "job_id": "relay_old_fail",
                    "title": "Sample Movie",
                    "year": 2026,
                    "tmdb_id": 55555,
                    "media_type": "movie",
                    "state": "FAILED",
                    "last_error": "movie_too_small:500MB",
                    "source_url": bad_mag,
                    "created_at": datetime.date.today().isoformat() + "T01:00:00+08:00",
                }
            }
        }
        fake_ps = {"mobile": [], "guangya": [], "115": [], "magnet": [{"url": bad_mag, "note": "Sample Movie"}], "ed2k": []}
        with patch.object(ft_relay_pipeline, "search_pansou_3drives", return_value=fake_ps):
            res = ft_relay_pipeline.enqueue_relay_job(
                ledger, {}, title="Sample Movie", year=2026, tmdb_id=55555, media_type="movie", source_mode="auto"
            )
        self.assertFalse(res["ok"])
        self.assertEqual(res["error"], "all_sources_previously_failed")
        self.assertEqual(res["skipped_bad_sources"], 1)

    def test_strm_publish_skips_incoming_and_quarantine(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            (root / "_incoming" / "j1").mkdir(parents=True)
            (root / "_incoming" / "j1" / "S01E01.strm").write_text("http://example.invalid/1", encoding="utf-8")
            (root / "_quarantine" / "bad").mkdir(parents=True)
            (root / "_quarantine" / "bad" / "bad.strm").write_text("http://example.invalid/2", encoding="utf-8")
            (root / "电视剧" / "CleanShow").mkdir(parents=True)
            (root / "电视剧" / "CleanShow" / "S01E01.strm").write_text("http://example.invalid/3", encoding="utf-8")
            raw_strms, _, _ = ft_strm_publish._scan_raw(str(root))
            self.assertEqual(list(raw_strms.keys()), ["电视剧/CleanShow/S01E01.strm"])

    def test_transit_gc_reclaims_terminal_failed_dir(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td) / "_ft_transit"
            fdir = root / "relay_failed_x"
            adir = root / "relay_active_x"
            fdir.mkdir(parents=True)
            adir.mkdir(parents=True)
            (fdir / "junk.bin").write_bytes(b"a" * 512)
            (adir / "keep.bin").write_bytes(b"b" * 512)
            ledger = pathlib.Path(td) / "relay_ledger.json"
            ledger.write_text(json.dumps({
                "jobs": {
                    "relay_failed_x": {"state": "FAILED"},
                    "relay_active_x": {"state": "UPLOADING"},
                }
            }), encoding="utf-8")
            res = ft_transit_gc.scan_and_clean(
                root=root, max_age_hours=24.0, apply=True,
                ledger_path=ledger, allow_custom_root_for_test=True,
            )
            self.assertEqual([x["name"] for x in res["deleted"]], ["relay_failed_x"])
            self.assertFalse(fdir.exists())
            self.assertTrue(adir.exists())

    def test_varietygate_blocks_short_drama_respecting_whitelist(self):
        hit, _ = ft_varietygate.is_variety("【2026抖音爆火短剧】测试 八合一完整版")
        self.assertTrue(hit)
        hit_w, why = ft_varietygate.is_variety("【2026抖音爆火短剧】测试", wl=["测试"])
        self.assertFalse(hit_w)
        self.assertEqual(why, "whitelist")

    def test_scheduler_guard_and_worker_dry_run_and_health(self):
        with tempfile.TemporaryDirectory() as td:
            with patch.dict(os.environ, {"FT_SCHEDULER_OWNER": "host"}):
                res_yield = ft_worker.run_cycle(["healthcheck"], dry_run=True, state_dir=td)
                self.assertEqual(res_yield["status"], "yielded")
                self.assertEqual(res_yield["reason"], "scheduler_owned_by_host")

            with patch.dict(os.environ, {"FT_SCHEDULER_OWNER": "worker"}):
                res_ok = ft_worker.run_cycle(["healthcheck", "transit_gc"], dry_run=True, state_dir=td)
                self.assertEqual(res_ok["status"], "ok")
                self.assertEqual([j["job"] for j in res_ok["jobs"]], ["healthcheck", "transit_gc"])
                ok_h, info = ft_worker.check_health(state_dir=td, max_stale_sec=60)
                self.assertTrue(ok_h, info)

        with self.assertRaises(ValueError):
            ft_worker.parse_jobs("healthcheck,rm_rf_evil")

    def test_core_and_addon_manifests_and_docs_present(self):
        for rel in (
            "configs/core.manifest.yaml",
            "addons/manifest.yaml",
            "docker/worker/Dockerfile",
            "docs/ADDONS.md",
            "docs/GLOSSARY.md",
            "SECURITY.md",
            "CHANGELOG.md",
            "scripts/ft_import_smoke.py",
        ):
            self.assertTrue((REPO_ROOT / rel).is_file(), f"missing {rel}")


if __name__ == "__main__":
    unittest.main()
