#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ft_import_smoke.py — Runtime import smoke test for core library & web backend modules.

Verifies that every library module under `scripts/lib/`, check module under `scripts/checks/`,
worker/scheduler module, and `web/backend/` imports cleanly with zero SyntaxWarning or
ImportError in a clean Python process.
"""
from __future__ import annotations

import importlib
import pathlib
import sys
import warnings

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"


def main() -> int:
    sys.path.insert(0, str(REPO_ROOT))
    sys.path.insert(0, str(SCRIPTS_DIR))

    targets: list[str] = [
        "ft_scheduler_guard",
        "ft_worker",
        "ft_chart_sync",
        "ft_transit_gc",
        "ft_hash_dedup",
        "ft_strm_publish",
        "ft_multidrive_gateway",
        "ft_multidrive_ingest",
        "ft_multidrive_chase",
    ]
    for sub, prefix in (("scripts/lib", "lib"), ("scripts/checks", "checks")):
        base = REPO_ROOT / sub
        if base.is_dir():
            for py in sorted(base.glob("*.py")):
                if py.name == "__init__.py":
                    continue
                targets.append(f"{prefix}.{py.stem}")

    web_backend = REPO_ROOT / "web" / "backend"
    if web_backend.is_dir():
        for py in sorted(web_backend.glob("*.py")):
            if py.name == "__init__.py":
                continue
            targets.append(f"web.backend.{py.stem}")

    failures: list[str] = []
    loaded = 0
    with warnings.catch_warnings():
        warnings.simplefilter("error", SyntaxWarning)
        for mod in targets:
            try:
                importlib.import_module(mod)
                loaded += 1
            except Exception as exc:
                failures.append(f"{mod}: {type(exc).__name__}: {exc}")

    if failures:
        print(f"[FAIL] ft_import_smoke failed on {len(failures)}/{len(targets)} module(s):")
        for f in failures:
            print("  -", f)
        return 1
    print(f"[PASS] ft_import_smoke OK: {loaded} modules imported cleanly.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
