#!/usr/bin/env python3
"""Read-only adapter for the pinned CASX native share-preview contract.

Only fixed loopback preview/list endpoints are exposed. Existing tokens are
read without refresh; no login, redirects, retries or credential writes occur.
Normal local 139 budget accounting, a serialized paced request lock and 9596
circuit-breaker records may be written. No task or media is modified. Runtime
inspection brackets native scope requests; complete trees remain mandatory.
"""
import hashlib
import fcntl
import http.client
import json
import os
import re
import stat
import subprocess
import time

from lib.ft_clients import CircuitBreaker139, TOKEN_FILE, OL_TOKEN_FILE
from lib.ft_guards import classify_api139, record_api139

SCHEMA = "ft.watchdog.native-directory-scope.v1"
API_ORIGIN = "http://127.0.0.1:5115"
CONTAINER = "cloud-auto-save-x"
CONFIGURED_IMAGE = "ozoo0/cloud-auto-save-x@sha256:5332097ee611e4aa5005c95540fe238c1c66f45e836c2fab1b20018924d3a8cc"
IMAGE_ID = "sha256:c380eb2469e6613cf5dc7b7787e711f8dd9cea3843bdb759d595be46c734716c"
BINARY_SHA256 = "2bee2c510aeae27ed49e0f3b39eb27f54c4ecfa0b1075927307b10bbcb5bafff"
BUNDLE_SHA256 = "bb21ababc6a08e1a2a23323790edf7706aeb46b91683b4b2d40ccafa96f0d2dd"
BUNDLE_PATH = "/assets/useDramaTaskLauncher-BmJ0wbUS.js"
EXCLUDED_DIRECTORY_MARKER = "未启用目录转存"
MAX_ITEMS = 200
MAX_RESPONSE_BYTES = 8 * 1024 * 1024
REQUEST_LOCK = "/tmp/ft_native_preview_read.lock"
REQUEST_FIELDS = ("account_name", "taskname", "pattern", "replace", "sort_index", "savepath",
                  "ignore_extension", "update_subdir", "startfid", "tmdb_id", "tmdb_media_type")
ROOT_ENTRY_FIELDS = frozenset(("name", "size", "is_dir", "file_name_re", "name_re", "file_name_saved"))
FINGERPRINT_FIELDS = frozenset(("containerId", "imageId", "configuredImage", "binarySha256",
                                "frontendBundleSha256", "apiOrigin"))


class NativePreviewError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


def require(ok, code):
    if not ok:
        raise NativePreviewError(code)


def object_hash(value):
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    return hashlib.sha256(raw).hexdigest()


def _existing_token(path):
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    with os.fdopen(fd, "rb") as stream:
        metadata = os.fstat(stream.fileno())
        require(stat.S_ISREG(metadata.st_mode) and metadata.st_nlink == 1,
                "native_preview_existing_token_unavailable")
        raw = stream.read(8193)
    require(0 < len(raw) <= 8192, "native_preview_existing_token_unavailable")
    token = raw.decode("ascii").strip()
    require(bool(token) and "\r" not in token and "\n" not in token,
            "native_preview_existing_token_unavailable")
    return token


def _fixed_post(service, endpoint, payload, timeout):
    """One bounded HTTP request; HTTPConnection never follows a Location header."""
    allowed = {"casx": (5115, TOKEN_FILE, {"/api/tasks/share/preview", "/api/tasks/share/preview-batch"}),
               "openlist": (5245, OL_TOKEN_FILE, {"/api/fs/list"})}
    require(service in allowed and endpoint in allowed[service][2], "native_preview_endpoint_forbidden")
    require(type(timeout) in (int, float) and 0 < timeout <= 120, "native_preview_timeout_invalid")
    port, token_file, _paths = allowed[service]
    connection = None
    try:
        token = _existing_token(token_file)
        fd = os.open(REQUEST_LOCK, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
        with os.fdopen(fd, "r+") as lock:
            require(stat.S_ISREG(os.fstat(lock.fileno()).st_mode), "native_preview_request_lock_invalid")
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            breaker = CircuitBreaker139()
            require(not breaker.is_open(), "native_preview_circuit_open")
            # Keep this narrow collector serial and modestly paced even when a
            # server replies from cache instantly. No task writer lock is taken.
            time.sleep(0.25)
            classification_path = endpoint[4:] if service == "casx" else endpoint
            kind, count = classify_api139(service, "POST", classification_path, payload)
            record_api139(kind, count)
            connection = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
            connection.request("POST", endpoint, body=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json", "Authorization":
                         ("Bearer " + token if service == "casx" else token)})
            response = connection.getresponse()
            raw = response.read(MAX_RESPONSE_BYTES + 1)
            require(len(raw) <= MAX_RESPONSE_BYTES, "native_preview_response_oversized")
            text = raw.decode("utf-8")
            limited = breaker.inspect_and_record(text, context="native-readonly:" + endpoint)
            require(not limited, "native_preview_rate_limited")
            require(response.status == 200, "native_preview_request_failed")
            value = json.loads(text)
            require(isinstance(value, dict), "native_preview_response_invalid")
            if service == "openlist":
                require(value.get("code") == 200, "native_preview_destination_request_failed")
            return value
    except NativePreviewError:
        raise
    except (OSError, ValueError, UnicodeError, http.client.HTTPException) as error:
        raise NativePreviewError("native_preview_transport_unavailable") from error
    finally:
        if connection is not None:
            connection.close()


class ReadOnlyPreviewClient:
    def __init__(self, allow_batch=False):
        self.allow_batch = allow_batch

    def request(self, method, path, data=None, timeout=60):
        allowed = {"/tasks/share/preview"}
        if self.allow_batch:
            allowed.add("/tasks/share/preview-batch")
        require(method == "POST" and path in allowed and isinstance(data, dict),
                "native_preview_endpoint_forbidden")
        return 200, _fixed_post("casx", "/api" + path, data, timeout)


class ReadOnlyOpenListClient:
    def fs_list(self, path, page=1, per_page=1000, refresh=False, timeout=90):
        require(isinstance(path, str) and path.startswith("/139/家庭影院/")
                and all(part not in (".", "..") for part in path.split("/")),
                "native_preview_destination_out_of_scope")
        return _fixed_post("openlist", "/api/fs/list", {"path": path, "password": "", "page": page,
            "per_page": per_page, "refresh": bool(refresh)}, timeout)


def build_request(context):
    """Mirror the production Drawer jt()/ke() schema, including JSON booleans."""
    require(isinstance(context, dict) and all(k in context for k in ("id", "shareurl", *REQUEST_FIELDS)),
            "native_preview_task_schema_unsupported")
    require(type(context["id"]) is int and context["id"] > 0
            and isinstance(context["shareurl"], str) and context["shareurl"].strip(),
            "native_preview_request_invalid")
    require(type(context["ignore_extension"]) in (bool, int) and context["ignore_extension"] in (0, 1),
            "native_preview_request_invalid")
    request = {"shareurl": context["shareurl"], "max_items": MAX_ITEMS,
               "task_id": context["id"], "pdir_fid": None}
    for key in REQUEST_FIELDS:
        value = context[key]
        if key == "ignore_extension":
            value = bool(value)
        if value is not None and value != "":
            request[key] = value
    return request


def check_fingerprint(value):
    require(isinstance(value, dict) and set(value) == FINGERPRINT_FIELDS,
            "native_preview_fingerprint_invalid")
    require(isinstance(value["containerId"], str) and re.fullmatch(r"[0-9a-f]{64}", value["containerId"]),
            "native_preview_fingerprint_invalid")
    require(value["imageId"] == IMAGE_ID and value["configuredImage"] == CONFIGURED_IMAGE
            and value["binarySha256"] == BINARY_SHA256
            and value["frontendBundleSha256"] == BUNDLE_SHA256 and value["apiOrigin"] == API_ORIGIN,
            "native_preview_runtime_unapproved")
    return value


def runtime_fingerprint():
    """Inspect only selected non-secret Docker properties and fixed local paths."""
    template = ('{"containerId":{{json .Id}},"imageId":{{json .Image}},'
                '"configuredImage":{{json .Config.Image}},"running":{{json .State.Running}},'
                '"ports":{{json .NetworkSettings.Ports}}}')
    try:
        result = subprocess.run(["docker", "inspect", "--format", template, CONTAINER],
                                capture_output=True, text=True, check=True, timeout=20)
        require(len(result.stdout) <= 65536, "native_preview_runtime_invalid")
        metadata = json.loads(result.stdout)
        require(metadata.get("running") is True, "native_preview_runtime_not_running")
        ports = (metadata.get("ports") or {}).get("5115/tcp") or []
        require(any(item.get("HostIp") == "127.0.0.1" and item.get("HostPort") == "5115"
                    for item in ports if isinstance(item, dict)), "native_preview_api_binding_unproven")
        result = subprocess.run(["docker", "exec", CONTAINER, "sha256sum", "/app/dl302"],
                                capture_output=True, text=True, check=True, timeout=20)
        binary_sha = result.stdout.split()[0]
        connection = http.client.HTTPConnection("127.0.0.1", 5115, timeout=15)
        try:
            connection.request("GET", BUNDLE_PATH)
            response = connection.getresponse()
            require(response.status == 200, "native_preview_bundle_unavailable")
            bundle = response.read(256001)
            require(len(bundle) <= 256000, "native_preview_bundle_oversized")
        finally:
            connection.close()
        return check_fingerprint({key: metadata[key] for key in ("containerId", "imageId", "configuredImage")} | {
            "binarySha256": binary_sha, "frontendBundleSha256": hashlib.sha256(bundle).hexdigest(),
            "apiOrigin": API_ORIGIN})
    except NativePreviewError:
        raise
    except (OSError, subprocess.SubprocessError, ValueError, TypeError, KeyError, IndexError,
            http.client.HTTPException) as error:
        raise NativePreviewError("native_preview_runtime_unavailable") from error


def normalize_root_entries(items):
    require(isinstance(items, list) and 0 < len(items) < MAX_ITEMS, "native_preview_incomplete")
    output = []
    for item in items:
        require(isinstance(item, dict) and all(key in item for key in ROOT_ENTRY_FIELDS),
                "native_preview_entry_invalid")
        require(type(item["is_dir"]) is bool and type(item["size"]) is int and item["size"] >= 0
                and isinstance(item["name"], str) and item["name"], "native_preview_entry_invalid")
        require("dir" not in item or item["dir"] == item["is_dir"], "native_preview_entry_invalid")
        require(all(item[key] is None or isinstance(item[key], str)
                    for key in ("file_name_re", "name_re", "file_name_saved")), "native_preview_entry_invalid")
        output.append({key: item[key] for key in sorted(ROOT_ENTRY_FIELDS)})
    return sorted(output, key=lambda item: (item["name"], item["is_dir"], item["size"]))


def collect_native_directory_scope(context, generation_hash, source_inventory):
    """Collect a fresh native response bracketed by independent runtime checks."""
    request = build_request(context)
    before = check_fingerprint(runtime_fingerprint())
    status, response = ReadOnlyPreviewClient().request(
        "POST", "/tasks/share/preview", data=request, timeout=60)
    after = check_fingerprint(runtime_fingerprint())
    require(before == after, "native_preview_runtime_drift")
    require(status == 200 and isinstance(response, dict), "native_preview_request_failed")
    require(response.get("drive_type") == "cloud139", "native_preview_drive_unapproved")
    require(not response.get("truncated") and not response.get("has_more"), "native_preview_incomplete")
    entries = normalize_root_entries(response.get("items"))
    if "total" in response:
        require(type(response["total"]) is int and response["total"] == len(entries), "native_preview_incomplete")
    return {"schema": SCHEMA, "capturedAt": time.time(), "nativeTaskContextHash": object_hash(context),
            "generationHash": generation_hash, "sourceInventoryHash": object_hash(source_inventory),
            "previewRequestHash": object_hash(request), "maxItems": MAX_ITEMS,
            "runtimeFingerprint": before, "rootEntries": entries}
