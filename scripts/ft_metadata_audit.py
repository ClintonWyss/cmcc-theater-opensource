#!/usr/bin/env python3
"""Audit explicitly changed library directories without renaming media or calling APIs."""
import argparse
import json
import pathlib
import time

from lib.ft_clients import PROJ, atomic_write_json
from lib.ft_metadata_guard import audit_directory, load_identity_overrides


def audit_paths(strm_root, directories, source_titles=None, identity_overrides=None):
    root = pathlib.Path(strm_root).resolve()
    results = []
    if len(directories) > 100:
        raise ValueError("audit at most 100 explicit directories per invocation")
    for relative in dict.fromkeys(directories):
        entry = (root / relative).resolve()
        if entry == root or root not in entry.parents or not entry.is_dir():
            raise ValueError("directory must exist inside the published library")
        relative_key = entry.relative_to(root).as_posix()
        record = audit_directory(entry, (source_titles or {}).get(entry.name, []), (identity_overrides or {}).get(relative_key))
        record["directory"] = entry.relative_to(root).as_posix()
        results.append(record)
    return {"generated_at": int(time.time()), "scope": "explicit_changed_directories",
            "results": results, "findings": sum(bool(x["issues"]) for x in results)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dir", action="append", required=True, dest="directories")
    parser.add_argument("--root", default=str(pathlib.Path(PROJ) / "strm"))
    parser.add_argument("--project", default=PROJ, help="project containing provenance and exact identity approvals")
    parser.add_argument("--output", help="optional audit-state JSON; defaults to stdout only")
    args = parser.parse_args()
    from ft_nfo_sidecar import load_source_titles
    report = audit_paths(args.root, args.directories, load_source_titles(args.project), load_identity_overrides(args.project))
    if args.output:
        atomic_write_json(args.output, report)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 2 if report["findings"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
