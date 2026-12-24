#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Boundary & fault-injection regression suite (v1.3.0 / W3-2).

Covers real business code paths with temporary directories and local mocks only:
- 3-layer SHA-256 hash dedup & cross-TMDB conflict red line / staging TTL GC
- STRM dual-buffer publish, staging leak protection, TV guards & placeholder gates
- ft-worker / ft_scheduler_guard single-writer coordination and lock cleanup
- Web backend auth, rate-limit, read-only .env, host-only rc=78, malformed input
- Relay package sanitizer & disk/115/night-window guard boundaries
"""
from __future__ import annotations

import contextlib
import datetime
import fcntl
import io
import json
import os
import pathlib
import stat
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
import warnings
from unittest import mock
from urllib.parse import unquote

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"
for _p in (str(REPO_ROOT), str(SCRIPTS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from fastapi.testclient import TestClient  # noqa: E402
from starlette.requests import Request as StarletteRequest  # noqa: E402

from lib import ft_hash_dedup as hd  # noqa: E402
import ft_hash_dedup  # noqa: E402
import ft_relay_pipeline  # noqa: E402
import ft_scheduler_guard  # noqa: E402
import ft_strm_publish  # noqa: E402
import ft_worker  # noqa: E402
from web.backend import action_runner, auth, config_service, demo_provider  # noqa: E402
from web.backend.main import app as web_app  # noqa: E402


@contextlib.contextmanager
def quiet():
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        yield


@contextlib.contextmanager
def hash_dedup_env(root: pathlib.Path):
    fill = root / "fill"
    with mock.patch.multiple(
        ft_hash_dedup,
        STATE_DIR=fill,
        REPORT_PATH=fill / "hash_dedup_report.json",
        CONFLICTS_PATH=fill / "hash_dedup_conflicts.json",
        LOCK_PATH=root / "hash_dedup.lock",
        POLICY_PATH=root / "missing_policy.json",
        LEDGER_PATH=root / "missing_ledger.json",
        CASX_DB_PATH=root / "missing_app.db",
        PIPELINE_LOCK_PATH=root / "missing_pipeline.lock",
        _active_relay_job_ids=lambda *a, **k: set(),
        _active_casx_savepaths=lambda *a, **k: set(),
        _pipeline_lock_busy=lambda: False,
    ):
        yield types.SimpleNamespace(
            root=root,
            fill=fill,
            report=fill / "hash_dedup_report.json",
            conflicts=fill / "hash_dedup_conflicts.json",
            lock=root / "hash_dedup.lock",
        )


def write_scan(path: pathlib.Path, files, dirs=None, errors=None) -> pathlib.Path:
    doc = {"files": list(files or []), "dirs": list(dirs or []), "errors": list(errors or [])}
    path.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
    return path


def run_hd_cli(argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = ft_hash_dedup.main(argv)
    return rc, out.getvalue(), err.getvalue()


@contextlib.contextmanager
def publish_env(root: pathlib.Path, plist_items=None, *, default_layout: bool = False):
    proj = root / "proj"
    proj.mkdir(parents=True, exist_ok=True)
    if default_layout:
        raw = proj / "strm_raw"
        pubd = proj / "strm"
    else:
        raw = root / "rawdrop"
        pubd = root / "published"
    fill = root / "fill"
    raw.mkdir(parents=True, exist_ok=True)
    pubd.mkdir(parents=True, exist_ok=True)
    fill.mkdir(parents=True, exist_ok=True)
    plist = root / "placeholder_list.json"
    items = [] if plist_items is None else plist_items
    plist.write_text(json.dumps({"items": items}, ensure_ascii=False), encoding="utf-8")
    lock = root / "strm_publish.lock"
    with mock.patch.multiple(
        ft_strm_publish,
        PROJ=str(proj),
        RAW_ROOT=str(raw),
        PUB_ROOT=str(pubd),
        STATE_FILE=str(fill / "state.json"),
        META_CACHE_FILE=str(fill / "meta.json"),
        FAST_STATE_FILE=str(fill / "fast.json"),
        PLIST_FILE=str(plist),
        LOG_FILE=str(fill / "pub.log"),
        LOCK_FILE=str(lock),
        REPLAY_TS_FILE=str(root / "replay.ts"),
        PAUSE_PUBLISH_FILE=str(fill / "paused.json"),
        GATE_ALERT_FILE=str(fill / "gate_alert.ts"),
    ):
        yield types.SimpleNamespace(
            root=root, proj=proj, raw=raw, pub=pubd, fill=fill, plist=plist, lock=lock
        )


def write_strm(path: pathlib.Path, rel: str, body: str) -> pathlib.Path:
    fp = path / rel
    fp.parent.mkdir(parents=True, exist_ok=True)
    fp.write_text(body, encoding="utf-8")
    return fp


def strm_url(title_path: str, prefix: str | None = None) -> str:
    base = prefix or ft_strm_publish.PREFIX
    return base + "/dl/" + title_path


@contextlib.contextmanager
def web_client(*, demo: bool = False, password: str = "Live$Pass2026",
               secret: str = "unit-test-ephemeral-signing-key-2026", extra=None):
    env = {
        "FT_WEB_DEMO_MODE": "true" if demo else "false",
        "FT_WEB_ADMIN_USER": "admin",
        "FT_WEB_ADMIN_PASSWORD": "" if demo else password,
        "FT_WEB_SESSION_SECRET": secret,
    }
    env.update(extra or {})
    auth.reset_login_rate_limiter()
    demo_provider.reset_demo_state()
    config_service.reset_demo_overrides()
    try:
        with mock.patch.dict(os.environ, env, clear=False):
            yield TestClient(web_app, raise_server_exceptions=False)
    finally:
        auth.reset_login_rate_limiter()
        demo_provider.reset_demo_state()
        config_service.reset_demo_overrides()


def login(client: TestClient, username: str = "admin", password: str = "Live$Pass2026"):
    resp = client.post("/api/auth/login", json={"username": username, "password": password})
    return resp


class TestV130HashDedupBoundaries(unittest.TestCase):
    def test_conflict_cross_tmdb_dirs_writes_conflicts_json_and_zero_deletes(self):
        with tempfile.TemporaryDirectory(prefix="ft-w3-hd-") as td:
            root = pathlib.Path(td)
            scan = write_scan(
                root / "scan.json",
                [
                    {
                        "fileId": "fid_hope",
                        "path": "/139/家庭影院/电影/希望 (2026) {tmdb-1058424}/希望.2026.mp4",
                        "size": 6133194633,
                        "contentHash": "92E3BFA8939B8A81",
                        "updatedAt": "2026-10-12T07:32:15+08:00",
                    },
                    {
                        "fileId": "fid_oak",
                        "path": "/139/家庭影院/电影/逃出绝命街 (2026) {tmdb-1101383}/逃出绝命街.2026.mp4",
                        "size": 6133194633,
                        "contentHash": "92e3bfa8939b8a81",
                        "updatedAt": "2026-11-18T13:07:38+08:00",
                    },
                ],
            )
            with hash_dedup_env(root) as env, mock.patch(
                "lib.ft_139_uploader.Cloud139Client.trash_items",
                side_effect=AssertionError("conflict red line must not call trash"),
            ):
                rc, out, _err = run_hd_cli(
                    ["--scan-json", str(scan), "--apply", "--cloud-root", "/139/家庭影院", "--json"]
                )
                self.assertEqual(rc, 0)
                report = json.loads(out)
                self.assertEqual(report["dedup"]["conflict_group_count"], 1)
                self.assertEqual(report["dedup"]["auto_delete_count"], 0)
                self.assertEqual(report["execution"]["trashed_files"], 0)
                self.assertEqual(report["execution"]["trashed_dirs"], 0)
                self.assertTrue(env.conflicts.is_file())
                conflicts_doc = json.loads(env.conflicts.read_text(encoding="utf-8"))
                self.assertEqual(conflicts_doc["conflict_count"], 1)
                group = conflicts_doc["conflicts"][0]
                self.assertEqual(group["contentHash"], "92e3bfa8939b8a81")
                self.assertEqual(
                    {it["fileId"] for it in group["all_items"]}, {"fid_hope", "fid_oak"}
                )
                self.assertEqual(
                    group["conflicting_items"][0]["reason"], "cross_formal_dir_conflict"
                )
                self.assertIn("protected_staging_review", conflicts_doc)

    def test_conflict_finding_rc_returns_2_without_apply(self):
        with tempfile.TemporaryDirectory(prefix="ft-w3-hd-") as td:
            root = pathlib.Path(td)
            scan = write_scan(
                root / "scan.json",
                [
                    {
                        "fileId": "a",
                        "path": "电影/甲 (2026) {tmdb-1}/甲.2026.mp4",
                        "size": 100,
                        "contentHash": "deadbeef",
                        "updatedAt": "2026-10-01T00:00:00+08:00",
                    },
                    {
                        "fileId": "b",
                        "path": "电影/乙 (2026) {tmdb-2}/乙.2026.mp4",
                        "size": 100,
                        "contentHash": "deadbeef",
                        "updatedAt": "2026-10-02T00:00:00+08:00",
                    },
                ],
            )
            with hash_dedup_env(root) as env:
                rc, _out, _err = run_hd_cli(
                    ["--scan-json", str(scan), "--finding-rc", "--cloud-root", "/139/家庭影院"]
                )
                self.assertEqual(rc, 2)
                report = json.loads(env.report.read_text(encoding="utf-8"))
                self.assertFalse(report["apply"])
                self.assertEqual(report["execution"]["planned_file_deletes"], 0)
                self.assertTrue(env.conflicts.is_file())

    def test_scan_errors_fail_closed_rc1_no_report_written(self):
        with tempfile.TemporaryDirectory(prefix="ft-w3-hd-") as td:
            root = pathlib.Path(td)
            with hash_dedup_env(root) as env, mock.patch.object(
                ft_hash_dedup,
                "scan_139_full_tree",
                return_value={
                    "files": [],
                    "dirs": [],
                    "total_files": 0,
                    "total_dirs": 0,
                    "errors": [{"path": "电影", "error": "RuntimeError: list failed"}],
                },
            ):
                rc, out, _err = run_hd_cli(
                    ["--cloud-root", "/139/家庭影院", "--apply", "--json"]
                )
                self.assertEqual(rc, 1)
                payload = json.loads(out)
                self.assertFalse(payload["ok"])
                self.assertEqual(payload["reason"], "scan_errors_fail_closed")
                self.assertFalse(env.report.exists())
                self.assertFalse(env.conflicts.exists())

    def test_empty_scan_tree_succeeds_and_writes_zero_conflicts(self):
        with tempfile.TemporaryDirectory(prefix="ft-w3-hd-") as td:
            root = pathlib.Path(td)
            scan = write_scan(root / "scan.json", [], [])
            with hash_dedup_env(root) as env:
                rc, out, _err = run_hd_cli(
                    ["--scan-json", str(scan), "--cloud-root", "/139/家庭影院", "--json"]
                )
                self.assertEqual(rc, 0)
                report = json.loads(out)
                self.assertTrue(report["ok"])
                self.assertEqual(report["scan_summary"]["total_files"], 0)
                self.assertEqual(report["dedup"]["duplicate_group_count"], 0)
                self.assertEqual(report["staging_gc"]["auto_delete_unit_count"], 0)
                doc = json.loads(env.conflicts.read_text(encoding="utf-8"))
                self.assertEqual(doc["conflict_count"], 0)
                self.assertEqual(doc["conflicts"], [])

    def test_corrupted_scan_entries_are_skipped_without_crash(self):
        with tempfile.TemporaryDirectory(prefix="ft-w3-hd-") as td:
            root = pathlib.Path(td)
            files = [
                {"fileId": "bad1"},
                {"fileId": "bad2", "path": "电影/A/x.mkv", "size": "not-a-number", "contentHash": "abc"},
                {"fileId": "ok1", "path": "电影/A/x.mkv", "size": 100, "contentHash": "abc"},
                {"fileId": "ok2", "path": "电影/B/y.mkv", "size": 200, "contentHash": "abc"},
                {"fileId": "nopath", "size": 5, "contentHash": "zz"},
            ]
            dirs = [{}, {"path": ""}, {"path": "_incoming/broken", "fileId": None}]
            plan = hd.plan_hash_dedup(files, cloud_root="/139/家庭影院")
            self.assertEqual(plan["skipped_no_hash"], 2)
            self.assertEqual(plan["duplicate_group_count"], 0)
            gc = hd.plan_cloud_staging_gc(files, dirs, cloud_root="/139/家庭影院", now_ts=1000.0)
            self.assertEqual(gc["auto_delete_unit_count"], 1)
            self.assertEqual(gc["auto_delete_units"][0]["unit_path"], "_incoming/broken")

            scan = write_scan(root / "scan.json", files, dirs)
            with hash_dedup_env(root):
                rc, out, _err = run_hd_cli(
                    ["--scan-json", str(scan), "--cloud-root", "/139/家庭影院", "--json"]
                )
                self.assertEqual(rc, 0)
                self.assertTrue(json.loads(out)["ok"])

    def test_scan_139_full_tree_missing_root_raises_and_listing_errors_collected(self):
        class MissingRootClient:
            def resolve_path(self, *_a, **_k):
                return ""

        with mock.patch("lib.ft_139_uploader.Cloud139Client", MissingRootClient):
            with self.assertRaises(RuntimeError) as ctx:
                ft_hash_dedup.scan_139_full_tree("/139/家庭影院")
            self.assertIn("cloud_root_not_found", str(ctx.exception))

        calls = {"n": 0}

        class FailingListClient:
            def resolve_path(self, *_a, **_k):
                return "root_fid"

            def list_dir(self, _fid):
                calls["n"] += 1
                raise RuntimeError("listing failed")

        with mock.patch("lib.ft_139_uploader.Cloud139Client", FailingListClient), mock.patch(
            "ft_hash_dedup.time.sleep", return_value=None
        ):
            res = ft_hash_dedup.scan_139_full_tree("/139/家庭影院")
        self.assertEqual(calls["n"], 3)
        self.assertEqual(len(res["errors"]), 1)
        self.assertEqual(res["errors"][0]["path"], "")
        self.assertEqual(res["total_files"], 0)
        self.assertEqual(res["total_dirs"], 0)

    def test_classify_path_formal_tiers_staging_kinds_and_tmdb_variants(self):
        cases = [
            ("电影/希望 (2026) {tmdb-1058424}/希望.2026.mp4", True, 300, "电影", 1058424),
            ("电影/无年份 {tmdb-1058424}/希望.mp4", True, 250, "电影", 1058424),
            ("电影/无标签/希望.2026.mp4", True, 200, "电影", None),
            ("电视剧/示例剧 (2026) {tmdb-999001}/示例剧 (2026) - S01E01.mkv", True, 300, "电视剧", 999001),
            ("电视剧/示例剧/示例剧 S01E01.mkv", True, 250, "电视剧", None),
            ("电视剧/示例剧/示例剧 第01集.mkv", True, 200, "电视剧", None),
            ("电视剧/示例剧/示例剧 E01.mkv", True, 200, "电视剧", None),
            ("动漫/牧神记/牧神记 (2024) - S01E112.mkv", True, 250, "动漫", None),
            ("动漫/示例 {tmdbid:456}/示例 - S01E02.mkv", True, 300, "动漫", 456),
            ("电影/示例 [tmdb=789]/示例.2026.mp4", True, 300, "电影", 789),
        ]
        for path, formal, tier, cat, tmdb_id in cases:
            info = hd.classify_path(path)
            self.assertEqual(info.is_formal, formal, path)
            self.assertEqual(info.tier, tier, path)
            self.assertEqual(info.category, cat, path)
            self.assertEqual(info.tmdb_id, tmdb_id, path)
            self.assertIsNone(info.staging_kind, path)

        staging = [
            ("_incoming/stall-dup-1575-20261217/E18.iso", "incoming"),
            (".去重隔离_20261214_牧神记112/牧神记 - S01E112.4K.mkv", "dedup_quarantine"),
            (".受限补源复核/20261205/大主宰/S01E53.mkv", "restricted_review"),
            ("_quarantine/bad/x.mp4", "quarantine"),
            (".quarantine/bad/x.mp4", "quarantine"),
            (".cache/x.mp4", "other_non_formal"),
            ("电影/Some/_incoming/job/a.strm", "incoming"),
            ("电视剧/Show (2026) {tmdb-1}/.去重隔离_x/a.strm", "dedup_quarantine"),
            ("电影/Some/stall-dup-1/a.mkv", "stall_dup"),
        ]
        for path, kind in staging:
            info = hd.classify_path(path)
            self.assertFalse(info.is_formal, path)
            self.assertEqual(info.tier, 100, path)
            self.assertEqual(info.staging_kind, kind, path)

        punct = hd.classify_path("电影/示例/终局之战（4K 臻彩）.mkv")
        self.assertTrue(punct.has_fullwidth_punct)
        ascii_info = hd.classify_path("电影/示例/终局之战(4K 臻彩).mkv")
        self.assertFalse(ascii_info.has_fullwidth_punct)

    def test_norm_rel_path_cloud_root_backslash_nfc_and_prefixes(self):
        self.assertEqual(
            hd.norm_rel_path("/139/家庭影院/电影/A/x.mkv", cloud_root="/139/家庭影院"),
            "电影/A/x.mkv",
        )
        self.assertEqual(hd.norm_rel_path("/139/家庭影院/电影/A/x.mkv"), "电影/A/x.mkv")
        self.assertEqual(hd.norm_rel_path("/家庭影院/电影/A/x.mkv"), "电影/A/x.mkv")
        self.assertEqual(hd.norm_rel_path("139/家庭影院/电影/A/x.mkv"), "电影/A/x.mkv")
        self.assertEqual(
            hd.norm_rel_path("139\\家庭影院\\电影\\A\\x.mkv"), "电影/A/x.mkv"
        )
        self.assertEqual(
            hd.norm_rel_path("电影/A/cafe\u0301.mkv"), "电影/A/caf\u00e9.mkv"
        )
        self.assertEqual(hd.norm_rel_path("/139/家庭影院", cloud_root="/139/家庭影院"), "")
        self.assertEqual(hd.norm_rel_path("", cloud_root="/139/家庭影院"), "")
        empty = hd.classify_path("")
        self.assertFalse(empty.is_formal)
        self.assertEqual(empty.tier, 100)
        self.assertEqual(empty.rel_path, "")

    def test_same_tmdb_renamed_dirs_auto_delete_and_different_tmdb_conflict(self):
        files = [
            {
                "fileId": "old_name",
                "path": "电视剧/示例剧旧名 {tmdb-999001}/示例剧 E01.mkv",
                "size": 1500000000,
                "contentHash": "abcd1234",
                "updatedAt": "2026-12-01T10:00:00+08:00",
            },
            {
                "fileId": "canonical",
                "path": "电视剧/示例剧 (2026) {tmdb-999001}/示例剧 (2026) - S01E01.mkv",
                "size": 1500000000,
                "contentHash": "abcd1234",
                "updatedAt": "2026-12-10T10:00:00+08:00",
            },
            {
                "fileId": "conflict_a",
                "path": "动漫/甲 (2026) {tmdb-111}/甲.2026.mkv",
                "size": 200,
                "contentHash": "ffff0000",
                "updatedAt": "2026-12-01T10:00:00+08:00",
            },
            {
                "fileId": "conflict_b",
                "path": "动漫/乙 (2026) {tmdb-222}/乙.2026.mkv",
                "size": 200,
                "contentHash": "ffff0000",
                "updatedAt": "2026-12-02T10:00:00+08:00",
            },
        ]
        plan = hd.plan_hash_dedup(files)
        self.assertEqual(plan["conflict_group_count"], 1)
        self.assertEqual(plan["auto_delete_count"], 1)
        deleted = plan["auto_delete"][0]
        self.assertEqual(deleted["fileId"], "old_name")
        self.assertEqual(deleted["reason"], "same_work_exact_hash")
        self.assertEqual(deleted["keeper_fileId"], "canonical")
        conflict = plan["conflicts"][0]
        self.assertEqual(conflict["contentHash"], "ffff0000")
        self.assertEqual(
            {it["fileId"] for it in conflict["conflicting_items"]} & {"conflict_a", "conflict_b"},
            {"conflict_a", "conflict_b"} - {conflict["keeper_candidate"]["fileId"]},
        )

    def test_fingerprint_extraction_variants_and_non_video_flag(self):
        self.assertEqual(
            hd.extract_file_fingerprint({"contentHash": "  ABC123 ", "size": "42"}),
            ("abc123", 42),
        )
        self.assertEqual(
            hd.extract_file_fingerprint({"content_hash": "dead", "size": 7}), ("dead", 7)
        )
        self.assertEqual(
            hd.extract_file_fingerprint({"sha256": "BEEF", "size": 8}), ("beef", 8)
        )
        self.assertEqual(hd.extract_file_fingerprint({"md5": "cafe", "size": 9}), ("cafe", 9))
        self.assertEqual(
            hd.extract_file_fingerprint({"hash_info": {"sha256": "FACE"}, "size": 10}),
            ("face", 10),
        )
        self.assertEqual(hd.extract_file_fingerprint({"size": 10}), ("", 10))
        self.assertEqual(hd.extract_file_fingerprint({"contentHash": "x"}), ("x", 0))

        files = [
            {"fileId": "v1", "path": "电影/A/a.mkv", "size": 100, "contentHash": "vhash"},
            {"fileId": "v2", "path": "电影/A/b.mkv", "size": 100, "contentHash": "vhash"},
            {"fileId": "n1", "path": "电影/A/x.nfo", "size": 200, "contentHash": "nvhash"},
            {"fileId": "n2", "path": "电影/A/y.nfo", "size": 200, "contentHash": "nvhash"},
            {"fileId": "diffsize", "path": "电影/A/c.mkv", "size": 101, "contentHash": "vhash"},
            {"fileId": "zero", "path": "电影/A/zero.mkv", "size": 0, "contentHash": "zhash"},
            {"fileId": "nohash", "path": "电影/A/nohash.mkv", "size": 5, "contentHash": ""},
        ]
        plan = hd.plan_hash_dedup(files)
        self.assertEqual(plan["skipped_no_hash"], 2)
        self.assertEqual(plan["video_duplicate_group_count"], 1)
        self.assertEqual(plan["non_video_duplicate_group_count"], 1)
        self.assertEqual(plan["auto_delete_count"], 1)
        self.assertEqual(plan["auto_delete"][0]["fileId"], "v2")
        plan_nv = hd.plan_hash_dedup(files, include_non_video=True)
        self.assertEqual(plan_nv["auto_delete_count"], 2)
        self.assertEqual(
            {x["fileId"] for x in plan_nv["auto_delete"]}, {"v2", "n2"}
        )

        nonvideo_only = [
            {"fileId": "n1", "path": "电影/A/a.nfo", "size": 100, "contentHash": "nv"},
            {"fileId": "n2", "path": "电影/A/a.jpg", "size": 100, "contentHash": "nv"},
        ]
        plan_nv_only = hd.plan_hash_dedup(nonvideo_only)
        self.assertEqual(plan_nv_only["video_duplicate_group_count"], 0)
        self.assertEqual(plan_nv_only["non_video_duplicate_group_count"], 1)
        self.assertEqual(plan_nv_only["auto_delete_count"], 0)
        plan_nv_only_inc = hd.plan_hash_dedup(nonvideo_only, include_non_video=True)
        self.assertEqual(plan_nv_only_inc["auto_delete_count"], 1)

    def test_ttl_exact_boundary_expires_and_within_ttl_kept(self):
        now_ts = hd.parse_iso_ts("2026-12-19T23:00:00+08:00")
        assert now_ts is not None

        def iso(delta_sec: float) -> str:
            tz = datetime.timezone(datetime.timedelta(hours=8))
            return datetime.datetime.fromtimestamp(now_ts - delta_sec, tz).isoformat()

        files = [
            {
                "fileId": "f_exact",
                "path": "_incoming/ttl_exact/leftover.mp4",
                "size": 10,
                "contentHash": "aa",
                "updatedAt": iso(7 * 86400),
            },
            {
                "fileId": "f_inside",
                "path": "_incoming/ttl_inside/leftover.mp4",
                "size": 10,
                "contentHash": "bb",
                "updatedAt": iso(6.99 * 86400),
            },
        ]
        dirs = [
            {"fileId": "d_exact", "path": "_incoming/ttl_exact", "updatedAt": iso(7 * 86400)},
            {"fileId": "d_inside", "path": "_incoming/ttl_inside", "updatedAt": iso(6.99 * 86400)},
            {"fileId": "d_empty", "path": "_incoming/empty_unit", "updatedAt": iso(0)},
        ]
        gc = hd.plan_cloud_staging_gc(files, dirs, now_ts=now_ts, ttl_days=7.0)
        auto = {u["unit_path"]: u for u in gc["auto_delete_units"]}
        within = {u["unit_path"]: u for u in gc["within_ttl_units"]}
        self.assertIn("_incoming/ttl_exact", auto)
        self.assertEqual(auto["_incoming/ttl_exact"]["age_days"], 7.0)
        self.assertIn("staging_ttl_expired", auto["_incoming/ttl_exact"]["reason"])
        self.assertIn("_incoming/ttl_inside", within)
        self.assertEqual(within["_incoming/ttl_inside"]["age_days"], 6.99)
        self.assertIn("_incoming/empty_unit", auto)
        self.assertEqual(
            auto["_incoming/empty_unit"]["reason"], "all_files_covered_by_formal_or_empty"
        )

    def test_ttl_expired_active_job_savepath_and_lock_never_reclaimed(self):
        now_ts = hd.parse_iso_ts("2026-12-19T23:00:00+08:00")
        assert now_ts is not None
        old = "2026-12-01T10:00:00+08:00"
        young = "2026-12-19T11:00:00+08:00"
        files = [
            {"fileId": "f1", "path": "_incoming/active_job/x.mp4", "size": 10, "contentHash": "1", "updatedAt": old},
            {"fileId": "f2", "path": "_incoming/active_save/sub/x.mp4", "size": 10, "contentHash": "2", "updatedAt": old},
            {"fileId": "f3", "path": "_incoming/under_parent/x.mp4", "size": 10, "contentHash": "3", "updatedAt": old},
            {"fileId": "f4", "path": "_incoming/young_busy/x.mp4", "size": 10, "contentHash": "4", "updatedAt": young},
            {"fileId": "f5", "path": "_incoming/old_busy/x.mp4", "size": 10, "contentHash": "5", "updatedAt": old},
        ]
        dirs = [
            {"fileId": "d1", "path": "_incoming/active_job", "updatedAt": old},
            {"fileId": "d2", "path": "_incoming/active_save", "updatedAt": old},
            {"fileId": "d3", "path": "_incoming/under_parent", "updatedAt": old},
            {"fileId": "d4", "path": "_incoming/young_busy", "updatedAt": young},
            {"fileId": "d5", "path": "_incoming/old_busy", "updatedAt": old},
        ]
        gc = hd.plan_cloud_staging_gc(
            files,
            dirs,
            cloud_root="/139/家庭影院",
            now_ts=now_ts,
            ttl_days=7.0,
            active_job_ids={"active_job"},
            active_task_savepaths={"/139/家庭影院/_incoming/active_save/sub"},
            pipeline_lock_busy=True,
        )
        skipped = {u["unit_path"] for u in gc["skipped_active_units"]}
        auto = {u["unit_path"] for u in gc["auto_delete_units"]}
        self.assertIn("_incoming/active_job", skipped)
        self.assertIn("_incoming/active_save", skipped)
        self.assertIn("_incoming/young_busy", skipped)
        self.assertIn("_incoming/old_busy", auto)
        self.assertEqual(skipped & auto, set())

        gc_parent = hd.plan_cloud_staging_gc(
            files,
            dirs,
            cloud_root="/139/家庭影院",
            now_ts=now_ts,
            ttl_days=7.0,
            active_task_savepaths={"/139/家庭影院/_incoming"},
        )
        skipped_parent = {u["unit_path"] for u in gc_parent["skipped_active_units"]}
        self.assertIn("_incoming/under_parent", skipped_parent)
        self.assertNotIn("_incoming/under_parent", {u["unit_path"] for u in gc_parent["auto_delete_units"]})

    def test_restricted_review_protected_unless_covered_or_explicitly_disabled(self):
        now_ts = hd.parse_iso_ts("2026-12-19T23:00:00+08:00")
        assert now_ts is not None
        old = "2026-12-05T13:07:42+08:00"
        files = [
            {"fileId": "formal_cov", "path": "电视剧/云初令 (2026) {tmdb-310818}/云初令 (2026) - S01E01.iso", "size": 100, "contentHash": "cov", "updatedAt": old},
            {"fileId": "f_rr_cov", "path": ".受限补源复核/20261206/covered/S01E01.iso", "size": 100, "contentHash": "cov", "updatedAt": old},
            {"fileId": "f_rr_unique", "path": ".受限补源复核/20261205/大主宰/S01E53.mkv", "size": 200, "contentHash": "uniq", "updatedAt": old},
        ]
        dirs = [
            {"fileId": "d_rr_root", "path": ".受限补源复核", "updatedAt": old},
            {"fileId": "d_rr_batch", "path": ".受限补源复核/20261205", "updatedAt": old},
            {"fileId": "d_rr_deep", "path": ".受限补源复核/20261205/大主宰", "updatedAt": old},
            {"fileId": "d_rr_cov_batch", "path": ".受限补源复核/20261206", "updatedAt": old},
        ]
        gc = hd.plan_cloud_staging_gc(files, dirs, now_ts=now_ts, ttl_days=7.0)
        protected = {u["unit_path"]: u for u in gc["protected_review_units"]}
        auto = {u["unit_path"]: u for u in gc["auto_delete_units"]}
        self.assertEqual(set(protected), {".受限补源复核/20261205"})
        self.assertEqual(protected[".受限补源复核/20261205"]["uncovered_files"], 1)
        self.assertIn(".受限补源复核/20261206", auto)
        self.assertEqual(auto[".受限补源复核/20261206"]["reason"], "all_files_covered_by_formal_or_empty")
        self.assertNotIn(".受限补源复核", auto)
        self.assertNotIn(".受限补源复核/20261205/大主宰", protected)

        gc_off = hd.plan_cloud_staging_gc(
            files, dirs, now_ts=now_ts, ttl_days=7.0, protect_restricted_review=False
        )
        auto_off = {u["unit_path"] for u in gc_off["auto_delete_units"]}
        self.assertIn(".受限补源复核/20261205", auto_off)
        self.assertEqual(gc_off["protected_review_unit_count"], 0)

        dedup = hd.plan_hash_dedup(files)
        auto_fids = {x["fileId"] for x in dedup["auto_delete"]}
        self.assertIn("f_rr_cov", auto_fids)
        gc_purge = hd.plan_cloud_staging_gc(
            files, dirs, now_ts=now_ts, ttl_days=7.0, already_deleted_fids=auto_fids
        )
        trashed = []
        res = ft_hash_dedup.execute_reclamation(
            dedup,
            gc_purge,
            apply=True,
            purge_units=[".受限补源复核/20261205"],
            trash_fn=lambda ids: trashed.extend(ids),
        )
        self.assertIn("d_rr_batch", trashed)
        self.assertIn("d_rr_cov_batch", trashed)
        self.assertEqual(res["trashed_dirs"], 2)

    def test_execute_reclamation_dry_run_vs_apply_batches_and_counts(self):
        files = [
            {
                "fileId": "keeper",
                "path": "电影/正常 (2026) {tmdb-1}/正常 (2026).mp4",
                "size": 1000,
                "contentHash": "batchhash",
                "updatedAt": "2026-10-01T00:00:00+08:00",
            }
        ]
        for i in range(55):
            files.append(
                {
                    "fileId": f"stage_{i:02d}",
                    "path": f".去重隔离_20261214/stage_{i:02d}.mp4",
                    "size": 1000,
                    "contentHash": "batchhash",
                    "updatedAt": "2026-12-14T00:00:00+08:00",
                }
            )
        plan = hd.plan_hash_dedup(files)
        self.assertEqual(plan["auto_delete_count"], 55)
        gc_empty = {
            "auto_delete_units": [],
            "within_ttl_units": [],
            "protected_review_units": [],
            "skipped_active_units": [],
            "empty_staging_subdirs": [],
        }
        calls = []
        dry = ft_hash_dedup.execute_reclamation(
            plan, gc_empty, apply=False, trash_fn=lambda ids: calls.append(list(ids))
        )
        self.assertEqual(dry["planned_file_deletes"], 55)
        self.assertEqual(dry["trashed_files"], 0)
        self.assertEqual(calls, [])
        self.assertEqual(dry["reclaimed_bytes"], 55 * 1000)

        applied = ft_hash_dedup.execute_reclamation(
            plan, gc_empty, apply=True, trash_fn=lambda ids: calls.append(list(ids))
        )
        self.assertEqual([len(c) for c in calls], [50, 5])
        self.assertEqual(applied["trashed_files"], 55)
        self.assertEqual(applied["reclaimed_bytes"], 55 * 1000)
        self.assertEqual({r["action"] for r in applied["file_records"]}, {"auto_delete"})

    def test_execute_reclamation_conflict_resolution_refuses_ambiguous_and_unknown(self):
        files = [
            {
                "fileId": "f1",
                "path": "电影/甲 (2026) {tmdb-1}/甲.2026.mp4",
                "size": 500,
                "contentHash": "conf",
                "updatedAt": "2026-10-01T00:00:00+08:00",
            },
            {
                "fileId": "f2",
                "path": "电影/乙 (2026) {tmdb-2}/乙.2026.mp4",
                "size": 500,
                "contentHash": "conf",
                "updatedAt": "2026-10-02T00:00:00+08:00",
            },
        ]
        plan = hd.plan_hash_dedup(files)
        gc_empty = {
            "auto_delete_units": [],
            "within_ttl_units": [],
            "protected_review_units": [],
            "skipped_active_units": [],
            "empty_staging_subdirs": [],
        }
        calls = []
        res_both = ft_hash_dedup.execute_reclamation(
            plan,
            gc_empty,
            apply=True,
            resolve_delete_fids=["f1", "f2"],
            trash_fn=lambda ids: calls.append(list(ids)),
        )
        self.assertEqual(res_both["planned_file_deletes"], 0)
        self.assertEqual(calls, [])
        res_unknown = ft_hash_dedup.execute_reclamation(
            plan,
            gc_empty,
            apply=True,
            resolve_delete_fids=["does_not_exist"],
            trash_fn=lambda ids: calls.append(list(ids)),
        )
        self.assertEqual(res_unknown["planned_file_deletes"], 0)
        res_one = ft_hash_dedup.execute_reclamation(
            plan,
            gc_empty,
            apply=False,
            resolve_delete_fids=["f1"],
            trash_fn=lambda ids: calls.append(list(ids)),
        )
        self.assertEqual(res_one["planned_file_deletes"], 1)
        self.assertEqual(res_one["resolved_conflicts"][0]["fileId"], "f1")
        self.assertEqual(res_one["resolved_conflicts"][0]["surviving_formal"], "电影/乙 (2026) {tmdb-2}/乙.2026.mp4")
        self.assertEqual(calls, [])

    def test_execute_reclamation_purge_units_never_touches_active(self):
        plan = {"auto_delete": [], "conflicts": []}
        gc = {
            "auto_delete_units": [
                {"unit_path": "_incoming/auto", "fileId": "d_auto", "remaining_bytes": 10, "reason": "x"}
            ],
            "within_ttl_units": [
                {"unit_path": "_incoming/young", "fileId": "d_young", "remaining_bytes": 20, "reason": "y"}
            ],
            "protected_review_units": [
                {"unit_path": ".受限补源复核/batch", "fileId": "d_rr", "remaining_bytes": 30, "reason": "z"}
            ],
            "skipped_active_units": [
                {"unit_path": "_incoming/active", "fileId": "d_active", "remaining_bytes": 40, "reason": "a"}
            ],
            "empty_staging_subdirs": [],
        }
        trashed = []
        res = ft_hash_dedup.execute_reclamation(
            plan,
            gc,
            apply=True,
            purge_units=["_incoming/young", ".受限补源复核/batch", "_incoming/active"],
            trash_fn=lambda ids: trashed.extend(ids),
        )
        self.assertEqual(trashed, ["d_auto", "d_young", "d_rr"])
        reasons = {r["unit_path"]: r["reason"] for r in res["dir_records"]}
        self.assertEqual(reasons["_incoming/young"], "explicit_operator_purge")
        self.assertEqual(reasons[".受限补源复核/batch"], "explicit_operator_purge")
        self.assertNotIn("_incoming/active", reasons)
        self.assertEqual(res["planned_dir_deletes"], 3)

    def test_cli_lock_contention_returns_75_and_releases_lock(self):
        with tempfile.TemporaryDirectory(prefix="ft-w3-hd-") as td:
            root = pathlib.Path(td)
            scan = write_scan(root / "scan.json", [], [])
            with hash_dedup_env(root) as env:
                fd = os.open(str(env.lock), os.O_CREAT | os.O_RDWR, 0o644)
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    rc, _out, err = run_hd_cli(
                        ["--scan-json", str(scan), "--cloud-root", "/139/家庭影院"]
                    )
                    self.assertEqual(rc, 75)
                    self.assertIn("busy", err)
                    self.assertFalse(env.report.exists())
                finally:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                    os.close(fd)
                rc2, _out2, _err2 = run_hd_cli(
                    ["--scan-json", str(scan), "--cloud-root", "/139/家庭影院"]
                )
                self.assertEqual(rc2, 0)
                self.assertTrue(env.report.is_file())

    def test_cli_policy_disabled_skips_before_scan(self):
        with tempfile.TemporaryDirectory(prefix="ft-w3-hd-") as td:
            root = pathlib.Path(td)
            with hash_dedup_env(root) as env, mock.patch.object(
                ft_hash_dedup, "_load_hash_dedup_policy", return_value={"enabled": False}
            ):
                rc, out, _err = run_hd_cli(["--apply", "--json"])
                self.assertEqual(rc, 0)
                payload = json.loads(out)
                self.assertTrue(payload["skipped"])
                self.assertEqual(payload["reason"], "hash_dedup_disabled_in_policy")
                self.assertFalse(env.lock.exists())
                self.assertFalse(env.report.exists())

    def test_policy_malformed_falls_back_defaults_and_parse_iso_ts_invalid(self):
        with tempfile.TemporaryDirectory(prefix="ft-w3-hd-") as td:
            root = pathlib.Path(td)
            bad = root / "policy.json"
            bad.write_text("{not json", encoding="utf-8")
            pol = ft_hash_dedup._load_hash_dedup_policy(bad)
            self.assertTrue(pol["enabled"])
            self.assertEqual(pol["staging_ttl_days"], 7.0)
            self.assertTrue(pol["protect_restricted_review"])
            self.assertIsNone(hd.parse_iso_ts("not-a-timestamp"))
            self.assertIsNone(hd.parse_iso_ts(""))
            self.assertIsNone(hd.parse_iso_ts(None))
            self.assertIsNone(hd.parse_iso_ts(True))
            self.assertIsNone(hd.parse_iso_ts(-5))
            self.assertEqual(hd.parse_iso_ts("2026-12-19T00:00:00Z"), 1797638400.0)

    def test_staging_intra_duplicate_and_empty_subdir_reclaimed_on_retained_unit(self):
        now_ts = hd.parse_iso_ts("2026-12-19T23:00:00+08:00")
        assert now_ts is not None
        recent = "2026-12-18T10:00:00+08:00"
        files = [
            {"fileId": "q_keep", "path": ".去重隔离_20261214/Show/S01E01.mkv", "size": 100, "contentHash": "qh", "updatedAt": recent},
            {"fileId": "q_dup", "path": ".去重隔离_20261214/Show/old/S01E01.mkv", "size": 100, "contentHash": "qh", "updatedAt": recent},
        ]
        dirs = [
            {"fileId": "d_q", "path": ".去重隔离_20261214", "updatedAt": recent},
            {"fileId": "d_q_sub", "path": ".去重隔离_20261214/Show", "updatedAt": recent},
            {"fileId": "d_q_old", "path": ".去重隔离_20261214/Show/old", "updatedAt": recent},
        ]
        dedup = hd.plan_hash_dedup(files)
        self.assertEqual({x["fileId"] for x in dedup["auto_delete"]}, {"q_dup"})
        gc = hd.plan_cloud_staging_gc(
            files, dirs, now_ts=now_ts, ttl_days=7.0, already_deleted_fids={"q_dup"}
        )
        self.assertEqual([u["unit_path"] for u in gc["within_ttl_units"]], [".去重隔离_20261214"])
        sub_paths = {s["path"] for s in gc["empty_staging_subdirs"]}
        self.assertIn(".去重隔离_20261214/Show/old", sub_paths)
        self.assertNotIn(".去重隔离_20261214/Show", sub_paths)
        trashed = []
        res = ft_hash_dedup.execute_reclamation(
            dedup, gc, apply=True, trash_fn=lambda ids: trashed.extend(ids)
        )
        self.assertIn("q_dup", trashed)
        self.assertIn("d_q_old", trashed)
        self.assertNotIn("d_q", trashed)

    def test_already_deleted_fids_complete_coverage_reclaims_unit(self):
        now_ts = hd.parse_iso_ts("2026-12-19T23:00:00+08:00")
        assert now_ts is not None
        recent = "2026-12-18T10:00:00+08:00"
        files = [
            {"fileId": "formal", "path": "电影/A (2026) {tmdb-1}/A.2026.mp4", "size": 10, "contentHash": "h1", "updatedAt": recent},
            {"fileId": "s1", "path": "_incoming/u/a.mp4", "size": 10, "contentHash": "h1", "updatedAt": recent},
            {"fileId": "s2", "path": "_incoming/u/b.mp4", "size": 20, "contentHash": "h2", "updatedAt": recent},
        ]
        dirs = [{"fileId": "du", "path": "_incoming/u", "updatedAt": recent}]
        gc = hd.plan_cloud_staging_gc(
            files, dirs, now_ts=now_ts, ttl_days=7.0, already_deleted_fids={"s2"}
        )
        self.assertEqual(gc["auto_delete_unit_count"], 1)
        unit = gc["auto_delete_units"][0]
        self.assertEqual(unit["unit_path"], "_incoming/u")
        self.assertEqual(unit["remaining_files"], 1)
        self.assertEqual(unit["uncovered_files"], 0)
        self.assertEqual(unit["reason"], "all_files_covered_by_formal_or_empty")


class TestV130StrmPublishBoundaries(unittest.TestCase):
    def test_scan_raw_blocks_staging_dirs_at_any_depth(self):
        with tempfile.TemporaryDirectory(prefix="ft-w3-strm-") as td:
            root = pathlib.Path(td)
            good = [
                "电影/Good (2026) {tmdb-2}/Good (2026).strm",
                "电视剧/Show (2026) {tmdb-1}/Show (2026) - S01E01.strm",
                "动漫/Anime (2026) {tmdb-3}/Anime - S01E01.strm",
            ]
            for rel in good:
                write_strm(root, rel, strm_url("电影/Good (2026) {tmdb-2}/Good.mkv"))
            write_strm(root, "电影/Good (2026) {tmdb-2}/Good.srt", "1\n")
            staging = [
                "_incoming/job1/x.strm",
                "电影/Some/_incoming/job2/x.strm",
                "电视剧/Show (2026) {tmdb-1}/_quarantine/bad/x.strm",
                "电视剧/Show (2026) {tmdb-1}/.去重隔离_20261214/x.strm",
                "电影/Another/stall-dup-123/x.strm",
                "电影/Another/去重隔离_x/x.strm",
                "动漫/Anime/受限补源暂存/x/x.strm",
                "电视剧/Show (2026) {tmdb-1}/受限补源暂存/sub/x.strm",
                ".hidden/x.strm",
                "电影/Another/.dot.strm",
            ]
            for rel in staging:
                write_strm(root, rel, strm_url("电影/Another/x.mkv"))
            write_strm(root, "电影/Another/stall-dup-123/x.srt", "1\n")
            with mock.patch.object(ft_strm_publish, "LOG_FILE", str(root / "scan.log")), quiet():
                raw_strms, raw_subs, eps = ft_strm_publish._scan_raw(str(root))
            self.assertEqual(sorted(raw_strms), sorted(good))
            self.assertEqual(list(raw_subs), ["电影/Good (2026) {tmdb-2}/Good.srt"])
            self.assertEqual(eps["电视剧/Show (2026) {tmdb-1}"], {1})
            self.assertEqual(eps["动漫/Anime (2026) {tmdb-3}"], {1})
            for rel in raw_strms:
                for bad in ("_incoming", "_quarantine", "去重隔离", "stall-dup-", "受限补源"):
                    self.assertNotIn(bad, rel)

    def test_publish_end_to_end_ignores_staging_and_preserves_chinese_special_title(self):
        with tempfile.TemporaryDirectory(prefix="ft-w3-strm-") as td:
            root = pathlib.Path(td)
            with publish_env(root) as env:
                title = "你好，世界 (2026) {tmdb-1}"
                rel = f"电影/{title}/你好，世界 (2026) [4K] & 特别版.strm"
                url = strm_url(f"电影/{title}/你好，世界 (2026) [4K] & 特别版.mkv")
                write_strm(env.raw, rel, url + "\n")
                write_strm(env.raw, "_incoming/job/evil.strm", strm_url("电影/Evil/evil.mkv"))
                write_strm(env.raw, "电视剧/Show/_quarantine/a.strm", strm_url("电视剧/Show/a.mkv"))
                write_strm(env.raw, "电视剧/Show/_quarantine/b.strm", strm_url("电视剧/Show/b.mkv"))
                with quiet():
                    rc = ft_strm_publish.publish(dry=False, no_hooks=True)
                self.assertEqual(rc, 0)
                published = sorted(
                    str(p.relative_to(env.pub)) for p in env.pub.rglob("*") if p.is_file()
                )
                self.assertEqual(published, [rel])
                body = (env.pub / rel).read_text(encoding="utf-8").strip()
                self.assertEqual(body, ft_strm_publish.normalize_strm_text(url))
                decoded = unquote(body)
                self.assertIn("你好，世界 (2026) [4K] & 特别版.mkv", decoded)
                self.assertNotIn("_incoming", body)
                self.assertNotIn("_quarantine", body)
                state = json.loads((env.fill / "state.json").read_text(encoding="utf-8"))
                self.assertEqual(state["total"], 1)
                self.assertEqual(state["publish_status"], "ok")
                mtime1 = (env.pub / rel).stat().st_mtime_ns
                with quiet():
                    rc2 = ft_strm_publish.publish(dry=False, no_hooks=True)
                self.assertEqual(rc2, 0)
                self.assertEqual((env.pub / rel).stat().st_mtime_ns, mtime1)

    def test_validate_strm_text_accepts_notice_and_rejects_bad_shapes(self):
        good = strm_url("电影/Test (2026)/Test.mkv")
        self.assertEqual(ft_strm_publish.validate_strm_text(good), (True, "ok"))
        encoded_good = ft_strm_publish.normalize_strm_text(good)
        self.assertEqual(
            ft_strm_publish.validate_strm_text(encoded_good + "\r\n", require_encoded=True),
            (True, "ok"),
        )
        self.assertEqual(
            ft_strm_publish.validate_strm_text(
                ft_strm_publish.PREFIX + "/_unaired_notice.mp4"
            ),
            (True, "ok"),
        )
        self.assertEqual(
            ft_strm_publish.validate_strm_text(good, prefix="https://other.example:8443"),
            (False, "bad_prefix"),
        )
        bad_cases = [
            ("", "empty"),
            ("  \n", "empty"),
            (None, "not_str"),
            (123, "not_str"),
            (good + "\x00", "nul_byte"),
            (good + "\nsecond", "multiline_or_tab"),
            (good + "\t", "multiline_or_tab"),
            ("https://evil.example:8443/dl/a/b.mkv", "bad_prefix"),
            (ft_strm_publish.PREFIX + "/dl/../b.mkv", "path_traversal"),
            (ft_strm_publish.PREFIX + "/dl/a/b.txt", "bad_video_ext"),
            (ft_strm_publish.PREFIX + "/dl/", "bad_dl_path"),
            (ft_strm_publish.PREFIX + "/dl/a/b.mkv?x=1", "unexpected_query_or_frag"),
            (ft_strm_publish.PREFIX + "/dl/a/b.mkv#frag", "unexpected_query_or_frag"),
            (ft_strm_publish.PREFIX + "/other/b.mkv", "bad_dl_path"),
        ]
        for text, reason in bad_cases:
            ok, why = ft_strm_publish.validate_strm_text(text)
            self.assertFalse(ok, repr(text))
            self.assertEqual(why, reason, repr(text))
        ok_space, why_space = ft_strm_publish.validate_strm_text(
            ft_strm_publish.PREFIX + "/dl/a/My Movie.mkv", require_encoded=True
        )
        self.assertFalse(ok_space)
        self.assertEqual(why_space, "unencoded_space")

    def test_normalize_strm_text_roundtrip_chinese_special_and_non_prefix(self):
        raw = strm_url("电影/你好，世界 (2026) {tmdb-1}/你好，世界 (2026) [4K] & 特别版 + 花絮.mkv")
        normalized = ft_strm_publish.normalize_strm_text(raw)
        self.assertIn("%E7%94%B5%E5%BD%B1", normalized)
        self.assertIn("%20", normalized)
        self.assertIn("%26", normalized)
        self.assertIn("%2B", normalized)
        self.assertEqual(unquote(normalized), raw)
        self.assertEqual(ft_strm_publish.normalize_strm_text(normalized), normalized)
        ok, why = ft_strm_publish.validate_strm_text(normalized, require_encoded=True)
        self.assertTrue(ok, why)
        unchanged = "https://evil.example/dl/a/b.mkv"
        self.assertEqual(ft_strm_publish.normalize_strm_text(unchanged), unchanged)

    def test_scan_raw_tv_single_untagged_and_s01e2026_guards(self):
        with tempfile.TemporaryDirectory(prefix="ft-w3-strm-") as td:
            root = pathlib.Path(td)
            write_strm(
                root,
                "电视剧/错片 (2026) {tmdb-999999}/聊斋：魅首诡案.2026.2160p.WEB-DL.strm",
                strm_url("x.mkv"),
            )
            write_strm(
                root,
                "电视剧/新聊斋 (2026) {tmdb-284200}/新聊斋 (2026) - S01E2026.2160p.WEB-DL.strm",
                strm_url("x.mkv"),
            )
            write_strm(
                root,
                "动漫/Anime (2026) {tmdb-5}/Anime - S01E2026.strm",
                strm_url("x.mkv"),
            )
            write_strm(
                root,
                "电视剧/单集剧 (2025) {tmdb-111111}/单集剧 (2025) - S01E05.strm",
                strm_url("x.mkv"),
            )
            write_strm(
                root,
                "电视剧/广州风云 (2026) {tmdb-233970}/广州风云 (2026) - S01E01.strm",
                strm_url("x.mkv"),
            )
            write_strm(
                root,
                "电视剧/广州风云 (2026) {tmdb-233970}/广州风云 (2026) - S01E02.strm",
                strm_url("x.mkv"),
            )
            write_strm(
                root,
                "动漫/Anime (2026) {tmdb-5}/Anime - S01E01.strm",
                strm_url("x.mkv"),
            )
            write_strm(
                root,
                "电影/聊斋：魅首诡案 (2026)/聊斋：魅首诡案.2026.2160p.WEB-DL.strm",
                strm_url("x.mkv"),
            )
            with mock.patch.object(ft_strm_publish, "LOG_FILE", str(root / "scan.log")), quiet():
                keys = set(ft_strm_publish._scan_raw(str(root))[0])
            self.assertNotIn(
                "电视剧/错片 (2026) {tmdb-999999}/聊斋：魅首诡案.2026.2160p.WEB-DL.strm",
                keys,
            )
            self.assertNotIn(
                "电视剧/新聊斋 (2026) {tmdb-284200}/新聊斋 (2026) - S01E2026.2160p.WEB-DL.strm",
                keys,
            )
            self.assertNotIn("动漫/Anime (2026) {tmdb-5}/Anime - S01E2026.strm", keys)
            self.assertIn("电视剧/单集剧 (2025) {tmdb-111111}/单集剧 (2025) - S01E05.strm", keys)
            self.assertIn("电视剧/广州风云 (2026) {tmdb-233970}/广州风云 (2026) - S01E01.strm", keys)
            self.assertIn("动漫/Anime (2026) {tmdb-5}/Anime - S01E01.strm", keys)
            self.assertIn(
                "电影/聊斋：魅首诡案 (2026)/聊斋：魅首诡案.2026.2160p.WEB-DL.strm", keys
            )

    def test_publish_preserves_existing_pub_when_placeholder_declaration_invalid(self):
        for variant in ("missing", "bad_item"):
            with tempfile.TemporaryDirectory(prefix="ft-w3-strm-") as td:
                root = pathlib.Path(td)
                with publish_env(root) as env:
                    existing = env.pub / "电影/Old (2020)/Old (2020).strm"
                    existing.parent.mkdir(parents=True)
                    existing.write_text("old-good\n", encoding="utf-8")
                    write_strm(
                        env.raw,
                        "电影/New (2026) {tmdb-1}/New (2026).strm",
                        strm_url("电影/New (2026) {tmdb-1}/New.mkv"),
                    )
                    if variant == "missing":
                        env.plist.unlink()
                    else:
                        env.plist.write_text(
                            json.dumps({"items": [{"dir": "电影/New", "eps": ["bad"]}]}),
                            encoding="utf-8",
                        )
                    with quiet():
                        rc = ft_strm_publish.publish(dry=False, no_hooks=True)
                    self.assertEqual(rc, 1, variant)
                    self.assertEqual(existing.read_text(encoding="utf-8"), "old-good\n")
                    self.assertFalse(
                        (env.pub / "电影/New (2026) {tmdb-1}/New (2026).strm").exists()
                    )

    def test_publish_mass_delete_gate_aborts_and_alerts_once(self):
        with tempfile.TemporaryDirectory(prefix="ft-w3-strm-") as td:
            root = pathlib.Path(td)
            with publish_env(root) as env:
                for i in range(40):
                    fp = env.pub / f"电影/Movie_{i:02d}/Movie_{i:02d}.strm"
                    fp.parent.mkdir(parents=True, exist_ok=True)
                    fp.write_text("old\n", encoding="utf-8")
                write_strm(
                    env.raw,
                    "电视剧/New (2026) {tmdb-1}/New (2026) - S01E01.strm",
                    strm_url("电视剧/New (2026) {tmdb-1}/New - S01E01.mkv"),
                )
                sender = mock.Mock(return_value=True)
                with mock.patch.object(ft_strm_publish, "send_feishu_notify", sender), quiet():
                    rc = ft_strm_publish.publish(dry=False, no_hooks=True)
                    rc2 = ft_strm_publish.publish(dry=False, no_hooks=True)
                self.assertEqual(rc, 2)
                self.assertEqual(rc2, 2)
                self.assertEqual(len(list(env.pub.glob("电影/*/*.strm"))), 40)
                self.assertFalse(
                    (env.pub / "电视剧/New (2026) {tmdb-1}/New (2026) - S01E01.strm").exists()
                )
                self.assertEqual(sender.call_count, 1)
                msg = sender.call_args[0][0]
                self.assertIn("门控拦截", msg)
                self.assertTrue((env.fill / "gate_alert.ts").is_file())

    def test_publish_pause_file_active_vs_expired_vs_malformed(self):
        with tempfile.TemporaryDirectory(prefix="ft-w3-strm-") as td:
            root = pathlib.Path(td)
            with publish_env(root) as env:
                write_strm(
                    env.raw,
                    "电影/Good (2026) {tmdb-2}/Good (2026).strm",
                    strm_url("电影/Good (2026) {tmdb-2}/Good.mkv"),
                )
                pause = env.fill / "paused.json"
                pause.write_text(
                    json.dumps({"ts": time.time(), "ttl": 7200, "reason": "rollback"}),
                    encoding="utf-8",
                )
                with quiet():
                    rc_paused = ft_strm_publish.publish(dry=False, no_hooks=True)
                self.assertEqual(rc_paused, 0)
                self.assertEqual(list(env.pub.rglob("*.strm")), [])
                pause.write_text(
                    json.dumps({"ts": time.time() - 9000, "ttl": 7200, "reason": "old"}),
                    encoding="utf-8",
                )
                with quiet():
                    rc_expired = ft_strm_publish.publish(dry=False, no_hooks=True)
                self.assertEqual(rc_expired, 0)
                self.assertEqual(len(list(env.pub.rglob("*.strm"))), 1)
                pause.write_text("{bad json", encoding="utf-8")
                with quiet():
                    rc_malformed = ft_strm_publish.publish(dry=False, no_hooks=True)
                self.assertEqual(rc_malformed, 0)

    def test_publish_corrupted_pending_arrival_journal_fails_closed(self):
        for content in ("not-json", json.dumps({"raw_arrival_revisions": []})):
            with tempfile.TemporaryDirectory(prefix="ft-w3-strm-") as td:
                root = pathlib.Path(td)
                with publish_env(root) as env:
                    existing = env.pub / "电影/Old (2020)/Old (2020).strm"
                    existing.parent.mkdir(parents=True)
                    existing.write_text("old\n", encoding="utf-8")
                    write_strm(
                        env.raw,
                        "电影/New (2026) {tmdb-1}/New (2026).strm",
                        strm_url("电影/New (2026) {tmdb-1}/New.mkv"),
                    )
                    (env.fill / "strm_publish_arrival_pending.json").write_text(
                        content, encoding="utf-8"
                    )
                    with quiet():
                        rc = ft_strm_publish.publish(dry=False, no_hooks=True)
                    self.assertEqual(rc, 1)
                    self.assertEqual(existing.read_text(encoding="utf-8"), "old\n")
                    self.assertFalse(
                        (env.pub / "电影/New (2026) {tmdb-1}/New (2026).strm").exists()
                    )
                    self.assertFalse((env.fill / "state.json").exists())

    def test_publish_additive_defers_stale_deletes_with_rc75(self):
        with tempfile.TemporaryDirectory(prefix="ft-w3-strm-") as td:
            root = pathlib.Path(td)
            with publish_env(root) as env:
                old = env.pub / "电影/Old (2020)/Old (2020).strm"
                old.parent.mkdir(parents=True)
                old.write_text("old\n", encoding="utf-8")
                new_rel = "电影/New (2026) {tmdb-1}/New (2026).strm"
                write_strm(
                    env.raw, new_rel, strm_url("电影/New (2026) {tmdb-1}/New.mkv")
                )
                with quiet():
                    rc = ft_strm_publish.publish(dry=False, no_hooks=True, additive=True)
                self.assertEqual(rc, 75)
                self.assertTrue(old.exists())
                self.assertFalse((env.pub / new_rel).exists())
                with quiet():
                    rc2 = ft_strm_publish.publish(dry=False, no_hooks=True)
                self.assertEqual(rc2, 0)
                self.assertFalse(old.exists())
                self.assertTrue((env.pub / new_rel).exists())

    def test_publish_empty_raw_with_large_pub_aborts_rc2(self):
        with tempfile.TemporaryDirectory(prefix="ft-w3-strm-") as td:
            root = pathlib.Path(td)
            with publish_env(root) as env:
                for i in range(51):
                    fp = env.pub / f"电影/Movie_{i:02d}/Movie_{i:02d}.strm"
                    fp.parent.mkdir(parents=True, exist_ok=True)
                    fp.write_text("old\n", encoding="utf-8")
                sender = mock.Mock(return_value=True)
                with mock.patch.object(ft_strm_publish, "send_feishu_notify", sender), quiet():
                    rc = ft_strm_publish.publish(dry=False, no_hooks=True)
                self.assertEqual(rc, 2)
                self.assertEqual(len(list(env.pub.rglob("*.strm"))), 51)

    def test_publish_main_lock_contention_returns_75(self):
        with tempfile.TemporaryDirectory(prefix="ft-w3-strm-") as td:
            root = pathlib.Path(td)
            with publish_env(root) as env:
                write_strm(
                    env.raw,
                    "电影/Good (2026) {tmdb-2}/Good (2026).strm",
                    strm_url("电影/Good (2026) {tmdb-2}/Good.mkv"),
                )
                fd = os.open(str(env.lock), os.O_CREAT | os.O_RDWR, 0o644)
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    with mock.patch.object(
                        ft_strm_publish.time, "monotonic", side_effect=[0.0, 31.0]
                    ), mock.patch.object(sys, "argv", ["ft_strm_publish.py"]), quiet():
                        rc = ft_strm_publish.main()
                    self.assertEqual(rc, 75)
                finally:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                    os.close(fd)

    def test_publish_invalid_raw_preserves_published_and_reports_degraded(self):
        with tempfile.TemporaryDirectory(prefix="ft-w3-strm-") as td:
            root = pathlib.Path(td)
            with publish_env(root) as env:
                rel_bad = "电影/Bad (2026) {tmdb-1}/Bad (2026).strm"
                old = env.pub / rel_bad
                old.parent.mkdir(parents=True)
                old.write_text("old-good\n", encoding="utf-8")
                write_strm(env.raw, rel_bad, "http://evil.example/dl/a/b.mkv\n")
                rel_good = "电影/Good (2026) {tmdb-2}/Good (2026).strm"
                write_strm(env.raw, rel_good, strm_url("电影/Good (2026) {tmdb-2}/Good.mkv"))
                with quiet():
                    rc = ft_strm_publish.publish(dry=False, no_hooks=True)
                self.assertEqual(rc, 1)
                self.assertEqual(old.read_text(encoding="utf-8"), "old-good\n")
                self.assertTrue((env.pub / rel_good).is_file())
                state = json.loads((env.fill / "state.json").read_text(encoding="utf-8"))
                self.assertEqual(state["publish_status"], "degraded")
                self.assertEqual(state["invalid_raw_count"], 1)
                self.assertEqual(state["invalid_raw_sample"][0]["rel"], rel_bad)

    def test_publish_subtitle_mirror_and_newer_pub_sub_preserved(self):
        with tempfile.TemporaryDirectory(prefix="ft-w3-strm-") as td:
            root = pathlib.Path(td)
            with publish_env(root) as env:
                rel_dir = "电影/Good (2026) {tmdb-2}"
                write_strm(env.raw, f"{rel_dir}/Good (2026).strm", strm_url(f"{rel_dir}/Good.mkv"))
                raw_srt = env.raw / rel_dir / "Good.chs.srt"
                raw_srt.write_text("raw-sub\n", encoding="utf-8")
                pub_srt = env.pub / rel_dir / "Good.chs.srt"
                pub_srt.parent.mkdir(parents=True)
                pub_srt.write_text("newer-pub-sub\n", encoding="utf-8")
                old_t = time.time() - 3600
                os.utime(raw_srt, (old_t, old_t))
                raw_ass = env.raw / rel_dir / "Good.cht.ass"
                raw_ass.write_text("ass-sub\n", encoding="utf-8")
                hidden = env.raw / rel_dir / ".hidden.srt"
                hidden.write_text("hidden\n", encoding="utf-8")
                with quiet():
                    rc = ft_strm_publish.publish(dry=False, no_hooks=True)
                self.assertEqual(rc, 0)
                self.assertEqual(pub_srt.read_text(encoding="utf-8"), "newer-pub-sub\n")
                self.assertTrue((env.pub / rel_dir / "Good.cht.ass").is_file())
                self.assertFalse((env.pub / rel_dir / ".hidden.srt").exists())

    def test_scan_pub_skips_hidden_dirs_and_files(self):
        with tempfile.TemporaryDirectory(prefix="ft-w3-strm-") as td:
            root = pathlib.Path(td)
            for rel in ("电影/A/x.strm", ".cache/y.strm", "电影/A/.z.strm", "电影/A/x.srt"):
                write_strm(root, rel, "x\n")
            strms, subs = ft_strm_publish._scan_pub(str(root))
            self.assertEqual(list(strms), ["电影/A/x.strm"])
            self.assertEqual(list(subs), ["电影/A/x.srt"])

    def test_publish_placeholder_declared_kept_and_undeclared_stale_deleted(self):
        with tempfile.TemporaryDirectory(prefix="ft-w3-strm-") as td:
            root = pathlib.Path(td)
            items = [
                {
                    "dir": "电影/Show",
                    "template": "Show (2026) - S01E01.strm",
                    "eps": [2],
                }
            ]
            with publish_env(root, plist_items=items) as env:
                placeholder = env.pub / "电影/Show/Show (2026) - S01E02.strm"
                placeholder.parent.mkdir(parents=True)
                placeholder.write_text("placeholder\n", encoding="utf-8")
                stale = env.pub / "电影/Old/Old (2020).strm"
                stale.parent.mkdir(parents=True)
                stale.write_text("stale\n", encoding="utf-8")
                rel_good = "电视剧/Good (2026) {tmdb-1}/Good (2026) - S01E01.strm"
                write_strm(env.raw, rel_good, strm_url("电视剧/Good (2026) {tmdb-1}/Good - S01E01.mkv"))
                with quiet():
                    rc = ft_strm_publish.publish(dry=False, no_hooks=True)
                self.assertEqual(rc, 0)
                self.assertTrue(placeholder.exists())
                self.assertFalse(stale.exists())
                self.assertTrue((env.pub / rel_good).exists())
                state = json.loads((env.fill / "state.json").read_text(encoding="utf-8"))
                self.assertEqual(state["kept_placeholders"], 1)
                self.assertEqual(state["deleted"], 1)

    def test_publish_mount_gate_blocks_default_layout_when_tree_collapsed(self):
        with tempfile.TemporaryDirectory(prefix="ft-w3-strm-") as td:
            root = pathlib.Path(td)
            with publish_env(root, default_layout=True) as env:
                write_strm(
                    env.raw,
                    "电影/Good (2026) {tmdb-2}/Good (2026).strm",
                    strm_url("电影/Good (2026) {tmdb-2}/Good.mkv"),
                )
                with quiet():
                    rc = ft_strm_publish.publish(dry=False, no_hooks=True)
                self.assertEqual(rc, 2)
                self.assertEqual(list(env.pub.rglob("*.strm")), [])

    def test_publish_dry_run_does_not_write_files(self):
        with tempfile.TemporaryDirectory(prefix="ft-w3-strm-") as td:
            root = pathlib.Path(td)
            with publish_env(root) as env:
                write_strm(
                    env.raw,
                    "电影/Good (2026) {tmdb-2}/Good (2026).strm",
                    strm_url("电影/Good (2026) {tmdb-2}/Good.mkv"),
                )
                with quiet():
                    rc = ft_strm_publish.publish(dry=True, no_hooks=True)
                self.assertEqual(rc, 0)
                self.assertEqual(list(env.pub.rglob("*.strm")), [])
                self.assertFalse((env.fill / "state.json").exists())


class TestV130WorkerSchedulerLocks(unittest.TestCase):
    def test_configured_owner_defaults_and_owner_matrix(self):
        cases = [("", "host"), (" Worker ", "worker"), ("disabled", "disabled"), ("invalid", "host"), ("HOST", "host")]
        for raw, expected in cases:
            with mock.patch.dict(os.environ, {"FT_SCHEDULER_OWNER": raw}, clear=False):
                self.assertEqual(ft_scheduler_guard.configured_owner(), expected, raw)

        with mock.patch.dict(os.environ, {"FT_SCHEDULER_OWNER": "host"}, clear=False):
            self.assertEqual(ft_scheduler_guard.is_owner_allowed("host"), (True, "owner_match:host"))
            self.assertEqual(
                ft_scheduler_guard.is_owner_allowed("worker"),
                (False, "scheduler_owned_by_host"),
            )
        with mock.patch.dict(os.environ, {"FT_SCHEDULER_OWNER": "worker"}, clear=False):
            self.assertEqual(ft_scheduler_guard.is_owner_allowed("worker"), (True, "owner_match:worker"))
            self.assertEqual(
                ft_scheduler_guard.is_owner_allowed("host"),
                (False, "scheduler_owned_by_worker"),
            )
        with mock.patch.dict(os.environ, {"FT_SCHEDULER_OWNER": "disabled"}, clear=False):
            self.assertEqual(
                ft_scheduler_guard.is_owner_allowed("host"),
                (False, "scheduler_disabled"),
            )
            self.assertEqual(
                ft_scheduler_guard.is_owner_allowed("worker"),
                (False, "scheduler_disabled"),
            )

    def test_scheduler_guard_main_cli_rc_and_json(self):
        with mock.patch.dict(os.environ, {"FT_SCHEDULER_OWNER": "host"}, clear=False):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = ft_scheduler_guard.main(["--caller", "worker", "--json"])
            self.assertEqual(rc, 78)
            doc = json.loads(out.getvalue())
            self.assertFalse(doc["allowed"])
            self.assertEqual(doc["reason"], "scheduler_owned_by_host")
            with contextlib.redirect_stdout(io.StringIO()):
                rc_host = ft_scheduler_guard.main(["--caller", "host"])
            self.assertEqual(rc_host, 0)
        with mock.patch.dict(os.environ, {"FT_SCHEDULER_OWNER": "worker"}, clear=False):
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(ft_scheduler_guard.main(["--caller", "worker"]), 0)
                self.assertEqual(ft_scheduler_guard.main(["--caller", "host"]), 78)
        with mock.patch.dict(os.environ, {"FT_SCHEDULER_OWNER": "disabled"}, clear=False):
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(ft_scheduler_guard.main(["--caller", "host"]), 78)

    def test_acquire_scheduler_lock_meta_release_and_nested_busy(self):
        with tempfile.TemporaryDirectory(prefix="ft-w3-lock-") as td:
            with mock.patch.dict(os.environ, {"FT_SCHEDULER_OWNER": "worker"}, clear=False):
                with ft_scheduler_guard.acquire_scheduler_lock("worker", state_dir=td) as (ok, reason):
                    self.assertTrue(ok)
                    self.assertEqual(reason, "acquired")
                    meta = json.loads((pathlib.Path(td) / "scheduler_owner.json").read_text(encoding="utf-8"))
                    self.assertEqual(meta["owner"], "worker")
                    self.assertEqual(meta["configured_owner"], "worker")
                    self.assertEqual(meta["pid"], os.getpid())
                    with ft_scheduler_guard.acquire_scheduler_lock("worker", state_dir=td) as (ok2, reason2):
                        self.assertFalse(ok2)
                        self.assertEqual(reason2, "scheduler_lock_busy")
                with ft_scheduler_guard.acquire_scheduler_lock("worker", state_dir=td) as (ok3, reason3):
                    self.assertTrue(ok3)
                    self.assertEqual(reason3, "acquired")
            missing = pathlib.Path(td) / "never_created"
            with mock.patch.dict(os.environ, {"FT_SCHEDULER_OWNER": "host"}, clear=False):
                with ft_scheduler_guard.acquire_scheduler_lock("worker", state_dir=missing) as (ok4, reason4):
                    self.assertFalse(ok4)
                    self.assertEqual(reason4, "scheduler_owned_by_host")
            self.assertFalse(missing.exists())

    def test_worker_run_cycle_owner_mismatch_and_lock_busy_yield(self):
        with tempfile.TemporaryDirectory(prefix="ft-w3-worker-") as td:
            with mock.patch.dict(os.environ, {"FT_SCHEDULER_OWNER": "host"}, clear=False):
                res = ft_worker.run_cycle(["healthcheck"], dry_run=True, state_dir=td)
                self.assertEqual(res["status"], "yielded")
                self.assertEqual(res["reason"], "scheduler_owned_by_host")
                hb = json.loads((pathlib.Path(td) / "worker_heartbeat.json").read_text(encoding="utf-8"))
                self.assertEqual(hb["status"], "yielded")
                self.assertEqual(hb["jobs"], [])
            with mock.patch.dict(os.environ, {"FT_SCHEDULER_OWNER": "worker"}, clear=False):
                with ft_scheduler_guard.acquire_scheduler_lock("worker", state_dir=td) as (ok, _r):
                    self.assertTrue(ok)
                    res_busy = ft_worker.run_cycle(["healthcheck"], dry_run=True, state_dir=td)
                self.assertEqual(res_busy["status"], "yielded")
                self.assertEqual(res_busy["reason"], "scheduler_lock_busy")
                res_ok = ft_worker.run_cycle(["healthcheck"], dry_run=True, state_dir=td)
                self.assertEqual(res_ok["status"], "ok")
                self.assertEqual(res_ok["jobs"][0]["job"], "healthcheck")
                hb2 = json.loads((pathlib.Path(td) / "worker_heartbeat.json").read_text(encoding="utf-8"))
                self.assertEqual(hb2["status"], "ok")

    def test_worker_run_cycle_dry_run_health_and_cli_entry(self):
        with tempfile.TemporaryDirectory(prefix="ft-w3-worker-") as td:
            with mock.patch.dict(
                os.environ,
                {"FT_SCHEDULER_OWNER": "worker", "FT_STATE_DIR": td, "FT_BASE_DIR": td},
                clear=False,
            ):
                res = ft_worker.run_cycle(["healthcheck", "transit_gc"], dry_run=True, state_dir=td)
                self.assertEqual(res["status"], "ok")
                self.assertEqual([j["job"] for j in res["jobs"]], ["healthcheck", "transit_gc"])
                self.assertEqual([j["rc"] for j in res["jobs"]], [0, 0])
                self.assertEqual(res["jobs"][0]["mode"], "dry_run")
                ok, info = ft_worker.check_health(state_dir=td, max_stale_sec=60)
                self.assertTrue(ok, info)
                out = io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                    rc = ft_worker.main(["--once", "--dry-run", "--json"])
                self.assertEqual(rc, 0)
                payload = json.loads(out.getvalue())
                self.assertEqual(payload["status"], "ok")
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                    rc_health = ft_worker.main(["--health", "--json"])
                self.assertEqual(rc_health, 0)
            with mock.patch.dict(
                os.environ,
                {"FT_SCHEDULER_OWNER": "host", "FT_STATE_DIR": td, "FT_BASE_DIR": td},
                clear=False,
            ):
                out2 = io.StringIO()
                with contextlib.redirect_stdout(out2), contextlib.redirect_stderr(io.StringIO()):
                    rc_host = ft_worker.main(["--once", "--dry-run", "--json"])
                self.assertEqual(rc_host, 0)
                self.assertEqual(json.loads(out2.getvalue())["status"], "yielded")

    def test_worker_timeout_and_exception_do_not_pollute_lock(self):
        with tempfile.TemporaryDirectory(prefix="ft-w3-worker-") as td:
            with mock.patch.dict(os.environ, {"FT_SCHEDULER_OWNER": "worker"}, clear=False):
                with mock.patch.object(
                    ft_worker.subprocess,
                    "run",
                    side_effect=subprocess.TimeoutExpired(cmd="x", timeout=1),
                ):
                    res_t = ft_worker.run_cycle(["healthcheck"], dry_run=False, timeout_sec=1, state_dir=td)
                self.assertEqual(res_t["status"], "degraded")
                self.assertEqual(res_t["jobs"][0]["rc"], 124)
                self.assertEqual(res_t["jobs"][0]["error"], "timeout")
                with ft_scheduler_guard.acquire_scheduler_lock("worker", state_dir=td) as (ok, _r):
                    self.assertTrue(ok, "timeout must release scheduler lock")

                with mock.patch.object(
                    ft_worker.subprocess, "run", side_effect=RuntimeError("boom")
                ):
                    res_e = ft_worker.run_cycle(["healthcheck"], dry_run=False, state_dir=td)
                self.assertEqual(res_e["status"], "degraded")
                self.assertEqual(res_e["jobs"][0]["rc"], 1)
                self.assertEqual(res_e["jobs"][0]["error"], "RuntimeError")
                with ft_scheduler_guard.acquire_scheduler_lock("worker", state_dir=td) as (ok2, _r2):
                    self.assertTrue(ok2, "exception must release scheduler lock")

                fake_proc = types.SimpleNamespace(returncode=2, stdout="", stderr="")
                with mock.patch.object(ft_worker.subprocess, "run", return_value=fake_proc):
                    res_rc = ft_worker.run_cycle(["healthcheck"], dry_run=False, state_dir=td)
                self.assertEqual(res_rc["status"], "degraded")
                self.assertEqual(res_rc["jobs"][0]["rc"], 2)
                leftovers = [p.name for p in pathlib.Path(td).glob(".*.tmp")]
                self.assertEqual(leftovers, [])

    def test_worker_parse_jobs_allowlist_and_command_hygiene(self):
        self.assertEqual(ft_worker.parse_jobs(None), list(ft_worker.DEFAULT_JOBS))
        self.assertEqual(ft_worker.parse_jobs(""), list(ft_worker.DEFAULT_JOBS))
        self.assertEqual(
            ft_worker.parse_jobs(" healthcheck , transit_gc,healthcheck "),
            ["healthcheck", "transit_gc"],
        )
        with self.assertRaises(ValueError):
            ft_worker.parse_jobs("healthcheck,rm_rf_evil")
        self.assertEqual(
            set(ft_worker.JOB_ALLOWLIST),
            {"healthcheck", "transit_gc", "hash_dedup", "chart_sync", "strm_publish", "naming_audit"},
        )
        for name, cmd in ft_worker.JOB_ALLOWLIST.items():
            self.assertIsInstance(cmd, list, name)
            self.assertEqual(cmd[0], sys.executable, name)
            self.assertTrue(pathlib.Path(cmd[1]).is_file(), name)
            self.assertTrue(str(pathlib.Path(cmd[1]).resolve()).startswith(str(SCRIPTS_DIR.resolve())), name)
        self.assertIn("--apply", ft_worker.JOB_ALLOWLIST["hash_dedup"])
        self.assertIn("--full", ft_worker.JOB_ALLOWLIST["strm_publish"])
        self.assertNotIn("shell=True", pathlib.Path(ft_worker.__file__).read_text(encoding="utf-8"))

    def test_worker_check_health_missing_invalid_stale_fresh(self):
        with tempfile.TemporaryDirectory(prefix="ft-w3-worker-") as td:
            ok, info = ft_worker.check_health(state_dir=td, max_stale_sec=60)
            self.assertFalse(ok)
            self.assertEqual(info["reason"], "heartbeat_missing")
            hp = ft_worker.heartbeat_path(td)
            hp.write_text("{bad", encoding="utf-8")
            ok2, info2 = ft_worker.check_health(state_dir=td, max_stale_sec=60)
            self.assertFalse(ok2)
            self.assertTrue(str(info2["reason"]).startswith("heartbeat_invalid:"))
            hp.write_text(json.dumps({"ts": time.time() - 9999}), encoding="utf-8")
            ok3, info3 = ft_worker.check_health(state_dir=td, max_stale_sec=60)
            self.assertFalse(ok3)
            self.assertIn("heartbeat_stale", info3["reason"])
            ft_worker.write_heartbeat({"ts": time.time(), "status": "ok"}, state_dir=td)
            ok4, info4 = ft_worker.check_health(state_dir=td, max_stale_sec=60)
            self.assertTrue(ok4, info4)
            self.assertEqual([p.name for p in pathlib.Path(td).glob(".*.tmp")], [])

    def test_worker_main_once_degraded_returns_one(self):
        with tempfile.TemporaryDirectory(prefix="ft-w3-worker-") as td:
            with mock.patch.dict(
                os.environ,
                {"FT_SCHEDULER_OWNER": "worker", "FT_STATE_DIR": td, "FT_BASE_DIR": td},
                clear=False,
            ), mock.patch.object(
                ft_worker.subprocess,
                "run",
                side_effect=subprocess.TimeoutExpired(cmd="x", timeout=1),
            ):
                out = io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                    rc = ft_worker.main(["--once", "--json", "--jobs", "healthcheck", "--timeout", "1"])
                self.assertEqual(rc, 1)
                payload = json.loads(out.getvalue())
                self.assertEqual(payload["status"], "degraded")
                self.assertEqual(payload["jobs"][0]["rc"], 124)


class TestV130WebFailClosedBoundaries(unittest.TestCase):
    def test_unauthenticated_401_on_all_protected_routes_and_forged_cookie(self):
        with web_client(demo=True) as client:
            r_health = client.get("/api/health")
            self.assertEqual(r_health.status_code, 200)
            self.assertEqual(r_health.json()["status"], "ok")
            r_sess = client.get("/api/auth/session")
            self.assertEqual(r_sess.status_code, 200)
            self.assertFalse(r_sess.json()["authenticated"])
            protected = [
                ("get", "/api/overview", None),
                ("get", "/api/media", None),
                ("get", "/api/health-jobs", None),
                ("get", "/api/config", None),
                ("put", "/api/config", {"updates": {"FT_MV_DOMAIN": "mv.example.com"}}),
                ("post", "/api/actions/healthcheck", None),
                ("post", "/api/actions/vod", {"action": "search", "title": "测试片"}),
                ("post", "/api/actions/strm-publish", None),
                ("post", "/api/actions/relay", {"dry_run": True}),
                ("post", "/api/actions/pilot", {"enabled": True}),
                ("post", "/api/actions/render-nginx", None),
                ("post", "/api/demo/circuit-breaker", {"enabled": True}),
            ]
            for method, path, body in protected:
                if body is None:
                    resp = getattr(client, method)(path)
                else:
                    resp = getattr(client, method)(path, json=body)
                self.assertEqual(resp.status_code, 401, f"{method.upper()} {path}: {resp.text}")
            client.cookies.set(auth.COOKIE_NAME, "forged.signature")
            self.assertEqual(client.get("/api/overview").status_code, 401)

    def test_session_token_tamper_expiry_and_mode_mismatch(self):
        with web_client(demo=False) as _client:
            token = auth.create_session_token("admin")
            self.assertIn(".", token)
            session = auth.verify_session_token(token)
            self.assertIsNotNone(session)
            self.assertEqual(session["u"], "admin")
            self.assertEqual(session["m"], "live")
            b64, sig = token.split(".", 1)
            flipped = ("0" if sig[0] != "0" else "1") + sig[1:]
            self.assertIsNone(auth.verify_session_token(f"{b64}.{flipped}"))
            self.assertIsNone(auth.verify_session_token("no-dot"))
            self.assertIsNone(auth.verify_session_token(""))
            self.assertIsNone(auth.verify_session_token(None))
            future = int(time.time()) + auth.SESSION_TTL_SECONDS + 10
            with mock.patch.object(auth.time, "time", return_value=future):
                self.assertIsNone(auth.verify_session_token(token))
            with mock.patch.dict(os.environ, {"FT_WEB_DEMO_MODE": "true"}, clear=False):
                self.assertIsNone(auth.verify_session_token(token))

    def test_concurrent_failed_logins_trigger_lockout_and_time_decay(self):
        auth.reset_login_rate_limiter()
        barrier = threading.Barrier(8)
        results = []
        lock = threading.Lock()

        def worker():
            barrier.wait()
            val = auth.record_login_failure("10.9.9.9", now=1000.0)
            with lock:
                results.append(val)

        threads = [threading.Thread(target=worker) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertTrue(any(v > 0 for v in results), results)
        self.assertGreater(auth.check_login_rate_limit("10.9.9.9", now=1001.0), 0)
        self.assertEqual(auth.check_login_rate_limit("10.9.9.9", now=1061.0), 0)
        auth.clear_login_failures("10.9.9.9")
        self.assertEqual(auth.check_login_rate_limit("10.9.9.9", now=1001.0), 0)

        with mock.patch.dict(
            os.environ,
            {
                "FT_WEB_LOGIN_MAX_ATTEMPTS": "3",
                "FT_WEB_LOGIN_WINDOW_SEC": "60",
                "FT_WEB_LOGIN_LOCKOUT_SEC": "30",
            },
            clear=False,
        ):
            auth.reset_login_rate_limiter()
            self.assertEqual(auth.record_login_failure("k2", now=0.0), 0)
            self.assertEqual(auth.record_login_failure("k2", now=1.0), 0)
            self.assertEqual(auth.record_login_failure("k2", now=2.0), 30)
            self.assertEqual(auth.check_login_rate_limit("k2", now=3.0), 29)
            self.assertEqual(auth.check_login_rate_limit("k2", now=33.0), 0)
            self.assertEqual(auth.record_login_failure("k3", now=0.0), 0)
            self.assertEqual(auth.record_login_failure("k3", now=1.0), 0)
            self.assertEqual(auth.record_login_failure("k3", now=100.0), 0)

    def test_http_burst_wrong_login_returns_429_with_retry_after(self):
        with web_client(demo=False) as client:
            codes = []
            last = None
            for i in range(5):
                last = login(client, "admin", f"wrong-{i}")
                codes.append(last.status_code)
            self.assertEqual(codes[:4], [401, 401, 401, 401])
            self.assertEqual(codes[4], 429)
            assert last is not None
            self.assertIn("retry-after", {k.lower() for k in last.headers})
            self.assertGreater(int(last.headers.get("retry-after", "0")), 0)
            locked_ok = login(client, "admin", "Live$Pass2026")
            self.assertEqual(locked_ok.status_code, 429)
            self.assertIn("retry-after", {k.lower() for k in locked_ok.headers})
            auth.reset_login_rate_limiter()
            ok = login(client, "admin", "Live$Pass2026")
            self.assertEqual(ok.status_code, 200, ok.text)
            cookie = ok.headers.get("set-cookie", "").lower()
            self.assertIn("ft_web_session=", cookie)
            self.assertIn("httponly", cookie)
            self.assertIn("samesite=lax", cookie)

    def test_extract_client_ip_trusted_proxy_boundary(self):
        def make_request(peer, xff=None):
            headers = []
            if xff is not None:
                headers.append((b"x-forwarded-for", xff.encode("utf-8")))
            scope = {
                "type": "http",
                "method": "GET",
                "path": "/",
                "headers": headers,
                "client": (peer, 1234) if peer else None,
                "server": ("testserver", 80),
                "scheme": "http",
                "query_string": b"",
                "http_version": "1.1",
                "root_path": "",
            }
            return StarletteRequest(scope)

        with mock.patch.dict(os.environ, {"FT_TRUSTED_PROXY_IP": "10.0.0.2"}, clear=False):
            # Right-to-left parsing: take the right-most non-trusted hop (never the forged left-most hop).
            self.assertEqual(auth.extract_client_ip(make_request("10.0.0.2", "1.2.3.4, 5.6.7.8")), "5.6.7.8")
            self.assertEqual(auth.extract_client_ip(make_request("10.0.0.2", "1.2.3.4, 10.0.0.2")), "1.2.3.4")
            self.assertEqual(auth.extract_client_ip(make_request("10.0.0.3", "1.2.3.4")), "10.0.0.3")
            self.assertEqual(auth.extract_client_ip(make_request("10.0.0.2", "")), "10.0.0.2")
            self.assertEqual(auth.extract_client_ip(make_request("10.0.0.2", "not-an-ip")), "10.0.0.2")
            self.assertEqual(auth.extract_client_ip(make_request(None)), "unknown")
        with mock.patch.dict(os.environ, {"FT_TRUSTED_PROXY_IP": ""}, clear=False):
            self.assertEqual(auth.extract_client_ip(make_request("10.0.0.2", "1.2.3.4")), "10.0.0.2")

    def test_live_readonly_env_put_config_returns_403(self):
        with tempfile.TemporaryDirectory(prefix="ft-w3-web-") as td:
            root = pathlib.Path(td)
            fill = root / "_fill"
            fill.mkdir()
            envp = root / ".env"
            envp.write_text("FT_MV_DOMAIN=mv.example.com\n", encoding="utf-8")
            extra = {
                "FT_BASE_DIR": str(root),
                "FT_STATE_DIR": str(fill),
                "FT_ENV_FILE": str(envp),
            }
            with web_client(demo=False, extra=extra) as client:
                self.assertEqual(login(client).status_code, 200)
                envp.chmod(0o444)
                root.chmod(0o555)
                try:
                    resp = client.put(
                        "/api/config", json={"updates": {"FT_MV_DOMAIN": "mv-ro.example.com"}}
                    )
                finally:
                    root.chmod(0o755)
                    envp.chmod(0o600)
                self.assertEqual(resp.status_code, 403, resp.text)
                self.assertIn("安全只读模式", resp.json()["detail"])
                self.assertIn("FT_MV_DOMAIN=mv.example.com", envp.read_text(encoding="utf-8"))

    def test_config_service_readonly_file_raises_permission_error(self):
        with tempfile.TemporaryDirectory(prefix="ft-w3-web-") as td:
            root = pathlib.Path(td)
            fill = root / "_fill"
            fill.mkdir()
            envp = root / ".env"
            envp.write_text("FT_MV_DOMAIN=mv.example.com\n", encoding="utf-8")
            envp.chmod(0o444)
            root.chmod(0o555)
            try:
                with mock.patch.dict(
                    os.environ,
                    {
                        "FT_BASE_DIR": str(root),
                        "FT_STATE_DIR": str(fill),
                        "FT_ENV_FILE": str(envp),
                    },
                    clear=False,
                ):
                    with self.assertRaises(PermissionError):
                        config_service.update_config(
                            {"FT_MV_DOMAIN": "mv-ro.example.com"}, demo_mode=False
                        )
            finally:
                root.chmod(0o755)
                envp.chmod(0o600)
            self.assertIn("FT_MV_DOMAIN=mv.example.com", envp.read_text(encoding="utf-8"))

    def test_live_config_update_atomic_0600_dollar_roundtrip_and_masking(self):
        with tempfile.TemporaryDirectory(prefix="ft-w3-web-") as td:
            root = pathlib.Path(td)
            fill = root / "_fill"
            fill.mkdir()
            envp = root / ".env"
            envp.write_text(
                "# comment kept\nFT_MV_DOMAIN=mv.example.com\nFT_WEB_ADMIN_PASSWORD=OldPass2026\n",
                encoding="utf-8",
            )
            extra = {
                "FT_BASE_DIR": str(root),
                "FT_STATE_DIR": str(fill),
                "FT_ENV_FILE": str(envp),
            }
            with web_client(demo=False, extra=extra) as client:
                self.assertEqual(login(client).status_code, 200)
                new_pw = "New$Pass#2026"
                resp = client.put(
                    "/api/config",
                    json={
                        "updates": {
                            "FT_MV_DOMAIN": "mv-new.example.com",
                            "FT_WEB_ADMIN_PASSWORD": new_pw,
                        }
                    },
                )
                self.assertEqual(resp.status_code, 200, resp.text)
                body = resp.json()
                self.assertEqual(set(body["updated"]), {"FT_MV_DOMAIN", "FT_WEB_ADMIN_PASSWORD"})
                self.assertTrue(body["gateway_render_recommended"])
                self.assertEqual(stat.S_IMODE(envp.stat().st_mode), 0o600)
                text = envp.read_text(encoding="utf-8")
                self.assertIn("# comment kept", text)
                self.assertIn("FT_MV_DOMAIN=mv-new.example.com", text)
                self.assertIn('FT_WEB_ADMIN_PASSWORD="New\\$Pass#2026"', text)
                parsed = config_service._read_env_file(envp)
                self.assertEqual(parsed["FT_WEB_ADMIN_PASSWORD"], new_pw)
                cfg = client.get("/api/config")
                self.assertEqual(cfg.status_code, 200)
                self.assertNotIn(new_pw, cfg.text)
                flat = {
                    it["key"]: it for grp in cfg.json()["groups"] for it in grp["items"]
                }
                self.assertEqual(flat["FT_WEB_ADMIN_PASSWORD"]["value"], config_service.MASK_PLACEHOLDER)
                self.assertTrue(flat["FT_WEB_ADMIN_PASSWORD"]["configured"])
                self.assertTrue(flat["FT_WEB_ADMIN_PASSWORD"]["hint"].endswith("2026"))
                keep = client.put(
                    "/api/config",
                    json={"updates": {"FT_WEB_ADMIN_PASSWORD": config_service.MASK_PLACEHOLDER}},
                )
                self.assertEqual(keep.status_code, 200)
                self.assertEqual(keep.json()["updated"], [])
                self.assertEqual(
                    config_service._read_env_file(envp)["FT_WEB_ADMIN_PASSWORD"], new_pw
                )

    def test_config_api_rejects_unknown_injection_and_masks_secret(self):
        with tempfile.TemporaryDirectory(prefix="ft-w3-web-") as td:
            root = pathlib.Path(td)
            fill = root / "_fill"
            fill.mkdir()
            envp = root / ".env"
            envp.write_text(
                "FT_MV_DOMAIN=mv.example.com\nFT_WEB_ADMIN_PASSWORD=Live$Pass2026\n",
                encoding="utf-8",
            )
            extra = {
                "FT_BASE_DIR": str(root),
                "FT_STATE_DIR": str(fill),
                "FT_ENV_FILE": str(envp),
            }
            with web_client(demo=False, extra=extra) as client:
                self.assertEqual(login(client).status_code, 200)
                cfg = client.get("/api/config")
                self.assertEqual(cfg.status_code, 200)
                self.assertNotIn("Live$Pass2026", cfg.text)
                flat = {
                    it["key"]: it for grp in cfg.json()["groups"] for it in grp["items"]
                }
                self.assertEqual(flat["FT_WEB_ADMIN_PASSWORD"]["value"], config_service.MASK_PLACEHOLDER)
                self.assertTrue(flat["FT_WEB_ADMIN_PASSWORD"]["configured"])
                r_unknown = client.put("/api/config", json={"updates": {"FT_NOPE": "x"}})
                self.assertEqual(r_unknown.status_code, 400)
                self.assertIn("不支持的配置项", r_unknown.json()["detail"])
                r_inj = client.put(
                    "/api/config", json={"updates": {"FT_MV_DOMAIN": "bad;domain"}}
                )
                self.assertEqual(r_inj.status_code, 400)
                r_port = client.put("/api/config", json={"updates": {"FT_PUBLIC_PORT": "99999"}})
                self.assertEqual(r_port.status_code, 400)
                self.assertIn("FT_MV_DOMAIN=mv.example.com", envp.read_text(encoding="utf-8"))

    def test_validate_config_value_and_env_assignment_matrix(self):
        config_service.validate_config_value("FT_MV_DOMAIN", "mv.example.com")
        config_service.validate_config_value("FT_PUBLIC_PORT", "443")
        config_service.validate_config_value("FT_PUBLIC_SCHEME", "https")
        config_service.validate_config_value("FT_TRUSTED_PROXY_IP", "192.0.2.0/24")
        config_service.validate_config_value("FT_HOST_LAN_IP", "192.0.2.10")
        config_service.validate_config_value("FT_WEBDAV_READONLY_USER", "media_reader")
        config_service.validate_config_value("FT_WEB_SESSION_SECRET", "0123456789abcdef")
        invalid = [
            ("FT_MV_DOMAIN", "bad;domain"),
            ("FT_MV_DOMAIN", "-bad.example.com"),
            ("FT_MV_DOMAIN", ""),
            ("FT_MV_DOMAIN", "mv.example.com\nX=1"),
            ("FT_PUBLIC_PORT", "0"),
            ("FT_PUBLIC_PORT", "65536"),
            ("FT_PUBLIC_PORT", "abc"),
            ("FT_PUBLIC_SCHEME", "ftp"),
            ("FT_TRUSTED_PROXY_IP", "not-an-ip"),
            ("FT_HOST_LAN_IP", "not-an-ip"),
            ("FT_WEBDAV_READONLY_USER", "bad user"),
            ("FT_WEB_SESSION_SECRET", "too-short"),
            ("FT_WEBDAV_USER_B64_PREFIX", "not base64!"),
            ("FT_CLOUD_ROOT", "/家庭影院$bad"),
            ("FT_MV_DOMAIN", "mv.example.com\x00"),
        ]
        for key, value in invalid:
            with self.assertRaises(ValueError, msg=f"{key}={value!r}"):
                config_service.validate_config_value(key, value)
        self.assertTrue(config_service.is_secret_key("FT_TMDB_API_KEY"))
        self.assertTrue(config_service.is_secret_key("FT_WEB_ADMIN_PASSWORD"))
        self.assertTrue(config_service.is_secret_key("FEISHU_APP_SECRET"))
        self.assertFalse(config_service.is_secret_key("FT_MV_DOMAIN"))
        self.assertEqual(config_service.mask_secret_hint(""), "未设置")
        self.assertEqual(config_service.mask_secret_hint("short"), "已设置")
        self.assertEqual(config_service.mask_secret_hint("longsecretabcd"), "尾号 ...abcd")

        with tempfile.TemporaryDirectory(prefix="ft-w3-web-") as td:
            p = pathlib.Path(td) / ".env"
            lines = []
            samples = {
                "FT_WEB_ADMIN_PASSWORD": 'P$a"ss\\word #1',
                "FT_CLOUD_ROOT": "/家庭影院",
                "FT_MV_DOMAIN": "mv.example.com",
            }
            for k, v in samples.items():
                lines.append(config_service._format_env_assignment(k, v))
            p.write_text("\n".join(lines) + "\n", encoding="utf-8")
            parsed = config_service._read_env_file(p)
            for k, v in samples.items():
                self.assertEqual(parsed[k], v, k)
        demo_cfg = json.dumps(config_service.get_grouped_config(demo_mode=True), ensure_ascii=False)
        self.assertNotIn("demo_configured_tmdb_key_9f8a", demo_cfg)
        self.assertNotIn("demo_configured_admin_pass_77e1", demo_cfg)

    def test_host_only_actions_fail_closed_rc78_via_http(self):
        with tempfile.TemporaryDirectory(prefix="ft-w3-web-") as td:
            root = pathlib.Path(td)
            fill = root / "_fill"
            fill.mkdir()
            extra = {
                "FT_BASE_DIR": str(root),
                "FT_STATE_DIR": str(fill),
                "FT_DATA_DIR": str(root / "data"),
            }
            with web_client(demo=False, extra=extra) as client:
                self.assertEqual(login(client).status_code, 200)
                cases = [
                    ("/api/actions/pilot", {"enabled": True}),
                    ("/api/actions/strm-publish", None),
                    ("/api/actions/relay", {"dry_run": False}),
                    ("/api/actions/vod", {"action": "enqueue", "title": "星海测试"}),
                    ("/api/actions/vod", {"action": "delete", "title": "任意片名", "confirm": True}),
                ]
                for path, body in cases:
                    resp = client.post(path, json=body) if body is not None else client.post(path)
                    self.assertEqual(resp.status_code, 200, (path, resp.text))
                    data = resp.json()
                    self.assertEqual(data["rc"], 78, (path, data))
                    self.assertEqual(data["exit_meta"]["rc"], 78)
                    self.assertIn("宿主机", data.get("stderr", "") or data.get("stdout", ""), path)
                resp_bad = client.post(
                    "/api/actions/vod", json={"action": "search", "title": "bad\nline"}
                )
                self.assertEqual(resp_bad.status_code, 200)
                self.assertEqual(resp_bad.json()["rc"], 78)
                self.assertIn("片名", resp_bad.json()["stderr"])

    def test_action_runner_writer_lock_busy_rc75_and_readonly_rc78(self):
        with tempfile.TemporaryDirectory(prefix="ft-w3-web-") as td:
            root = pathlib.Path(td)
            lock_path = root / "writer.lock"
            with mock.patch.dict(
                os.environ,
                {"FT_STATE_DIR": str(root), "FT_BASE_DIR": str(root), "FT_PROJECT_ROOT": str(root)},
                clear=False,
            ):
                fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o644)
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    busy = action_runner._run_allowlisted(
                        [sys.executable, "-c", "print('ok')"],
                        timeout=10,
                        needs_writer_lock=True,
                    )
                finally:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                    os.close(fd)
                self.assertEqual(busy["rc"], 75, busy)
                self.assertEqual(busy["exit_meta"]["key"], "busy")
                free = action_runner._run_allowlisted(
                    [sys.executable, "-c", "print('ok')"], timeout=10, needs_writer_lock=True
                )
                self.assertEqual(free["rc"], 0, free)
                self.assertIn("ok", free["stdout"])

            ro = root / "ro_fill"
            ro.mkdir()
            ro.chmod(0o555)
            try:
                with mock.patch.dict(
                    os.environ,
                    {"FT_STATE_DIR": str(ro), "FT_BASE_DIR": str(root), "FT_PROJECT_ROOT": str(root)},
                    clear=False,
                ):
                    blocked = action_runner._run_allowlisted(
                        [sys.executable, "-c", "print('ok')"],
                        timeout=10,
                        needs_writer_lock=True,
                    )
            finally:
                ro.chmod(0o755)
            self.assertEqual(blocked["rc"], 78, blocked)
            self.assertEqual(blocked["exit_meta"]["key"], "blocked")

    def test_malformed_json_wrong_types_and_missing_fields_are_4xx_not_500(self):
        with web_client(demo=False) as client:
            self.assertEqual(login(client).status_code, 200)
            bad_json = "{not-json"
            headers = {"Content-Type": "application/json"}
            requests = [
                ("post", "/api/auth/login", bad_json, headers),
                ("post", "/api/auth/login", json.dumps({"username": "admin"}), headers),
                ("post", "/api/auth/login", json.dumps({"username": ["admin"], "password": "x"}), headers),
                ("post", "/api/auth/login", json.dumps({"username": "admin", "password": "x" * 300}), headers),
                ("put", "/api/config", bad_json, headers),
                ("put", "/api/config", json.dumps({"updates": []}), headers),
                ("put", "/api/config", json.dumps({"updates": {"FT_MV_DOMAIN": ["x"]}}), headers),
                ("post", "/api/actions/vod", json.dumps({"action": "search"}), headers),
                ("post", "/api/actions/vod", json.dumps({"action": "search", "title": 123}), headers),
                ("post", "/api/actions/vod", json.dumps({"action": "hack", "title": "x"}), headers),
                ("post", "/api/actions/vod", json.dumps({"action": "search", "title": "x", "media_type": "doc"}), headers),
                ("post", "/api/actions/vod", json.dumps({"action": "search", "title": "x", "priority": "urgent"}), headers),
                ("post", "/api/actions/pilot", json.dumps({"enabled": []}), headers),
                ("post", "/api/actions/relay", json.dumps({"dry_run": []}), headers),
            ]
            for method, path, body, hdrs in requests:
                resp = getattr(client, method)(path, content=body, headers=hdrs)
                self.assertGreaterEqual(resp.status_code, 400, (path, body, resp.status_code))
                self.assertLess(resp.status_code, 500, (path, body, resp.status_code, resp.text))
                self.assertNotIn("Traceback", resp.text)

    def test_malicious_path_params_and_spa_traversal_no_leak(self):
        with web_client(demo=False) as client:
            for path in ("/api/unknown", "/api"):
                resp = client.get(path)
                self.assertEqual(resp.status_code, 404)
                self.assertIn("API endpoint not found", resp.text)
            for path in ("/..%2f..%2fetc/passwd", "/%2e%2e/%2e%2e/etc/passwd"):
                resp = client.get(path)
                self.assertIn(resp.status_code, (200, 503), path)
                self.assertNotIn("root:x:", resp.text)
                self.assertNotIn("README", resp.text[:2000])
            resp_asset = client.get("/assets/..%2f..%2fREADME.md")
            self.assertEqual(resp_asset.status_code, 404)
            resp_q = client.get("/api/health?x=../../etc/passwd")
            self.assertEqual(resp_q.status_code, 200)
            self.assertEqual(resp_q.json()["mode"], "live")
            resp_weird = client.get("/api/overview/../../etc/passwd")
            self.assertNotEqual(resp_weird.status_code, 500)

    def test_demo_circuit_breaker_live_404_and_demo_200(self):
        with web_client(demo=False) as client:
            unauth = client.post("/api/demo/circuit-breaker", json={"enabled": True})
            self.assertEqual(unauth.status_code, 401)
            self.assertEqual(login(client).status_code, 200)
            live = client.post("/api/demo/circuit-breaker", json={"enabled": True})
            self.assertEqual(live.status_code, 404, live.text)
            self.assertIn("演示模式", live.json()["detail"])
        with web_client(demo=True) as client:
            self.assertEqual(client.get("/api/health").json()["mode"], "demo")
            self.assertEqual(login(client, password=auth.DEMO_DEFAULT_PASSWORD).status_code, 200)
            on = client.post("/api/demo/circuit-breaker", json={"enabled": True})
            self.assertEqual(on.status_code, 200)
            self.assertEqual(on.json(), {"strm_publish_paused": True})
            off = client.post("/api/demo/circuit-breaker", json={"enabled": False})
            self.assertEqual(off.status_code, 200)
            self.assertEqual(off.json(), {"strm_publish_paused": False})

    def test_live_writes_fail_closed_without_password_or_short_secret(self):
        with web_client(demo=False, password="") as client:
            sess = client.get("/api/auth/session")
            self.assertEqual(sess.status_code, 200)
            self.assertFalse(sess.json()["writes_enabled"])
            resp = login(client, "admin", "anything")
            self.assertEqual(resp.status_code, 401)
            self.assertIn("FT_WEB_ADMIN_PASSWORD", resp.json()["detail"])
            token = auth.create_session_token("admin")
            client.cookies.set(auth.COOKIE_NAME, token)
            blocked = client.post("/api/actions/strm-publish")
            self.assertEqual(blocked.status_code, 403)
            self.assertIn("FT_WEB_ADMIN_PASSWORD", blocked.json()["detail"])
        with web_client(demo=False, secret="short-secret") as client:
            self.assertTrue(auth.session_secret_error())
            self.assertFalse(auth.writes_enabled())
            resp = login(client, "admin", "Live$Pass2026")
            self.assertEqual(resp.status_code, 401)
            self.assertIn("长度不足", resp.json()["detail"])
            sess = client.get("/api/auth/session")
            self.assertTrue(sess.json()["password_configured"])
            self.assertFalse(sess.json()["writes_enabled"])
            self.assertEqual(client.get("/api/health").status_code, 200)
            with self.assertRaises(ValueError):
                auth.create_session_token("admin")

    def test_session_endpoint_demo_hint_and_secret_masking(self):
        with web_client(demo=True) as client:
            sess = client.get("/api/auth/session")
            self.assertEqual(sess.status_code, 200)
            doc = sess.json()
            self.assertTrue(doc["writes_enabled"])
            self.assertEqual(doc["demo_hint"]["username"], "admin")
            self.assertEqual(doc["demo_hint"]["password"], auth.DEMO_DEFAULT_PASSWORD)
            self.assertEqual(login(client, password=auth.DEMO_DEFAULT_PASSWORD).status_code, 200)
            cfg = client.get("/api/config")
            self.assertEqual(cfg.status_code, 200)
            self.assertNotIn("demo_configured_tmdb_key_9f8a", cfg.text)
            self.assertNotIn("demo_configured_admin_pass_77e1", cfg.text)
            flat = {it["key"]: it for grp in cfg.json()["groups"] for it in grp["items"]}
            self.assertEqual(flat["FT_TMDB_API_KEY"]["value"], config_service.MASK_PLACEHOLDER)
            self.assertTrue(flat["FT_TMDB_API_KEY"]["configured"])
            self.assertTrue(flat["FT_TMDB_API_KEY"]["hint"].startswith("尾号"))

    def test_login_rate_limit_env_knobs_and_retry_after_boundary(self):
        extra = {
            "FT_WEB_LOGIN_MAX_ATTEMPTS": "3",
            "FT_WEB_LOGIN_WINDOW_SEC": "60",
            "FT_WEB_LOGIN_LOCKOUT_SEC": "30",
        }
        with web_client(demo=False, extra=extra) as client:
            codes = []
            last = None
            for i in range(3):
                last = login(client, "admin", f"bad-{i}")
                codes.append(last.status_code)
            self.assertEqual(codes, [401, 401, 429])
            assert last is not None
            self.assertEqual(last.headers.get("retry-after"), "30")
            locked = login(client, "admin", "Live$Pass2026")
            self.assertEqual(locked.status_code, 429)
            self.assertGreater(int(locked.headers.get("retry-after", "0")), 0)
            auth.reset_login_rate_limiter()
            self.assertEqual(login(client, "admin", "Live$Pass2026").status_code, 200)


class TestV130RelayGuardBoundaries(unittest.TestCase):
    def test_sanitize_tv_single_untagged_and_s01e2026_rejected(self):
        with tempfile.TemporaryDirectory(prefix="ft-w3-relay-") as td:
            root = pathlib.Path(td)
            raw = root / "raw"
            clean = root / "clean"
            raw.mkdir()
            (raw / "Show.2026.2160p.WEB-DL.mp4").write_bytes(b"0" * 2048)
            res = ft_relay_pipeline.sanitize_and_normalize_package(
                raw, clean, title="示例剧", year=2026, tmdb_id=1001, media_type="tv",
                min_main_video_bytes=512, min_tv_episode_bytes=1024,
            )
            self.assertFalse(res["ok"])
            self.assertIn("tv_single_file_missing_episode_tag", res["reason"])

        with tempfile.TemporaryDirectory(prefix="ft-w3-relay-") as td:
            root = pathlib.Path(td)
            raw = root / "raw"
            clean = root / "clean"
            raw.mkdir()
            (raw / "Show (2026) - S01E2026.2160p.mp4").write_bytes(b"0" * 2048)
            res = ft_relay_pipeline.sanitize_and_normalize_package(
                raw, clean, title="示例剧", year=2026, tmdb_id=1001, media_type="tv",
                min_main_video_bytes=512, min_tv_episode_bytes=1024,
            )
            self.assertFalse(res["ok"])
            self.assertTrue(
                any(
                    x["reason"] == "tv_single_file_missing_episode_tag"
                    for x in res["filtered_out"]
                )
            )

        with tempfile.TemporaryDirectory(prefix="ft-w3-relay-") as td:
            root = pathlib.Path(td)
            raw = root / "raw"
            clean = root / "clean"
            raw.mkdir()
            (raw / "Show.S01E05.mkv").write_bytes(b"0" * 2048)
            res = ft_relay_pipeline.sanitize_and_normalize_package(
                raw, clean, title="示例剧", year=2026, tmdb_id=1001, media_type="tv",
                min_main_video_bytes=512, min_tv_episode_bytes=1024,
            )
            self.assertTrue(res["ok"], res)
            self.assertEqual(
                [x["target_name"] for x in res["kept_files"]],
                ["示例剧 (2026) - S01E05.mkv"],
            )

        with tempfile.TemporaryDirectory(prefix="ft-w3-relay-") as td:
            root = pathlib.Path(td)
            raw = root / "raw"
            clean = root / "clean"
            raw.mkdir()
            (raw / "Movie.2026.2160p.mp4").write_bytes(b"0" * 2048)
            res = ft_relay_pipeline.sanitize_and_normalize_package(
                raw, clean, title="示例电影", year=2026, tmdb_id=2002, media_type="movie",
                min_movie_feature_bytes=1024,
            )
            self.assertTrue(res["ok"], res)
            self.assertEqual(
                [x["target_name"] for x in res["kept_files"]],
                ["示例电影 (2026).mp4"],
            )

    def test_sanitize_tv_pack_dedup_and_year_filtered(self):
        with tempfile.TemporaryDirectory(prefix="ft-w3-relay-") as td:
            root = pathlib.Path(td)
            raw = root / "raw"
            clean = root / "clean"
            raw.mkdir()
            (raw / "Show.S01E01.mkv").write_bytes(b"0" * 2048)
            (raw / "Show.S01E02.mkv").write_bytes(b"0" * 2048)
            (raw / "Show.S01E02.1080p.mkv").write_bytes(b"0" * 3072)
            (raw / "Show.S01E2026.mkv").write_bytes(b"0" * 2048)
            res = ft_relay_pipeline.sanitize_and_normalize_package(
                raw, clean, title="示例剧", year=2026, tmdb_id=1001, media_type="tv",
                min_main_video_bytes=512, min_tv_episode_bytes=1024,
            )
            self.assertTrue(res["ok"], res)
            self.assertEqual(
                [x["target_name"] for x in res["kept_files"]],
                ["示例剧 (2026) - S01E01.mkv", "示例剧 (2026) - S01E02.mkv"],
            )
            e02 = [x for x in res["kept_files"] if x["target_name"].endswith("S01E02.mkv")][0]
            self.assertEqual(e02["src_name"], "Show.S01E02.1080p.mkv")
            reasons = {x["name"]: x["reason"] for x in res["filtered_out"]}
            self.assertEqual(reasons["Show.S01E2026.mkv"], "invalid_episode_year_tag")
            self.assertIn("dup_episode_lower_bitrate:S01E02", reasons["Show.S01E02.mkv"])

    def test_sanitize_movie_filters_ads_junk_keeps_largest_and_sub_lang(self):
        with tempfile.TemporaryDirectory(prefix="ft-w3-relay-") as td:
            root = pathlib.Path(td)
            raw = root / "raw"
            clean = root / "clean"
            raw.mkdir()
            (raw / "Movie.2026.2160p.mkv").write_bytes(b"1" * 5120)
            (raw / "sample_trailer.mp4").write_bytes(b"0" * 1024)
            (raw / "澳门新葡京广告.mkv").write_bytes(b"0" * 2048)
            (raw / "推广.url").write_text("http://spam", encoding="utf-8")
            (raw / "index.html").write_text("<html>spam</html>", encoding="utf-8")
            (raw / "poster.jpg").write_bytes(b"jpg")
            (raw / "Movie.2026.chs.srt").write_text("1\n", encoding="utf-8")
            (raw / "Movie.2026.cht.ass").write_text("[Script Info]\n", encoding="utf-8")
            (raw / "Movie.2026.eng.srt").write_text("1\n", encoding="utf-8")
            res = ft_relay_pipeline.sanitize_and_normalize_package(
                raw, clean, title="测试：电影 & 特别版", year=2026, tmdb_id=12345,
                media_type="movie", min_main_video_bytes=512, min_movie_feature_bytes=1024,
            )
            self.assertTrue(res["ok"], res)
            self.assertEqual(
                res["norm_folder_name"], "测试：电影 & 特别版 (2026) {tmdb-12345}"
            )
            kept = sorted(x["target_name"] for x in res["kept_files"])
            self.assertEqual(
                kept,
                sorted(
                    [
                        "测试：电影 & 特别版 (2026).mkv",
                        "测试：电影 & 特别版 (2026).zh-CN.srt",
                        "测试：电影 & 特别版 (2026).zh-TW.ass",
                        "测试：电影 & 特别版 (2026).en.srt",
                    ]
                ),
            )
            reasons = {x["name"]: x["reason"] for x in res["filtered_out"]}
            self.assertEqual(reasons["sample_trailer.mp4"], "ad_or_sample_video")
            self.assertEqual(reasons["澳门新葡京广告.mkv"], "ad_or_sample_video")
            self.assertEqual(reasons["推广.url"], "junk_ext")
            self.assertEqual(reasons["poster.jpg"], "junk_ext")

        with tempfile.TemporaryDirectory(prefix="ft-w3-relay-") as td:
            root = pathlib.Path(td)
            raw = root / "raw"
            clean = root / "clean"
            raw.mkdir()
            (raw / "Movie.2026.mkv").write_bytes(b"0" * 2048)
            res = ft_relay_pipeline.sanitize_and_normalize_package(
                raw, clean, title="小电影", year=2026, tmdb_id=1, media_type="movie",
                min_movie_feature_bytes=10 * 1024 * 1024,
            )
            self.assertFalse(res["ok"])
            self.assertIn("movie_too_small", res["reason"])

    def test_sanitize_requested_episodes_anime_floor_and_no_video(self):
        with tempfile.TemporaryDirectory(prefix="ft-w3-relay-") as td:
            root = pathlib.Path(td)
            raw = root / "raw"
            clean = root / "clean"
            raw.mkdir()
            for ep in (1, 2, 3):
                (raw / f"Show.S01E{ep:02d}.mkv").write_bytes(b"0" * 2048)
            res = ft_relay_pipeline.sanitize_and_normalize_package(
                raw, clean, title="示例剧", year=2026, tmdb_id=1001, media_type="tv",
                min_main_video_bytes=512, min_tv_episode_bytes=1024, episodes=[2],
            )
            self.assertTrue(res["ok"], res)
            self.assertEqual(
                [x["target_name"] for x in res["kept_files"]],
                ["示例剧 (2026) - S01E02.mkv"],
            )
            outside = {x["name"] for x in res["filtered_out"] if x["reason"] == "outside_requested_episodes"}
            self.assertEqual(outside, {"Show.S01E01.mkv", "Show.S01E03.mkv"})

        with tempfile.TemporaryDirectory(prefix="ft-w3-relay-") as td:
            root = pathlib.Path(td)
            raw = root / "raw"
            clean = root / "clean"
            raw.mkdir()
            (raw / "Anime.S01E01.mkv").write_bytes(b"0" * 600)
            res = ft_relay_pipeline.sanitize_and_normalize_package(
                raw, clean, title="示例番", year=2026, tmdb_id=3003, media_type="anime",
                min_main_video_bytes=512, min_anime_episode_bytes=1024,
                min_tv_episode_bytes=100,
            )
            self.assertFalse(res["ok"])
            self.assertIn("tv_episode_too_small", res["reason"])
            self.assertTrue(res.get("anime_mode"))

        with tempfile.TemporaryDirectory(prefix="ft-w3-relay-") as td:
            root = pathlib.Path(td)
            raw = root / "raw"
            clean = root / "clean"
            raw.mkdir()
            (raw / "only.url").write_text("x", encoding="utf-8")
            (raw / "poster.jpg").write_bytes(b"jpg")
            res = ft_relay_pipeline.sanitize_and_normalize_package(
                raw, clean, title="无视频", year=2026, tmdb_id=1, media_type="movie",
                min_movie_feature_bytes=1024,
            )
            self.assertFalse(res["ok"])
            self.assertEqual(res["reason"], "no_valid_video_after_sanitize")

    def test_disk_and_write_gates_hysteresis_daily_cap_and_statvfs_error(self):
        class FakeVFS:
            def __init__(self, gib):
                self.f_frsize = 4096
                self.f_bavail = (gib * (1024 ** 3)) // 4096

        policy = {
            "pause_below_gib": 100,
            "resume_at_gib": 150,
            "daily_write_limit_gib": 100,
        }
        base_ledger = {"paused_low_disk": False, "daily_written_bytes": {}}
        day = "2026-12-24"
        ok = ft_relay_pipeline.check_disk_and_write_gates(
            20 * 1024 ** 3, base_ledger, policy, statvfs_fn=lambda _: FakeVFS(300), today_str=day
        )
        self.assertTrue(ok["admitted"])
        self.assertEqual(ok["reason"], "ok")
        self.assertEqual(ok["daily_remaining_gib"], 100.0)

        low = ft_relay_pipeline.check_disk_and_write_gates(
            0, base_ledger, policy, statvfs_fn=lambda _: FakeVFS(90), today_str=day
        )
        self.assertFalse(low["admitted"])
        self.assertTrue(low["paused_low_disk"])
        self.assertIn("low_disk_pause", low["reason"])

        projected = ft_relay_pipeline.check_disk_and_write_gates(
            30 * 1024 ** 3, base_ledger, policy, statvfs_fn=lambda _: FakeVFS(120), today_str=day
        )
        self.assertFalse(projected["admitted"])
        self.assertTrue(projected["paused_low_disk"])

        paused_ledger = {"paused_low_disk": True, "daily_written_bytes": {}}
        hyst = ft_relay_pipeline.check_disk_and_write_gates(
            0, paused_ledger, policy, statvfs_fn=lambda _: FakeVFS(130), today_str=day
        )
        self.assertFalse(hyst["admitted"])
        self.assertIn("hysteresis_wait_resume", hyst["reason"])
        resumed = ft_relay_pipeline.check_disk_and_write_gates(
            10 * 1024 ** 3, paused_ledger, policy, statvfs_fn=lambda _: FakeVFS(180), today_str=day
        )
        self.assertTrue(resumed["admitted"])
        self.assertFalse(resumed["paused_low_disk"])

        cap_policy = {"pause_below_gib": 100, "resume_at_gib": 150, "daily_write_limit_gib": 10}
        cap_ledger = {"paused_low_disk": False, "daily_written_bytes": {day: 9 * 1024 ** 3}}
        capped = ft_relay_pipeline.check_disk_and_write_gates(
            2 * 1024 ** 3, cap_ledger, cap_policy, statvfs_fn=lambda _: FakeVFS(300), today_str=day
        )
        self.assertFalse(capped["admitted"])
        self.assertFalse(capped["paused_low_disk"])
        self.assertIn("daily_write_cap_exceeded", capped["reason"])

        unlim_policy = {"pause_below_gib": 100, "resume_at_gib": 150, "daily_write_limit_gib": 0}
        unlim_ledger = {"paused_low_disk": False, "daily_written_bytes": {day: 300 * 1024 ** 3}}
        unlim = ft_relay_pipeline.check_disk_and_write_gates(
            20 * 1024 ** 3, unlim_ledger, unlim_policy, statvfs_fn=lambda _: FakeVFS(400), today_str=day
        )
        self.assertTrue(unlim["admitted"])
        self.assertIsNone(unlim["daily_remaining_gib"])

        def boom(_path):
            raise OSError("statvfs failed")

        err = ft_relay_pipeline.check_disk_and_write_gates(
            0, base_ledger, policy, statvfs_fn=boom, today_str=day
        )
        self.assertFalse(err["admitted"])
        self.assertTrue(err["paused_low_disk"])
        self.assertIn("statvfs_error", err["reason"])

    def test_check_115_quota_cooldown_quota_and_rollover(self):
        policy = {"p115_daily_quota": 2}
        ledger = {"daily_115_count": {"2026-12-24": 2}, "p115_cooldown_until": 0.0}
        ok, msg = ft_relay_pipeline.check_115_quota(
            ledger, policy, today_str="2026-12-24", now_ts=1000.0
        )
        self.assertFalse(ok)
        self.assertIn("115_daily_quota_reached:2/2", msg)
        ok_next, msg_next = ft_relay_pipeline.check_115_quota(
            ledger, policy, today_str="2026-12-25", now_ts=1000.0
        )
        self.assertTrue(ok_next)
        self.assertIn("ok:0/2", msg_next)
        ledger["p115_cooldown_until"] = 2000.0
        ok_cd, msg_cd = ft_relay_pipeline.check_115_quota(
            ledger, policy, today_str="2026-12-25", now_ts=1500.0
        )
        self.assertFalse(ok_cd)
        self.assertIn("115_cooldown_active:500s_left", msg_cd)
        ok_after, _msg_after = ft_relay_pipeline.check_115_quota(
            ledger, policy, today_str="2026-12-25", now_ts=2000.0
        )
        self.assertTrue(ok_after)

    def test_night_window_boundaries_and_admit_cutoff(self):
        cst = datetime.timezone(datetime.timedelta(hours=8))

        def dt(h, m):
            return datetime.datetime(2026, 12, 24, h, m, tzinfo=cst)

        policy = {
            "auto_approve": {
                "night_window_cst": ["00:15", "06:30"],
                "night_admit_cutoff_cst": "06:15",
            }
        }
        self.assertTrue(ft_relay_pipeline.in_night_window_cst(dt(0, 15), policy, for_admit=True)[0])
        self.assertTrue(ft_relay_pipeline.in_night_window_cst(dt(6, 15), policy, for_admit=True)[0])
        self.assertFalse(ft_relay_pipeline.in_night_window_cst(dt(6, 16), policy, for_admit=True)[0])
        self.assertTrue(ft_relay_pipeline.in_night_window_cst(dt(6, 16), policy, for_admit=False)[0])
        self.assertTrue(ft_relay_pipeline.in_night_window_cst(dt(6, 30), policy, for_admit=False)[0])
        self.assertFalse(ft_relay_pipeline.in_night_window_cst(dt(6, 31), policy, for_admit=False)[0])
        self.assertFalse(ft_relay_pipeline.in_night_window_cst(dt(23, 59), policy, for_admit=False)[0])
        wrap_policy = {
            "auto_approve": {
                "night_window_cst": ["23:00", "02:00"],
                "night_admit_cutoff_cst": "02:00",
            }
        }
        self.assertTrue(ft_relay_pipeline.in_night_window_cst(dt(23, 30), wrap_policy)[0])
        self.assertTrue(ft_relay_pipeline.in_night_window_cst(dt(1, 0), wrap_policy)[0])
        self.assertFalse(ft_relay_pipeline.in_night_window_cst(dt(3, 0), wrap_policy)[0])

    def test_relay_pipeline_run_once_lock_busy_rc3_and_no_job_rc0(self):
        with tempfile.TemporaryDirectory(prefix="ft-w3-relay-") as td:
            lock_path = pathlib.Path(td) / "relay.lock"
            with mock.patch.object(ft_relay_pipeline, "LOCK_PATH", lock_path):
                fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o644)
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    out = io.StringIO()
                    with contextlib.redirect_stdout(out), warnings.catch_warnings():
                        warnings.simplefilter("ignore", ResourceWarning)
                        rc = ft_relay_pipeline.main(["run-once", "--dry-run"])
                    self.assertEqual(rc, 3)
                    self.assertEqual(
                        json.loads(out.getvalue())["error"],
                        "pipeline_lock_busy_concurrency_1",
                    )
                finally:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                    os.close(fd)
                out2 = io.StringIO()
                with contextlib.redirect_stdout(out2), warnings.catch_warnings():
                    warnings.simplefilter("ignore", ResourceWarning)
                    rc2 = ft_relay_pipeline.main(["run-once", "--dry-run"])
                self.assertEqual(rc2, 0)
                self.assertEqual(json.loads(out2.getvalue())["status"], "NO_APPROVED_JOB")


if __name__ == "__main__":
    unittest.main()
