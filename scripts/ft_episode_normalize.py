#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""剧集目录乱命名自动规范化（OpenList 0 字节云端重命名 + CASX STRM 重建发布）。

只重命名视频/字幕，不删除任何正片；目标名统一为 `{片名} ({年份}) - S01E##.ext`。
发布时先确认新 raw `.strm` 已生成，再清理本次改名对应的旧 `.strm` 残留，避免爆米花双份漏认。
"""
from __future__ import annotations

import argparse
import datetime
import json
import os
import re
import subprocess
import sys
import time

PROJ = os.environ.get("FT_BASE_DIR") or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(PROJ, "scripts"))
if os.path.join(PROJ, "scripts") not in sys.path:
    sys.path.insert(0, os.path.join(PROJ, "scripts"))

from lib.ft_common import CasxClient, OpenListClient, ep_of  # noqa: E402
from lib.ft_episode_naming import (  # noqa: E402
    canonical_base_from_dir,
    canonical_episode_name,
    parse_episode_identity,
)
from lib.ft_mount_gate import is_special_or_extra  # noqa: E402
from lib.ft_guards import _fresh_terminal, refresh_lsdir_and_wait  # noqa: E402

VIDEO_EXTS = {".mkv", ".mp4", ".iso", ".ts", ".m2ts", ".mov", ".avi", ".flv", ".wmv", ".rmvb", ".webm", ".mpg", ".mpeg", ".m4v"}
SUB_EXTS = {".srt", ".ass", ".ssa", ".sub", ".idx", ".vtt", ".sup"}


def log(msg):
    print("[%s] %s" % (time.strftime("%F %T"), msg), flush=True)


def parse_episodes(spec):
    if spec is None or spec == "":
        return set()
    out = set()
    for part in str(spec).split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            a, b = part.split("-", 1)
            for n in range(int(a), int(b) + 1):
                out.add(n)
        else:
            out.add(int(part))
    return out


def _generate_and_publish(savepath, renamed, log_fn=None):
    log_fn = log_fn or log
    rel_dir = savepath[len("/家庭影院/"):] if savepath.startswith("/家庭影院/") else savepath.lstrip("/")
    casx = CasxClient()
    start_iso = datetime.datetime.now().astimezone().isoformat()
    st, resp = casx.request("POST", "/dl302/strm/generate", {}, timeout=30)
    if not (isinstance(st, int) and 200 <= st < 300):
        return {"ok": False, "reason": "strm_generate_http_%s" % st}
    gen_done = False
    last_state = ""
    for _ in range(60):
        time.sleep(2)
        sc, res = casx.request("GET", "/dl302/strm/generate/status", timeout=15)
        if sc == 200 and isinstance(res, dict):
            state = _fresh_terminal(res, start_iso)
            if state in ("completed", "success"):
                gen_done = True
                break
            if state:
                last_state = state
                return {"ok": False, "reason": "strm_generate_failed:%s" % state}
    if not gen_done:
        return {"ok": False, "reason": "strm_generate_timeout"}

    raw_root = os.path.join(PROJ, "strm_raw", rel_dir)
    pub_root = os.path.join(PROJ, "strm", rel_dir)
    cleaned_old = []
    for r in renamed:
        old_stem = os.path.splitext(r["from"])[0]
        new_stem = os.path.splitext(r["to"])[0]
        new_raw = os.path.join(raw_root, new_stem + ".strm")
        if not (os.path.isfile(new_raw) and os.path.getsize(new_raw) > 0):
            log_fn("新 raw STRM 尚未生成，暂不清理旧 STRM: %s" % new_stem)
            continue
        for base_dir in (raw_root, pub_root):
            old_strm = os.path.join(base_dir, old_stem + ".strm")
            if os.path.exists(old_strm):
                try:
                    os.unlink(old_strm)
                    cleaned_old.append(old_strm)
                except OSError:
                    pass
        old_nfo = os.path.join(pub_root, old_stem + ".nfo")
        if os.path.exists(old_nfo):
            try:
                os.unlink(old_nfo)
            except OSError:
                pass

    cp = subprocess.run(
        [sys.executable, os.path.join(PROJ, "scripts", "ft_strm_publish.py"), "--full", "--no-hooks"],
        cwd=PROJ, capture_output=True, text=True, timeout=300,
    )
    out = (cp.stdout or "") + "\n" + (cp.stderr or "")
    pub_ok = cp.returncode == 0
    missing_pub = []
    for r in renamed:
        new_stem = os.path.splitext(r["to"])[0]
        if not os.path.isfile(os.path.join(pub_root, new_stem + ".strm")):
            pub_ok = False
            missing_pub.append(new_stem + ".strm")
    return {
        "ok": bool(gen_done and pub_ok),
        "generate_ok": gen_done,
        "publish_rc": cp.returncode,
        "publish_tail": out[-600:],
        "cleaned_old_strm": len(cleaned_old),
        "missing_published": missing_pub,
    }


def normalize_cloud_directory(
    savepath,
    *,
    title=None,
    year=None,
    episodes=None,
    dry_run=False,
    publish=False,
    log_fn=None,
):
    """把目标叶子目录内的视频重命名为统一的 `片名 (年份) - S01E##.ext`。

    不删除正片；重名目标存在时跳过并记录，字幕跟随视频主干同步重命名。
    """
    log_fn = log_fn or log
    savepath = "/" + str(savepath or "").strip().strip("/")
    if not (savepath.startswith("/家庭影院/电视剧/") or savepath.startswith("/家庭影院/动漫/")) or savepath.count("/") != 3:
        return {"ok": False, "reason": "not_leaf_media_dir", "savepath": savepath}
    if ".." in savepath.split("/"):
        return {"ok": False, "reason": "unsafe_path"}
    dir_leaf = savepath.rsplit("/", 1)[-1]
    base = canonical_base_from_dir(dir_leaf)
    if title:
        try:
            yr = int(year) if year else None
        except (TypeError, ValueError):
            yr = None
        base = f"{str(title).strip()} ({yr})" if yr else str(title).strip()
    if not base:
        return {"ok": False, "reason": "empty_canonical_base"}
    ep_filter = set(int(x) for x in (episodes or []) if int(x) > 0)
    cloud_dir = "/139" + savepath
    ol = OpenListClient()
    casx = CasxClient()
    r = ol.fs_list(cloud_dir, refresh=True)
    if r.get("code") != 200:
        return {"ok": False, "reason": "openlist_list_failed_http_%s" % r.get("code")}
    items = ((r.get("data") or {}).get("content")) or []
    names = {str(x.get("name") or ""): int(x.get("size") or 0) for x in items if x.get("name")}
    renamed = []
    unchanged = []
    skipped = []
    subs_by_stem = {}
    for nm in list(names):
        ext = os.path.splitext(nm)[1].lower()
        if ext in SUB_EXTS:
            stem = os.path.splitext(nm)[0]
            subs_by_stem.setdefault(stem, []).append(nm)
    for nm in sorted(list(names)):
        ext = os.path.splitext(nm)[1].lower()
        if ext not in VIDEO_EXTS:
            continue
        if is_special_or_extra(nm, savepath):
            skipped.append({"name": nm, "reason": "special_or_extra"})
            continue
        ident = parse_episode_identity(nm, dir_leaf)
        if not ident:
            skipped.append({"name": nm, "reason": "episode_unrecognized"})
            continue
        sn, ep = ident
        if ep_filter and ep not in ep_filter:
            continue
        target = canonical_episode_name(base, sn, ep, ext)
        if nm == target:
            unchanged.append(nm)
            continue
        if target in names and target != nm:
            if names.get(target) == names.get(nm):
                skipped.append({"name": nm, "reason": "target_exists_same_size", "target": target})
            else:
                skipped.append({"name": nm, "reason": "target_exists_size_diff", "target": target})
            continue
        if dry_run:
            renamed.append({"from": nm, "to": target, "size": names[nm], "ep": ep, "season": sn})
            names[target] = names[nm]
            continue
        rr = ol.fs_rename(f"{cloud_dir}/{nm}", target)
        if rr.get("code") != 200:
            skipped.append({"name": nm, "reason": "rename_http_%s" % rr.get("code")})
            continue
        renamed.append({"from": nm, "to": target, "size": names[nm], "ep": ep, "season": sn})
        names[target] = names.pop(nm, 0)
        # 外挂字幕跟随视频主干（0 字节重命名，不触碰内容）
        old_stem = os.path.splitext(nm)[0]
        new_stem = os.path.splitext(target)[0]
        for sf in subs_by_stem.get(old_stem, []):
            sf_ext = os.path.splitext(sf)[1]
            suffix = sf[len(old_stem):]
            new_sf = new_stem + suffix
            if new_sf in names:
                continue
            rr2 = ol.fs_rename(f"{cloud_dir}/{sf}", new_sf)
            if rr2.get("code") == 200:
                names[new_sf] = names.pop(sf, 0)

    verified = True
    if renamed and not dry_run:
        fresh = ol.fs_list(cloud_dir, refresh=True)
        cur = {str(x.get("name") or ""): int(x.get("size") or 0) for x in ((fresh.get("data") or {}).get("content") or [])}
        for rrec in renamed:
            if cur.get(rrec["to"]) != rrec["size"] or rrec["from"] in cur:
                verified = False
                break
    result = {
        "ok": bool(verified),
        "savepath": savepath,
        "base": base,
        "renamed": renamed,
        "renamed_count": len(renamed),
        "unchanged_count": len(unchanged),
        "skipped": skipped,
        "verified": bool(verified),
        "dry_run": bool(dry_run),
    }
    if dry_run or not renamed:
        return result
    ls_ok = False
    try:
        ls_ok = refresh_lsdir_and_wait(casx, savepath, timeout=180, purge_rows=True, log=log_fn)
    except Exception as exc:
        log_fn("lsdir refresh error: %s" % type(exc).__name__)
    result["lsdir_refresh_ok"] = bool(ls_ok)
    if not ls_ok:
        result["ok"] = False
        return result
    if publish:
        pres = _generate_and_publish(savepath, renamed, log_fn=log_fn)
        result["strm_publish"] = pres
        result["ok"] = bool(result["ok"] and pres.get("ok"))
    return result


def _patch_canonical_keepalive_pattern(task_id, savepath, max_ep, season=1):
    """After canonical renaming, route any matching old/new source names to canonical
    targets via CASX replace so the task never re-downloads already-present episodes.
    Keeps the last two existing episode numbers matchable (pattern stays alive)."""
    try:
        from lib.ft_episode_naming import api_pattern_fits, episode_numbers_upto
        base = canonical_base_from_dir(str(savepath).rstrip("/").rsplit("/", 1)[-1])
        if not base:
            return {"ok": False, "reason": "empty_base"}
        min_ep = max(1, int(max_ep or 1) - 1)
        nums = episode_numbers_upto(max(1, min_ep - 1))
        pat = (r"(?i)^(?!.*(?:扫码|进群|防失联|公众号|在线文档地址))"
               r"(?!.*(?:^|E|S\d+E)0*(?:" + nums + r")(?!\d))"
               r"(?:.*?[Ss]\d{1,2}[._ -]?[Ee]|.*?[Ee](?:[Pp])?)?0*(\d{1,4})\b.*[.](mkv|mp4|iso|ts)$")
        rep = f"{base} - S{max(1, int(season or 1)):02d}E\\1.\\2"
        if not api_pattern_fits(pat) or not api_pattern_fits(rep):
            return {"ok": False, "reason": "pattern_too_long"}
        casx = CasxClient()
        st, resp = casx.request("PATCH", f"/tasks/{int(task_id)}", {"pattern": pat, "replace": rep}, timeout=20)
        if not (200 <= int(st or 0) < 300):
            return {"ok": False, "reason": "http_%s" % st}
        st2, tasks = casx.request("GET", "/tasks", timeout=15)
        ok = False
        if st2 == 200 and isinstance(tasks, list):
            cur = next((t for t in tasks if isinstance(t, dict) and t.get("id") == int(task_id)), None)
            ok = bool(cur and cur.get("pattern") == pat and cur.get("replace") == rep)
        return {"ok": ok, "pattern_len": len(pat), "pattern_bytes": len(pat.encode("utf-8"))}
    except Exception as exc:
        return {"ok": False, "reason": type(exc).__name__}


def normalize_for_task(task_id, *, episodes=None, dry_run=False, publish=False, log_fn=None):
    import sqlite3
    db = os.path.join(PROJ, "data", "app.db")
    con = sqlite3.connect("file:%s?mode=ro" % db, uri=True, timeout=15)
    row = con.execute("SELECT savepath,enabled FROM tasks WHERE id=?", (int(task_id),)).fetchone()
    con.close()
    if not row or not row[0]:
        return {"ok": False, "reason": "task_not_found", "task_id": task_id}
    res = normalize_cloud_directory(row[0], episodes=episodes, dry_run=dry_run, publish=publish, log_fn=log_fn)
    if (not dry_run) and res.get("renamed_count") and bool(row[1]):
        max_ep = max(int(x.get("ep") or 0) for x in (res.get("renamed") or [])) if res.get("renamed") else 0
        # max_ep should reflect the whole cloud directory, not only selected episodes
        try:
            ol = OpenListClient()
            rr = ol.fs_list("/139" + row[0].rstrip("/"), refresh=False)
            eps = [ep for ep in (ep_of(str(it.get("name") or "")) for it in (((rr.get("data") or {}).get("content")) or [])) if ep]
            if eps:
                max_ep = max(eps)
        except Exception:
            pass
        res["task_pattern"] = _patch_canonical_keepalive_pattern(task_id, row[0], max_ep, season=1)
    return res


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--task-id", type=int)
    ap.add_argument("--savepath")
    ap.add_argument("--title")
    ap.add_argument("--year", type=int)
    ap.add_argument("--episodes", help="e.g. 15-19 or 15,16,17")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--publish", action="store_true")
    args = ap.parse_args(argv)
    eps = parse_episodes(args.episodes)
    if args.task_id:
        res = normalize_for_task(args.task_id, episodes=eps, dry_run=args.dry_run, publish=args.publish)
    elif args.savepath:
        res = normalize_cloud_directory(args.savepath, title=args.title, year=args.year,
                                        episodes=eps, dry_run=args.dry_run, publish=args.publish)
    else:
        ap.error("--task-id or --savepath required")
    print(json.dumps(res, ensure_ascii=False, indent=1))
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
