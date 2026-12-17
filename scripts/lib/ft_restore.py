#!/usr/bin/env python3
"""Shared, offline restore-asset contract for NAS export and Mac validation.

This validates recoverable inputs, not successful service startup. No network,
credentials, production writes or subprocesses are used by this module.
"""
from __future__ import annotations
import argparse
import ast
import hashlib
import io
import json
import os
import re
import sqlite3
import tarfile
import xml.etree.ElementTree as ET
from pathlib import Path, PurePosixPath

SCHEMA = 1
VALIDATOR_VERSION = '2026-12-06-assets-v8'
ASSET_MANIFEST = 'RESTORE_ASSETS.json'
DB_CHECKS = (
    ('casx/data/app.db', 'tasks'), ('casx/data/dl302.db', None),
    ('openlist/data/data.db', 'x_users'), ('ft-webdav/data/data.db', 'x_users'),
)
EXTRA_FILES = ('host/crontab.txt', 'casx/data/secrets.json', 'casx/.webdav_probe_auth')
METADATA_FILES = tuple('casx/_fill/' + name for name in (
    'metadata_identity_overrides.json', 'metadata_review.json',
    'nfo_sidecar_state.json', 'tmdb_meta_cache.json',
))
CORE_FILES = (
    'MANIFEST.json', 'casx/.admin_pw', 'openlist/.admin-password', 'casx/docker-compose.yml', 'casx/ft_policy.json',
    'casx/placeholder_list.json', 'casx/nginx-public-loader.conf',
    'casx/nginx-public/mv-public-only.conf', 'casx/nginx-public/public-deny.inc',
    'casx/strm/.unaired_notice_4k.mp4',
    'openlist/docker-compose.yml', 'openlist/data/config.json',
    'ft-webdav/data/config.json', 'pansou/docker-compose.yml', 'pansou/start.sh',
    'lucky/lucky-conf.tar',
    METADATA_FILES[0],
) + tuple('casx/scripts/' + name + '.py' for name in (
    'ft_job', 'ft_minute_guards', 'ft_morning_pipeline', 'ft_healthcheck',
    'ft_strm_publish', 'ft_strm_guard', 'ft_strm_recover',
    'ft_placeholder_manager', 'ft_placeholder_replay', 'ft_backup_export',
    'ft_restore_drill', 'ft_restore_services_drill', 'ft_p0_probe', 'ft_nas_alert', 'ft_public_ban',
    'ft_nfo_sidecar', 'ft_longterm_metrics',
)) + ('casx/scripts/dr_restore.sh',) + tuple('casx/scripts/lib/' + name + '.py' for name in (
    'ft_env', 'ft_restore', 'ft_common', 'ft_clients', 'ft_naming', 'ft_safety', 'ft_guards',
    'ft_tmdb', 'ft_process', 'ft_preview_cache', 'ft_quality',
    'ft_episode_identity', 'ft_listing', 'ft_metadata_guard',
)) + tuple('casx/scripts/checks/' + name + '_checks.py' for name in ('core', 'library', 'ops', 'platform'))
# These features are already activated for this installation. Their state remains
# required even when temporarily disabled: especially revocations and observation
# history must not disappear. Never infer activation from optional archive paths.
ACTIVE_FEATURE_FILES = (
    'host/systemd/ft-backup-memory.service',
    'casx/CURRENT-RUNBOOK.md',
    'casx/_fill/content_audit.json',
    'casx/_fill/rolling_ops_metrics.json',
    'casx/_fill/longterm_metrics/window.json',
    'casx/docker-compose.playback-pilot.yml',
    'casx/PLAYBACK-PILOT.md',
    'casx/playback-pilot/runtime/registry.json',
    'casx/scripts/ft_playback_pilot.py',
    'casx/scripts/lib/ft_playback_pilot.py',
    'casx/scripts/ft_rolling_metrics.py',
    'casx/scripts/ft_content_audit.py',
    'casx/scripts/lib/ft_evidence_progress.py',
)
REQUIRED_FILES = tuple(sorted(set(CORE_FILES + EXTRA_FILES + ACTIVE_FEATURE_FILES
                                  + tuple(p for p, _ in DB_CHECKS))))
# Empty deny include means there are currently no banned addresses, which is valid.
ALLOW_EMPTY = frozenset({'casx/nginx-public/public-deny.inc'})


def _safe_name(name):
    p = PurePosixPath(name)
    if p.is_absolute() or '..' in p.parts or not p.parts or '\\' in name:
        raise RuntimeError('unsafe restore asset path')
    return str(p)


def _validate_inventory(assets):
    if not isinstance(assets, dict):
        raise RuntimeError('restore asset manifest is not an object')
    for name in REQUIRED_FILES:
        info = assets.get(name)
        if not isinstance(info, dict) or (info.get('bytes', 0) <= 0 and name not in ALLOW_EMPTY):
            raise RuntimeError('missing or empty required restore asset: ' + name)
    for name, info in assets.items():
        _safe_name(name)
        if (not isinstance(info, dict) or not isinstance(info.get('bytes'), int)
                or info['bytes'] < 0 or not re.fullmatch('[0-9a-f]{64}', str(info.get('sha256') or ''))):
            raise RuntimeError('invalid restore asset metadata: ' + name)


def _inventory_digest(assets):
    return hashlib.sha256(json.dumps(assets, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def _static_python_exports(tree):
    """Declared module bindings only; never execute archived Python to inspect it."""
    names = set()
    def targets(target):
        if isinstance(target, ast.Name):
            names.add(target.id)
        elif isinstance(target, (ast.Tuple, ast.List)):
            for child in target.elts:
                targets(child)
    def statements(nodes):
        for node in nodes:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                names.add(node.name)
                continue  # Their local variables/methods are not module exports.
            if isinstance(node, ast.Import):
                names.update(alias.asname or alias.name.split('.')[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                names.update(alias.asname or alias.name for alias in node.names if alias.name != '*')
            elif isinstance(node, ast.Assign):
                for target in node.targets:
                    targets(target)
            elif isinstance(node, (ast.AnnAssign, ast.AugAssign, ast.For, ast.AsyncFor)):
                targets(node.target)
            elif isinstance(node, (ast.With, ast.AsyncWith)):
                for item in node.items:
                    targets(item.optional_vars)
            for _field, value in ast.iter_fields(node):
                if isinstance(value, list):
                    statements([child for child in value if isinstance(child, ast.stmt)])
                    for child in value:
                        if isinstance(child, ast.ExceptHandler):
                            statements(child.body)
    statements(tree.body)
    return names


def _python_dependencies(sources):
    """Resolve local package attributes versus submodules from archive inventory."""
    trees = {name: ast.parse(raw, filename=name) for name, raw in sources.items()}
    exports = {name: _static_python_exports(tree) for name, tree in trees.items()}
    dependencies = set()
    def module_asset(module):
        stem = 'casx/scripts/' + module.replace('.', '/')
        if stem + '.py' in sources:
            return stem + '.py'
        if stem + '/__init__.py' in sources or '.' not in module:
            return stem + '/__init__.py'
        return stem + '.py'  # Keep a missing module in the dependency gate.
    def require(module):
        path = module_asset(module)
        dependencies.add(path)
        for length in range(1, len(module.split('.'))):
            package = 'casx/scripts/' + '/'.join(module.split('.')[:length]) + '/__init__.py'
            if package in sources:
                dependencies.add(package)
        return path
    def local(module):
        return module.split('.')[0] in ('lib', 'checks')
    for name, tree in trees.items():
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if local(alias.name):
                        require(alias.name)
            elif isinstance(node, ast.ImportFrom):
                module = node.module or ''
                if node.level:
                    relative = name.removeprefix('casx/scripts/').removesuffix('.py').split('/')
                    package = relative[:-1]
                    if node.level > len(package):
                        continue
                    module = '.'.join(package[:len(package)-node.level+1] + ([module] if module else []))
                if not module or not local(module):
                    continue
                path = require(module)
                for alias in node.names:
                    if alias.name == '*' or path not in sources:
                        continue
                    if alias.name in exports[path]:
                        continue  # A class/function/constant or explicit re-export.
                    child = module_asset(module + '.' + alias.name)
                    if path.endswith('/__init__.py') and child in sources:
                        require(module + '.' + alias.name)
                    else:
                        raise RuntimeError('missing static Python restore export: ' + module + '.' + alias.name)
    return dependencies


def _validate_dependencies(dependencies, assets):
    missing = sorted(dependencies - set(assets))
    if missing:
        raise RuntimeError('missing local Python restore dependency: ' + ', '.join(missing[:5]))


def _json_asset(name, raw):
    if raw is None:
        raise RuntimeError('missing required restore asset: ' + name)
    try:
        return json.loads(raw)
    except (ValueError, UnicodeError):
        raise RuntimeError('invalid JSON restore asset: ' + name) from None


def _validate_lucky(raw):
    try:
        with tarfile.open(fileobj=io.BytesIO(raw), mode='r:') as lucky:
            members, seen = lucky.getmembers(), set()
            for item in members:
                name = _safe_name(item.name)
                if name in seen or not (item.isdir() or item.isfile()):
                    raise RuntimeError('duplicate/linked/special Lucky recovery asset rejected')
                seen.add(name)
            files = [x for x in members if x.isfile()]
            if (not any(x.name == 'docker-compose.yml' and x.size > 0 for x in files)
                    or not any(x.name.startswith('app-conf/') and x.size > 0 for x in files)):
                raise RuntimeError('Lucky archive is missing compose or application configuration')
    except (tarfile.TarError, OSError):
        raise RuntimeError('invalid Lucky recovery archive') from None


def _metadata_migration_assets(read_asset):
    """Hook for optional site-specific metadata migration assets (empty by default)."""
    return set()


def _manual_metadata_assets(read_asset):
    """Only exact hashed review references, never a directory-wide NFO scan."""
    selected = set()
    reviews = []
    for filename, bucket, context_field in (
            ('metadata_review.json', 'items', 'context'),
            ('nfo_sidecar_state.json', 'dirs', None)):
        name = 'casx/_fill/' + filename
        raw = read_asset(name)
        if raw is None:
            continue
        state = _json_asset(name, raw)
        values = state.get(bucket) if isinstance(state, dict) else None
        if not isinstance(values, dict):
            continue
        for key, record in values.items():
            manual = record.get('manual_review') if isinstance(record, dict) else None
            if not isinstance(manual, dict):
                continue
            if not any(field in manual for field in ('matrix_path', 'matrix_sha256', 'recovery_assets')):
                continue
            context = record.get(context_field) if context_field else key
            if (not isinstance(context, str) or _safe_name(context) != context
                    or context.startswith('.') or len(PurePosixPath(context).parts) < 2):
                raise RuntimeError('invalid manual metadata recovery context')
            reviews.append((context, manual))
    for context, manual in reviews:
        if 'matrix_path' in manual or 'matrix_sha256' in manual:
            path, expected = manual.get('matrix_path'), manual.get('matrix_sha256')
            if (not isinstance(path, str) or not re.fullmatch(r'_fill/metadata_manual/[A-Za-z0-9][A-Za-z0-9_-]*\.json', path)
                    or not re.fullmatch('[0-9a-f]{64}', str(expected or ''))):
                raise RuntimeError('invalid manual metadata matrix recovery reference')
            name = 'casx/' + path
            raw = read_asset(name)
            if raw is None:
                raise RuntimeError('missing manual metadata matrix recovery asset: ' + name)
            if hashlib.sha256(raw).hexdigest() != expected:
                raise RuntimeError('manual metadata matrix recovery checksum mismatch: ' + name)
            matrix = _json_asset(name, raw)
            if (not isinstance(matrix, dict) or matrix.get('schema') != 1
                    or matrix.get('directory') != context
                    or matrix.get('review_id') != manual.get('review_id')):
                raise RuntimeError('invalid manual metadata matrix recovery schema')
            selected.add(name)
        recovery = manual.get('recovery_assets') or {}
        if not isinstance(recovery, dict) or len(recovery) > 200:
            raise RuntimeError('invalid manual metadata recovery asset list')
        for path, expected in recovery.items():
            parent = 'strm/' + context
            if not isinstance(path, str):
                raise RuntimeError('invalid manual NFO recovery target')
            parsed = PurePosixPath(path)
            if (str(parsed.parent) != parent or str(parsed) != path or parsed.suffix != '.nfo'
                    or '\\' in path or any(ord(char) < 32 for char in path)
                    or parsed.name.startswith('.') or not re.fullmatch('[0-9a-f]{64}', str(expected or ''))):
                raise RuntimeError('invalid manual NFO recovery target')
            name = 'casx/' + path
            raw = read_asset(name)
            if raw is None:
                raise RuntimeError('missing manual NFO recovery asset: ' + name)
            if hashlib.sha256(raw).hexdigest() != expected:
                raise RuntimeError('manual NFO recovery checksum mismatch: ' + name)
            try:
                xml = ET.fromstring(raw)
                if xml.tag not in ('tvshow', 'episodedetails', 'movie'):
                    raise ValueError('unexpected root')
            except (ET.ParseError, ValueError):
                raise RuntimeError('invalid manual NFO recovery XML: ' + name) from None
            selected.add(name)
    return selected


def _variant_retention_assets(read_asset):
    """Standalone validation: this module is copied alone to the Mac verifier."""
    raw_policy = read_asset('casx/ft_policy.json')
    policy = _json_asset('casx/ft_policy.json', raw_policy) if raw_policy is not None else {}
    if not isinstance(policy, dict):
        raise RuntimeError('invalid variant retention recovery policy')
    reference = policy.get('variant_retention_registry')
    if reference is None:
        return set()
    code_name = 'casx/scripts/lib/ft_variant_retention.py'
    code = read_asset(code_name)
    if not code:
        raise RuntimeError('missing active variant retention recovery code: ' + code_name)
    try:
        ast.parse(code, filename=code_name)
    except (SyntaxError, ValueError, UnicodeError) as error:
        raise RuntimeError('invalid active variant retention recovery code') from error
    selected = set()

    def bound(ref, registry=False):
        if not isinstance(ref, dict):
            raise RuntimeError('invalid variant retention recovery reference')
        path, expected = ref.get('path'), ref.get('sha256')
        valid_path = (path == '_fill/dup2_retention.json' if registry else
                      isinstance(path, str) and re.fullmatch(r'_fill/dup2_retention/[A-Za-z0-9][A-Za-z0-9_-]*[.]json', path))
        if not valid_path or not re.fullmatch('[0-9a-f]{64}', str(expected or '')):
            raise RuntimeError('invalid variant retention recovery reference')
        name = 'casx/' + path
        raw = read_asset(name)
        if raw is None or len(raw) > 1024 * 1024 or hashlib.sha256(raw).hexdigest() != expected:
            raise RuntimeError('missing or changed variant retention recovery asset: ' + name)
        selected.add(name)
        return _json_asset(name, raw)

    registry = bound(reference, registry=True)
    if not isinstance(registry, dict) or registry.get('schema') != 1 or not isinstance(registry.get('entries'), list):
        raise RuntimeError('invalid variant retention recovery registry')
    identifiers = set()
    for entry in registry['entries']:
        if not isinstance(entry, dict):
            raise RuntimeError('invalid variant retention recovery group')
        root, identifier, members = entry.get('root'), entry.get('id'), entry.get('members')
        ep, season = entry.get('episode'), entry.get('season')
        if (not isinstance(root, str) or not root.startswith('/139/家庭影院/')
                or root.endswith('/') or len(root.split('/')) < 5
                or not isinstance(identifier, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,80}', identifier)
                or identifier in identifiers or type(ep) is not int or ep <= 0
                or not (season is None or type(season) is int)
                or not isinstance(members, list) or len(members) < 2):
            raise RuntimeError('invalid variant retention recovery group')
        identifiers.add(identifier)
        seen = set()
        for member in members:
            if not isinstance(member, list) or len(member) != 3:
                raise RuntimeError('invalid variant retention recovery member')
            path, name, size = member
            if (not isinstance(path, str) or not path.startswith(root + '/')
                    or any(p in ('', '.', '..') for p in path.split('/')[1:])
                    or PurePosixPath(path).name != name or path in seen
                    or type(size) is not int or size <= 0):
                raise RuntimeError('invalid variant retention recovery member')
            seen.add(path)
        evidence = bound(entry.get('evidence'))
        if (not isinstance(evidence, dict) or evidence.get('decision') != 'retain_all'
                or any(evidence.get(key) != entry.get(key) for key in ('id', 'root', 'episode', 'season', 'members'))
                or not isinstance(evidence.get('reason'), str) or not evidence['reason'].strip()
                or not isinstance(evidence.get('evidence_summary'), str) or not evidence['evidence_summary'].strip()):
            raise RuntimeError('invalid variant retention recovery decision')
    return selected


def _stale_gap_review_assets(read_asset):
    """Recover all activated targeted-review history, even after a new audit."""
    raw_policy = read_asset('casx/ft_policy.json')
    policy = _json_asset('casx/ft_policy.json', raw_policy) if raw_policy is not None else {}
    if not isinstance(policy, dict):
        raise RuntimeError('invalid stale gap review recovery policy')
    reference = policy.get('stale_gap_review_registry')
    if reference is None:
        return set()
    code_name = 'casx/scripts/ft_stale_gap_review.py'
    code = read_asset(code_name)
    if not code:
        raise RuntimeError('missing active stale gap review recovery code')
    try:
        ast.parse(code, filename=code_name)
    except (SyntaxError, ValueError, UnicodeError) as error:
        raise RuntimeError('invalid active stale gap review recovery code') from error
    prefix = r'_fill/stale_gap_review/[0-9]{8}T[0-9]{6}-[1-9][0-9]*-[0-9a-f]{8}'
    selected = set()

    def bound(ref, suffix):
        if not isinstance(ref, dict):
            raise RuntimeError('invalid stale gap review recovery reference')
        path, expected = ref.get('path'), ref.get('sha256')
        if (not isinstance(path, str) or not re.fullmatch(prefix + '/' + re.escape(suffix), path)
                or not isinstance(expected, str) or not re.fullmatch('[0-9a-f]{64}', expected)):
            raise RuntimeError('invalid stale gap review recovery reference')
        name = 'casx/' + path
        raw = read_asset(name)
        if raw is None or hashlib.sha256(raw).hexdigest() != expected:
            raise RuntimeError('missing or changed stale gap review recovery asset: ' + name)
        selected.add(name)
        return _json_asset(name, raw)

    index = bound(reference, 'index.json')
    if (not isinstance(index, dict) or index.get('schema') != 'ft.stale-gap-review-index.v1'
            or not isinstance(index.get('entries'), list) or not index['entries']):
        raise RuntimeError('invalid stale gap review recovery index')
    audit_name = 'casx/_fill/stale_audit.json'
    audit = _json_asset(audit_name, read_asset(audit_name))
    if not isinstance(audit, dict):
        raise RuntimeError('invalid active stale gap audit recovery state')
    selected.add(audit_name)
    transactions = set()
    proofs = {}
    for entry in index['entries']:
        if not isinstance(entry, dict):
            raise RuntimeError('invalid stale gap review recovery entry')
        transaction, task_id = entry.get('transaction'), entry.get('task_id')
        if (not isinstance(transaction, str) or not re.fullmatch(prefix, transaction)
                or transaction in transactions or type(task_id) is not int or task_id <= 0
                or transaction.split('/')[-1].split('-')[1] != str(task_id)):
            raise RuntimeError('invalid stale gap review recovery entry')
        transactions.add(transaction)
        before_ref, proof_ref = entry.get('before'), entry.get('proof')
        if (not isinstance(before_ref, dict) or not isinstance(proof_ref, dict)
                or before_ref.get('path') != transaction + '/state.before.json'
                or proof_ref.get('path') != transaction + '/proof.json'):
            raise RuntimeError('stale gap review recovery transaction mismatch')
        before = bound(before_ref, 'state.before.json')
        proof = bound(proof_ref, 'proof.json')
        proofs[proof_ref['path']] = (task_id, proof_ref['sha256'], before_ref['path'], before_ref['sha256'])
        if (not isinstance(before, dict) or not isinstance(proof, dict)
                or proof.get('schema') != 'ft.stale-gap-review.v1' or proof.get('task_id') != task_id
                or proof.get('before_sha256') != before_ref['sha256']
                or proof.get('original_audit_ts') != before.get('ts')
                or proof.get('source_complete') is not True or proof.get('destination_complete') is not True
                or proof.get('stability_verified') is not True
                or proof.get('state_closure') != 'resolved_after_real_transfer'
                or not isinstance(proof.get('proven_episodes'), list) or not proof['proven_episodes']
                or not isinstance(before.get('enabled_gap'), list)
                or len([row for row in before['enabled_gap'] if isinstance(row, dict)
                        and row.get('id') == task_id]) != 1):
            raise RuntimeError('invalid stale gap review recovery evidence')
    reviews = audit.get('targeted_gap_reviews', {})
    if not isinstance(reviews, dict):
        raise RuntimeError('invalid targeted gap audit recovery references')
    for task_key, review in reviews.items():
        if (not isinstance(review, dict) or review.get('status') != 'resolved_after_real_transfer'
                or not isinstance(task_key, str) or not task_key.isdigit()
                or proofs.get(review.get('proof')) != (int(task_key), review.get('proof_sha256'),
                                                       review.get('before'), review.get('before_sha256'))):
            raise RuntimeError('unbound targeted gap audit recovery reference')
    return selected


def metadata_backup_paths(project):
    """Select all identity decisions plus exact referenced history without size caps."""
    root = Path(project).resolve()
    def read_asset(name):
        _safe_name(name)
        if not name.startswith('casx/'):
            raise RuntimeError('unexpected metadata recovery asset')
        path = root / name.removeprefix('casx/')
        if any(p.is_symlink() for p in (path, *path.parents) if p != root.parent):
            raise RuntimeError('linked metadata recovery asset rejected')
        if not path.exists():
            return None
        if not path.is_file():
            raise RuntimeError('invalid metadata recovery asset: ' + name)
        return path.read_bytes()
    paths = set()
    for name in METADATA_FILES:
        raw = read_asset(name)
        if raw is not None:
            _json_asset(name, raw)
            paths.add(name)
    if METADATA_FILES[0] not in paths:
        raise RuntimeError('missing or empty required restore asset: ' + METADATA_FILES[0])
    paths.update(_metadata_migration_assets(read_asset))
    paths.update(_manual_metadata_assets(read_asset))
    paths.update(_variant_retention_assets(read_asset))
    paths.update(_stale_gap_review_assets(read_asset))
    return tuple(name.removeprefix('casx/') for name in sorted(paths))


LONGTERM_PREFIX = 'casx/_fill/longterm_metrics/'


def _validate_longterm_assets(names, read_asset):
    names = sorted(name for name in names if name.startswith(LONGTERM_PREFIX))
    if not names:
        return
    window_name = LONGTERM_PREFIX + 'window.json'
    window = _json_asset(window_name, read_asset(window_name))
    if (not isinstance(window, dict) or window.get('schema') != 1
            or window.get('timezone') != 'Asia/Shanghai'
            or not isinstance(window.get('started_at'), (float, int))
            or not isinstance(window.get('window_start'), (float, int))
            or not 0 < window['window_start'] - window['started_at'] <= 86400
            or not isinstance(window.get('thresholds'), dict)):
        raise RuntimeError('invalid longterm metrics observation window')
    for name in names:
        rel = name.removeprefix(LONGTERM_PREFIX)
        allowed = (rel in ('window.json', 'summary.json', 'runtime.json') or
                   re.fullmatch(r'daily/[0-9]{4}-[0-9]{2}-[0-9]{2}\.json', rel) or
                   re.fullmatch(r'events/[0-9]{4}-[0-9]{2}-[0-9]{2}/[0-9a-f]{64}\.json', rel) or
                   re.fullmatch(r'hourly/[0-9]{4}-[0-9]{2}-[0-9]{2}/[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}\.json', rel))
        data = _json_asset(name, read_asset(name))
        if not allowed or not isinstance(data, dict) or data.get('schema') != 1:
            raise RuntimeError('invalid longterm metrics recovery asset: ' + name)


def longterm_backup_paths(project):
    """All activated metrics history, without size limits or age pruning."""
    root = Path(project).resolve()
    ledger = root / '_fill/longterm_metrics'
    if not ledger.exists():
        return ()
    if ledger.is_symlink():
        raise RuntimeError('linked longterm metrics recovery directory rejected')
    names = []
    for path in ledger.rglob('*'):
        if path.is_symlink():
            raise RuntimeError('linked longterm metrics recovery asset rejected')
        if path.is_file() and not path.name.startswith('.'):
            names.append('casx/' + path.relative_to(root).as_posix())
    _validate_longterm_assets(names, lambda name: (root / name.removeprefix('casx/')).read_bytes()
                              if (root / name.removeprefix('casx/')).is_file() else None)
    return tuple(name.removeprefix('casx/') for name in sorted(names))


def _validate_asset_contents(assets, read_asset):
    for name in assets:
        if name.endswith('.json') and (name in REQUIRED_FILES or name in METADATA_FILES):
            _json_asset(name, read_asset(name))
    manifest = _json_asset('MANIFEST.json', read_asset('MANIFEST.json'))
    if not isinstance(manifest, dict) or manifest.get('includes_lucky') is not True:
        raise RuntimeError('configured Lucky recovery assets were not exported')
    overrides = _json_asset(METADATA_FILES[0], read_asset(METADATA_FILES[0]))
    if (not isinstance(overrides, dict) or overrides.get('schema') != 1
            or not isinstance(overrides.get('directories'), dict)):
        raise RuntimeError('invalid metadata identity overrides recovery schema')
    _validate_lucky(read_asset('lucky/lucky-conf.tar'))
    _metadata_migration_assets(read_asset)
    _manual_metadata_assets(read_asset)
    _variant_retention_assets(read_asset)
    _stale_gap_review_assets(read_asset)
    _validate_longterm_assets(assets, read_asset)


def seal_tar(tar_path):
    """Validate all required members, hash every regular asset, then append manifest.

    Called before encryption/publication/pruning, so a failed export cannot
    replace or evict a previous good archive. Required members cannot be links.
    """
    assets, python_sources = {}, {}
    with tarfile.open(tar_path, 'r:') as tar:
        seen = set()
        for item in tar:
            name = _safe_name(item.name)
            if name in seen:
                raise RuntimeError('duplicate restore archive entry: ' + name)
            seen.add(name)
            if item.issym() or item.islnk() or item.isdev() or item.isfifo():
                raise RuntimeError('unsupported linked/special restore asset: ' + name)
            if not item.isfile():
                continue
            if name == ASSET_MANIFEST:
                raise RuntimeError('restore manifest already present')
            with tar.extractfile(item) as f:
                raw = f.read()
                digest = hashlib.sha256(raw).hexdigest()
            if name.startswith('casx/scripts/') and name.endswith('.py'):
                python_sources[name] = raw
            assets[name] = {'bytes': item.size, 'sha256': digest}
        _validate_inventory(assets)
        _validate_dependencies(_python_dependencies(python_sources), assets)
        def read_asset(name):
            if name not in assets:
                return None
            with tar.extractfile(name) as handle:
                return handle.read()
        _validate_asset_contents(assets, read_asset)
    manifest = {'schema': SCHEMA, 'validator_version': VALIDATOR_VERSION,
                'required_files': list(REQUIRED_FILES), 'assets': assets,
                'asset_manifest_sha256': _inventory_digest(assets)}
    raw = json.dumps(manifest, ensure_ascii=False, sort_keys=True, indent=1).encode()
    with tarfile.open(tar_path, 'a:') as tar:
        item = tarfile.TarInfo(ASSET_MANIFEST)
        item.size, item.mode = len(raw), 0o600
        tar.addfile(item, io.BytesIO(raw))
    return manifest


def extract_archive(archive, destination):
    """Inspect all tar entries before extraction; never materialize links/devices."""
    root = Path(destination)
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    if any(root.iterdir()):
        raise RuntimeError('restore extraction requires an empty directory')
    with tarfile.open(archive, 'r:*') as tar:
        members, seen = tar.getmembers(), set()
        for item in members:
            name = _safe_name(item.name)
            if name in seen or not (item.isdir() or item.isfile()):
                raise RuntimeError('duplicate or unsupported restore archive entry: ' + name)
            seen.add(name)
        # All names are relative without traversal and only normal files/directories
        # are accepted. The destination was empty, so no symlink can be followed.
        tar.extractall(root, members=members)


def validate_tree(root, *, check_databases=True):
    root = Path(root)
    p = root / ASSET_MANIFEST
    if not p.is_file() or p.is_symlink():
        raise RuntimeError('missing required restore manifest: ' + ASSET_MANIFEST)
    contract = json.loads(p.read_text(encoding='utf-8'))
    if (contract.get('schema') != SCHEMA or contract.get('validator_version') != VALIDATOR_VERSION
            or contract.get('required_files') != list(REQUIRED_FILES)):
        raise RuntimeError('restore contract version or required asset list mismatch')
    assets = contract.get('assets')
    _validate_inventory(assets)
    if contract.get('asset_manifest_sha256') != _inventory_digest(assets):
        raise RuntimeError('restore asset inventory digest mismatch')
    actual = {}
    for fp in root.rglob('*'):
        if fp.is_symlink():
            raise RuntimeError('linked restore asset rejected')
        if fp.is_file() and fp != p:
            rel = fp.relative_to(root).as_posix()
            actual[rel] = {'bytes': fp.stat().st_size, 'sha256': hashlib.sha256(fp.read_bytes()).hexdigest()}
    if actual != assets:
        missing = sorted(set(assets) - set(actual))
        changed = sorted(k for k in assets.keys() & actual.keys() if assets[k] != actual[k])
        extra = sorted(set(actual) - set(assets))
        raise RuntimeError('restore assets differ: missing=%s changed=%s extra=%s' % (missing[:5], changed[:5], extra[:5]))
    _validate_asset_contents(assets, lambda name: (root / name).read_bytes() if name in assets else None)
    python_sources = {}
    for rel in assets:
        fp = root / rel
        if rel.startswith('casx/scripts/') and rel.endswith('.py'):
            python_sources[rel] = fp.read_bytes()
    _validate_dependencies(_python_dependencies(python_sources), assets)
    dbs = {}
    if check_databases:
        for rel, table in DB_CHECKS:
            con = sqlite3.connect('file:%s?mode=ro&immutable=1' % (root / rel), uri=True)
            try:
                integrity = con.execute('PRAGMA integrity_check').fetchone()[0]
                if integrity != 'ok':
                    raise RuntimeError('SQLite integrity failed: ' + rel)
                count = con.execute('SELECT COUNT(*) FROM ' + table).fetchone()[0] if table else None
                if table == 'tasks' and count < 10:
                    raise RuntimeError('CASX task database unexpectedly empty')
                dbs[rel] = {'integrity': integrity, 'count': count}
            finally:
                con.close()
    checked_assets = dict(assets)
    checked_assets[ASSET_MANIFEST] = {'bytes': p.stat().st_size, 'sha256': hashlib.sha256(p.read_bytes()).hexdigest()}
    return {'validator_version': VALIDATOR_VERSION, 'asset_manifest': checked_assets,
            'asset_manifest_sha256': _inventory_digest(checked_assets),
            'passed_checks': sorted(checked_assets), 'dbs': dbs,
            'extras': list(EXTRA_FILES) + ['lucky/lucky-conf.tar'], 'includes_lucky': True}


def valid_record(record):
    r = record if isinstance(record, dict) else {}
    assets, passed = r.get('asset_manifest'), r.get('passed_checks')
    try:
        verified = float(r.get('verified_at') or 0) > 0
        _validate_inventory(assets)
        dbs = r.get('dbs') or {}
        db_ok = all(isinstance(dbs.get(p), dict) and dbs[p].get('integrity') == 'ok' for p, _ in DB_CHECKS)
        db_ok = db_ok and dbs.get('casx/data/app.db', {}).get('count', 0) >= 10
        return bool(verified and db_ok and r.get('validator_version') == VALIDATOR_VERSION
                    and re.fullmatch('[0-9a-f]{64}', str(r.get('archive_sha256') or ''))
                    and r.get('includes_lucky') is True and ASSET_MANIFEST in assets
                    and isinstance(passed, list) and all(isinstance(p, str) for p in passed)
                    and set(passed) == set(assets) and r.get('asset_manifest_sha256') == _inventory_digest(assets))
    except (TypeError, ValueError, RuntimeError):
        return False


if __name__ == '__main__':
    ap = argparse.ArgumentParser(description='Offline restore asset validation; does not start services')
    ap.add_argument('root')
    ap.add_argument('--extract', metavar='ARCHIVE', help='safely extract archive into empty root before validation')
    args = ap.parse_args()
    if args.extract:
        extract_archive(args.extract, args.root)
    result = validate_tree(args.root)
    print(json.dumps({'validator_version': VALIDATOR_VERSION, 'assets': len(result['passed_checks']),
                      'dbs': len(result['dbs']), 'service_start_verified': False}))
