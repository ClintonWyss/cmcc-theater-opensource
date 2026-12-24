#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ft_multidrive_gateway.py — 轻量只读三盘 302 播放网关（光鸭 /dl/gy/* + 115 Open /dl/115/*）.

安全与风控铁律:
1. 仅限只读 GET / HEAD；仅返回 HTTP 302 Redirect，绝不代理流媒体字节（零家宽上行、零 NAS 写盘）。
2. 路径硬牢笼：严格限定在 /<mount>/家庭影院/{电影,电视剧,动漫}/ 下的视频与字幕文件；
   拒绝路径穿越、点文件、相册/备份目录及非白名单后缀（统一返回 404）。
3. CDN 域名白名单校验（仅 HTTPS）：防开放重定向 / SSRF。
4. 客户端 User-Agent 透传 + (provider, cloud_path, ua_hash) 内存 LRU 缓存（默认 600s），
   确保 115 CDN 强 UA 校验 100% 返回 206。
5. 115 专属防护：令牌桶限速（15 req/min, burst 5）+ 遇 429/405/911/风控/验证码秒级熔断（默认 6h），
   且 115 熔断绝不影响光鸭 /dl/gy/* 与 139 /dl/auto/*。
"""
from __future__ import annotations

import argparse
import collections
import fnmatch
import hashlib
import http.client
import json
import os
import re
import sqlite3
import stat
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

_SCRIPTS_DIR = Path(__file__).resolve().parent
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))
try:
    from lib import ft_env as _ft_env
except Exception:
    _ft_env = None

ALLOWED_CATEGORIES = ("电影", "电视剧", "动漫")
VIDEO_EXTS = frozenset({
    ".mkv", ".mp4", ".m4v", ".mov", ".avi", ".ts", ".m2ts", ".mts", ".webm", ".iso",
})
SUB_EXTS = frozenset({".srt", ".ass", ".ssa", ".vtt", ".sub", ".idx", ".sup"})
ALLOWED_EXTS = VIDEO_EXTS | SUB_EXTS

DEFAULT_CDN_ALLOWLIST = {
    "guangya": ("*.guangyacdn.com", "*.guangyapan.com"),
    "p115": ("*.115cdn.net", "*.115.com", "*.115cdn.com"),
}
DEFAULT_MOUNTS = {
    "guangya": "/guangya",
    "p115": "/115open",
}
DEFAULT_CINEMA_SUBDIR = "家庭影院"
DEFAULT_UA = "Filmly/2.10.4"
DEFAULT_PUBLIC_HOST = _ft_env.public_mv_host_header() if _ft_env else os.environ.get("FT_MV_DOMAIN", "mv.example.com:8443")

P115_RISK_MARKERS = (
    "429", "405", "911", "风控", "验证", "captcha", "too many",
    "rate limit", "频繁", "限制", "10019", "40101012",
)

_NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class GatewayError(Exception):
    """Safe error carrying an HTTP status code and non-sensitive reason code."""

    def __init__(self, status: int, code: str):
        self.status = int(status)
        self.code = str(code)
        super().__init__(f"{status}:{code}")


def _has_controls(s: str) -> bool:
    return any(ord(c) < 32 or ord(c) == 127 for c in s)


def sanitize_user_agent(raw_ua: str | None) -> str:
    s = str(raw_ua or "").strip()
    if not s or _has_controls(s):
        return DEFAULT_UA
    return s[:256]


def parse_and_cage_request_path(
    raw_target: str,
    *,
    mounts: dict[str, str] | None = None,
    cinema_subdir: str = DEFAULT_CINEMA_SUBDIR,
) -> tuple[str, str, str]:
    """Validate '/dl/gy/<rel>' or '/dl/115/<rel>' and return (provider, openlist_cloud_path, ext).

    Strictly rejects traversal, dotfiles, double-encoding, control chars, non-cinema top dirs,
    and disallowed extensions with GatewayError(404, ...).
    """
    if not isinstance(raw_target, str) or not raw_target or len(raw_target) > 4096:
        raise GatewayError(404, "invalid_target")
    path_only = raw_target.split("?", 1)[0]
    if _has_controls(path_only) or any(ch in path_only for ch in ("\\", "#")):
        raise GatewayError(404, "invalid_target_chars")
    if re.search(r"%(?![0-9A-Fa-f]{2})", path_only):
        raise GatewayError(404, "malformed_percent_encoding")

    if path_only.startswith("/dl/gy/"):
        provider = "guangya"
        enc_rel = path_only[len("/dl/gy/"):]
    elif path_only.startswith("/dl/115/"):
        provider = "p115"
        enc_rel = path_only[len("/dl/115/"):]
    else:
        raise GatewayError(404, "unknown_route")

    if not enc_rel:
        raise GatewayError(404, "empty_rel_path")

    # Reject percent-encoded slashes or dots-as-segments after single strict decode
    try:
        decoded = urllib.parse.unquote_to_bytes(enc_rel).decode("utf-8", "strict")
    except (ValueError, UnicodeError):
        raise GatewayError(404, "invalid_utf8") from None

    if not decoded or _has_controls(decoded) or any(ch in decoded for ch in ("\\", "?", "#")):
        raise GatewayError(404, "invalid_decoded_chars")
    # Prevent encoded-slash smuggling (%2F) changing segment structure
    if enc_rel.count("/") != decoded.count("/"):
        raise GatewayError(404, "encoded_slash_rejected")

    parts = decoded.split("/")
    if len(parts) < 3:
        raise GatewayError(404, "path_too_shallow")
    if parts[0] not in ALLOWED_CATEGORIES:
        raise GatewayError(404, "category_forbidden")
    for seg in parts:
        if not seg or seg in (".", "..") or seg.startswith("."):
            raise GatewayError(404, "segment_forbidden")

    ext = Path(parts[-1]).suffix.lower()
    if ext not in ALLOWED_EXTS:
        raise GatewayError(404, "extension_forbidden")

    eff_mounts = mounts or DEFAULT_MOUNTS
    mount = str(eff_mounts.get(provider) or DEFAULT_MOUNTS[provider]).rstrip("/")
    if not mount.startswith("/"):
        raise GatewayError(500, "invalid_mount_config")
    cloud_path = f"{mount}/{cinema_subdir.strip('/')}/" + "/".join(parts)
    return provider, cloud_path, ext


def parse_and_cage_auto_fallback_path(raw_target: str) -> tuple[list[str], str]:
    """Validate internal Nginx 404-fallback target '/dl/auto/<rel>' and return (parts, ext).

    Strictly limited to cinema VIDEO_EXTS inside ALLOWED_CATEGORIES (never sidecars/dotfiles/traversal).
    """
    if not isinstance(raw_target, str) or not raw_target or len(raw_target) > 4096:
        raise GatewayError(404, "invalid_target")
    path_only = raw_target.split("?", 1)[0]
    if _has_controls(path_only) or any(ch in path_only for ch in ("\\", "#")):
        raise GatewayError(404, "invalid_target_chars")
    if re.search(r"%(?![0-9A-Fa-f]{2})", path_only):
        raise GatewayError(404, "malformed_percent_encoding")
    if path_only.startswith("/dl/auto/"):
        enc_rel = path_only[len("/dl/auto/"):]
    elif path_only.startswith("/dl/ph/"):
        enc_rel = path_only[len("/dl/ph/"):]
    else:
        raise GatewayError(404, "unknown_auto_fallback_route")
    if not enc_rel:
        raise GatewayError(404, "empty_rel_path")
    try:
        decoded = urllib.parse.unquote_to_bytes(enc_rel).decode("utf-8", "strict")
    except (ValueError, UnicodeError):
        raise GatewayError(404, "invalid_utf8") from None
    if not decoded or _has_controls(decoded) or any(ch in decoded for ch in ("\\", "?", "#")):
        raise GatewayError(404, "invalid_decoded_chars")
    if enc_rel.count("/") != decoded.count("/"):
        raise GatewayError(404, "encoded_slash_rejected")
    parts = decoded.split("/")
    if len(parts) < 3:
        raise GatewayError(404, "path_too_shallow")
    if parts[0] not in ALLOWED_CATEGORIES:
        raise GatewayError(404, "category_forbidden")
    for seg in parts:
        if not seg or seg in (".", "..") or seg.startswith("."):
            raise GatewayError(404, "segment_forbidden")
    ext = Path(parts[-1]).suffix.lower()
    if ext not in VIDEO_EXTS:
        raise GatewayError(404, "extension_forbidden")
    return parts, ext


def validate_cdn_redirect_url(provider: str, raw_url: str, *, allowlists: dict[str, tuple[str, ...]] | None = None) -> str:
    """Validate upstream OpenList raw_url against strict HTTPS + provider CDN host allowlist."""
    u = str(raw_url or "").strip()
    if not u or len(u) > 8192 or _has_controls(u):
        raise GatewayError(502, "invalid_upstream_url")
    sp = urllib.parse.urlsplit(u)
    if sp.scheme.lower() != "https" or not sp.hostname:
        raise GatewayError(502, "upstream_url_not_https")
    host = sp.hostname.lower().rstrip(".")
    patterns = (allowlists or DEFAULT_CDN_ALLOWLIST).get(provider) or ()
    if not any(fnmatch.fnmatch(host, pat.lower()) for pat in patterns):
        raise GatewayError(502, f"upstream_cdn_host_not_allowed:{provider}")
    return u


class TokenBucket:
    """Thread-safe token bucket rate limiter (used to protect 115 Open from scrape bursts)."""

    def __init__(self, rate_per_min: float, burst: int, *, clock=time.monotonic):
        self.rate_per_sec = max(0.01, float(rate_per_min) / 60.0)
        self.capacity = max(1.0, float(burst))
        self.tokens = self.capacity
        self.clock = clock
        self.last_ts = float(clock())
        self._lock = threading.Lock()

    def allow(self) -> bool:
        with self._lock:
            now = float(self.clock())
            elapsed = max(0.0, now - self.last_ts)
            self.last_ts = now
            self.tokens = min(self.capacity, self.tokens + elapsed * self.rate_per_sec)
            if self.tokens >= 1.0:
                self.tokens -= 1.0
                return True
            return False


class RedirectCache:
    """Thread-safe bounded LRU TTL cache for resolved 302 CDN URLs."""

    def __init__(self, *, ttl_sec: int = 600, max_entries: int = 1024, clock=time.monotonic):
        self.ttl_sec = max(1, int(ttl_sec))
        self.max_entries = max(16, int(max_entries))
        self.clock = clock
        self._data: collections.OrderedDict[tuple[str, str, str], tuple[str, float]] = collections.OrderedDict()
        self._lock = threading.Lock()

    def get(self, key: tuple[str, str, str]) -> str | None:
        now = float(self.clock())
        with self._lock:
            hit = self._data.get(key)
            if hit is None:
                return None
            url, exp = hit
            if now >= exp:
                self._data.pop(key, None)
                return None
            self._data.move_to_end(key)
            return url

    def set(self, key: tuple[str, str, str], url: str) -> None:
        exp = float(self.clock()) + self.ttl_sec
        with self._lock:
            self._data[key] = (url, exp)
            self._data.move_to_end(key)
            while len(self._data) > self.max_entries:
                self._data.popitem(last=False)

    def size(self) -> int:
        with self._lock:
            return len(self._data)


def _is_p115_risk_response(code: Any, message: str) -> bool:
    s_code = str(code or "").strip()
    s_msg = str(message or "").lower()
    if s_code in ("429", "405", "911"):
        return True
    return any(mk in s_msg for mk in P115_RISK_MARKERS)


class MultidriveResolver:
    """Core pure-302 resolver: path cage -> cache -> 115 limiter/breaker -> OpenList /api/fs/get -> CDN check."""

    def __init__(
        self,
        *,
        openlist_api: str,
        token_loader,
        mounts: dict[str, str] | None = None,
        cinema_subdir: str = DEFAULT_CINEMA_SUBDIR,
        cdn_allowlists: dict[str, tuple[str, ...]] | None = None,
        cache_ttl_sec: int = 600,
        cache_max_entries: int = 1024,
        p115_rpm: float = 15.0,
        p115_burst: int = 5,
        p115_breaker_sec: int = 21600,
        timeout_sec: float = 10.0,
        strm_pub_dir: str | Path | None = None,
        public_host: str = DEFAULT_PUBLIC_HOST,
        upstream_get_fn=None,
        clock=time.monotonic,
    ):
        self.openlist_api = openlist_api.rstrip("/")
        self._token_loader = token_loader
        self.mounts = dict(mounts or DEFAULT_MOUNTS)
        self.cinema_subdir = cinema_subdir
        self.cdn_allowlists = dict(cdn_allowlists or DEFAULT_CDN_ALLOWLIST)
        self.cache = RedirectCache(ttl_sec=cache_ttl_sec, max_entries=cache_max_entries, clock=clock)
        self.p115_bucket = TokenBucket(rate_per_min=p115_rpm, burst=p115_burst, clock=clock)
        self.p115_breaker_sec = max(60, int(p115_breaker_sec))
        self.timeout_sec = float(timeout_sec)
        self.strm_pub_dir = Path(strm_pub_dir) if strm_pub_dir else None
        self.public_host = str(public_host or DEFAULT_PUBLIC_HOST).strip()
        self._upstream_get_fn = upstream_get_fn or self._default_openlist_get
        self.clock = clock

        self._lock = threading.Lock()
        self._p115_breaker_until = 0.0
        self._p115_breaker_reason = ""
        self._stats = {
            "cache_hits": 0,
            "cache_misses": 0,
            "guangya_ok": 0,
            "p115_ok": 0,
            "auto_fallback_ok": 0,
            "auto_fallback_miss": 0,
            "not_found": 0,
            "p115_rate_limited": 0,
            "p115_breaker_trips": 0,
            "upstream_errors": 0,
        }

    def _default_openlist_get(self, cloud_path: str, user_agent: str) -> dict[str, Any]:
        tok = str(self._token_loader() or "").strip()
        if not tok:
            raise GatewayError(503, "openlist_token_unavailable")
        req = urllib.request.Request(
            self.openlist_api + "/api/fs/get",
            data=json.dumps({"path": cloud_path, "password": ""}).encode("utf-8"),
            headers={
                "Authorization": tok,
                "Content-Type": "application/json",
                "User-Agent": user_agent,
            },
            method="POST",
        )
        try:
            with _NO_PROXY_OPENER.open(req, timeout=self.timeout_sec) as r:
                return json.loads(r.read(2 * 1024 * 1024).decode("utf-8", "replace"))
        except urllib.error.HTTPError as exc:
            return {"code": exc.code, "message": f"http_{exc.code}"}
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
            raise GatewayError(502, f"openlist_unreachable:{type(exc).__name__}") from None

    def _inc(self, key: str) -> None:
        with self._lock:
            self._stats[key] = self._stats.get(key, 0) + 1

    def p115_circuit_open(self) -> bool:
        with self._lock:
            return float(self.clock()) < self._p115_breaker_until

    def health_snapshot(self) -> dict[str, Any]:
        now = float(self.clock())
        with self._lock:
            rem = max(0, int(self._p115_breaker_until - now))
            return {
                "ok": True,
                "p115_pure_302_only": True,
                "auto_fallback_enabled": bool(self.strm_pub_dir and self.strm_pub_dir.is_dir()),
                "p115_circuit_open": rem > 0,
                "p115_circuit_remaining_sec": rem,
                "p115_circuit_reason": self._p115_breaker_reason if rem > 0 else "",
                "cache_entries": self.cache.size(),
                "mounts": dict(self.mounts),
                "stats": dict(self._stats),
            }

    def resolve(self, raw_target: str, user_agent: str | None) -> tuple[str, str, bool]:
        """Resolve request target into (provider, validated_cdn_url, cache_hit)."""
        provider, cloud_path, _ext = parse_and_cage_request_path(
            raw_target, mounts=self.mounts, cinema_subdir=self.cinema_subdir
        )
        ua = sanitize_user_agent(user_agent)
        # 115 strictly binds CDN signatures to client UA; GuangYa is UA-independent.
        ua_key = hashlib.sha256(ua.encode("utf-8")).hexdigest()[:16] if provider == "p115" else ""
        cache_key = (provider, cloud_path, ua_key)

        cached = self.cache.get(cache_key)
        if cached:
            self._inc("cache_hits")
            self._inc("guangya_ok" if provider == "guangya" else "p115_ok")
            return provider, cached, True

        if provider == "p115":
            if self.p115_circuit_open():
                raise GatewayError(503, "p115_circuit_breaker_open")
            if not self.p115_bucket.allow():
                self._inc("p115_rate_limited")
                raise GatewayError(429, "p115_rate_limit_exceeded")

        self._inc("cache_misses")
        resp = self._upstream_get_fn(cloud_path, ua)
        if not isinstance(resp, dict):
            self._inc("upstream_errors")
            raise GatewayError(502, "upstream_bad_payload")

        code = resp.get("code")
        msg = str(resp.get("message") or "")
        if code != 200:
            if provider == "p115" and _is_p115_risk_response(code, msg):
                with self._lock:
                    self._p115_breaker_until = float(self.clock()) + self.p115_breaker_sec
                    self._p115_breaker_reason = f"code={code}"
                    self._stats["p115_breaker_trips"] += 1
                raise GatewayError(503, "p115_risk_circuit_tripped")
            low_msg = msg.lower()
            if code in (404, 500) and ("object not found" in low_msg or "not found" in low_msg or "no such" in low_msg or code == 404):
                self._inc("not_found")
                raise GatewayError(404, "object_not_found")
            self._inc("upstream_errors")
            raise GatewayError(502, f"upstream_code_{code}")

        data = resp.get("data") or {}
        if data.get("is_dir"):
            self._inc("not_found")
            raise GatewayError(404, "target_is_directory")
        raw_url = str(data.get("raw_url") or "").strip()
        if not raw_url:
            self._inc("upstream_errors")
            raise GatewayError(502, "missing_raw_url")

        cdn_url = validate_cdn_redirect_url(provider, raw_url, allowlists=self.cdn_allowlists)
        self.cache.set(cache_key, cdn_url)
        self._inc("guangya_ok" if provider == "guangya" else "p115_ok")
        return provider, cdn_url, False

    def resolve_auto_fallback(self, raw_target: str, user_agent: str | None) -> tuple[str, str, bool]:
        """Resolve a cached '/dl/auto/<rel>' 404 via published .strm truth.

        Handles clients (e.g. NetEase Baomihua / Filmly) that keep cached /dl/auto/ URLs
        after an unaired placeholder or harmonized 139 file switches to /dl/gy/, /dl/115/,
        or changes video extension (.mp4 -> .mkv). Zero OpenList API calls on genuine misses.
        """
        req_parts, _req_ext = parse_and_cage_auto_fallback_path(raw_target)
        if not self.strm_pub_dir:
            self._inc("auto_fallback_miss")
            raise GatewayError(404, "auto_fallback_disabled")
        try:
            root = self.strm_pub_dir.resolve(strict=True)
        except OSError:
            self._inc("auto_fallback_miss")
            raise GatewayError(404, "auto_fallback_root_unavailable") from None

        strm_name = Path(req_parts[-1]).stem + ".strm"
        cand = self.strm_pub_dir.joinpath(*req_parts[:-1], strm_name)
        try:
            if cand.is_symlink():
                self._inc("auto_fallback_miss")
                raise GatewayError(404, "auto_fallback_symlink_forbidden")
            real = cand.resolve(strict=True)
            real.relative_to(root)
            if not real.is_file():
                self._inc("auto_fallback_miss")
                raise GatewayError(404, "auto_fallback_not_file")
            with open(real, "rb") as fh:
                raw = fh.read(4096)
        except GatewayError:
            raise
        except (OSError, ValueError):
            self._inc("auto_fallback_miss")
            raise GatewayError(404, "auto_fallback_strm_missing") from None

        text = raw.decode("utf-8", "replace")
        line = ""
        for ln in text.splitlines():
            s = ln.strip()
            if s:
                line = s
                break
        if not line or _has_controls(line) or len(line) > 4096:
            self._inc("auto_fallback_miss")
            raise GatewayError(404, "auto_fallback_empty_strm")

        sp = urllib.parse.urlsplit(line)
        if sp.scheme.lower() != "https" or sp.netloc.lower() != self.public_host.lower() or not sp.path:
            self._inc("auto_fallback_miss")
            raise GatewayError(404, "auto_fallback_untrusted_strm_url")

        if sp.path.startswith(("/dl/gy/", "/dl/115/")):
            prov, cdn_url, hit = self.resolve(sp.path, user_agent)
            self._inc("auto_fallback_ok")
            return prov, cdn_url, hit

        if sp.path.startswith("/dl/ph/"):
            self._inc("auto_fallback_miss")
            raise GatewayError(404, "auto_fallback_still_placeholder")

        if sp.path.startswith("/dl/auto/"):
            target_parts, _target_ext = parse_and_cage_auto_fallback_path(sp.path)
            req_is_ph = raw_target.split("?", 1)[0].startswith("/dl/ph/")
            if not req_is_ph and target_parts == req_parts:
                self._inc("auto_fallback_miss")
                raise GatewayError(404, "auto_fallback_still_auto")
            self._inc("auto_fallback_ok")
            return "auto_redirect", f"https://{self.public_host}{sp.path}", False

        self._inc("auto_fallback_miss")
        raise GatewayError(404, "auto_fallback_unsupported_target")


def _make_handler(resolver: MultidriveResolver):
    class GatewayHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt: str, *args: Any) -> None:
            # Never emit raw request paths or CDN URLs to stderr
            return

        def _send_empty(self, status: int, extra_headers: dict[str, str] | None = None) -> None:
            self.send_response(status)
            self.send_header("Content-Length", "0")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Connection", "close")
            if extra_headers:
                for k, v in extra_headers.items():
                    self.send_header(k, v)
            self.end_headers()

        def _send_json(self, status: int, obj: dict[str, Any]) -> None:
            body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def _handle_read(self) -> None:
            path_only = self.path.split("?", 1)[0]
            if path_only == "/healthz":
                self._send_json(200, resolver.health_snapshot())
                return
            try:
                if path_only.startswith(("/dl/auto/", "/dl/ph/")) and self.headers.get("X-FT-Auto-Fallback") == "1":
                    _prov, cdn_url, _hit = resolver.resolve_auto_fallback(self.path, self.headers.get("User-Agent"))
                else:
                    _prov, cdn_url, _hit = resolver.resolve(self.path, self.headers.get("User-Agent"))
            except GatewayError as exc:
                hdrs = {"Retry-After": "5"} if exc.status == 429 else None
                self._send_empty(exc.status, hdrs)
                return
            except Exception:
                self._send_empty(502)
                return
            self._send_empty(302, {"Location": cdn_url})

        def do_GET(self) -> None:
            self._handle_read()

        def do_HEAD(self) -> None:
            self._handle_read()

        def _reject_write(self) -> None:
            self._send_empty(405, {"Allow": "GET, HEAD"})

        do_POST = _reject_write
        do_PUT = _reject_write
        do_DELETE = _reject_write
        do_PATCH = _reject_write
        do_OPTIONS = _reject_write

    return GatewayHandler


def _load_token_from_file(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def init_runtime_token(openlist_db: Path, runtime_dir: Path) -> dict[str, Any]:
    """Host-side helper: export OpenList static API token into 0700/0600 runtime file without printing it."""
    if runtime_dir.is_symlink():
        raise PermissionError("runtime_dir_must_not_be_symlink")
    runtime_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(str(runtime_dir), 0o700)

    con = sqlite3.connect(f"file:{openlist_db}?mode=ro", uri=True, timeout=5.0)
    try:
        con.execute("PRAGMA query_only=ON")
        row = con.execute("SELECT value FROM x_setting_items WHERE key='token'").fetchone()
    finally:
        con.close()
    tok = str(row[0] or "").strip() if row else ""
    if not tok:
        raise RuntimeError("openlist_static_token_missing")

    tok_file = runtime_dir / "openlist_token"
    if tok_file.is_symlink():
        raise PermissionError("token_file_must_not_be_symlink")
    tmp_file = runtime_dir / f".openlist_token.{os.getpid()}.tmp"
    fd = os.open(str(tmp_file), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.fchmod(fd, 0o600)
        os.write(fd, (tok + "\n").encode("utf-8"))
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(str(tmp_file), str(tok_file))
    os.chmod(str(tok_file), 0o600)
    st_mode = stat.S_IMODE(os.stat(str(tok_file)).st_mode)
    return {"ok": True, "runtime_dir": str(runtime_dir), "token_len": len(tok), "mode_octal": oct(st_mode)}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Read-only pure-302 multidrive playback gateway.")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_init = sub.add_parser("init-runtime")
    p_init.add_argument("--openlist-db", default=os.path.join(_ft_env.openlist_dir(), "data", "data.db") if _ft_env else os.environ.get("FT_OPENLIST_DB", "./runtime/openlist/data/data.db"))
    p_init.add_argument("--runtime-dir", default=os.path.join(_ft_env.base_dir(), "multidrive-gateway", "runtime") if _ft_env else "./multidrive-gateway/runtime")

    p_srv = sub.add_parser("serve")
    p_srv.add_argument("--listen", default="0.0.0.0")
    p_srv.add_argument("--port", type=int, default=9012)
    p_srv.add_argument("--openlist-api", default=os.environ.get("FT_OPENLIST_API", _ft_env.openlist_url() if _ft_env else "http://127.0.0.1:5245"))
    p_srv.add_argument("--token-file", default="/run/gw/openlist_token")
    p_srv.add_argument("--guangya-mount", default="/guangya")
    p_srv.add_argument("--p115-mount", default="/115open")
    p_srv.add_argument("--cinema-subdir", default=DEFAULT_CINEMA_SUBDIR)
    p_srv.add_argument("--cache-ttl-sec", type=int, default=600)
    p_srv.add_argument("--p115-rpm", type=float, default=15.0)
    p_srv.add_argument("--p115-burst", type=int, default=5)
    p_srv.add_argument("--p115-breaker-sec", type=int, default=21600)
    p_srv.add_argument("--timeout", type=float, default=10.0)
    p_srv.add_argument("--strm-pub-dir", default="")
    p_srv.add_argument("--public-host", default=DEFAULT_PUBLIC_HOST)

    args = ap.parse_args(argv)
    if args.cmd == "init-runtime":
        res = init_runtime_token(Path(args.openlist_db), Path(args.runtime_dir))
        print(json.dumps(res, ensure_ascii=False))
        return 0

    tok_path = Path(args.token_file)
    resolver = MultidriveResolver(
        openlist_api=args.openlist_api,
        token_loader=lambda: _load_token_from_file(tok_path),
        mounts={"guangya": args.guangya_mount, "p115": args.p115_mount},
        cinema_subdir=args.cinema_subdir,
        cache_ttl_sec=args.cache_ttl_sec,
        p115_rpm=args.p115_rpm,
        p115_burst=args.p115_burst,
        p115_breaker_sec=args.p115_breaker_sec,
        timeout_sec=args.timeout,
        strm_pub_dir=(args.strm_pub_dir or None),
        public_host=args.public_host,
    )
    server = ThreadingHTTPServer((args.listen, args.port), _make_handler(resolver))
    server.daemon_threads = True
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
