#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ft_nfo_sidecar.py v2.0 — 本地 NFO + 单集元数据 + 合集电影 + 海报全量预刮削引擎 (2026-11-22)

专为彻底消除「网易爆米花 (Filmly) 其他/未识别视频」设计：
1. 零云盘 API 消耗，仅写本地 `strm/` 伴随文件（已实测 CASX STRM 重建 100% 保留）；
2. 普通电影/剧集/动漫目录：
   - 电影：`movie.nfo` + 同名 `<stem>.nfo` + `poster.jpg` + `fanart.jpg`
   - 剧集/动漫：`tvshow.nfo` + `poster.jpg` + `fanart.jpg`
   - 无 TMDB 条目的国产短剧/微短剧（如《梨园双生》《持械入宋》）自动生成本地兜底 NFO，绝不落入「其他」；
3. 裸集号 / 非标准 `SxxExx` 剧集分集（如 `01 4K.strm`、`E01.strm`、`001.4K去片头.strm`）：
   - 无需改动在追云端文件名（零回弹风险），直接为每集伴随生成标准 `<stem>.nfo`（`<episodedetails>` 含 `<showtitle>`、`<season>`、`<episode>`、`<title>`），让爆米花精准归集；
4. 合集目录（`4K电影修复合集`、`蜡笔小新剧场版合集`、`资源合集系列`）：
   - 递归遍历叶节点 `.strm`，按片名/子目录名提取片名与年份，逐部生成 `<stem>.nfo`（+ 单片目录 `poster.jpg`），彻底消灭合集大片落入「其他」。

用法：
  python3 scripts/ft_nfo_sidecar.py [--budget 180] [--limit 80] [--all] [--dry]
"""
import contextlib
import argparse
import fcntl
import json
import os
import pathlib
import re
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from xml.etree import ElementTree as ET

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from lib.ft_common import (
    DB_PATH,
    PROJ,
    STRM_DIR,
    TMDBHelper,
    atomic_write_json,
    clean_media_dirname,
    ep_of,
    extract_tmdb_id,
    season_of,
)
from lib.ft_metadata_guard import (audit_directory, episode_count_details_available, episode_count_facts, load_identity_overrides, metadata_conflicts,
                                   needs_episode_count_details,
                                   override_conflicts, record_metadata_review, review_record,
                                   source_metadata_conflicts)
from lib.ft_safety import SharedLockBusy, acquire_shared_lock, shared_lock_path

STATE_FILE = os.path.join(PROJ, "_fill", "nfo_sidecar_state.json")
LOG_FILE = os.path.join(PROJ, "_fill", "nfo_sidecar.log")
LOCK_FILE = shared_lock_path("ft_nfo_sidecar.self.lock", create=False)
TMDB_IMG_BASE = "https://image.tmdb.org/t/p"
COLLECTION_DIR_RE = re.compile(r"合集|资源合集")
STANDARD_SE_RE = re.compile(r"S\d{1,2}E\d{1,4}", re.I)
YEAR_RE = re.compile(r"(?<!\d)((?:19|20)\d{2})(?!\d)")
YEAR_PREFIX_ONLY_RE = re.compile(r"^(?:19|20)\d{2}[.\s_-]+(?:\d{3,4}[pP]|4K|2K|UHD|BluRay|WEB|REMUX|HDR|DV)", re.I)


def load_source_titles(project=PROJ):
    """Use existing intake provenance; never infer a source year from a renamed path."""
    try:
        state = json.loads((pathlib.Path(project) / "bulk_state.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    result = {}
    if not isinstance(state, dict) or not isinstance(state.get("processed"), dict):
        return {}
    for rec in state["processed"].values():
        if isinstance(rec, dict) and rec.get("name") and rec.get("note"):
            result.setdefault(rec["name"], []).append(str(rec["note"])[:1000])
    return {k: list(dict.fromkeys(v))[:5] for k, v in result.items()}


def log(msg):
    line = "[%s] %s" % (time.strftime("%F %T"), msg)
    print(line, flush=True)
    try:
        os.makedirs(os.path.dirname(LOG_FILE), exist_ok=True)
        st_out = os.fstat(sys.stdout.fileno())
        if os.path.exists(LOG_FILE):
            st_log = os.stat(LOG_FILE)
            if st_out.st_ino == st_log.st_ino and st_out.st_dev == st_log.st_dev:
                return
    except Exception:
        pass
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def load_tmdb_cfg(db_path=DB_PATH):
    try:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5)
        row = con.execute("SELECT config_json FROM tmdb_settings WHERE id=1").fetchone()
        con.close()
        if row and row[0]:
            cfg = json.loads(row[0])
            return (cfg.get("api_key") or "").strip(), (cfg.get("tmdb_api_base") or "https://api.tmdb.org/3").rstrip("/")
    except Exception:
        pass
    return "", "https://api.tmdb.org/3"


def clean_query_title(raw):
    """提纯用于 TMDB 检索和兜底 NFO 的标准片名（剥离季号/集号/emoji/花括号）。"""
    s = re.sub(r"\{tmdb(?:id)?-\d+\}", "", str(raw or ""), flags=re.I)
    s = re.sub(r"[《》「」“”👉]", "", s)
    s = re.sub(r"（\s*(?:19|20)\d{2}\s*）|\(\s*(?:19|20)\d{2}\s*\)", "", s)
    s = re.sub(r"\s*第\s*[一二三四五六七八九十\d]{1,2}(?:-\d{1,2})?\s*季(?:\s*[上下中])?", "", s)
    s = re.sub(r"\s*(?:最终季|特别篇|年番|剧场版)$", "", s)
    s = re.sub(r"\s+(?:0?\d{1,2})\s*$", "", s)
    s = re.sub(r"[（(][^）)]*(?:1080[pP]|2160[pP]|4K|高码|国语|中字)[^）)]*[）)]", " ", s, flags=re.I)
    s = re.sub(r"\b\d+(?:\.\d+)?\s*[GMKT]B?\b", " ", s, flags=re.I)
    s = clean_media_dirname(s)
    s = re.sub(r"\s*\(\d{4}\)\s*$", "", s)
    s = re.sub(r"[\s（(\[【·：:_-]+$", "", s)
    return s.strip()


def _build_lookup_query(cat, nm):
    """For anime directories, include an anime hint unless already present."""
    q = clean_query_title(nm) or nm
    if cat == "动漫" and q and not re.search(r"动画版?|动漫|国漫|日漫|\bAnime\b", q, re.I):
        return f"{q} 动画版"
    return q


def fetch_tmdb_detail(mtype, tmdb_id, api_key, api_base="https://api.tmdb.org/3"):
    if not api_key or not tmdb_id:
        return None
    kind = "movie" if mtype == "movie" else "tv"
    url = (
        f"{api_base}/{kind}/{tmdb_id}"
        f"?api_key={urllib.parse.quote(api_key)}&language=zh-CN&append_to_response=external_ids,credits"
    )
    req = urllib.request.Request(url, headers={"User-Agent": "HomeTheater-NFO/2.0"})
    try:
        with urllib.request.urlopen(req, timeout=12) as r:
            data = json.loads(r.read().decode("utf-8", "replace"))
    except Exception:
        return None

    ext = data.get("external_ids") or {}
    imdb_id = (data.get("imdb_id") or ext.get("imdb_id") or "").strip()
    title = (data.get("title") or data.get("name") or "").strip()
    orig_title = (data.get("original_title") or data.get("original_name") or "").strip()
    premiered = (data.get("release_date") or data.get("first_air_date") or "").strip()
    year = premiered[:4] if len(premiered) >= 4 and premiered[:4].isdigit() else ""
    genres = [g.get("name") for g in (data.get("genres") or []) if g.get("name")]
    countries = [c.get("name") for c in (data.get("production_countries") or []) if c.get("name")]
    if not countries and data.get("origin_country"):
        countries = list(data.get("origin_country") or [])
    credits = data.get("credits") or {}
    actors = []
    for c in (credits.get("cast") or [])[:12]:
        nm = (c.get("name") or "").strip()
        if nm:
            actors.append({"name": nm, "role": (c.get("character") or "").strip()})
    directors = [
        (c.get("name") or "").strip()
        for c in (credits.get("crew") or [])
        if c.get("job") == "Director" and c.get("name")
    ][:4]
    if not directors and data.get("created_by"):
        directors = [(c.get("name") or "").strip() for c in data.get("created_by") if c.get("name")][:4]

    runtime = data.get("runtime")
    if not runtime and isinstance(data.get("episode_run_time"), list) and data["episode_run_time"]:
        runtime = data["episode_run_time"][0]

    return {
        "tmdb_id": str(tmdb_id),
        "media_type": kind,
        "imdb_id": imdb_id,
        "title": title,
        "original_title": orig_title,
        "original_language": (data.get("original_language") or "").strip().lower(),
        "overview": (data.get("overview") or "").strip(),
        "premiered": premiered,
        "year": year,
        "rating": round(float(data.get("vote_average") or 0.0), 1),
        "votes": int(data.get("vote_count") or 0),
        "runtime": int(runtime) if runtime else 0,
        "status": (data.get("status") or "").strip(),
        "genres": genres,
        "countries": countries,
        "actors": actors,
        "directors": directors,
        "poster_path": (data.get("poster_path") or "").strip(),
        "backdrop_path": (data.get("backdrop_path") or "").strip(),
        "fetched_at": int(time.time()),
        **episode_count_facts(data),
    }


def _sub(parent, tag, text, attrib=None):
    if text is None or text == "":
        return None
    el = ET.SubElement(parent, tag, attrib or {})
    el.text = str(text)
    return el


def build_nfo_xml(meta, is_movie=False):
    """生成标准 Kodi / Emby / 网易爆米花兼容的 UTF-8 NFO XML 文本。"""
    root_tag = "movie" if is_movie else "tvshow"
    root = ET.Element(root_tag)
    _sub(root, "title", meta.get("title") or "")
    _sub(root, "originaltitle", meta.get("original_title") or "")
    if meta.get("year"):
        _sub(root, "year", meta["year"])
    if meta.get("premiered"):
        _sub(root, "premiered", meta["premiered"])
    if meta.get("rating"):
        _sub(root, "rating", str(meta["rating"]))
    if meta.get("votes"):
        _sub(root, "votes", str(meta["votes"]))
    if meta.get("runtime"):
        _sub(root, "runtime", str(meta["runtime"]))
    if meta.get("overview"):
        _sub(root, "plot", meta["overview"])
        _sub(root, "outline", meta["overview"][:240])
    if (not is_movie) and meta.get("status"):
        _sub(root, "status", meta["status"])
    if meta.get("tmdb_id"):
        _sub(root, "tmdbid", meta["tmdb_id"])
        _sub(root, "uniqueid", meta["tmdb_id"], {"type": "tmdb", "default": "true"})
    if meta.get("imdb_id"):
        _sub(root, "imdbid", meta["imdb_id"])
        _sub(root, "uniqueid", meta["imdb_id"], {"type": "imdb"})
    for g in (meta.get("genres") or []):
        _sub(root, "genre", g)
    for c in (meta.get("countries") or []):
        _sub(root, "country", c)
    for d in (meta.get("directors") or []):
        _sub(root, "director", d)
    for a in (meta.get("actors") or []):
        if not isinstance(a, dict) or not a.get("name"):
            continue
        ael = ET.SubElement(root, "actor")
        _sub(ael, "name", a["name"])
        if a.get("role"):
            _sub(ael, "role", a["role"])
    ET.indent(root, space="  ")
    return '<?xml version="1.0" encoding="utf-8" standalone="yes"?>\n' + ET.tostring(root, encoding="unicode") + "\n"


def build_episode_nfo_xml(show_title, season_num, episode_num, ep_title=None):
    """为裸集号/非 SxxExx 剧集分集生成标准 <episodedetails> NFO，避免爆米花归入「其他」。"""
    root = ET.Element("episodedetails")
    _sub(root, "title", ep_title or f"第 {int(episode_num)} 集")
    _sub(root, "showtitle", show_title)
    _sub(root, "season", str(int(season_num)))
    _sub(root, "episode", str(int(episode_num)))
    ET.indent(root, space="  ")
    return '<?xml version="1.0" encoding="utf-8" standalone="yes"?>\n' + ET.tostring(root, encoding="unicode") + "\n"


def build_fallback_meta(raw_name, is_movie=False):
    title = clean_query_title(raw_name) or str(raw_name or "").strip()
    ym = YEAR_RE.search(str(raw_name or ""))
    year = ym.group(1) if ym else ""
    return {
        "tmdb_id": "",
        "media_type": "movie" if is_movie else "tv",
        "imdb_id": "",
        "original_language": "zh" if re.search(r"[\u4e00-\u9fff]", title) else "",
        "title": title,
        "original_title": title,
        "year": year,
        "overview": "",
        "genres": [],
        "countries": [],
        "actors": [],
        "directors": [],
    }


def is_valid_image_bytes(raw):
    if not raw or len(raw) < 1024:
        return False
    return raw.startswith(b"\xff\xd8\xff") or raw.startswith(b"\x89PNG\r\n\x1a\n") or raw[:4] == b"RIFF"


def download_image(rel_path, dst_path, size="w780"):
    if not rel_path or not str(rel_path).startswith("/"):
        return False
    url = f"{TMDB_IMG_BASE}/{size}{rel_path}"
    req = urllib.request.Request(url, headers={"User-Agent": "HomeTheater-NFO/2.0"})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            raw = r.read(6 * 1024 * 1024)
    except Exception:
        return False
    if not is_valid_image_bytes(raw):
        return False
    tmp = str(dst_path) + ".tmp"
    try:
        with open(tmp, "wb") as f:
            f.write(raw)
        os.replace(tmp, str(dst_path))
        return True
    except OSError:
        try:
            if os.path.exists(tmp):
                os.unlink(tmp)
        except OSError:
            pass
        return False


def atomic_write_text(path, text):
    tmp = str(path) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, str(path))


def ensure_episode_nfos_for_series(show_dir, show_title, default_season=1, dry=False):
    """对目录及其子目录内缺少标准 SxxExx 的裸集号 .strm 自动补齐同名 <stem>.nfo。"""
    written = 0
    for sf in show_dir.rglob("*.strm"):
        if STANDARD_SE_RE.search(sf.name):
            continue
        nfo_f = sf.with_suffix(".nfo")
        if nfo_f.exists():
            continue
        ep = ep_of(sf.name)
        if ep is None:
            m_num = re.match(r"^0*(\d{1,4})(?:[.\s_-]|$)", sf.stem)
            if m_num:
                v = int(m_num.group(1))
                if 0 < v < 2000 and not (1900 <= v <= 2035):
                    ep = v
        if ep is None:
            continue
        snum = season_of(sf.name, str(sf.parent)) or default_season or 1
        if not dry:
            atomic_write_text(nfo_f, build_episode_nfo_xml(show_title, snum, ep))
        written += 1
    return written


def process_collection_dir(col_dir, api_key, api_base, tmdb_helper, tmdb_cache, deadline, dry=False):
    """递归处理合集目录内的每部影片：按文件名或父目录名查 TMDB/兜底写 <stem>.nfo (+ 单片目录 poster.jpg)。"""
    nfo_written = 0
    img_written = 0
    for sf in sorted(col_dir.rglob("*.strm")):
        if time.monotonic() >= deadline:
            break
        nfo_f = sf.with_suffix(".nfo")
        parent = sf.parent
        # 若文件名不含片名（如 2024.2160p.UHD...），优先取父目录名
        raw_hint = parent.name if YEAR_PREFIX_ONLY_RE.match(sf.stem) else sf.stem
        is_ep_like = bool(STANDARD_SE_RE.search(sf.name) or re.search(r"全\d+季|第\d+季", parent.name))
        if nfo_f.exists():
            continue
        if is_ep_like:
            # 合集里混放的衍生剧集（如 MCU 假如…？全3季），补齐 tvshow.nfo + episodedetails
            show_title = clean_query_title(parent.name) or parent.name
            tv_nfo = parent / "tvshow.nfo"
            if not tv_nfo.exists():
                if not dry:
                    atomic_write_text(tv_nfo, build_nfo_xml(build_fallback_meta(show_title, is_movie=False), is_movie=False))
                nfo_written += 1
            ep = ep_of(sf.name)
            if ep is not None:
                snum = season_of(sf.name, str(parent)) or 1
                if not dry:
                    atomic_write_text(nfo_f, build_episode_nfo_xml(show_title, snum, ep))
                nfo_written += 1
            continue

        q = clean_query_title(raw_hint)
        if not q or len(q) < 2:
            q = clean_query_title(parent.name) or sf.stem
        tid = extract_tmdb_id(raw_hint) or extract_tmdb_id(parent.name)
        meta = None
        if not tid and q:
            hit = tmdb_helper.lookup(q, prefer_type="movie")
            if hit and hit.get("tmdb_id"):
                tid = str(hit["tmdb_id"])
        if tid:
            ck = f"movie:{tid}"
            meta = tmdb_cache.get(ck)
            if not isinstance(meta, dict) or not meta.get("title"):
                meta = fetch_tmdb_detail("movie", tid, api_key, api_base)
                if meta:
                    tmdb_cache[ck] = meta
        if not meta:
            meta = build_fallback_meta(raw_hint, is_movie=True)
        if not dry:
            atomic_write_text(nfo_f, build_nfo_xml(meta, is_movie=True))
        nfo_written += 1

        # 如果父目录仅放这一部片，顺手补 poster.jpg
        sibling_strms = [x for x in parent.iterdir() if x.is_file() and x.name.endswith(".strm")]
        if len(sibling_strms) == 1 and meta.get("poster_path"):
            pf = parent / "poster.jpg"
            if not pf.exists() and (not dry) and download_image(meta["poster_path"], pf, size="w780"):
                img_written += 1
    return nfo_written, img_written


def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {"dirs": {}, "tmdb_cache": {}, "stats": {}}



def gc_orphan_nfos(strm_root=STRM_DIR, dry=False):
    """Remove orphaned episode/movie <stem>.nfo files whose matching <stem>.strm no longer exists."""
    removed = 0
    root = pathlib.Path(strm_root)
    for cat in ("电影", "电视剧", "动漫"):
        cp = root / cat
        if not cp.is_dir():
            continue
        for dp, _dirs, files in os.walk(cp):
            strms = {f[:-5] for f in files if f.endswith(".strm")}
            # Safety: if a directory has zero .strm files AND contains tvshow.nfo/movie.nfo,
            # only remove episode/stem nfos if it's clearly orphaned; always protect tvshow.nfo & movie.nfo
            for f in files:
                if not f.endswith(".nfo") or f in ("tvshow.nfo", "movie.nfo"):
                    continue
                if f[:-4] not in strms:
                    fp = os.path.join(dp, f)
                    if not dry:
                        try:
                            os.unlink(fp)
                            removed += 1
                        except OSError:
                            pass
                    else:
                        removed += 1
    return removed


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--budget", type=int, default=180)
    parser.add_argument("--limit", type=int, default=80)
    parser.add_argument("--all", action="store_true", help="忽略单轮 limit，仅受 budget 限制")
    parser.add_argument("--dry", action="store_true")
    args = parser.parse_args()

    lock_cm = acquire_shared_lock("ft_nfo_sidecar.self.lock", timeout=0)
    try:
        lock_cm.__enter__()
    except (SharedLockBusy, OSError):
        log("另一 ft_nfo_sidecar 实例正在运行，跳过")
        return 0

    try:
        return _run(args)
    finally:
        try:
            lock_cm.__exit__(None, None, None)
        except OSError:
            pass


@contextlib.contextmanager
def sidecar_state_lock(project, timeout=90, state_path=None):
    """Shared state transaction lock; order: writer -> sidecar state -> review."""
    state = pathlib.Path(state_path) if state_path is not None else pathlib.Path(project) / "_fill" / "nfo_sidecar_state.json"
    path = state.with_suffix(".lock")
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+") as handle:
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise TimeoutError("sidecar identity state busy")
                time.sleep(0.05)
        yield


def _run(args):
    with sidecar_state_lock(PROJ, state_path=STATE_FILE):
        return _run_locked(args)


def _run_locked(args):
    api_key, api_base = load_tmdb_cfg()
    if not api_key:
        log("ERR: 无法从 CASX DB 读取 TMDB API Key")
        return 1

    st = load_state()
    dirs_st = st.setdefault("dirs", {})
    tmdb_cache = st.setdefault("tmdb_cache", {})
    prev_meta_sig = json.dumps({"dirs": dirs_st, "tmdb_cache": tmdb_cache}, sort_keys=True, ensure_ascii=False)
    tmdb_helper = TMDBHelper()
    source_titles = load_source_titles()
    identity_overrides = load_identity_overrides(PROJ)
    deadline = time.monotonic() + max(15, args.budget)
    limit = 100000 if args.all else max(1, args.limit)

    nfo_written = 0
    ep_nfo_written = 0
    col_nfo_written = 0
    img_written = 0
    changed_dirs = set()
    scanned = 0
    processed = 0
    total_with_nfo = 0
    total_dirs = 0
    now = time.time()

    collection_dirs = []

    for cat in ("电影", "电视剧", "动漫"):
        cdir = pathlib.Path(STRM_DIR) / cat
        if not cdir.is_dir():
            continue
        is_movie = (cat == "电影")
        prefer_type = "movie" if is_movie else "tv"

        for entry in sorted(cdir.iterdir()):
            if not entry.is_dir():
                continue
            nm = entry.name
            if COLLECTION_DIR_RE.search(nm):
                if is_movie:
                    collection_dirs.append(entry)
                continue
            all_strms = list(entry.rglob("*.strm"))
            if not all_strms:
                continue
            total_dirs += 1
            rel_key = f"{cat}/{nm}"
            identity_override = identity_overrides.get(rel_key)

            primary_nfo = entry / ("movie.nfo" if is_movie else "tvshow.nfo")
            poster_f = entry / "poster.jpg"
            fanart_f = entry / "fanart.jpg"
            top_strms = [x for x in entry.iterdir() if x.is_file() and x.name.endswith(".strm")]
            extra_nfo = (entry / (top_strms[0].stem + ".nfo")) if (is_movie and len(top_strms) == 1) else None

            need_nfo = (not primary_nfo.exists()) or (extra_nfo is not None and not extra_nfo.exists())
            need_poster = not poster_f.exists()
            need_fanart = not fanart_f.exists()

            if primary_nfo.exists():
                total_with_nfo += 1

            rec = dirs_st.get(rel_key)
            sources = source_titles.get(nm, [])
            # Existing NFOs are not overwritten. Surface contradictory provenance
            # before propagating its strong identity into more episode sidecars.
            audit = audit_directory(entry, sources, identity_override)
            conflicts = [r for r in audit["issues"] if r not in ("directory_nfo_title_needs_review", "unbalanced_directory_brackets")]
            # A manually reviewed mixed chapter folder remains on hold even if
            # later source descriptions no longer trigger an automatic conflict.
            manual_review = rec.get("manual_review") if isinstance(rec, dict) else None
            # A manually adjudicated mixed-chapter directory may be archived
            # with an explicit exemption. This branch is deliberately before
            # conflict resolution and network fetches: it preserves existing
            # filenames/NFO/TMDB data and prevents future automatic overwrite.
            manual_tmdb_exempt = (
                isinstance(manual_review, dict)
                and manual_review.get("status") == "resolved"
                and manual_review.get("keep_original_chapter_naming") is True
                and manual_review.get("exempt_tmdb_overwrite") is True
            )
            if manual_tmdb_exempt:
                if not args.dry:
                    previous = dict(rec) if isinstance(rec, dict) else {}
                    previous["status"] = "resolved"
                    previous["manual_review"] = manual_review
                    review = dict(previous.get("metadata_review") or {})
                    review["status"] = "resolved"
                    review.setdefault("resolution", "manual_compliance_exemption")
                    previous["metadata_review"] = review
                    dirs_st[rel_key] = previous
                log(f"[Metadata-Review] 人工合规豁免归档，保留原篇章命名并禁止TMDB强写 {rel_key}")
                continue
            if isinstance(manual_review, dict) and manual_review.get("status") == "pending":
                conflicts.append("manual_episode_mapping_pending")
            known_id = (identity_override or {}).get("tmdb_id") or audit["meta"].get("tmdb_id")
            known_type = (identity_override or {}).get("media_type") or prefer_type
            cached_identity = tmdb_cache.get(f"{known_type}:{known_id}")
            count_refresh = needs_episode_count_details(sources + [nm], cached_identity)
            if (known_id and not isinstance(cached_identity, dict)
                    and not need_nfo and not need_poster and not need_fanart
                    and not episode_count_details_available(sources + [nm], {"media_type": known_type})):
                conflicts.append("episode_total_facts_unavailable")
            if isinstance(cached_identity, dict):
                if not count_refresh and not episode_count_details_available(sources + [nm], cached_identity):
                    conflicts.append("episode_total_facts_unavailable")
                for source in sources:
                    conflicts.extend(source_metadata_conflicts(source, cached_identity, identity_override))
                conflicts.extend(r for r in metadata_conflicts(nm, cached_identity)
                                 if r == "source_episode_total_conflict")
            syntax_issues = [r for r in audit["issues"] if r == "unbalanced_directory_brackets"]
            if syntax_issues and not conflicts and not args.dry:
                record_metadata_review(PROJ, nm, syntax_issues, [audit["meta"]] if audit["meta"] else [], context=rel_key)
            if conflicts:
                if not args.dry:
                    record_metadata_review(PROJ, nm, conflicts, [audit["meta"]] if audit["meta"] else [], context=rel_key)
                    previous = dict(rec) if isinstance(rec, dict) else {"status": "pending"}
                    previous["status"] = "pending"
                    previous["metadata_review"] = review_record(nm, conflicts)
                    dirs_st[rel_key] = previous
                # An unresolved year may distinguish a reboot or reset chapter
                # numbering. Preserve existing assets until exact evidence is
                # approved, before creating any more strong episode sidecars.
                log(f"[Metadata-Review] 保留现有资料 {rel_key}: {','.join(conflicts)}")
                continue
            settled = ((not need_nfo) and (not need_poster) and (not need_fanart)
                       and isinstance(rec, dict) and rec.get("status") in ("ok", "fallback")
                       and not override_conflicts(rec, identity_override) and not count_refresh)
            # Settled identities need no network. Otherwise defer new episode
            # sidecars until fetched/cached detail has passed the same gates.
            episode_title = (identity_override or {}).get("title") or (rec.get("title") if isinstance(rec, dict) else None)
            if settled and (not is_movie) and episode_title:
                _ep_add = ensure_episode_nfos_for_series(
                    entry, episode_title, default_season=(season_of(nm) or 1), dry=args.dry
                )
                ep_nfo_written += _ep_add
                if _ep_add > 0:
                    changed_dirs.add(rel_key)

            if settled:
                continue

            if processed >= limit or time.monotonic() >= deadline:
                continue
            scanned += 1
            processed += 1

            tid = (identity_override or {}).get("tmdb_id") or extract_tmdb_id(nm)
            mtype = (identity_override or {}).get("media_type") or prefer_type
            if not tid:
                hit = tmdb_helper.lookup(_build_lookup_query(cat, nm), prefer_type=prefer_type)
                lookup_review = getattr(tmdb_helper, "last_review", None)
                if lookup_review:
                    if not args.dry:
                        record_metadata_review(PROJ, nm, lookup_review["reasons"], lookup_review.get("candidates") or [], context=rel_key)
                        dirs_st[rel_key] = {"status": "pending", "metadata_review": lookup_review, "ts": int(now)}
                    log(f"[Metadata-Review] 暂缓生成强身份 NFO {rel_key}")
                    continue
                if hit and hit.get("tmdb_id"):
                    tid = str(hit["tmdb_id"])
                    mtype = hit.get("media_type") or prefer_type

            meta = None
            is_fallback = False
            if tid:
                ck = f"{mtype}:{tid}"
                meta = tmdb_cache.get(ck)
                if not isinstance(meta, dict) or not meta.get("title") or count_refresh:
                    meta = fetch_tmdb_detail(mtype, tid, api_key, api_base)
                    if count_refresh and (not meta or not episode_count_details_available(sources + [nm], meta)):
                        reasons = ["episode_total_facts_unavailable"]
                        if not args.dry:
                            record_metadata_review(PROJ, nm, reasons, [cached_identity], context=rel_key)
                            previous = dict(rec) if isinstance(rec, dict) else {"status": "pending"}
                            previous["status"] = "pending"
                            previous["metadata_review"] = review_record(nm, reasons, [cached_identity])
                            dirs_st[rel_key] = previous
                        log(f"[Metadata-Review] 保留旧资料，数量事实补全失败 {rel_key}")
                        continue
                    if not meta and not identity_override:
                        alt = "tv" if mtype == "movie" else "movie"
                        meta = fetch_tmdb_detail(alt, tid, api_key, api_base)
                        if meta:
                            ck = f"{alt}:{tid}"
                    if meta:
                        tmdb_cache[ck] = meta

            if not meta:
                meta = build_fallback_meta(nm, is_movie=is_movie)
                is_fallback = True
            selected_conflicts = override_conflicts(meta, identity_override)
            if meta.get("tmdb_id") and not episode_count_details_available(sources + [nm], meta):
                selected_conflicts.append("episode_total_facts_unavailable")
            for source in sources or [(identity_override or {}).get("title") or nm]:
                selected_conflicts.extend(source_metadata_conflicts(source, meta, identity_override))
            selected_conflicts.extend(r for r in metadata_conflicts(nm, meta)
                                      if r == "source_episode_total_conflict")
            if selected_conflicts:
                if not args.dry:
                    record_metadata_review(PROJ, nm, selected_conflicts, [meta], context=rel_key)
                    dirs_st[rel_key] = {"status": "pending", "metadata_review": review_record(nm, selected_conflicts, [meta]), "ts": int(now)}
                log(f"[Metadata-Review] 暂缓写入冲突身份 {rel_key}: {','.join(selected_conflicts)}")
                continue

            dirs_st[rel_key] = {
                "status": "fallback" if is_fallback else "ok",
                "tmdb_id": meta.get("tmdb_id") or "",
                "media_type": meta.get("media_type") or prefer_type,
                "imdb_id": meta.get("imdb_id") or "",
                "original_language": meta.get("original_language") or "",
                "title": meta.get("title") or clean_query_title(nm),
                "year": meta.get("year") or "",
                "ts": int(now),
            }

            if args.dry:
                log(f"[dry] {rel_key} -> status={'fallback' if is_fallback else 'ok'} title={meta.get('title')} tmdb={meta.get('tmdb_id')}")
                continue

            _dir_changed = False
            if need_nfo:
                xml_str = build_nfo_xml(meta, is_movie=is_movie)
                if not primary_nfo.exists():
                    atomic_write_text(primary_nfo, xml_str)
                    nfo_written += 1
                    total_with_nfo += 1
                    _dir_changed = True
                if extra_nfo is not None and not extra_nfo.exists():
                    atomic_write_text(extra_nfo, xml_str)
                    nfo_written += 1
                    _dir_changed = True

            if (not is_movie) and meta.get("title"):
                _ep_add2 = ensure_episode_nfos_for_series(
                    entry, meta["title"], default_season=(season_of(nm) or 1), dry=args.dry
                )
                ep_nfo_written += _ep_add2
                if _ep_add2 > 0:
                    _dir_changed = True

            if need_poster and meta.get("poster_path"):
                if download_image(meta["poster_path"], poster_f, size="w780"):
                    img_written += 1
                    _dir_changed = True
            if need_fanart and meta.get("backdrop_path"):
                if download_image(meta["backdrop_path"], fanart_f, size="w1280"):
                    img_written += 1
                    _dir_changed = True
            if _dir_changed:
                changed_dirs.add(rel_key)

    # 处理合集目录（4K电影修复合集、蜡笔小新剧场版合集、资源合集系列）
    for cdir in collection_dirs:
        if time.monotonic() >= deadline:
            break
        cn, ci = process_collection_dir(cdir, api_key, api_base, tmdb_helper, tmdb_cache, deadline, dry=args.dry)
        col_nfo_written += cn
        img_written += ci
        if (cn + ci) > 0:
            changed_dirs.add(f"电影/{cdir.name}")

    orphan_nfo_gc = gc_orphan_nfos(STRM_DIR, dry=args.dry)
    tmdb_helper.save()
    # 仅真实新增/更新 NFO 或海报才推进 content_changed_at，避免纯孤儿清理触发爆米花 11,600+ 全库重扫
    had_fs_change = (nfo_written + ep_nfo_written + col_nfo_written + img_written) > 0
    prev_changed_at = int(st.get("content_changed_at") or 0)
    now_done = int(time.time())
    if had_fs_change or not prev_changed_at:
        st["content_changed_at"] = now_done
    else:
        st["content_changed_at"] = prev_changed_at
    rcd = st.get("recent_changed_dirs") if isinstance(st.get("recent_changed_dirs"), dict) else {}
    for _d in changed_dirs:
        rcd[_d] = now_done
    st["recent_changed_dirs"] = {k: v for k, v in rcd.items() if (now_done - int(v or 0)) < 7 * 86400}
    cur_meta_sig = json.dumps({"dirs": dirs_st, "tmdb_cache": tmdb_cache}, sort_keys=True, ensure_ascii=False)
    st["stats"] = {
        "updated_at": int(time.time()),
        "total_dirs": total_dirs,
        "dirs_with_nfo": total_with_nfo,
        "last_nfo_written": nfo_written,
        "last_ep_nfo_written": ep_nfo_written,
        "last_col_nfo_written": col_nfo_written,
        "last_img_written": img_written,
    }
    if not args.dry and (had_fs_change or cur_meta_sig != prev_meta_sig or not os.path.exists(STATE_FILE)):
        atomic_write_json(STATE_FILE, st)
    log(
        "nfo_sidecar v2 完成: 目录覆盖=%d/%d | 新增目录NFO=%d | 新增裸集分集NFO=%d | 新增合集NFO=%d | 新增海报/背景=%d | 清理孤儿NFO=%d%s"
        % (total_with_nfo, total_dirs, nfo_written, ep_nfo_written, col_nfo_written, img_written, orphan_nfo_gc, " [dry]" if args.dry else "")
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
