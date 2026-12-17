#!/usr/bin/env bash
# dr_restore.sh — 家庭影院加密灾备验证与恢复脚本（支持 .tar.xz.age 与历史 .tar.xz.enc）
# 用法：
#   scripts/dr_restore.sh --verify <backup_file> --key-file <age_key_or_passphrase_file>
#   scripts/dr_restore.sh --dry-run <backup_file> --key-file <age_key_or_passphrase_file>
#   scripts/dr_restore.sh --extract <backup_file> --key-file <key_file> --dest <target_dir>
set -euo pipefail

MODE="verify"
ARCHIVE=""
KEY_FILE=""
DEST=""

while [ $# -gt 0 ]; do
  case "$1" in
    --verify|--dry-run) MODE="verify"; shift ;;
    --extract) MODE="extract"; shift ;;
    --key-file|-k) KEY_FILE="${2:-}"; shift 2 ;;
    --dest|-d) DEST="${2:-}"; shift 2 ;;
    *)
      if [ -z "$ARCHIVE" ]; then ARCHIVE="$1"; fi
      shift
      ;;
  esac
done

if [ -z "$ARCHIVE" ] || [ ! -f "$ARCHIVE" ] || [ -z "$KEY_FILE" ] || [ ! -f "$KEY_FILE" ]; then
  echo "Usage: $0 [--verify|--dry-run|--extract --dest DIR] <backup.tar.xz.age|enc> --key-file <key_file>" >&2
  exit 1
fi

if [ -f "${ARCHIVE}.sha256" ]; then
  want=$(awk '{print $1}' "${ARCHIVE}.sha256")
  if command -v sha256sum >/dev/null 2>&1; then
    got=$(sha256sum "$ARCHIVE" | awk '{print $1}')
  else
    got=$(shasum -a 256 "$ARCHIVE" | awk '{print $1}')
  fi
  if [ "$want" != "$got" ]; then
    echo "FAIL: sha256 mismatch ($want != $got)" >&2
    exit 2
  fi
  echo "[OK] sha256 verified: ${got:0:16}..."
fi

WORK=$(mktemp -d)
trap 'rm -rf "$WORK"' EXIT

if [[ "$ARCHIVE" == *.age ]]; then
  age -d -i "$KEY_FILE" "$ARCHIVE" > "$WORK/bundle.tar.xz"
else
  openssl enc -d -aes-256-cbc -pbkdf2 -iter 200000 -pass "file:$KEY_FILE" -in "$ARCHIVE" > "$WORK/bundle.tar.xz"
fi

# Use the exact same contract as NAS export and Mac validation. Legacy
# packages remain decryptable manually, but cannot claim current readiness.
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
python3 "$SCRIPT_DIR/lib/ft_restore.py" "$WORK/extracted" --extract "$WORK/bundle.tar.xz"

if [ "$MODE" = "extract" ]; then
  if [ -z "$DEST" ]; then
    echo "ERROR: --extract requires --dest <dir>" >&2
    exit 1
  fi
  if [ -L "$DEST" ] || { [ -e "$DEST" ] && { [ ! -d "$DEST" ] || [ -n "$(ls -A "$DEST")" ]; }; }; then
    echo "ERROR: --dest must be an empty directory and not a symlink" >&2
    exit 1
  fi
  mkdir -p "$DEST"
  chmod 700 "$DEST"
  cp -a "$WORK/extracted"/. "$DEST"/
  echo "[OK] Extracted verified backup bundle to $DEST (mode 0700)"
  echo "Restore targets (adjust to your FT_BASE_DIR from .env):"
  echo "  casx/            -> \${FT_BASE_DIR:-/opt/cmcc-theater}/"
  echo "  openlist/        -> \${FT_OPENLIST_DIR:-/opt/cmcc-theater/runtime/openlist}/"
  echo "  ft-webdav/       -> \${FT_BASE_DIR:-/opt/cmcc-theater}/dav-data/"
  echo "  pansou/          -> \${FT_PANSOU_DIR:-/opt/cmcc-theater/runtime/pansou}/"
  echo "  lucky/           -> \${FT_LUCKY_DIR:-/opt/cmcc-theater/runtime/lucky}/ (optional)"
  echo "  host/crontab.txt -> crontab host/crontab.txt"
  echo "  host/systemd/    -> /etc/systemd/system/ (systemctl daemon-reload && enable --now)"
else
  echo "[OK] Restore asset/hash/SQLite verification PASSED (services were not started)"
fi
