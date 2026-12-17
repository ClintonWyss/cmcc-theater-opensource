#!/usr/bin/env python3
"""cloud_session_check — Probe OpenList cloud storage sessions & host disk watermark.

Outputs a single-line JSON summary suitable for cron monitors and Phase-2 Web APIs.
Reads configuration from environment variables (or .env via lib.ft_env):
  FT_OPENLIST_URL     OpenList API base URL (default: http://127.0.0.1:5245)
  FT_OPENLIST_DIR     OpenList data root containing .admin-password
  FT_OPENLIST_ADMIN_PW Optional override password (prefer 0600 password file)
  FT_CLOUD_PROBE_PATHS Comma-separated OpenList mount paths (default: /139/家庭影院)
  FT_DATA_VOLUME      Volume path for disk watermark check
"""
import json
import os
import re
import shutil
import sys
import time
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from lib.ft_env import (  # noqa: E402
    cloud_mount_139,
    cloud_root,
    data_volume,
    openlist_dir,
    openlist_url,
)

BASE = openlist_url()
ROOT = openlist_dir()
_WRAP_RE = re.compile(
    r"^(?:(?:failed get objs|failed get dir|failed get parent list|failed to get obj|failed to list objs):\s*)+",
    re.IGNORECASE,
)


def compact_err(msg, limit=140):
    s = str(msg or "").strip()
    s = _WRAP_RE.sub("", s)
    idx = s.find("{")
    if idx != -1:
        prefix = s[:idx].strip()
        try:
            obj = json.loads(s[idx:])
            parts = []
            if obj.get("error"):
                parts.append(str(obj["error"]))
            if obj.get("error_code") is not None:
                parts.append(f"code={obj['error_code']}")
            elif obj.get("code") is not None:
                parts.append(f"code={obj['code']}")
            desc = obj.get("error_description") or obj.get("msg") or obj.get("message")
            if desc:
                parts.append(str(desc))
            if parts:
                s = f"{prefix} {' '.join(parts)}".strip()
        except Exception:
            pass
    if len(s) > limit:
        return s[: limit - 3] + "..."
    return s


def getpw():
    env_pw = os.environ.get("FT_OPENLIST_ADMIN_PW", "").strip()
    if env_pw:
        return env_pw
    pwfile = os.path.join(ROOT, ".admin-password")
    if os.path.exists(pwfile):
        with open(pwfile, encoding="utf-8") as f:
            pw = f.read().strip()
        if pw:
            return pw
    return ""


def req(method, path, token=None, payload=None, timeout=40):
    data = json.dumps(payload).encode() if payload is not None else None
    r = urllib.request.Request(BASE + path, data=data, method=method)
    r.add_header("Content-Type", "application/json")
    if token:
        r.add_header("Authorization", token)
    with urllib.request.urlopen(r, timeout=timeout) as resp:
        return json.loads(resp.read().decode())


def probe(path, tok):
    r = req(
        "POST",
        "/api/fs/list",
        token=tok,
        payload={"path": path, "password": "", "page": 1, "per_page": 50, "refresh": True},
    )
    if r.get("code") == 200 and isinstance((r.get("data") or {}).get("content"), list):
        return True, "ok"
    return False, f"code={r.get('code')} msg={compact_err(r.get('message'))}"


def main():
    out = {"ts": int(time.time()), "storages": {}}
    try:
        tok = req("POST", "/api/auth/login", payload={"username": "admin", "password": getpw()})["data"]["token"]
        out["openlist"] = "ok"
    except Exception as e:
        out["openlist"] = f"fail: {type(e).__name__}"
        print(json.dumps(out, ensure_ascii=False))
        return 0

    default_path = f"{cloud_mount_139().rstrip('/')}/{cloud_root().lstrip('/')}"
    raw_paths = os.environ.get("FT_CLOUD_PROBE_PATHS", default_path)
    paths = [p.strip() for p in raw_paths.split(",") if p.strip()]

    for path in paths:
        last = None
        for attempt in (1, 2):
            try:
                ok, detail = probe(path, tok)
                if ok:
                    last = None
                    break
                last = f"fail: {detail}"
            except Exception as e:
                last = f"fail: {type(e).__name__} {str(e)[:90]}"
            if attempt == 1:
                time.sleep(5)
        out["storages"][path] = last if last else "ok"

    try:
        du = shutil.disk_usage(data_volume())
        out["disk_pct"] = round(du.used / du.total * 100, 1)
        out["disk_free_gb"] = round(du.free / 1e9, 1)
    except Exception:
        pass

    print(json.dumps(out, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
