#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""P2-5 regressions: host scheduler guard, shared _fill/locks, writer.lock."""
from __future__ import annotations

import contextlib
import fcntl
import io
import json
import os
import pathlib
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"
for _p in (str(REPO_ROOT), str(SCRIPTS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from lib import ft_safety  # noqa: E402
import ft_hash_dedup  # noqa: E402
import ft_job  # noqa: E402
import ft_relay_pipeline  # noqa: E402
import ft_strm_publish  # noqa: E402


@contextlib.contextmanager
def isolated_fill(root: pathlib.Path):
    fill = root / "_fill"
    fill.mkdir(parents=True, exist_ok=True)
    env = {
        "FT_FILL_DIR": str(fill),
        "FT_STATE_DIR": str(fill),
        "FT_PROJECT_ROOT": str(root),
        "FT_BASE_DIR": str(root),
    }
    with mock.patch.dict(os.environ, env, clear=False):
        yield fill


class TestSchedulerGuardInFtJob(unittest.TestCase):
    def _run_job(self, owner, marker: pathlib.Path, db_path: pathlib.Path):
        argv = [
            "--name", "p2_test",
            "--every", "5",
            "--",
            sys.executable, "-c",
            "import pathlib,sys; pathlib.Path(sys.argv[1]).write_text('ran', encoding='utf-8')",
            str(marker),
        ]
        out, err = io.StringIO(), io.StringIO()
        env_patch = {"FT_JOBS_DB": str(db_path)}
        if owner is None:
            saved = os.environ.pop("FT_SCHEDULER_OWNER", None)
        else:
            saved = None
            env_patch["FT_SCHEDULER_OWNER"] = owner
        try:
            with mock.patch.dict(os.environ, env_patch, clear=False), \
                 mock.patch.object(ft_job, "DB", str(db_path)), \
                 contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                if owner is None:
                    os.environ.pop("FT_SCHEDULER_OWNER", None)
                rc = ft_job.main(argv)
        finally:
            if owner is None and saved is not None:
                os.environ["FT_SCHEDULER_OWNER"] = saved
        return rc, out.getvalue(), err.getvalue()

    def test_worker_and_disabled_yield_with_rc0_and_never_run_target(self):
        for owner in ("worker", "disabled"):
            with tempfile.TemporaryDirectory(prefix="ft-p2-job-") as td:
                root = pathlib.Path(td)
                marker = root / "ran.txt"
                db = root / "jobs.db"
                rc, out, _err = self._run_job(owner, marker, db)
                self.assertEqual(rc, 0, owner)
                self.assertFalse(marker.exists(), f"target ran under owner={owner}")
                doc = json.loads(out.strip().splitlines()[-1])
                self.assertEqual(doc["event"], "scheduler_yielded")
                self.assertEqual(doc["configured_owner"], owner)
                self.assertEqual(doc["caller"], "host")
                import sqlite3
                with sqlite3.connect(str(db)) as con:
                    row = con.execute("SELECT status, rc FROM runs ORDER BY id DESC LIMIT 1").fetchone()
                self.assertEqual(row, ("scheduler_yielded", 0))

    def test_host_and_unset_run_target(self):
        for owner in ("host", None):
            with tempfile.TemporaryDirectory(prefix="ft-p2-job-") as td:
                root = pathlib.Path(td)
                marker = root / "ran.txt"
                db = root / "jobs.db"
                rc, out, err = self._run_job(owner, marker, db)
                self.assertEqual(rc, 0, f"{owner}: {out} {err}")
                self.assertEqual(marker.read_text(encoding="utf-8"), "ran")
                self.assertNotIn("scheduler_yielded", out)


class TestSharedLocks(unittest.TestCase):
    def test_shared_lock_path_under_fill_locks_with_0700_dir_and_0600_file(self):
        with tempfile.TemporaryDirectory(prefix="ft-p2-lock-") as td:
            root = pathlib.Path(td)
            with isolated_fill(root) as fill:
                path = ft_safety.shared_lock_path("demo.lock")
                lock_p = pathlib.Path(path)
                self.assertEqual(lock_p.parent, fill / "locks")
                self.assertEqual(lock_p.name, "demo.lock")
                self.assertNotEqual(lock_p.parent.resolve(), pathlib.Path("/tmp").resolve())
                self.assertNotEqual(lock_p.resolve(), (pathlib.Path("/tmp") / "demo.lock").resolve())
                self.assertEqual(stat.S_IMODE((fill / "locks").stat().st_mode), 0o700)
                with ft_safety.acquire_shared_lock("demo.lock", timeout=0):
                    self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)

    def test_symlink_lock_is_rejected_without_touching_target(self):
        with tempfile.TemporaryDirectory(prefix="ft-p2-symlink-") as td:
            root = pathlib.Path(td)
            with isolated_fill(root) as fill:
                locks = fill / "locks"
                locks.mkdir(mode=0o700, exist_ok=True)
                target = root / "victim.txt"
                target.write_text("sentinel", encoding="utf-8")
                lock_link = locks / "evil.lock"
                os.symlink(target, lock_link)
                with self.assertRaises((PermissionError, OSError)):
                    with ft_safety.acquire_shared_lock("evil.lock", timeout=0):
                        pass
                self.assertEqual(target.read_text(encoding="utf-8"), "sentinel")

    def test_transit_gc_and_hash_dedup_see_relay_shared_lock_cross_process(self):
        with tempfile.TemporaryDirectory(prefix="ft-p2-cross-") as td:
            root = pathlib.Path(td)
            with isolated_fill(root) as fill:
                with ft_safety.acquire_shared_lock("ft_relay_pipeline.lock", timeout=0):
                    lock_path = fill / "locks" / "ft_relay_pipeline.lock"
                    self.assertTrue(lock_path.is_file())
                    child = (
                        "import sys\n"
                        f"sys.path.insert(0, {str(SCRIPTS_DIR)!r})\n"
                        "import ft_transit_gc, ft_hash_dedup\n"
                        "print(int(bool(ft_transit_gc._pipeline_lock_busy())), int(bool(ft_hash_dedup._pipeline_lock_busy())))\n"
                    )
                    env = dict(os.environ, FT_FILL_DIR=str(fill), FT_STATE_DIR=str(fill),
                               FT_PROJECT_ROOT=str(root), FT_BASE_DIR=str(root))
                    p = subprocess.run([sys.executable, "-c", child], env=env,
                                       capture_output=True, text=True, timeout=30)
                    self.assertEqual(p.returncode, 0, p.stderr)
                    self.assertEqual(p.stdout.strip().splitlines()[-1], "1 1")


class TestGlobalWriterLock(unittest.TestCase):
    @contextlib.contextmanager
    def _hold_writer_lock(self, root: pathlib.Path):
        fill = root / "_fill"
        fill.mkdir(parents=True, exist_ok=True)
        lock_path = fill / "writer.lock"
        fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            with isolated_fill(root):
                yield lock_path
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    def test_strm_publish_hash_dedup_relay_refuse_when_writer_lock_held(self):
        with tempfile.TemporaryDirectory(prefix="ft-p2-writer-") as td:
            root = pathlib.Path(td)
            with self._hold_writer_lock(root):
                log_file = root / "pub.log"
                with mock.patch.multiple(ft_strm_publish, LOG_FILE=str(log_file)), \
                     contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                    rc = ft_strm_publish.publish(dry=False, no_hooks=True)
                self.assertEqual(rc, 75)

                plan = {"auto_delete": [{"fileId": "f1", "path": "/a", "size": 1}]}
                with self.assertRaises(ft_safety.WriterLockBusy):
                    ft_hash_dedup.execute_reclamation(
                        plan, {}, apply=True, trash_fn=lambda ids: None
                    )

                res = ft_relay_pipeline.execute_relay_job(
                    {"job_id": "p2-busy", "title": "x", "media_type": "movie"},
                    {"jobs": {}}, {}, execute=True,
                )
                self.assertTrue(res.get("writer_lock_busy"))
                self.assertEqual(res.get("error"), "writer_lock_busy")

    def test_parent_writer_lock_is_reentrant_in_child_process(self):
        with tempfile.TemporaryDirectory(prefix="ft-p2-inherit-") as td:
            root = pathlib.Path(td)
            with isolated_fill(root):
                child = (
                    "import sys\n"
                    f"sys.path.insert(0, {str(SCRIPTS_DIR)!r})\n"
                    "import ft_hash_dedup\n"
                    "res = ft_hash_dedup.execute_reclamation("
                    "{'auto_delete': [{'fileId': 'f1', 'path': '/a', 'size': 1}]}, {}, "
                    "apply=True, trash_fn=lambda ids: print('TRASHED', len(ids)))\n"
                    "print('INHERITED_OK', res['trashed_files'])\n"
                )
                env = dict(os.environ)
                with ft_safety.mutation_lock(timeout=2):
                    self.assertTrue(env.get("FT_WRITER_OWNER") or os.environ.get("FT_WRITER_OWNER"))
                    p = subprocess.run([sys.executable, "-c", child], env=dict(os.environ),
                                       capture_output=True, text=True, timeout=30)
                self.assertEqual(p.returncode, 0, p.stderr)
                self.assertIn("INHERITED_OK 1", p.stdout)


if __name__ == "__main__":
    unittest.main()
