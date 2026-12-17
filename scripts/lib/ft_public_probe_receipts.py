"""Optional, bounded evidence for exact local anonymous DAV audit rows.

No address or request is stored, only complete-line SHA256, one occurrence and
timestamps. Missing or invalid evidence never grants an audit exemption.
"""
import contextlib
import datetime
import fcntl
import hashlib
import ipaddress
import json
import math
import os
from pathlib import Path
import re
import stat
import tempfile
import time

RECEIPT_NAME = 'public_probe_receipts.json'
MAX_BYTES = 256 * 1024
MAX_RECEIPTS = 1024
MAX_LOG_BYTES = 512 * 1024
MAX_AGE = 48 * 3600
MAX_CALL_SECONDS = 30
_ROW = re.compile(
    r'(?P<ip>\S+) - - \[(?P<date>[^\]]+)\] '
    r'"HEAD /dav/? HTTP/(?:1\.[01]|2(?:\.0)?)" 401 \d+ "-" '
    r'"curl/\d+(?:\.\d+){1,2}"(?: "(?P<forwarded>[^"\s]+)")? *\Z'
)


def _line(line):
    return str(line).rstrip('\r\n')


def _global_v6(value):
    try:
        ip = ipaddress.ip_address(value)
        return str(ip) if (isinstance(ip, ipaddress.IPv6Address) and ip.is_global
                           and not ip.is_multicast and ip.ipv4_mapped is None) else None
    except (ValueError, TypeError):
        return None


def parse_probe_row(line):
    raw = _line(line)
    match = _ROW.fullmatch(raw) if len(raw) <= 2048 else None
    if not match:
        return None
    ip = _global_v6(match['ip'])
    if ip is None:
        return None
    # Historical nginx formats also log one forwarded-address field. It is
    # evidence only when absent, a dash, or the same exact normalized /128;
    # an arbitrary value/list must never broaden the anonymous probe shape.
    forwarded = match['forwarded']
    if forwarded not in (None, '-') and _global_v6(forwarded) != ip:
        return None
    try:
        at = int(datetime.datetime.strptime(match['date'], '%d/%b/%Y:%H:%M:%S %z').timestamp())
    except ValueError:
        return None
    return ip, at, hashlib.sha256(raw.encode('utf-8')).hexdigest()


def _safe_fd(fd):
    info = os.fstat(fd)
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1):
        raise ValueError('unsafe receipt file')
    return info


@contextlib.contextmanager
def _lock(path, write):
    parent = path.parent.lstat()
    if (not stat.S_ISDIR(parent.st_mode) or parent.st_uid != os.getuid()
            or parent.st_mode & 0o022):
        raise ValueError('unsafe receipt directory')
    flags = (os.O_RDWR if write else os.O_RDONLY) | getattr(os, 'O_NOFOLLOW', 0)
    created = False
    if write:
        try:
            fd = os.open(str(path) + '.lock', flags | os.O_CREAT | os.O_EXCL, 0o600)
            created = True
        except FileExistsError:
            fd = os.open(str(path) + '.lock', flags)
    else:
        fd = os.open(str(path) + '.lock', flags)
    try:
        # Some NAS shared directories override the requested creation mode.
        # Only our atomically created empty file may be secured this way;
        # existing unsafe state is still rejected rather than repaired.
        if created:
            os.fchmod(fd, 0o600)
        _safe_fd(fd)
        deadline = time.monotonic() + (1.0 if write else 0.0)
        while True:
            try:
                fcntl.flock(fd, (fcntl.LOCK_EX if write else fcntl.LOCK_SH) | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.01)
        yield
    finally:
        os.close(fd)


def _object(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError('duplicate receipt key')
        value[key] = item
    return value


def _read(path, now):
    fd = os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0))
    try:
        if _safe_fd(fd).st_size > MAX_BYTES:
            raise ValueError('receipt ledger too large')
        with os.fdopen(fd, 'rb', closefd=False) as stream:
            raw = stream.read(MAX_BYTES + 1)
    finally:
        os.close(fd)
    if len(raw) > MAX_BYTES:
        raise ValueError('receipt ledger too large')
    value = json.loads(raw, object_pairs_hook=_object)
    if (not isinstance(value, dict) or set(value) != {'schema', 'receipts'}
            or type(value['schema']) is not int or value['schema'] != 1
            or not isinstance(value['receipts'], list) or len(value['receipts']) > MAX_RECEIPTS):
        raise ValueError('invalid receipt ledger')
    seen = set()
    for item in value['receipts']:
        if (not isinstance(item, dict) or set(item) != {'sha256', 'count', 'log_at', 'recorded_at'}
                or not isinstance(item['sha256'], str) or not re.fullmatch('[0-9a-f]{64}', item['sha256'])
                or item['sha256'] in seen or type(item['count']) is not int or item['count'] != 1
                or any(type(item[k]) is not int or item[k] <= 0 for k in ('log_at', 'recorded_at'))
                or item['log_at'] > now + 2 or item['recorded_at'] > now + 2
                or item['log_at'] > item['recorded_at'] + 2):
            raise ValueError('invalid receipt entry')
        seen.add(item['sha256'])
    return value['receipts']


def receipt_budget(proj, now=None):
    """Read-only per-audit occurrence allowance; every error returns no credit."""
    path = Path(proj) / '_fill' / RECEIPT_NAME
    try:
        now = time.time() if now is None else float(now)
        if not math.isfinite(now):
            return {}
        with _lock(path, False):
            entries = _read(path, now)
        return {item['sha256']: [item['count'], item['log_at']] for item in entries
                if 0 <= now - item['log_at'] <= MAX_AGE
                and 0 <= now - item['recorded_at'] <= MAX_AGE}
    except (OSError, ValueError, TypeError, OverflowError):
        return {}


def consume_receipt(line, budget):
    parsed = parse_probe_row(line)
    if parsed is None:
        return False
    _, at, digest = parsed
    item = budget.get(digest)
    if item is None or item[0] <= 0 or item[1] != at:
        return False
    item[0] -= 1
    return True


def _audit_rows(proj):
    path = Path(proj) / 'logs/nginx/public-audit.log'
    rows = []
    for source in (Path(str(path) + '.prev'), path):
        try:
            fd = os.open(source, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0))
        except FileNotFoundError:
            continue
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                raise ValueError('invalid audit source')
            with os.fdopen(fd, 'rb', closefd=False) as stream:
                if info.st_size > MAX_LOG_BYTES:
                    stream.seek(info.st_size - MAX_LOG_BYTES)
                    stream.readline()
                rows.extend(stream.read(MAX_LOG_BYTES + 1).decode('utf-8').splitlines())
        finally:
            os.close(fd)
    return rows


def record_probe_receipt(proj, local_ip, started_at, ended_at, now=None):
    """Record one unambiguous successful call; never infer old address trust."""
    try:
        now = time.time() if now is None else float(now)
        started_at, ended_at = float(started_at), float(ended_at)
        ip = _global_v6(local_ip)
        if (ip is None or not all(math.isfinite(t) for t in (now, started_at, ended_at))
                or not 0 <= ended_at - started_at <= MAX_CALL_SECONDS
                or abs(now - ended_at) > 5):
            return False
        matches = []
        for line in _audit_rows(proj):
            parsed = parse_probe_row(line)
            if (parsed and parsed[0] == ip
                    and started_at - 1 <= parsed[1] <= ended_at + 1):
                matches.append(parsed)
        # Ambiguous/duplicate rows cannot establish which one this call caused.
        if len(matches) != 1:
            return False
        _, at, digest = matches[0]
        path = Path(proj) / '_fill' / RECEIPT_NAME
        with _lock(path, True):
            try:
                entries = _read(path, now)
            except FileNotFoundError:
                entries = []
            entries = [item for item in entries if 0 <= now - item['log_at'] <= MAX_AGE
                       and 0 <= now - item['recorded_at'] <= MAX_AGE]
            if any(item['sha256'] == digest for item in entries):
                return True  # Repeated/concurrent capture must not add credit.
            if len(entries) >= MAX_RECEIPTS:
                return False
            entries.append({'sha256': digest, 'count': 1, 'log_at': at, 'recorded_at': int(now)})
            raw = (json.dumps({'schema': 1, 'receipts': entries}, sort_keys=True) + '\n').encode()
            if len(raw) > MAX_BYTES:
                return False
            fd, temporary = tempfile.mkstemp(prefix='.public-probe-', dir=path.parent)
            try:
                with os.fdopen(fd, 'wb') as stream:
                    os.fchmod(stream.fileno(), 0o600)
                    _safe_fd(stream.fileno())
                    stream.write(raw)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temporary, path)
            finally:
                if os.path.exists(temporary):
                    os.unlink(temporary)
        return True
    except (OSError, ValueError, TypeError, OverflowError):
        return False
