#!/usr/bin/env bash
# Render configs/nginx/mv-public-only.conf.template -> nginx-public/mv-public-only.conf
# Parses .env strictly in pure Python (ZERO shell sourcing / variable expansion)
# so passwords containing $, backticks, or spaces never trigger unbound variable errors.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
ENV_FILE="${FT_ENV_FILE:-$REPO_ROOT/.env}"
OUT_DIR="${FT_NGINX_OUT_DIR:-$REPO_ROOT/nginx-public}"

python3 - "$REPO_ROOT" "$ENV_FILE" "$OUT_DIR" << 'PY'
import base64
import ipaddress
import os
import pathlib
import re
import sys

repo_root = pathlib.Path(sys.argv[1])
env_file = pathlib.Path(sys.argv[2])
out_dir = pathlib.Path(sys.argv[3])
out_dir.mkdir(parents=True, exist_ok=True)


def parse_dotenv_literal(path: pathlib.Path) -> dict[str, str]:
    """Parse KEY=VALUE lines strictly as literals without shell expansion."""
    parsed: dict[str, str] = {}
    if not path.is_file():
        return parsed
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if not key:
            continue
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            quote = val[0]
            inner = val[1:-1]
            if quote == '"':
                inner = inner.replace('\\"', '"').replace("\\$", "$").replace("\\\\", "\\")
            val = inner
        parsed[key] = val
    return parsed


file_env = parse_dotenv_literal(env_file)


def get_val(key: str, default: str = "") -> str:
    # Process environment overrides .env file (matching ft_env.load_dotenv semantics)
    env_v = os.environ.get(key)
    if env_v is not None and env_v != "":
        return env_v
    file_v = file_env.get(key)
    if file_v is not None and file_v != "":
        return file_v
    return default


mv_domain = get_val("FT_MV_DOMAIN", "mv.example.com").strip()
dav_domain = get_val("FT_DAV_DOMAIN", "dav.example.com").strip()
public_port = get_val("FT_PUBLIC_PORT", "8443").strip()
public_scheme = get_val("FT_PUBLIC_SCHEME", "https").strip()
trusted_proxy = (get_val("FT_TRUSTED_PROXY_IP") or get_val("FT_HOST_LAN_IP", "127.0.0.1")).strip()
pilot_port = get_val("FT_PLAYBACK_PILOT_PORT", "9011").strip()
dav_user = get_val("FT_WEBDAV_READONLY_USER", "media_reader").strip()

_HOST_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*$")
_USER_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_B64_RE = re.compile(r"^[A-Za-z0-9+/=]{1,128}$")

def _fail(msg: str) -> None:
    print(f"ERROR: {msg}", file=sys.stderr)
    sys.exit(2)

for _k, _v in (("FT_MV_DOMAIN", mv_domain), ("FT_DAV_DOMAIN", dav_domain)):
    if not _v or len(_v) > 253 or not _HOST_RE.fullmatch(_v):
        _fail(f"Invalid hostname for {_k}: {_v!r}")
for _k, _v in (("FT_PUBLIC_PORT", public_port), ("FT_PLAYBACK_PILOT_PORT", pilot_port)):
    if not _v.isdigit() or not (1 <= int(_v) <= 65535):
        _fail(f"Invalid port for {_k}: {_v!r}")
if public_scheme not in ("http", "https"):
    _fail(f"Invalid scheme for FT_PUBLIC_SCHEME: {public_scheme!r}")
try:
    ipaddress.ip_network(trusted_proxy, strict=False)
except ValueError:
    _fail(f"Invalid IP/CIDR for FT_TRUSTED_PROXY_IP: {trusted_proxy!r}")
if not _USER_RE.fullmatch(dav_user):
    _fail(f"Invalid username for FT_WEBDAV_READONLY_USER: {dav_user!r}")

# Compute exact case-sensitive Basic Auth prefix matching "<user>:" (truncate incomplete trailing b64 char if needed)
raw_prefix = f"{dav_user}:".encode("utf-8")
full_b64 = base64.b64encode(raw_prefix).decode("ascii")
aligned_chars = (len(raw_prefix) * 8) // 6
b64_prefix = (get_val("FT_WEBDAV_USER_B64_PREFIX") or full_b64[:aligned_chars]).strip()
if not _B64_RE.fullmatch(b64_prefix):
    _fail("Invalid Base64 prefix for FT_WEBDAV_USER_B64_PREFIX")
b64_prefix = b64_prefix.rstrip("=")

if (public_scheme == "https" and str(public_port) == "443") or (public_scheme == "http" and str(public_port) == "80"):
    mv_base = f"{public_scheme}://{mv_domain}"
else:
    mv_base = f"{public_scheme}://{mv_domain}:{public_port}"

tpl = (repo_root / "configs" / "nginx" / "mv-public-only.conf.template").read_text(encoding="utf-8")
replacements = {
    "${FT_MV_DOMAIN}": mv_domain,
    "${FT_DAV_DOMAIN}": dav_domain,
    "${FT_PUBLIC_PORT}": str(public_port),
    "${FT_PUBLIC_MV_BASE}": mv_base,
    "${FT_TRUSTED_PROXY_IP}": trusted_proxy,
    "${FT_PLAYBACK_PILOT_PORT}": str(pilot_port),
    "${FT_WEBDAV_READONLY_USER}": dav_user,
    "${FT_WEBDAV_USER_B64_PREFIX}": b64_prefix,
}
rendered = tpl
for k, v in replacements.items():
    rendered = rendered.replace(k, v)

(out_dir / "mv-public-only.conf").write_text(rendered, encoding="utf-8")
deny_file = out_dir / "public-deny.inc"
if not deny_file.exists():
    deny_file.write_text("# Managed by scripts/ft_public_ban.py\n", encoding="utf-8")

print(f"Rendered {out_dir / 'mv-public-only.conf'} (mv={mv_domain}, dav={dav_domain}, user={dav_user})")
PY
