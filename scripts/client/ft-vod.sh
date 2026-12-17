#!/usr/bin/env bash
# C01: local planning and fail-closed writes; argv never evaluated as shell code.
set -euo pipefail
SCRIPT_DIR="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"
exec /usr/bin/python3 -B "$SCRIPT_DIR/ft_vod_cli.py" "$@"
