#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ft_feishu_vod.py — 飞书「一句话搜片点播 + Top3 选源 + 一键删片回收」闭环引擎 (2026-11-18 网易爆米花专版)

用法：
  python3 scripts/ft_feishu_vod.py search "沙丘2"
  python3 scripts/ft_feishu_vod.py pick 1
  python3 scripts/ft_feishu_vod.py delete "某部烂片"
  python3 scripts/ft_feishu_vod.py delete --confirm
"""
import datetime
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from lib.ft_preview_cache import cached_preview, cached_preview_batch
from lib.ft_common import (
    CasxClient,
    DB_PATH,
    DEFAULT_MEDIA_GUARD_PATTERN,
    DeadShareCache,
    OpenListClient,
    PROJ,
    SUB_EXTS,
    StandbySourceStore,
    TMDBHelper,
    VIDEO_EXTS,
    atomic_write_json,
    clean_media_dirname,
    core_name,
    extract_share_id,
    format_filmly_dirname,
    is_4k_source,
    normalize_139_share_url,
    qscore,
    season_of,
)
from lib.ft_env import pansou_url as _env_pansou_url
from lib.ft_llm_gate import verify_candidate
from lib.ft_safety import serialized_main
from ft_filmly_normalizer import derive_initial_movie_rename, derive_initial_series_rename, wait_lsdir_refresh

PENDING_VOD = os.path.join(PROJ, "_fill", "vod_pending.json")
PENDING_DEL = os.path.join(PROJ, "_fill", "vod_delete_pending.json")
STRM_ROOT = os.path.join(PROJ, "strm")
RAW_STRM_ROOT = os.path.join(PROJ, "strm_raw")
PLACEHOLDER_LIST = os.path.join(PROJ, "placeholder_list.json")
PANSOU_LOCAL = _env_pansou_url() + "/api/search"
SUGGESTION_SOURCES = os.environ.get("FT_CASX_SUGGESTION_SOURCES", "pansou,net").strip() or "pansou,net"

BLACK_NOTES = (
    "有声", "广播剧", "母带", "歌曲", "专辑", "伴奏", "课程", "教程",
    "电子书", "写真", "壁纸", "软件", "动态漫画", "有声漫画", "小说", "OST",
    ".7z", ".rar", "压缩包",
)


def quality_badges(text, total_bytes=0, video_count=1):
    s = (text or "").lower()
    avg_gb = (total_bytes or 0) / max(1, video_count) / 1073741824.0
    tags = []
    if re.search(r"2160|4k|uhd", s) or avg_gb >= 9.0:
        tags.append("4K")
    elif re.search(r"1080|fhd", s):
        tags.append("1080P")
    if re.search(r"\.iso(?:\b|$)|原盘|bdmv", s):
        tags.append("蓝光ISO原盘")
    elif re.search(r"remux", s):
        tags.append("REMUX")
    elif re.search(r"臻彩|帧享|高码|hq\b|60fps|60帧", s):
        tags.append("高码")
    if re.search(r"\bdv\b|dolby\s*vision|dovi|杜比视界", s):
        tags.append("杜比视界DV")
    elif re.search(r"hdr10\+", s):
        tags.append("HDR10+")
    elif re.search(r"hdr", s):
        tags.append("HDR")
    if re.search(r"truehd|atmos|dts-?hd", s):
        tags.append("次世代音轨")
    return " · ".join(tags) if tags else "高清源"


def check_existing_library(query):
    q_cn = core_name(query)
    if not q_cn:
        return []
    hits = []
    con = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=10)
    rows = con.execute(
        "SELECT full_path, size FROM drive_account_lsdir_cache WHERE is_dir=0 AND full_path LIKE '/家庭影院/%'"
    ).fetchall()
    con.close()
    by_dir = {}
    for fp, sz in rows:
        ext = os.path.splitext(fp)[1].lower()
        if ext not in VIDEO_EXTS:
            continue
        d = fp.rsplit("/", 1)[0]
        leaf = d.rsplit("/", 1)[-1]
        if core_name(leaf) == q_cn:
            rec = by_dir.setdefault(d, {"count": 0, "bytes": 0})
            rec["count"] += 1
            rec["bytes"] += int(sz or 0)
    for d, info in by_dir.items():
        hits.append({
            "dir": d,
            "count": info["count"],
            "gb": round(info["bytes"] / 1073741824.0, 1),
        })
    return hits


def infer_category(query, tmdb_meta, preview_videos=1, note=""):
    from lib.ft_common import resolve_media_category
    return resolve_media_category(tmdb_meta, title=query, note=note, preview_videos=preview_videos, default="电视剧")


def fetch_candidates(casx, query, dead_cache, standby):
    raw = []
    # 1) Standby store
    for sb in standby.get_candidates(query, dead_cache=dead_cache):
        raw.append({"url": sb["url"], "note": sb.get("note") or query, "dt": ""})

    # 2) CASX suggestions (configurable via FT_CASX_SUGGESTION_SOURCES)
    q_enc = urllib.parse.quote(query)
    st, sug = casx.request("GET", f"/tasks/suggestions?q={q_enc}&sources={urllib.parse.quote(SUGGESTION_SOURCES)}&drive_type=cloud139", timeout=45)
    if st == 200 and isinstance(sug, dict):
        for it in (sug.get("data") or []):
            u = normalize_139_share_url(it.get("shareurl") or "", context_text=it.get("taskname") or "", password=it.get("password") or it.get("pwd") or "")
            nt = it.get("taskname") or ""
            if "139.com" in u and not dead_cache.is_dead(u) and not any(b in nt for b in BLACK_NOTES):
                raw.append({"url": u, "note": nt, "dt": it.get("datetime") or ""})

    # 3) Local PanSou mobile
    try:
        u_ps = f"{PANSOU_LOCAL}?kw={q_enc}&cloud_types=mobile"
        with urllib.request.urlopen(urllib.request.Request(u_ps), timeout=25) as r:
            d = json.loads(r.read().decode("utf-8", "replace"))
        for it in (((d.get("data") or {}).get("merged_by_type") or {}).get("mobile") or []):
            u = normalize_139_share_url(it.get("url") or "", context_text=it.get("note") or "", password=it.get("password") or it.get("pwd") or "")
            nt = it.get("note") or ""
            if "139.com" in u and not dead_cache.is_dead(u) and not any(b in nt for b in BLACK_NOTES):
                raw.append({"url": u, "note": nt, "dt": it.get("datetime") or ""})
    except Exception:
        pass

    q_cn = core_name(query)
    seen, uniq = set(), []
    for item in raw:
        sid = extract_share_id(item["url"])
        if not sid or sid in seen:
            continue
        n_cn = core_name(item["note"])
        if q_cn and n_cn and len(q_cn) >= 2:
            if not (q_cn in n_cn or n_cn in q_cn or q_cn in item["note"].lower()):
                continue
        seen.add(sid)
        uniq.append(item)

    uniq.sort(key=lambda x: (qscore(x["note"]), x["dt"]), reverse=True)
    return uniq[:12]


def inspect_share_files(casx, shareurl):
    st, r = cached_preview(casx, shareurl, ttl=2700, timeout=35)
    if st != 200 or not isinstance(r, dict):
        return [], False
    items = r.get("items") or []
    files = [x for x in items if not (x.get("is_dir") or x.get("dir"))]
    if not files:
        dirs = [x for x in items if (x.get("is_dir") or x.get("dir"))]
        if dirs:
            from lib.ft_clients import set_139_fid as _set_fid
            sub_u = _set_fid(shareurl, str(dirs[0].get("fid")))
            st2, r2 = cached_preview(casx, sub_u, ttl=2700, timeout=35)
            if st2 == 200 and isinstance(r2, dict):
                files = [x for x in (r2.get("items") or []) if not (x.get("is_dir") or x.get("dir"))]
    has_sub = any(os.path.splitext(str(f.get("name") or ""))[1].lower() in SUB_EXTS for f in files)
    return files, has_sub


def cmd_search(raw_query):
    q = re.sub(r"^[《「『]|[\s》」』]+$", "", raw_query.strip())
    q_clean = re.sub(r"\s+(?:4K|2160[pP]|原盘|REMUX|高码)$", "", q, flags=re.I).strip() or q

    casx = CasxClient()
    dead_cache = DeadShareCache()
    standby = StandbySourceStore()
    tmdb = TMDBHelper()

    meta = tmdb.lookup(q_clean, prefer_type="movie") or tmdb.lookup(q_clean, prefer_type="tv")
    tmdb.save()

    # R2_VOD_HARDENED: multi-variant denoising + PanSou broad L3 fallback
    from lib.ft_clients import query_variants as _qv
    existing = check_existing_library(q_clean)
    uniq = []
    for _vq in _qv(q_clean):
        uniq = fetch_candidates(casx, _vq, dead_cache, standby)
        if uniq:
            break
    if not uniq:
        lines = [f"🔍 **搜片结果：《{q_clean}》**"]
        if existing:
            lines.append(f"✅ 库内已存在：`{existing[0]['dir']}`（{existing[0]['count']} 个视频 · {existing[0]['gb']} GB），可直接打开**网易爆米花**观看！")
        # Broad L3 lead check (115 / magnet / ed2k via PanSou)
        l3_hint = ""
        try:
            from ft_offline_waterfall import FourTierWaterfallOrchestrator
            wf = FourTierWaterfallOrchestrator(dry_run=True).l1_search_pansou(q_clean)
            c115, cmag = wf["counts"]["115"], wf["counts"]["magnet_ed2k"]
            if c115 or cmag:
                l3_hint = f"\n💡 **L3 多云离线候选可用**：PanSou 命中 115 链 `{c115}` 条、磁力/电驴 `{cmag}` 条，可走 `ft_offline_waterfall.py`（115/光鸭会员秒离中转至 139）。"
        except Exception:
            pass
        lines.append("⚠️ 暂未在 139 移动云盘搜到可用新分享源（可能尚未流出 139 链或均已失效）。" + l3_hint)
        print("\n".join(lines))
        return 0

    st, resp = cached_preview_batch(casx, [x["url"] for x in uniq], ttl=2700, timeout=90)
    by_u = {it.get("shareurl"): it for it in ((resp.get("items") if (st == 200 and isinstance(resp, dict)) else []) or [])}

    alive = []
    for item in uniq:
        it = by_u.get(item["url"])
        if not it or not it.get("ok"):
            if isinstance(it, dict):
                dead_cache.mark_if_permanent_dead(item["url"], it.get("error") or it.get("message") or "")
            continue
        dead_cache.mark_success(item["url"])
        prof = it.get("media_profile") or {}
        vc = int(prof.get("video_count") or 0)
        epc = int(prof.get("episode_count") or 0) or vc
        tot = int(prof.get("total_size") or prof.get("max_file_size") or 0)
        if vc <= 0 or tot <= 0:
            continue
        fid = str(it.get("resolved_pdir_fid") or "").strip()
        url = item["url"]
        if fid and fid not in ("0", "root") and "fid=" not in url:
            sep = "&" if ("?" in url.split("#")[-1]) else "?"
            url = f"{url}{sep}fid={fid}"
        cat = infer_category(q_clean, meta, preview_videos=vc, note=item["note"])
        avg_b = tot / max(1, epc if cat != "电影" else 1)
        score = qscore(item["note"], avg_b)
        alive.append({
            "url": url,
            "note": item["note"],
            "videos": vc,
            "eps": epc,
            "total": tot,
            "gb": round(tot / 1073741824.0, 2),
            "cat": cat,
            "score": score,
        })

    dead_cache.save()
    alive.sort(key=lambda x: (x["score"], x["total"]), reverse=True)

    verified = []
    yr = meta.get("year") if meta else None
    tid_tmdb = meta.get("tmdb_id") if meta else None
    canon_title = (meta.get("title") if meta else None) or clean_media_dirname(q_clean)

    for cand in alive[:5]:
        files, has_sub = inspect_share_files(casx, cand["url"])
        sample_vid = next((str(f.get("name")) for f in files if os.path.splitext(str(f.get("name") or ""))[1].lower() in VIDEO_EXTS), "")
        # Re-score with actual inner video filename (captures .iso / REMUX / DV even when outer note was terse!)
        combined_desc = f"{cand['note']} {sample_vid}"
        cand["score"] = qscore(combined_desc, cand["total"] / max(1, cand["videos"]))
        cand["badges"] = quality_badges(combined_desc, cand["total"], cand["videos"])
        cand["has_sub"] = has_sub
        cand["sample_file"] = sample_vid
        cand["files"] = [{"name": f.get("name"), "size": f.get("size")} for f in files[:10]]

        gate = verify_candidate(
            canon_title,
            share_url=cand["url"],
            share_note=cand["note"],
            files=cand["files"],
            year=yr,
            cat=cand["cat"],
            tmdb_id=tid_tmdb,
            use_llm=(len(verified) < 3),
        )
        if not gate.get("match"):
            continue
        cand["canonical_dirname"] = gate.get("canonical_dirname") or format_filmly_dirname(canon_title, year=yr, tmdb_id=tid_tmdb)
        cand["needs_rename"] = bool(gate.get("needs_rename"))
        verified.append(cand)
        if len(verified) >= 3:
            break

    verified.sort(key=lambda x: (x["score"], x["total"]), reverse=True)
    if not verified:
        print(f"⚠️ **《{q_clean}》** 搜到 {len(alive)} 条候选链，但均未通过名实防错核验（疑似错片/有声书或死链）。")
        return 0

    atomic_write_json(PENDING_VOD, {
        "ts": time.time(),
        "query": q_clean,
        "title": canon_title,
        "year": yr,
        "tmdb_id": tid_tmdb,
        "candidates": verified,
    })

    icons = ["1️⃣", "2️⃣", "3️⃣"]
    head_meta = f"{canon_title}" + (f" ({yr})" if yr else "") + (f" · TMDB `{tid_tmdb}`" if tid_tmdb else "")
    out = [f"🎬 **139 搜片点播：《{head_meta}》**"]
    if existing:
        out.append(f"💡 *提示：库内已有 `{existing[0]['dir']}` ({existing[0]['gb']} GB)；选源可洗版升级或补齐*")
    out.append("")
    for idx, c in enumerate(verified[:3]):
        sub_tag = " · 含外挂字幕📝" if c.get("has_sub") else ""
        cnt_str = "单片" if c["cat"] == "电影" and c["videos"] == 1 else f"{c['videos']}个视频"
        out.append(
            f"{icons[idx]} **[{c['badges']}]** `{c['gb']} GB`（{cnt_str}{sub_tag}）\n"
            f"   - 分享说明：{c['note'][:58]}\n"
            f"   - 样本文件：`{(c['sample_file'] or '目录直转')[:54]}`"
        )
    out.extend([
        "",
        f"📂 入库标准目录：`/家庭影院/{verified[0]['cat']}/{verified[0]['canonical_dirname']}`",
        "👉 **直接回复 `/pick 1`（或 `选1` / `选2` / `选3`）即可秒级转存 + 生成标准 STRM，打开网易爆米花即看！**",
    ])
    print("\n".join(out))
    return 0


@serialized_main
def cmd_pick(idx_str):
    if not os.path.exists(PENDING_VOD):
        print("⚠️ 当前没有待选源的搜片记录，请先发 `/want 片名`（如 `/want 沙丘2`）。")
        return 1
    with open(PENDING_VOD, encoding="utf-8") as _f:
        data = json.load(_f)
    if time.time() - float(data.get("ts") or 0) > 7200:
        print("⚠️ 上次搜片候选已超过 2 小时过期，请重新发送 `/want 片名`。")
        return 1
    cands = data.get("candidates") or []
    m = re.fullmatch(r"[1-3]", str(idx_str).strip())
    idx = (int(m.group(0)) - 1) if m else -1
    if not (0 <= idx < len(cands)):
        print(f"⚠️ 序号无效，请在 1 ~ {len(cands)} 之间选择（例如 `/pick 1`）。")
        return 1

    chosen = cands[idx]
    cat = chosen["cat"]
    canon_dir = chosen["canonical_dirname"]
    savepath = f"/家庭影院/{cat}/{canon_dir}"
    casx = CasxClient()
    st_t, _existing_tasks = casx.request("GET", "/tasks", timeout=15)
    if st_t == 200 and isinstance(_existing_tasks, list):
        _chosen_sid = extract_share_id(chosen["url"])
        for _et in _existing_tasks:
            _et_sp = str(_et.get("savepath") or "").rstrip("/")
            _et_sid = extract_share_id(_et.get("shareurl") or "")
            if _et_sp == savepath.rstrip("/") or (_chosen_sid and _et_sid == _chosen_sid):
                print(f"ℹ️ 库中已存在同目录或同分享源任务 `#{_et.get('id')}`（`{_et_sp}`），无需重复创建。")
                return 0

    pat = DEFAULT_MEDIA_GUARD_PATTERN
    rep = None
    if cat != "电影":
        sn = season_of(canon_dir) or 1
        clean_t = re.sub(r"\s*\{tmdb-\d+\}", "", canon_dir).strip()
        p_init, r_init = derive_initial_series_rename(clean_t, season_num=sn, sample_files=chosen.get("files"))
    else:
        p_init, r_init = derive_initial_movie_rename(canon_dir, sample_files=chosen.get("files"))
    if p_init and r_init:
        pat, rep = p_init, r_init

    payload = {
        "taskname": canon_dir,
        "shareurl": chosen["url"],
        "shareurls": [chosen["url"]],
        "savepath": savepath,
        "pattern": pat,
        "replace": rep,
        "account_choice": "__AUTO__",
        "task_type": "drama",
        "enabled": True,  # CASX POST /tasks/{id}/run 会拒绝禁用任务(HTTP 400)；电影转存后在 finally 内切回归档停用态
        "skip_transferred_history": "follow",
        "ignore_extension": True,
        "sort_index": 1,
        "runweek_mode": "manual",
        "runweek": [],
    }
    st_c, resp = casx.request("POST", "/tasks", payload, timeout=30)
    if not (200 <= st_c < 300):
        print(f"❌ 创建 CASX 任务失败 ({st_c}): `{str(resp)[:160]}`")
        return 1

    from lib.ft_clients import created_task_id as _created_tid
    tid = _created_tid(resp) or 0
    if tid <= 0:
        print(f"❌ CASX 已返回成功但未解析到任务 ID，已中止后续转存触发：`{str(resp)[:160]}`")
        return 1
    if cat != "电影":
        subprocess.run([sys.executable, os.path.join(PROJ, "scripts", "ft_workflow_sync.py"), "--force"], cwd=PROJ, capture_output=True, timeout=45)

    try:
        st_r, r_run = casx.request("POST", f"/tasks/{tid}/run", {}, timeout=180)
    finally:
        if cat == "电影":
            casx.request("PATCH", f"/tasks/{tid}/status", {"enabled": False}, timeout=20)
    if not (200 <= st_r < 300) or (isinstance(r_run, dict) and str(r_run.get("status") or "").lower() in ("failed", "error")):
        print(f"❌ 触发 CASX 任务 `#{tid}` 转存未通过终态校验 (HTTP {st_r})")
        return 1
    if not wait_lsdir_refresh(casx, savepath):
        print("⚠️ 目录缓存刷新未在时限内完成，本次不立即生成 STRM；下一轮维护（≤4h）或追更回调会自动补上。")
        return 0
    casx.request("POST", "/dl302/strm/generate", {}, timeout=90)
    for _ in range(25):
        time.sleep(1.5)
        _, s_st = casx.request("GET", "/dl302/strm/generate/status", timeout=15)
        d_st = (s_st.get("data") if isinstance(s_st, dict) else None) or s_st or {}
        if d_st.get("status") not in ("running", "queued", "pending") and not d_st.get("running"):
            break

    subprocess.run([sys.executable, os.path.join(PROJ, "scripts", "ft_strm_publish.py")], cwd=PROJ, capture_output=True, timeout=90, check=True)
    subprocess.run([sys.executable, os.path.join(PROJ, "scripts", "ft_filmly_normalizer.py")], cwd=PROJ, capture_output=True, timeout=90)

    rel_dir = savepath[len("/家庭影院/"):]
    local_dir = os.path.join(STRM_ROOT, rel_dir)
    strm_files = sorted([f for f in os.listdir(local_dir) if f.endswith(".strm")]) if os.path.isdir(local_dir) else []
    sub_files = sorted([f for f in os.listdir(local_dir) if os.path.splitext(f)[1].lower() in SUB_EXTS]) if os.path.isdir(local_dir) else []

    out = [
        f"✅ **点播入库完成：《{canon_dir}》**（任务 `#{tid}`）",
        f"- **画质规格**：{chosen['badges']} · `{chosen['gb']} GB`",
        f"- **WebDAV 路径**：`/dav{savepath}`（OpenList 零缓存已实时生效）",
        f"- **已就绪 STRM**：`{len(strm_files)}` 个" + (f"（示例：`{strm_files[0][:52]}`）" if strm_files else "（后台大目录转存完成后自动上墙）"),
    ]
    if sub_files:
        out.append(f"- **伴随特效字幕**：已同步落盘 `{len(sub_files)}` 个外挂字幕文件")
    out.append("\n🍿 **现在打开「网易爆米花」下拉刷新即可直接秒播！**")
    print("\n".join(out))
    return 0



def _purge_placeholders_for_dirs(removed_rel_dirs, plist_path=None, strm_root=None):
    """移除 placeholder_list.json 中指向已删片目录的占位声明，防 ft_placeholder_replay 复活。"""
    plist_path = plist_path or PLACEHOLDER_LIST
    strm_root = strm_root or STRM_ROOT
    if not removed_rel_dirs or not os.path.exists(plist_path):
        return 0
    try:
        with open(plist_path, encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return 0
    items = data.get("items")
    if not isinstance(items, list):
        return 0
    norm_targets = {str(r).strip("/") for r in removed_rel_dirs if str(r).strip("/")}
    strm_norm = os.path.normpath(strm_root)
    kept = []
    removed = 0
    for item in items:
        d = os.path.normpath(str((item or {}).get("dir") or ""))
        if d.startswith(strm_norm + os.sep):
            rel = d[len(strm_norm) + 1:].replace(os.sep, "/").strip("/")
        elif d.startswith("/家庭影院/"):
            rel = d[len("/家庭影院/"):].strip("/")
        else:
            rel = d.strip("/")
        if rel in norm_targets or any(rel.startswith(t + "/") for t in norm_targets):
            removed += 1
            continue
        kept.append(item)
    if removed:
        data["items"] = kept
        atomic_write_json(plist_path, data)
    return removed


@serialized_main
def cmd_delete(arg_str, confirm=False):
    casx = CasxClient()
    ol = OpenListClient()

    if confirm:
        if not os.path.exists(PENDING_DEL):
            print("⚠️ 没有待确认的删除请求，请先发送 `/del 片名` 查看待删预览。")
            return 1
        with open(PENDING_DEL, encoding="utf-8") as _f:
            plan = json.load(_f)
        if time.time() - float(plan.get("ts") or 0) > 1800:
            print("⚠️ 删除确认已超过 30 分钟超时失效，请重新发送 `/del 片名`。")
            return 1
        freed_gb = 0.0
        removed_dirs = []
        failed_dirs = []
        from lib.ft_guards import GuardError, allow_strm_removal, assert_leaf_media_dir, purge_lsdir_cache_rows
        try:
            safe_targets = [assert_leaf_media_dir(it["dir"]) for it in (plan.get("targets") or [])]
        except GuardError as e:
            print(f"⛔ 删除计划含非剧/片级目录，已整体拒绝：{e}")
            return 1
        allow_strm_removal([d[len("/家庭影院/"):] for d in safe_targets], reason="/删片 确认")
        for item in (plan.get("targets") or []):
            dp = assert_leaf_media_dir(item["dir"])  # e.g. /家庭影院/电影/xxx
            parent_cloud = "/139" + dp.rsplit("/", 1)[0]
            leaf = dp.rsplit("/", 1)[-1]
            r_rm = ol.fs_remove(parent_cloud, [leaf])
            if r_rm.get("code") != 200:
                failed_dirs.append(f"{dp} (code={r_rm.get('code')})")
                continue
            freed_gb += float(item.get("gb") or 0)
            removed_dirs.append(dp)
            rel_dp = dp[len("/家庭影院/"):].strip("/")
            for _root in (STRM_ROOT, RAW_STRM_ROOT):
                local_dp = os.path.join(_root, rel_dp)
                if os.path.isdir(local_dp):
                    shutil.rmtree(local_dp, ignore_errors=True)
            purge_lsdir_cache_rows(dp, db_path=DB_PATH)
        disabled_cnt = 0
        if removed_dirs:
            _purge_placeholders_for_dirs([d[len("/家庭影院/"):].strip("/") for d in removed_dirs])
            try:
                subprocess.run(
                    [sys.executable, os.path.join(PROJ, "scripts", "ft_strm_publish.py"), "--no-hooks"],
                    cwd=PROJ, capture_output=True, timeout=90,
                )
            except Exception:
                pass
        if removed_dirs and not failed_dirs:
            for tid in (plan.get("task_ids") or []):
                casx.request("PATCH", f"/tasks/{tid}", {"enabled": False, "pattern": "^NOMATCH$"}, timeout=20)
                casx.request("PATCH", f"/tasks/{tid}/status", {"enabled": False}, timeout=20)
                disabled_cnt += 1
            if disabled_cnt > 0:
                try:
                    subprocess.run(
                        [sys.executable, os.path.join(PROJ, "scripts", "ft_workflow_sync.py"), "--force"],
                        cwd=PROJ, capture_output=True, timeout=45,
                    )
                except Exception:
                    pass
            try:
                os.unlink(PENDING_DEL)
            except OSError:
                pass
        if failed_dirs:
            print(
                f"⚠️ **联动清理未完全成功（为防云端残留已保留失败目录与关联任务）**\n"
                f"- 云端删除成功：`{', '.join(removed_dirs) or '无'}`\n"
                f"- 云端删除失败：`{', '.join(failed_dirs)}`\n"
                f"- 已释放空间：**`{freed_gb:.2f} GB`**（请排查 139 会话后重试）"
            )
            return 1
        print(
            f"🗑️ **已完成联动清理！**\n"
            f"- 已移除云端与本地 STRM 目录：`{', '.join(removed_dirs)}`\n"
            f"- 已停用关联追更任务：`{disabled_cnt}` 个\n"
            f"- 释放 139 云盘空间：**`{freed_gb:.2f} GB`**"
        )
        return 0

    q = re.sub(r"^[《「『]|[\s》」』]+$", "", arg_str.strip())
    q_cn = core_name(q)
    if not q_cn or len(q_cn) < 2:
        print("⚠️ 请提供明确的片名（至少 2 个字），例如 `/del 某某电影`。")
        return 1

    targets = check_existing_library(q)
    if not targets:
        print(f"⚠️ 未在 `/家庭影院` 库内找到精确匹配 **《{q}》** 的独立目录（合集子项为安全起见不开放模糊整删）。")
        return 0

    con = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=10)
    tids = []
    for t_id, t_name, t_sp in con.execute("SELECT id, taskname, savepath FROM tasks"):
        leaf = (t_sp or "").rstrip("/").rsplit("/", 1)[-1]
        if core_name(leaf) == q_cn or core_name(t_name) == q_cn:
            tids.append(int(t_id))
    con.close()

    atomic_write_json(PENDING_DEL, {"ts": time.time(), "query": q, "targets": targets, "task_ids": tids})
    tot_gb = sum(x["gb"] for x in targets)
    lines = [f"⚠️ **即将联动清理《{q}》（139 云盘 + 本地 STRM + 关联任务）**："]
    for x in targets:
        lines.append(f"- 目录：`{x['dir']}`（{x['count']} 个视频 · `{x['gb']} GB`）")
    if tids:
        lines.append(f"- 关联 CASX 任务：`{tids}`（将同步归档停用防复拉）")
    lines.append(f"\n预计释放云盘空间 **`{tot_gb:.2f} GB`**。确认无误请在 30 分钟内回复 **`/del confirm`**（或 **`确认删除`**）！")
    print("\n".join(lines))
    return 0


def main():
    if len(sys.argv) >= 2 and sys.argv[1] == "--stdin-json":
        try:
            payload = json.loads(sys.stdin.read() or "{}")
        except Exception as e:
            print(f"Invalid stdin JSON: {e}")
            return 1
        sub = str(payload.get("action") or "").strip().lower()
        arg = str(payload.get("arg") or "")
        confirm = bool(payload.get("confirm"))
        if sub == "search":
            return cmd_search(arg)
        if sub == "pick":
            return cmd_pick(arg)
        if sub == "delete":
            return cmd_delete("" if confirm else arg, confirm=confirm)
        print(f"Unknown action: {sub}")
        return 1
    if len(sys.argv) < 2:
        print("Usage: ft_feishu_vod.py <search|pick|delete|--stdin-json> ...")
        return 1
    sub = sys.argv[1].lower()
    if sub == "search":
        return cmd_search(" ".join(sys.argv[2:]))
    if sub == "pick":
        return cmd_pick(" ".join(sys.argv[2:]))
    if sub == "delete":
        if "--confirm" in sys.argv or (len(sys.argv) >= 3 and sys.argv[2].lower() in ("confirm", "确认", "确认删除")):
            return cmd_delete("", confirm=True)
        return cmd_delete(" ".join(sys.argv[2:]), confirm=False)
    print(f"Unknown action: {sub}")
    return 1


if __name__ == "__main__":
    sys.exit(main())
