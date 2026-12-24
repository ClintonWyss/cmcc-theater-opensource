#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ft_clients.py — CASX/OpenList 客户端、139 全局熔断器、死链缓存、热备池与通知队列。

由 `lib.ft_common` 拆出的运行时 I/O 与客户端领域模块，
`lib.ft_common` 保持 100% 向后兼容重导出。
"""
import base64
import datetime
import fcntl
import hashlib
import ipaddress
import json
import os
import re
import sqlite3
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

from lib.ft_env import (
    base_dir as _env_base_dir,
    casx_api_url as _env_casx_api_url,
    openlist_dir as _env_openlist_dir,
    openlist_url as _env_openlist_url,
)
from lib.ft_safety import acquire_shared_lock, serial_api_request, shared_lock_path
from lib.ft_guards import classify_api139, record_api139
from lib.ft_naming import core_name, is_4k_source

PROJ = _env_base_dir()
_PRODUCTION_NOTIFY_ROOT = PROJ

CASX_BASE = _env_casx_api_url()
OL_BASE = _env_openlist_url()
TOKEN_FILE = os.path.join(PROJ, ".session_token")
PW_FILE = os.path.join(PROJ, ".admin_pw")
OL_TOKEN_FILE = os.path.join(PROJ, ".openlist_token")
OL_PW_FILE = os.path.join(_env_openlist_dir(), ".admin-password")
DB_PATH = os.path.join(PROJ, "data", "app.db")
STRM_DIR = os.path.join(PROJ, "strm")
DEAD_SHARE_FILE = os.path.join(PROJ, "_fill", "dead_shares_cache.json")
STANDBY_FILE = os.path.join(PROJ, "_fill", "standby_sources.json")
TMDB_CACHE_FILE = os.path.join(PROJ, "_fill", "tmdb_meta_cache.json")
CB139_FILE = "/tmp/ft_139_circuit_breaker.json"
OUTBOX_LOCK_FILE = shared_lock_path("ft_outbox.lock", create=False)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def _open_no_redirect(req, timeout):
    opener = urllib.request.build_opener(_NoRedirect, urllib.request.ProxyHandler({}))
    return opener.open(req, timeout=timeout)


def _is_internal_service_host(host):
    h = str(host or "").strip().lower().rstrip(".")
    if not h:
        return False
    if h in ("localhost", "host.docker.internal"):
        return True
    try:
        ip = ipaddress.ip_address(h)
    except ValueError:
        if "." not in h and re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", h):
            return True
        return h.endswith((".local", ".internal", ".lan"))
    if ip.is_loopback:
        return True
    if ip.is_link_local or ip.is_unspecified or ip.is_multicast or ip.is_reserved:
        return False
    return bool(ip.is_private)


def _validate_service_base(base, service_name):
    s = str(base or "").strip()
    if not s or any(ch.isspace() or ord(ch) < 32 for ch in s) or "\\" in s:
        raise ValueError(f"invalid_{service_name}_base_url")
    try:
        p = urllib.parse.urlsplit(s)
    except ValueError as exc:
        raise ValueError(f"invalid_{service_name}_base_url") from exc
    if p.scheme not in ("http", "https") or not p.hostname:
        raise ValueError(f"invalid_{service_name}_base_url_scheme")
    if p.username is not None or p.password is not None:
        raise ValueError(f"invalid_{service_name}_base_url_userinfo")
    try:
        _ = p.port
    except ValueError as exc:
        raise ValueError(f"invalid_{service_name}_base_url_port") from exc
    if p.fragment:
        raise ValueError(f"invalid_{service_name}_base_url_fragment")
    if not _is_internal_service_host(p.hostname):
        raise ValueError(f"untrusted_{service_name}_base_host")
    return s


def atomic_write_json(path, obj, mode=0o640):
    path = os.fspath(path)
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    # Each concurrent writer needs its own file, including threads in one PID.
    fd, tmp = tempfile.mkstemp(prefix=os.path.basename(path) + ".tmp.", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            os.fchmod(f.fileno(), mode)
            json.dump(obj, f, ensure_ascii=False, indent=1)
        os.replace(tmp, path)
    finally:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass


def decode_139_token_expiry(auth_str, now_ts=None):
    """解析移动云盘 Basic Authorization 中的签名到期时间戳与脱敏账号标识（绝不暴露明文手机号或令牌）。"""
    s = (auth_str or "").strip()
    if not s:
        return {"valid": False, "reason": "empty"}
    if s.lower().startswith("basic "):
        s = s[6:].strip()
    try:
        pad = "=" * ((4 - len(s) % 4) % 4)
        dec = base64.b64decode(s + pad).decode("utf-8", "ignore")
        parts = dec.split("|")
        head = parts[0].split(":") if parts else []
        raw_acct = head[1] if len(head) > 1 else ""
        acct_masked = (
            raw_acct[:3] + "****" + raw_acct[-4:]
            if len(raw_acct) >= 7
            else ("***" if raw_acct else "")
        )
        acct_hash = hashlib.sha256(raw_acct.encode("utf-8")).hexdigest()[:12] if raw_acct else ""
        exp_ms = None
        for p in parts[1:]:
            if p.isdigit() and len(p) == 13:
                exp_ms = int(p)
                break
        if not exp_ms:
            return {"valid": False, "reason": "no_timestamp", "acct_masked": acct_masked, "acct_hash": acct_hash}
        now = float(now_ts if now_ts is not None else time.time())
        exp_sec = exp_ms / 1000.0
        cst = datetime.timezone(datetime.timedelta(hours=8))
        dt_cst = datetime.datetime.fromtimestamp(exp_sec, cst)
        return {
            "valid": True,
            "client": head[0] if head else "",
            "acct_masked": acct_masked,
            "acct_hash": acct_hash,
            "exp_ms": exp_ms,
            "exp_sec": exp_sec,
            "exp_cst": dt_cst.strftime("%Y-%m-%d %H:%M:%S"),
            "exp_short": dt_cst.strftime("%m-%d %H:%M"),
            "days_left": round((exp_sec - now) / 86400.0, 2),
        }
    except Exception as e:
        return {"valid": False, "reason": type(e).__name__}


def send_feishu_notify(text, category="manual", timeout=90, event_key=None):
    """Personal NAS outbox only. True=durably queued, NOT Feishu-delivered.

    Failures retain a durable retry record whenever storage is writable.
    Callers should provide a stable business event_key; legacy payloads coalesce.
    """
    dest_root = os.path.realpath(PROJ)
    if dest_root == os.path.realpath(_PRODUCTION_NOTIFY_ROOT):
        deployed_module = os.path.join(dest_root, "scripts", "lib", "ft_clients.py")
        if os.path.realpath(__file__) != os.path.realpath(deployed_module):
            import logging
            logging.getLogger('personal_nas_outbox').error('personal_outbox reason=non_deployed_writer_denied')
            return False
    from lib.ft_personal_outbox import enqueue
    return enqueue(PROJ, text, category, timeout, event_key, OUTBOX_LOCK_FILE)


def retry_personal_notifications(timeout=2):
    """Local disk retry only, invoked by the existing public-ban runtime."""
    dest_root = os.path.realpath(PROJ)
    if (dest_root == os.path.realpath(_PRODUCTION_NOTIFY_ROOT) and
            os.path.realpath(__file__) != os.path.join(dest_root, 'scripts/lib/ft_clients.py')):
        return {'queued': 0, 'deferred': 1, 'unknown': 0, 'invalid': 0}
    from lib.ft_personal_outbox import retry
    return retry(PROJ, timeout=timeout, lock_path=OUTBOX_LOCK_FILE)


# ==============================================================================
# 4. 139 全局 9596 限流熔断器 & 动态观影时段节拍
# ==============================================================================
class CircuitBreaker139:
    """跨进程共享 139 云盘接口 9596 限流熔断器。"""
    WINDOW_SEC = 600
    TRIP_THRESHOLD = 2
    COOLDOWN_SEC = 2700  # 触发熔断后全局退避 45 分钟

    def __init__(self, state_file=CB139_FILE):
        self.state_file = os.fspath(state_file)

    def _load(self):
        try:
            with open(self.state_file, encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {"hits": [], "open_until": 0, "last_reason": "", "trip_count": 0}

    def is_open(self):
        st = self._load()
        return time.time() < float(st.get("open_until") or 0)

    def remaining_sec(self):
        st = self._load()
        return max(0, int(float(st.get("open_until") or 0) - time.time()))

    def inspect_and_record(self, payload_or_text, context=""):
        txt = payload_or_text if isinstance(payload_or_text, str) else json.dumps(payload_or_text, ensure_ascii=False)
        if not txt:
            return False
        if any(k in txt for k in ('"9596"', "code=9596", "resultCode\":\"9596", "访问过于频繁", "请求过于频繁")):
            os.makedirs(os.path.dirname(os.path.abspath(self.state_file)), exist_ok=True)
            # Lock a stable, separate inode: the JSON inode changes on replace.
            # An independent open per call also serializes threads in one PID.
            with open(self.state_file + ".lock", "a+") as lock:
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
                try:
                    now = time.time()
                    st = self._load()
                    hits = [h for h in (st.get("hits") or []) if now - h < self.WINDOW_SEC]
                    hits.append(now)
                    st["hits"] = hits[-20:]
                    st["last_reason"] = f"{context}: {txt[:120]}"
                    if len(hits) >= self.TRIP_THRESHOLD:
                        st["open_until"] = max(float(st.get("open_until") or 0), now + self.COOLDOWN_SEC)
                        st["trip_count"] = int(st.get("trip_count") or 0) + 1
                    atomic_write_json(self.state_file, st, mode=0o644)
                finally:
                    fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
            return True
        return False

    def status_summary(self):
        st = self._load()
        now = time.time()
        rem = max(0, int(float(st.get("open_until") or 0) - now))
        recent = len([h for h in (st.get("hits") or []) if now - h < self.WINDOW_SEC])
        return {
            "is_open": rem > 0,
            "remaining_sec": rem,
            "recent_9596_hits": recent,
            "trip_count": int(st.get("trip_count") or 0),
            "last_reason": st.get("last_reason") or "",
        }


def schedule_tier(now=None):
    """根据家庭真实观影与平台发片规律划分时段：
    - sleep  : 01:30 ~ 06:20（深夜几乎零发片，暂停高频轮询省 139 配额）
    - golden : 10:00 ~ 13:00 及 17:30 ~ 23:00（国漫/热剧集中更新与晚间黄金观影档，全速探测）
    - normal : 其余日间时段
    """
    dt = now or datetime.datetime.now()
    hm = dt.hour * 60 + dt.minute
    if 90 <= hm < 380:
        return "sleep"
    if (600 <= hm <= 780) or (1050 <= hm <= 1380):
        return "golden"
    return "normal"


# ==============================================================================
# 5. CASX / OpenList 客户端、死链缓存、预验备胎源池与 TMDB 助手
# ==============================================================================
class CasxClient:
    """带锁复用 .session_token + 401 自动续期 + 9596 自动上报熔断器的 CASX API 客户端。"""

    def __init__(self, base=CASX_BASE, token_file=TOKEN_FILE, pw_file=PW_FILE):
        base = _validate_service_base(base, "casx")
        self.base = base.rstrip("/")
        if not self.base.endswith("/api"):
            self.base += "/api"
        self.token_file = token_file
        self.pw_file = pw_file
        self._token = self._read_cached()
        self.cb = CircuitBreaker139()

    def _read_cached(self):
        try:
            with open(self.token_file, encoding="utf-8") as f:
                return f.read().strip()
        except OSError:
            return ""

    def login(self, prev_bad_token=""):
        with acquire_shared_lock("casx_token_refresh.lock", blocking=True):
            cur = self._read_cached()
            if cur and cur != prev_bad_token:
                self._token = cur
                return cur
            with open(self.pw_file, encoding="utf-8") as f:
                pw = f.read().strip()
            body = urllib.parse.urlencode({"username": "admin", "password": pw}).encode()
            req = urllib.request.Request(
                self.base + "/auth/login",
                data=body,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                method="POST",
            )
            with _open_no_redirect(req, timeout=45) as resp:
                payload = json.loads(resp.read().decode())
            tok = payload.get("access_token") or (payload.get("data") or {}).get("access_token")
            if not tok:
                raise RuntimeError("CASX login returned empty access_token")
            tmp = f"{self.token_file}.tmp.{os.getpid()}"
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(tok)
            os.chmod(tmp, 0o600)
            os.replace(tmp, self.token_file)
            self._token = tok
            return tok

    @serial_api_request
    def request(self, method, path, data=None, timeout=180, _retry=True):
        if not path.startswith("/"):
            path = "/" + path
        if path.startswith("/api/"):
            path = path[4:]
        if path.startswith("//") or "://" in path or any(ord(ch) < 32 for ch in path):
            raise ValueError("invalid_casx_api_path")
        if not self._token:
            self.login()
        used_tok = self._token
        if _retry:
            _k139, _n139 = classify_api139("casx", method, path, data)
            record_api139(_k139, _n139)
        body = json.dumps(data).encode() if data is not None else None
        headers = {"Authorization": "Bearer " + used_tok}
        if body is not None:
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(self.base + path, data=body, headers=headers, method=method)
        try:
            with _open_no_redirect(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", "replace")
                parsed = json.loads(raw) if raw else {}
                if "/share/preview" in path or "/run" in path:
                    self.cb.inspect_and_record(raw, context=path)
                return resp.status, parsed
        except urllib.error.HTTPError as e:
            if e.code == 401 and _retry:
                self.login(prev_bad_token=used_tok)
                return self.request(method, path, data=data, timeout=timeout, _retry=False)
            err_body = e.read().decode("utf-8", "replace")[:400]
            if "/share/preview" in path or "/run" in path:
                self.cb.inspect_and_record(err_body, context=path)
            return e.code, err_body
        except Exception as e:
            return -1, f"{type(e).__name__}: {str(e)[:200]}"

    def get_json(self, path, timeout=180):
        st, data = self.request("GET", path, timeout=timeout)
        if st != 200:
            raise RuntimeError(f"GET {path} -> {st}: {str(data)[:160]}")
        return data

    def post_json(self, path, payload=None, timeout=180):
        st, data = self.request("POST", path, data=(payload if payload is not None else {}), timeout=timeout)
        if not (200 <= st < 300):
            raise RuntimeError(f"POST {path} -> {st}: {str(data)[:160]}")
        return data


class OpenListClient:
    """带本地缓存与 401 自动重登的 OpenList 客户端。"""

    def __init__(self, base=OL_BASE, token_file=OL_TOKEN_FILE, pw_file=OL_PW_FILE):
        self.base = _validate_service_base(base, "openlist").rstrip("/")
        self.token_file = token_file
        self.pw_file = pw_file
        self._login_lock = threading.Lock()
        self._token = self._read_cached()

    def _read_cached(self):
        try:
            with open(self.token_file, encoding="utf-8") as f:
                return f.read().strip()
        except OSError:
            return ""

    def login(self, prev_bad_token=""):
        with self._login_lock:
            if prev_bad_token and self._token and self._token != prev_bad_token:
                return self._token
            cached = self._read_cached()
            if prev_bad_token and cached and cached != prev_bad_token:
                self._token = cached
                return cached
            with open(self.pw_file, encoding="utf-8") as f:
                pw = f.read().strip()
            req = urllib.request.Request(
                self.base + "/api/auth/login",
                data=json.dumps({"username": "admin", "password": pw}).encode(),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with _open_no_redirect(req, timeout=45) as resp:
                tok = json.loads(resp.read().decode())["data"]["token"]
            tmp = f"{self.token_file}.tmp.{os.getpid()}.{threading.get_ident()}"
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(tok)
            os.chmod(tmp, 0o600)
            os.replace(tmp, self.token_file)
            self._token = tok
            return tok

    @serial_api_request
    def request(self, method, path, payload=None, timeout=120, _retry=True):
        if not path.startswith("/") or path.startswith("//") or "://" in path or any(ord(ch) < 32 for ch in path):
            raise ValueError("invalid_openlist_api_path")
        if not self._token:
            self.login()
        used_tok = self._token
        if _retry:
            _k139, _n139 = classify_api139("openlist", method, path, payload)
            record_api139(_k139, _n139)
        body = json.dumps(payload).encode() if payload is not None else None
        headers = {"Content-Type": "application/json", "Authorization": used_tok}
        req = urllib.request.Request(self.base + path, data=body, headers=headers, method=method)
        try:
            with _open_no_redirect(req, timeout=timeout) as resp:
                d = json.loads(resp.read().decode())
                if d.get("code") == 401 and _retry:
                    self.login(prev_bad_token=used_tok)
                    return self.request(method, path, payload=payload, timeout=timeout, _retry=False)
                return d
        except urllib.error.HTTPError as e:
            if e.code == 401 and _retry:
                self.login(prev_bad_token=used_tok)
                return self.request(method, path, payload=payload, timeout=timeout, _retry=False)
            raise

    def fs_list(self, path, page=1, per_page=500, refresh=False, password="", timeout=120):
        return self.request(
            "POST",
            "/api/fs/list",
            payload={"path": path, "password": password, "page": page, "per_page": per_page, "refresh": bool(refresh)},
            timeout=timeout,
        )

    def fs_remove(self, dir_path, names, timeout=120):
        return self.request("POST", "/api/fs/remove", payload={"dir": dir_path, "names": list(names)}, timeout=timeout)

    def fs_move(self, src_dir, dst_dir, names, timeout=120):
        return self.request(
            "POST", "/api/fs/move", payload={"src_dir": src_dir, "dst_dir": dst_dir, "names": list(names)}, timeout=timeout
        )

    def fs_rename(self, path, new_name, timeout=120):
        return self.request("POST", "/api/fs/rename", payload={"path": path, "name": new_name}, timeout=timeout)


_RAW_139_URL_RE = re.compile(
    r"(?:https?://)?(?:yun\.139\.com/(?:shareweb/#/w/i/|link/w/i/)|caiyun\.139\.com/[mw]/i/?[?]?)([A-Za-z0-9_-]+)(?:[?&][^\s\"'<>)]*)?",
    re.I,
)


def extract_share_id(url):
    if not url:
        return ""
    m = re.search(r"(?:/(?:link/)?w/i/|caiyun\.139\.com/[mw]/i/?[?]?)([A-Za-z0-9_-]+)", str(url), re.I)
    if m:
        return m.group(1)
    return str(url).rstrip("/").rsplit("/", 1)[-1].split("?")[0].split("&")[0]


def normalize_139_share_url(url, context_text="", password=""):
    """将移动云盘长短链统一归一化为 CASX 标准链接并安全透传提取码（保留 fid 与 pwd）。"""
    s = str(url or "").strip()
    sid = extract_share_id(s)
    if not sid:
        return s
    params = []
    m_fid = re.search(r"[?&]fid=([A-Za-z0-9_-]+)", s)
    if m_fid:
        params.append("fid=" + m_fid.group(1))
    m_pwd = re.search(r"[?&]pwd=([A-Za-z0-9]{4,8})", s)
    url_pwd = m_pwd.group(1) if m_pwd else ""
    arg_pwd = re.sub(r"[^A-Za-z0-9]", "", str(password or "").strip())
    if url_pwd:
        params.append("pwd=" + url_pwd)
    elif 4 <= len(arg_pwd) <= 8:
        params.append("pwd=" + arg_pwd)
    elif context_text:
        cp = re.search(r"(?:提取码|访问码|密码|passcode|pwd)[：:.\s]*([A-Za-z0-9]{4})", str(context_text), re.I)
        if cp:
            params.append("pwd=" + cp.group(1))
    base = f"https://yun.139.com/shareweb/#/w/i/{sid}"
    return (base + "?" + "&".join(params)) if params else base


def set_139_fid(url, fid):
    """Safely set or replace fid on a 139 share URL without stripping pwd or query/hash params."""
    if not re.fullmatch(r"[A-Za-z0-9_-]+", str(fid)):
        raise ValueError("invalid_fid")
    u = urllib.parse.urlsplit(str(url))
    q = [(k, v) for k, v in urllib.parse.parse_qsl(u.query, keep_blank_values=True) if k != "fid"]
    if u.fragment:
        route, _, fragment_query = u.fragment.partition("?")
        pairs = [(k, v) for k, v in urllib.parse.parse_qsl(fragment_query, keep_blank_values=True) if k != "fid"]
        pairs.append(("fid", str(fid)))
        fragment = route + "?" + urllib.parse.urlencode(pairs)
        return urllib.parse.urlunsplit(u._replace(query=urllib.parse.urlencode(q), fragment=fragment))
    q.append(("fid", str(fid)))
    return urllib.parse.urlunsplit(u._replace(query=urllib.parse.urlencode(q)))


def query_variants(title):
    """L1 keyword denoising: exact title -> strip trailing year -> strip season/part suffix (max 3)."""
    q = str(title or "").strip()
    out = [q] if q else []
    no_year = re.sub(r"\s*[\(（]?(?:19|20)\d{2}[\)）]?\s*$", "", q).strip()
    if len(no_year) >= 2 and no_year not in out:
        out.append(no_year)
    base = re.sub(r"\s*第[一二三四五六七八九十百0-9]+[季部篇]\s*$", "", no_year).strip()
    if len(base) >= 2 and base not in out:
        out.append(base)
    return out[:3]


def created_task_id(body):
    """Strict positive integer task ID extractor; rejects None, bool, missing, or conflicting IDs."""
    if not isinstance(body, dict):
        return None
    data = body.get("data")
    values = [body.get("id")]
    if isinstance(data, dict):
        values.append(data.get("id"))
    values = [v for v in values if v is not None]
    if not values:
        return None
    if any(type(v) is not int or v <= 0 for v in values):
        return None
    if len(set(values)) != 1:
        return None
    return values[0]


def extract_all_139_urls(raw_text):
    """从任意 HTML/文本段落提取全部格式的 139 分享链接并去重归一化。"""
    out, seen = [], set()
    raw = str(raw_text or "")
    for m in _RAW_139_URL_RE.finditer(raw):
        sid = m.group(1)
        if not sid or sid in seen:
            continue
        seen.add(sid)
        tail = raw[m.end():m.end() + 260]
        out.append(normalize_139_share_url(m.group(0), context_text=tail))
    return out


def classify_share_failure(text, http_status=None, business_code=None):
    """P03-P3: Separate auth/transient errors from permanent share cancellation."""
    s = str(text or "").casefold()
    if http_status == 401 or any(k in s for k in ("token", "令牌", "登录", "authorization", "unauthorized", "cookie")):
        return "auth"
    if http_status == 403:
        return "auth_or_policy"
    if http_status == 429 or (type(http_status) is int and 500 <= http_status <= 599):
        return "transient"
    if str(business_code or "") == "9596" or any(
        k in s for k in ("timeout", "timed out", "network", "dns", "name resolution", "unreachable", "429", "502", "503", "504", "9596", "超出系统限制")
    ):
        return "transient"
    markers = ("外链不存在", "被分享者取消", "分享已取消", "分享已失效", "链接已失效", "分享已过期")
    if str(business_code or "") == "200000727" or re.search(r"(?<!\d)200000727(?!\d)", s) or any(k in s for k in markers):
        return "permanent_share"
    return "unknown"


def is_permanent_ban_text(txt):
    return classify_share_failure(txt) == "permanent_share"


class DeadShareCache:
    """死链负缓存 v2（P03-P3）：区分永久失效(30d)与瞬时错误(900s)，绝不因认证错误封禁分享，支持预览成功洗白。"""
    TTL_SEC = 30 * 86400
    TRANSIENT_TTL_SEC = 900

    def __init__(self, cache_file=DEAD_SHARE_FILE, db_path=DB_PATH):
        self.cache_file = cache_file
        self.db_path = db_path
        self._data = self._load()
        self._pending = {}
        self._db_records = self._load_db_invalid()
        self._db_dead = {sid for sid, rec in self._db_records.items() if rec.get("class") == "permanent_share"}

    @staticmethod
    def _parse_ts(val):
        if isinstance(val, (int, float)) and val > 0:
            return float(val)
        s = str(val or "").strip()
        if not s:
            return 0.0
        try:
            import datetime as _dt
            return _dt.datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
        except Exception:
            return 0.0

    def _entry_ttl(self, entry):
        cls = entry.get("class") or classify_share_failure(entry.get("reason", ""))
        if cls == "permanent_share":
            return self.TTL_SEC
        if cls == "transient":
            return self.TRANSIENT_TTL_SEC
        return 0

    def _load(self):
        try:
            with open(self.cache_file, encoding="utf-8") as f:
                d = json.load(f)
            now = time.time()
            out = {}
            for k, v in (d.items() if isinstance(d, dict) else ()):
                if not isinstance(v, dict):
                    continue
                if v.get("state") == "exonerated":
                    out[k] = v
                    continue
                ts = float(v.get("ts") or 0)
                ttl = self._entry_ttl(v)
                if ttl > 0 and 0 <= (now - ts) < ttl:
                    out[k] = v
            return out
        except Exception:
            return {}

    def _load_db_invalid(self):
        out = {}
        if not os.path.exists(self.db_path):
            return out
        try:
            con = sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True, timeout=5)
            con.execute("PRAGMA query_only = ON")
            cols = [c[1] for c in con.execute("PRAGMA table_info(invalid_share_links)").fetchall()]
            if "shareurl" in cols:
                msg_col = "message" if "message" in cols else "''"
                upd_col = "updated_at" if "updated_at" in cols else "''"
                for (val, msg, upd) in con.execute(f"SELECT shareurl, {msg_col}, {upd_col} FROM invalid_share_links").fetchall():
                    sid = extract_share_id(val)
                    if not sid:
                        continue
                    cls = classify_share_failure(msg)
                    if cls in ("permanent_share", "transient"):
                        out[sid] = {"class": cls, "ts": self._parse_ts(upd), "reason": str(msg or "")[:80]}
            con.close()
        except Exception:
            pass
        return out

    def decision(self, url_or_sid, account_scope="default", positive_evidence=None):
        """Return structured state: blocked_until | cooldown_until | needs_revalidation | eligible."""
        sid = extract_share_id(url_or_sid)
        if not sid:
            return {"state": "eligible", "reason": "no_sid"}
        now = time.time()
        pos_ts = float((positive_evidence or {}).get("ts") or 0)
        ent = self._data.get(sid)
        if isinstance(ent, dict) and ent.get("state") == "exonerated":
            pos_ts = max(pos_ts, float(ent.get("ts") or 0))
            ent = None
        db_ent = self._db_records.get(sid)
        cand = ent or db_ent
        if not cand:
            return {"state": "eligible", "reason": "clean"}
        cls = cand.get("class") or classify_share_failure(cand.get("reason", ""))
        ts = float(cand.get("ts") or 0)
        if pos_ts > 0 and (ts <= 0 or pos_ts >= ts):
            return {"state": "needs_revalidation", "reason": "exonerated_by_positive_preview", "class": cls}
        if cls == "auth":
            return {"state": "eligible", "reason": "auth_not_share_dead"}
        if cls == "unknown" or ts <= 0 or ts > now + 300:
            return {"state": "needs_revalidation", "reason": "timestamp_or_class_unknown", "class": cls}
        ttl = self.TTL_SEC if cls == "permanent_share" else (self.TRANSIENT_TTL_SEC if cls == "transient" else 0)
        if ttl <= 0 or (now - ts) >= ttl:
            return {"state": "eligible", "reason": "expired"}
        state = "blocked_until" if cls == "permanent_share" else "cooldown_until"
        return {"state": state, "until": ts + ttl, "class": cls, "ts": ts, "reason": str(cand.get("reason") or "")[:80]}

    def is_dead(self, url_or_sid):
        dec = self.decision(url_or_sid)
        return dec.get("state") in ("blocked_manual", "blocked_until", "cooldown_until")

    def mark_failure(self, url_or_sid, reason_text, http_status=None, business_code=None, observed_at=None):
        cls = classify_share_failure(reason_text, http_status=http_status, business_code=business_code)
        if cls not in ("permanent_share", "transient"):
            return False
        sid = extract_share_id(url_or_sid)
        if not sid:
            return False
        ts = int(observed_at or time.time())
        entry = {"ts": ts, "class": cls, "reason": str(reason_text or "")[:80]}
        self._data[sid] = entry
        self._pending[sid] = entry
        return True

    def mark_success(self, url_or_sid, observed_at=None):
        """Exonerate stale negative cache when fresh live preview succeeds."""
        sid = extract_share_id(url_or_sid)
        if not sid:
            return False
        ts = int(observed_at or time.time())
        entry = {"ts": ts, "state": "exonerated", "reason": "preview_success"}
        self._data[sid] = entry
        self._pending[sid] = entry
        self._db_dead.discard(sid)
        return True

    def mark_if_permanent_dead(self, url_or_sid, reason_text):
        cls = classify_share_failure(reason_text)
        if cls == "permanent_share":
            return self.mark_failure(url_or_sid, reason_text)
        return False

    def save(self):
        if not self._pending:
            return
        lock_path = self.cache_file + ".lock"
        os.makedirs(os.path.dirname(os.path.abspath(self.cache_file)), exist_ok=True)
        lk = open(lock_path, "a+")
        try:
            fcntl.flock(lk.fileno(), fcntl.LOCK_EX)
            disk = self._load()
            for sid, entry in self._pending.items():
                prev = disk.get(sid)
                if not isinstance(prev, dict) or int(entry.get("ts") or 0) >= int(prev.get("ts") or 0):
                    disk[sid] = entry
            atomic_write_json(self.cache_file, disk)
            self._data = disk
            self._pending.clear()
        finally:
            try:
                fcntl.flock(lk.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
            lk.close()


class StandbySourceStore:
    """多源热备池：缓存建任务/巡检时已顺手验证过的备选 139 活链，供主源死链或断更时秒级切换。"""
    MAX_PER_KEY = 6
    TTL_SEC = 30 * 86400

    def __init__(self, path=STANDBY_FILE):
        self.path = path
        self._data = self._load()
        self._pending_entries = {}
        self._dirty = False

    def _load(self):
        try:
            return json.load(open(self.path, encoding="utf-8"))
        except Exception:
            return {}

    def record(self, title_or_core, url, videos=0, total_bytes=0, note="", is_4k=None):
        ck = core_name(title_or_core)
        sid = extract_share_id(url)
        if not ck or not sid or "139.com" not in str(url):
            return
        now = int(time.time())
        lst = [x for x in (self._data.get(ck) or []) if now - int(x.get("ts") or 0) < self.TTL_SEC]
        entry = {
            "sid": sid,
            "url": url,
            "videos": int(videos or 0),
            "total": int(total_bytes or 0),
            "note": str(note or "")[:90],
            "is_4k": bool(is_4k) if is_4k is not None else is_4k_source(note, (total_bytes or 0) / max(1, videos or 1)),
            "ts": now,
        }
        lst = [x for x in lst if x.get("sid") != sid]
        lst.append(entry)
        lst.sort(key=lambda x: (1 if x.get("is_4k") else 0, x.get("videos") or 0, x.get("total") or 0, x.get("ts") or 0), reverse=True)
        self._data[ck] = lst[:self.MAX_PER_KEY]
        self._pending_entries.setdefault(ck, {})[sid] = entry
        self._dirty = True

    def get_candidates(self, title_or_core, exclude_url="", dead_cache=None):
        ck = core_name(title_or_core)
        ex_sid = extract_share_id(exclude_url)
        now = int(time.time())
        out = []
        for x in (self._data.get(ck) or []):
            if now - int(x.get("ts") or 0) >= self.TTL_SEC:
                continue
            if x.get("sid") == ex_sid:
                continue
            if dead_cache and dead_cache.is_dead(x.get("url")):
                continue
            out.append(x)
        return out

    def save(self):
        if not self._dirty:
            return
        lock_path = self.path + ".lock"
        os.makedirs(os.path.dirname(os.path.abspath(self.path)), exist_ok=True)
        lk = open(lock_path, "a+")
        try:
            fcntl.flock(lk.fileno(), fcntl.LOCK_EX)
            disk = self._load()
            now = int(time.time())
            for ck, sid_map in self._pending_entries.items():
                existing = [x for x in (disk.get(ck) or []) if now - int(x.get("ts") or 0) < self.TTL_SEC]
                by_sid = {x.get("sid"): x for x in existing if x.get("sid")}
                for sid, entry in sid_map.items():
                    prev = by_sid.get(sid)
                    if not prev or int(entry.get("ts") or 0) >= int(prev.get("ts") or 0):
                        by_sid[sid] = entry
                lst = list(by_sid.values())
                lst.sort(
                    key=lambda x: (1 if x.get("is_4k") else 0, x.get("videos") or 0, x.get("total") or 0, x.get("ts") or 0),
                    reverse=True,
                )
                disk[ck] = lst[:self.MAX_PER_KEY]
            atomic_write_json(self.path, disk)
            self._data = disk
            self._pending_entries.clear()
            self._dirty = False
        finally:
            try:
                fcntl.flock(lk.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
            lk.close()

