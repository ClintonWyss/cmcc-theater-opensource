"""Read exact, evidence-bound retain-all decisions. Never authorizes deletion."""
import hashlib
import json
from pathlib import Path
import re

from lib.ft_naming import ep_of, season_of, VIDEO_EXTS


def _members(files, root):
    result = []
    for path, name, size in files:
        if (not isinstance(path, str) or not path.startswith(root + "/")
                or any(x in ("", ".", "..") for x in path.split("/")[1:])
                or Path(path).name != name or type(size) is not int or size <= 0
                or not name.lower().endswith(VIDEO_EXTS)):
            raise ValueError("invalid retained member")
        result.append([path, name, size])
    if len(result) < 2 or len({x[0] for x in result}) != len(result):
        raise ValueError("invalid retained group")
    return sorted(result)


def retention_assets(read_asset):
    """Return exact recovery assets bound by the required ft_policy.json.

    This is also used by backup sealing and restore validation, so an active
    registry/evidence group cannot disappear together without failing recovery.
    """
    policy_raw = read_asset("ft_policy.json")
    policy = json.loads(policy_raw) if policy_raw is not None else {}
    if not isinstance(policy, dict):
        raise ValueError("invalid retention policy")
    reference = policy.get("variant_retention_registry")
    if reference is None:
        return {}
    if not isinstance(reference, dict) or reference.get("path") != "_fill/dup2_retention.json":
        raise ValueError("invalid retention activation")
    assets = {}

    def bound(ref, registry=False):
        if not isinstance(ref, dict):
            raise ValueError("invalid retention reference")
        relative, expected = ref.get("path"), ref.get("sha256")
        if (not isinstance(relative, str)
                or (relative != "_fill/dup2_retention.json" if registry else
                    not re.fullmatch(r"_fill/dup2_retention/[A-Za-z0-9][A-Za-z0-9_-]*[.]json", relative))
                or not isinstance(expected, str) or not re.fullmatch(r"[0-9a-f]{64}", expected)):
            raise ValueError("invalid retention reference")
        raw = read_asset(relative)
        if raw is None or len(raw) > 1024 * 1024 or hashlib.sha256(raw).hexdigest() != expected:
            raise ValueError("missing or changed retention evidence")
        assets[relative] = raw
        return json.loads(raw)

    registry = bound(reference, registry=True)
    if (not isinstance(registry, dict) or registry.get("schema") != 1
            or not isinstance(registry.get("entries"), list)):
        raise ValueError("invalid retention registry")
    identifiers = set()
    for entry in registry["entries"]:
        if not isinstance(entry, dict):
            raise ValueError("invalid retention group")
        root, ep, season, identifier = entry["root"], entry["episode"], entry["season"], entry["id"]
        if (not isinstance(root, str) or not root.startswith("/139/家庭影院/")
                or root.endswith("/") or len(root.split("/")) < 5
                or type(ep) is not int or ep <= 0 or not (season is None or type(season) is int)
                or not isinstance(identifier, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", identifier)
                or identifier in identifiers):
            raise ValueError("invalid retention group")
        identifiers.add(identifier)
        members = _members(entry["members"], root)
        if any(ep_of(n) != ep or season_of(n, p) != season for p, n, _s in members):
            raise ValueError("retention identity mismatch")
        evidence = bound(entry["evidence"])
        if (not isinstance(evidence, dict) or evidence.get("decision") != "retain_all" or evidence.get("id") != identifier
                or evidence.get("root") != root or evidence.get("episode") != ep
                or evidence.get("season") != season or _members(evidence["members"], root) != members
                or not isinstance(evidence.get("reason"), str) or not evidence["reason"].strip()
                or not isinstance(evidence.get("evidence_summary"), str) or not evidence["evidence_summary"].strip()):
            raise ValueError("retention decision not bound to evidence")
    return assets


def _assets_from_project(proj):
    def read(relative):
        path = Path(proj) / relative
        if any(p.is_symlink() for p in (path, *path.parents)):
            raise ValueError("linked retention asset")
        try:
            return path.read_bytes()
        except FileNotFoundError:
            return None
    return retention_assets(read)


def retention_decision(proj, files, catalog):
    """Return a decision id only for the whole unchanged episode group.

    catalog is the current complete sizes snapshot (canonical /139 paths).
    A new member, changed size, missing reference or mismatched evidence fails
    closed to ordinary review. The evidence file holds the operator's reviewed
    decision and its exact group; this is not a content-equality assertion.
    """
    try:
        assets = _assets_from_project(proj)
        if "_fill/dup2_retention.json" not in assets or not isinstance(catalog, dict):
            return None
        registry = json.loads(assets["_fill/dup2_retention.json"])
        catalog = {(p if p.startswith("/139/") else "/139" + p): s
                   for p, s in catalog.items() if isinstance(p, str)
                   and (p.startswith("/139/家庭影院/") or p.startswith("/家庭影院/"))}
        for entry in registry.get("entries", []):
            try:
                root = entry["root"]
                if (not isinstance(root, str) or not root.startswith("/139/家庭影院/")
                        or root.endswith("/") or len(root.split("/")) < 5):
                    continue
                members = _members(files, root)
                expected = _members(entry["members"], root)
                if members != expected:
                    continue
                ep, season = entry["episode"], entry["season"]
                if type(ep) is not int or ep <= 0 or not (season is None or type(season) is int):
                    continue
                if any(ep_of(n) != ep or season_of(n, p) != season for p, n, _s in members):
                    continue
                current = [[p, Path(p).name, s] for p, s in catalog.items()
                           if isinstance(p, str) and p.startswith(root + "/")
                           and p.lower().endswith(VIDEO_EXTS) and ep_of(Path(p).name) == ep]
                # Include different/ambiguous seasons: a new conflicting season
                # under this root invalidates this narrow retain-all decision.
                if _members(current, root) != expected:
                    continue
                return entry["id"]
            except (OSError, ValueError, TypeError, KeyError):
                continue
    except (OSError, ValueError, TypeError, KeyError):
        pass
    return None
