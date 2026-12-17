#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Official aired-episode verification for CASX external-stall findings.

Pure helpers: no network, no writes, no credentials. The caller supplies the
daily-refreshed `_fill/lag_official.json` mapping (TMDB/airing cache) and/or a
caller-provided live_lookup callback.
"""
from __future__ import annotations

import datetime
import json
import os
import sqlite3
import urllib.request
from typing import Any, Callable, Mapping

PROJ = os.environ.get("FT_BASE_DIR") or os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
OFFICIAL_PATH = os.path.join(PROJ, "_fill", "lag_official.json")
DB_PATH = os.path.join(PROJ, "data", "app.db")


def _tmdb_config(db_path: str = DB_PATH) -> tuple[str, str]:
    try:
        con = sqlite3.connect("file:%s?mode=ro" % db_path, uri=True, timeout=5)
        row = con.execute("SELECT config_json FROM tmdb_settings WHERE id=1").fetchone()
        con.close()
        if row and row[0]:
            cfg = json.loads(row[0])
            return (str(cfg.get("api_key") or "").strip(),
                    str(cfg.get("tmdb_api_base") or "https://api.tmdb.org/3").rstrip("/"))
    except Exception:
        pass
    return "", "https://api.tmdb.org/3"


def _season_episode_count(season: int) -> int:
    try:
        return max(1, int(season or 1))
    except (TypeError, ValueError):
        return 1


def fetch_tmdb_official(tmdb_id: Any, season: Any = 1, *, db_path: str = DB_PATH,
                        timeout: float = 10.0, today: str | None = None) -> dict:
    """Live TMDB aired-episode verification for one TV show/season.

    Returns a record compatible with `lag_official.json` items. Counts only episodes
    whose air_date is on/before today's CST date; never trusts stale on-disk cache.
    No credential is returned or logged.
    """
    try:
        tid = int(tmdb_id)
    except (TypeError, ValueError):
        return {}
    if tid <= 0:
        return {}
    api_key, api_base = _tmdb_config(db_path)
    if not api_key:
        return {}
    sn = _season_episode_count(season)
    today_s = today or (datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=8))).strftime("%Y-%m-%d"))
    try:
        u_detail = "%s/tv/%d?api_key=%s&language=zh-CN" % (api_base, tid, api_key)
        with urllib.request.urlopen(urllib.request.Request(u_detail), timeout=timeout) as r:
            detail = json.loads(r.read().decode("utf-8", "replace"))
    except Exception:
        return {}
    status = str(detail.get("status") or "")
    title = str(detail.get("name") or "")
    last_air_date = str((detail.get("last_episode_to_air") or {}).get("air_date") or "")
    seasons = detail.get("seasons") or []
    season_meta = next((s for s in seasons if int(s.get("season_number") or -1) == sn), {}) or {}
    aired_nums: list[int] = []
    try:
        u_season = "%s/tv/%d/season/%d?api_key=%s&language=zh-CN" % (api_base, tid, sn, api_key)
        with urllib.request.urlopen(urllib.request.Request(u_season), timeout=timeout) as r:
            sdata = json.loads(r.read().decode("utf-8", "replace"))
        for ep in (sdata.get("episodes") or []):
            ad = str(ep.get("air_date") or "").strip()
            num = ep.get("episode_number")
            if not ad or ad > today_s or not isinstance(num, int) or num <= 0:
                continue
            if num not in aired_nums:
                aired_nums.append(num)
        aired_nums.sort()
        _ads = [str(ep.get("air_date") or "") for ep in (sdata.get("episodes") or []) if str(ep.get("air_date") or "") and str(ep.get("air_date")) <= today_s]
        if _ads:
            last_air_date = max(_ads)
    except Exception:
        # Fallback to the detail payload's last aired episode for this season.
        last = detail.get("last_episode_to_air") or {}
        if int(last.get("season_number") or 0) == sn:
            try:
                ln = int(last.get("episode_number") or 0)
                if ln > 0 and str(last.get("air_date") or "9999-99-99") <= today_s:
                    aired_nums = list(range(1, ln + 1))
            except Exception:
                aired_nums = []
    official_ep = max(aired_nums) if aired_nums else 0
    # When a season has fully aired and TMDB marks the show Ended, episode_count is
    # authoritative even if the season endpoint has sparse per-episode rows.
    if not official_ep and status == "Ended" and season_meta.get("episode_count"):
        try:
            official_ep = int(season_meta["episode_count"])
            aired_nums = list(range(1, official_ep + 1))
        except Exception:
            pass
    if not official_ep:
        return {}
    return {
        "official_ep": official_ep,
        "tmdb_ep": official_ep,
        "projected_ep": official_ep,
        "season": sn,
        "status": status,
        "tmdb_id": tid,
        "title": title,
        "aired_episodes": aired_nums,
        "aired_through": today_s,
        "last_air_date": last_air_date,
        "updated_at": datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S"),
        "source": "tmdb_live",
    }


def update_lag_official(core: str, rec: Mapping, path: str | None = None) -> bool:
    """Merge one live official record into lag_official.json atomically (best effort)."""
    if not core or not isinstance(rec, Mapping) or not rec.get("official_ep"):
        return False
    import fcntl
    p = path or OFFICIAL_PATH
    lock_path = p + ".lock"
    try:
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(lock_path, "a+", encoding="utf-8") as lk:
            fcntl.flock(lk.fileno(), fcntl.LOCK_EX)
            try:
                try:
                    with open(p, encoding="utf-8") as f:
                        doc = json.load(f)
                except Exception:
                    doc = {"updated": "", "count": 0, "items": {}}
                items = doc.get("items") if isinstance(doc, dict) else None
                if not isinstance(items, dict):
                    items = {}
                items[core] = dict(rec)
                doc = {"updated": rec.get("updated_at") or datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                       "count": len(items), "items": items}
                tmp = "%s.tmp.%d" % (p, os.getpid())
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(doc, f, ensure_ascii=False, indent=1)
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(tmp, p)
                return True
            finally:
                fcntl.flock(lk.fileno(), fcntl.LOCK_UN)
    except Exception:
        return False

# A 10% + 2 episode margin marks an external count as a likely mixed / dual-version
# collection instead of an official episode claim. Example: 262 vs official 183.
MIXED_OVER_RATIO = 0.10
MIXED_OVER_FLOOR = 2


def _as_int(value: Any) -> int:
    try:
        n = int(value)
        return n if n > 0 else 0
    except (TypeError, ValueError):
        return 0


def load_official_items(proj: str = PROJ, path: str | None = None) -> dict:
    p = path or os.path.join(proj, "_fill", "lag_official.json")
    try:
        with open(p, encoding="utf-8") as f:
            data = json.load(f)
        items = data.get("items") if isinstance(data, dict) else None
        return dict(items) if isinstance(items, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


def lookup_official(core: str, official_items: Mapping | None) -> dict:
    """Find the exact core entry first; then a unique/longest prefix fallback."""
    if not core or not isinstance(official_items, Mapping):
        return {}
    items = official_items
    hit = items.get(core)
    if isinstance(hit, Mapping):
        return dict(hit)
    # Existing lag_official keys are core_name() values. Keep a bounded prefix
    # fallback for punctuation/year differences, never a 4-char blind match.
    cands = []
    for k, v in items.items():
        if not isinstance(v, Mapping) or not isinstance(k, str):
            continue
        if len(k) >= 4 and (core.startswith(k) or k.startswith(core)):
            cands.append((len(k), k, v))
    if not cands:
        return {}
    cands.sort(key=lambda x: x[0], reverse=True)
    return dict(cands[0][2])


def official_fields_from_record(record: Mapping | None) -> dict:
    rec = dict(record or {})
    official_ep = _as_int(rec.get("official_ep"))
    tmdb_ep = _as_int(rec.get("tmdb_ep"))
    projected = _as_int(rec.get("projected_ep"))
    # Prefer the canonical already-published official_ep; fall back to the TMDB
    # last-aired value, then projected schedule value only for older cache rows.
    ep = official_ep or tmdb_ep or projected
    return {
        "official_ep": ep or None,
        "official_tmdb_ep": tmdb_ep or None,
        "official_projected_ep": projected or None,
        "official_season": rec.get("season"),
        "official_status": rec.get("status"),
        "official_tmdb_id": rec.get("tmdb_id"),
        "official_title": rec.get("title"),
        "official_updated_at": rec.get("updated_at"),
        "official_last_air_date": rec.get("last_air_date"),
        "air_weekdays": rec.get("air_weekdays"),
    }


def _live_record(gap: Mapping, live_lookup: Callable[[Mapping], Mapping | None] | None):
    if not callable(live_lookup):
        return {}
    try:
        got = live_lookup(dict(gap))
        return dict(got) if isinstance(got, Mapping) else {}
    except Exception:
        return {}


def classify_stall_gap(
    gap: Mapping,
    official_items: Mapping | None = None,
    *,
    live_lookup: Callable[[Mapping], Mapping | None] | None = None,
) -> dict:
    """Return a copy of `gap` with official verification + tier/action fields.

    Rules (user-approved):
    - external count <= cloud: no gap;
    - no official aired episode available: official_unknown (observe, no auto);
    - cloud >= official aired: false positive, P2 (cloud already caught up);
    - external count significantly exceeds official: false positive, P2
      (mixed/dual-version collection);
    - external count is below official: not confirmed, P2 observation;
    - cloud < official and external confirms near official: confirmed_true_gap,
      eligible for controlled auto remediation; only remediation failure becomes P1.
    """
    out = dict(gap or {})
    cloud_ep = _as_int(out.get("effective_cloud")) or _as_int(out.get("cloud_max")) or _as_int(out.get("cloud"))
    cloud_files = _as_int(out.get("cloud_n")) or _as_int(out.get("cloud_unique_eps")) or cloud_ep
    ext_ep = _as_int(out.get("ext_max")) or _as_int(out.get("ext"))
    core = str(out.get("core") or "").strip()
    off_rec = lookup_official(core, official_items)
    source = "lag_official_cache"
    if not off_rec:
        # Accept already-enriched audit fields so checks remain idempotent.
        if _as_int(out.get("official_ep")):
            off_rec = {
                "official_ep": out.get("official_ep"),
                "tmdb_ep": out.get("official_tmdb_ep"),
                "projected_ep": out.get("official_projected_ep"),
                "season": out.get("official_season"),
                "status": out.get("official_status"),
                "tmdb_id": out.get("official_tmdb_id"),
                "updated_at": out.get("official_updated_at") or out.get("off_updated"),
            }
            source = str(out.get("official_source") or "stall_audit")
        else:
            live = _live_record(out, live_lookup)
            if live:
                off_rec = live
                source = "tmdb_live_or_caller"
            else:
                source = "missing"
    off = official_fields_from_record(off_rec)
    official_ep = off["official_ep"] or 0
    raw_gap = max(0, ext_ep - cloud_ep)
    # Intermediate gaps: when the caller provides the actual cloud episode set,
    # compare every episode in 1..official_ep (not just the maximum).
    cloud_eps_raw = out.get("cloud_episodes")
    cloud_eps_set: set[int] = set()
    if isinstance(cloud_eps_raw, (list, tuple, set)):
        for _e in cloud_eps_raw:
            n = _as_int(_e)
            if n > 0:
                cloud_eps_set.add(n)
    missing: list[int] = []
    if official_ep:
        if cloud_eps_set:
            # Long-running shows often retain only a recent episode window in cloud.
            # Compare 1..official when cloud starts at E1..E3; otherwise compare from
            # the first retained episode through official to avoid a false 1..N-1 gap.
            _start = min(cloud_eps_set)
            if _start > 3:
                missing = [n for n in range(_start, official_ep + 1) if n not in cloud_eps_set]
            else:
                missing = [n for n in range(1, official_ep + 1) if n not in cloud_eps_set]
        elif cloud_ep > 0 and cloud_ep < official_ep:
            missing = list(range(cloud_ep + 1, official_ep + 1))
    live_raw_source = str(out.get("official_source") or source)
    live_authoritative = bool(live_raw_source.lower().startswith("tmdb_live") or out.get("official_verified_live") is True)
    official_status = str(out.get("official_status") or off.get("official_status") or "")
    out.update(off)
    out.update({
        "cloud_ep": cloud_ep,
        "ext_max": ext_ep,
        "cloud_episodes": sorted(cloud_eps_set) if cloud_eps_set else out.get("cloud_episodes"),
        "missing_episodes": missing,
        "missing_count": len(missing),
        "raw_gap": raw_gap,
        "gap": raw_gap,
        "official_source": (live_raw_source if live_raw_source.lower().startswith("tmdb_live") else (source if official_ep else "missing")),
        "official_verified": bool(official_ep),
        "official_gap": len(missing) if official_ep else None,
        "cloud_file_count": cloud_files,
        "completeness_gap": (len(missing) or max(0, official_ep - cloud_files)) if official_ep else None,
        "external_over_official": max(0, ext_ep - official_ep) if official_ep else None,
    })
    # A live TMDB check is authoritative for the official episode count, but an
    # external source must still confirm tail gaps (legacy guard for multi-season
    # / cumulative anime counts). Internal holes inside the retained cloud range
    # are true gaps as soon as cloud is otherwise current with an external source.
    internal_missing = bool(missing and cloud_ep and any(n <= cloud_ep for n in missing))
    tail_missing = bool(missing and not internal_missing)
    _margin = max(MIXED_OVER_FLOOR, int(round(official_ep * MIXED_OVER_RATIO)))
    external_confirms = bool(
        official_ep and missing and ext_ep <= official_ep + _margin and (
            (internal_missing and ext_ep >= cloud_ep) or
            (tail_missing and ext_ep >= official_ep) or
            (tail_missing and live_authoritative and ext_ep > cloud_ep)
        )
    )
    if official_ep and not missing and official_status == "Ended":
        cls, tier = "completed_archive", "OK"
        reason = "official_ended_and_cloud_complete"
        eligible = False
        external_mixed = False
    elif external_confirms:
        cls, tier = "confirmed_true_gap", "P1"
        reason = "cloud_missing_official_episodes" if internal_missing else "cloud_below_official_and_external_confirms"
        eligible = True
        external_mixed = False
    elif ext_ep <= cloud_ep:
        cls, tier = "no_gap", "OK"
        reason = "external_not_above_cloud"
        eligible = False
        external_mixed = False
    elif not official_ep:
        cls, tier = "official_unknown", "P2"
        reason = "official_aired_total_missing"
        eligible = False
        external_mixed = False
    elif cloud_ep >= official_ep:
        cls, tier = "false_positive_official_reached", "P2"
        reason = "cloud_already_at_official_aired_episode"
        eligible = False
        over = max(0, ext_ep - official_ep)
        external_mixed = bool(over > 0 and over > max(MIXED_OVER_FLOOR, int(round(official_ep * MIXED_OVER_RATIO))))
    else:
        over = max(0, ext_ep - official_ep)
        margin = max(MIXED_OVER_FLOOR, int(round(official_ep * MIXED_OVER_RATIO)))
        external_mixed = bool(over > margin)
        if external_mixed:
            cls, tier = "false_positive_external_mixed", "P2"
            reason = "external_count_significantly_exceeds_official"
            eligible = False
        elif ext_ep < official_ep:
            cls, tier = "unconfirmed_external_behind_official", "P2"
            reason = "external_source_does_not_confirm_official_gap"
            eligible = False
        else:
            cls, tier = "confirmed_true_gap", "P1"
            reason = "cloud_below_official_and_external_confirms"
            eligible = True
    out.update({
        "classification": cls,
        "tier": tier,
        "classification_reason": reason,
        "needs_action": bool(eligible),
        "remediation_eligible": bool(eligible),
        "external_mixed_suspected": bool(external_mixed),
        "completed_archive": bool(cls == "completed_archive"),
    })
    return out


def annotate_stall_gaps(gaps: list[Mapping], official_items: Mapping | None = None, *,
                         live_lookup: Callable[[Mapping], Mapping | None] | None = None) -> list[dict]:
    return [classify_stall_gap(g, official_items, live_lookup=live_lookup) for g in (gaps or [])]


def summarize_gap_classes(gaps: list[Mapping]) -> dict:
    counts = {
        "total": 0,
        "confirmed_true_gap": 0,
        "false_positive": 0,
        "unconfirmed": 0,
        "official_unknown": 0,
        "no_gap": 0,
    }
    for g in gaps or []:
        counts["total"] += 1
        c = str(g.get("classification") or "")
        if c == "confirmed_true_gap":
            counts["confirmed_true_gap"] += 1
        elif c.startswith("false_positive"):
            counts["false_positive"] += 1
        elif c == "official_unknown":
            counts["official_unknown"] += 1
        elif c == "no_gap":
            counts["no_gap"] += 1
        else:
            counts["unconfirmed"] += 1
    return counts
