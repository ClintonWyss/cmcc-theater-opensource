#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Regression & unit tests for v1.2.2: 3-Layer Content-Hash Dedup & Cloud Staging TTL GC."""
from __future__ import annotations

import pathlib
import sys
import tempfile
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from lib.ft_hash_dedup import (
    classify_path,
    parse_iso_ts,
    plan_cloud_staging_gc,
    plan_hash_dedup,
)
import ft_hash_dedup
import ft_strm_publish
import ft_worker


class TestV122HashDedupAndStagingGC(unittest.TestCase):
    def test_layer2_priority_prefers_formal_canonical_and_ascii_over_newest(self):
        # Formal vs Staging: formal MUST win even when staging copy is newer!
        files = [
            {
                "fileId": "fid_stage_newer",
                "path": ".去重隔离_20261214_牧神记112/牧神记 (2024) - S01E112.4K.mkv",
                "size": 2999825071,
                "contentHash": "5d373ca57d3402bc",
                "updatedAt": "2026-12-14T08:46:35+08:00",
            },
            {
                "fileId": "fid_formal_older",
                "path": "动漫/牧神记/牧神记 (2024) - S01E112.mkv",
                "size": 2999825071,
                "contentHash": "5d373ca57d3402bc",
                "updatedAt": "2026-12-13T11:58:35+08:00",
            },
            # Same formal directory: ASCII () older MUST win over full-width （） newer!
            {
                "fileId": "fid_ascii_older",
                "path": "动漫/神印王座/终局之战 导演剪辑版(4K 臻彩 10bit HiFi).mkv",
                "size": 3354225252,
                "contentHash": "a23c3426f4833810",
                "updatedAt": "2026-10-27T20:03:41+08:00",
            },
            {
                "fileId": "fid_cjk_newer",
                "path": "动漫/神印王座/终局之战 导演剪辑版（4K 臻彩 10bit HiFi）.mkv",
                "size": 3354225252,
                "contentHash": "a23c3426f4833810",
                "updatedAt": "2026-11-18T06:04:38+08:00",
            },
        ]
        plan = plan_hash_dedup(files)
        self.assertEqual(plan["video_duplicate_group_count"], 2)
        self.assertEqual(plan["conflict_group_count"], 0)
        self.assertEqual(plan["auto_delete_count"], 2)

        del_map = {x["fileId"]: x for x in plan["auto_delete"]}
        self.assertIn("fid_stage_newer", del_map)
        self.assertEqual(del_map["fid_stage_newer"]["reason"], "formal_copy_exists")
        self.assertEqual(del_map["fid_stage_newer"]["keeper_fileId"], "fid_formal_older")

        self.assertIn("fid_cjk_newer", del_map)
        self.assertEqual(del_map["fid_cjk_newer"]["reason"], "same_work_exact_hash")
        self.assertEqual(del_map["fid_cjk_newer"]["keeper_fileId"], "fid_ascii_older")

    def test_layer2_conflict_protection_red_line_blocks_cross_tmdb_auto_delete(self):
        files = [
            {
                "fileId": "fid_hope",
                "path": "电影/希望 (2026) {tmdb-1058424}/希望.2026.mp4",
                "size": 6133194633,
                "contentHash": "92e3bfa8939b8a81",
                "updatedAt": "2026-10-12T07:32:15+08:00",
            },
            {
                "fileId": "fid_oak",
                "path": "电影/逃出绝命街 (2026) {tmdb-1101383}/逃出绝命街.2026.mp4",
                "size": 6133194633,
                "contentHash": "92e3bfa8939b8a81",
                "updatedAt": "2026-11-18T13:07:38+08:00",
            },
        ]
        plan = plan_hash_dedup(files)
        self.assertEqual(plan["auto_delete_count"], 0)
        self.assertEqual(plan["conflict_group_count"], 1)
        self.assertEqual(plan["conflict_bytes"], 6133194633)

        # Default execution MUST NOT trash either file
        trashed = []
        gc_empty = plan_cloud_staging_gc(files, [])
        res_default = ft_hash_dedup.execute_reclamation(
            plan, gc_empty, apply=True, trash_fn=lambda ids: trashed.extend(ids)
        )
        self.assertEqual(res_default["trashed_files"], 0)
        self.assertEqual(trashed, [])

        # Refuses to delete BOTH copies even if caller passes both fileIds!
        res_both = ft_hash_dedup.execute_reclamation(
            plan,
            gc_empty,
            apply=True,
            resolve_delete_fids=["fid_hope", "fid_oak"],
            trash_fn=lambda ids: trashed.extend(ids),
        )
        self.assertEqual(res_both["trashed_files"], 0)

        # Explicit adjudication deleting only the verified bogus copy succeeds
        res_one = ft_hash_dedup.execute_reclamation(
            plan,
            gc_empty,
            apply=True,
            resolve_delete_fids=["fid_hope"],
            trash_fn=lambda ids: trashed.extend(ids),
        )
        self.assertEqual(res_one["trashed_files"], 1)
        self.assertEqual(trashed, ["fid_hope"])

    def test_layer1_same_tmdb_across_renamed_dirs_auto_dedups_keeping_canonical(self):
        files = [
            {
                "fileId": "fid_untagged_dir",
                "path": "电视剧/示例剧/示例剧 E01.mkv",
                "size": 1500000000,
                "contentHash": "abcd1234",
                "updatedAt": "2026-12-01T10:00:00+08:00",
            },
            {
                "fileId": "fid_canonical_dir",
                "path": "电视剧/示例剧 (2026) {tmdb-999001}/示例剧 (2026) - S01E01.mkv",
                "size": 1500000000,
                "contentHash": "abcd1234",
                "updatedAt": "2026-12-10T10:00:00+08:00",
            },
        ]
        # Different work_dir and only one has tmdb_id -> fails closed to conflict_review!
        plan = plan_hash_dedup(files)
        self.assertEqual(plan["conflict_group_count"], 1)

        # When BOTH carry the same {tmdb-999001}, canonical S01E01 wins & auto-deletes the duplicate!
        files[0]["path"] = "电视剧/示例剧旧名 {tmdb-999001}/示例剧 E01.mkv"
        plan2 = plan_hash_dedup(files)
        self.assertEqual(plan2["conflict_group_count"], 0)
        self.assertEqual(plan2["auto_delete_count"], 1)
        self.assertEqual(plan2["auto_delete"][0]["fileId"], "fid_untagged_dir")
        self.assertEqual(plan2["auto_delete"][0]["keeper_fileId"], "fid_canonical_dir")

    def test_layer3_cloud_staging_ttl_gc_and_active_and_restricted_protections(self):
        now_ts = parse_iso_ts("2026-12-19T23:00:00+08:00")
        assert now_ts is not None

        dirs = [
            {"fileId": "d_inc", "path": "_incoming", "updatedAt": "2026-12-19T22:00:00+08:00"},
            {"fileId": "d_stall", "path": "_incoming/stall-dup-1575-20261217", "updatedAt": "2026-12-17T21:31:12+08:00"},
            {"fileId": "d_old_orphan", "path": "_incoming/orphan-20261201", "updatedAt": "2026-12-01T10:00:00+08:00"},
            {"fileId": "d_active", "path": "_incoming/relay_active_job", "updatedAt": "2026-12-01T10:00:00+08:00"},
            {"fileId": "d_rr_root", "path": ".受限补源复核", "updatedAt": "2026-12-05T13:07:37+08:00"},
            {"fileId": "d_rr_batch", "path": ".受限补源复核/20261205", "updatedAt": "2026-12-05T13:50:38+08:00"},
            {"fileId": "d_rr_show", "path": ".受限补源复核/20261205/大主宰", "updatedAt": "2026-12-05T13:50:38+08:00"},
            {"fileId": "d_rr_fail", "path": ".受限补源复核/20261205/大主宰/完整解码失败", "updatedAt": "2026-12-05T13:50:38+08:00"},
        ]
        files = [
            # Formal copy covering stall-dup
            {
                "fileId": "f_formal_e18",
                "path": "电视剧/云初令 (2026) {tmdb-310818}/云初令 (2026) - S01E18.iso",
                "size": 1893335040,
                "contentHash": "a42b341383ef4280",
                "updatedAt": "2026-12-17T21:29:25+08:00",
            },
            # Covered staging unit (age 2d < 7d, still immediately reclaimable!)
            {
                "fileId": "f_stall_e18",
                "path": "_incoming/stall-dup-1575-20261217/E18.iso",
                "size": 1893335040,
                "contentHash": "a42b341383ef4280",
                "updatedAt": "2026-12-17T21:31:11+08:00",
            },
            # Expired orphan (>7d) with no active job -> auto_delete_unit
            {
                "fileId": "f_old_orphan",
                "path": "_incoming/orphan-20261201/leftover.mp4",
                "size": 500000000,
                "contentHash": "1111aaaa",
                "updatedAt": "2026-12-01T10:00:00+08:00",
            },
            # Active job (>7d but active in ledger) -> skip_active
            {
                "fileId": "f_active",
                "path": "_incoming/relay_active_job/uploading.mp4",
                "size": 900000000,
                "contentHash": "2222bbbb",
                "updatedAt": "2026-12-01T10:00:00+08:00",
            },
            # Restricted review: intra-staging duplicate + unique playable replacement
            {
                "fileId": "f_rr_e53",
                "path": ".受限补源复核/20261205/大主宰/S01E53.mkv",
                "size": 1968803961,
                "contentHash": "d46ba73a99e2b07c",
                "updatedAt": "2026-12-05T13:07:42+08:00",
            },
            {
                "fileId": "f_rr_e53_dup",
                "path": ".受限补源复核/20261205/大主宰/完整解码失败/第53集 4K.mkv",
                "size": 1968803961,
                "contentHash": "d46ba73a99e2b07c",
                "updatedAt": "2026-12-05T13:50:38+08:00",
            },
        ]

        dedup = plan_hash_dedup(files)
        auto_fids = {x["fileId"] for x in dedup["auto_delete"]}
        self.assertEqual(auto_fids, {"f_stall_e18", "f_rr_e53_dup"})

        gc = plan_cloud_staging_gc(
            files,
            dirs,
            now_ts=now_ts,
            ttl_days=7.0,
            active_job_ids={"relay_active_job"},
            protect_restricted_review=True,
            already_deleted_fids=auto_fids,
        )
        auto_units = {u["unit_path"]: u for u in gc["auto_delete_units"]}
        self.assertIn("_incoming/stall-dup-1575-20261217", auto_units)
        self.assertEqual(auto_units["_incoming/stall-dup-1575-20261217"]["reason"], "all_files_covered_by_formal_or_empty")
        self.assertIn("_incoming/orphan-20261201", auto_units)
        self.assertIn("staging_ttl_expired", auto_units["_incoming/orphan-20261201"]["reason"])

        # Container root `_incoming` must NEVER appear in auto_delete_units
        self.assertNotIn("_incoming", auto_units)

        # Active relay job protected
        self.assertEqual([u["unit_path"] for u in gc["skipped_active_units"]], ["_incoming/relay_active_job"])

        # Restricted review unique files protected, while empty duplicate subdir IS reclaimed!
        self.assertEqual([u["unit_path"] for u in gc["protected_review_units"]], [".受限补源复核/20261205"])
        self.assertEqual([s["path"] for s in gc["empty_staging_subdirs"]], [".受限补源复核/20261205/大主宰/完整解码失败"])

    def test_worker_allowlist_and_strm_publish_staging_guards(self):
        self.assertIn("hash_dedup", ft_worker.JOB_ALLOWLIST)
        self.assertEqual(classify_path("电视剧/云初令 (2026) {tmdb-310818}/云初令 (2026) - S01E18.iso").tier, 300)
        self.assertEqual(classify_path("_incoming/stall-dup-1575-20261217/E18.iso").tier, 100)

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            for bad_dir in ("去重隔离_20261214", "受限补源暂存/20261205", "_incoming/foo"):
                p = root / bad_dir
                p.mkdir(parents=True)
                (p / "sample.strm").write_text("http://x/1\n")
            good = root / "电影" / "正常电影 (2026) {tmdb-123}"
            good.mkdir(parents=True)
            (good / "正常电影 (2026).strm").write_text("http://x/2\n")
            raw_strms, _, _ = ft_strm_publish._scan_raw(str(root))
            self.assertEqual(list(raw_strms.keys()), ["电影/正常电影 (2026) {tmdb-123}/正常电影 (2026).strm"])


if __name__ == "__main__":
    unittest.main()
