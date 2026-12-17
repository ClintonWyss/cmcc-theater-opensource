#!/usr/bin/env bash
set -euo pipefail
# Weekly full duplicate scan (explicitly clears DUP2_FOCUS so scan runs across full library)
REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "${FT_BASE_DIR:-$REPO_ROOT}" || exit 1
exec 9>/tmp/dup2_clean.lock
flock -n 9 || { echo "[$(date '+%F %T')] busy, skip" >> dup2_weekly.log; exit 75; }
echo "===== dup weekly $(date '+%F %T') =====" >> dup2_weekly.log
DUP2_FOCUS=0 python3 -u scripts/ft_dup2_scan_v2.py >> dup2_weekly.log 2>&1
DUP2_FOCUS=0 python3 -u scripts/ft_dup2_exec2.py >> dup2_weekly.log 2>&1
echo "===== done $(date '+%F %T') =====" >> dup2_weekly.log
