#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ft_139_uploader.py — 移动云盘(139) personal_new 原生分片直传引擎（Phase 2 方案 C）.

核心保障:
1. 短连接只读 SQLite 读取 OpenList /139 authorization（PRAGMA query_only=ON，用完即关，绝不锁库、绝不落盘/打印明文）。
2. 先算流式 SHA-256 探测 139 秒传；非秒传按分片（默认 100 MiB）串行直传 EOS，每片落盘断点 checkpoint（0600）。
3. 抗长耗时异常:
   - EOS 单片 HTTP 403 RequestExpired / Request has expired 自动调 /hcy/file/getUploadUrl 刷新当前及剩余批次 URL；
   - API 中途 HTTP 401 或 Token 失效错误自动重新只读加载最新 Token 继续当前断点分片，绝不丢失已传进度。
4. 内置令牌桶限速（日/夜间分段限速）与 OpenList 活跃复制任务实时避让（仅查 OpenList /api/task/copy/undone，严禁重启 OpenList）。
5. 上传前预查 139_hash_banned 防受限片死循环；上传后执行 139 源站列表字节数强校验 + 64KiB Range 真实内容探针。
"""
from __future__ import annotations

import base64
import concurrent.futures
import datetime
import hashlib
import http.client
import json
import os
import random
import re
import shutil
import sqlite3
import string
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Callable

from lib.ft_env import base_dir as _env_base_dir, openlist_dir as _env_openlist_dir, openlist_url as _env_openlist_url

PROJ = Path(_env_base_dir())
OPENLIST_DB = Path(_env_openlist_dir()) / "data" / "data.db"
OPENLIST_API = _env_openlist_url()
OPENLIST_TOKEN_FILE = PROJ / ".openlist_token"
DEFAULT_PERSONAL_HOST = os.environ.get("FT_139_PERSONAL_HOST", "https://personal-kd-njs.yun.139.com/hcy")

RESTRICTED_CLIP_BYTES = 266983
RESTRICTED_CLIP_SHA256 = "b4c0a485aad6e158370dcab7e0bfb1bda35499b92f290da65bdf626dc26587e1"
RESTRICTED_CLIP_FIRST64K_SHA256 = "86bbecde796fad314553ec189cfee6191102688a48a0c02be83a65511bd5a3d4"

_NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
_IO_PRIORITY_LOWERED = False


def _lower_io_priority_once() -> None:
    """Best-effort nice 10 + ionice idle for one-shot download/hash work."""
    global _IO_PRIORITY_LOWERED
    if _IO_PRIORITY_LOWERED:
        return
    _IO_PRIORITY_LOWERED = True
    try:
        os.nice(10)
    except OSError:
        pass
    ionice = shutil.which("ionice")
    if ionice:
        try:
            subprocess.run([ionice, "-c", "3", "-p", str(os.getpid())],
                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=3, check=False)
        except Exception:
            pass


def _fadvise_dontneed(file_obj, offset: int, length: int) -> None:
    """Release one-shot sequential-read page cache after the bytes were consumed."""
    if length <= 0:
        return
    fn = getattr(os, "posix_fadvise", None)
    advice = getattr(os, "POSIX_FADV_DONTNEED", None)
    if fn is None or advice is None:
        return
    try:
        fd = file_obj if isinstance(file_obj, int) else file_obj.fileno()
        page = os.sysconf("SC_PAGE_SIZE") or 4096
        start = max(0, int(offset)) & ~(page - 1)
        end = (int(offset) + int(length) + page - 1) & ~(page - 1)
        fn(fd, start, end - start, advice)
    except (OSError, ValueError, OverflowError, AttributeError):
        pass


class Cloud139Error(RuntimeError):
    """Generic 139 API error (never embeds tokens or signed URLs)."""


class Cloud139AuthError(Cloud139Error):
    """139 HTTP 401 or auth-expired business error."""


class UploadURLExpiredError(Cloud139Error):
    """EOS multipart pre-signed URL expired (HTTP 403 RequestExpired)."""


class HashBannedError(Cloud139Error):
    """Local SHA-256 is recorded in 139_hash_banned (anti-infinite-loop)."""


def _atomic_write_json(path: Path, data: dict, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write("\n")
        f.flush()
        os.fsync(f.fileno())
    os.chmod(tmp, mode)
    os.replace(tmp, path)


def load_139_credentials_ro(db_path: Path = OPENLIST_DB) -> tuple[str, str, str]:
    """Short-lived read-only SQLite read for /139 authorization; returns (auth_b64, account, client_type)."""
    con = None
    try:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5.0)
        con.execute("PRAGMA query_only=ON")
        row = con.execute(
            "SELECT addition, status, disabled FROM x_storages WHERE mount_path = ?",
            ("/139",),
        ).fetchone()
    finally:
        if con is not None:
            con.close()
    if not row:
        raise Cloud139AuthError("openlist_139_storage_not_found")
    addition_raw, _status, disabled = row
    if disabled:
        raise Cloud139AuthError("openlist_139_storage_disabled")
    add = json.loads(addition_raw or "{}")
    auth = str(add.get("authorization") or "").strip()
    if auth.lower().startswith("basic "):
        auth = auth[6:].strip()
    if not auth:
        raise Cloud139AuthError("openlist_139_authorization_empty")
    account = ""
    try:
        dec = base64.b64decode(auth).decode("utf-8", "replace")
        parts = dec.split(":")
        if len(parts) >= 2:
            account = parts[1].strip()
    except Exception:
        account = ""
    client_type = str(add.get("client_type") or "").strip().lower()
    return auth, account, client_type


def _read_openlist_token() -> str:
    if OPENLIST_TOKEN_FILE.is_file():
        return OPENLIST_TOKEN_FILE.read_text(encoding="utf-8").strip()
    return ""


def openlist_request(method: str, path: str, payload: dict | None = None, timeout: int = 30) -> dict:
    tok = _read_openlist_token()
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"}
    if tok:
        headers["Authorization"] = tok
    req = urllib.request.Request(OPENLIST_API + path, data=data, headers=headers, method=method)
    try:
        with _NO_PROXY_OPENER.open(req, timeout=timeout) as r:
            body = json.loads(r.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as exc:
        if exc.code == 401:
            body = {"code": 401, "message": "http_401"}
        else:
            return {"code": exc.code, "message": f"http_{exc.code}"}
    if isinstance(body, dict) and body.get("code") == 401:
        try:
            import sys
            sc = str(PROJ / "scripts")
            if sc not in sys.path:
                sys.path.insert(0, sc)
            from lib.ft_clients import OpenListClient
            OpenListClient().login(prev_bad_token=tok)
            tok2 = _read_openlist_token()
            headers["Authorization"] = tok2
            req2 = urllib.request.Request(OPENLIST_API + path, data=data, headers=headers, method=method)
            with _NO_PROXY_OPENER.open(req2, timeout=timeout) as r2:
                return json.loads(r2.read().decode("utf-8", "replace"))
        except Exception:
            return body
    return body


def _encode_uri_component(s: str) -> str:
    return urllib.parse.quote(s, safe="~!'()*")


def cal_sign(body_str: str, ts: str, rand_str: str) -> str:
    """Exact OpenList drivers/139 calSign implementation."""
    enc = _encode_uri_component(body_str)
    sorted_chars = "".join(sorted(enc))
    b64 = base64.b64encode(sorted_chars.encode("utf-8")).decode("ascii")
    h1 = hashlib.md5(b64.encode("utf-8")).hexdigest()
    h2 = hashlib.md5(f"{ts}:{rand_str}".encode("utf-8")).hexdigest()
    return hashlib.md5((h1 + h2).encode("utf-8")).hexdigest().upper()


def compute_file_sha256(path: Path, chunk_size: int = 4 * 1024 * 1024) -> tuple[str, int]:
    """Stream SHA-256 and release each consumed range from page cache."""
    _lower_io_priority_once()
    h = hashlib.sha256()
    total = 0
    release_interval = max(int(chunk_size), 32 * 1024 * 1024)
    released = 0
    with open(path, "rb") as f:
        try:
            os.posix_fadvise(f.fileno(), 0, 0, os.POSIX_FADV_SEQUENTIAL)
        except (AttributeError, OSError):
            pass
        while True:
            buf = f.read(chunk_size)
            if not buf:
                break
            h.update(buf)
            total += len(buf)
            if total - released >= release_interval:
                _fadvise_dontneed(f, released, total - released)
                released = total
        if total > released:
            _fadvise_dontneed(f, released, total - released)
    return h.hexdigest(), total


def compute_first64k_sha256(path: Path) -> str:
    _lower_io_priority_once()
    with open(path, "rb") as f:
        buf = f.read(65536)
        _fadvise_dontneed(f, 0, len(buf))
        return hashlib.sha256(buf).hexdigest()


def select_rate_limit_bps(
    policy_relay: dict | None = None,
    override_mbps: float | None = None,
    now_dt: datetime.datetime | None = None,
) -> float:
    """Return upload rate limit in bytes/sec (0.0 means unlimited / full uplink)."""
    if override_mbps is not None:
        return float(override_mbps) * 1024.0 * 1024.0 if override_mbps > 0 else 0.0
    cfg = policy_relay or {}
    night_hours = cfg.get("night_hours_cst") or [0, 7]
    start_h, end_h = int(night_hours[0]), int(night_hours[1])
    cst = datetime.timezone(datetime.timedelta(hours=8))
    dt_now = now_dt or datetime.datetime.now(cst)
    in_night = (start_h <= dt_now.hour < end_h) if start_h < end_h else (dt_now.hour >= start_h or dt_now.hour < end_h)
    raw = cfg.get("night_rate_limit_mbps", 0.0) if in_night else cfg.get("day_rate_limit_mbps", 0.0)
    mbps = float(raw or 0.0)
    if mbps <= 0:
        return 0.0
    return max(0.25, mbps) * 1024.0 * 1024.0


def check_album_backup_active() -> tuple[bool, int]:
    """Read-only check whether OpenList currently has active 139 copy tasks."""
    try:
        r = openlist_request("GET", "/api/task/copy/undone", timeout=8)
        if r.get("code") != 200:
            return False, 0
        items = r.get("data") or []
        active_139 = [
            x for x in items
            if ("to [/139]" in str(x.get("name") or "") or "相册备份" in str(x.get("name") or ""))
            and x.get("state") in (0, 1)
        ]
        return len(active_139) > 0, len(active_139)
    except Exception:
        return False, 0


class TokenBucket:
    def __init__(self, bytes_per_sec: float):
        self.rate = max(65536.0, float(bytes_per_sec))
        self.capacity = max(256 * 1024.0, self.rate * 0.5)
        self.tokens = self.capacity
        self.last = time.monotonic()
        self._lock = threading.Lock()

    def consume(self, nbytes: int) -> None:
        need = float(nbytes)
        while True:
            with self._lock:
                now = time.monotonic()
                elapsed = max(0.0, now - self.last)
                self.last = now
                self.tokens = min(self.capacity, self.tokens + elapsed * self.rate)
                if self.tokens >= need:
                    self.tokens -= need
                    return
                wait = (need - self.tokens) / self.rate
            time.sleep(min(wait, 1.0))


class Cloud139Client:
    """Direct 139 personal_new client with short-lived RO SQLite token reload on 401."""

    def __init__(
        self,
        db_path: Path = OPENLIST_DB,
        personal_host: str = DEFAULT_PERSONAL_HOST,
        timeout: int = 60,
        log_fn: Callable[[str], None] | None = None,
    ):
        self.db_path = Path(db_path)
        self.personal_host = personal_host.rstrip("/")
        self.timeout = timeout
        self.log = log_fn or (lambda _msg: None)
        self._auth = ""
        self._account = ""
        self._client_type = ""
        self.token_reload_count = 0
        self._api_lock = threading.Lock()
        self.reload_token()

    def _get_api_lock(self) -> threading.Lock:
        lk = getattr(self, "_api_lock", None)
        if lk is None:
            lk = threading.Lock()
            self._api_lock = lk
        return lk

    def reload_token(self, trigger_openlist_ping: bool = False) -> bool:
        """Short-lived RO SQLite reload; optionally triggers OpenList read-only ping if unchanged."""
        prev = self._auth
        if trigger_openlist_ping:
            try:
                openlist_request("POST", "/api/fs/list", {"path": "/139", "page": 1, "per_page": 1, "refresh": False}, timeout=15)
                time.sleep(2.0)
            except Exception:
                pass
        auth, account, client_type = load_139_credentials_ro(self.db_path)
        self._auth = auth
        self._account = account
        self._client_type = client_type
        if prev:
            self.token_reload_count += 1
        return auth != prev

    def _yun_client_info(self) -> str:
        ct = "13" if self._client_type == "pc" else "9"
        return f"||{ct}|7.14.0|chrome|120.0.0.0|||windows 10||zh-CN|||dW5kZWZpbmVk||"

    def _is_auth_failure(self, http_code: int, body: dict | None) -> bool:
        if http_code == 401:
            return True
        if not isinstance(body, dict):
            return False
        code = str(body.get("code") or "")
        msg = str(body.get("message") or "").lower()
        if code in ("401", "10002", "0110002", "0100001") or any(
            k in msg for k in ("unauthorized", "token", "鉴权", "登录失效", "认证失败", "auth")
        ):
            return True
        return False

    def post(self, pathname: str, payload: dict, *, _auth_retried: bool = False) -> dict:
        url = self.personal_host + pathname
        body_str = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
        ts = time.strftime("%Y-%m-%d %H:%M:%S")
        rand_str = "".join(random.choices(string.ascii_letters + string.digits, k=16))
        sign = cal_sign(body_str, ts, rand_str)
        headers = {
            "Accept": "application/json, text/plain, */*",
            "Authorization": "Basic " + self._auth,
            "Content-Type": "application/json;charset=UTF-8",
            "Caller": "web",
            "Cms-Device": "default",
            "Mcloud-Channel": "1000101",
            "Mcloud-Client": "10701",
            "Mcloud-Route": "001",
            "Mcloud-Sign": f"{ts},{rand_str},{sign}",
            "Mcloud-Version": "7.14.0",
            "x-DeviceInfo": "||9|7.14.0|chrome|120.0.0.0|||windows 10||zh-CN|||",
            "x-huawei-channelSrc": "10000034",
            "x-inner-ntwk": "2",
            "x-m4c-caller": "PC",
            "x-m4c-src": "10002",
            "x-SvcType": "1",
            "X-Yun-Api-Version": "v1",
            "X-Yun-App-Channel": "10000034",
            "X-Yun-Channel-Source": "10000034",
            "X-Yun-Client-Info": self._yun_client_info(),
            "X-Yun-Module-Type": "100",
            "X-Yun-Svc-Type": "1",
            "Origin": "https://yun.139.com",
            "Referer": "https://yun.139.com/",
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        }
        req = urllib.request.Request(url, data=body_str.encode("utf-8"), headers=headers, method="POST")
        try:
            with _NO_PROXY_OPENER.open(req, timeout=self.timeout) as resp:
                raw = resp.read().decode("utf-8", "replace")
                data = json.loads(raw)
                http_code = resp.status
        except urllib.error.HTTPError as exc:
            raw_err = exc.read(1024).decode("utf-8", "replace")
            try:
                err_json = json.loads(raw_err)
            except Exception:
                err_json = None
            if self._is_auth_failure(exc.code, err_json) and not _auth_retried:
                self.log(f"[139-auth] HTTP {exc.code} on {pathname}; reloading latest token via RO SQLite")
                changed = self.reload_token(trigger_openlist_ping=False)
                if not changed:
                    self.reload_token(trigger_openlist_ping=True)
                return self.post(pathname, payload, _auth_retried=True)
            raise Cloud139Error(f"139_http_{exc.code} on {pathname}")
        except Exception as exc:
            raise Cloud139Error(f"139_net_{type(exc).__name__} on {pathname}")

        if not data.get("success"):
            if self._is_auth_failure(http_code, data) and not _auth_retried:
                self.log(f"[139-auth] business auth error on {pathname}; reloading token via RO SQLite")
                changed = self.reload_token(trigger_openlist_ping=False)
                if not changed:
                    self.reload_token(trigger_openlist_ping=True)
                return self.post(pathname, payload, _auth_retried=True)
            raise Cloud139Error(f"139_api_fail on {pathname}: code={data.get('code')} msg={str(data.get('message'))[:120]}")
        return data

    def list_dir(self, parent_fid: str) -> list[dict]:
        items: list[dict] = []
        cursor = ""
        for _ in range(50):
            res = self.post("/file/list", {
                "parentFileId": parent_fid,
                "pageInfo": {"pageSize": 100, "pageCursor": cursor},
                "orderBy": "updated_at",
                "orderDirection": "DESC",
            })
            d = res.get("data") or {}
            batch = d.get("items") or []
            items.extend(batch)
            cursor = str(d.get("nextPageCursor") or "")
            if not cursor or not batch:
                break
        return items

    def mkdir(self, parent_fid: str, name: str) -> str:
        for it in self.list_dir(parent_fid):
            if it.get("type") == "folder" and it.get("name") == name:
                return str(it["fileId"])
        res = self.post("/file/create", {
            "parentFileId": parent_fid,
            "name": name,
            "description": "",
            "type": "folder",
            "fileRenameMode": "force_rename",
        })
        fid = str((res.get("data") or {}).get("fileId") or "")
        if not fid:
            for it in self.list_dir(parent_fid):
                if it.get("type") == "folder" and it.get("name") == name:
                    return str(it["fileId"])
            raise Cloud139Error(f"mkdir_missing_fileid:{name}")
        return fid

    def resolve_path(self, cloud_path: str, create_missing: bool = False) -> str:
        """Resolve '/139/家庭影院/...' or '/家庭影院/...' to 139 folder fileId."""
        p = str(cloud_path or "").strip()
        if p.startswith("/139/"):
            p = p[4:]
        elif p == "/139":
            p = "/"
        parts = [seg for seg in p.split("/") if seg]
        cur_fid = "/"
        for seg in parts:
            children = self.list_dir(cur_fid)
            hit = next((x for x in children if x.get("type") == "folder" and x.get("name") == seg), None)
            if hit:
                cur_fid = str(hit["fileId"])
            elif create_missing:
                cur_fid = self.mkdir(cur_fid, seg)
            else:
                raise Cloud139Error(f"path_not_found:{seg}")
        return cur_fid

    def rename_item(self, file_id: str, new_name: str) -> None:
        self.post("/file/update", {
            "fileId": str(file_id),
            "name": str(new_name),
            "description": "",
        })

    def move_items(self, file_ids: list[str], to_parent_fid: str) -> None:
        self.post("/file/batchMove", {
            "fileIds": list(file_ids),
            "toParentFileId": to_parent_fid,
        })

    def trash_items(self, file_ids: list[str]) -> None:
        self.post("/recyclebin/batchTrash", {"fileIds": list(file_ids)})

    def get_download_url(self, file_id: str) -> str:
        res = self.post("/file/getDownloadUrl", {"fileId": str(file_id)})
        d = res.get("data") or {}
        cdn_url = str(d.get("cdnUrl") or "")
        if cdn_url and bool(d.get("cdnSwitch")):
            return cdn_url
        return str(d.get("url") or "")

    def get_upload_urls(self, file_id: str, upload_id: str, part_infos: list[dict]) -> list[dict]:
        res = self.post("/file/getUploadUrl", {
            "fileId": file_id,
            "uploadId": upload_id,
            "partInfos": part_infos,
            "commonAccountInfo": {"account": self._account, "accountType": 1},
        })
        return list((res.get("data") or {}).get("partInfos") or [])

    def _put_part_stream(
        self,
        upload_url: str,
        local_path: Path,
        offset: int,
        part_size: int,
        bucket: TokenBucket | None = None,
        timeout: int = 300,
    ) -> None:
        parsed = urllib.parse.urlsplit(upload_url)
        host = parsed.hostname
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        target = parsed.path + (f"?{parsed.query}" if parsed.query else "")
        conn_cls = http.client.HTTPSConnection if parsed.scheme == "https" else http.client.HTTPConnection
        conn = conn_cls(host, port, timeout=timeout)
        try:
            conn.putrequest("PUT", target)
            conn.putheader("Content-Type", "application/octet-stream")
            conn.putheader("Origin", "https://yun.139.com")
            conn.putheader("Referer", "https://yun.139.com/")
            conn.putheader("Content-Length", str(part_size))
            conn.endheaders()
            rem = part_size
            released_from = offset
            with open(local_path, "rb") as f:
                f.seek(offset)
                while rem > 0:
                    chunk = f.read(min(256 * 1024, rem))
                    if not chunk:
                        raise EOFError("local_file_truncated_during_upload")
                    if bucket is not None:
                        bucket.consume(len(chunk))
                    conn.send(chunk)
                    rem -= len(chunk)
                    current_end = offset + part_size - rem
                    if current_end - released_from >= 4 * 1024 * 1024:
                        _fadvise_dontneed(f, released_from, current_end - released_from)
                        released_from = current_end
                if offset + part_size > released_from:
                    _fadvise_dontneed(f, released_from, offset + part_size - released_from)
            resp = conn.getresponse()
            body = resp.read(4096)
            if resp.status == 200:
                return
            if resp.status == 403:
                txt = body.decode("utf-8", "replace")
                if "RequestExpired" in txt or "Request has expired" in txt:
                    raise UploadURLExpiredError("eos_part_url_expired")
            raise Cloud139Error(f"eos_put_http_{resp.status}")
        finally:
            conn.close()

    def upload_file_resumable(
        self,
        local_path: Path,
        parent_fid: str,
        remote_name: str,
        *,
        checkpoint_path: Path,
        part_size_bytes: int = 100 * 1024 * 1024,
        rate_limit_bps: float | None = None,
        banned_hashes: set[str] | None = None,
        yield_to_album_backup: bool = True,
        yield_max_wait_sec: int = 1800,
        stop_after_parts: int | None = None,
        part_concurrency: int = 1,
    ) -> dict:
        """Resumable multipart upload to 139 personal_new with SHA256 rapid-upload,
        per-part checkpointing, EOS 403 URL renewal, 401 token reload, and OpenList copy-task yield."""
        local_path = Path(local_path)
        if not local_path.is_file():
            raise FileNotFoundError(str(local_path))

        started_t = time.monotonic()
        ckpt = {}
        if checkpoint_path.is_file():
            try:
                ckpt = json.loads(checkpoint_path.read_text(encoding="utf-8"))
            except Exception:
                ckpt = {}

        st = local_path.stat()
        if ckpt.get("local_size") == st.st_size and ckpt.get("local_mtime_ns") == st.st_mtime_ns and ckpt.get("sha256"):
            full_hash = str(ckpt["sha256"])
            size = int(st.st_size)
        else:
            full_hash, size = compute_file_sha256(local_path)
            ckpt = {}

        if banned_hashes and full_hash in banned_hashes:
            raise HashBannedError(f"139_hash_banned:{full_hash[:16]}")

        eff_part_size = max(5 * 1024 * 1024, int(part_size_bytes))
        if size > 30 * (1024 ** 3) and eff_part_size < 512 * 1024 * 1024:
            eff_part_size = 512 * 1024 * 1024

        resuming = (
            bool(ckpt.get("file_id"))
            and bool(ckpt.get("upload_id"))
            and ckpt.get("sha256") == full_hash
            and ckpt.get("local_size") == size
            and ckpt.get("parent_fid") == parent_fid
            and ckpt.get("remote_name") == remote_name
            and int(ckpt.get("part_size") or 0) > 0
        )
        if resuming:
            eff_part_size = int(ckpt["part_size"])

        num_parts = max(1, (size + eff_part_size - 1) // eff_part_size) if size > 0 else 1
        all_parts = []
        for idx in range(num_parts):
            offset = idx * eff_part_size
            psize = min(size - offset, eff_part_size) if size > 0 else 0
            all_parts.append({
                "partNumber": idx + 1,
                "partSize": psize,
                "parallelHashCtx": {"partOffset": offset},
            })

        completed: set[int] = set()
        initial_urls: dict[int, str] = {}
        rapid_upload = False
        file_id = ""
        upload_id = ""
        final_remote_name = remote_name

        if resuming:
            file_id = str(ckpt["file_id"])
            upload_id = str(ckpt["upload_id"])
            final_remote_name = str(ckpt.get("final_remote_name") or remote_name)
            completed = {int(x) for x in (ckpt.get("completed_parts") or [])}
            self.log(f"[139-resume] resuming {remote_name} ({len(completed)}/{num_parts} parts already done)")
        else:
            first_batch = all_parts[:100]
            res = self.post("/file/create", {
                "contentHash": full_hash,
                "contentHashAlgorithm": "SHA256",
                "contentType": "application/octet-stream",
                "parallelUpload": False,
                "partInfos": first_batch,
                "size": size,
                "parentFileId": parent_fid,
                "name": remote_name,
                "type": "file",
                "fileRenameMode": "auto_rename",
            })
            d = res.get("data") or {}
            file_id = str(d.get("fileId") or "")
            upload_id = str(d.get("uploadId") or "")
            final_remote_name = str(d.get("fileName") or remote_name)
            if d.get("exist") or d.get("rapidUpload") or not d.get("partInfos"):
                rapid_upload = True
            else:
                for pi in (d.get("partInfos") or []):
                    initial_urls[int(pi["partNumber"])] = str(pi["uploadUrl"])
                ckpt = {
                    "schema": 1,
                    "local_path": str(local_path),
                    "local_size": size,
                    "local_mtime_ns": st.st_mtime_ns,
                    "sha256": full_hash,
                    "parent_fid": parent_fid,
                    "remote_name": remote_name,
                    "final_remote_name": final_remote_name,
                    "file_id": file_id,
                    "upload_id": upload_id,
                    "part_size": eff_part_size,
                    "parts_total": num_parts,
                    "completed_parts": [],
                    "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S+08:00"),
                }
                _atomic_write_json(checkpoint_path, ckpt, mode=0o600)

        parts_resumed = len(completed)
        parts_uploaded_now = 0
        bytes_uploaded_now = 0
        url_refreshes = 0
        workers = 1 if stop_after_parts is not None else max(1, min(3, int(part_concurrency or 1)))
        url_lock = threading.Lock()
        ckpt_lock = threading.Lock()

        if not rapid_upload:
            bucket = TokenBucket(rate_limit_bps) if (rate_limit_bps and rate_limit_bps > 0) else None
            pending_parts = [p for p in all_parts if p["partNumber"] not in completed]

            def _refresh_batch_urls_locked(target_parts: list[dict]) -> None:
                if not target_parts:
                    return
                with self._get_api_lock():
                    refreshed = self.get_upload_urls(file_id, upload_id, target_parts)
                for pi in refreshed:
                    initial_urls[int(pi["partNumber"])] = str(pi["uploadUrl"])

            def _upload_one_part(batch: list[dict], bi: int, part: dict) -> None:
                nonlocal parts_uploaded_now, bytes_uploaded_now, url_refreshes
                pnum = int(part["partNumber"])
                offset = int(part["parallelHashCtx"]["partOffset"])
                psize = int(part["partSize"])

                if yield_to_album_backup:
                    waited = 0
                    while waited < yield_max_wait_sec:
                        busy, cnt = check_album_backup_active()
                        if not busy:
                            break
                        self.log(f"[139-yield] OpenList copy tasks active ({cnt} copy tasks to /139); yielding 15s before part {pnum}/{num_parts}")
                        time.sleep(15)
                        waited += 15

                pt0 = time.monotonic()
                for attempt in range(1, 5):
                    with url_lock:
                        u_url = initial_urls.get(pnum, "")
                        if not u_url:
                            rem_parts = [x for x in batch if int(x["partNumber"]) not in completed]
                            _refresh_batch_urls_locked(rem_parts or batch[bi:])
                            u_url = initial_urls.get(pnum, "")
                    try:
                        self._put_part_stream(u_url, local_path, offset, psize, bucket=bucket)
                        break
                    except UploadURLExpiredError:
                        with url_lock:
                            if initial_urls.get(pnum, "") == u_url:
                                url_refreshes += 1
                                self.log(f"[139-eos-renew] part {pnum}/{num_parts} URL expired (403); refreshing remaining batch URLs")
                                rem_parts = [x for x in batch if int(x["partNumber"]) not in completed]
                                _refresh_batch_urls_locked(rem_parts or batch[bi:])
                        if attempt == 4:
                            raise
                    except Exception as exc:
                        if attempt == 4:
                            raise Cloud139Error(f"part_{pnum}_failed:{type(exc).__name__}:{exc}")
                        time.sleep(min(30, 2 ** attempt))

                dt_p = max(0.01, time.monotonic() - pt0)
                with ckpt_lock:
                    completed.add(pnum)
                    parts_uploaded_now += 1
                    bytes_uploaded_now += psize
                    ckpt["completed_parts"] = sorted(completed)
                    ckpt["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S+08:00")
                    _atomic_write_json(checkpoint_path, ckpt, mode=0o600)
                self.log(
                    f"[139-part] {remote_name} part {pnum}/{num_parts} ({psize / 1e6:.1f} MB) in {dt_p:.1f}s "
                    f"({(psize / 1e6) / dt_p:.2f} MB/s, workers={workers})"
                )

            for bstart in range(0, len(pending_parts), 100):
                batch = pending_parts[bstart:bstart + 100]
                with url_lock:
                    missing_url_parts = [p for p in batch if p["partNumber"] not in initial_urls]
                    if missing_url_parts:
                        _refresh_batch_urls_locked(missing_url_parts)

                if workers == 1:
                    for bi, part in enumerate(batch):
                        _upload_one_part(batch, bi, part)
                        if stop_after_parts is not None and parts_uploaded_now >= stop_after_parts:
                            return {
                                "status": "PARTIAL_CHECKPOINT",
                                "file_id": file_id,
                                "upload_id": upload_id,
                                "file_name": final_remote_name,
                                "size": size,
                                "sha256": full_hash,
                                "parts_total": num_parts,
                                "parts_completed": len(completed),
                                "parts_uploaded_now": parts_uploaded_now,
                                "parts_resumed": parts_resumed,
                                "url_refreshes": url_refreshes,
                                "checkpoint_path": str(checkpoint_path),
                            }
                else:
                    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
                        futs = [pool.submit(_upload_one_part, batch, bi, part) for bi, part in enumerate(batch)]
                        for fut in futs:
                            fut.result()

            self.post("/file/complete", {
                "contentHash": full_hash,
                "contentHashAlgorithm": "SHA256",
                "fileId": file_id,
                "uploadId": upload_id,
            })

        try:
            checkpoint_path.unlink(missing_ok=True)
        except OSError:
            pass

        elapsed = max(0.01, time.monotonic() - started_t)
        eff_bytes = bytes_uploaded_now if bytes_uploaded_now > 0 else size
        self.log(
            f"[139-done] {final_remote_name} rapid={rapid_upload} uploaded_now={bytes_uploaded_now / 1e6:.1f} MB "
            f"in {elapsed:.1f}s ({(eff_bytes / 1e6) / elapsed:.2f} MB/s, workers={workers})"
        )
        return {
            "status": "UPLOADED",
            "file_id": file_id,
            "file_name": final_remote_name,
            "size": size,
            "sha256": full_hash,
            "rapid_upload": rapid_upload,
            "parts_total": num_parts,
            "parts_uploaded_now": parts_uploaded_now,
            "parts_resumed": parts_resumed,
            "bytes_uploaded_now": bytes_uploaded_now,
            "url_refreshes": url_refreshes,
            "part_concurrency": workers,
            "elapsed_sec": round(elapsed, 2),
            "avg_mbps": round((eff_bytes / (1024 * 1024)) / elapsed, 2) if eff_bytes > 0 else 0.0,
            "avg_MBps": round((eff_bytes / 1e6) / elapsed, 2) if eff_bytes > 0 else 0.0,
        }


def verify_139_uploaded_file(
    client: Cloud139Client,
    parent_fid: str,
    remote_name: str,
    expected_size: int,
    openlist_vpath: str,
    *,
    expected_first64k_sha256: str | None = None,
) -> dict:
    """Strong post-upload verification:
    1. Direct 139 /hcy/file/list confirms file exists & exact byte size == expected_size.
    2. Bounded 64 KiB Range GET probe via OpenList confirms real bytes, non-HTML,
       Content-Range total == expected_size, and NOT 266,983B restricted clip.
    """
    items = client.list_dir(parent_fid)
    hit = next((x for x in items if x.get("type") != "folder" and x.get("name") == remote_name), None)
    if not hit:
        return {"ok": False, "reason": "remote_not_found_after_upload", "restricted": False}
    remote_size = int(hit.get("size") or 0)
    if remote_size != int(expected_size):
        return {
            "ok": False,
            "reason": f"size_mismatch:remote={remote_size}:local={expected_size}",
            "remote_size": remote_size,
            "expected_size": expected_size,
            "file_id": str(hit.get("fileId") or ""),
            "restricted": False,
        }

    file_id = str(hit.get("fileId") or "")
    raw_url = ""
    try:
        raw_url = client.get_download_url(file_id)
    except Exception:
        raw_url = ""
    if not raw_url:
        parent_vpath = os.path.dirname(openlist_vpath.rstrip("/"))
        grandparent_vpath = os.path.dirname(parent_vpath.rstrip("/"))
        if grandparent_vpath and grandparent_vpath != "/":
            openlist_request("POST", "/api/fs/list", {"path": grandparent_vpath, "page": 1, "per_page": 200, "refresh": True}, timeout=20)
        openlist_request("POST", "/api/fs/list", {"path": parent_vpath, "page": 1, "per_page": 200, "refresh": True}, timeout=20)
        g = openlist_request("POST", "/api/fs/get", {"path": openlist_vpath, "password": ""}, timeout=20)
        raw_url = str((g.get("data") or {}).get("raw_url") or "")
        if g.get("code") != 200 or not raw_url:
            return {
                "ok": False,
                "reason": "download_url_unavailable",
                "file_id": file_id,
                "remote_size": remote_size,
                "restricted": False,
            }

    range_end = min(65535, max(0, expected_size - 1))
    req = urllib.request.Request(
        raw_url,
        headers={"Range": f"bytes=0-{range_end}", "User-Agent": "Mozilla/5.0"},
        method="GET",
    )
    try:
        with _NO_PROXY_OPENER.open(req, timeout=30) as resp:
            status = resp.status
            ctype = str(resp.headers.get("Content-Type") or "").lower()
            crange = str(resp.headers.get("Content-Range") or "")
            sample = resp.read(65536)
    except Exception as exc:
        return {
            "ok": False,
            "reason": f"range_probe_error:{type(exc).__name__}",
            "file_id": str(hit.get("fileId") or ""),
            "remote_size": remote_size,
            "restricted": False,
        }

    if status not in (200, 206) or not sample:
        return {"ok": False, "reason": f"range_bad_status:{status}:bytes={len(sample)}", "restricted": False}
    if "text/html" in ctype or sample[:32].lstrip().lower().startswith((b"<!doctype", b"<html")):
        return {"ok": False, "reason": "range_returned_html", "restricted": False}

    cr_total = None
    m_cr = re.search(r"/(\d+)$", crange.strip())
    if m_cr:
        cr_total = int(m_cr.group(1))

    sample_sha = hashlib.sha256(sample).hexdigest()
    if (
        sample_sha == RESTRICTED_CLIP_FIRST64K_SHA256
        or (cr_total == RESTRICTED_CLIP_BYTES and expected_size != RESTRICTED_CLIP_BYTES)
    ):
        return {
            "ok": False,
            "reason": "cloud_restricted_266983B_detected",
            "restricted": True,
            "file_id": str(hit.get("fileId") or ""),
            "remote_size": remote_size,
            "content_range_total": cr_total,
            "first64k_sha256": sample_sha,
        }

    if cr_total is not None and cr_total != expected_size:
        return {
            "ok": False,
            "reason": f"content_range_mismatch:cr={cr_total}:expected={expected_size}",
            "restricted": False,
            "file_id": str(hit.get("fileId") or ""),
        }

    if expected_first64k_sha256 and sample_sha != expected_first64k_sha256:
        return {
            "ok": False,
            "reason": "first64k_sha256_mismatch",
            "restricted": False,
            "file_id": str(hit.get("fileId") or ""),
        }

    return {
        "ok": True,
        "restricted": False,
        "file_id": str(hit.get("fileId") or ""),
        "file_name": remote_name,
        "remote_size": remote_size,
        "expected_size": expected_size,
        "http_status": status,
        "sampled_bytes": len(sample),
        "content_range_total": cr_total,
        "first64k_sha256": sample_sha,
    }
