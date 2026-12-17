"""Offline prototype: stable logical media IDs and revocable playback credentials.

No HTTP listener, player URL rewrite or production authentication change. A future
adapter may resolve the returned relative path through the existing 302 gateway.
Secrets belong outside Git; callers own atomic registry persistence and access.
"""
import base64
import hashlib
import hmac
import json
from pathlib import PurePosixPath
import re
import time
import uuid


def safe_target(value):
    value = str(value)
    path = PurePosixPath(value)
    if (value.startswith('/') or '\\' in value or any(x in ('', '.', '..') for x in value.split('/'))
            or not path.parts or path.parts[0] not in ('电影', '电视剧', '动漫')):
        raise ValueError('target must stay in the published cinema tree')
    return value


def bind_object(registry, target, object_id=None):
    """Explicit rename preserves object_id; old path is retained as an alias."""
    target = safe_target(target)
    if registry.get('version', 1) != 1:
        raise ValueError('unsupported registry version')
    registry['version'] = 1
    objects = registry.setdefault('objects', {})
    if object_id is None:
        for oid, row in objects.items():
            if target == row.get('target') or target in row.get('aliases', []):
                return oid
        object_id = uuid.uuid4().hex
    if not re.fullmatch(r'[0-9a-f]{32}', str(object_id)):
        raise ValueError('invalid logical object id')
    for oid, row in objects.items():
        if oid != object_id and (target == row.get('target') or target in row.get('aliases', [])):
            raise ValueError('target already bound to another object')
    row = objects.setdefault(object_id, {'target': target, 'aliases': []})
    if row['target'] != target:
        row['aliases'] = sorted(set(row.get('aliases', [])) | {row['target']})
        row['target'] = target
    return object_id


def _b64(raw):
    return base64.urlsafe_b64encode(raw).rstrip(b'=').decode('ascii')


def issue_token(registry, secret, client_id, object_id='*', lifetime=30 * 86400, now=None):
    if len(secret) < 32:
        raise ValueError('a separate >=32-byte secret is required')
    if not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', client_id):
        raise ValueError('invalid client id')
    if object_id != '*' and object_id not in registry.get('objects', {}):
        raise ValueError('unknown logical object id')
    if not 0 < int(lifetime) <= 366 * 86400:
        raise ValueError('invalid token lifetime')
    client = registry.setdefault('clients', {}).setdefault(client_id, {'generation': 1, 'enabled': True})
    if not client.get('enabled'):
        raise ValueError('client revoked')
    payload = {'v': 1, 'aud': 'ft-playback', 'client': client_id, 'generation': client['generation'],
               'object': object_id, 'expires': int(time.time() if now is None else now) + int(lifetime)}
    data = _b64(json.dumps(payload, sort_keys=True, separators=(',', ':')).encode())
    return data + '.' + _b64(hmac.new(secret, data.encode('ascii'), hashlib.sha256).digest())


def revoke_client(registry, client_id):
    client = registry.setdefault('clients', {}).setdefault(client_id, {'generation': 0})
    client.update(generation=int(client['generation']) + 1, enabled=False)


def resolve_token(registry, secret, token, object_id, now=None):
    """Return an allowlisted logical target. Never return a signed CDN URL."""
    if len(secret) < 32 or len(str(token)) > 2048:
        raise ValueError('invalid credential')
    try:
        data, signature = token.split('.')
        expected = _b64(hmac.new(secret, data.encode('ascii'), hashlib.sha256).digest())
        if not hmac.compare_digest(signature, expected):
            raise ValueError('invalid credential')
        payload = json.loads(base64.urlsafe_b64decode(data + '=' * (-len(data) % 4)))
        client = registry.get('clients', {}).get(payload['client'], {})
        if (payload.get('v') != 1 or payload.get('aud') != 'ft-playback'
                or not client.get('enabled') or payload['generation'] != client.get('generation')
                or payload['expires'] <= int(time.time() if now is None else now)
                or payload['object'] not in ('*', object_id)):
            raise ValueError('invalid credential')
        return safe_target(registry['objects'][object_id]['target'])
    except (TypeError, KeyError, AttributeError, UnicodeError, json.JSONDecodeError) as error:
        raise ValueError('invalid credential') from error
