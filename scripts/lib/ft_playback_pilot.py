"""Isolated, revocable playback capabilities. Python standard library only.

The registry contains token digests; plaintext capabilities exist only in an
explicit private device file and exported pilot STRMs. This module never reads
or modifies the production STRM catalog.
"""
import contextlib
import fcntl
import hashlib
import hmac
import http.client
import json
import math
import os
from pathlib import Path
import re
import secrets
import shutil
import stat
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import quote, unquote_to_bytes, urlsplit
import uuid


TOKEN_RE = re.compile(r"[A-Za-z0-9_-]{43}\Z")
ID_RE = re.compile(r"[0-9a-f]{32}\Z")
DEVICE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}\Z")
DIGEST_RE = re.compile(r"[0-9a-f]{64}\Z")
HOST_RE = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?\Z")
VIDEO_EXTENSIONS = frozenset(".mkv .mp4 .m4v .mov .avi .ts .m2ts .mts .webm .wmv .flv .mpg .mpeg .vob .iso .rm .rmvb".split())
SUBTITLE_EXTENSIONS = frozenset(".srt .ass .ssa .vtt .sub .idx .sup .smi .sami".split())
DEFAULT_CDN_HOSTS = ("*.cmecloud.cn", "mcloud.139.com", "*.mcloud.139.com", "yun.139.com", "caiyun.139.com")
from lib.ft_env import public_mv_base as _env_public_mv_base, strm_pub_dir as _env_strm_pub_dir

BACKEND_HOST, BACKEND_PORT = os.environ.get("FT_CASX_BACKEND_HOST", "cloud-auto-save-x"), int(os.environ.get("FT_CASX_BACKEND_PORT", "9000"))
NOTICE = _env_public_mv_base().rstrip("/") + "/_unaired_notice.mp4"
REGISTRY_MAX_BYTES = 2 * 1024 * 1024
PRODUCTION_STRM = Path(_env_strm_pub_dir())


class PilotError(Exception):
    """A safe error code; never include user-controlled paths or URLs."""

    def __init__(self, code):
        self.code = code
        super().__init__(code)


class RegistryUnavailable(PilotError):
    pass


def _controls(value):
    return any(ord(char) < 32 or ord(char) == 127 for char in value)


def validate_label(value, kind):
    extensions = VIDEO_EXTENSIONS if kind == "video" else SUBTITLE_EXTENSIONS if kind == "sidecar" else ()
    if (not isinstance(value, str) or not value or len(value.encode("utf-8")) > 180
            or value.startswith(".") or value != value.strip() or _controls(value)
            or any(char in value for char in "/\\%?#:") or Path(value).suffix.lower() not in extensions):
        raise PilotError("invalid_label")
    return value


def validate_target(value, kind):
    if (not isinstance(value, str) or not value.startswith("/dl/auto/") or len(value) > 4096
            or _controls(value) or any(char in value for char in "\\?#")
            or re.search(r"%(?![0-9A-Fa-f]{2})", value)):
        raise PilotError("invalid_target")
    try:
        decoded = unquote_to_bytes(value).decode("utf-8", "strict")
    except (ValueError, UnicodeError):
        raise PilotError("invalid_target") from None
    if (_controls(decoded) or any(char in decoded for char in "\\%?#")
            or not decoded.startswith("/dl/auto/")
            or any(part in ("", ".", "..") for part in decoded.split("/")[1:])
            or value.count("/") != decoded.count("/")):
        raise PilotError("invalid_target")
    extensions = VIDEO_EXTENSIONS if kind == "video" else SUBTITLE_EXTENSIONS if kind == "sidecar" else ()
    if Path(decoded).suffix.lower() not in extensions:
        raise PilotError("invalid_target_kind")
    return quote(decoded, safe="/-._~")


def validate_cdn_hosts(values):
    if not isinstance(values, (list, tuple)) or not values or len(values) > 32:
        raise PilotError("invalid_cdn_hosts")
    result = []
    for value in values:
        if not isinstance(value, str):
            raise PilotError("invalid_cdn_hosts")
        value = value.lower()
        host = value[2:] if value.startswith("*.") else value
        if len(host) > 253 or not HOST_RE.fullmatch(host):
            raise PilotError("invalid_cdn_hosts")
        result.append(value)
    return sorted(set(result))


def safe_location(value, hosts):
    if (not isinstance(value, str) or len(value) > 16384 or not value.isascii() or _controls(value)
            or "\\" in value or "#" in value or any(char.isspace() for char in value)):
        return False
    try:
        if _controls(unquote_to_bytes(value).decode("utf-8", "replace")):
            return False
    except ValueError:
        return False
    try:
        parsed = urlsplit(value)
        host = parsed.hostname or ""
        if (parsed.scheme != "https" or not parsed.netloc or parsed.username is not None
                or parsed.password is not None or parsed.fragment or parsed.port not in (None, 443)
                or not HOST_RE.fullmatch(host) or parsed.netloc.endswith(":")):
            return False
    except ValueError:
        return False
    return any(host == pattern or (pattern.startswith("*.") and host.endswith(pattern[1:])
                                  and host != pattern[2:]) for pattern in hosts)


def _private_fd(fd, mode, *, directory=False):
    info = os.fstat(fd)
    expected_type = stat.S_ISDIR if directory else stat.S_ISREG
    if (not expected_type(info.st_mode) or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != mode):
        raise PilotError("unsafe_directory" if directory else "unsafe_file")


def _secure_created_fd(fd, mode, *, directory=False):
    # Some NAS ACLs rewrite the mode passed to mkdir/open. Correct only an
    # object created by this invocation, before any credential is written.
    info = os.fstat(fd)
    expected_type = stat.S_ISDIR if directory else stat.S_ISREG
    if not expected_type(info.st_mode) or info.st_uid != os.getuid():
        raise PilotError("unsafe_directory" if directory else "unsafe_file")
    os.fchmod(fd, mode)
    _private_fd(fd, mode, directory=directory)


def _private_directory_fd(path, create=False):
    """Open without following any symlink; return a validated private dirfd."""
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    fd = None
    try:
        absolute = Path(os.path.abspath(path))
        fd = os.open(absolute.anchor, flags)
        for component in absolute.parts[1:]:
            created = discovered_missing = False
            try:
                child = os.open(component, flags, dir_fd=fd)
            except FileNotFoundError:
                discovered_missing = True
                if not create:
                    raise
                try:
                    os.mkdir(component, 0o700, dir_fd=fd)
                    created = True
                except FileExistsError:
                    pass  # A concurrent creator's object must pass validation.
                child = os.open(component, flags, dir_fd=fd)
            try:
                if created:
                    _secure_created_fd(child, 0o700, directory=True)
                elif discovered_missing:
                    _private_fd(child, 0o700, directory=True)
            except Exception:
                os.close(child)
                raise
            os.close(fd)
            fd = child
        _private_fd(fd, 0o700, directory=True)
        return fd
    except (OSError, ValueError, TypeError, PilotError):
        if fd is not None:
            os.close(fd)
        raise PilotError("unsafe_directory") from None


def _private_directory(path, create=False):
    fd = _private_directory_fd(path, create=create)
    os.close(fd)
    return Path(path)


def _private_read(path, max_bytes=REGISTRY_MAX_BYTES):
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags)
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or stat.S_IMODE(info.st_mode) != 0o600 or info.st_size > max_bytes):
            raise PilotError("unsafe_file")
        with os.fdopen(fd, "rb", closefd=False) as stream:
            raw = stream.read(max_bytes + 1)
        if len(raw) > max_bytes:
            raise PilotError("file_too_large")
        return json.loads(raw)
    finally:
        os.close(fd)


def private_json(path, value, *, replace=False):
    """Publish private JSON atomically; credentials never overwrite by default."""
    path = Path(path)
    parent = _private_directory(path.parent, create=True)
    raw = (json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode()
    fd, temporary = tempfile.mkstemp(prefix=".pilot-", dir=parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            _secure_created_fd(stream.fileno(), 0o600)
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        if replace:
            os.replace(temporary, path)
        else:
            os.link(temporary, path)
        directory_fd = os.open(parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(temporary)


def _validate_registry(value):
    if (not isinstance(value, dict) or value.get("schema_version") != 1
            or not isinstance(value.get("resources"), dict) or not isinstance(value.get("devices"), dict)):
        raise PilotError("invalid_registry")
    validate_cdn_hosts(value.get("cdn_hosts"))
    resources, devices = value["resources"], value["devices"]
    if len(resources) > 10000 or len(devices) > 1000:
        raise PilotError("registry_too_large")
    for resource_id, resource in resources.items():
        if not ID_RE.fullmatch(resource_id) or not isinstance(resource, dict):
            raise PilotError("invalid_registry")
        kind = resource.get("kind")
        if (validate_target(resource.get("target"), kind) != resource.get("target")
                or validate_label(resource.get("label"), kind) != resource.get("label")
                or type(resource.get("unaired_fallback")) is not bool
                or (resource["unaired_fallback"] and kind != "video")):
            raise PilotError("invalid_registry")
    digests = set()
    for device_id, device in devices.items():
        if (not DEVICE_RE.fullmatch(device_id) or not isinstance(device, dict)
                or type(device.get("enabled")) is not bool
                or type(device.get("expires_at")) is not int or device["expires_at"] <= 0
                or not isinstance(device.get("token_sha256"), str)
                or not DIGEST_RE.fullmatch(device["token_sha256"])
                or not isinstance(device.get("resource_ids"), list) or not device["resource_ids"]
                or len(device["resource_ids"]) != len(set(device["resource_ids"]))
                or any(not isinstance(item, str) or item not in resources for item in device["resource_ids"])
                or device["token_sha256"] in digests):
            raise PilotError("invalid_registry")
        digests.add(device["token_sha256"])
    return value


class Registry:
    def __init__(self, path):
        self.path = Path(path)
        self.lock_path = self.path.with_name(self.path.name + ".lock")

    @contextlib.contextmanager
    def locked(self, *, write=False, create=False):
        try:
            parent_fd = _private_directory_fd(self.path.parent, create=create)
            flags = ((os.O_RDWR if write else os.O_RDONLY) | getattr(os, "O_NOFOLLOW", 0)
                     | getattr(os, "O_NONBLOCK", 0))
            created = False
            try:
                if create:
                    try:
                        fd = os.open(self.lock_path.name, flags | os.O_CREAT | os.O_EXCL,
                                     0o600, dir_fd=parent_fd)
                        created = True
                    except FileExistsError:
                        fd = os.open(self.lock_path.name, flags, dir_fd=parent_fd)
                else:
                    fd = os.open(self.lock_path.name, flags, dir_fd=parent_fd)
            finally:
                os.close(parent_fd)
            try:
                if created:
                    _secure_created_fd(fd, 0o600)
                _private_fd(fd, 0o600)
                deadline = time.monotonic() + (5 if write else 1)
                while True:
                    try:
                        fcntl.flock(fd, (fcntl.LOCK_EX if write else fcntl.LOCK_SH) | fcntl.LOCK_NB)
                        break
                    except BlockingIOError:
                        if time.monotonic() >= deadline:
                            raise PilotError("registry_busy") from None
                        time.sleep(0.01)
                yield
            finally:
                os.close(fd)
        except (OSError, ValueError, TypeError, PilotError):
            raise RegistryUnavailable("registry_unavailable") from None

    def _read(self):
        try:
            return _validate_registry(_private_read(self.path))
        except (OSError, ValueError, TypeError, AttributeError, PilotError):
            raise RegistryUnavailable("registry_unavailable") from None

    def load(self):
        with self.locked():
            return self._read()

    @contextlib.contextmanager
    def snapshot(self):
        with self.locked():
            yield self._read()

    def init(self, cdn_hosts=DEFAULT_CDN_HOSTS):
        value = {"schema_version": 1, "created_at": int(time.time()),
                 "cdn_hosts": validate_cdn_hosts(cdn_hosts), "resources": {}, "devices": {}}
        with self.locked(write=True, create=True):
            if self.path.exists():
                raise PilotError("registry_exists")
            private_json(self.path, value)
        return value

    def mutate(self, change):
        with self.locked(write=True):
            value = self._read()
            result = change(value)
            _validate_registry(value)
            private_json(self.path, value, replace=True)
            return result


def bind(registry, target, kind="video", label=None, resource_id=None, rebind=False, unaired_fallback=None):
    target = validate_target(target, kind)
    resource_id = resource_id or uuid.uuid4().hex
    if not ID_RE.fullmatch(resource_id):
        raise PilotError("invalid_resource_id")
    def change(value):
        existing = value["resources"].get(resource_id)
        if existing and not rebind:
            raise PilotError("resource_exists")
        if rebind and not existing:
            raise PilotError("resource_not_found")
        chosen_label = label or (existing or {}).get("label") or unquote_to_bytes(target.rsplit("/", 1)[-1]).decode("utf-8")
        validate_label(chosen_label, kind)
        if existing and (existing["kind"] != kind or existing["label"] != chosen_label):
            raise PilotError("resource_identity_immutable")
        fallback = bool((existing or {}).get("unaired_fallback")) if unaired_fallback is None else unaired_fallback
        if type(fallback) is not bool or (fallback and kind != "video"):
            raise PilotError("invalid_unaired_fallback")
        value["resources"][resource_id] = {"target": target, "kind": kind, "label": chosen_label,
                                          "unaired_fallback": fallback,
                                          "updated_at": int(time.time())}
        return {"resource_id": resource_id, "kind": kind, "label": chosen_label}
    return registry.mutate(change)


def issue(registry, device_id, resource_ids, expires_at, out, *, replace=False):
    if not DEVICE_RE.fullmatch(device_id) or type(expires_at) is not int or expires_at <= time.time():
        raise PilotError("invalid_device_or_expiry")
    resource_ids = sorted(set(resource_ids))
    if not resource_ids or any(not ID_RE.fullmatch(item) for item in resource_ids):
        raise PilotError("invalid_scope")
    token = secrets.token_urlsafe(32)
    secret = {"schema_version": 1, "device_id": device_id, "token": token,
              "resource_ids": resource_ids, "expires_at": expires_at}
    published = False
    def change(value):
        nonlocal published
        if device_id in value["devices"] and not replace:
            raise PilotError("device_exists")
        if any(item not in value["resources"] for item in resource_ids):
            raise PilotError("invalid_scope")
        private_json(out, secret)
        published = True
        value["devices"][device_id] = {"token_sha256": hashlib.sha256(token.encode()).hexdigest(),
                                          "resource_ids": resource_ids, "enabled": True,
                                          "expires_at": expires_at, "issued_at": int(time.time())}
        return {"device_count": 1, "scope_count": len(resource_ids)}
    try:
        return registry.mutate(change)
    except Exception:
        if published:
            with contextlib.suppress(OSError):
                Path(out).unlink()
        raise


def revoke(registry, device_id):
    if not DEVICE_RE.fullmatch(device_id):
        raise PilotError("invalid_device")
    def change(value):
        device = value["devices"].get(device_id)
        if device is None:
            raise PilotError("device_not_found")
        device.update(enabled=False, revoked_at=int(time.time()))
        return {"device_count": 1, "enabled_count": 0}
    return registry.mutate(change)


def authorize(value, token, resource_id, label, now=None):
    if not TOKEN_RE.fullmatch(token) or not ID_RE.fullmatch(resource_id):
        return None
    resource = value["resources"].get(resource_id)
    if resource is None or label != resource["label"]:
        return None
    digest = hashlib.sha256(token.encode()).hexdigest()
    now = time.time() if now is None else now
    for device in value["devices"].values():
        if (hmac.compare_digest(device["token_sha256"], digest) and device["enabled"]
                and device["expires_at"] > now and resource_id in device["resource_ids"]):
            return resource
    return None


def parse_route(path):
    match = re.fullmatch(r"/pilot/v1/([A-Za-z0-9_-]{43})/([0-9a-f]{32})/([^/?#]+)", path)
    if not match:
        return None
    token, resource_id, encoded_label = match.groups()
    try:
        label = unquote_to_bytes(encoded_label).decode("utf-8", "strict")
    except (UnicodeError, ValueError):
        return None
    if quote(label, safe="-._~") != encoded_label:
        return None
    return token, resource_id, label


def resolve_backend(target, timeout):
    """GET the fixed origin once. Never follow redirects or consume a body."""
    connection = http.client.HTTPConnection(BACKEND_HOST, BACKEND_PORT, timeout=timeout)
    try:
        connection.request("GET", target, headers={"Connection": "close"})
        response = connection.getresponse()
        locations = [value for key, value in response.getheaders() if key.lower() == "location"]
        return response.status, locations[0] if len(locations) == 1 else None
    finally:
        connection.close()


class PilotHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 16

    def __init__(self, address, registry, *, workers=4, timeout=5, cdn_hosts=None):
        if not 1 <= workers <= 16 or not math.isfinite(timeout) or not 0.1 <= timeout <= 30:
            raise PilotError("invalid_server_limits")
        self.registry = registry
        self.upstream_timeout = timeout
        self.cdn_hosts = validate_cdn_hosts(cdn_hosts) if cdn_hosts else None
        self._slots = threading.BoundedSemaphore(workers)
        super().__init__(address, PilotHandler)

    def get_request(self):
        connection, address = super().get_request()
        connection.settimeout(self.upstream_timeout)
        return connection, address

    def process_request(self, request, client_address):
        if not self._slots.acquire(blocking=False):
            with contextlib.suppress(OSError):
                request.sendall(b"HTTP/1.0 503 Service Unavailable\r\nCache-Control: no-store\r\nReferrer-Policy: no-referrer\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self._slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()

    def handle_error(self, request, client_address):
        pass  # Base implementation prints request details and a traceback.


class PilotHandler(BaseHTTPRequestHandler):
    server_version = "PlaybackPilot"
    sys_version = ""

    def log_message(self, format, *args):
        pass

    def send_error(self, code, message=None, explain=None):
        self._respond(404)

    def _respond(self, status, location=None, body=b""):
        try:
            self.send_response(status)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Connection", "close")
            self.send_header("Content-Length", str(len(body)))
            if location is not None:
                self.send_header("Location", location)
            if body:
                self.send_header("Content-Type", "application/json")
            self.end_headers()
            if self.command != "HEAD" and body:
                self.wfile.write(body)
        except (OSError, ValueError):
            pass
        self.close_connection = True

    def _handle(self):
        if self.path == "/healthz":
            try:
                self.server.registry.load()
            except PilotError:
                return self._respond(503)
            return self._respond(200, body=b'{"ok":true}\n')
        route = parse_route(self.path)
        if route is None:
            return self._respond(404)
        try:
            value = self.server.registry.load()  # Always reread; revocation has no cache delay.
        except PilotError:
            return self._respond(503)
        resource = authorize(value, *route)
        if resource is None:
            return self._respond(404)
        try:
            status, location = resolve_backend(resource["target"], self.server.upstream_timeout)
        except (OSError, ValueError, http.client.HTTPException):
            return self._respond(502)
        # Resolving may take several seconds. A capability revoked or a target
        # rebound while the origin was pending must not receive the old URL.
        try:
            # Keep the shared lock through sending the headers: revoke/rebind
            # cannot return between this authorization and an old redirect.
            with self.server.registry.snapshot() as current_value:
                current_resource = authorize(current_value, *route)
                if current_resource is None:
                    return self._respond(404)
                if current_resource != resource:
                    return self._respond(503)
                if status in (301, 302, 303, 307, 308):
                    if safe_location(location, self.server.cdn_hosts or current_value["cdn_hosts"]):
                        return self._respond(302, location=location)
                    return self._respond(502)
                if status == 404:
                    return self._respond(302, location=NOTICE) if resource["kind"] == "video" and resource["unaired_fallback"] else self._respond(404)
                return self._respond(503 if status in (429, 503) else 502)
        except PilotError:
            return self._respond(503)

    def do_GET(self):
        try:
            self._handle()
        except Exception:
            self._respond(503)

    do_HEAD = do_GET

    def _unsupported(self):
        self._respond(404)

    do_POST = do_PUT = do_DELETE = do_PATCH = do_OPTIONS = do_CONNECT = do_TRACE = _unsupported


def export_device(registry, secret_file, base_url, out_dir, *, resource_ids=None, inventory_out=None):
    try:
        _private_directory(Path(secret_file).parent)
        secret = _private_read(secret_file, max_bytes=32768)
        if (not isinstance(secret, dict) or secret.get("schema_version") != 1
                or not isinstance(secret.get("token"), str) or not TOKEN_RE.fullmatch(secret["token"])
                or not isinstance(secret.get("device_id"), str) or not DEVICE_RE.fullmatch(secret["device_id"])):
            raise PilotError("invalid_secret_file")
    except (OSError, ValueError, TypeError, PilotError):
        raise PilotError("invalid_secret_file") from None
    parsed = urlsplit(base_url)
    try:
        if (parsed.scheme != "https" or not parsed.hostname or parsed.username is not None
                or parsed.password is not None or parsed.path not in ("", "/") or parsed.query
                or parsed.fragment or _controls(base_url) or "\\" in base_url or parsed.port == 0):
            raise PilotError("invalid_base_url")
    except ValueError:
        raise PilotError("invalid_base_url") from None
    value = registry.load()
    device = value["devices"].get(secret["device_id"])
    if (device is None or not device["enabled"] or device["expires_at"] <= time.time()
            or not hmac.compare_digest(device["token_sha256"], hashlib.sha256(secret["token"].encode()).hexdigest())):
        raise PilotError("device_unavailable")
    selected = sorted(set(resource_ids if resource_ids is not None else
                          [item for item in device["resource_ids"] if value["resources"][item]["kind"] == "video"]))
    if not 3 <= len(selected) <= 5 or any(item not in device["resource_ids"] for item in selected):
        raise PilotError("export_requires_3_to_5_scoped_videos")
    if any(value["resources"][item]["kind"] != "video" for item in selected):
        raise PilotError("export_requires_videos")
    out_dir = Path(out_dir).absolute()
    resolved = out_dir.resolve()
    formal_root = PRODUCTION_STRM.resolve()
    if resolved == formal_root or formal_root in resolved.parents:
        raise PilotError("production_export_forbidden")
    if out_dir.exists() or out_dir.is_symlink():
        raise PilotError("export_directory_exists")
    parent = _private_directory(out_dir.parent, create=True)
    staging = Path(tempfile.mkdtemp(prefix=".pilot-export-", dir=parent))
    staging_fd = None
    inventory = {"schema_version": 1, "device_id": secret["device_id"], "resources": []}
    try:
        staging_fd = os.open(staging, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
                             | getattr(os, "O_NOFOLLOW", 0))
        _secure_created_fd(staging_fd, 0o700, directory=True)
        filenames = set()
        for resource_id in selected:
            resource = value["resources"][resource_id]
            filename = str(Path(resource["label"]).with_suffix(".strm"))
            if filename in filenames:
                raise PilotError("duplicate_export_filename")
            filenames.add(filename)
            url = base_url.rstrip("/") + "/pilot/v1/" + secret["token"] + "/" + resource_id + "/" + quote(resource["label"], safe="-._~")
            fd = os.open(filename, os.O_WRONLY | os.O_CREAT | os.O_EXCL
                         | getattr(os, "O_NOFOLLOW", 0), 0o600, dir_fd=staging_fd)
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                _secure_created_fd(stream.fileno(), 0o600)
                stream.write(url + "\n")
                stream.flush()
                os.fsync(stream.fileno())
            inventory["resources"].append({"resource_id": resource_id, "filename": filename, "kind": "video"})
        # Recheck after preparing files, so a concurrent CLI revocation is seen
        # before a new export is published. HTTP still checks every request.
        refreshed = registry.load()
        if any(authorize(refreshed, secret["token"], item, value["resources"][item]["label"]) is None for item in selected):
            raise PilotError("device_unavailable")
        if inventory_out:
            private_json(inventory_out, inventory)
        os.rename(staging, out_dir)
        return {"device_count": 1, "strm_count": len(selected)}
    finally:
        if staging_fd is not None:
            os.close(staging_fd)
        if staging.exists():
            shutil.rmtree(staging)


def status(registry):
    value = registry.load()
    now = time.time()
    summary = {"resource_count": len(value["resources"]), "device_count": len(value["devices"]),
               "active_device_count": sum(item["enabled"] and item["expires_at"] > now for item in value["devices"].values())}
    inventory = {"schema_version": 1, "resources": [{"resource_id": key, "label": item["label"], "kind": item["kind"]}
                                                    for key, item in sorted(value["resources"].items())],
                 "devices": [{"device_id": key, "enabled": item["enabled"], "expires_at": item["expires_at"], "scope_count": len(item["resource_ids"])}
                             for key, item in sorted(value["devices"].items())]}
    return summary, inventory
