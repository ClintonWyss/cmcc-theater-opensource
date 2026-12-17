#!/usr/bin/env python3
"""Local, immutable evidence ledger for a real 7/14 complete-day observation.

No network calls, probes or notifications. Activation is explicit (--start).
Normal minute-guard ticks only read existing state; they never create audit days.
"""
from __future__ import annotations
import argparse
import contextlib
import datetime as dt
import fcntl
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from lib.ft_common import PROJ

TZ = dt.timezone(dt.timedelta(hours=8), 'Asia/Shanghai')
DAY = 86400
CONCLUSIVE = {'available', 'cloud_restricted', 'missing', 'unexpected_content', 'size_mismatch'}
THRESHOLDS = {
    'daily_unique_available_min': 180,
    'daily_conclusive_rate_min': 0.95,
    'daily_unknown_rate_max': 0.05,
    'daily_hourly_samples_min': 18,
    'publish_checked_age_max_seconds': 1800,
    'publish_pending_age_max_seconds': 1800,
    'mac_scrape_lag_max_seconds': 7200,
    'api_budget_ratio_max': 1.0,
    'growth_adjusted_backlog_change_max': 0,
}
COVERAGE = {
    'real_count': 'real_strm_count', 'never_attempted': 'never_checked_real_count',
    'overdue_14d': 'overdue_14d_real_count',
    'conclusive_recorded': 'conclusive_recorded_real_count',
    'evidence_missing': 'evidence_not_recorded_real_count',
}


def _read(path):
    try:
        with open(path, encoding='utf-8') as stream:
            value = json.load(stream)
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def _write(path, value, *, immutable=False):
    """Write a complete file before linking: no crash can expose a partial seal."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, name = tempfile.mkstemp(prefix='.metrics-', dir=path.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            json.dump(value, stream, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
            stream.write('\n')
            stream.flush()
            os.fsync(stream.fileno())
        if immutable:
            try:
                os.link(name, path)
            except FileExistsError:
                return False
        else:
            os.replace(name, path)
        return True
    finally:
        if os.path.exists(name):
            os.unlink(name)


def _root(project):
    return Path(project) / '_fill/longterm_metrics'


@contextlib.contextmanager
def _lock(root):
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    with open(root / '.lock', 'a') as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def _local(timestamp):
    return dt.datetime.fromtimestamp(timestamp, TZ)


def _day_start(day):
    return dt.datetime.combine(dt.date.fromisoformat(day), dt.time(), TZ).timestamp()


def _coverage(report):
    stats = report.get('coverage_stats') or {}
    return {key: stats.get(field) for key, field in COVERAGE.items()}


def _api(project, day):
    usage = _read(Path(project) / '_fill/api139_budget.json').get(day)
    policy = _read(Path(project) / 'ft_policy.json')
    budget = max(1, int(policy.get('api139_daily_soft_budget') or 15000))
    if not isinstance(usage, dict) or not isinstance(usage.get('total'), (int, float)):
        return {'status': 'missing', 'budget': budget}
    return {'status': 'observed', 'total': usage['total'], 'budget': budget,
            'ratio': round(usage['total'] / budget, 6)}


def _snapshot(project, now):
    report = _read(Path(project) / '_fill/content_audit.json')
    generated = float(report.get('generated_at') or 0)
    pub = _read(Path(project) / '_fill/strm_publish_state.json')
    fast = _read(Path(project) / '_fill/strm_publish_fast.json')
    checked = max(float(pub.get('last_checked_at') or 0), float(fast.get('last_walk_at') or 0))
    pending = bool(pub.get('pending_replay') or pub.get('pending_placeholder_dirs'))
    # Track the first *observed* pending time, not a potentially ancient
    # structural change timestamp. This sampled lag is an honest lower bound.
    runtime_path = _root(project) / 'runtime.json'
    runtime = _read(runtime_path)
    signature = pub.get('struct_signature') or pub.get('signature')
    since = runtime.get('pending_since')
    since = (since or now) if pending else None
    _write(runtime_path, {'schema': 1, 'pending_since': since, 'signature': signature})
    publish = {'status': 'observed' if checked and checked <= now + 300 else 'missing',
               'checked_at': checked or None,
               'checked_age_seconds': max(0, now - checked) if checked else None,
               'publish_status': pub.get('publish_status'), 'pending': pending,
               'pending_since_first_observed': since,
               'pending_age_seconds': max(0, now - since) if since else 0,
               'healthy': pub.get('publish_status') == 'ok'}
    # Optional bridge from the existing Mac health guard, never age since
    # last scrape (unchanged libraries deliberately skip redundant scraping).
    mac = _read(Path(project) / '_fill/mac_scrape_metrics.json')
    mac_checked = float(mac.get('observed_at') or 0)
    lag = mac.get('pending_lag_seconds')
    if (mac.get('source') == 'mac-health-guard' and mac_checked and
            0 <= now - mac_checked <= 7200 and mac.get('publication_probe_ok') is True
            and isinstance(lag, (int, float)) and lag >= 0):
        scrape = {'status': 'observed', 'checked_at': mac_checked,
                  'lag_seconds': lag, 'healthy': mac.get('healthy'),
                  'policy_deferred': bool(mac.get('policy_deferred'))}
    else:
        scrape = {'status': 'missing', 'reason': 'no_fresh_valid_mac_health_guard_bridge'}
    return {'schema': 1, 'observed_at': now, 'day': _local(now).date().isoformat(),
            'hour': _local(now).strftime('%Y-%m-%dT%H'),
            'coverage_status': 'observed' if generated and 0 <= now - generated <= 36 * 3600 else 'missing',
            'coverage_generated_at': generated or None, 'coverage': _coverage(report),
            'api': _api(project, _local(now).date().isoformat()),
            'publish': publish, 'mac_scrape': scrape}


def start(project=PROJ, *, now=None):
    now = time.time() if now is None else float(now)
    root = _root(project)
    with _lock(root):
        existing = _read(root / 'window.json')
        if existing:
            return existing  # Restart/repeated --start never shifts the clock.
        if (root / 'window.json').exists():
            raise ValueError('existing metrics window is invalid; refusing to reset evidence')
        begin = _day_start((_local(now).date() + dt.timedelta(days=1)).isoformat())
        config = {'schema': 1, 'timezone': 'Asia/Shanghai', 'started_at': now,
                  'started_at_local': _local(now).isoformat(),
                  'window_start': begin, 'window_start_local': _local(begin).isoformat(),
                  'partial_baseline_day': _local(now).date().isoformat(),
                  'due_at': {str(n): begin + n * DAY for n in (7, 14)},
                  'due_at_local': {str(n): _local(begin + n * DAY).isoformat() for n in (7, 14)},
                  'thresholds': THRESHOLDS, 'baseline': _snapshot(project, now),
                  'basis': 'real events only; initial partial day excluded; container evidence does not prove identity or full decode'}
        _write(root / 'window.json', config, immutable=True)
    tick(project, now=now)
    return config


def _record_audit(root, config, report, now):
    generated = float(report.get('generated_at') or 0)
    if report.get('complete') is not True or not config['started_at'] <= generated <= now + 300:
        return False
    groups = {}
    for result in report.get('latest_results') or []:
        path = result.get('path')
        status = result.get('status')
        checked = float(result.get('checked_at') or 0)
        if not path or status not in CONCLUSIVE | {'unknown'} or not config['started_at'] <= checked <= generated + 300:
            continue
        if checked >= config['due_at']['14']:
            continue  # This ledger is a fixed observation, never unbounded.
        day = _local(checked).date().isoformat()
        if (root / 'daily' / (day + '.json')).exists():
            continue  # Closed days never change, even on delayed replay.
        evidence = result.get('evidence_level')
        # A network-only 200 response cannot earn container-success throughput
        # or a conclusive media result. Keep the attempt as unknown evidence.
        recorded_status = 'unknown' if status == 'available' and evidence != 'container' else status
        groups.setdefault(day, []).append({'media_id': hashlib.sha256(str(path).encode()).hexdigest(),
                                          'status': recorded_status, 'source_status': status,
                                          'evidence_level': evidence, 'checked_at': checked})
    wrote = False
    for day, rows in groups.items():
        rows.sort(key=lambda row: (row['media_id'], row['checked_at'], row['status']))
        event = {'schema': 1, 'generated_at': generated, 'day': day,
                 'results': rows, 'coverage': _coverage(report)}
        event_id = hashlib.sha256(json.dumps(event, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
        event['event_id'] = event_id
        wrote = _write(root / 'events' / day / (event_id + '.json'), event, immutable=True) or wrote
    return wrote


def record_audit(report, project=PROJ, *, now=None):
    now = time.time() if now is None else float(now)
    root = _root(project)
    if not (root / 'window.json').is_file():
        return False
    with _lock(root):
        config = _read(root / 'window.json')
        return _record_audit(root, config, report, now)


def _daily(root, config, day, project, now):
    events = [_read(p) for p in sorted((root / 'events' / day).glob('*.json'))]
    samples = [_read(p) for p in sorted((root / 'hourly' / day).glob('*.json'))]
    # One media can succeed and later be unknown. Unique attempts are the
    # denominator; latest outcome is used for conclusive/unknown percentages.
    latest, available = {}, set()
    for event in sorted(events, key=lambda value: value.get('generated_at', 0)):
        for row in event.get('results') or []:
            key = row['media_id']
            if row['status'] == 'available':
                available.add(key)
            if key not in latest or row['checked_at'] >= latest[key]['checked_at']:
                latest[key] = row
    count = len(latest)
    unknown = sum(row['status'] == 'unknown' for row in latest.values())
    conclusive = sum(row['status'] in CONCLUSIVE for row in latest.values())
    api = _api(project, day)
    # An old mutable budget counter alone cannot prove we observed that day.
    if not samples:
        api = {'status': 'missing', 'reason': 'no_actual_daily_samples', 'budget': api['budget']}
    elif api.get('status') == 'observed':
        # The total is finalized from the counter's historical day, but the
        # budget must come from a policy actually sampled on that same day.
        budgets = [sample for sample in samples if isinstance(sample.get('api', {}).get('budget'), (int, float))]
        if not budgets:
            api = {'status': 'missing', 'reason': 'no_same_day_budget_policy'}
        else:
            budget_sample = max(budgets, key=lambda sample: sample['observed_at'])
            api['budget'] = budget_sample['api']['budget']
            api['ratio'] = round(api['total'] / max(1, api['budget']), 6)
            api['budget_observed_at'] = budget_sample['observed_at']
            api['budget_values_sampled'] = sorted(set(sample['api']['budget'] for sample in budgets))
    coverages = [(value.get('generated_at', 0), value.get('coverage') or {}) for value in events
                 if _local(value.get('generated_at', 0)).date().isoformat() == day]
    coverages += [(value.get('coverage_generated_at', 0), value.get('coverage') or {}) for value in samples
                  if value.get('coverage_status') == 'observed']
    end_coverage = max(coverages, key=lambda value: value[0])[1] if coverages else {}
    return {'schema': 1, 'day': day, 'timezone': 'Asia/Shanghai', 'sealed_at': now,
            'partial_baseline': _day_start(day) < config['window_start'],
            'audit_event_count': len(events), 'hourly_sample_count': len(samples),
            'unique_attempted': count, 'unique_available': len(available),
            'unique_conclusive_latest': conclusive, 'unique_unknown_latest': unknown,
            'conclusive_rate': conclusive / count if count else None,
            'unknown_rate': unknown / count if count else None,
            'coverage_end': end_coverage, 'api': api,
            'publish': _daily_lag(samples, 'publish', 'checked_age_seconds'),
            'publish_pending': _daily_lag(samples, 'publish', 'pending_age_seconds'),
            'mac_scrape': _daily_lag(samples, 'mac_scrape', 'lag_seconds'),
            'status': 'observed' if events else 'missing',
            'basis': 'available=container probe success, conclusive includes confirmed faults; peaks are sampled, not continuous'}


def _daily_lag(samples, field, key):
    values = [row[field][key] for row in samples if row.get(field, {}).get('status') == 'observed'
              and isinstance(row[field].get(key), (float, int))]
    return {'observed': len(values), 'missing': len(samples) - len(values),
            'max_seconds': max(values) if values else None,
            'unhealthy_observed': sum(row.get(field, {}).get('healthy') is False for row in samples),
            'policy_deferred_observed': sum(bool(row.get(field, {}).get('policy_deferred')) for row in samples)}


def _assessment(config, days, daily, now):
    names = [(_local(config['window_start']).date() + dt.timedelta(days=i)).isoformat() for i in range(days)]
    rows = [daily.get(name) for name in names]
    due = config['due_at'][str(days)]
    result = {'due_at': due, 'due_at_local': _local(due).isoformat(), 'required_days': days,
              'sealed_days': sum(row is not None for row in rows),
              'actual_audit_days': sum(bool(row and row.get('audit_event_count')) for row in rows),
              'complete_elapsed_days': max(0, min(days, int((now - config['window_start']) // DAY))),
              'missing': [], 'failed': [], 'checks': {}}
    if now < due:
        result['status'] = 'not_due'
        return result
    t = config['thresholds']
    for name, row in zip(names, rows):
        if not row or not row.get('audit_event_count'):
            result['missing'].append(name + ':audit')
        if not row or row.get('hourly_sample_count', 0) < t['daily_hourly_samples_min']:
            result['missing'].append(name + ':hourly_samples')
        if not row:
            continue
        if row['unique_available'] < t['daily_unique_available_min']:
            result['failed'].append(name + ':unique_available')
        for key, threshold, minimum in [('conclusive_rate', t['daily_conclusive_rate_min'], True),
                                        ('unknown_rate', t['daily_unknown_rate_max'], False)]:
            value = row.get(key)
            if value is None:
                result['missing'].append(name + ':' + key)
            elif (value < threshold if minimum else value > threshold):
                result['failed'].append(name + ':' + key)
        api = row.get('api') or {}
        if api.get('status') != 'observed':
            result['missing'].append(name + ':api')
        elif api['ratio'] > t['api_budget_ratio_max']:
            result['failed'].append(name + ':api_budget')
        for field, max_key in [('publish', 'publish_checked_age_max_seconds'),
                               ('publish_pending', 'publish_pending_age_max_seconds'),
                               ('mac_scrape', 'mac_scrape_lag_max_seconds')]:
            lag = row.get(field) or {}
            if lag.get('missing', 0) or not lag.get('observed'):
                result['missing'].append(name + ':' + field)
            if field == 'publish' and lag.get('unhealthy_observed'):
                result['failed'].append(name + ':publish_degraded')
            if field == 'mac_scrape' and lag.get('unhealthy_observed'):
                result['failed'].append(name + ':mac_client_unhealthy')
            if lag.get('max_seconds') is not None and lag['max_seconds'] > t[max_key]:
                result['failed'].append(name + ':' + field + '_lag')
    baseline = config['baseline'].get('coverage') or {}
    # Compare with the latest real pre-window audit; stale baselines are not
    # silently promoted to a new measurement. Catalog growth gets an explicit
    # allowance, while the unadjusted deltas remain visible to the reviewer.
    end = (rows[-1] or {}).get('coverage_end') or {}
    if config['baseline'].get('coverage_status') != 'observed':
        result['missing'].append('baseline_coverage')
    growth = None
    if all(isinstance(data.get('real_count'), (int, float)) for data in (baseline, end)):
        growth = end['real_count'] - baseline['real_count']
    result['catalog_net_change'] = growth
    for field in ('never_attempted', 'overdue_14d', 'evidence_missing'):
        if growth is None or not all(isinstance(data.get(field), (int, float)) for data in (baseline, end)):
            result['missing'].append('net_' + field)
            continue
        change = end[field] - baseline[field]
        adjusted = change - max(0, growth)
        result['checks'][field] = {'raw_change': change, 'catalog_growth_allowance': max(0, growth),
                                   'growth_adjusted_change': adjusted}
        if adjusted > t['growth_adjusted_backlog_change_max']:
            result['failed'].append('net_' + field)
    result['status'] = 'insufficient_data' if result['missing'] else ('fail' if result['failed'] else 'pass')
    return result


def tick(project=PROJ, *, now=None):
    now = time.time() if now is None else float(now)
    root = _root(project)
    if not (root / 'window.json').is_file():
        return {'status': 'not_started'}
    with _lock(root):
        config = _read(root / 'window.json')
        end = config['due_at']['14']
        old_summary = _read(root / 'summary.json')
        if now >= end + 300 and old_summary.get('collection_status') == 'complete':
            return old_summary
        # Crash/restart recovery consumes only the actual report timestamp.
        # It cannot manufacture a current-day audit from yesterday's report.
        report = _read(Path(project) / '_fill/content_audit.json')
        _record_audit(root, config, report, now)
        hour = _local(now).strftime('%Y-%m-%dT%H')
        day = _local(now).date().isoformat()
        snap = root / 'hourly' / day / (hour + '.json')
        # No new summary writes on the remaining 59 minute ticks. A due day
        # still seals after the five-minute grace even if HH:00 was sampled.
        needs_seal = []
        cursor = _local(config['started_at']).date()
        last = min(_local(now - 300).date(), _local(config['window_start'] + 14 * DAY).date())
        while cursor < last:
            name = cursor.isoformat()
            if not (root / 'daily' / (name + '.json')).exists():
                needs_seal.append(name)
            cursor += dt.timedelta(days=1)
        collecting = now < end
        if (snap.exists() or not collecting) and not needs_seal:
            return old_summary
        if collecting and not snap.exists():
            _write(snap, _snapshot(project, now), immutable=True)
        for name in needs_seal:
            _write(root / 'daily' / (name + '.json'), _daily(root, config, name, project, now), immutable=True)
        daily = {p.stem: _read(p) for p in sorted((root / 'daily').glob('*.json'))}
        summary = {'schema': 1, 'generated_at': now, 'timezone': 'Asia/Shanghai',
                   'started_at': config['started_at'], 'started_at_local': config['started_at_local'],
                   'window_start': config['window_start'], 'window_start_local': config['window_start_local'],
                   'partial_baseline_day': config['partial_baseline_day'],
                   'thresholds': config['thresholds'],
                   'collection_status': 'complete' if now >= end + 300 else 'collecting',
                   'daily': [{key: value for key, value in row.items() if key != 'basis'} for row in daily.values()],
                   'windows': {str(n): _assessment(config, n, daily, now) for n in (7, 14)},
                   'current_partial_day': _daily(root, config, day, project, now) if collecting else None,
                   'limitations': ['local hourly snapshots are sampled maxima',
                                   'Mac scrape lag requires a fresh existing-health-guard bridge; policy deferrals remain visible',
                                   'successful container probes do not prove identity/full decode',
                                   'missing data prevents pass, and known threshold failures remain listed']}
        _write(root / 'summary.json', summary)
        return summary


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--start', action='store_true', help='explicitly activate once; repeated starts retain T0')
    parser.add_argument('--status', action='store_true', help='read summary without sampling or starting a window')
    args = parser.parse_args(argv)
    if args.start:
        result = start()
    elif args.status:
        result = _read(_root(PROJ) / 'summary.json') or {'status': 'not_started'}
    else:
        result = tick()
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == '__main__':
    sys.exit(main())
