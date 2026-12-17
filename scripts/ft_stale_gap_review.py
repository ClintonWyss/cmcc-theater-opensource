#!/usr/bin/env python3
"""Recheck one existing stale gap; no task dispatch, media writes or messages.

Default is validation only. --apply preserves the original whole-audit ts and
all unrelated entries, saving the before-state and per-item proof first.
Only flat, single explicit-season sources are supported by this narrow tool.
"""
import argparse
import contextlib
import copy
import datetime
import hashlib
import json
from pathlib import Path
import sqlite3
import sys
import time
import uuid
from urllib.parse import unquote, urlsplit
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ft_watchdog_collect_native as collector
import ft_watchdog_native_preview as native
from lib.ft_common import PROJ, atomic_write_json
from lib.ft_naming import ep_of, season_of
from lib.ft_safety import mutation_lock
from lib.ft_restore import _stale_gap_review_assets


def require(value, message):
    if not value:
        raise ValueError(message)


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def read_regular(path):
    path = Path(path)
    require(not any(p.is_symlink() for p in (path, *path.parents)), "symlink not allowed")
    return path.read_bytes()


def epoch(value):
    stamp = datetime.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=ZoneInfo("Asia/Shanghai"))
    return stamp.timestamp()


def task_snapshot(root, task_id):
    uri = (root / "data/app.db").absolute().as_uri() + "?mode=ro"
    with contextlib.closing(sqlite3.connect(uri, uri=True, timeout=10)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        row = db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        require(row is not None, "task missing")
        task = dict(row)
        require(task.get("enabled") == 1, "task disabled")
        require(not db.execute("SELECT 1 FROM task_executions WHERE task_id=? "
                               "AND (status IS NULL OR status NOT IN ('success','failed','cancelled','canceled')) LIMIT 1",
                               (task_id,)).fetchone(), "task execution in flight or unknown")
        records = [dict(x) for x in db.execute(
            "SELECT f.id,f.origin_name,f.target_name,f.relative_dir,f.size,f.saved_fid,f.status,f.created_at "
            "FROM task_execution_files f JOIN task_executions e ON e.id=f.task_execution_id "
            "WHERE e.task_id=? AND e.status='success' AND f.status IN ('success','transferred') ORDER BY f.id",
            (task_id,))]
        cache = [dict(x) for x in db.execute(
            "SELECT full_path,name,size,fid FROM drive_account_lsdir_cache WHERE is_dir=0 AND full_path LIKE ?",
            (task["savepath"].rstrip("/") + "/%",))]
    return task, records, cache


def strm_cloud_path(raw):
    path = unquote(urlsplit(raw.decode("utf-8").strip()).path)
    require("/dl/auto/" in path, "unsupported STRM route")
    path = "/" + path.split("/dl/auto/", 1)[1].lstrip("/")
    return path if path.startswith("/家庭影院/") else "/家庭影院" + path


def validate_gap(root, report, task, records, cache, source, destination):
    rows = [x for x in report.get("enabled_gap", []) if x.get("id") == task["id"]]
    require(len(rows) == 1, "one existing gap required")
    old = rows[0]
    require(old.get("sp") == task.get("savepath"), "task directory changed")
    require(source and all(not x["relative_dir"] for x in source), "flat complete source required")
    seasons = {x.get("season") for x in source}
    require(len(seasons) == 1 and None not in seasons, "one explicit source season required")
    season = seasons.pop()
    old_max = int(old["cloud_max"])
    current_max = max(x.get("episode") or 0 for x in source)
    require(current_max >= int(old["src_max"]) > old_max, "source regressed or gap invalid")
    needed = [x for x in source if (x.get("episode") or 0) > old_max]
    require(needed and all(x.get("applicable") for x in needed), "gap episodes excluded by current policy")
    require(len({x["episode"] for x in needed}) == len(needed), "ambiguous source episode versions")
    require({x["episode"] for x in needed} == set(range(old_max + 1, current_max + 1)),
            "source gap does not cover every intermediate episode")
    baseline = epoch(report["ts"])
    proven = []
    for item in needed:
        name, size, ep = item["target_name"], item["size"], item["episode"]
        require(season_of(name, task["savepath"]) == season and ep_of(name) == ep,
                "target season or episode ambiguous")
        hits = [x for x in destination if not x["relative_dir"] and x["name"] == name
                and x["size"] == size and x["season"] == season and x["episode"] == ep]
        require(len(hits) == 1, "exact cloud destination missing")
        successes = [x for x in records if x["origin_name"] == item["origin_name"]
                     and x["target_name"] == name and not x["relative_dir"] and x["size"] == size
                     and x["saved_fid"] and x["status"] in ("success", "transferred")
                     and epoch(x["created_at"]) > baseline]
        require(successes, "no later real transfer record")
        path = task["savepath"].rstrip("/") + "/" + name
        cached = [x for x in cache if x["full_path"] == path and x["name"] == name
                  and x["size"] in (None, 0, size) and any(x["fid"] == h["saved_fid"] for h in successes)]
        require(len(cached) == 1, "cache identity not bound to successful saved object")
        relative = path.removeprefix("/家庭影院/")
        strms = {}
        for tree in ("strm_raw", "strm"):
            local = (root / tree / relative).with_suffix(".strm")
            raw = read_regular(local)
            require(strm_cloud_path(raw) == path, "STRM target mismatch")
            strms[tree] = {"path": str(local.relative_to(root)), "sha256": digest(raw)}
        proven.append({"episode": ep, "season": season, "name": name, "size": size,
                       "transfer_record_ids": [x["id"] for x in successes], "strms": strms,
                       "transfer_evidence": [{**{k:x[k] for k in ("id", "origin_name", "target_name", "size", "status", "created_at")},
                           "saved_fid_sha256": digest(str(x["saved_fid"]).encode())} for x in successes],
                       "cache_evidence": {**{k:cached[0][k] for k in ("full_path", "name", "size")},
                           "size_status": "unknown_native_cache" if cached[0]["size"] in (None, 0)
                                          else "matches_source_and_live_destination",
                           "saved_fid_matches_success": True,
                           "fid_sha256": digest(str(cached[0]["fid"]).encode())}})
    return {"task_id": task["id"], "savepath": task["savepath"], "source_max": current_max,
            "source_complete": True, "destination_complete": True, "proven_episodes": proven,
            "rechecked_at": time.time(), "original_audit_ts": report["ts"]}


def refreshed_report(report, task_id, proof, proof_path, proof_sha=None, before_path=None):
    updated = copy.deepcopy(report)
    updated["enabled_gap"] = [x for x in updated["enabled_gap"] if x.get("id") != task_id]
    updated.setdefault("counts", {})["enabled_gap"] = len(updated["enabled_gap"])
    updated.setdefault("targeted_gap_reviews", {})[str(task_id)] = {
        "status": "resolved_after_real_transfer", "rechecked_at": proof["rechecked_at"],
        "proof": proof_path, "source_max": proof["source_max"],
        "original_audit_ts": report["ts"]}
    if proof_sha is not None:
        updated["targeted_gap_reviews"][str(task_id)].update(
            proof_sha256=proof_sha, before=before_path, before_sha256=proof["before_sha256"])
    return updated


def verify_strms(root, proof):
    for item in proof["proven_episodes"]:
        expected = proof["savepath"].rstrip("/") + "/" + item["name"]
        for info in item["strms"].values():
            raw = read_regular(root / info["path"])
            require(digest(raw) == info["sha256"] and strm_cloud_path(raw) == expected,
                    "STRM changed during review")


def prior_review_entries(root, policy):
    def read(name):
        path = root / name.removeprefix("casx/")
        return read_regular(path) if path.exists() else None
    _stale_gap_review_assets(read)
    ref = policy.get("stale_gap_review_registry")
    return json.loads(read_regular(root / ref["path"]))["entries"] if ref else []


def review(task_id, apply=False, root=PROJ):
    root = Path(root)
    state_path = root / "_fill/stale_audit.json"
    # Share the writer lease with maintenance, publishing and operator reviews.
    with mutation_lock(timeout=15):
        before = read_regular(state_path)
        report = json.loads(before)
        policy_path = root / "ft_policy.json"
        policy_before = read_regular(policy_path)
        policy = json.loads(policy_before)
        require(isinstance(policy, dict), "invalid policy")
        previous_entries = prior_review_entries(root, policy)
        snapshot = task_snapshot(root, task_id)
        task, records, cache = snapshot
        fingerprint = native.runtime_fingerprint()
        source, collection = collector.collect_source(native.ReadOnlyPreviewClient(), task)
        destination = collector.collect_destination(native.ReadOnlyOpenListClient(), task["savepath"])
        proof = validate_gap(root, report, task, records, cache, source, destination)
        proof.update(schema="ft.stale-gap-review.v1", before_sha256=digest(before),
                     source_collection=collection, source_inventory=source, destination_inventory=destination,
                     source_sha256=digest(json.dumps(source, sort_keys=True).encode()),
                     destination_sha256=digest(json.dumps(destination, sort_keys=True).encode()))
        # Native jobs do not share the script writer lease. Collect complete
        # inventories again rather than trusting that lease for remote stability.
        source_after, collection_after = collector.collect_source(native.ReadOnlyPreviewClient(), task)
        destination_after = collector.collect_destination(native.ReadOnlyOpenListClient(), task["savepath"])
        require(source_after == source and destination_after == destination,
                "source or destination changed during review")
        require(collection_after["allRawEntriesHash"] == collection["allRawEntriesHash"],
                "raw source entries changed during review")
        proof.update(stability_verified=True, stability_collection=collection_after,
                     stability_verified_at=time.time())
        require(fingerprint == native.runtime_fingerprint(), "native runtime changed")
        require(snapshot == task_snapshot(root, task_id), "task/history/cache changed during review")
        require(read_regular(state_path) == before, "audit state changed during review")
        require(read_regular(policy_path) == policy_before, "policy changed during review")
        verify_strms(root, proof)
        if apply:
            transaction = root / "_fill/stale_gap_review" / (
                time.strftime("%Y%m%dT%H%M%S") + "-" + str(task_id) + "-" + uuid.uuid4().hex[:8])
            transaction.mkdir(mode=0o700, parents=True, exist_ok=False)
            (transaction / "state.before.json").write_bytes(before)
            (transaction / "state.before.json").chmod(0o600)
            proof["state_closure"] = "resolved_after_real_transfer"
            atomic_write_json(str(transaction / "proof.json"), proof, mode=0o600)
            before_path = str((transaction / "state.before.json").relative_to(root))
            proof_path = str((transaction / "proof.json").relative_to(root))
            proof_sha = digest(read_regular(transaction / "proof.json"))
            entry = {"task_id":task_id, "transaction":str(transaction.relative_to(root)),
                     "before":{"path":before_path, "sha256":digest(before)},
                     "proof":{"path":proof_path, "sha256":proof_sha}}
            atomic_write_json(str(transaction / "index.json"), {
                "schema":"ft.stale-gap-review-index.v1", "entries":previous_entries + [entry]}, mode=0o600)
            updated_policy = copy.deepcopy(policy)
            updated_policy["stale_gap_review_registry"] = {
                "path":str((transaction / "index.json").relative_to(root)),
                "sha256":digest(read_regular(transaction / "index.json"))}
            updated = refreshed_report(report, task_id, proof, proof_path, proof_sha, before_path)
            # Recheck after evidence I/O, then activate the durable history before
            # publishing its closure. A crash here can retain an alert, not lose proof.
            require(read_regular(state_path) == before, "audit state changed before commit")
            require(read_regular(policy_path) == policy_before, "policy changed before commit")
            require(snapshot == task_snapshot(root, task_id), "task/history/cache changed before commit")
            verify_strms(root, proof)
            atomic_write_json(str(policy_path), updated_policy, mode=policy_path.stat().st_mode & 0o777)
            atomic_write_json(str(state_path), updated, mode=0o640)
        return {"task_id": task_id, "applied": apply, "proof": proof}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--task-id", required=True, type=int)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)
    try:
        result = review(args.task_id, args.apply)
    except Exception as error:
        print("stale-gap review refused: " + type(error).__name__, file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
