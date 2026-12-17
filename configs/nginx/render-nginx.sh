#!/usr/bin/env bash
# Render configs/nginx/mv-public-only.conf.template -> nginx-public/mv-public-only.conf
# Uses .env values and computes the exact Base64 Basic-Auth prefix for FT_WEBDAV_READONLY_USER.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
ENV_FILE="${FT_ENV_FILE:-$REPO_ROOT/.env}"
OUT_DIR="${FT_NGINX_OUT_DIR:-$REPO_ROOT/nginx-public}"

if [ -f "$ENV_FILE" ]; then
  set -a
  # shellcheck disable=SC1090
  . "$ENV_FILE"
  set +a
fi

python3 - "$REPO_ROOT" "$OUT_DIR" << 'PY'
import base64
import os
import pathlib
import sys

repo_root = pathlib.Path(sys.argv[1])
out_dir = pathlib.Path(sys.argv[2])
out_dir.mkdir(parents=True, exist_ok=True)

mv_domain = os.environ.get("FT_MV_DOMAIN", "mv.example.com")
dav_domain = os.environ.get("FT_DAV_DOMAIN", "dav.example.com")
public_port = os.environ.get("FT_PUBLIC_PORT", "8443")
public_scheme = os.environ.get("FT_PUBLIC_SCHEME", "https")
trusted_proxy = os.environ.get("FT_TRUSTED_PROXY_IP") or os.environ.get("FT_HOST_LAN_IP", "127.0.0.1")
pilot_port = os.environ.get("FT_PLAYBACK_PILOT_PORT", "9011")
dav_user = os.environ.get("FT_WEBDAV_READONLY_USER", "media_reader")

# Compute exact case-sensitive Basic Auth prefix matching "<user>:" (truncate incomplete trailing b64 char if needed)
raw_prefix = f"{dav_user}:".encode("utf-8")
full_b64 = base64.b64encode(raw_prefix).decode("ascii")
# Safe prefix length is floor(len(raw_prefix) * 8 / 6) base64 characters (exact 6-bit aligned)
aligned_chars = (len(raw_prefix) * 8) // 6
b64_prefix = os.environ.get("FT_WEBDAV_USER_B64_PREFIX") or full_b64[:aligned_chars]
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
