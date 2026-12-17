"""Observed evidence production, separate from historical attempt timestamps.

This ledger begins at its first audit. Baseline outcomes may establish that a
version already had evidence, but never create historical daily observations.
"""
import copy
import datetime as dt
import hashlib
import json


BEIJING = dt.timezone(dt.timedelta(hours=8))
CONCLUSIVE_FAULTS = {"cloud_restricted", "missing", "unexpected_content", "size_mismatch"}
COUNTERS = (
    "attempt_count", "first_observation_count", "recheck_count",
    "conclusive_count", "container_success_count", "unknown_count",
    "first_conclusive_count", "first_container_success_count",
)


def beijing_day(timestamp):
    return dt.datetime.fromtimestamp(float(timestamp), BEIJING).date().isoformat()


def content_version(name, url, expected_size):
    """Conservatively bind evidence to a path, source URL and cached size.

    Only the digest is persisted; signed URLs and credentials are not copied
    into this ledger. Same-URL, same-size remote replacement is not detectable.
    """
    payload = json.dumps([name, url, int(expected_size or 0)], ensure_ascii=False,
                         separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def container_success(result):
    return result.get("status") == "available" and result.get("evidence_level") == "container"


def conclusive_result(result):
    return result.get("status") in CONCLUSIVE_FAULTS or container_success(result)


def catalog_versions(snapshot, real_names, previous, outcomes):
    """Missing reads/size metadata are uncertainty, never proof of replacement."""
    previous = previous if isinstance(previous, dict) else {}
    prior_versions = previous.get("current_versions") or {}
    prior_sources = previous.get("source_snapshots") or {}
    manifest, sources = {}, {}
    for name in real_names:
        prior_version = prior_versions.get(name) or (outcomes.get(name) or {}).get("content_version")
        prior_source = prior_sources.get(name) or {}
        if name not in snapshot:
            manifest[name] = prior_version or "unreadable:" + content_version(name, None, 0)
            if prior_source:
                sources[name] = dict(prior_source)
            continue
        url, size = snapshot[name]
        source = content_version("", url, 0)
        known_size = int(prior_source.get("known_size") or 0)
        same_source = prior_source.get("source_sha256") == source
        comparable_sizes = same_source and known_size > 0 and size > 0
        if prior_version and same_source and (not comparable_sizes or size == known_size):
            manifest[name] = prior_version
        else:
            manifest[name] = content_version(name, url, size)
        sources[name] = {"source_sha256": source,
                         "known_size": size if size > 0 else (known_size if same_source else 0)}
    return manifest, sources


def prepare_progress(previous, manifest, outcomes, checked, now, source_snapshots=None):
    """Freeze the initial missing-outcome cohort and find detectable changes."""
    existing = previous if isinstance(previous, dict) else {}
    if existing.get("schema_version") == 1:
        progress = copy.deepcopy(existing)
        prior_versions = progress.get("current_versions") or {}
        changed = {name for name, version in manifest.items()
                   if name in prior_versions and prior_versions[name] != version
                   and not str(prior_versions[name]).startswith("unreadable:")
                   and not version.startswith("unreadable:")}
    else:
        members = {name: version for name, version in manifest.items() if name not in outcomes}
        progress = {
            "schema_version": 1, "timezone": "Asia/Shanghai",
            "tracking_started_at": int(now), "daily": {}, "versions": {},
            "legacy_cohort": {"frozen_at": int(now), "members": members},
            "baseline_outcome_count": 0,
            "baseline_checked_without_outcome_count": sum(name in checked for name in members),
            "fingerprint_contract": "sha256(path, exact STRM URL, known size); unreadable STRMs or missing size retain prior identity; size changes require two positive sizes; same-URL same-size remote replacement is undetectable",
            "counting_contract": "first evidence is per path/source/size version; unknown-to-conclusive may be both a recheck and first conclusive; no checked timestamp is evidence",
        }
        changed = set()
        for name, version in manifest.items():
            outcome = outcomes.get(name)
            if not isinstance(outcome, dict):
                continue
            if outcome.get("content_version") not in (None, version):
                changed.add(name)
                continue
            progress["versions"][version] = {
                "baseline_outcome": True, "has_outcome": True,
                "conclusive_seen": conclusive_result(outcome),
                "container_seen": container_success(outcome),
                "observation_count": 0,
            }
            progress["baseline_outcome_count"] += 1
    # Versioned results also protect callers upgrading from a ledger-less state.
    changed.update(name for name, version in manifest.items()
                   if isinstance(outcomes.get(name), dict)
                   and outcomes[name].get("content_version") not in (None, version)
                   and not str(outcomes[name].get("content_version")).startswith("unreadable:")
                   and not version.startswith("unreadable:"))
    # Membership stays fixed; an initially unreadable member's source can only
    # be bound when it becomes readable for the first time.
    cohort = progress["legacy_cohort"]
    bindings = cohort.setdefault("first_readable_bindings", {})
    for name, version in cohort["members"].items():
        current = manifest.get(name)
        if version.startswith("unreadable:") and current and not current.startswith("unreadable:"):
            bindings.setdefault(name, current)
    progress["current_versions"] = dict(manifest)
    if source_snapshots is not None:
        progress["source_snapshots"] = source_snapshots
    return progress, changed


def record_observations(progress, results, manifest, now):
    """Count only this invocation's actual probe/read observations."""
    versions = progress.setdefault("versions", {})
    daily = progress.setdefault("daily", {})
    start = int(progress["tracking_started_at"])
    for result in results:
        name = result["path"]
        version = result.get("content_version") or manifest.get(name)
        if name not in manifest or version != manifest[name]:
            continue  # expected future placeholders never enter production
        try:
            observed_at = int(result["checked_at"])
        except (KeyError, TypeError, ValueError, OverflowError):
            observed_at = int(now)
        if not start <= observed_at <= int(now) + 1:
            # A malformed probe timestamp must not manufacture old daily work.
            observed_at = int(now)
        day = beijing_day(observed_at)
        row = daily.setdefault(day, {key: 0 for key in COUNTERS})
        item = versions.setdefault(version, {})
        row["attempt_count"] += 1
        row["recheck_count" if item.get("has_outcome") else "first_observation_count"] += 1
        status = result.get("status")
        conclusive = conclusive_result(result)
        container = container_success(result)
        if conclusive:
            row["conclusive_count"] += 1
            if not item.get("conclusive_seen"):
                row["first_conclusive_count"] += 1
                item["first_conclusive_at"] = observed_at
            item["conclusive_seen"] = True
            item["last_conclusive_observed_at"] = observed_at
        if container:
            row["container_success_count"] += 1
            if not item.get("container_seen"):
                row["first_container_success_count"] += 1
                item["first_container_success_at"] = observed_at
            item["container_seen"] = True
            item["last_container_observed_at"] = observed_at
        if status == "unknown" or (status == "available" and not container):
            row["unknown_count"] += 1
        item.update(has_outcome=True, last_observed_at=observed_at,
                    observation_count=int(item.get("observation_count") or 0) + 1)


def progress_summary(progress, manifest, catalog_names, now):
    """Removed/changed cohort members stay pending until separately resolved."""
    versions = progress.get("versions") or {}
    members = (progress.get("legacy_cohort") or {}).get("members") or {}
    cohort = {"initial_missing_outcome_count": len(members),
              "conclusive_observed_count": 0, "container_observed_count": 0,
              "remaining_without_conclusive_count": 0, "remaining_without_container_count": 0,
              "active_pending_conclusive_count": 0, "removed_pending_conclusive_count": 0,
              "superseded_pending_conclusive_count": 0, "future_placeholder_pending_conclusive_count": 0}
    catalog = set(catalog_names)
    bindings = (progress.get("legacy_cohort") or {}).get("first_readable_bindings") or {}
    for name, initial_version in members.items():
        version = bindings.get(name, initial_version)
        item = versions.get(version) or {}
        conclusive, container = bool(item.get("conclusive_seen")), bool(item.get("container_seen"))
        cohort["conclusive_observed_count"] += int(conclusive)
        cohort["container_observed_count"] += int(container)
        cohort["remaining_without_container_count"] += int(not container)
        if not conclusive:
            cohort["remaining_without_conclusive_count"] += 1
            if name not in catalog:
                category = "removed"
            elif name not in manifest:
                category = "future_placeholder"
            elif manifest[name] != version:
                category = "superseded"
            else:
                category = "active"
            cohort[category + "_pending_conclusive_count"] += 1
    today = beijing_day(now)
    return {
        "schema_version": 1, "timezone": "Asia/Shanghai", "today": today,
        "tracking_started_at": progress["tracking_started_at"],
        "baseline_outcome_count": progress.get("baseline_outcome_count", 0),
        "baseline_checked_without_outcome_count": progress.get("baseline_checked_without_outcome_count", 0),
        "today_counts": dict(progress.get("daily", {}).get(today) or {key: 0 for key in COUNTERS}),
        "current_versions_observed_count": sum(bool(versions.get(v, {}).get("observation_count")) for v in manifest.values()),
        "current_versions_conclusive_observed_count": sum(bool(versions.get(v, {}).get("last_conclusive_observed_at")) for v in manifest.values()),
        "current_versions_container_observed_count": sum(bool(versions.get(v, {}).get("last_container_observed_at")) for v in manifest.values()),
        "legacy_cohort": cohort,
    }
