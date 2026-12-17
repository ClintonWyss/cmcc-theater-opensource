#!/usr/bin/env bash
set -euo pipefail
# Fail-closed dry-run duplicate scan (never auto-deletes without explicit authorization)
REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "${FT_BASE_DIR:-$REPO_ROOT}"
exec /usr/bin/python3 -u scripts/ft_dup2_scan_v2.py --dry-run
