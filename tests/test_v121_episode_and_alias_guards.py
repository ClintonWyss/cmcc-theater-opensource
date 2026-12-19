#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Regression tests for v1.2.1: anti-derivative short-alias guard, TV single-file gate, and anti-year-episode parser."""
from __future__ import annotations

import pathlib
import re
import sys
import tempfile
import unittest
from unittest.mock import patch

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from lib.ft_content_filter import title_matches_candidate_note
from lib.ft_episode_naming import derive_canonical_rename_pattern, parse_episode_identity
from lib.ft_naming import (
    ep_of,
    has_explicit_episode_tag,
    has_invalid_episode_year_tag,
    is_valid_episode_number,
)
import casx_autopilot
import ft_filmly_normalizer
import ft_relay_pipeline
import ft_strm_publish


class TestV121EpisodeAndAliasGuards(unittest.TestCase):
    def test_title_matches_candidate_note_blocks_derivative_web_movies_and_fuzzy_hits(self):
        # Web-movie derivative with colon/subtitle must NOT match bare TV title via 2-char alias
        ok, rsn = title_matches_candidate_note(
            "新聊斋",
            "聊斋：魅首诡案（2026）4K HDR",
            aliases=["聊斋"],
            media_type="tv",
            year=2026,
        )
        self.assertFalse(ok)
        self.assertEqual(rsn, "derivative_subtitle_mismatch")

        # Derivative "之" / "志异" titles must be blocked
        for bad_note in (
            "聊斋之画壁 (2026) 4K",
            "聊斋志异 2026 4K全集",
            "聊斋:魅首诡案.2026.2160p.WEB-DL.50fps.H.265.HDR",
            "【网络电影】聊斋 (2026) 4K HDR",
            "武动乾坤 全集 4K",
            "聊斋 (2005) 全36集",
        ):
            ok_b, _ = title_matches_candidate_note(
                "新聊斋", bad_note, aliases=["聊斋"], media_type="tv", year=2026
            )
            self.assertFalse(ok_b, f"should block derivative/unrelated note: {bad_note}")

        # Legitimate primary title, benign metadata colon, and full alias must pass
        for good_note in (
            "新聊斋 (2026) 更至12集 4K HDR",
            "新聊斋：更新至12集 4K",
            "聊斋 (2026) 全12集 4K HDR",
        ):
            ok_g, rsn_g = title_matches_candidate_note(
                "新聊斋", good_note, aliases=["聊斋"], media_type="tv", year=2026
            )
            self.assertTrue(ok_g, f"should allow valid note ({rsn_g}): {good_note}")

        ok_gz, _ = title_matches_candidate_note(
            "广州风云",
            "广州十三行 (2026) 更新至10集 4K",
            aliases=["广州十三行"],
            media_type="tv",
            year=2026,
        )
        self.assertTrue(ok_gz)

    def test_ep_of_and_episode_validators_reject_years_tech_tokens_and_s01e2026(self):
        # Exact regression filenames from the S01E2026 incident
        bad_names = [
            "2026.2160p.WEB-DL.50fps.H.265.HDR.mp4",
            "聊斋：魅首诡案.2026.2160p.WEB-DL.50fps.H.265.HDR.mp4",
            "新聊斋 (2026) - S01E2026.2160p.WEB-DL.50fps.H.265.HDR.strm",
            "Show.2026.1080p.60fps.10bit.H264.mkv",
            "Show.1999.2160p.8bit.x265.mp4",
            "S01E1998.2160p.WEB-DL.mp4",
        ]
        for fn in bad_names:
            self.assertIsNone(ep_of(fn), f"ep_of must return None for {fn}")
            self.assertFalse(has_explicit_episode_tag(fn), f"has_explicit_episode_tag must be False for {fn}")
            self.assertIsNone(parse_episode_identity(fn), f"parse_episode_identity must be None for {fn}")

        self.assertTrue(has_invalid_episode_year_tag("新聊斋 (2026) - S01E2026.2160p.WEB-DL.50fps.H.265.HDR.strm"))
        self.assertTrue(has_invalid_episode_year_tag("EP2026.mp4"))
        self.assertFalse(has_invalid_episode_year_tag("新聊斋 (2026) - S01E01.mp4"))
        self.assertFalse(has_invalid_episode_year_tag("第1283话.strm"))

        # Episode range validation against TMDB number_of_episodes
        self.assertFalse(is_valid_episode_number(2026))
        self.assertFalse(is_valid_episode_number(1900))
        self.assertFalse(is_valid_episode_number(0))
        self.assertFalse(is_valid_episode_number(500, tmdb_total_ep=36, is_anime=False))
        self.assertTrue(is_valid_episode_number(12, tmdb_total_ep=36, is_anime=False))
        self.assertTrue(is_valid_episode_number(1283, is_anime=True))

        # Valid episode names remain unaffected
        self.assertEqual(ep_of("新聊斋 (2026) - S01E01.2160p.WEB-DL.H.265.mp4"), 1)
        self.assertEqual(ep_of("广州风云.S01E10.2160p.WEB-DL.H265.DDP5.1.mkv"), 10)
        self.assertEqual(ep_of("01 4K.mp4"), 1)
        self.assertEqual(ep_of("第1283话.strm"), 1283)
        self.assertTrue(has_explicit_episode_tag("新聊斋 (2026) - S01E01.mp4"))
        self.assertTrue(has_explicit_episode_tag("EP08.2160p.mkv"))
        self.assertTrue(has_explicit_episode_tag("第05集.mp4"))
        self.assertTrue(has_explicit_episode_tag("全12集.mp4"))

    def test_derive_initial_series_rename_and_canonical_pattern_never_turn_year_into_episode(self):
        # Single untagged movie starting with year must return (None, None)
        pat, rep = ft_filmly_normalizer.derive_initial_series_rename(
            "新聊斋 (2026)",
            season_num=1,
            sample_files=["2026.2160p.WEB-DL.50fps.H.265.HDR.mp4"],
        )
        self.assertIsNone(pat)
        self.assertIsNone(rep)

        # Even if multiple year-leading files appear, none may match bare numeric rename
        pat2, rep2 = ft_filmly_normalizer.derive_initial_series_rename(
            "新聊斋 (2026)",
            season_num=1,
            sample_files=["2025.2160p.HDR.mp4", "2026.2160p.HDR.mp4"],
        )
        self.assertIsNone(pat2)
        self.assertIsNone(rep2)

        # Genuine bare-numbered multi-episode pack still works, and its generated regex rejects 2026!
        pat3, rep3 = ft_filmly_normalizer.derive_initial_series_rename(
            "新聊斋 (2026)",
            season_num=1,
            sample_files=["01 4K.mp4", "02 4K.mp4", "03 4K.mp4"],
        )
        self.assertIsNotNone(pat3)
        self.assertIsNotNone(rep3)
        self.assertIsNotNone(re.match(pat3, "01 4K.mp4", re.I))
        self.assertIsNone(re.match(pat3, "2026.2160p.WEB-DL.50fps.H.265.HDR.mp4", re.I))

        # Canonical rename pattern generator also injects negative lookahead against 19xx/20xx
        c_pat, c_rep = derive_canonical_rename_pattern("新聊斋 (2026)", "sxx", max_existing_ep=2, season=1)
        self.assertIsNotNone(c_pat)
        self.assertIsNotNone(c_rep)
        self.assertIsNone(re.match(c_pat, "新聊斋.S01E2026.2160p.mp4", re.I))
        self.assertIsNone(re.match(c_pat, "新聊斋.S01E02.2160p.mp4", re.I))
        self.assertIsNotNone(re.match(c_pat, "新聊斋.S01E03.2160p.mp4", re.I))

        b_pat, b_rep = derive_canonical_rename_pattern("新聊斋 (2026)", "bare", max_existing_ep=0, season=1)
        self.assertIsNotNone(b_pat)
        self.assertIsNotNone(b_rep)
        self.assertIsNone(re.match(b_pat, "2026.2160p.WEB-DL.50fps.H.265.HDR.mp4", re.I))
        self.assertIsNotNone(re.match(b_pat, "03.2160p.mp4", re.I))

    def test_relay_sanitize_blocks_single_untagged_tv_and_s01e2026(self):
        with tempfile.TemporaryDirectory() as td:
            raw = pathlib.Path(td) / "raw"
            clean = pathlib.Path(td) / "clean"
            raw.mkdir()
            (raw / "聊斋：魅首诡案.2026.2160p.WEB-DL.50fps.H.265.HDR.mp4").write_bytes(b"0" * (2 * 1024 * 1024))
            res = ft_relay_pipeline.sanitize_and_normalize_package(
                raw,
                clean,
                title="新聊斋",
                year=2026,
                tmdb_id=284200,
                media_type="tv",
                min_main_video_bytes=1024,
                min_tv_episode_bytes=1024,
            )
            self.assertFalse(res["ok"])
            self.assertIn("tv_single_file_missing_episode_tag", res["reason"])

        # S01E2026 single file must also be rejected
        with tempfile.TemporaryDirectory() as td:
            raw = pathlib.Path(td) / "raw"
            clean = pathlib.Path(td) / "clean"
            raw.mkdir()
            (raw / "新聊斋 (2026) - S01E2026.2160p.mp4").write_bytes(b"0" * (2 * 1024 * 1024))
            res = ft_relay_pipeline.sanitize_and_normalize_package(
                raw,
                clean,
                title="新聊斋",
                year=2026,
                tmdb_id=284200,
                media_type="tv",
                min_main_video_bytes=1024,
                min_tv_episode_bytes=1024,
            )
            self.assertFalse(res["ok"])

        # Genuine multi-episode TV pack passes cleanly
        with tempfile.TemporaryDirectory() as td:
            raw = pathlib.Path(td) / "raw"
            clean = pathlib.Path(td) / "clean"
            raw.mkdir()
            for ep in (1, 2, 3):
                (raw / f"新聊斋.S01E{ep:02d}.2160p.WEB-DL.H265.mp4").write_bytes(b"0" * (2 * 1024 * 1024))
            res = ft_relay_pipeline.sanitize_and_normalize_package(
                raw,
                clean,
                title="新聊斋",
                year=2026,
                tmdb_id=284200,
                media_type="tv",
                min_main_video_bytes=1024,
                min_tv_episode_bytes=1024,
            )
            self.assertTrue(res["ok"], res)
            self.assertEqual(
                [x["target_name"] for x in res["kept_files"]],
                [
                    "新聊斋 (2026) - S01E01.mp4",
                    "新聊斋 (2026) - S01E02.mp4",
                    "新聊斋 (2026) - S01E03.mp4",
                ],
            )

    def test_strm_publish_scan_raw_blocks_s01e2026_and_untagged_single_tv(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            # Bad: S01E2026 in TV
            d_bad_yr = root / "电视剧" / "新聊斋 (2026) {tmdb-284200}"
            d_bad_yr.mkdir(parents=True)
            (d_bad_yr / "新聊斋 (2026) - S01E2026.2160p.WEB-DL.50fps.H.265.HDR.strm").write_text("http://x/1\n")

            # Bad: single-file untagged web-movie inside TV
            d_bad_single = root / "电视剧" / "错片测试 (2026) {tmdb-999999}"
            d_bad_single.mkdir(parents=True)
            (d_bad_single / "聊斋：魅首诡案.2026.2160p.WEB-DL.50fps.H.265.HDR.strm").write_text("http://x/2\n")

            # Good: single-file TV WITH explicit S01E05
            d_good_single = root / "电视剧" / "单集剧 (2025) {tmdb-111111}"
            d_good_single.mkdir(parents=True)
            (d_good_single / "单集剧 (2025) - S01E05.strm").write_text("http://x/3\n")

            # Good: multi-episode TV
            d_good_tv = root / "电视剧" / "广州风云 (2026) {tmdb-233970}"
            d_good_tv.mkdir(parents=True)
            (d_good_tv / "广州风云 (2026) - S01E01.strm").write_text("http://x/4\n")
            (d_good_tv / "广州风云 (2026) - S01E02.strm").write_text("http://x/5\n")

            # Good: single-file movie under 电影/ must NOT be affected by TV guard
            d_good_mv = root / "电影" / "聊斋：魅首诡案 (2026)"
            d_good_mv.mkdir(parents=True)
            (d_good_mv / "聊斋：魅首诡案.2026.2160p.WEB-DL.50fps.H.265.HDR.strm").write_text("http://x/6\n")

            raw_strms, _, _ = ft_strm_publish._scan_raw(str(root))
            self.assertNotIn(
                "电视剧/新聊斋 (2026) {tmdb-284200}/新聊斋 (2026) - S01E2026.2160p.WEB-DL.50fps.H.265.HDR.strm",
                raw_strms,
            )
            self.assertNotIn(
                "电视剧/错片测试 (2026) {tmdb-999999}/聊斋：魅首诡案.2026.2160p.WEB-DL.50fps.H.265.HDR.strm",
                raw_strms,
            )
            self.assertIn("电视剧/单集剧 (2025) {tmdb-111111}/单集剧 (2025) - S01E05.strm", raw_strms)
            self.assertIn("电视剧/广州风云 (2026) {tmdb-233970}/广州风云 (2026) - S01E01.strm", raw_strms)
            self.assertIn(
                "电影/聊斋：魅首诡案 (2026)/聊斋：魅首诡案.2026.2160p.WEB-DL.50fps.H.265.HDR.strm",
                raw_strms,
            )

    def test_autopilot_search_139_candidates_rejects_derivative_liaozhai_movie(self):
        class _DummyDeadCache:
            def is_dead(self, _u):
                return False

        fake_links = [
            {
                "url": "https://yun.139.com/shareweb/#/w/i/FAKEBAD001",
                "note": "聊斋：魅首诡案（2026）4K HDR",
                "dt": "2026-12-19T00:00:00Z",
            },
            {
                "url": "https://yun.139.com/shareweb/#/w/i/FAKEGOOD01",
                "note": "新聊斋 (2026) 更新至12集 4K HDR",
                "dt": "2026-12-19T01:00:00Z",
            },
        ]
        with patch.object(casx_autopilot, "_expand_aliases", return_value=["新聊斋", "聊斋"]):
            with patch.object(casx_autopilot.CLIENT, "request", return_value=(200, {"data": []})):
                with patch.object(casx_autopilot, "pansou_139", return_value=fake_links):
                    uniq = casx_autopilot.search_139_candidates(
                        "新聊斋", _DummyDeadCache(), media_type="tv", year=2026
                    )
        self.assertEqual(len(uniq), 1)
        self.assertIn("FAKEGOOD01", uniq[0]["url"])


if __name__ == "__main__":
    unittest.main()
