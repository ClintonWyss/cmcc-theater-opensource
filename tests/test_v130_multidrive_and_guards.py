#!/usr/bin/env python3
"""v1.3.0 regression tests: multi-drive catalog/gateway/chase, Tier-1 dedup/pdir_fid gate,
series mismatch heuristic, and /dl/ph/ placeholder URL isolation."""
import inspect
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from lib import ft_multidrive_catalog as mc  # noqa: E402
from lib.ft_llm_gate import heuristic_verify  # noqa: E402
import ft_multidrive_chase as ch  # noqa: E402
import ft_multidrive_gateway as gw  # noqa: E402
import ft_multidrive_ingest as ing  # noqa: E402
import ft_placeholder_replay as phr  # noqa: E402
import ft_relay_pipeline as rp  # noqa: E402


class TestSeriesIdentityGateV130(unittest.TestCase):
    def test_rejects_korean_variety_show_for_anime(self):
        res = heuristic_verify(
            "Sample Anime {tmdb-120089}",
            files=["韩综.吃货大厨的秘密厨房01.mkv", "韩综.吃货大厨的秘密厨房02.mkv"],
            cat="动漫",
        )
        self.assertFalse(res["match"])

    def test_rejects_unrelated_chinese_series_prefix(self):
        res = heuristic_verify(
            "间谍过家家 {tmdb-120089}",
            files=["庆余年第二季.S02E01.mkv", "庆余年第二季.S02E02.mkv", "庆余年第二季.S02E03.mkv"],
            cat="动漫",
        )
        self.assertFalse(res["match"])

    def test_allows_distinct_episode_titles_and_generic_names(self):
        r1 = heuristic_verify(
            "权力的游戏 {tmdb-1399}",
            files=["S01E01 凛冬将至.mkv", "S01E02 国王大道.mkv", "S01E03 雪诺大人.mkv"],
            cat="电视剧",
        )
        self.assertTrue(r1["match"])
        r2 = heuristic_verify(
            "间谍过家家 {tmdb-120089}",
            files=["第01集 4K.mkv", "第02集 4K.mkv"],
            cat="动漫",
        )
        self.assertTrue(r2["match"])


class TestTier1DedupAndPdirFidGateV130(unittest.TestCase):
    def test_dedups_legacy_savepath_using_tmdb_id_column(self):
        fake_client = mock.MagicMock()
        fake_client.request.return_value = (
            200,
            [{"id": 39, "savepath": "/家庭影院/动漫/间谍过家家", "enabled": True, "tmdb_id": 120089}],
        )
        with mock.patch("lib.ft_clients.CasxClient", return_value=fake_client), \
             mock.patch("lib.ft_common.CircuitBreaker139") as mcb, \
             mock.patch("lib.ft_guards.api139_budget_level", return_value="ok"):
            mcb.return_value.is_open.return_value = False
            res = rp.create_casx_tier1_task(
                "间谍过家家", None, 120089, "anime", [], is_ongoing=True, dry_run=True
            )
        self.assertTrue(res["ok"])
        self.assertEqual(res["status"], "ALREADY_IN_CASX")
        self.assertEqual(res["task_id"], 39)

    def test_preserves_pdir_fid_in_preview_and_rejects_poisoned_subfolder(self):
        fake_client = mock.MagicMock()
        fake_client.request.return_value = (200, [])
        preview_calls = []

        def fake_preview_batch(_cli, urls, **_kw):
            return (
                200,
                {
                    "items": [
                        {
                            "ok": True,
                            "shareurl": urls[0],
                            "resolved_pdir_fid": "FID_SUB_WRONG",
                            "media_profile": {"video_count": 17, "episode_count": 17, "total_size": 15 * 1024**3},
                        }
                    ]
                },
            )

        def fake_preview(_cli, url, pdir_fid=None, **_kw):
            preview_calls.append((url, pdir_fid))
            if pdir_fid == "FID_SUB_WRONG":
                return (
                    200,
                    {"items": [{"name": "韩综.吃货大厨的秘密厨房01.mkv"}, {"name": "韩综.吃货大厨的秘密厨房02.mkv"}]},
                )
            return (200, {"items": [{"name": "间谍过家家"}]})

        with mock.patch("lib.ft_clients.CasxClient", return_value=fake_client), \
             mock.patch("lib.ft_common.CircuitBreaker139") as mcb, \
             mock.patch("lib.ft_guards.api139_budget_level", return_value="ok"), \
             mock.patch("lib.ft_preview_cache.cached_preview_batch", side_effect=fake_preview_batch), \
             mock.patch("lib.ft_preview_cache.cached_preview", side_effect=fake_preview), \
             mock.patch("lib.ft_llm_gate._load_llm_config", return_value=("", "", "")):
            mcb.return_value.is_open.return_value = False
            res = rp.create_casx_tier1_task(
                "间谍过家家",
                2022,
                120089,
                "anime",
                [{"url": "https://yun.139.com/shareweb/#/w/i/TESTSHARE123", "note": "间谍过家家"}],
                is_ongoing=True,
                dry_run=True,
            )
        self.assertFalse(res["ok"])
        self.assertIn("identity_gate_rejected", res["reason"])
        self.assertEqual(preview_calls, [("https://yun.139.com/shareweb/#/w/i/TESTSHARE123", "FID_SUB_WRONG")])


class TestMultiDriveEngineV130(unittest.TestCase):
    def test_catalog_upsert_and_promote_to_139(self):
        cat = mc.new_empty_catalog()
        rel = "电视剧/测试剧 (2026) {tmdb-99999}/测试剧 (2026) - S01E01.strm"
        mc.upsert_replica(
            cat,
            rel_strm=rel,
            provider="guangya",
            cloud_path="/guangya/家庭影院/电视剧/测试剧 (2026) {tmdb-99999}/S01E01.mkv",
            status="healthy",
            size_bytes=1024 * 1024 * 500,
            media_type="tv",
            title="测试剧",
            year=2026,
            tmdb_id=99999,
            season=1,
            episode=1,
        )
        self.assertEqual(cat["entries"][rel]["active_provider"], "guangya")
        pr = mc.promote_to_139(
            cat,
            rel_strm=rel,
            cloud139_path="/家庭影院/电视剧/测试剧 (2026) {tmdb-99999}/S01E01.mkv",
            size_bytes=1024 * 1024 * 500,
        )
        self.assertTrue(pr["promoted"])
        self.assertEqual(cat["entries"][rel]["active_provider"], "cloud139")

    def test_chase_budget_headroom_and_p115_fast_skip(self):
        sig = inspect.signature(ch.run_series_chase)
        self.assertLessEqual(sig.parameters["time_budget_sec"].default, 360.0)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fill = root / "_fill"
            fill.mkdir(parents=True)
            cat_p = fill / "multidrive_catalog.json"
            pol_p = fill / "policy.json"
            pol_p.write_text(json.dumps({"multidrive_strm": {"enabled": True}}), encoding="utf-8")
            cat = mc.new_empty_catalog()
            for idx, name in enumerate(("甲剧", "乙剧"), 1):
                mc.upsert_replica(
                    cat,
                    rel_strm=f"电视剧/{name} (2026) {{tmdb-{2000 + idx}}}/{name} - S01E01.strm",
                    provider="guangya",
                    cloud_path=f"/guangya/家庭影院/电视剧/{name} (2026) {{tmdb-{2000 + idx}}}/S01E01.mp4",
                    status="healthy",
                    size_bytes=1000,
                    media_type="tv",
                    title=name,
                    year=2026,
                    tmdb_id=2000 + idx,
                    season=1,
                    episode=1,
                )
            mc.save_catalog_atomic(cat, cat_p)

            seen_orders = []
            def fake_ingest(**kw):
                seen_orders.append(kw.get("providers_order"))
                if len(seen_orders) == 1:
                    return {
                        "ok": False,
                        "status": "ALL_CANDIDATES_FAILED",
                        "tried": [{"provider": "p115", "mode": "share", "error": "RuntimeError:p115_cookie_expired_990001"}],
                    }
                return {"ok": False, "status": "ALL_CANDIDATES_FAILED", "tried": []}

            res = ch.run_series_chase(
                execute=True,
                max_series=0,
                time_budget_sec=340.0,
                catalog_path=cat_p,
                db_path=root / "none.db",
                policy_path=pol_p,
                official_ep_fn=lambda *a: (3, "Returning Series"),
                lsdir_loader=lambda *a: {},
                search_fn=lambda *a, **kw: {},
                ingest_fn=fake_ingest,
            )
            self.assertTrue(res["ok"])
            self.assertEqual(seen_orders, [("guangya", "p115"), ("guangya",)])

    def test_gateway_module_sanitized_defaults(self):
        self.assertNotIn("0uuu.cn", gw.DEFAULT_PUBLIC_HOST)
        self.assertNotIn("0uuu.cn", mc.DEFAULT_STRM_BASE_URL)
        self.assertTrue(callable(ing.ingest_zero_relay))

    def test_placeholder_replay_isolates_urls_under_dl_ph(self):
        with tempfile.TemporaryDirectory() as td:
            show_dir = Path(td) / "测试剧 (2026)"
            show_dir.mkdir(parents=True)
            (show_dir / "测试剧 - S01E01.strm").write_text(
                "https://mv.example.com:8443/dl/auto/tv/S01E01.mkv\n", encoding="utf-8"
            )
            rc = phr.replay([{"dir": str(show_dir), "template": "测试剧 - S01E01.strm", "eps": [2]}])
            self.assertEqual(rc, 0)
            out_txt = (show_dir / "测试剧 - S01E02.strm").read_text(encoding="utf-8").strip()
            self.assertIn("/dl/ph/", out_txt)
            self.assertNotIn("/dl/auto/", out_txt)


if __name__ == "__main__":
    unittest.main()
