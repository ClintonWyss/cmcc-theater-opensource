#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ft_filmly_normalizer.py — 网易爆米花专属刮削命名下沉与外挂字幕伴随对齐器 (2026-11-18)

核心职责：
1. 确保 CASX dl302 始终开启外挂特效字幕后缀自动下载 (`srt,ass,ssa,vtt,sub,idx,sup`)。
2. 扫描 `/家庭影院/电影` 下因 139 防和谐产生的「无片名纯参数文件」（如 `4K.mkv`、`2026.2160p.UHD.BluRay.Remux.iso`）
   及防和谐错字文件（如 `疾S追杀.2023.mp4`）：
   - 从父目录 + TMDB 自动提取 `片名 (年份) {tmdb-xxxx}`；
   - 通过 OpenList 原地 0 字节重命名云端文件为 `{片名 (年份) {tmdb-xxxx}} - {原文件名}`；
   - 同步重命名/拉取同目录外挂特效字幕（保留 `.zh/.chs/.sc/.cht/.eng` 语言标），清缓存重刷 STRM，
     既让网易爆米花按文件名刮削准确率达 100%，又严格保持「云端主干 == 本地 .strm 主干」（0 孤儿、0 重复 STRM）。
3. 扫描本地 `/strm` 全库字幕文件，将单视频目录下异名字幕自动对齐为视频同名主干，确保爆米花 WebDAV 秒挂字幕。
4. 提供 `derive_initial_series_rename()` 供新建剧集任务在首集入库前自动配置标准 `SxxExx` 命名规则。
"""
import datetime
import json
import os
import re
import sqlite3
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from lib.ft_common import (
    CasxClient,
    DB_PATH,
    OpenListClient,
    PROJ,
    SUB_EXTS,
    TMDBHelper,
    VIDEO_EXTS,
    format_filmly_dirname,
    is_junk_filename,
)

STRM_ROOT = os.path.join(PROJ, "strm")
LOG = os.path.join(PROJ, "_fill", "filmly_normalizer.log")
WANTED_SUB_EXTS = ["srt", "ass", "ssa", "vtt", "sub", "idx", "sup"]

GENERIC_DUMP_DIRS = ("电影合集", "资源合集", "未分类", "待整理", "测试")

TECH_ONLY_STEM_RE = re.compile(
    r"(?i)^[\s._\-\[\]()+&0-9]*(?:"
    r"19\d\d|20\d\d|2160[pPiI]?|1080[pPiI]?|720[pPiI]?|4k|8k|uhd|fhd|hd|"
    r"blu-?ray|remux|web-?dl|webrip|hdrip|bdrip|dvdrip|remaster(?:ed)?|"
    r"hevc|h\.?265|h\.?264|x265|x264|avc|vc-?1|10bit|8bit|"
    r"hdr10\+?|hdr|dv|dovi|dolby|vision|dts-?hd|dts-?x|dts|truehd|atmos|ddp|eac3|ac3|aac|flac|ma|"
    r"60fps|60帧|50fps|24fps|25fps|120fps|hq|edr|sdr|imax|"
    r"it|itunes|nf|amzn|dsnp|atvp|hmax|gyweb|panweb|chdweb|frds|audiences|mteam|ourbits|dreamhd|momoweb|hao4k|"
    r"2audio|3audio|5\.1|7\.1|2\.0|"
    r"高码率?|臻彩|帧享|内封|官中|简繁|双语|中英|中字|特效|字幕|国语|粤语|国粤|台配|英语|英文|日语|日文|韩语|韩文|法语|德语|俄语|泰语|印语|多音轨|原盘|正片|电影版|未删减|完整版|无水印|纯享版|收藏版|修复版|"
    r"v\d|part\s*\d|cd\s*\d|disc\s*\d|[\s._\-\[\]()+&0-9]"
    r")+$"
)

CENSOR_REPLACEMENTS = [
    (re.compile(r"疾S追杀", re.I), "疾速追杀"),
]

_LANG_TAG_RE = re.compile(
    r"(\.(?:zh(?:-cn|-tw|-hk|-hans|-hant)?|chs|cht|sc|tc|cn|eng?|jpn?|kor?|chs&eng|zh&en|简繁|双语|简英|繁英|特效))$"
    , re.I
)


def log(msg):
    line = f"[{datetime.datetime.now().strftime('%F %T')}] {msg}"
    print(line, flush=True)
    try:
        os.makedirs(os.path.dirname(LOG), exist_ok=True)
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def ensure_dl302_subtitle_config(casx):
    st, cfg = casx.request("GET", "/dl302/config", timeout=20)
    if st != 200 or not isinstance(cfg, dict):
        return False
    cur_en = bool(cfg.get("subtitle_enabled"))
    raw_exts = cfg.get("subtitle_extensions") or ""
    if isinstance(raw_exts, str) and raw_exts.strip().startswith("["):
        # 修复历史列表被序列化为 JSON 字符串的问题，统一改为标准逗号分隔字符串
        raw_exts = ""
    if isinstance(raw_exts, str):
        cur_exts = [x.strip().lower().strip('[]" ') for x in raw_exts.split(",") if x.strip()]
    else:
        cur_exts = [str(x).strip().lower() for x in raw_exts if str(x).strip()]
    if cur_en and set(WANTED_SUB_EXTS).issubset(set(cur_exts)) and "[" not in str(cfg.get("subtitle_extensions") or ""):
        return True
    merged_str = ",".join(dict.fromkeys([x for x in cur_exts if x] + WANTED_SUB_EXTS))
    st_p, _ = casx.request(
        "PATCH",
        "/dl302/config",
        data={"subtitle_enabled": True, "subtitle_extensions": merged_str},
        timeout=20,
    )
    if 200 <= st_p < 300:
        log(f"已开启 dl302 外挂字幕自动下载后缀: {merged_str}")
        return True
    return False


def is_nameless_or_censored_movie(filename):
    ext = os.path.splitext(filename)[1].lower()
    if ext not in VIDEO_EXTS:
        return False
    stem = filename[:-len(ext)].strip()
    if not stem:
        return True
    for rx, _ in CENSOR_REPLACEMENTS:
        if rx.search(stem):
            return True
    return bool(TECH_ONLY_STEM_RE.match(stem))


def build_normalized_movie_filename(dir_leaf, old_filename, tmdb_helper=None):
    ext = os.path.splitext(old_filename)[1]
    stem = old_filename[:-len(ext)].strip()

    # 提取目录已有的 {tmdb-xxxx} 或通过 TMDBHelper 补齐
    m_tid = re.search(r"\{tmdb(?:id)?-(\d+)\}", dir_leaf, re.I)
    tmdb_id = int(m_tid.group(1)) if m_tid else None
    m_yr = re.search(r"[（(]\s*((?:19|20)\d{2})\s*[)）]", dir_leaf)
    year = int(m_yr.group(1)) if m_yr else None

    if (not tmdb_id or not year) and tmdb_helper is not None:
        meta = tmdb_helper.lookup(dir_leaf, prefer_type="movie", ttl_hours=168)
        if meta and meta.get("media_type") == "movie":
            tmdb_id = tmdb_id or meta.get("tmdb_id")
            year = year or meta.get("year")

    prefix = format_filmly_dirname(dir_leaf, year=year, tmdb_id=tmdb_id)
    if not prefix:
        return None

    # 若原文件已带该前缀则跳过
    core_p = re.sub(r"\s*\{tmdb-\d+\}", "", prefix).split("(")[0].strip()
    if core_p and core_p in stem:
        return None

    # 替换防和谐错字后去掉重复片名
    clean_stem = stem
    for rx, rep in CENSOR_REPLACEMENTS:
        clean_stem = rx.sub(rep, clean_stem)
    if core_p and clean_stem.startswith(core_p):
        clean_stem = clean_stem[len(core_p):].lstrip(" ._-")

    return f"{prefix} - {clean_stem}{ext}" if clean_stem else f"{prefix}{ext}"


def wait_lsdir_refresh(casx, target_path):
    """定向刷新叶子目录并等待本次刷新终态（2026-11-23 改为 lib.ft_guards 护栏实现）。
    - 类目/根目录直接拒绝（GuardError），杜绝 11-20 removed=3330 事故复现
    - 按 savepath 精确判完成；失败/超时返回 False，调用方不得继续 strm/generate
    """
    from lib.ft_guards import GuardError, refresh_lsdir_and_wait
    try:
        return refresh_lsdir_and_wait(casx, target_path, timeout=600, purge_rows=True, log=log)
    except GuardError as e:
        log(f"⛔ {e}")
        return False


def trigger_strm_generate(casx):
    casx.request("POST", "/dl302/strm/generate", {}, timeout=90)
    for _ in range(35):
        time.sleep(2)
        _, s = casx.request("GET", "/dl302/strm/generate/status", timeout=20)
        data = (s.get("data") if isinstance(s, dict) else None) or s or {}
        if data.get("status") not in ("running", "queued", "pending") and not data.get("running"):
            break
    subprocess.run(
        [sys.executable, os.path.join(PROJ, "scripts", "ft_strm_publish.py")],
        cwd=PROJ, capture_output=True, text=True, timeout=120,
    )


def align_local_subtitles(dry=False):
    """对齐本地 /strm 目录下的外挂字幕主干名与同目录唯一视频 .strm 主干名，确保网易爆米花 WebDAV 自动加载。"""
    aligned = 0
    for dp, _dirs, files in os.walk(STRM_ROOT):
        strms = [f for f in files if f.endswith(".strm")]
        subs = [f for f in files if os.path.splitext(f)[1].lower() in SUB_EXTS]
        nfos = [f for f in files if f.endswith(".nfo") and f not in ("movie.nfo", "tvshow.nfo")]
        if not strms or (not subs and not nfos):
            continue
        if len(strms) == 1:
            vid_stem = strms[0][:-5]
            for sf in subs:
                sub_ext = os.path.splitext(sf)[1]
                sub_base = sf[:-len(sub_ext)]
                if sub_base == vid_stem or sub_base.startswith(vid_stem + "."):
                    continue
                lm = _LANG_TAG_RE.search(sub_base)
                lang_tag = lm.group(1) if lm else ""
                new_sf = f"{vid_stem}{lang_tag}{sub_ext}"
                if new_sf != sf and not os.path.exists(os.path.join(dp, new_sf)):
                    log(f"{'[dry] ' if dry else ''}本地字幕对齐: {os.path.relpath(dp, STRM_ROOT)}/{sf} -> {new_sf}")
                    if not dry:
                        try:
                            os.rename(os.path.join(dp, sf), os.path.join(dp, new_sf))
                            aligned += 1
                        except OSError:
                            pass
            for nf in nfos:
                if nf[:-4] == vid_stem:
                    continue
                new_nf = f"{vid_stem}.nfo"
                if not os.path.exists(os.path.join(dp, new_nf)):
                    log(f"{'[dry] ' if dry else ''}本地NFO对齐: {os.path.relpath(dp, STRM_ROOT)}/{nf} -> {new_nf}")
                    if not dry:
                        try:
                            os.rename(os.path.join(dp, nf), os.path.join(dp, new_nf))
                            aligned += 1
                        except OSError:
                            pass
    return aligned


def derive_initial_series_rename(clean_title, season_num=1, sample_files=None):
    """供新建剧集任务在首轮转存前调用：若分享源为纯裸号（如 `01 4K.mkv`、`12.mp4`），生成 CASX pattern+replace。
    若源文件名已含 SxxExx，返回 (None, None) 使用默认门禁正则。
    """
    sample_files = [str(f.get("name") if isinstance(f, dict) else f) for f in (sample_files or [])]
    vid_samples = [f for f in sample_files if os.path.splitext(f)[1].lower() in VIDEO_EXTS]
    if not vid_samples:
        return None, None
    if any(re.search(r"[Ss]\d{1,2}[._\s-]*[Ee]\d{1,4}", f) for f in vid_samples):
        return None, None
    from lib.ft_naming import has_explicit_episode_tag as _has_ep_tag, is_valid_episode_number as _valid_ep
    # 严禁将单文件无集号电影（如 `2026.2160p.WEB-DL.50fps.H.265.HDR.mp4`）误判为裸集号剧集
    if len(vid_samples) == 1 and not _has_ep_tag(vid_samples[0]):
        return None, None
    # 检查是否全部为行首合法纯数字集号（如 `01 4K.mkv`, `1.mp4`；硬排除 19xx/20xx 年份及分辨率数字）
    _bare_rx = re.compile(r"^0*(\d{1,4})([ ._-]+(?:4K|2160[pP]|1080[pP]|HQ|高码|HDR|DV).*)?\.(mkv|mp4|iso|ts)$", re.I)
    _bad_bare = {240, 360, 480, 720, 1080, 2160, 264, 265}
    bare_matches = []
    for f in vid_samples:
        m_b = _bare_rx.match(f)
        if not m_b:
            continue
        v_b = int(m_b.group(1))
        if _valid_ep(v_b) and v_b < 1500 and v_b not in _bad_bare:
            bare_matches.append(f)
    if bare_matches and len(bare_matches) >= max(1, int(len(vid_samples) * 0.8)):
        safe_title = re.sub(r'[\\/:*?"<>|]', " ", str(clean_title or "")).strip()
        sn = max(1, int(season_num or 1))
        pat = r"^(?!(?:19|20)\d{2}(?!\d))0*(\d{1,3})([ ._-]+(?:4K|2160[pP]|1080[pP]|HQ|高码|HDR|DV).*)?[.](mkv|mp4|iso|ts)$"
        rep = f"{safe_title} - S{sn:02d}E\\1\\2.\\3"
        return pat, rep
    return None, None

def derive_initial_movie_rename(canonical_dirname, sample_files=None):
    """供新建电影任务在首轮转存前调用：若源侧仅 1 个正片且为纯参数裸名/防和谐名，
    直接生成 CASX pattern + replace（受 180 字符与 255 UTF-8 字节上限约束且保证幂等），
    避免「先落裸名 → normalizer 改名 → CASX 拉回 → dup2 删标准名」死循环。
    """
    sample_files = [str(x.get("name") if isinstance(x, dict) else x) for x in (sample_files or [])]
    vids = [fn for fn in sample_files if os.path.splitext(fn)[1].lower() in VIDEO_EXTS and not is_junk_filename(fn)]
    if len(vids) != 1:
        return None, None
    fn = vids[0].strip()
    if not is_nameless_or_censored_movie(fn):
        return None, None
    target = build_normalized_movie_filename(canonical_dirname, fn)
    if not target or target == fn:
        return None, None
    # 用 [.] 替代 \. 防止 CASX PATCH/POST 二次转义，其余正则元字符标准转义
    esc = re.escape(fn).replace(r"\.", "[.]")
    # 若 target 只是「前缀 - 原文件名」，用 \1 更短更清晰；否则直接用目标文件名（含防和谐纠字场景）
    suffix = " - " + fn
    if target.endswith(suffix):
        pat = f"^({esc})$"
        rep = target[:-len(fn)] + r"\1"
    else:
        pat = f"^{esc}$"
        rep = target
    if len(pat) > 180 or len(pat.encode("utf-8")) > 255 or len(rep) > 180 or len(rep.encode("utf-8")) > 255:
        return None, None
    try:
        rx = re.compile(pat)
        if not rx.match(fn) or rx.match(target):
            return None, None
    except re.error:
        return None, None
    return pat, rep


from lib.ft_safety import serialized_main

@serialized_main
def main():
    dry = "--dry" in sys.argv
    casx = CasxClient()
    ol = OpenListClient()
    tmdb = TMDBHelper()

    if not dry:
        ensure_dl302_subtitle_config(casx)

    con = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=20)
    rows = con.execute(
        "SELECT full_path, name, size FROM drive_account_lsdir_cache "
        "WHERE is_dir=0 AND full_path LIKE '/家庭影院/电影/%'"
    ).fetchall()
    con.close()

    candidates = []
    for fp, nm, sz in rows:
        dir_path = fp.rsplit("/", 1)[0]
        dir_leaf = dir_path.rsplit("/", 1)[-1]
        if any(g in dir_leaf for g in GENERIC_DUMP_DIRS):
            continue
        if is_nameless_or_censored_movie(nm):
            new_nm = build_normalized_movie_filename(dir_leaf, nm, tmdb_helper=tmdb)
            if new_nm and new_nm != nm:
                candidates.append((dir_path, dir_leaf, nm, new_nm, int(sz or 0)))

    tmdb.save()

    touched_dirs = set()
    renamed_cnt = 0
    for dir_path, dir_leaf, old_nm, new_nm, _sz in candidates:
        cloud_dir = "/139" + dir_path
        log(f"{'[dry] ' if dry else ''}电影刮削命名标准化: [{dir_leaf}] {old_nm} -> {new_nm}")
        if dry:
            continue
        try:
            items_resp = ol.fs_list(cloud_dir, refresh=True)
            items = ((items_resp.get("data") or {}).get("content")) or []
            by_name = {x.get("name"): x for x in items}
            if old_nm not in by_name and new_nm in by_name:
                touched_dirs.add(dir_path)
                continue
            if old_nm not in by_name:
                log(f"  跳过（云端实时未见 {old_nm}）")
                continue
            if new_nm in by_name:
                log(f"  目标名已存在（跳过重命名防 403，请核对是否任务回弹）: {new_nm}")
                continue
            r_ren = ol.fs_rename(f"{cloud_dir}/{old_nm}", new_nm)
            if r_ren.get("code") == 200:
                renamed_cnt += 1
                touched_dirs.add(dir_path)
                # 电影重命名完成后停用指向该目录的启用单文件任务，防止 CASX 下一轮把原无片名文件重新拉回触发 403
                try:
                    tcon = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=10)
                    tids = [
                        r_id for (r_id,) in tcon.execute(
                            "SELECT id FROM tasks WHERE enabled=1 AND rtrim(savepath, '/')=?", (dir_path.rstrip("/"),)
                        ).fetchall()
                    ]
                    tcon.close()
                    for tid_done in tids:
                        casx.request("PATCH", f"/tasks/{tid_done}/status", {"enabled": False})
                        log(f"  已停用已标准化单部电影任务 #{tid_done}，防止无片名原件回弹")
                except Exception:
                    pass
                old_stem = os.path.splitext(old_nm)[0]
                new_stem = os.path.splitext(new_nm)[0]
                # 同步重命名云端同目录外挂字幕
                for it in items:
                    fn_s = str(it.get("name") or "")
                    ext_s = os.path.splitext(fn_s)[1].lower()
                    if ext_s in SUB_EXTS:
                        base_s = fn_s[:-len(ext_s)]
                        lm = _LANG_TAG_RE.search(base_s)
                        lang_tag = lm.group(1) if lm else ""
                        target_sub = f"{new_stem}{lang_tag}{ext_s}"
                        if target_sub != fn_s:
                            ol.fs_rename(f"{cloud_dir}/{fn_s}", target_sub)
                # 清理旧 .strm 文件防残留双份（同步清理 strm_raw 与 strm）
                rel_dir = dir_path[len("/家庭影院/"):] if dir_path.startswith("/家庭影院/") else dir_path.lstrip("/")
                for _base_root in (STRM_ROOT, os.path.join(PROJ, "strm_raw")):
                    old_strm = os.path.join(_base_root, rel_dir, old_stem + ".strm")
                    if os.path.exists(old_strm):
                        try:
                            os.unlink(old_strm)
                        except OSError:
                            pass
                ol.fs_list(cloud_dir, refresh=True)
            else:
                log(f"  云端重命名返回异常: {r_ren}")
        except Exception as e:
            log(f"  重命名异常 [{dir_leaf}]: {type(e).__name__}: {e}")

    if touched_dirs and not dry:
        refresh_ok = [wait_lsdir_refresh(casx, dp) for dp in sorted(touched_dirs)]
        if all(refresh_ok):
            trigger_strm_generate(casx)
        else:
            log("⚠️ 有目录刷新未完成，跳过本轮 strm/generate（交由下一轮 maintain 全量处理）")

    sub_aligned = align_local_subtitles(dry=dry)
    log(
        f"ft_filmly_normalizer 完成: 发现无片名电影={len(candidates)} | 云端标准化重命名={renamed_cnt} | "
        f"本地字幕主干对齐={sub_aligned}" + (" [dry]" if dry else "")
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
