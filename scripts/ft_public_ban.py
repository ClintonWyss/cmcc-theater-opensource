#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ft_public_ban.py — 公网入口认证爆破与扫描自动封禁（2026-12-02 精确本机 /128 豁免 + 目录挂载原子写版）

读取容器 nginx `/var/log/nginx/public-audit.log`：
- IPv4 按单地址统计与封禁，公网 IPv6 按 /64 前缀聚合统计并封禁整段 `deny <prefix>/64;`，
  防止攻击者在同一 /64 内轮换后缀绕过限流与封禁。
- 动态读取本机当前活跃公网 IPv6 精确 /128 豁免（不使用宽泛前缀通配免封）。
- 在 10 分钟滑动窗口内触发 >=15 次 401/403、>=60 次 404 或 >=40 次 /dl/ 302 枚举扫描，
  自动原子写入 `nginx-public/public-deny.inc` 并 reload nginx（封禁 24 小时），推送 P0 个人飞书告警。
"""
import datetime
import fcntl
import ipaddress
import json
import os
import re
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from lib.ft_common import PROJ, atomic_write_json, send_feishu_notify  # noqa: E402
from lib.ft_safety import SharedLockBusy, acquire_shared_lock, shared_lock_path  # noqa: E402

CONTAINER = "cloud-auto-save-x"
AUDIT_LOG = "/var/log/nginx/public-audit.log"
HOST_AUDIT_LOG = os.path.join(PROJ, "logs", "nginx", "public-audit.log")
DENY_FILE = os.path.join(PROJ, "nginx-public", "public-deny.inc")
STATE_FILE = os.path.join(PROJ, "_fill", "public_ban_state.json")
LOCK_FILE = shared_lock_path("ft_public_ban.lock", create=False)
WINDOW_SEC = 600
BAN_THRESHOLD = 15
SCAN_404_THRESHOLD = 60
SCAN_DL302_THRESHOLD = 40
SCAN_429_THRESHOLD = 80
TAIL_MAX_BYTES = 4 * 1024 * 1024
BAN_TTL_SEC = 24 * 3600
LOG_LINE_RE = re.compile(r'^(\S+)\s+\S+\s+\S+\s+\[([^\]]+)\]\s+"([^"]*)"\s+(\d{3})\s+')
_LOCAL_V6_CACHE = {"ts": 0.0, "ips": frozenset()}


def normalize_ip(raw_ip):
    """校验并返回标准化单 IP 字符串；非法字符串返回 None 防 nginx 配置注入。"""
    s = str(raw_ip or "").strip()
    if not s or len(s) > 64:
        return None
    try:
        addr = ipaddress.ip_address(s)
    except ValueError:
        return None
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped:
        return str(addr.ipv4_mapped)
    return str(addr)


def _get_local_global_v6(cache_ttl=60.0):
    """动态读取本机当前活跃公网 IPv6 精确 /128 地址集合（避免宽泛后缀正则被同 ISP 攻击者利用）。"""
    now = time.monotonic()
    if now - _LOCAL_V6_CACHE["ts"] < cache_ttl and _LOCAL_V6_CACHE["ts"] > 0:
        return _LOCAL_V6_CACHE["ips"]
    found = set()
    try:
        p = subprocess.run(
            ["ip", "-6", "-o", "addr", "show", "scope", "global"],
            capture_output=True, text=True, timeout=5,
        )
        if p.returncode == 0:
            for ln in (p.stdout or "").splitlines():
                m = re.search(r"\binet6\s+([0-9a-fA-F:]+)/\d+", ln)
                if m:
                    norm = normalize_ip(m.group(1))
                    if norm:
                        found.add(norm)
    except Exception:
        pass
    res = frozenset(found)
    _LOCAL_V6_CACHE["ts"] = now
    _LOCAL_V6_CACHE["ips"] = res
    return res


def normalize_ban_key(raw_key):
    """将单 IP 或合法 CIDR 归一化为封禁键：IPv4 -> 单 IP，公网 IPv6 -> /64 CIDR。"""
    s = str(raw_key or "").strip()
    if not s or len(s) > 64:
        return None
    if "/" in s:
        try:
            net = ipaddress.ip_network(s, strict=False)
        except ValueError:
            return None
        if isinstance(net, ipaddress.IPv4Network) and net.prefixlen == 32:
            return str(net.network_address)
        if isinstance(net, ipaddress.IPv6Network) and net.prefixlen == 64:
            return str(net)
        return None
    norm = normalize_ip(s)
    if not norm:
        return None
    addr = ipaddress.ip_address(norm)
    if isinstance(addr, ipaddress.IPv6Address):
        return str(ipaddress.ip_network(f"{addr}/64", strict=False))
    return str(addr)


def is_exempt_ip(raw_ip, local_v6_ips=None):
    """RFC1918 / 回环 / 链路本地 / 本机精确公网 IPv6 /128 豁免。"""
    s = str(raw_ip or "").strip()
    local_set = _get_local_global_v6() if local_v6_ips is None else {
        n for n in (normalize_ip(x) for x in local_v6_ips) if n
    }
    if "/" in s:
        try:
            net = ipaddress.ip_network(s, strict=False)
            addr = net.network_address
        except ValueError:
            return True
        if isinstance(net, ipaddress.IPv6Network) and local_set:
            for lip in local_set:
                try:
                    if ipaddress.ip_address(lip) in net:
                        return True
                except ValueError:
                    pass
    else:
        norm = normalize_ip(s)
        if norm is None:
            return True
        if norm in local_set:
            return True
        addr = ipaddress.ip_address(norm)
    return bool(addr.is_private or addr.is_loopback or addr.is_link_local or addr.is_reserved or addr.is_multicast)


def parse_audit_line(line):
    m = LOG_LINE_RE.match(str(line or ""))
    if not m:
        return None
    ip_s = normalize_ip(m.group(1))
    if not ip_s:
        return None
    try:
        dt = datetime.datetime.strptime(m.group(2), "%d/%b/%Y:%H:%M:%S %z")
        ts = dt.timestamp()
    except ValueError:
        return None
    status = int(m.group(4))
    return {"ip": ip_s, "ts": ts, "status": status, "req": m.group(3)[:100]}


def evaluate_bans(
    lines,
    prev_bans,
    now=None,
    window_sec=WINDOW_SEC,
    threshold=BAN_THRESHOLD,
    scan_404_threshold=SCAN_404_THRESHOLD,
    scan_dl302_threshold=SCAN_DL302_THRESHOLD,
    scan_429_threshold=SCAN_429_THRESHOLD,
    ban_ttl=BAN_TTL_SEC,
    local_v6_ips=None,
):
    """纯函数：返回 (updated_bans, newly_banned, expired_ips)。"""
    now = time.time() if now is None else float(now)
    local_set = _get_local_global_v6() if local_v6_ips is None else frozenset(
        n for n in (normalize_ip(x) for x in local_v6_ips) if n
    )
    bans = {}
    expired = []
    for ip, rec in (prev_bans or {}).items():
        key = normalize_ban_key(ip)
        if not key or not isinstance(rec, dict):
            continue
        if float(rec.get("expires_at") or 0) <= now:
            expired.append(key)
            continue
        if is_exempt_ip(key, local_v6_ips=local_set):
            continue
        bans[key] = dict(rec)

    auth_hits = {}
    scan_hits = {}
    dl302_hits = {}
    rl429_hits = {}
    samples = {}
    cutoff = now - float(window_sec)
    for ln in (lines or []):
        parsed = parse_audit_line(ln)
        if not parsed:
            continue
        st_code = parsed["status"]
        if st_code not in (302, 401, 403, 404, 429):
            continue
        if parsed["ts"] < cutoff or parsed["ts"] > now + 300:
            continue
        raw_ip = parsed["ip"]
        if is_exempt_ip(raw_ip, local_v6_ips=local_set):
            continue
        key = normalize_ban_key(raw_ip)
        if not key or is_exempt_ip(key, local_v6_ips=local_set):
            continue
        if st_code in (401, 403):
            auth_hits[key] = auth_hits.get(key, 0) + 1
            samples[key] = parsed["req"]
        elif st_code == 404:
            scan_hits[key] = scan_hits.get(key, 0) + 1
            samples.setdefault(key, parsed["req"])
        elif st_code == 302 and "/dl/" in parsed["req"]:
            dl302_hits[key] = dl302_hits.get(key, 0) + 1
            samples.setdefault(key, parsed["req"])
        elif st_code == 429:
            rl429_hits[key] = rl429_hits.get(key, 0) + 1
            samples.setdefault(key, parsed["req"])

    newly_banned = []
    candidates = {}
    for key, cnt in auth_hits.items():
        if cnt >= int(threshold):
            candidates[key] = (cnt, "auth_brute")
    for key, cnt in scan_hits.items():
        if cnt >= int(scan_404_threshold) and key not in candidates:
            candidates[key] = (cnt, "path_scan_404")
    for key, cnt in dl302_hits.items():
        if cnt >= int(scan_dl302_threshold) and key not in candidates:
            candidates[key] = (cnt, "dl_scan_302")
    for key, cnt in rl429_hits.items():
        if cnt >= int(scan_429_threshold) and key not in candidates:
            candidates[key] = (cnt, "rate_limit_abuse")

    for key in sorted(candidates):
        cnt, reason = candidates[key]
        if key not in bans:
            newly_banned.append({"ip": key, "count": cnt, "reason": reason, "sample": samples.get(key, "")})
        bans[key] = {
            **bans.get(key, {}),  # preserve persisted notification occurrence metadata
            "banned_at": int(bans.get(key, {}).get("banned_at") or now),
            "expires_at": int(now + ban_ttl),
            "count": cnt,
            "reason": reason,
            "sample": samples.get(key, ""),
        }
    return bans, newly_banned, expired


def render_deny_conf(bans, local_v6_ips=None):
    local_set = _get_local_global_v6() if local_v6_ips is None else frozenset(
        n for n in (normalize_ip(x) for x in local_v6_ips) if n
    )
    lines = ["# auto-managed active IP deny list (nginx include)"]
    for ip in sorted(bans or {}):
        key = normalize_ban_key(ip)
        if key and not is_exempt_ip(key, local_v6_ips=local_set):
            lines.append(f"deny {key};")
    return "\n".join(lines) + "\n"


def write_deny_inplace(content, deny_file=DENY_FILE):
    # 目录挂载 nginx-public/ 下支持原子 os.replace，避免写入中断留半残配置
    os.makedirs(os.path.dirname(deny_file), exist_ok=True)
    tmp = f"{deny_file}.tmp.{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(content)
    try:
        os.chmod(tmp, 0o644)
    except OSError:
        pass
    os.replace(tmp, deny_file)


def _stat_audit_log():
    if os.path.isfile(HOST_AUDIT_LOG):
        try:
            st = os.stat(HOST_AUDIT_LOG)
            return f"{int(st.st_mtime)}:{st.st_size}"
        except OSError:
            pass
    p = subprocess.run(
        ["docker", "exec", CONTAINER, "stat", "-c", "%Y:%s", AUDIT_LOG],
        capture_output=True, text=True, timeout=10,
    )
    if p.returncode != 0:
        return None
    return (p.stdout or "").strip()


def read_tail_lines(path, max_lines=5000, max_bytes=TAIL_MAX_BYTES, chunk_size=65536):
    """逆向分块读取日志尾部，内存与耗时严格有界（防止 429 洪泛导致 OOM 或超时）。"""
    with open(path, "rb") as f:
        f.seek(0, os.SEEK_END)
        end_pos = f.tell()
        pos = end_pos
        min_pos = max(0, end_pos - int(max_bytes))
        chunks = []
        newlines = 0
        while pos > min_pos and newlines <= max_lines:
            step = min(chunk_size, pos - min_pos)
            pos -= step
            f.seek(pos)
            buf = f.read(step)
            chunks.append(buf)
            newlines += buf.count(b"\n")
    data = b"".join(reversed(chunks)).decode("utf-8", errors="replace")
    lines = data.splitlines()
    if pos > 0 and lines:
        lines = lines[1:]  # 丢弃从块中间截断的首行残片
    return lines[-max_lines:]


def _read_audit_lines():
    if os.path.isfile(HOST_AUDIT_LOG):
        try:
            out = []
            prev_log = HOST_AUDIT_LOG + ".prev"
            if os.path.isfile(prev_log):
                try:
                    if time.time() - os.path.getmtime(prev_log) <= WINDOW_SEC + 600:
                        out.extend(read_tail_lines(prev_log, max_lines=2500, max_bytes=TAIL_MAX_BYTES // 2))
                except OSError:
                    pass
            out.extend(read_tail_lines(HOST_AUDIT_LOG, max_lines=5000, max_bytes=TAIL_MAX_BYTES))
            return out[-5000:]
        except OSError:
            pass
    p = subprocess.run(
        ["docker", "exec", CONTAINER, "sh", "-c", f"tail -n 5000 {AUDIT_LOG} 2>/dev/null || true"],
        capture_output=True, text=True, timeout=15,
    )
    if p.returncode != 0:
        return None
    return (p.stdout or "").splitlines()


def _reload_nginx():
    t = subprocess.run(["docker", "exec", CONTAINER, "nginx", "-t"], capture_output=True, text=True, timeout=10)
    if t.returncode != 0:
        return False, (t.stderr or t.stdout or "")[:200]
    r = subprocess.run(["docker", "exec", CONTAINER, "nginx", "-s", "reload"], capture_output=True, text=True, timeout=10)
    return r.returncode == 0, (r.stderr or r.stdout or "")[:200]


from lib.ft_clients import retry_personal_notifications


def _save_personal_ban_state(state):
    from lib.ft_personal_outbox import durable_json
    durable_json(STATE_FILE, state, mode=0o640)


def _flush_personal_ban_notifications(state):
    pending = list(state.get('pending_notifications') or [])
    remaining = []
    for event in pending:
        try:
            queued = send_feishu_notify(event['text'], category='public_ban',
                                        event_key=event['event_key'], timeout=2)
        except Exception as exc:
            print('personal_outbox public_ban enqueue_exception=' + type(exc).__name__, file=sys.stderr)
            queued = False
        if not queued:
            remaining.append(event)
            print('personal_outbox public_ban pending_retained retry_on_next_run=true', file=sys.stderr)
    if remaining != pending:
        state['pending_notifications'] = remaining
        _save_personal_ban_state(state)


def _preserve_corrupt_personal_ban_state():
    """Copy, NEVER rename/unlink the original; failure never permits a reset."""
    backup = STATE_FILE + '.corrupt.' + str(time.time_ns()) + '.' + str(os.getpid())
    with open(STATE_FILE, 'rb') as source:
        fd = os.open(backup, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, 'wb') as target:
            while True:
                chunk = source.read(65536)
                if not chunk:
                    break
                target.write(chunk)
            target.flush()
            os.fsync(target.fileno())
    fd = os.open(os.path.dirname(os.path.abspath(STATE_FILE)),
                 os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _load_personal_ban_state(preserve_corrupt=True, allow_initialize=False):
    """Missing state fails closed by default, including after process restart.

    Offline bootstrap must explicitly opt in AND confirm a usable parent.
    Production run_once never opts in; restore lost state instead of resetting.

    Missing legacy fields are allowed; malformed existing fields are not.
    Originals stay in place, retaining notification identities for recovery.
    Logs contain fixed reasons and exception TYPES only, never exception text.
    """
    try:
        with open(STATE_FILE, encoding='utf-8') as source:
            state = json.load(source)
        if not isinstance(state, dict):
            raise ValueError('state_not_object')
        if 'bans' in state and (not isinstance(state['bans'], dict) or
                any(not isinstance(rec, dict) for rec in state['bans'].values())):
            raise ValueError('invalid_bans')
        if 'pending_notifications' in state:
            pending = state['pending_notifications']
            if not isinstance(pending, list) or any(
                not isinstance(event, dict) or
                not isinstance(event.get('event_key'), str) or not event['event_key'].strip() or
                not isinstance(event.get('text'), str) or not event['text'].strip()
                for event in pending
            ):
                raise ValueError('invalid_pending_notifications')
        return state
    except FileNotFoundError as exc:
        # A failed read is NOT evidence of first initialization (e.g. a
        # dangling symlink, transient/racing read error on an existing file).
        try:
            os.lstat(STATE_FILE)
        except FileNotFoundError:
            # Two ENOENTs also occur during mount/parent outages. They do not
            # prove first use, even if the directory recovers before saving.
            try:
                import stat
                parent_path = os.path.dirname(os.path.abspath(STATE_FILE))
                parent = os.stat(parent_path)
                if not stat.S_ISDIR(parent.st_mode):
                    raise NotADirectoryError('state_parent_not_directory')
                if not os.access(parent_path, os.R_OK | os.W_OK | os.X_OK):
                    raise PermissionError('state_parent_not_accessible')
            except Exception as parent_error:
                print('personal_outbox public_ban reason=state_parent_unavailable error_type=' +
                      type(parent_error).__name__ + ' action=abort original_preserved=true', file=sys.stderr)
                return None
            if allow_initialize:
                return {}  # explicit offline bootstrap only, never production default
            print('personal_outbox public_ban reason=state_missing_initialization_not_authorized '
                  'error_type=FileNotFoundError action=abort original_preserved=true', file=sys.stderr)
            return None
        except Exception as probe_error:
            print('personal_outbox public_ban reason=state_presence_unknown error_type=' +
                  type(probe_error).__name__ + ' action=abort original_preserved=true', file=sys.stderr)
            return None
        print('personal_outbox public_ban reason=state_read_failed error_type=' +
              type(exc).__name__ + ' action=abort original_preserved=true', file=sys.stderr)
        return None
    except Exception as exc:
        backup_status = 'not_attempted'
        if preserve_corrupt and isinstance(exc, (ValueError, UnicodeError)):
            try:
                _preserve_corrupt_personal_ban_state()
                backup_status = 'durable'
            except Exception as backup_error:
                backup_status = 'failed_' + type(backup_error).__name__
        print('personal_outbox public_ban reason=state_read_or_schema_failed error_type=' +
              type(exc).__name__ + ' action=abort original_preserved=true corrupt_backup=' +
              backup_status, file=sys.stderr)
        return None


def run_once(now=None, dry=False):
    now = time.time() if now is None else float(now)
    st = _load_personal_ban_state(preserve_corrupt=not dry)
    if st is None:
        return 2  # fail closed: no retry, event evaluation, identity generation or save

    if not dry:
        retry_personal_notifications(timeout=2)
        _flush_personal_ban_notifications(st)

    prev_bans = st.get("bans") if isinstance(st.get("bans"), dict) else {}
    has_expiring = any(float(rec.get("expires_at") or 0) <= now for rec in prev_bans.values() if isinstance(rec, dict))
    log_sig = _stat_audit_log()
    if log_sig and log_sig == st.get("last_log_sig") and not has_expiring:
        return 0

    lines = _read_audit_lines()
    if lines is None:
        return 0

    local_v6 = _get_local_global_v6()
    bans, newly_banned, expired = evaluate_bans(lines, prev_bans, now=now, local_v6_ips=local_v6)
    old_keys = sorted(prev_bans.keys())
    new_keys = sorted(bans.keys())
    changed = (old_keys != new_keys) or bool(newly_banned) or bool(expired)

    if dry:
        print(f"[dry] bans={len(bans)} new={len(newly_banned)} expired={len(expired)}")
        return 0

    if changed:
        new_conf = render_deny_conf(bans, local_v6_ips=local_v6)
        prev_conf = ""
        if os.path.exists(DENY_FILE):
            with open(DENY_FILE, encoding="utf-8") as f:
                prev_conf = f.read()
        write_deny_inplace(new_conf, DENY_FILE)
        ok, msg = _reload_nginx()
        if not ok:
            write_deny_inplace(prev_conf or "# auto-managed active IP deny list (nginx include)\n", DENY_FILE)
            _reload_nginx()
            print(f"ft_public_ban: nginx reload failed, rolled back: {msg}", file=sys.stderr)
            return 1

    st_out = {
        "updated_at": int(now),
        "last_log_sig": log_sig or st.get("last_log_sig") or "",
        "active_count": len(bans),
        "bans": bans,
        "pending_notifications": list(st.get("pending_notifications") or []),
    }
    if newly_banned:
        import hashlib
        import uuid
        occurrence_id = uuid.uuid4().hex
        for occurrence in newly_banned:
            bans[occurrence['ip']]['notification_occurrence_id'] = occurrence_id
        identity = json.dumps({'occurrence_id': occurrence_id, 'bans': newly_banned},
                              sort_keys=True, ensure_ascii=False)
        event_key = 'public-ban:v2:' + hashlib.sha256(identity.encode()).hexdigest()
        summary = "、".join(f"{x['ip']}({x['count']}次/{x.get('reason','auth')})" for x in newly_banned[:5])
        event = {'event_key': event_key, 'occurrence_id': occurrence_id,
                 'occurred_at': now,
                 'text': f"🚨 [P0] 公网入口检测到认证爆破/扫描，已自动封禁（24h）：{summary}"}
        for occurrence in newly_banned:
            bans[occurrence['ip']].update({
                'notification_occurrence_id': occurrence_id,
                'notification_occurred_at': now,
                'notification_event_key': event_key,
                'notification_intent': dict(event),
            })
        if not any(x['event_key'] == event_key for x in st_out['pending_notifications']):
            st_out['pending_notifications'].append(event)
    # Ban state and notification intent commit together. Queue failures NEVER
    # roll back the security ban; unchanged-log runs still retry the same key.
    _save_personal_ban_state(st_out)
    _flush_personal_ban_notifications(st_out)
    return 0



def main():
    dry = "--dry" in sys.argv
    lock_cm = acquire_shared_lock("ft_public_ban.lock", timeout=0)
    try:
        lock_cm.__enter__()
    except (SharedLockBusy, OSError):
        return 0
    try:
        return run_once(dry=dry)
    finally:
        lock_cm.__exit__(None, None, None)


if __name__ == "__main__":
    sys.exit(main())
