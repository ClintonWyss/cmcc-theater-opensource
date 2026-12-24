"""Project-scoped policy, write serialization and read-only media checks.

Media probes are bounded; deletion verification streams full objects without storing them.
No player URL is changed by these checks.
"""
import contextlib
import errno
import fcntl
import functools
import hashlib
import json
import os
import re
import stat
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

PROJECT = os.environ.get("FT_PROJECT_ROOT") or os.environ.get("FT_BASE_DIR") or os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_WRITER_LOCAL = threading.local()


class WriterLockBusy(TimeoutError):
    """The global _fill/writer.lock is held by another writer."""


class SharedLockBusy(TimeoutError):
    """A shared _fill/locks/*.lock file is held by another process."""


def _fill_dir():
    """Resolve the shared _fill mount visible to host cron and ft-worker."""
    raw = os.environ.get("FT_FILL_DIR") or os.environ.get("FT_STATE_DIR")
    if raw:
        return raw
    root = os.environ.get("FT_PROJECT_ROOT") or os.environ.get("FT_BASE_DIR") or PROJECT
    return os.path.join(root, "_fill")


def _validate_lock_name(lock_name):
    name = str(lock_name or "")
    if (not name or "/" in name or "\\" in name or "\x00" in name
            or name in (".", "..") or name.startswith(".")):
        raise ValueError("invalid_shared_lock_name")
    return name


def shared_locks_dir(create=True):
    """Return <FT_FILL_DIR>/locks, creating it as a non-symlink 0700 directory."""
    directory = os.path.join(_fill_dir(), "locks")
    if create:
        os.makedirs(directory, mode=0o700, exist_ok=True)
        try:
            st = os.lstat(directory)
        except OSError as exc:
            raise PermissionError("shared_locks_dir_unavailable") from exc
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            raise PermissionError("shared_locks_dir_not_regular_directory")
        flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
        dfd = os.open(directory, flags)
        try:
            if stat.S_IMODE(os.fstat(dfd).st_mode) != 0o700:
                os.fchmod(dfd, 0o700)
        finally:
            os.close(dfd)
    return directory


def shared_lock_path(lock_name, create=True):
    """Return the cross-container lock path under _fill/locks/ (0700 dir)."""
    name = _validate_lock_name(lock_name)
    return os.path.join(shared_locks_dir(create=create), name)


@contextlib.contextmanager
def acquire_lock_file(path, blocking=False, timeout=0.0):
    """Open a lock file with O_NOFOLLOW (0600) and hold an exclusive flock."""
    target = os.fspath(path)
    parent = os.path.dirname(os.path.abspath(target))
    if parent:
        os.makedirs(parent, mode=0o700, exist_ok=True)
        pst = os.lstat(parent)
        if stat.S_ISLNK(pst.st_mode) or not stat.S_ISDIR(pst.st_mode):
            raise PermissionError("shared_lock_parent_not_regular_directory")
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(target, flags, 0o600)
    except OSError as exc:
        if getattr(exc, "errno", None) == errno.ELOOP:
            raise PermissionError("shared_lock_symlink_rejected") from exc
        raise
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise PermissionError("shared_lock_not_regular_file")
        try:
            if stat.S_IMODE(st.st_mode) != 0o600:
                os.fchmod(fd, 0o600)
        except OSError:
            pass
        if blocking:
            fcntl.flock(fd, fcntl.LOCK_EX)
        else:
            deadline = time.monotonic() + max(0.0, float(timeout or 0.0))
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise SharedLockBusy("shared_lock_busy:" + os.path.basename(target)) from None
                    time.sleep(min(0.05, max(0.0, deadline - time.monotonic())))
        try:
            yield fd
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
    finally:
        os.close(fd)


@contextlib.contextmanager
def acquire_shared_lock(lock_name, blocking=False, timeout=0.0):
    """Acquire an exclusive lock named under the shared _fill/locks/ directory."""
    path = shared_lock_path(lock_name)
    with acquire_lock_file(path, blocking=blocking, timeout=timeout) as fd:
        yield fd


def shared_lock_busy(lock_path):
    """Read-only probe: True when another process holds flock on lock_path."""
    if not lock_path:
        return False
    target = os.fspath(lock_path)
    if not os.path.exists(target):
        return False
    try:
        fd = os.open(target, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError:
        return False
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(fd, fcntl.LOCK_UN)
            return False
        except BlockingIOError:
            return True
    finally:
        os.close(fd)
KNOWN_RESTRICTED_HASHES = {
    # 139 云盘视频类合规屏蔽短片 warning/hw-warning.mp4 (266,983 bytes)
    "b4c0a485aad6e158370dcab7e0bfb1bda35499b92f290da65bdf626dc26587e1",
    # 139 云盘 .iso/文档类合规屏蔽提示 warning/hw-warning.docx (13,965 bytes)
    "348574ad2d57f6af59ef7e75114546bc5dfe11e0ee19441625fff1034a024800",
}
NOTICE_NAME = "/_unaired_notice.mp4"


def morning_pipeline_busy(lock_path=None):
    """Return True if ft_morning_pipeline.py currently holds its lock in another process.

    Child steps launched by ft_morning_pipeline.py inherit FT_PIPELINE_ACTIVE=1 and
    are never blocked by this check. The default lock lives under _fill/locks/
    so host cron and the ft-worker container observe the same holder.
    """
    if os.environ.get("FT_PIPELINE_ACTIVE") == "1":
        return False
    if lock_path is None:
        lock_path = shared_lock_path("ft_morning_pipeline.lock", create=False)
    try:
        return shared_lock_busy(lock_path)
    except OSError:
        return False


class PolicyError(ValueError):
    """The deployed policy cannot safely be interpreted."""


def load_policy(project=None):
    defaults = {"backup_enabled": False, "manifest_export_enabled": False,
                "content_audit_limit": 48, "content_audit_budget_seconds": 75,
                "content_recheck_hours": 24, "snapshot_max_age_hours": 30}
    try:
        with open(os.path.join(project or PROJECT, "ft_policy.json"), encoding="utf-8") as f:
            policy = json.load(f)
    except (OSError, ValueError, UnicodeError) as e:
        raise PolicyError("策略文件不可读取或解析: " + type(e).__name__) from None
    if not isinstance(policy, dict):
        raise PolicyError("策略必须是对象")
    for key in ("backup_enabled", "offsite_config_backup_enabled"):
        if type(policy.get(key)) is not bool:
            raise PolicyError("策略缺少布尔字段或类型错误: " + key)
    for key, value in policy.items():
        if (key.endswith("_enabled") or key in ("preserve_future_placeholders", "playback_auth_migration")) and type(value) is not bool:
            raise PolicyError("策略布尔字段类型错误: " + key)
    for key in ("content_audit_limit", "content_audit_budget_seconds", "content_recheck_hours", "snapshot_max_age_hours"):
        if key in policy and (type(policy[key]) not in (int, float) or not 0 < policy[key] < float("inf")):
            raise PolicyError("策略数值字段错误: " + key)
    defaults.update(policy)
    return defaults


def _proc_parent(pid):
    try:
        with open(f"/proc/{pid}/stat") as f:
            fields = f.read().rsplit(")", 1)[1].split()
        return int(fields[1]), fields[19]
    except (OSError, ValueError, IndexError):
        pass
    # POSIX / macOS fallback when /proc is unavailable (dev/CI hosts).
    try:
        env = dict(os.environ, LC_ALL="C")
        proc = subprocess.run(
            ["ps", "-o", "ppid=,lstart=", "-p", str(int(pid))],
            capture_output=True,
            text=True,
            timeout=2,
            env=env,
        )
        if proc.returncode != 0:
            return None, None
        line = proc.stdout.strip()
        if not line:
            return None, None
        parts = line.split(None, 1)
        if len(parts) != 2 or not parts[0].isdigit():
            return None, None
        start_sig = hashlib.sha256(parts[1].strip().encode("utf-8")).hexdigest()[:16]
        return int(parts[0]), start_sig
    except (OSError, subprocess.SubprocessError, ValueError):
        return None, None


def build_writer_owner_token(pid=None):
    """Build a verifiable FT_WRITER_OWNER token for the current lock holder."""
    target_pid = os.getpid() if pid is None else int(pid)
    _parent, started = _proc_parent(target_pid)
    if not started:
        return ""
    return f"{target_pid}:{started}"


def _writer_lock_path():
    state_dir = os.environ.get("FT_STATE_DIR")
    if state_dir:
        return os.path.join(state_dir, "writer.lock")
    root = os.environ.get("FT_PROJECT_ROOT") or os.environ.get("FT_BASE_DIR") or PROJECT
    return os.path.join(root, "_fill", "writer.lock")


def _inherited_writer():
    raw = os.environ.get("FT_WRITER_OWNER", "").split(":", 1)
    if len(raw) != 2 or not raw[0].isdigit() or not raw[1]:
        return False
    owner = int(raw[0])
    pid = os.getpid()
    if pid == owner:
        # Environment variables are process-wide. Only the acquiring thread may
        # reenter; a sibling thread must acquire its own flock and wait.
        return getattr(_WRITER_LOCAL, "owner_pid", None) == pid
    if _proc_parent(owner)[1] != raw[1]:
        return False
    for _ in range(64):
        if pid == owner:
            return True
        pid, _start = _proc_parent(pid)
        if not pid or pid <= 1:
            break
    return False


@contextlib.contextmanager
def mutation_lock(timeout=90):
    """One writer among project scripts; synchronous children inherit the lease.

    A detached child whose owner has exited must reacquire. No scheduler, player,
    cloud object or other Docker project is stopped to acquire this lock.
    """
    if _inherited_writer():
        yield
        return
    lock_path = _writer_lock_path()
    os.makedirs(os.path.dirname(lock_path), exist_ok=True)
    with open(lock_path, "a+") as lock:
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise WriterLockBusy("家庭影院写入阶段繁忙，稍后重试")
                time.sleep(0.2)
        previous = os.environ.get("FT_WRITER_OWNER")
        previous_local = getattr(_WRITER_LOCAL, "owner_pid", None)
        owner_tok = build_writer_owner_token(os.getpid())
        if owner_tok:
            os.environ["FT_WRITER_OWNER"] = owner_tok
        _WRITER_LOCAL.owner_pid = os.getpid()
        try:
            yield
        finally:
            _WRITER_LOCAL.owner_pid = previous_local
            if previous is None:
                os.environ.pop("FT_WRITER_OWNER", None)
            else:
                os.environ["FT_WRITER_OWNER"] = previous
            fcntl.flock(lock, fcntl.LOCK_UN)


def serialized_main(function):
    @functools.wraps(function)
    def wrapped(*args, **kwargs):
        try:
            with mutation_lock():
                return function(*args, **kwargs)
        except TimeoutError as e:
            print(str(e), flush=True)
            return 75
    return wrapped


def serial_api_request(function):
    @functools.wraps(function)
    def wrapped(self, method, path, *args, **kwargs):
        fs_writes = {"/api/fs/remove": ("dir",), "/api/fs/move": ("src_dir", "dst_dir"),
                     "/api/fs/copy": ("src_dir", "dst_dir"), "/api/fs/rename": ("path",),
                     "/api/fs/mkdir": ("path",)}
        if method.upper() == "POST" and path in fs_writes:
            payload = kwargs.get("payload", kwargs.get("data", args[0] if args else None))
            validate_cloud_write_scope(payload, fs_writes[path])
        writes = method.upper() in ("PATCH", "PUT", "DELETE")
        writes = writes or (method.upper() == "POST" and (
            path.rstrip("/") == "/tasks" or path.endswith("/run") or
            path.endswith("/lsdir-cache/refresh") or path.endswith("/strm/generate") or
            path in ("/api/fs/remove", "/api/fs/move", "/api/fs/rename", "/api/fs/copy", "/api/fs/mkdir")
        ))
        if writes:
            with mutation_lock():
                return function(self, method, path, *args, **kwargs)
        return function(self, method, path, *args, **kwargs)
    return wrapped


def _cloud_root_dir():
    from . import ft_env

    raw = str(ft_env.cloud_root() or "/家庭影院").strip()
    if not raw.startswith("/"):
        raw = "/" + raw
    normalized = "/" + raw.strip("/")
    if normalized == "/" or ".." in normalized.split("/"):
        raise ValueError("FT_CLOUD_ROOT 必须指向明确的非根目录")
    return normalized


def _cloud_write_root():
    from . import ft_env

    mount = "/" + str(ft_env.cloud_mount_139() or "/139").strip().strip("/")
    if mount == "/" or ".." in mount.split("/"):
        raise ValueError("FT_CLOUD_MOUNT_139 必须指向明确的非根目录")
    root = _cloud_root_dir()
    if root == mount or root.startswith(mount + "/"):
        return root
    return mount + root


def validate_cloud_write_scope(payload, fields):
    """A project helper must not write other cloud roots or local photo mounts."""
    if not isinstance(payload, dict):
        raise ValueError("缺少文件操作参数，拒绝跨项目写入")
    allowed_root = _cloud_write_root()
    for field in fields:
        value = str(payload.get(field) or "")
        parts = value.split("/")
        if not (value == allowed_root or value.startswith(allowed_root + "/")) or ".." in parts:
            raise ValueError(f"文件写入范围仅限 {allowed_root}")
    leaves = list(payload.get("names") or [])
    if "name" in payload:
        leaves.append(payload["name"])
    if any(not isinstance(n, str) or n in ("", ".", "..") or "/" in n for n in leaves):
        raise ValueError("文件名必须是当前目录内的单一名称")


def snapshot_status(path, max_age_hours=30, allow_legacy=False):
    """Require data/meta checksum agreement; atomic metadata is the commit marker."""
    try:
        age = (time.time() - os.path.getmtime(path)) / 3600
        with open(path, "rb") as f:
            raw = f.read()
        meta_path = path + ".meta.json"
        if not os.path.exists(meta_path) and allow_legacy:
            with open(path + ".errs", encoding="utf-8") as f:
                errors = json.load(f)
            return not errors and age <= max_age_hours, "legacy", {}
        with open(meta_path, encoding="utf-8") as f:
            meta = json.load(f)
        attempt_path = path + ".attempt.json"
        if os.path.exists(attempt_path):
            with open(attempt_path, encoding="utf-8") as f:
                attempt = json.load(f)
            if attempt.get("complete") is not True and float(attempt.get("finished_at") or 0) >= float(meta.get("finished_at") or 0):
                return False, "最近一次快照失败，禁止依赖旧结果清理", meta
        from . import ft_env

        expected_root = _cloud_root_dir()
        mount = "/" + str(ft_env.cloud_mount_139() or "/139").strip().strip("/")
        accepted_roots = {expected_root}
        if expected_root.startswith(mount + "/"):
            accepted_roots.add(expected_root[len(mount):])
        good = (meta.get("complete") is True and not meta.get("errors") and
                meta.get("root") in accepted_roots and
                meta.get("sha256") == hashlib.sha256(raw).hexdigest() and
                0 <= age <= max_age_hours)
        return good, "ok" if good else "快照不完整、校验不符或已过期", meta
    except (OSError, ValueError, TypeError) as e:
        return False, "缺少完整快照证明: " + type(e).__name__, {}


def snapshot_guard(path=None):
    return snapshot_status(path or os.path.join(PROJECT, "_fill", "sizes139.json"),
                           load_policy()["snapshot_max_age_hours"])


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def _open_response(url, headers, timeout):
    try:
        return urllib.request.build_opener(NoRedirect).open(
            urllib.request.Request(url, headers=headers), timeout=max(0.1, timeout))
    except urllib.error.HTTPError as e:
        return e


def _initial_request(url, local):
    p = urllib.parse.urlsplit(url)
    if p.scheme not in ("http", "https") or not p.hostname:
        raise ValueError("invalid playback URL")
    safe_path = urllib.parse.quote(p.path, safe="/:@!$&'()*+,;=-._~%")
    safe_query = urllib.parse.quote(p.query, safe="=&/:@!$&()*+,;=-._~%?") if p.query else ""
    headers = {"Range": "bytes=0-0", "X-FT-Probe": "1"}
    from lib.ft_env import casx_origin, mv_domain
    if local and p.hostname == mv_domain():
        headers.update({"Host": p.netloc, "X-Forwarded-Proto": "https"})
        url = casx_origin() + safe_path + ("?" + safe_query if safe_query else "")
    else:
        url = urllib.parse.urlunsplit((p.scheme, p.netloc, safe_path, safe_query, ""))
    return url, headers


def probe_link(url, timeout=10, local=False):
    """First hop only: never mistake a successful notice video for a cloud file."""
    try:
        url, headers = _initial_request(url, local)
        with _open_response(url, headers, timeout) as r:
            location = r.headers.get("Location") or ""
            if urllib.parse.urlsplit(location).path == NOTICE_NAME:
                return 404
            if 300 <= r.code < 400:
                return r.code if _cloud_destination(location) else "untrusted_redirect"
            return r.code
    except Exception as e:
        return type(e).__name__


def _cloud_destination(url):
    p = urllib.parse.urlsplit(url)
    host = (p.hostname or "").lower()
    if host == "download4.caiyun.feixin.10086.cn":
        try:
            return (p.scheme == "https" and p.username is None and p.password is None
                    and p.port in (None, 443))
        except ValueError:
            return False
    return p.scheme == "https" and (
        host.endswith(".cmecloud.cn")
        or host == "mcloud.139.com"
        or host.endswith(".mcloud.139.com")
        or host in ("yun.139.com", "caiyun.139.com")
    )


def _total_size(headers, code):
    m = re.fullmatch(r"bytes\s+\d+-\d+/(\d+)", headers.get("Content-Range", ""), re.I)
    if m:
        return int(m.group(1))
    value = headers.get("Content-Length", "")
    return int(value) if code == 200 and value.isdigit() else 0


_MEDIA_MAGIC_PREFIXES = (
    b"\x1a\x45\xdf\xa3",  # Matroska / WebM (EBML)
    b"FLV\x01",              # FLV
    b"\x00\x00\x01\xba",  # MPEG-PS
    b"\x00\x00\x01\xb3",  # MPEG video sequence
    b"OggS",                  # Ogg
    b"\x30\x26\xb2\x75",  # ASF / WMV
    b".RMF",                  # RealMedia
)


def _is_media_magic(head):
    """Return True if initial bytes match a genuine video/media container header."""
    if not head or len(head) < 12:
        return False
    low = head[:16].lstrip().lower()
    if low.startswith((b"%pdf", b"<html", b"<!doc", b"<?xml", b"{")):
        return False
    if any(head.startswith(p) for p in _MEDIA_MAGIC_PREFIXES):
        return True
    if head[4:8] in (b"ftyp", b"moov", b"mdat", b"wide", b"free"):
        return True
    if head[:4] == b"RIFF" and head[8:12] in (b"AVI ", b"WAVE"):
        return True
    if head[0] == 0x47 and (len(head) >= 189 and head[188] == 0x47):
        return True
    if len(head) >= 197 and head[4] == 0x47 and head[196] == 0x47:
        return True  # Blu-ray M2TS (192-byte packets)
    # Optical-disc images may have no useful signature at byte zero.
    if len(head) >= 32774 and head[32769:32774] in (b"CD001", b"BEA01", b"NSR02", b"NSR03"):
        return True
    return False


def probe_media(url, expected_size=0, timeout=12, local=True):
    """Bounded Range checks, with exact fingerprinting for small replacement clips.

    status=available means a recognized initial container, not a decode/identity guarantee.
    Signed CDN URLs, tokens and response bodies are deliberately never returned.
    """
    deadline = time.monotonic() + timeout
    row = {"status": "unknown", "checked_at": int(time.time()), "expected_size": int(expected_size or 0),
           "evidence_level": "none", "decoded": False, "identity_verified": False}
    try:
        current, headers = _initial_request(url, local)
        headers["Range"] = "bytes=0-65535"
        for _ in range(5):
            if time.monotonic() >= deadline:
                raise TimeoutError()
            with _open_response(current, headers, deadline - time.monotonic()) as response:
                row["http_status"] = response.code
                location = response.headers.get("Location", "")
                if 300 <= response.code < 400:
                    if urllib.parse.urlsplit(location).path == NOTICE_NAME:
                        row["status"] = "missing"
                        return row
                    if not _cloud_destination(location):
                        row["reason"] = "untrusted_redirect"
                        return row
                    current, headers = location, {"Range": "bytes=0-65535"}
                    continue
                if response.code in (404, 410):
                    row["status"] = "missing"
                    return row
                if response.code not in (200, 206):
                    row["reason"] = "http_error"
                    return row
                total = _total_size(response.headers, response.code)
                ctype = response.headers.get("Content-Type", "").lower()
                row.update(actual_size=total, content_type=ctype)
                head = response.read(65536)
                row.update(evidence_level="network", sampled_bytes=len(head))
            if not total:
                row["reason"] = "size_unknown"
                return row
            if response.code == 206:
                cr = re.fullmatch(r"bytes\s+0-(\d+)/(\d+)", response.headers.get("Content-Range", ""), re.I)
                if not cr or int(cr.group(1)) + 1 != len(head) or len(head) != min(total, 65536):
                    row["reason"] = "truncated_or_invalid_range"
                    return row
            elif len(head) != min(total, 65536):
                row["reason"] = "truncated_response"
                return row
            if total <= 524288:
                h = {k: v for k, v in headers.items() if k.lower() != "range"}
                h["Range"] = "bytes=0-524287"
                with _open_response(current, h, max(0.1, deadline - time.monotonic())) as small:
                    body = small.read(524289)
                if len(body) == total:
                    digest = hashlib.sha256(body).hexdigest()
                    if digest in KNOWN_RESTRICTED_HASHES:
                        row.update(status="cloud_restricted", fingerprint=digest)
                        return row
            magic_ok = _is_media_magic(head)
            document_mime = ctype.startswith(("text/", "image/", "application/xml", "application/json",
                                            "application/pdf", "application/zip", "application/msword",
                                            "application/vnd.openxmlformats-officedocument."))
            mislabeled_ok = total > 524288 and magic_ok and ctype.startswith(("application/pdf", "application/zip"))
            # A mislabeled 139 Matroska needs exact size, EBML DocType and segment.
            if (ctype.split(';', 1)[0].strip() == 'image/jpeg' and magic_ok
                    and total > 524288 and expected_size == total
                    and head.startswith(b'\x1a\x45\xdf\xa3')
                    and b'\x42\x82\x88matroska' in head[:128]
                    and b'\x18\x53\x80\x67' in head[:256]):
                mislabeled_ok = True
            obvious_document = head.lstrip().lower().startswith((b"%pdf", b"<html", b"<!doctype", b"<?xml", b"{", b"pk\x03\x04"))
            if (document_mime and not mislabeled_ok) or obvious_document:
                row.update(status="unexpected_content", reason="non_media_response")
            elif expected_size and abs(total - expected_size) > max(1048576, int(expected_size * .05)):
                row.update(status="size_mismatch", reason="cloud_cache_disagrees")
            elif not magic_ok:
                row["reason"] = "unrecognized_container"  # Review, never promote arbitrary bytes to available.
            else:
                row.update(status="available", evidence_level="container")
                if mislabeled_ok:
                    row["mime_mislabeled"] = True
            return row
        row["reason"] = "redirect_limit"
    except Exception as e:
        row["reason"] = type(e).__name__
    return row


def episode_coverage(keeper_files, drop_files, keeper_dir="", drop_dir=""):
    """Every dropped season/episode/edition needs a non-inferior keeper.

    Unknown identity, missing season, duplicate ambiguous versions or specials
    remain review-only rather than acquiring a deletion permission.
    """
    from lib.ft_common import ep_of, season_of, res_tier_of, quality_rank
    special = re.compile(r"特别|番外|花絮|预告|导演剪辑|加长|未删减|SP\b|OVA\b|OAD\b|PV\b", re.I)
    def key(name, directory):
        if special.search(name):
            return None
        ep, season = ep_of(name), season_of(name, directory)
        return (season, ep) if ep is not None and season is not None else None
    keep = {}
    for name, size in keeper_files:
        k = key(name, keeper_dir)
        if k is None or k in keep:
            return False, "保留季集号不明或多版本待核对"
        keep[k] = (name, int(size or 0))
    if not keep or not drop_files:
        return False, "空文件清单"
    for name, size in drop_files:
        k = key(name, drop_dir)
        if k is None or k not in keep:
            return False, "待清理侧含独有/不明季集"
        kn, ks = keep[k]
        size = int(size or 0)
        if size <= 0 or ks <= 0:
            return False, "体积未知"
        kr, dr = res_tier_of(kn), res_tier_of(name)
        # Labels do not prove quality. Automatic directory cleanup only accepts
        # equal-size, equal-edition evidence; upgrades remain explicit review.
        if ks != size or kr != dr or quality_rank(kn, ks, True) != quality_rank(name, size, True):
            return False, "同集版本/画质尚未证明等价"
    return True, "逐季逐集完整覆盖且版本等价"


def cloud_file_url(path):
    from lib.ft_env import cloud_mount_139, cloud_root, public_mv_base
    prefix = cloud_mount_139().rstrip("/") + "/"
    if path.startswith(prefix):
        path = path[len(prefix) - 1:]
    croot = cloud_root().rstrip("/") + "/"
    if path.startswith(croot):
        path = path[len(croot) - 1:]
    return public_mv_base().rstrip("/") + "/dl/auto/" + urllib.parse.quote(path.lstrip("/"), safe="/")


def _range_fingerprint(url, size, deadline):
    current, headers = _initial_request(url, True)
    for _ in range(5):
        with _open_response(current, headers, deadline - time.monotonic()) as r:
            if r.code in (301, 302, 303, 307, 308):
                dest = r.headers.get("Location", "")
                if not _cloud_destination(dest):
                    raise ValueError("not a cloud object")
                current, headers = dest, {"Range": "bytes=0-0"}
                continue
            if r.code not in (200, 206) or _total_size(r.headers, r.code) != size:
                raise ValueError("size changed")
            r.read(1)
            break
    else:
        raise ValueError("redirect loop")
    starts = sorted({0, max(0, size // 2 - 32768), max(0, size - 65536)})
    digest = hashlib.sha256()
    for start in starts:
        end = min(size - 1, start + 65535)
        h = {"Range": f"bytes={start}-{end}"}
        with _open_response(current, h, deadline - time.monotonic()) as r:
            want = f"bytes {start}-{end}/{size}"
            if r.code != 206 or r.headers.get("Content-Range", "").lower() != want:
                raise ValueError("range not verified")
            body = r.read(end - start + 2)
            if len(body) != end - start + 1:
                raise ValueError("truncated range")
            digest.update(str(start).encode() + b":" + body)
    return digest.hexdigest()


def _full_fingerprint(url, size, deadline):
    """Hash every byte through trusted redirects, in constant memory."""
    current, headers = _initial_request(url, True)
    headers["Range"] = f"bytes=0-{size-1}"
    for _ in range(5):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError()
        with _open_response(current, headers, remaining) as response:
            if response.code in (301, 302, 303, 307, 308):
                current = response.headers.get("Location", "")
                if not _cloud_destination(current):
                    raise ValueError("untrusted full-content redirect")
                headers = {"Range": f"bytes=0-{size-1}"}
                continue
            if response.code not in (200, 206) or _total_size(response.headers, response.code) != size:
                raise ValueError("full content size changed")
            if response.code == 206 and response.headers.get("Content-Range", "").lower() != f"bytes 0-{size-1}/{size}":
                raise ValueError("incomplete full-content range")
            digest, read = hashlib.sha256(), 0
            while True:
                if time.monotonic() >= deadline:
                    raise TimeoutError()
                part = response.read(min(1048576, size - read + 1))
                if not part:
                    break
                read += len(part)
                if read > size:
                    raise ValueError("oversized full content")
                digest.update(part)
            if read != size:
                raise ValueError("truncated full content")
            return digest.hexdigest()
    raise ValueError("redirect limit")


def verify_media_pair(keeper_url, drop_url, size, timeout=25):
    """Authorize equivalence only after SHA256 of every byte of both objects.

    Samples remain useful for probes but cannot authorize deletion. Unsupported
    redirects, content lengths, timeouts and incomplete bodies refuse deletion.
    """
    deadline = time.monotonic() + timeout
    try:
        if type(size) is not int or size <= 0:
            return False
        for url in (keeper_url, drop_url):
            result = probe_media(url, size, min(10, max(.1, deadline-time.monotonic())))
            if result.get("status") != "available" or result.get("actual_size") != size:
                return False
        a = _full_fingerprint(keeper_url, size, deadline)
        b = _full_fingerprint(drop_url, size, deadline)
        return a == b and time.monotonic() <= deadline
    except Exception:
        return False


def _fresh_object(client, path, size):
    """Read every page from a forced synchronous refresh; require stable ID."""
    directory, name = path.rsplit("/", 1)
    found, seen, total = [], 0, None
    for page in range(1, 10001):
        result = client.request("POST", "/api/fs/list", {
            "path": directory, "password": "", "page": page,
            "per_page": 2000, "refresh": True})
        if not isinstance(result, dict) or result.get("code") != 200:
            raise ValueError("fresh directory request failed")
        data = result.get("data")
        if not isinstance(data, dict) or type(data.get("total")) is not int or data["total"] < 0 or not isinstance(data.get("content"), list):
            raise ValueError("complete directory proof missing")
        if total is not None and total != data["total"]:
            raise ValueError("directory changed during paging")
        total = data["total"]
        rows = data["content"]
        if not all(isinstance(row, dict) for row in rows):
            raise ValueError("invalid directory row")
        found.extend(row for row in rows if row.get("name") == name)
        seen += len(rows)
        if seen > total or (not rows and seen < total):
            raise ValueError("directory pagination incomplete")
        if seen == total:
            break
    else:
        raise ValueError("directory pagination limit")
    if len(found) != 1 or found[0].get("is_dir") is not False or type(found[0].get("size")) is not int or found[0]["size"] != size:
        raise ValueError("object missing or changed")
    row = found[0]
    object_id = row.get("id") or row.get("file_id")
    if not isinstance(object_id, (str, int)) or isinstance(object_id, bool) or not str(object_id):
        raise ValueError("stable object ID missing")
    return {"id": str(object_id), "size": size,
            "version": row.get("version"), "modified": row.get("modified")}


def verify_deletion_pair(client, keeper_path, drop_path, size, expected=None, timeout=25):
    """Bind fresh full-content proof to two stable objects immediately before remove.

    OpenList refresh=True is synchronous. Missing IDs or complete list totals
    refuse automatic deletion. The name-based remove API has no version condition;
    callers must remove one object immediately and re-run this guard on any retry.
    """
    try:
        if keeper_path == drop_path:
            return None
        before = (_fresh_object(client, keeper_path, size), _fresh_object(client, drop_path, size))
        if before[0]["id"] == before[1]["id"] or (expected is not None and before != expected):
            return None
        if not verify_media_pair(cloud_file_url(keeper_path), cloud_file_url(drop_path), size, timeout=timeout):
            return None
        after = (_fresh_object(client, keeper_path, size), _fresh_object(client, drop_path, size))
        return after if before == after else None
    except Exception:
        return None
