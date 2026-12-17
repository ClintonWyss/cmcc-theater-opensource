#!/usr/bin/env python3
"""Hourly local observations for rolling 7/30-day operations, never backfilled.

Reads existing JSON only. Does not probe, notify or alter the fixed acceptance
ledger. Percentiles describe sampled pending/check ages, not end-to-end latency.
"""
import argparse
import datetime as dt
import fcntl
import json
import math
import os
from pathlib import Path
import tempfile
import time

PROJ = os.environ.get("FT_BASE_DIR") or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TZ = dt.timezone(dt.timedelta(hours=8))
HOUR = 3600
DAY = 86400
RETENTION_DAYS = 30
P0_MAX_AGE = 1800
MAC_MAX_AGE = 7200
AUDIT_MAX_AGE = 36 * HOUR
SOURCE_MAX_BYTES = 32 * 1024 * 1024
LEDGER_MAX_BYTES = 16 * 1024 * 1024
P0_CHECKS = ("casx_api", "ft_webdav", "ipv6_tls", "playback_302")
COVERAGE_FIELDS = ("real_strm_count", "never_checked_real_count", "overdue_14d_real_count",
                   "conclusive_recorded_real_count", "container_confirmed_real_count",
                   "evidence_not_recorded_real_count", "latest_unknown_real_count")
BASIS = ("First actual local snapshot per hour; gaps are not backfilled. "
         "Nearest-rank percentiles of sampled ages/pending lag, not end-to-end latency or an SLA. "
         "Publish pending age starts at first observed pending and is a lower bound; "
         "API ratios are sampled same-day cumulative usage, not summed across hours.")


def _number(value):
    if isinstance(value, bool):
        return None
    try:
        value = float(value)
        return value if math.isfinite(value) else None
    except (TypeError, ValueError, OverflowError):
        return None


def _read(path, max_bytes=SOURCE_MAX_BYTES):
    try:
        if path.stat().st_size > max_bytes:
            return {}
        with path.open(encoding="utf-8") as handle:
            value = json.load(handle)
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def _write(path, value):
    fd, temporary = tempfile.mkstemp(prefix=".rolling-metrics-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(value, handle, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _fresh(value, now, limit):
    checked = _number(value)
    return checked is not None and checked > 0 and 0 <= now - checked <= limit


def _progress(stats):
    value = stats.get("evidence_progress")
    if not isinstance(value, dict):
        return None
    # Do not let an evolving report contract make the 720-row ledger unbounded.
    encoded = json.dumps(value, ensure_ascii=False, allow_nan=False)
    return value if len(encoded.encode("utf-8")) <= 8192 else {"status": "source_summary_too_large"}


def _snapshot(project, now, runtime):
    fill = project / "_fill"
    p0 = _read(fill / "p0_probe_state.json")
    checks = p0.get("checks") if isinstance(p0.get("checks"), dict) else {}
    root_fresh = _fresh(p0.get("checked_at"), now, P0_MAX_AGE)
    missing = [key for key in P0_CHECKS if not isinstance(checks.get(key), dict)
               or not _fresh(checks[key].get("checked_at"), now, P0_MAX_AGE)
               or not isinstance(checks[key].get("ok"), bool)]
    complete = root_fresh and not missing and p0.get("collection_complete") is True
    failed = root_fresh and (p0.get("ok") is False or any(
        isinstance(row, dict) and row.get("ok") is False
        and _fresh(row.get("checked_at"), now, P0_MAX_AGE) for row in checks.values()))
    p0_sample = {"status": "observed" if complete else "missing", "failed": bool(failed),
                 "checked_at": _number(p0.get("checked_at")), "missing_checks": missing,
                 "coverage_gap": bool(root_fresh and p0.get("coverage_gaps"))}

    pub = _read(fill / "strm_publish_state.json")
    fast = _read(fill / "strm_publish_fast.json")
    checked = max(_number(pub.get("last_checked_at")) or 0, _number(fast.get("last_walk_at")) or 0)
    pub_observed = bool(pub and 0 < checked <= now)
    pending = bool(pub.get("pending_replay") or pub.get("pending_placeholder_dirs")) if pub else None
    since = _number(runtime.get("publish_pending_since"))
    if pub_observed:
        since = (since if since is not None and since <= now else now) if pending else None
    runtime["publish_pending_since"] = since
    publish = {"status": "observed" if pub_observed else "missing",
               "checked_age_seconds": now - checked if pub_observed else None,
               "stale": bool(pub_observed and now - checked > P0_MAX_AGE),
               "healthy": pub.get("publish_status") == "ok" if pub_observed else None,
               "pending": pending, "pending_since_first_observed": since,
               "pending_seconds": max(0, now - since) if pub_observed and pending else 0 if pub_observed else None}

    mac = _read(fill / "mac_scrape_metrics.json")
    lag = _number(mac.get("pending_lag_seconds"))
    mac_observed = (mac.get("source") == "mac-health-guard"
                    and _fresh(mac.get("observed_at"), now, MAC_MAX_AGE)
                    and mac.get("publication_probe_ok") is True and lag is not None and lag >= 0)
    mac_sample = {"status": "observed" if mac_observed else "missing",
                  "pending_seconds": lag if mac_observed else None,
                  "healthy": mac.get("healthy") if mac_observed else None,
                  "policy_deferred": bool(mac_observed and mac.get("policy_deferred"))}

    date = dt.datetime.fromtimestamp(now, TZ).date().isoformat()
    usage = _read(fill / "api139_budget.json").get(date)
    usage = usage if isinstance(usage, dict) else {}
    total = _number(usage.get("total"))
    policy = _read(project / "ft_policy.json")
    budget = _number(policy.get("api139_daily_soft_budget"))
    budget = budget if budget is not None and budget > 0 else 15000
    api = {"status": "observed" if total is not None and total >= 0 else "missing",
           "day": date, "budget": budget,
           "ratio": total / budget if total is not None and total >= 0 else None}

    audit = _read(fill / "content_audit.json")
    audit_observed = audit.get("complete") is True and _fresh(audit.get("generated_at"), now, AUDIT_MAX_AGE)
    stats = audit.get("coverage_stats") if isinstance(audit.get("coverage_stats"), dict) else {}
    coverage = {key: _number(stats.get(key)) for key in COVERAGE_FIELDS} if audit_observed else {}
    return {"observed_at": now, "hour": int(now // HOUR), "day": date,
            "p0": p0_sample, "publish": publish, "mac": mac_sample, "api": api,
            "coverage_status": "observed" if audit_observed else "missing",
            "coverage_generated_at": _number(audit.get("generated_at")), "coverage": coverage,
            "evidence_progress": _progress(stats) if audit_observed else None}


def _percentile(values, fraction):
    if not values:
        return None
    values = sorted(values)
    return values[max(0, math.ceil(len(values) * fraction) - 1)]


def _distribution(result, prefix, samples, source, field):
    values = [row[source][field] for row in samples if row[source].get("status") == "observed"
              and _number(row[source].get(field)) is not None]
    result[prefix + "_sample_count"] = len(values)
    result[prefix + "_p50"] = _percentile(values, .50)
    result[prefix + "_p95"] = _percentile(values, .95)
    result[prefix + "_max"] = max(values) if values else None


def _window(samples, days, started, now):
    rows = [row for row in samples if now - days * DAY < row["observed_at"] <= now][-days * 24:]
    expected = min(days * 24, max(0, int(now // HOUR) - int(started // HOUR) + 1))
    result = {"sampled_hours": len(rows), "expected_hours": expected,
              "missing_hours": max(0, expected - len(rows)),
              "window_fully_elapsed": now - started >= days * DAY,
              "p0_failed_hours": sum(row["p0"]["failed"] for row in rows),
              "p0_missing_hours": sum(row["p0"]["status"] != "observed" for row in rows),
              "p0_coverage_gap_hours": sum(row["p0"]["coverage_gap"] for row in rows),
              "publish_missing_hours": sum(row["publish"]["status"] != "observed" for row in rows),
              "publish_stale_hours": sum(row["publish"]["stale"] for row in rows),
              "publish_unhealthy_hours": sum(row["publish"].get("healthy") is False for row in rows),
              "mac_missing_hours": sum(row["mac"]["status"] != "observed" for row in rows),
              "mac_unhealthy_hours": sum(row["mac"].get("healthy") is False for row in rows),
              "mac_policy_deferred_hours": sum(row["mac"]["policy_deferred"] for row in rows),
              "api_missing_hours": sum(row["api"]["status"] != "observed" for row in rows),
              "api_over_budget_hours": sum((row["api"].get("ratio") or 0) > 1 for row in rows),
              "coverage_missing_hours": sum(row["coverage_status"] != "observed" for row in rows)}
    for prefix, source, field in (("publish_checked_age_seconds", "publish", "checked_age_seconds"),
                                  ("publish_pending_seconds", "publish", "pending_seconds"),
                                  ("mac_pending_seconds", "mac", "pending_seconds"),
                                  ("api_ratio", "api", "ratio")):
        _distribution(result, prefix, rows, source, field)
    observed = [row for row in rows if row["coverage_status"] == "observed"]
    result["coverage_latest"] = observed[-1]["coverage"] if observed else None
    result["coverage_generated_at"] = observed[-1]["coverage_generated_at"] if observed else None
    result["evidence_progress_latest"] = observed[-1]["evidence_progress"] if observed else None
    return result


def tick(project=PROJ, *, now=None):
    """Persist the first real snapshot this hour; return its 7/30-day summary."""
    now = time.time() if now is None else float(now)
    if not math.isfinite(now) or now <= 0:
        raise ValueError("invalid observation clock")
    project = Path(project)
    path = project / "_fill/rolling_ops_metrics.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(str(path) + ".lock", "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {"status": "busy"}
        ledger = _read(path, LEDGER_MAX_BYTES)
        if path.exists() and (ledger.get("schema") != 1 or not isinstance(ledger.get("samples"), list)
                              or _number(ledger.get("first_started_at")) is None):
            raise ValueError("invalid rolling metrics ledger; refusing to replace observation history")
        samples = ledger.get("samples", [])
        if samples and now < samples[-1]["observed_at"]:
            raise ValueError("observation clock moved backwards")
        if samples and samples[-1]["hour"] == int(now // HOUR):
            return {key: value for key, value in ledger.items() if key not in ("samples", "runtime")}
        started = ledger.get("first_started_at", now)
        runtime = ledger.get("runtime") or {}
        samples = [row for row in samples if now - RETENTION_DAYS * DAY < row["observed_at"] <= now]
        samples.append(_snapshot(project, now, runtime))
        samples = samples[-RETENTION_DAYS * 24:]
        ledger = {"schema": 1, "status": "observing", "generated_at": now,
                  "started_at": started, "first_started_at": started,
                  "retention_days": RETENTION_DAYS, "timezone": "Asia/Shanghai", "basis": BASIS,
                  "percentile_method": "nearest_rank", "runtime": runtime,
                  "samples": samples,
                  "windows": {str(days): _window(samples, days, started, now) for days in (7, 30)}}
        _write(path, ledger)
        return {key: value for key, value in ledger.items() if key not in ("samples", "runtime")}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", default=PROJ)
    args = parser.parse_args()
    print(json.dumps(tick(args.project), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
