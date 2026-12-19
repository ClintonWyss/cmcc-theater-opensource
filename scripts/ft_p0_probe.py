#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Bounded core availability checks with durable per-item failure state.

NAS schedules core checks every five minutes and real CDN bytes every ten
minutes. Failed playback is always rechecked until it actually recovers.
IPv6 failures require three observations; other checks get one local retry.
The 120-second collection deadline records a separate timeout failure before
notification; the outer job must allow 150 seconds for persistence/queueing.
Authenticated WebDAV tests use one actual client-visible STRM object. Without
its 0600 credential file, the report explicitly records a coverage gap.
"""
import argparse
import base64
import contextlib
import datetime
import hashlib
import ipaddress
import json
import os
import re
import signal
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from lib.ft_common import PROJ, STRM_DIR, atomic_write_json, ep_of, send_feishu_notify  # noqa: E402
from lib.ft_env import casx_api_url as _env_casx_api_url, webdav_url as _env_webdav_url  # noqa: E402
from lib.ft_guards import record_api139
from lib.ft_episode_identity import episode_key, episode_present
from lib.ft_naming import season_of  # noqa: E402
from lib.ft_safety import KNOWN_RESTRICTED_HASHES, _cloud_destination, _is_media_magic  # noqa: E402
from lib.ft_public_probe_receipts import record_probe_receipt  # noqa: E402

STATE_FILE = os.path.join(PROJ, "_fill", "p0_probe_state.json")
WEBDAV_AUTH_FILE = os.path.join(PROJ, ".webdav_probe_auth")
CONTENT_AUDIT_FILE = os.path.join(PROJ, "_fill", "content_audit.json")
P0_RESTRICTED_CANDIDATES_FILE = os.path.join(PROJ, "_fill", "p0_probe_restricted_candidates.json")
ROTATING_RESTRICTED_MAX_FALLBACKS = 4
PLIST_FILE = os.path.join(PROJ, "placeholder_list.json")
RECHECK_DELAY_SEC = 20
IPV6_RECHECK_DELAY_SEC = 45  # 覆盖宽带 IPv6 前缀刷新/DDNS 生效窗口 (~90-135s)
PLAYBACK_302_INTERVAL_SEC = 600  # 每 10 分钟做 1 次正片 302→CDN Range 206 探活 (~144/天)
PERSISTENT_REMIND_SEC = 3 * 3600
PROBE_BUDGET_SEC = 135  # cron ft_job timeout must leave a persistence reserve: use 150s.
IPV6_FAILURE_ATTEMPTS = 3
WEBDAV_MEDIA_PREFIX = os.environ.get("FT_WEBDAV_MEDIA_PREFIX", "/dav/")
_DEADLINE = None
_DNS_PINS = {}
_DRY_RUN = False
CST = datetime.timezone(datetime.timedelta(hours=8))


class ProbeDeadlineExceeded(TimeoutError):
    pass


def _timeout(limit):
    remaining = limit if _DEADLINE is None else min(limit, _DEADLINE - time.monotonic())
    if remaining <= 0:
        raise ProbeDeadlineExceeded("probe_budget_exhausted")
    return max(0.001, remaining)


@contextlib.contextmanager
def _probe_deadline(seconds):
    """Bound all collection, including DNS/recheck sleep; persistence runs afterwards."""
    global _DEADLINE
    old_deadline = _DEADLINE
    started = time.monotonic()
    _DEADLINE = started + max(0.001, float(seconds))
    armed = threading.current_thread() is threading.main_thread() and hasattr(signal, "setitimer")
    if armed:
        old_handler = signal.getsignal(signal.SIGALRM)
        def expired(signum, frame):
            raise ProbeDeadlineExceeded("probe_budget_exhausted")
        signal.signal(signal.SIGALRM, expired)
        old_timer = signal.setitimer(signal.ITIMER_REAL, max(0.001, float(seconds)))
    try:
        yield
    finally:
        if armed:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, old_handler)
            if old_timer[0] > 0:
                signal.setitimer(signal.ITIMER_REAL, max(0.001, old_timer[0] - (time.monotonic() - started)), old_timer[1])
        _DEADLINE = old_deadline


from lib.ft_env import (
    casx_origin as _env_casx_origin,
    dav_domain as _env_dav_domain,
    mv_domain as _env_mv_domain,
    public_dav_base as _env_public_dav_base,
    public_mv_base as _env_public_mv_base,
    public_port as _env_public_port,
    webdav_url as _env_webdav_url,
)


def _pin_for(host, supplied=None):
    if isinstance(supplied, dict) and host in supplied:
        return supplied[host]
    # Backwards compatible scalar pin is valid for mv only, never for dav.
    if isinstance(supplied, str) and host == _env_mv_domain():
        return supplied
    if host not in _DNS_PINS:
        _DNS_PINS[host] = _resolve_pinned_ipv6(host)
    return _DNS_PINS[host]


def _cst_str(ts=None):
    t = time.time() if ts is None else float(ts)
    return datetime.datetime.fromtimestamp(t, CST).strftime("%Y-%m-%d %H:%M:%S")


def _real_ipv6(s):
    try:
        ip = ipaddress.ip_address((s or "").strip().strip("[]"))
        return str(ip) if isinstance(ip, ipaddress.IPv6Address) and ip.is_global and not ip.is_multicast and ip.ipv4_mapped is None else None
    except ValueError:
        return None


def _resolve_pinned_ipv6(host=None):
    host = host or _env_mv_domain()
    """解析公开 AAAA 并与本机活跃全局 IPv6 对齐（与 platform_checks #36 口径一致）。"""
    local_v6 = set()
    try:
        out = subprocess.check_output(["ip", "-6", "-o", "addr", "show", "scope", "global"], text=True, timeout=_timeout(4))
        for ln in out.splitlines():
            parts = ln.split()
            if "inet6" in parts:
                ip = _real_ipv6(parts[parts.index("inet6") + 1].split("/")[0])
                if ip:
                    local_v6.add(ip)
    except ProbeDeadlineExceeded:
        raise
    except Exception:
        return None
    if not local_v6:
        return None
    for doh in (
        f"https://dns.alidns.com/resolve?name={host}&type=AAAA",
        f"https://doh.pub/dns-query?name={host}&type=AAAA",
    ):
        try:
            req = urllib.request.Request(doh, headers={"Accept": "application/dns-json"})
            with urllib.request.urlopen(req, timeout=_timeout(4)) as resp:
                data = json.loads(resp.read().decode("utf-8", "replace"))
            if data.get("Status") == 0:
                for ans in (data.get("Answer") or []):
                    if ans.get("type") == 28:
                        ip = _real_ipv6(ans.get("data", ""))
                        if ip and ip in local_v6:
                            return ip
        except ProbeDeadlineExceeded:
            raise
        except Exception:
            continue
    return None


def check_casx_api():
    try:
        with urllib.request.urlopen(urllib.request.Request(_env_casx_api_url() + "/health"), timeout=_timeout(5)) as r:
            body = json.loads(r.read().decode("utf-8", "replace"))
        db_ok = bool(body.get("db_connected") if "db_connected" in body else body.get("db"))
        ok = (r.status == 200 and str(body.get("status") or "").lower() == "ok" and db_ok)
        return ok, f"status={body.get('status')} db={db_ok}"
    except ProbeDeadlineExceeded:
        raise
    except Exception as e:
        return False, f"{type(e).__name__}: {str(e)[:80]}"


def check_webdav():
    # 1) ft-webdav /ping + /api/public/settings (验证进程与 SQLite 正常)
    dav_base = _env_webdav_url()
    try:
        with urllib.request.urlopen(urllib.request.Request(dav_base + "/ping"), timeout=_timeout(5)) as r:
            b = r.read(64).decode("utf-8", "replace").strip()
            if r.status != 200 or b != "pong":
                return False, f"ft-webdav /ping HTTP {r.status} {b[:30]}"
    except ProbeDeadlineExceeded:
        raise
    except Exception as e:
        return False, f"ft-webdav /ping {type(e).__name__}: {str(e)[:60]}"
    try:
        with urllib.request.urlopen(urllib.request.Request(dav_base + "/api/public/settings"), timeout=_timeout(5)) as r:
            j = json.loads(r.read().decode("utf-8", "replace"))
            if r.status != 200 or j.get("code") != 200:
                return False, f"ft-webdav settings code={j.get('code')}"
    except ProbeDeadlineExceeded:
        raise
    except Exception as e:
        return False, f"ft-webdav settings {type(e).__name__}: {str(e)[:60]}"

    # 2) nginx -> ft-webdav /dav/ 网关鉴权门控 (未认证必须返 401)
    gw_code = 0
    try:
        req = urllib.request.Request(
            _env_casx_origin() + "/dav/",
            method="HEAD",
            headers={"Host": _env_dav_domain(), "X-Forwarded-Proto": "https"},
        )
        with urllib.request.urlopen(req, timeout=_timeout(5)) as r:
            gw_code = r.status
    except urllib.error.HTTPError as he:
        gw_code = he.code
    except ProbeDeadlineExceeded:
        raise
    except Exception as e:
        return False, f"nginx /dav/ {type(e).__name__}: {str(e)[:60]}"
    if gw_code != 401:
        return False, f"nginx /dav/ expected 401 got HTTP {gw_code}"

    # The gateway exposes the actual STRM tree. Test one player-visible file,
    # not only the DAV root; missing credentials are a coverage gap, not outage.
    if not os.path.isfile(WEBDAV_AUTH_FILE):
        return True, "ping=pong settings=200 gw=/dav/(401); coverage_gap=auth_not_configured"
    try:
        if stat.S_IMODE(os.stat(WEBDAV_AUTH_FILE).st_mode) != 0o600:
            return True, "ping=pong settings=200 gw=/dav/(401); coverage_gap=auth_file_requires_0600"
        cred = Path(WEBDAV_AUTH_FILE).read_text(encoding="utf-8").strip()
        if ":" not in cred or not all(cred.split(":", 1)):
            return True, "ping=pong settings=200 gw=/dav/(401); coverage_gap=auth_file_invalid"
        rel, media_url = _pick_sample_real_strm()
        if not rel:
            return True, "ping=pong settings=200 gw=/dav/(401); coverage_gap=no_media_sample"
        path = WEBDAV_MEDIA_PREFIX.rstrip("/") + "/" + urllib.parse.quote(rel, safe="/")
        target = _env_casx_origin() + path
        tok = base64.b64encode(cred.encode("utf-8")).decode("ascii")
        headers = {"Host": _env_dav_domain(), "X-Forwarded-Proto": "https", "Authorization": f"Basic {tok}"}
        req = urllib.request.Request(target, method="PROPFIND", headers=dict(headers, Depth="0"))
        with urllib.request.urlopen(req, timeout=_timeout(6)) as response:
            xml = response.read(65537)
            if response.status != 207 or len(xml) > 65536:
                return False, "auth media PROPFIND invalid_response"
        tree = ET.fromstring(xml)
        if not any(" 200 " in (node.text or "") for node in tree.findall(".//{DAV:}status")):
            return False, "auth media PROPFIND no_successful_properties"
        req = urllib.request.Request(target, headers=dict(headers, Range="bytes=0-65535"))
        with urllib.request.urlopen(req, timeout=_timeout(6)) as response:
            body = response.read(65537)
            if response.status not in (200, 206) or len(body) > 65536:
                return False, "auth media GET invalid_range"
        if body.decode("utf-8", "replace").strip() != media_url:
            return False, "auth media GET content_mismatch"
        return True, "ping=pong settings=200 gw=/dav/(401) auth-media-PROPFIND=207 Range-GET=ok"
    except ProbeDeadlineExceeded:
        raise
    except urllib.error.HTTPError as error:
        return False, f"auth media HTTP {error.code}"
    except Exception as error:
        return False, f"auth media {type(error).__name__}"


def check_ipv6_tls(v6_pin=None):
    mv_host = _env_mv_domain()
    dav_host = _env_dav_domain()
    pub_port = _env_public_port()
    targets = [
        (mv_host, _env_public_mv_base() + "/_unaired_notice.mp4", "206", ["--range", "0-0", "--max-filesize", "4096"]),
        (dav_host, _env_public_dav_base() + "/dav/", "401", ["-I"]),
    ]
    details = []
    for host, url, want_code, extra in targets:
        pin = _pin_for(host, v6_pin)
        if pin is None:
            return False, f"{host} public_AAAA_not_active_local_ipv6"
        timeout = _timeout(8)
        args = [
            "curl", "-6", "--noproxy", "*", "-sS", "--connect-timeout", str(min(4, timeout)), "--max-time", str(timeout),
            *extra, "-o", "/dev/null", "-w", "%{http_code} %{ssl_verify_result} %{remote_ip} %{local_ip}",
            "--resolve", f"{host}:{pub_port}:[{pin}]",
        ]
        started_at = time.time()
        try:
            res = subprocess.run(args + [url], capture_output=True, text=True, timeout=_timeout(timeout + 1))
        except ProbeDeadlineExceeded:
            raise
        except Exception as error:
            return False, f"{host} {type(error).__name__}"
        ended_at = time.time()
        fields = res.stdout.split()
        peer = _real_ipv6(fields[2]) if len(fields) in (3, 4) else None
        if not (res.returncode == 0 and len(fields) in (3, 4) and fields[0] == want_code and fields[1] == "0" and peer == pin):
            # curl stderr may include URLs; only bounded structural evidence is logged.
            return False, f"{host} rc={res.returncode} code={fields[0] if fields else 'none'} TLS_or_peer_invalid"
        if host.startswith('dav.') and not _DRY_RUN:
            recorded = len(fields) == 4 and record_probe_receipt(PROJ, fields[3], started_at, ended_at)
            if not recorded:
                details.append('self-audit-receipt=unavailable')
        details.append(f"{host}={want_code}")
    return True, "per-host-public-AAAA " + "+".join(details) + " TLS=ok"


def _pick_sample_real_strm(strm_dir=STRM_DIR, rotation_slot=None, identity_cache=None):
    """挑选 1 个非占位且未登记屏蔽的真实正片 .strm URL 用于 302→CDN 探活。"""
    restricted = set()
    try:
        if os.path.isfile(CONTENT_AUDIT_FILE):
            ca = json.loads(Path(CONTENT_AUDIT_FILE).read_text(encoding="utf-8"))
            restricted = set((ca.get("findings") or {}).keys())
    except Exception:
        pass
    try:
        if os.path.isfile(P0_RESTRICTED_CANDIDATES_FILE):
            rc_data = json.loads(Path(P0_RESTRICTED_CANDIDATES_FILE).read_text(encoding="utf-8"))
            items = rc_data.get("items") if isinstance(rc_data, dict) else None
            if isinstance(items, dict):
                restricted.update(items.keys())
    except Exception:
        pass
    decls = set()
    try:
        if os.path.isfile(PLIST_FILE):
            pl = json.loads(Path(PLIST_FILE).read_text(encoding="utf-8"))
            for it in (pl.get("items") or []):
                d = os.path.normpath(str(it.get("dir") or ""))
                for e in (it.get("eps") or []):
                    try:
                        decls.add((d, season_of(str(it.get("template") or ""), d), int(e)))
                    except (TypeError, ValueError):
                        pass
    except Exception:
        pass

    root = Path(strm_dir)
    if not root.is_dir():
        return None, None
    candidates = []
    directory_identities = identity_cache if identity_cache is not None else {}
    for cat in ("电影", "电视剧", "动漫"):
        cdir = root / cat
        if not cdir.is_dir():
            continue
        for p in sorted(cdir.rglob("*.strm")):
            rel = str(p.relative_to(root))
            if rel in restricted:
                continue
            key = episode_key(p.name, str(p.parent))
            parent = os.path.normpath(str(p.parent))
            if parent not in directory_identities:
                pairs = {(s, e) for d, s, e in decls if d == parent}
                seasons = {season_of(f.name, str(p.parent)) for f in p.parent.glob("*.strm")} if pairs else set()
                directory_identities[parent] = pairs, seasons
            pairs, seasons = directory_identities[parent]
            if key is not None and episode_present(key[0], key[1], pairs, seasons):
                continue
            candidates.append((cat, rel, p))
    if rotation_slot is not None and candidates:
        slot = int(rotation_slot)
        mode = slot % 5
        if mode < 3:
            category = ("电影", "电视剧", "动漫")[mode]
            selected = [c for c in candidates if c[0] == category]
        elif mode == 3:
            selected = sorted(candidates, key=lambda c: c[2].stat().st_mtime, reverse=True)[:30]
        else:
            prefixes = ()
            try:
                with contextlib.closing(sqlite3.connect(f"file:{PROJ}/data/app.db?mode=ro", uri=True, timeout=2)) as db:
                    prefixes = tuple(str(r[0]).strip("/").removeprefix("家庭影院/") + "/"
                                     for r in db.execute("SELECT DISTINCT savepath FROM tasks WHERE enabled=1") if r[0])
            except (sqlite3.Error, OSError):
                pass
            selected = [c for c in candidates if prefixes and c[1].startswith(prefixes)]
        selected = selected or candidates
        at = (slot // 5) % len(selected)
        candidates = selected[at:] + selected[:at]
    for _, rel, p in candidates:
        try:
            u = p.read_text(encoding="utf-8").strip()
        except OSError:
            continue
        if u.startswith(_env_public_mv_base() + "/dl/"):
            return rel, u
    return None, None


def _curl_media(url, pin, body_path, headers_path, range_end=65535):
    timeout = _timeout(15)
    args = [
        "curl", "-6", "-L", "--max-redirs", "3", "--noproxy", "*", "-sS",
        "--proto", "=https", "--proto-redir", "=https",
        "--connect-timeout", str(min(5, timeout)), "--max-time", str(timeout),
        "--range", f"0-{range_end}", "--max-filesize", str(range_end + 1),
        "--dump-header", str(headers_path), "-o", str(body_path),
        "-w", "%{http_code} %{ssl_verify_result} %{num_redirects} %{size_download} %{url_effective}",
    ]
    if pin:
        args += ["--resolve", f"{_env_mv_domain()}:{_env_public_port()}:[{pin}]"]
    return subprocess.run(args + [url], capture_output=True, text=True, timeout=_timeout(timeout + 1))


def _media_headers(path):
    blocks = re.split(r"\r?\n\r?\n", Path(path).read_text(encoding="iso-8859-1"))
    chain, final = [], {}
    for block in blocks:
        if not block.startswith("HTTP/"):
            continue
        fields = {}
        for line in block.splitlines()[1:]:
            if ":" in line:
                key, value = line.split(":", 1)
                fields[key.lower().strip()] = value.strip()
        chain.append(fields)
        final = fields
    return chain, final


def _record_restricted_candidate(rel):
    if _DRY_RUN or not rel:
        return
    try:
        data = {}
        if os.path.isfile(P0_RESTRICTED_CANDIDATES_FILE):
            raw = json.loads(Path(P0_RESTRICTED_CANDIDATES_FILE).read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                data = raw
        items = data.get("items") if isinstance(data.get("items"), dict) else {}
        now_ts = time.time()
        items[rel] = {
            "recorded_at": now_ts,
            "recorded_at_cst": _cst_str(now_ts),
            "reason": "302 cloud_restricted_fingerprint",
        }
        if len(items) > 500:
            kept = sorted(items.items(), key=lambda kv: float((kv[1] or {}).get("recorded_at") or 0), reverse=True)[:500]
            items = dict(kept)
        atomic_write_json(
            P0_RESTRICTED_CANDIDATES_FILE,
            {"schema": 1, "updated_at": now_ts, "updated_at_cst": _cst_str(now_ts), "items": items},
        )
    except Exception:
        pass


def check_playback_302(v6_pin=None, strm_dir=STRM_DIR):
    # Keep the stable sentinel, and cover one new/active/category object per hour.
    # Each run still uses bounded Range requests; no NAS video proxy is introduced.
    # If sentinel passes but an unaudited rotating object returns 139 cloud_restricted_fingerprint,
    # record the candidate path for content_audit and re-verify playback path via next rotating slot
    # instead of raising a false P0 infrastructure outage. Real outages and sentinel failures still fail P0.
    identity_cache = {}
    sentinel = _pick_sample_real_strm(strm_dir=strm_dir, identity_cache=identity_cache)
    s_rel, s_url = sentinel
    s_ok, s_detail = _check_playback_sample(s_rel, s_url, v6_pin)
    if not s_ok:
        return False, s_detail
    details = [s_detail]

    base_slot = int(time.time() // 3600)
    tried_rels = {s_rel} if s_rel else set()
    recorded_restricted = []
    rotating_ok = False
    for offset in range(ROTATING_RESTRICTED_MAX_FALLBACKS + 1):
        rotating = _pick_sample_real_strm(
            strm_dir=strm_dir,
            rotation_slot=base_slot + offset,
            identity_cache=identity_cache,
        )
        r_rel, r_url = rotating
        if not r_rel or r_rel in tried_rels:
            if offset == 0:
                rotating_ok = True
                break
            continue
        tried_rels.add(r_rel)
        r_ok, r_detail = _check_playback_sample(r_rel, r_url, v6_pin)
        if r_ok:
            details.append(r_detail)
            rotating_ok = True
            break
        if r_detail == "302 cloud_restricted_fingerprint":
            _record_restricted_candidate(r_rel)
            recorded_restricted.append(r_rel[:60])
            continue
        return False, r_detail

    if not rotating_ok and recorded_restricted:
        return False, "302 cloud_restricted_fingerprint"
    if recorded_restricted:
        details.append("rotating_restricted_recorded=" + ",".join(recorded_restricted))
    return True, "; ".join(details)


def _check_playback_sample(rel, url, v6_pin=None):
    if not url:
        return False, "no_sample_strm"
    pin = _pin_for(_env_mv_domain(), v6_pin)
    if pin is None:
        return False, "mv public_AAAA_not_active_local_ipv6"
    try:
        with tempfile.TemporaryDirectory(prefix="ft-p0-media-") as td:
            body_path, headers_path = Path(td, "body"), Path(td, "headers")
            res = _curl_media(url, pin, body_path, headers_path)
            if not _DRY_RUN:
                record_api139("dl302_probe", 1)
            fields = res.stdout.split(maxsplit=4)
            if res.returncode != 0 or len(fields) != 5:
                return False, f"302 request_failed rc={res.returncode}"
            code, tls, redirects, size, effective = fields
            if not (code == "206" and tls == "0" and int(redirects) >= 1 and _cloud_destination(effective)):
                return False, "302 final_destination_or_status_invalid"
            chain, headers = _media_headers(headers_path)
            if any(urllib.parse.urlsplit(row.get("location", "")).path.endswith("/_unaired_notice.mp4") for row in chain):
                return False, "302 local_unaired_notice"
            match = re.fullmatch(r"bytes 0-(\d+)/(\d+)", headers.get("content-range", ""), re.I)
            if not match:
                return False, "302 missing_or_invalid_content_range"
            total = int(match.group(2))
            ctype = headers.get("content-type", "").lower()
            if ctype.startswith(("text/", "image/", "application/json", "application/xml", "application/msword", "application/vnd.openxmlformats")):
                return False, "302 non_media_response"
            body = body_path.read_bytes()
            if total <= 524288:
                # Known restriction responses are tiny replacement objects; read
                # the bounded full object only in this exceptional branch.
                if len(body) < total:
                    res = _curl_media(url, pin, body_path, headers_path, range_end=524287)
                    if res.returncode != 0:
                        return False, "302 small_object_fingerprint_failed"
                    body = body_path.read_bytes()
                if hashlib.sha256(body).hexdigest() in KNOWN_RESTRICTED_HASHES:
                    return False, "302 cloud_restricted_fingerprint"
                return False, "302 small_replacement_object"
            if len(body) != 65536 or int(float(size)) != 65536 or int(match.group(1)) != 65535:
                return False, "302 truncated_range"
            if not _is_media_magic(body):
                return False, "302 unrecognized_container; evidence=network_only"
            return True, f"302->verified-CDN 206 container-header (65536B, {rel[:40]}; decode/identity=unverified)"
    except ProbeDeadlineExceeded:
        raise
    except Exception as error:
        return False, f"302 probe {type(error).__name__}"


def _load_state():
    try:
        if os.path.isfile(STATE_FILE):
            with open(STATE_FILE, encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
    except Exception:
        pass
    return {}


def run_probe(with_302=False, recheck_delay=RECHECK_DELAY_SEC, dry=False, budget=PROBE_BUDGET_SEC):
    global _DNS_PINS, _DRY_RUN
    _DNS_PINS, _DRY_RUN = {}, dry
    now = time.time()
    prev = _load_state()
    last_302_at = float(prev.get("last_302_at") or 0)
    prior_checks = prev.get("checks") if isinstance(prev.get("checks"), dict) else {}
    prior_failed = set(prev.get("failed") or []) | {k for k, v in prior_checks.items() if isinstance(v, dict) and v.get("ok") is False}
    do_302 = bool(with_302 or "playback_302" in prior_failed or now - last_302_at >= PLAYBACK_302_INTERVAL_SEC)
    runners = {"casx_api": check_casx_api, "ft_webdav": check_webdav, "ipv6_tls": check_ipv6_tls}
    if do_302:
        runners["playback_302"] = check_playback_302
    # Keep skipped checks, especially a prior failure. Skipped never means OK.
    results = {k: dict(v, sampled_this_run=False) for k, v in prior_checks.items()
               if k != "probe_budget" and isinstance(v, dict)}
    attempts = {}
    confirmed = set()
    playback_started_at = last_302_at
    complete = False

    def run_one(key):
        nonlocal playback_started_at
        if key == "playback_302" and key not in attempts:
            playback_started_at = now  # scheduling uses start, not completion
        _timeout(PROBE_BUDGET_SEC)
        attempts[key] = attempts.get(key, 0) + 1
        # An interrupted first attempt must not inherit an old success or hide
        # the skipped check behind the aggregate budget event on the next run.
        results[key] = {"ok": False, "detail": "check_interrupted_before_result", "checked_at": time.time(),
                        "sampled_this_run": True, "attempts": attempts[key]}
        ok, detail = runners[key]()
        _timeout(PROBE_BUDGET_SEC)
        results[key] = {"ok": bool(ok), "detail": str(detail), "checked_at": time.time(),
                        "sampled_this_run": True, "attempts": attempts[key]}
        needed = IPV6_FAILURE_ATTEMPTS if key == "ipv6_tls" else 2
        if not ok and attempts[key] >= needed:
            confirmed.add(key)

    try:
        with _probe_deadline(budget):
            for key in runners:
                run_one(key)
            if recheck_delay > 0:
                while True:
                    retry = [key for key in runners if not results[key]["ok"]
                             and attempts.get(key, 0) < (IPV6_FAILURE_ATTEMPTS if key == "ipv6_tls" else 2)]
                    if not retry:
                        break
                    step_delay = float(IPV6_RECHECK_DELAY_SEC) if (recheck_delay >= RECHECK_DELAY_SEC and retry == ["ipv6_tls"]) else float(recheck_delay)
                    time.sleep(min(step_delay, _timeout(step_delay)))
                    # Re-read public DNS independently on a failed IPv6 attempt.
                    if "ipv6_tls" in retry or "playback_302" in retry:
                        _DNS_PINS = {}
                    for key in retry:
                        run_one(key)
            complete = True
    except ProbeDeadlineExceeded:
        results["probe_budget"] = {"ok": False, "detail": "collection_deadline_exceeded; not all checks confirmed",
                                   "checked_at": time.time(), "sampled_this_run": True, "attempts": 1}
        confirmed.add("probe_budget")

    ts_done = time.time()
    ts_cst = _cst_str(ts_done)
    failed = sorted(k for k, v in results.items() if not v.get("ok"))
    all_ok = not failed and complete
    sig = "|".join(failed) if failed else "ok"
    alerting = bool(prev.get("alerting"))
    notified_sig = str(prev.get("notified_sig") or (prev.get("sig") if alerting else "ok") or "ok")
    last_alert_at = float(prev.get("last_alert_at") or 0)
    coverage_gaps = [f"{k}:{v['detail'].split('coverage_gap=', 1)[1]}" for k, v in results.items()
                     if "coverage_gap=" in str(v.get("detail") or "")]
    pending = None
    if confirmed:
        persistent_due = alerting and ts_done - last_alert_at >= PERSISTENT_REMIND_SEC
        if not alerting or notified_sig != sig or persistent_due:
            lines = [f"- `{key}`：{results[key]['detail']}" for key in failed]
            title = "🔁 [P0] 核心播放/入口快速探活持续异常" if persistent_due and notified_sig == sig else "🚨 [P0] 核心播放/入口快速探活告警"
            confirmation = "采集超时已单独记为故障，部分检查未完成确认" if "probe_budget" in confirmed else "失败项已原地复测确认；IPv6 连续 3 次失败才确认"
            pending = {"kind": "failure", "sig": sig,
                       "text": f"{title}\n采集时间：{ts_cst} (CST)\n" + "\n".join(lines) + f"\n（{confirmation}）"}
    elif all_ok and alerting:
        pending = {"kind": "recovery", "sig": "ok",
                   "text": f"✅ [P0] 核心播放/入口快速探活已恢复正常\n采集时间：{ts_cst} (CST)\n通过项：{', '.join(sorted(results))}"}
    state_out = {"checked_at": ts_done, "checked_at_cst": ts_cst, "started_at": now,
                 "collection_complete": complete, "ok": all_ok, "sig": sig, "failed": failed,
                 "confirmed_failed": sorted(confirmed), "checks": results, "coverage_gaps": coverage_gaps,
                 "last_302_at": playback_started_at, "alerting": alerting,
                 "notified_sig": notified_sig, "last_alert_at": last_alert_at,
                 "notification_pending": pending}
    if not dry:
        # Persist failure before queueing: a slow/unavailable outbox cannot erase
        # collection evidence. A queue failure is retried next run using notified_sig.
        atomic_write_json(STATE_FILE, state_out)
        if pending and send_feishu_notify(pending["text"], category="p0_probe", timeout=5):
            state_out.update(alerting=pending["kind"] == "failure", notified_sig=pending["sig"], notification_pending=None)
            if pending["kind"] == "failure":
                state_out["last_alert_at"] = ts_done
            atomic_write_json(STATE_FILE, state_out)
    summary = " | ".join(f"{key}={'OK' if value['ok'] else 'FAIL'}({value['detail']})" for key, value in results.items())
    print(f"[{ts_cst}] p0_probe {'OK' if all_ok else 'FAIL'}: {summary}")
    return 0 if all_ok else 1


def main():
    ap = argparse.ArgumentParser(description="5-10m lightweight P0 core availability probe")
    ap.add_argument("--with-302", action="store_true", help="强制执行 1 次真实正片 302->CDN Range 206 探活")
    ap.add_argument("--no-recheck", action="store_true", help="跳过失败时 20s 原地复测（调试/单测用）")
    ap.add_argument("--dry", action="store_true", help="只输出不写状态不发通知")
    args = ap.parse_args()
    return run_probe(
        with_302=args.with_302,
        recheck_delay=0 if args.no_recheck else RECHECK_DELAY_SEC,
        dry=args.dry,
    )


if __name__ == "__main__":
    sys.exit(main())
