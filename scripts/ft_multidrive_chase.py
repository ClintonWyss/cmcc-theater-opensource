#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ft_multidrive_chase.py — 三盘主备闭环编排器（PR-5）.

三大闭环能力:
1. failover-acquire（最高优先）:
   139 历史正常片某天突然被和谐且光鸭/115 尚无热备 -> 自动按 光鸭 -> 115 零中转补存、64KiB 验片并秒切 STRM。
2. promote-to-139（自动升级回迁 + 保留热备不删除）:
   对当前由光鸭/115 播放且 139 未被和谐的条目，检测 139 是否已落盘或出现干净分享 ->
   自动转存 139、64KiB 验证非 266,983B 后切换 STRM 指向 /dl/auto/，光鸭/115 副本完整保留作热备。
3. chase-series（光鸭/115 托管连载追新集）:
   针对在光鸭/115 托管中的未完结剧集/动漫，对比官方已播集数，优先 139 追更，无源则直接走光鸭->115 补齐新集。
"""
from __future__ import annotations

import argparse
import collections
import datetime
import inspect
import fcntl
import json
import os
import re
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

PROJ = Path(__file__).resolve().parents[1]
if str(PROJ / "scripts") not in sys.path:
    sys.path.insert(0, str(PROJ / "scripts"))

import ft_multidrive_ingest as ing  # noqa: E402
from lib import ft_env as _ft_env  # noqa: E402
from lib import ft_multidrive_catalog as mc  # noqa: E402
from lib.ft_139_uploader import RESTRICTED_CLIP_BYTES  # noqa: E402
from lib.ft_naming import core_name, ep_of, season_of  # noqa: E402

POLICY_PATH = PROJ / "ft_policy.json"
DB_PATH = PROJ / "data" / "app.db"
LOCK_PATH = Path("/tmp/ft_multidrive_chase.lock")

_NO_PROXY = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_NO_REDIR = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())


def verify_139_clean_playback(
    rel_media_path: str,
    *,
    gateway_base: str = _ft_env.casx_origin(),
    host_header: str = _ft_env.mv_domain(),
    timeout: float = 15.0,
) -> dict[str, Any]:
    """Verify a 139 /dl/auto/<rel> file returns 302 -> 206 non-266,983B valid container in memory."""
    url = gateway_base.rstrip("/") + "/dl/auto/" + urllib.parse.quote(rel_media_path.lstrip("/"), safe="/")
    req = urllib.request.Request(
        url,
        headers={"Host": host_header, "User-Agent": "Filmly/2.10.4", "X-FT-Probe": "1"},
        method="GET",
    )
    try:
        with _NO_REDIR.open(req, timeout=timeout) as r:
            return {"ok": False, "reason": f"expected_302_got_{r.status}"}
    except urllib.error.HTTPError as e:
        if e.code != 302:
            return {"ok": False, "reason": f"dl302_http_{e.code}"}
        cdn_url = str(e.headers.get("Location") or "").strip()
    except Exception as exc:
        return {"ok": False, "reason": f"dl302_err:{type(exc).__name__}"}

    if not cdn_url.startswith("http"):
        return {"ok": False, "reason": "bad_139_cdn_url"}

    req_cdn = urllib.request.Request(cdn_url, headers={"User-Agent": "Filmly/2.10.4", "Range": "bytes=0-65535"})
    try:
        with _NO_PROXY.open(req_cdn, timeout=timeout) as r_cdn:
            buf = r_cdn.read(65536)
            cr = str(r_cdn.headers.get("Content-Range") or "")
            m_tot = re.search(r"/(\d+)$", cr)
            total_sz = int(m_tot.group(1)) if m_tot else 0
            if r_cdn.status not in (200, 206):
                return {"ok": False, "reason": f"139_cdn_http_{r_cdn.status}"}
            if total_sz == RESTRICTED_CLIP_BYTES or len(buf) == RESTRICTED_CLIP_BYTES:
                return {"ok": False, "reason": "139_restricted_266983"}
            if not ing.is_valid_media_magic(buf, Path(rel_media_path).suffix):
                return {"ok": False, "reason": "139_invalid_magic"}
            return {"ok": True, "size_bytes": total_sz, "bytes_probed": len(buf)}
    except Exception as exc:
        return {"ok": False, "reason": f"139_cdn_err:{type(exc).__name__}"}


def _load_139_lsdir_files(db_path: Path = DB_PATH) -> dict[str, tuple[str, int]]:
    """Map cinema-relative stem (without ext) -> (full_path, size) from CASX 139 lsdir cache."""
    if not db_path.is_file():
        return {}
    out: dict[str, tuple[str, int]] = {}
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5.0)
    try:
        con.execute("PRAGMA query_only=ON")
        for fp, sz in con.execute(
            "SELECT full_path, size FROM drive_account_lsdir_cache WHERE is_dir=0 AND full_path LIKE '/家庭影院/%'"
        ):
            if not fp:
                continue
            rel = str(fp)[len("/家庭影院/"):].lstrip("/")
            ext = Path(rel).suffix.lower()
            if ext not in ing.VIDEO_EXTS:
                continue
            stem_key = rel[: -len(ext)]
            prev = out.get(stem_key)
            if prev is None or int(sz or 0) > prev[1]:
                out[stem_key] = (str(fp), int(sz or 0))
    finally:
        con.close()
    return out


_SEASON_SUBDIR_RE = re.compile(
    r"^(?:season\s*\d+|s\d{1,2}|第[0-9一二三四五六七八九十百]+季|specials?|sp|ova|番外)$",
    re.IGNORECASE,
)


def _infer_title_from_rel(rel_strm: str) -> tuple[str, int | None, int | None]:
    parts = [p for p in str(rel_strm or "").strip("/").split("/") if p]
    if len(parts) >= 2:
        folder = parts[-2]
        if len(parts) >= 3 and _SEASON_SUBDIR_RE.match(folder.strip()):
            folder = parts[-3]
    else:
        folder = Path(rel_strm).stem
    m_tid = re.search(r"\{tmdb-(\d+)\}", folder)
    tid = int(m_tid.group(1)) if m_tid else None
    m_yr = re.search(r"[\(（]((?:19|20)\d{2})[\)）]", folder)
    yr = int(m_yr.group(1)) if m_yr else None
    clean_t = re.sub(r"\s*\{tmdb-\d+\}", "", folder)
    clean_t = re.sub(r"\s*[\(（](?:19|20)\d{2}[\)）]", "", clean_t).strip()
    return clean_t, yr, tid


def run_failover_acquire(
    *,
    execute: bool = True,
    max_groups: int = 4,
    catalog_path: Path = mc.CATALOG_PATH,
    policy_path: Path = POLICY_PATH,
    ingest_fn=None,
) -> dict[str, Any]:
    """Acquire GuangYa->115 backups for 139-restricted entries that do not yet have a hot standby."""
    md_pol = ing.load_multidrive_policy(policy_path)
    if not md_pol.get("auto_acquire_backup_on_139_restricted", True):
        return {"ok": True, "skipped": "auto_acquire_disabled", "acquired": [], "waiting": []}

    cat = mc.load_catalog(catalog_path)
    cands = mc.list_failover_acquire_candidates(cat)
    if not cands:
        return {"ok": True, "candidates": 0, "acquired": [], "waiting": []}

    # Group by directory so multi-episode censorship acquires all missing episodes in one cloud restore
    grouped: dict[str, list[dict[str, Any]]] = collections.OrderedDict()
    for e in cands:
        rel_dir = str(e["rel_strm"]).rpartition("/")[0]
        grouped.setdefault(rel_dir, []).append(e)

    _ingest = ingest_fn or ing.ingest_zero_relay
    acquired = []
    waiting = []
    for rel_dir, items in list(grouped.items())[:max_groups]:
        sample = items[0]
        t_inf, y_inf, tid_inf = _infer_title_from_rel(sample["rel_strm"])
        title = sample.get("title") or t_inf
        year = sample.get("year") if sample.get("year") is not None else y_inf
        tmdb_id = sample.get("tmdb_id") if sample.get("tmdb_id") is not None else tid_inf
        mtype = sample.get("media_type") or mc.infer_media_type_from_rel(sample["rel_strm"])
        eps = sorted({
            int(it["episode"]) if it.get("episode") else int(ep_of(it["rel_strm"]) or 0)
            for it in items
        })
        eps = [x for x in eps if x > 0] if mtype != "movie" else None

        if mtype == "movie":
            rel_strm_map: dict[int | None, str] = {None: str(sample["rel_strm"])}
        else:
            rel_strm_map = {}
            for it in items:
                ep_num = int(it["episode"]) if it.get("episode") else int(ep_of(it["rel_strm"]) or 0)
                if ep_num > 0:
                    rel_strm_map[ep_num] = str(it["rel_strm"])

        res = _ingest(
            title=title,
            year=year,
            tmdb_id=tmdb_id,
            media_type=mtype,
            episodes=eps,
            target_rel_dir=rel_dir,
            rel_strm_map=rel_strm_map,
            providers_order=("guangya", "p115"),
            execute=execute,
            publish_after=False,
            catalog_path=catalog_path,
            policy_path=policy_path,
        )
        if res.get("ok"):
            acquired.append({
                "title": title, "rel_dir": rel_dir, "provider": res.get("provider"),
                "videos_count": res.get("videos_count"), "episodes": eps,
                "rel_strms": [str(it["rel_strm"]) for it in items],
            })
        else:
            waiting.append({
                "title": title, "rel_dir": rel_dir, "episodes": eps,
                "status": res.get("status"), "tried": len(res.get("tried") or []),
            })
    return {"ok": True, "candidates": len(cands), "acquired": acquired, "waiting": waiting}


def run_promote_to_139(
    *,
    execute: bool = True,
    max_titles: int = 6,
    catalog_path: Path = mc.CATALOG_PATH,
    db_path: Path = DB_PATH,
    policy_path: Path = POLICY_PATH,
    search_fn=None,
    create_t1_fn=None,
    verify_139_fn=None,
    lsdir_loader=None,
) -> dict[str, Any]:
    """Promote standby-primary (GuangYa/115) entries to 139 when clean 139 copies appear; keep backups!"""
    md_pol = ing.load_multidrive_policy(policy_path)
    if not md_pol.get("promote_to_139_enabled", True):
        return {"ok": True, "skipped": "promote_disabled", "promoted": [], "tier1_triggered": []}

    import ft_relay_pipeline as rp

    cat = mc.load_catalog(catalog_path)
    cands = mc.list_promotion_candidates(cat)
    if not cands:
        return {"ok": True, "candidates": 0, "promoted": [], "tier1_triggered": []}

    _lsdir = lsdir_loader or _load_139_lsdir_files
    _verify139 = verify_139_fn or verify_139_clean_playback
    _search = search_fn or rp.search_pansou_3drives
    _create_t1 = create_t1_fn or rp.create_casx_tier1_task

    cloud139_map = _lsdir(db_path) if lsdir_loader is None else _lsdir()
    promoted = []
    tier1_triggered = []
    checked_titles: set[tuple[str, str]] = set()

    # Build fallback index by (rel_dir, season, ep) and by movie rel_dir for unnormalized 139 arrivals
    by_dir_movie: dict[str, tuple[str, int]] = {}
    by_dir_ep: dict[tuple[str, int | None, int], tuple[str, int]] = {}
    for sk, (fp139, sz139) in cloud139_map.items():
        d_rel, _, fn_stem = sk.rpartition("/")
        if d_rel.startswith("电影/"):
            prev_m = by_dir_movie.get(d_rel)
            if prev_m is None or sz139 > prev_m[1]:
                by_dir_movie[d_rel] = (fp139, sz139)
        else:
            ev = ep_of(fn_stem)
            if ev is not None:
                sn = season_of(fn_stem, d_rel)
                for k_ep in ((d_rel, sn, int(ev)), (d_rel, None, int(ev))):
                    prev_e = by_dir_ep.get(k_ep)
                    if prev_e is None or sz139 > prev_e[1]:
                        by_dir_ep[k_ep] = (fp139, sz139)

    # Phase 1: Immediately promote any entry whose clean 139 copy is ALREADY present in 139 lsdir_cache!
    lock_p = catalog_path.parent / ".multidrive_catalog.lock"
    to_promote_now: list[tuple[dict[str, Any], str, int]] = []
    for entry in cands:
        rel = entry["rel_strm"]
        stem_key = rel[:-5] if rel.lower().endswith(".strm") else rel
        hit = cloud139_map.get(stem_key)
        if not hit:
            d_rel = rel.rpartition("/")[0]
            if entry.get("media_type") == "movie":
                hit = by_dir_movie.get(d_rel)
            else:
                ev = entry.get("episode") or ep_of(rel)
                sn = entry.get("season") if entry.get("season") is not None else season_of(rel, d_rel)
                if ev is not None:
                    hit = by_dir_ep.get((d_rel, sn, int(ev))) or by_dir_ep.get((d_rel, None, int(ev)))
        if not hit:
            continue
        fp139, sz139 = hit
        rel_media = fp139[len("/家庭影院/"):].lstrip("/") if fp139.startswith("/家庭影院/") else fp139.lstrip("/")
        vr = _verify139(rel_media)
        if vr.get("ok"):
            to_promote_now.append((entry, fp139, int(vr.get("size_bytes") or sz139)))

    if execute and to_promote_now:
        with mc.catalog_transaction(catalog_path, lock_path=lock_p) as live_cat:
            for entry, fp139, sz139 in to_promote_now:
                pr = mc.promote_to_139(
                    live_cat,
                    rel_strm=entry["rel_strm"],
                    cloud139_path=fp139,
                    size_bytes=sz139,
                )
                if pr.get("promoted"):
                    promoted.append({
                        "rel_strm": entry["rel_strm"],
                        "prev_provider": pr.get("prev_active_provider"),
                        "preserved_standbys": pr.get("preserved_standbys"),
                    })
    elif not execute and to_promote_now:
        for entry, fp139, _sz in to_promote_now:
            promoted.append({"rel_strm": entry["rel_strm"], "mode": "dry_run", "cloud139_path": fp139})

    # Phase 2: For remaining standby-primary titles not yet on 139, probe PanSou for new 139 shares
    promoted_rels = {x["rel_strm"] for x in promoted}
    for entry in cands:
        if len(checked_titles) >= max_titles:
            break
        if entry["rel_strm"] in promoted_rels:
            continue
        t_inf, y_inf, tid_inf = _infer_title_from_rel(entry["rel_strm"])
        title = entry.get("title") or t_inf
        year = entry.get("year") if entry.get("year") is not None else y_inf
        tmdb_id = entry.get("tmdb_id") if entry.get("tmdb_id") is not None else tid_inf
        mtype = "movie" if entry.get("media_type") == "movie" else (
            "anime" if (entry.get("media_type") == "anime" or str(entry.get("rel_strm") or "").startswith("动漫/")) else "tv"
        )
        tk = (mtype, title)
        if tk in checked_titles or not title:
            continue
        checked_titles.add(tk)
        blocked_kw = None
        if policy_path.is_file():
            try:
                blocked_kw = ((json.loads(policy_path.read_text(encoding="utf-8")).get("relay_pipeline") or {}).get("quality_gate") or {}).get("blocked_release_keywords")
            except (OSError, ValueError):
                blocked_kw = None
        ps = _search(title, blocked_kw, year=year, media_type=mtype)
        mobile_shares = ps.get("mobile") or []
        if not mobile_shares:
            continue
        t1 = _create_t1(
            title, year, tmdb_id, mtype, mobile_shares,
            is_ongoing=(mtype != "movie"),
            dry_run=not execute,
            trigger_run=execute,
        )
        if t1.get("ok"):
            tier1_triggered.append({
                "title": title, "media_type": mtype,
                "status": t1.get("status"), "task_id": t1.get("task_id"),
            })

    return {
        "ok": True,
        "candidates": len(cands),
        "promoted": promoted,
        "tier1_triggered": tier1_triggered,
    }


def _lookup_official_tv_progress(
    title: str,
    tmdb_id: int | None,
    year: int | None,
    *,
    target_season: int | None = None,
    lag_official_path: Path | None = None,
    tmdb_helper=None,
) -> tuple[int, str]:
    """Return (aired_ep, tmdb_status) using lag_official cache first, then live TMDB /tv/{id} detail."""
    lo_p = lag_official_path or (PROJ / "_fill" / "lag_official.json")
    if lo_p.is_file():
        try:
            lo_items = (json.loads(lo_p.read_text(encoding="utf-8")) or {}).get("items") or {}
            cn = core_name(title)
            hit = lo_items.get(cn)
            if isinstance(hit, dict) and int(hit.get("official_ep") or 0) > 0:
                hit_sn = int(hit.get("season") or 0)
                sn_ok = (not target_season) or (not hit_sn) or (hit_sn == int(target_season))
                # For active Returning Series whose season is not full yet, refresh live TMDB if cache > 4h old
                stale_returning = False
                if sn_ok and hit.get("status") == "Returning Series" and tmdb_helper is not None and getattr(tmdb_helper, "api_key", ""):
                    stot = int(hit.get("season_total_eps") or 0)
                    oep = int(hit.get("official_ep") or 0)
                    if not stot or oep < stot:
                        upd_s = str(hit.get("updated_at") or "")
                        try:
                            import datetime as _dt
                            upd_ts = _dt.datetime.strptime(upd_s, "%Y-%m-%d %H:%M:%S").timestamp()
                            stale_returning = (time.time() - upd_ts) > 4 * 3600
                        except Exception:
                            stale_returning = False
                if sn_ok and not stale_returning:
                    return int(hit["official_ep"]), str(hit.get("status") or "")
        except (OSError, ValueError):
            pass

    if tmdb_helper is not None and getattr(tmdb_helper, "api_key", ""):
        tid = tmdb_id
        if not tid:
            meta = tmdb_helper.lookup(f"{title} ({year})" if year else title, prefer_type="tv")
            tid = (meta or {}).get("tmdb_id")
        if tid:
            try:
                u = f"{tmdb_helper.api_base}/tv/{int(tid)}?api_key={tmdb_helper.api_key}&language=zh-CN"
                with _NO_PROXY.open(urllib.request.Request(u), timeout=10) as r:
                    det = json.loads(r.read(2 * 1024 * 1024).decode("utf-8", "replace"))
                import datetime as _dt_live
                today_cst = _dt_live.datetime.now().strftime("%Y-%m-%d")
                status_str = str(det.get("status") or "")
                last_ep = det.get("last_episode_to_air") or {}
                next_ep = det.get("next_episode_to_air") or {}
                last_sn = int(last_ep.get("season_number") or 0)
                last_num = int(last_ep.get("episode_number") or 0)
                next_sn = int(next_ep.get("season_number") or 0)
                next_num = int(next_ep.get("episode_number") or 0)
                next_date = str(next_ep.get("air_date") or "")

                def _boost_same_day(base_sn: int, base_num: int) -> int:
                    eff = base_num
                    if next_num and (not base_sn or next_sn == base_sn) and next_date and next_date <= today_cst:
                        eff = max(eff, next_num)
                        try:
                            q_sn = base_sn or next_sn or 1
                            u_sn = f"{tmdb_helper.api_base}/tv/{int(tid)}/season/{int(q_sn)}?api_key={tmdb_helper.api_key}&language=zh-CN"
                            with _NO_PROXY.open(urllib.request.Request(u_sn), timeout=10) as r_sn:
                                sn_det = json.loads(r_sn.read(2 * 1024 * 1024).decode("utf-8", "replace"))
                            for er in (sn_det.get("episodes") or []):
                                ad = str(er.get("air_date") or "")
                                ev = int(er.get("episode_number") or 0)
                                if ad and ad <= today_cst and ev > eff:
                                    eff = ev
                        except Exception:
                            pass
                    return eff

                if target_season and isinstance(det.get("seasons"), list):
                    if last_sn == int(target_season) and last_num > 0:
                        return _boost_same_day(last_sn, last_num), status_str
                    if next_sn == int(target_season) and next_num > 0 and next_date and next_date <= today_cst:
                        return _boost_same_day(next_sn, next_num), status_str
                    for sn_row in det["seasons"]:
                        if int(sn_row.get("season_number") or -1) == int(target_season):
                            ec = int(sn_row.get("episode_count") or 0)
                            if ec > 0:
                                return ec, status_str
                aired = _boost_same_day(last_sn, last_num) if last_num > 0 else int(det.get("number_of_episodes") or 0)
                return aired, status_str
            except Exception:
                pass
    return 0, ""


_PANSOU_ADV_EP_RE = re.compile(
    r"(?:更新至?|更至|连载至?)\s*第?\s*E?P?(\d{1,4})\s*[集话期]?"
    r"|(?:S\d{1,2}E|(?<![A-Za-z])EP?)(\d{1,4})(?!\d)"
    r"|(?:[-~至到]\s*E?)(\d{1,4})\s*[集话]",
    re.I,
)
_PANSOU_TOTAL_EP_RE = re.compile(
    r"(?:(?<!/)(?:全|共)\s*第?\s*(\d{1,4})\s*[集话期]|(\d{1,4})\s*[集话]全)",
    re.I,
)
_ONGOING_MARKER_RE = re.compile(r"(?:更新中|连载中|更至|更新至|更新\s*\d+\s*[集话期])", re.I)


def parse_pansou_advertised_ep(
    ps_result: dict[str, Any] | None,
    *,
    max_owned: int = 0,
    explicit_dir_season: int | None = None,
    season_total: int = 0,
    max_jump: int = 20,
) -> int:
    """Extract highest safe advertised episode number from PanSou share notes across 139/GuangYa/115."""
    if not isinstance(ps_result, dict):
        return 0
    upper_cap = max_owned + max(1, int(max_jump))
    if season_total > 0:
        upper_cap = min(upper_cap, int(season_total))
    best = 0
    for drv in ("mobile", "guangya", "115"):
        for item in (ps_result.get(drv) or [])[:15]:
            note = str((item or {}).get("note") or "")
            if not note:
                continue
            note_sn = season_of(note)
            if explicit_dir_season is not None:
                if int(explicit_dir_season) > 1:
                    if note_sn != int(explicit_dir_season):
                        continue
                elif note_sn is not None and int(note_sn) != int(explicit_dir_season):
                    continue
            for m in _PANSOU_ADV_EP_RE.finditer(note):
                for g in m.groups():
                    if g and g.isdigit():
                        v = int(g)
                        if max_owned < v <= upper_cap:
                            best = max(best, v)
            # Only trust "全N集 / 共N集 / N集全" when the note does NOT also declare ongoing ("更新中/全22集")
            if not _ONGOING_MARKER_RE.search(note):
                for m in _PANSOU_TOTAL_EP_RE.finditer(note):
                    for g in m.groups():
                        if g and g.isdigit():
                            v = int(g)
                            if max_owned < v <= upper_cap:
                                best = max(best, v)
    return best


def parse_pansou_latest_ts(ps_result: dict[str, Any] | None) -> float:
    """Return newest Unix timestamp among PanSou share hits (0.0 if absent/unparseable)."""
    if not isinstance(ps_result, dict):
        return 0.0
    best = 0.0
    for drv in ("mobile", "guangya", "115"):
        for item in (ps_result.get(drv) or [])[:15]:
            dt_s = str((item or {}).get("datetime") or "").strip()
            if not dt_s:
                continue
            ts = ing._parse_iso_ts(dt_s)
            if ts > best:
                best = ts
    return best


def compute_chase_cooldown_sec(
    fails: int,
    *,
    is_stalled: bool = False,
    status_str: str = "",
    now_ts: float | None = None,
) -> int:
    """Tiered retry cooldown: fast prime-time retries for active airing shows, long cooldown for dead legacy tasks."""
    f = max(1, int(fails))
    if is_stalled:
        return min(24 * 3600, 6 * 3600 * (2 ** min(f - 1, 2)))
    if status_str in ("Ended", "Canceled"):
        if f == 1:
            return 30 * 60
        if f == 2:
            return 2 * 3600
        return min(24 * 3600, 6 * 3600 * (2 ** min(f - 3, 2)))
    cst = datetime.timezone(datetime.timedelta(hours=8))
    hr = datetime.datetime.fromtimestamp(time.time() if now_ts is None else float(now_ts), cst).hour
    if hr >= 18 or hr == 0:
        return 10 * 60 if f == 1 else 20 * 60
    return min(2 * 3600, 30 * 60 * (2 ** min(f - 1, 2)))


def _load_chase_backoff(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        d = json.loads(path.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _save_chase_backoff(path: Path, data: dict[str, Any]) -> None:
    try:
        from lib.ft_common import atomic_write_json
        atomic_write_json(str(path), data)
    except Exception:
        pass


def run_series_chase(
    *,
    execute: bool = True,
    max_series: int = 0,
    time_budget_sec: float = 340.0,
    catalog_path: Path = mc.CATALOG_PATH,
    db_path: Path = DB_PATH,
    policy_path: Path = POLICY_PATH,
    official_ep_fn=None,
    ingest_fn=None,
    search_fn=None,
    create_t1_fn=None,
    lsdir_loader=None,
) -> dict[str, Any]:
    """Chase newly aired episodes for ongoing TV/anime series currently hosted in multidrive_catalog.

    Unions owned episodes across 139 lsdir_cache + multidrive_catalog, and checks Tier 1 (139) before GuangYa/115.
    """
    started_mono = time.monotonic()
    cat = mc.load_catalog(catalog_path)
    by_dir: dict[str, list[dict[str, Any]]] = collections.OrderedDict()
    for entry in (cat.get("entries") or {}).values():
        if not isinstance(entry, dict):
            continue
        if entry.get("media_type") not in ("tv", "anime"):
            continue
        if mc.resolve_active_provider(entry) not in ("guangya", "p115"):
            continue
        rel_dir = str(entry["rel_strm"]).rpartition("/")[0]
        by_dir.setdefault(rel_dir, []).append(entry)

    # Also discover ongoing/incomplete TV/anime series outside multidrive_catalog (derived relative to
    # catalog_path.parent so isolated temp-dir unit tests stay unaffected):
    # (1) relay_ledger PUBLISHED TV/anime dirs with no enabled CASX task (e.g. 新聊斋 / 广州风云)
    # (2) auto_stalled (dead-share) disabled drama tasks still missing aired episodes (e.g. 镀金时代 S4)
    fill_dir = Path(catalog_path).parent
    enabled_casx_rels: set[str] = set()
    enabled_casx_meta: dict[str, dict[str, Any]] = {}
    abandoned_rels: set[str] = set()
    if db_path and Path(db_path).is_file():
        try:
            _con_c = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5.0)
            _con_c.execute("PRAGMA query_only=ON")
            _tcols = {c[1] for c in _con_c.execute("PRAGMA table_info(tasks)")}
            _ab_ids: set[int] = set()
            _tl_c_p = fill_dir / "task_lifecycle.json"
            if _tl_c_p.is_file():
                _tl_c = json.loads(_tl_c_p.read_text(encoding="utf-8")) or {}
                _ab_ids = {int(x) for x in (_tl_c.get("manual_abandoned") or []) if str(x).isdigit()}
            _sel_saved = "transferred_progress_saved_at" if "transferred_progress_saved_at" in _tcols else "NULL"
            _sel_upd = "updated_at" if "updated_at" in _tcols else "NULL"
            for _cid, _cen, _csp, _cpat, _ctyp, _csaved, _cupd in _con_c.execute(
                f"SELECT id, enabled, savepath, pattern, task_type, {_sel_saved}, {_sel_upd} FROM tasks WHERE savepath IS NOT NULL"
            ):
                _rel_c = str(_csp).replace("/家庭影院/", "").strip("/")
                if int(_cid) in _ab_ids and _rel_c:
                    abandoned_rels.add(_rel_c)
                if int(_cen or 0) == 1 and str(_ctyp or "") == "drama" and str(_cpat or "").strip() != "^NOMATCH$":
                    enabled_casx_rels.add(_rel_c)
                    _saved_ts = ing._parse_iso_ts(str(_csaved or ""))
                    _upd_ts = ing._parse_iso_ts(str(_cupd or "").replace(" ", "T") + "+08:00") if _cupd else 0.0
                    prev_m = enabled_casx_meta.get(_rel_c) or {}
                    enabled_casx_meta[_rel_c] = {
                        "last_saved_ts": max(float(prev_m.get("last_saved_ts") or 0.0), _saved_ts),
                        "updated_ts": max(float(prev_m.get("updated_ts") or 0.0), _upd_ts),
                    }
            _con_c.close()
        except Exception:
            pass

    extra_relay_dirs: dict[str, dict[str, Any]] = collections.OrderedDict()
    _rl_c_p = fill_dir / "relay_ledger.json"
    if _rl_c_p.is_file():
        try:
            _rl_jobs = (json.loads(_rl_c_p.read_text(encoding="utf-8")) or {}).get("jobs") or {}
            for _rj in (_rl_jobs.values() if isinstance(_rl_jobs, dict) else []):
                if not isinstance(_rj, dict) or _rj.get("media_type") == "movie":
                    continue
                if _rj.get("state") != "PUBLISHED":
                    continue
                _rd = str(_rj.get("multidrive_rel_dir") or "").strip("/")
                if not _rd and _rj.get("final_139_dir"):
                    _rd = str(_rj["final_139_dir"]).replace("/139/家庭影院/", "").strip("/")
                if not (_rd.startswith("电视剧/") or _rd.startswith("动漫/")):
                    continue
                if _rd in by_dir or _rd in enabled_casx_rels or _rd in abandoned_rels or _rd in extra_relay_dirs:
                    continue
                extra_relay_dirs[_rd] = {
                    "rel_strm": _rd + "/S01E01.strm",
                    "title": _rj.get("title"),
                    "year": _rj.get("year"),
                    "tmdb_id": _rj.get("tmdb_id"),
                    "media_type": "anime" if _rd.startswith("动漫/") else "tv",
                    "season": season_of(_rd) or 1,
                }
        except Exception:
            pass

    _lag_c_items = {}
    _lag_c_p = fill_dir / "lag_official.json"
    if _lag_c_p.is_file():
        try:
            _lag_c_items = (json.loads(_lag_c_p.read_text(encoding="utf-8")) or {}).get("items") or {}
        except Exception:
            _lag_c_items = {}

    _tl_c_p = fill_dir / "task_lifecycle.json"
    if _tl_c_p.is_file() and _lag_c_items:
        try:
            _tl_tasks = (json.loads(_tl_c_p.read_text(encoding="utf-8")) or {}).get("tasks") or {}
            for _tv in (_tl_tasks.values() if isinstance(_tl_tasks, dict) else []):
                if not isinstance(_tv, dict) or _tv.get("stop_reason") != "auto_exhausted_or_dead_share":
                    continue
                _rd = str(_tv.get("savepath") or "").replace("/家庭影院/", "").strip("/")
                if not (_rd.startswith("电视剧/") or _rd.startswith("动漫/")):
                    continue
                if _rd in by_dir or _rd in enabled_casx_rels or _rd in abandoned_rels or _rd in extra_relay_dirs:
                    continue
                t_inf, y_inf, tid_inf = _infer_title_from_rel(_rd + "/S01E01.strm")
                _lag_hit = _lag_c_items.get(core_name(t_inf or os.path.basename(_rd)))
                if not isinstance(_lag_hit, dict) or int(_lag_hit.get("official_ep") or 0) <= 0:
                    continue
                extra_relay_dirs[_rd] = {
                    "rel_strm": _rd + "/S01E01.strm",
                    "title": t_inf,
                    "year": y_inf,
                    "tmdb_id": tid_inf or _lag_hit.get("tmdb_id"),
                    "media_type": "anime" if _rd.startswith("动漫/") else "tv",
                    "season": season_of(_rd) or 1,
                }
        except Exception:
            pass

    # (3) Bridge enabled 139 CASX drama tasks whose 139 share quietly stopped updating (>= 48h idle or Ended)
    #     while TMDB shows a bounded missing episode gap (e.g. FX战士久留美 E11->12).
    _now_disc = time.time()
    if enabled_casx_meta and _lag_c_items:
        for _rd, _em in enabled_casx_meta.items():
            if not (_rd.startswith("电视剧/") or _rd.startswith("动漫/")):
                continue
            if _rd in by_dir or _rd in abandoned_rels or _rd in extra_relay_dirs:
                continue
            t_inf, y_inf, tid_inf = _infer_title_from_rel(_rd + "/S01E01.strm")
            _lag_hit = None
            if tid_inf:
                for _lv in _lag_c_items.values():
                    if isinstance(_lv, dict) and _lv.get("tmdb_id") == tid_inf:
                        _lag_hit = _lv
                        break
            if _lag_hit is None:
                _lag_hit = _lag_c_items.get(core_name(t_inf or os.path.basename(_rd)))
            if not isinstance(_lag_hit, dict):
                continue
            _off_ep = int(_lag_hit.get("official_ep") or 0)
            if _off_ep <= 0:
                continue
            _last_s = float(_em.get("last_saved_ts") or 0.0)
            _last_u = float(_em.get("updated_ts") or 0.0)
            _idle_s = _now_disc - max(_last_s, 0.0)
            if _last_s > 0 and _idle_s < 48 * 3600 and _lag_hit.get("status") != "Ended":
                continue
            if _last_s == 0 and _last_u > 0 and (_now_disc - _last_u) < 48 * 3600:
                continue
            _loc_check = PROJ / "strm" / _rd
            if not _loc_check.is_dir():
                continue
            _ph_skip: set[int] = set()
            _pl_b = PROJ / "placeholder_list.json"
            if _pl_b.is_file():
                try:
                    for _pit_b in (json.loads(_pl_b.read_text(encoding="utf-8")) or {}).get("items") or []:
                        if str(_pit_b.get("dir") or "").rstrip("/") == str(_loc_check).rstrip("/"):
                            _ph_skip = {int(x) for x in (_pit_b.get("eps") or []) if str(x).isdigit()}
                            break
                except Exception:
                    pass
            _loc_eps = []
            for fn in os.listdir(_loc_check):
                if not fn.endswith(".strm"):
                    continue
                ev = ep_of(fn)
                if ev and 0 < int(ev) < 1900 and int(ev) not in _ph_skip:
                    _loc_eps.append(int(ev))
            if not _loc_eps:
                continue
            _gap_est = _off_ep - max(_loc_eps)
            if not (0 < _gap_est <= 15):
                continue
            extra_relay_dirs[_rd] = {
                "rel_strm": _rd + "/S01E01.strm",
                "title": _lag_hit.get("title") or t_inf,
                "year": y_inf,
                "tmdb_id": tid_inf or _lag_hit.get("tmdb_id"),
                "media_type": "anime" if _rd.startswith("动漫/") else "tv",
                "season": season_of(_rd) or 1,
            }

    # Mark auto_stalled entries so active airing multidrive/relay series always run BEFORE dead-share stalled tasks
    stalled_rel_set: set[str] = set()
    if _tl_c_p.is_file():
        try:
            _tl_mark = (json.loads(_tl_c_p.read_text(encoding="utf-8")) or {}).get("tasks") or {}
            for _tvm in (_tl_mark.values() if isinstance(_tl_mark, dict) else []):
                if isinstance(_tvm, dict) and _tvm.get("stop_reason") == "auto_exhausted_or_dead_share":
                    _rdm = str(_tvm.get("savepath") or "").replace("/家庭影院/", "").strip("/")
                    if _rdm:
                        stalled_rel_set.add(_rdm)
        except Exception:
            pass

    # Priority order: (1) active multidrive_catalog sorted by most recently updated desc,
    # (2) relay_ledger PUBLISHED ongoing shows, (3) auto_stalled dead-share tasks LAST.
    def _latest_ts(ents: list[dict[str, Any]]) -> str:
        return max((str(e.get("updated_at") or "") for e in ents), default="")

    md_sorted = sorted(by_dir.items(), key=lambda kv: _latest_ts(kv[1]), reverse=True)
    relay_only = [(d, [s]) for d, s in extra_relay_dirs.items() if d not in stalled_rel_set]
    stalled_only = [(d, [s]) for d, s in extra_relay_dirs.items() if d in stalled_rel_set]
    all_targets: list[tuple[str, list[dict[str, Any]]]] = md_sorted + relay_only + stalled_only

    if not all_targets:
        return {"ok": True, "series_checked": 0, "chased": []}

    _ingest = ingest_fn or ing.ingest_zero_relay
    _lsdir = lsdir_loader or _load_139_lsdir_files
    cloud139_map = _lsdir(db_path) if lsdir_loader is None else _lsdir()
    eps139_by_dir: dict[str, set[tuple[int | None, int]]] = collections.defaultdict(set)
    for sk in cloud139_map:
        d_rel, _, fn_stem = sk.rpartition("/")
        ev = ep_of(fn_stem)
        if ev is not None:
            eps139_by_dir[d_rel].add((season_of(fn_stem, d_rel), int(ev)))

    # Preload placeholder_list once so owned_eps never counts declared fake placeholders as real episodes
    decl_ph_by_dir: dict[str, set[int]] = {}
    _pl_p = PROJ / "placeholder_list.json"
    if _pl_p.is_file():
        try:
            for _pit in (json.loads(_pl_p.read_text(encoding="utf-8")) or {}).get("items") or []:
                _pd = str(_pit.get("dir") or "").rstrip("/")
                if _pd:
                    decl_ph_by_dir[_pd] = {int(x) for x in (_pit.get("eps") or []) if str(x).isdigit()}
        except Exception:
            pass

    import ft_relay_pipeline as rp
    _search = search_fn or rp.search_pansou_3drives
    _create_t1 = create_t1_fn or rp.create_casx_tier1_task
    blocked_kw = None
    if policy_path.is_file():
        try:
            blocked_kw = ((json.loads(policy_path.read_text(encoding="utf-8")).get("relay_pipeline") or {}).get("quality_gate") or {}).get("blocked_release_keywords")
        except (OSError, ValueError):
            blocked_kw = None

    tmdb = None
    if official_ep_fn is None:
        from lib.ft_tmdb import TMDBHelper
        tmdb = TMDBHelper()

    lag_p_local = fill_dir / "lag_official.json"
    backoff_p = fill_dir / "multidrive_chase_backoff.json"
    use_backoff = (official_ep_fn is None)
    backoff_state = _load_chase_backoff(backoff_p) if use_backoff else {}
    backoff_dirty = False
    now_ts = time.time()
    allow_live_pansou_probe = (search_fn is not None) or (official_ep_fn is None and ingest_fn is None)

    chased = []
    skipped_backoff = []
    budget_used = 0
    checked = 0
    p115_cookie_dead_in_run = False
    for rel_dir, items in all_targets:
        if max_series > 0 and budget_used >= max_series:
            break
        if time_budget_sec > 0 and (time.monotonic() - started_mono) >= time_budget_sec:
            break
        checked += 1
        sample = items[0]
        is_extra = (rel_dir in extra_relay_dirs)
        is_stalled = (rel_dir in stalled_rel_set)
        t_inf, y_inf, tid_inf = _infer_title_from_rel(sample["rel_strm"])
        title = sample.get("title") or t_inf
        year = sample.get("year") if sample.get("year") is not None else y_inf
        tmdb_id = sample.get("tmdb_id") if sample.get("tmdb_id") is not None else tid_inf
        mtype = sample.get("media_type") or "tv"
        explicit_dir_sn = season_of("", rel_dir)
        target_sn = explicit_dir_sn or sample.get("season") or season_of(sample["rel_strm"], rel_dir)
        filter_sn = explicit_dir_sn  # Only filter owned episodes by season when directory itself names a season

        owned_eps: set[int] = set()
        if not is_extra:
            owned_eps = {
                int(it["episode"]) if it.get("episode") else int(ep_of(it["rel_strm"]) or 0)
                for it in items
            }
        # Union 139 owned episodes in the same directory
        for sn139, ev139 in eps139_by_dir.get(rel_dir, set()):
            if filter_sn is None or sn139 is None or int(sn139) == int(filter_sn):
                owned_eps.add(int(ev139))
        # Always union local real strm_raw/ (and non-placeholder strm/) for ALL dirs so stale lsdir_cache
        # or cross-season filenames (e.g. 罚罪2) never waste chase budget on already-owned episodes.
        _raw_d = PROJ / "strm_raw" / rel_dir
        if _raw_d.is_dir():
            for _fn in os.listdir(_raw_d):
                if not _fn.endswith(".strm"):
                    continue
                _ev = ep_of(_fn)
                if _ev and 0 < _ev < 1900:
                    _sn_f = season_of(_fn, rel_dir)
                    if filter_sn is None or _sn_f is None or int(_sn_f) == int(filter_sn):
                        owned_eps.add(int(_ev))
        _loc_d = PROJ / "strm" / rel_dir
        _decl_ph = decl_ph_by_dir.get(str(_loc_d).rstrip("/"), set())
        if _loc_d.is_dir():
            for _fn in os.listdir(_loc_d):
                if not _fn.endswith(".strm"):
                    continue
                _ev = ep_of(_fn)
                if _ev and 0 < _ev < 1900 and int(_ev) not in _decl_ph:
                    _sn_f = season_of(_fn, rel_dir)
                    if filter_sn is None or _sn_f is None or int(_sn_f) == int(filter_sn):
                        owned_eps.add(int(_ev))
        owned_eps.discard(0)
        if not owned_eps:
            continue
        max_owned = max(owned_eps)

        if official_ep_fn is not None:
            aired_ep, status_str = official_ep_fn(title, tmdb_id, year)
        else:
            aired_ep, status_str = _lookup_official_tv_progress(
                title, tmdb_id, year, target_season=target_sn,
                lag_official_path=lag_p_local if lag_p_local.is_file() else None,
                tmdb_helper=tmdb,
            )

        if status_str in ("Ended", "Canceled") and max_owned >= aired_ep:
            continue

        _t1_mtype = "anime" if (mtype == "anime" or rel_dir.startswith("动漫/")) else "tv"
        ps_cached = None
        effective_aired = int(aired_ep or 0)
        _lag_rec = _lag_c_items.get(core_name(title)) or {}
        _season_tot = int(_lag_rec.get("season_total_eps") or 0) if (not explicit_dir_sn or int(_lag_rec.get("season") or 0) in (0, int(explicit_dir_sn))) else 0

        # Do NOT let TMDB lag / UTC-8 / missing air_dates / SVIP early drops blind active ongoing series!
        # Probe fast local PanSou for ongoing (non-Ended, non-stalled) shows to detect live newer episodes (e.g. 新聊斋 E15-16, 广州风云 E13-14, 心诉 E09-10).
        if allow_live_pansou_probe and (status_str not in ("Ended", "Canceled")) and (not is_stalled):
            try:
                ps_cached = _search(title, blocked_kw, year=year, media_type=_t1_mtype)
                ps_adv = parse_pansou_advertised_ep(
                    ps_cached,
                    max_owned=max_owned,
                    explicit_dir_season=explicit_dir_sn,
                    season_total=_season_tot,
                )
                if ps_adv > effective_aired:
                    effective_aired = ps_adv
            except Exception:
                ps_cached = None

        if effective_aired <= max_owned:
            continue
        missing = [e for e in range(1, min(effective_aired, max_owned + 20) + 1) if e > max_owned and e not in owned_eps]
        if not missing:
            continue

        # Tiered failure cooldown with live PanSou freshness bypass:
        # Active airing shows retry every 10-20m during prime window (and immediately if PanSou has a newer hit!).
        latest_ps_ts = parse_pansou_latest_ts(ps_cached) if ps_cached is not None else 0.0
        if use_backoff:
            bo = backoff_state.get(rel_dir)
            if isinstance(bo, dict) and bo.get("missing") == missing:
                bo_ts = float(bo.get("ts") or 0.0)
                has_fresh_source = (latest_ps_ts > bo_ts + 60.0)
                if not has_fresh_source:
                    fails = max(1, int(bo.get("failures") or 1))
                    cooldown_sec = compute_chase_cooldown_sec(
                        fails, is_stalled=is_stalled, status_str=status_str, now_ts=now_ts,
                    )
                    if (now_ts - bo_ts) < cooldown_sec:
                        skipped_backoff.append({
                            "title": title,
                            "missing": missing,
                            "fails": fails,
                            "cooldown_min": round(cooldown_sec / 60.0, 1),
                            "retry_in_min": round((cooldown_sec - (now_ts - bo_ts)) / 60.0, 1),
                        })
                        continue

        # Strict Tier 1 priority: try 139 first before falling back to GuangYa -> 115,
        # EXCEPT when rel_dir already has an enabled CASX 139 task (bridged stale-139 shows must NOT spawn duplicate T1 tasks!).
        tier1_handled = False
        ps_for_ingest = ps_cached
        is_bridged_139 = (rel_dir in enabled_casx_rels)
        if (not is_bridged_139) and (search_fn is not None or ingest_fn is None):
            try:
                ps = ps_cached if ps_cached is not None else _search(title, blocked_kw, year=year, media_type=_t1_mtype)
                ps_for_ingest = ps
                mobile_shares = ps.get("mobile") or []
                if mobile_shares:
                    t1 = _create_t1(
                        title, year, tmdb_id, _t1_mtype, mobile_shares,
                        is_ongoing=True, dry_run=not execute, trigger_run=execute,
                    )
                    if t1.get("ok"):
                        _t1_st = t1.get("status") or "TIER1_TRIGGERED"
                        if _t1_st != "ALREADY_IN_CASX":
                            chased.append({
                                "title": title, "rel_dir": rel_dir, "missing": missing,
                                "ok": True, "provider": "cloud139", "status": _t1_st,
                            })
                            if use_backoff and rel_dir in backoff_state:
                                backoff_state.pop(rel_dir, None)
                                if execute:
                                    _save_chase_backoff(backoff_p, backoff_state)
                                    backoff_dirty = False
                                else:
                                    backoff_dirty = True
                            budget_used += 1
                            tier1_handled = True
            except Exception:
                tier1_handled = False
        if tier1_handled:
            continue

        # Extract known-good continuing share URLs from multidrive_catalog (most recently updated first)
        pref_urls: list[str] = []
        if not is_extra:
            _src_pairs: list[tuple[str, str]] = []
            for _it in items:
                _reps = (_it.get("replicas") or {}) if isinstance(_it, dict) else {}
                for _pk in ("guangya", "p115"):
                    _rep = _reps.get(_pk) or {}
                    _su = str(_rep.get("source_url") or "").strip()
                    if _su:
                        _src_pairs.append((str(_rep.get("updated_at") or _it.get("updated_at") or ""), _su))
            for _, _su in sorted(_src_pairs, key=lambda x: x[0], reverse=True):
                if _su not in pref_urls:
                    pref_urls.append(_su)

        if time_budget_sec > 0 and (time_budget_sec - (time.monotonic() - started_mono)) < 55.0:
            break
        _prov_order = ("guangya",) if p115_cookie_dead_in_run else ("guangya", "p115")
        _ing_kw: dict[str, Any] = {
            "title": title, "year": year, "tmdb_id": tmdb_id, "media_type": mtype,
            "episodes": missing, "target_rel_dir": rel_dir,
            "providers_order": _prov_order,
            "execute": execute, "publish_after": False,
            "catalog_path": catalog_path, "policy_path": policy_path,
        }
        try:
            _sig_params = inspect.signature(_ingest).parameters
            _has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in _sig_params.values())
            if pref_urls and ("preferred_urls" in _sig_params or _has_var_kw):
                _ing_kw["preferred_urls"] = pref_urls
            if ps_for_ingest is not None and ("ps_prefetched" in _sig_params or _has_var_kw):
                _ing_kw["ps_prefetched"] = ps_for_ingest
            if "offline_timeout_sec" in _sig_params or _has_var_kw:
                if time_budget_sec > 0:
                    _rem = time_budget_sec - (time.monotonic() - started_mono)
                    _ing_kw["offline_timeout_sec"] = max(20, min(120, int(_rem - 45)))
                else:
                    _ing_kw["offline_timeout_sec"] = 120
            if time_budget_sec > 0 and ("deadline_mono" in _sig_params or _has_var_kw):
                _ing_kw["deadline_mono"] = started_mono + time_budget_sec
        except Exception:
            pass

        res = _ingest(**_ing_kw)
        ok_ing = bool(res.get("ok"))
        _tried_brief = [
            f"{t.get('provider')}:{t.get('mode')}:{str(t.get('error') or '')[:80]}"
            for t in (res.get("tried") or [])[:6]
        ]
        if any("p115_cookie_expired_990001" in tb or "p115_cookie_missing" in tb for tb in _tried_brief):
            p115_cookie_dead_in_run = True
        ch_rec: dict[str, Any] = {
            "title": title, "rel_dir": rel_dir, "missing": missing,
            "ok": ok_ing, "provider": res.get("provider"), "status": res.get("status"),
        }
        if not ok_ing and _tried_brief:
            ch_rec["tried"] = _tried_brief
        chased.append(ch_rec)
        if (not ok_ing) and res.get("status") == "TIME_BUDGET_EXCEEDED":
            # Stop cleanly without recording a source-failure cooldown; next cycle will resume this show.
            break
        if use_backoff and execute:
            if ok_ing:
                if rel_dir in backoff_state:
                    backoff_state.pop(rel_dir, None)
                    _save_chase_backoff(backoff_p, backoff_state)
                    backoff_dirty = False
            else:
                prev_bo = backoff_state.get(rel_dir) if isinstance(backoff_state.get(rel_dir), dict) else {}
                prev_f = int(prev_bo.get("failures") or 0) if prev_bo.get("missing") == missing else 0
                first_ts = float(prev_bo.get("first_fail_ts") or prev_bo.get("ts") or now_ts) if prev_f > 0 else now_ts
                backoff_state[rel_dir] = {
                    "missing": missing,
                    "failures": prev_f + 1,
                    "status": res.get("status"),
                    "ts": now_ts,
                    "first_fail_ts": first_ts,
                    "is_stalled": bool(is_stalled),
                    "latest_ps_ts": latest_ps_ts,
                    "tried": _tried_brief,
                }
                _save_chase_backoff(backoff_p, backoff_state)
                backoff_dirty = False
        budget_used += 1
    if use_backoff and execute and backoff_dirty:
        _save_chase_backoff(backoff_p, backoff_state)
    out_sc: dict[str, Any] = {"ok": True, "series_checked": checked, "chased": chased}
    if skipped_backoff:
        out_sc["skipped_backoff"] = skipped_backoff
    return out_sc


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Multidrive closed-loop orchestrator (failover, promote-139, series chase).")
    ap.add_argument("--failover-only", action="store_true")
    ap.add_argument("--promote-only", action="store_true")
    ap.add_argument("--chase-only", action="store_true")
    ap.add_argument("--max-items", type=int, default=0, help="0 = unlimited for series_chase (wall-clock guarded)")
    ap.add_argument("--execute", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--notify", action="store_true")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    md_pol = ing.load_multidrive_policy(POLICY_PATH)
    if not md_pol.get("enabled", False):
        print(json.dumps({"ok": True, "skipped": "multidrive_strm_disabled"}, ensure_ascii=False))
        return 0

    do_exec = bool(args.execute and not args.dry_run)
    run_all = not (args.failover_only or args.promote_only or args.chase_only)

    LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
    lf = open(LOCK_PATH, "w", encoding="utf-8")
    try:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        lf.close()
        print(json.dumps({"ok": True, "skipped": "chase_lock_busy"}, ensure_ascii=False))
        return 0

    try:
        out: dict[str, Any] = {"ok": True, "mode": "execute" if do_exec else "dry_run"}
        changed = False
        if run_all or args.failover_only:
            out["failover_acquire"] = run_failover_acquire(execute=do_exec, max_groups=(args.max_items if args.max_items > 0 else 6))
            if out["failover_acquire"].get("acquired"):
                changed = True
        if run_all or args.promote_only:
            out["promote_to_139"] = run_promote_to_139(execute=do_exec, max_titles=(args.max_items if args.max_items > 0 else 12))
            if out["promote_to_139"].get("promoted"):
                changed = True
        if run_all or args.chase_only:
            out["series_chase"] = run_series_chase(execute=do_exec, max_series=args.max_items)
            if any(x.get("ok") for x in (out["series_chase"].get("chased") or [])):
                changed = True

        if do_exec and changed:
            import ft_strm_publish as sp
            out["publish_rc"] = sp.publish(no_hooks=False)
            fo_rels: list[str] = []
            for _item in ((out.get("failover_acquire") or {}).get("acquired") or []):
                for _rs in (_item.get("rel_strms") or []):
                    if _rs and _rs not in fo_rels:
                        fo_rels.append(str(_rs))
            if out.get("publish_rc") == 0 and fo_rels:
                try:
                    import subprocess as _subp
                    _rcs = []
                    for _ci in range(0, min(len(fo_rels), 12), 4):
                        _chunk = fo_rels[_ci : _ci + 4]
                        _ca_cmd = [
                            sys.executable,
                            str(PROJ / "scripts" / "ft_content_audit.py"),
                            "--limit", str(len(_chunk)),
                            "--budget", "35",
                        ]
                        for _rs in _chunk:
                            _ca_cmd.extend(["--path", _rs])
                        _ca_cp = _subp.run(_ca_cmd, cwd=str(PROJ), capture_output=True, text=True, timeout=45)
                        _rcs.append(_ca_cp.returncode)
                    out["failover_reaudit_rc"] = max(_rcs) if _rcs else 0
                except Exception as _exc:
                    out["failover_reaudit_err"] = type(_exc).__name__

        # Zero-noise rule: routine chase/promote/recovered-failover successes are logged only, NOT pushed to Feishu!
        # Only notify on actual unrecovered failure (publish failure or unrecovered failover waiting).
        _unrec_wait = (out.get("failover_acquire") or {}).get("waiting") or []
        _pub_failed = bool(do_exec and changed and int(out.get("publish_rc") or 0) != 0)
        if do_exec and args.notify and (_pub_failed or _unrec_wait):
            try:
                from lib.ft_personal_outbox import enqueue as outbox_enqueue
                lines = ["⚠️【家庭影院三盘主备异常】存在未自动恢复项："]
                if _pub_failed:
                    lines.append(f"  ❌ STRM 发布失败: publish_rc={out.get('publish_rc')}")
                for w in _unrec_wait[:5]:
                    lines.append(f"  ⏳ 容灾补存暂未恢复: {w.get('title') or w.get('rel_dir') or str(w)[:60]}")
                outbox_enqueue(str(PROJ), "\n".join(lines), category="multidrive_chase_error", event_key=f"multidrive_chase_err:{time.strftime('%Y-%m-%d')}")
                out["notified_outbox"] = True
            except Exception:
                out["notified_outbox"] = False

        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0
    finally:
        fcntl.flock(lf.fileno(), fcntl.LOCK_UN)
        lf.close()


if __name__ == "__main__":
    raise SystemExit(main())
