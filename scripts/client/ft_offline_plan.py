#!/usr/bin/env python3
"""Round 2 offline relay contract; pure local planning, no credentials or I/O."""
import argparse
import hashlib
import json

RESTRICTED_BYTES = 266983
RESTRICTED_SHA256 = "b4c0a485aad6e158370dcab7e0bfb1bda35499b92f290da65bdf626dc26587e1"

def build_plan(title):
    if not isinstance(title, str) or not title.strip() or len(title) > 512 or any(ord(c)<32 for c in title):
        raise ValueError("invalid_title")
    return {
        "schema": "ft.offline.plan.v1", "mode": "dry_run", "executed": False,
        "title_sha256": hashlib.sha256(title.strip().encode()).hexdigest(),
        "deployment_verified": False,
        "tiers": [
            {"tier":"L1", "strategy":"PanSou + 139 share direct save", "gate":"live candidate identity and request binding required"},
            {"tier":"L2", "strategy":"139 native offline slot", "enabled":False, "gate":"fresh driver capability proof and stall circuit breaker required"},
            {"tier":"L3", "strategy":"controlled NAS offline relay", "providers":["115", "guangya"],
             "api":"/api/fs/add_offline_download", "incoming":"/139/家庭影院/_incoming/<job_id>"},
            {"tier":"L4", "strategy":"ft.replacement.v1 restricted-clip event intake", "bytes":RESTRICTED_BYTES,
             "sha256":RESTRICTED_SHA256, "gate":"playability + exact fingerprint; not a fourth download provider"}
        ],
        "relay_guards": {"pause_below_bytes":100*1024**3, "resume_at_bytes":150*1024**3,
            "admission":"available minus committed minus estimated bytes; preserve pause hysteresis",
            "staging":"${FT_BASE_DIR:-/opt/cmcc-theater}/_relay_tmp", "staging_mode":"0700",
            "ledger":"_fill/waterfall_jobs.json", "ledger_mode":"0600", "concurrency":1,
            "min_submit_seconds":1, "min_poll_seconds":10,
            "idempotency":"persistent job identity; 10008 takeover; query before retry after timeout",
            "upload_verification":"target identity, size, playback and restricted-clip fingerprint",
            "cleanup":"only this job staging and provider offline-tmp after verified upload; never library dedup"},
        "release_gate":"Verify NAS deployment hash, CLI handshake, authenticated actor/session, request_id, expiry, idempotency and exact target before executing. No executor is enabled here."
    }

def main(argv=None):
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--dry-run",action="store_true",help="always dry-run; no execute option exists")
    ap.add_argument("title",nargs="+")
    a=ap.parse_args(argv)
    try: plan=build_plan(" ".join(a.title))
    except ValueError as exc: ap.error(str(exc))
    print(json.dumps(plan,ensure_ascii=False,sort_keys=True))
    return 0

if __name__=="__main__":
    raise SystemExit(main())
