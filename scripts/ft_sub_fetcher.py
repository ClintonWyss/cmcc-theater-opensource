#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ft_sub_fetcher.py — 外挂中文字幕 (.zh.srt / .zh.ass) 自动补全引擎 (2026-11-21)

专为「OpenList WebDAV + 网易爆米花 (Filmly)」设计：
- 复用 `_fill/nfo_sidecar_state.json` 已沉淀的 `imdb_id` 与 `original_language`，自动跳过华语原声剧/国漫；
- 对外语电影与剧集（缺同名外挂字幕且非内嵌硬字）通过 OpenSubtitles REST (免 Key) 精准检索：
  优先级：中英双语 (`zhe`) → 简体中文 (`chi`) → 繁体中文 (`zht`)；
- 结合片源特征词（WEB-DL / BluRay / REMUX / ATVP / NF / AMZN / DSNP / 压制组）打分择优；
- 自动解压 `.gz`、智能识别编码（UTF-8 / UTF-16 / GB18030 / Big5）并统一转为纯净 UTF-8；
- 严格校验字幕语法（`-->` / `[Events]`）及真实汉字占比（严防冒牌英字污染），原子写入 `<stem>.zh.<ext>`；
- 7 天负缓存避免反复请求暂无字幕的新片，独立脚本锁不争抢全局 `writer.lock`。

用法：
  python3 scripts/ft_sub_fetcher.py [--budget 90] [--limit 25] [--dry]
"""
import argparse
import fcntl
import gzip
import json
import math
import os
import pathlib
import re
import sys
import time
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from lib.ft_common import PROJ, STRM_DIR, atomic_write_json, ep_of, season_of
from lib.ft_safety import SharedLockBusy, acquire_shared_lock, shared_lock_path

NFO_STATE_FILE = os.path.join(PROJ, "_fill", "nfo_sidecar_state.json")
STATE_FILE = os.path.join(PROJ, "_fill", "sub_fetcher_state.json")
LOG_FILE = os.path.join(PROJ, "_fill", "sub_fetcher.log")
LOCK_FILE = shared_lock_path("ft_sub_fetcher.self.lock", create=False)

CHINESE_LANGS = frozenset({"zh", "cn", "zh-cn", "zh-tw", "zh-hk", "yue", "wuu", "cmn"})
HARD_ZH_SUB_RE = re.compile(r"内嵌简中|内嵌中字|内嵌字幕|硬字幕|中英硬字|简繁特效字幕|简繁双语特效字幕")
SUB_EXTS = (".srt", ".ass", ".ssa", ".vtt")
TEXT_SUB_FORMATS = frozenset({"srt", "ass", "ssa"})
RELEASE_TOKENS_RE = re.compile(
    r"\b(WEB[-.]?DL|WEBRip|BluRay|BDRip|REMUX|HDTV|ATVP|NF|AMZN|DSNP|HMAX|HULU|HMV|CR|BGlobal|2160p|1080p|H\.?265|x265|H\.?264|x264)\b",
    re.I,
)
HANZI_RE = re.compile(r"[\u4e00-\u9fff]")
OS_USER_AGENT = "VLSub 0.10.2"
NOT_FOUND_TTL = 7 * 86400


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


def is_chinese_original(lang):
    return str(lang or "").strip().lower() in CHINESE_LANGS


def has_local_subtitle(strm_path):
    """检查同目录下是否已存在任意同名外挂字幕。"""
    p = pathlib.Path(strm_path)
    stem = p.stem
    parent = p.parent
    try:
        for entry in parent.iterdir():
            if not entry.is_file():
                continue
            nm = entry.name
            low = nm.lower()
            if not low.endswith(SUB_EXTS):
                continue
            if nm.startswith(stem + ".") or entry.stem == stem:
                return True
    except OSError:
        pass
    return False


def _release_tokens(text):
    return {m.group(1).lower().replace(".", "").replace("-", "") for m in RELEASE_TOKENS_RE.finditer(str(text or ""))}


def score_candidate(cand, video_stem, lang_code):
    """对 OpenSubtitles 候选字幕打分，优先匹配同片源类型 + 双语/简中 + 高下载量。"""
    fmt = str(cand.get("SubFormat") or "").strip().lower()
    if fmt not in TEXT_SUB_FORMATS:
        return -1e9
    dl_url = str(cand.get("SubDownloadLink") or "").strip()
    if not dl_url:
        return -1e9

    score = 0.0
    sub_name = str(cand.get("SubFileName") or "")
    # 1. 语言偏好：zhe(双语) > chi(简中) > zht(繁中)
    if lang_code == "zhe" or re.search(r"chs[&+._-]?eng|双语|bilingual", sub_name, re.I):
        score += 35.0
    elif lang_code == "chi" or re.search(r"\b(chs|sc|gb|zh-cn)\b|简", sub_name, re.I):
        score += 24.0
    else:
        score += 12.0

    # 2. 格式偏好：ass/srt 均佳，srt 兼容性最高
    score += 4.0 if fmt == "srt" else 2.0

    # 3. 片源特征词匹配（大幅提升时间轴精准同步率）
    v_toks = _release_tokens(video_stem)
    s_toks = _release_tokens(sub_name + " " + str(cand.get("MovieReleaseName") or ""))
    overlap = v_toks & s_toks
    score += len(overlap) * 14.0

    # 4. 下载量与评分（对数平滑，防止老旧垃圾高下载碾压同源匹配）
    try:
        dl_cnt = max(0, int(cand.get("SubDownloadsCnt") or 0))
    except (TypeError, ValueError):
        dl_cnt = 0
    score += min(18.0, math.log1p(dl_cnt) * 2.0)

    # 5. 听障/机翻降权
    if str(cand.get("SubHearingImpaired") or "0") == "1":
        score -= 5.0
    if str(cand.get("SubAutoTranslation") or "0") == "1":
        score -= 12.0
    if str(cand.get("SubBad") or "0") != "0":
        score -= 30.0
    return score


def decode_and_validate_subtitle(raw_bytes, fmt="srt"):
    """解压并自动检测编码转为纯净 UTF-8；校验字幕语法与真实中文汉字数量。"""
    if not raw_bytes:
        return None
    if raw_bytes[:2] == b"\x1f\x8b":
        try:
            raw_bytes = gzip.decompress(raw_bytes)
        except Exception:
            return None
    if len(raw_bytes) < 200 or len(raw_bytes) > 8 * 1024 * 1024:
        return None

    text = None
    # 检测 BOM 优先
    if raw_bytes.startswith((b"\xff\xfe", b"\xfe\xff")):
        encodings = ("utf-16", "utf-8-sig", "gb18030", "big5")
    else:
        encodings = ("utf-8-sig", "utf-8", "gb18030", "big5", "utf-16")
    for enc in encodings:
        try:
            cand = raw_bytes.decode(enc)
            if cand.count("\ufffd") <= 3:
                text = cand
                break
        except UnicodeDecodeError:
            continue
    if text is None:
        return None

    low_fmt = str(fmt or "srt").lower()
    if low_fmt in ("ass", "ssa"):
        if "[Events]" not in text and "Dialogue:" not in text:
            return None
    else:
        if "-->" not in text:
            return None

    # 必须包含真实中文字符（至少 15 个汉字），杜绝冒牌纯英文字幕
    if len(HANZI_RE.findall(text)) < 15:
        return None

    # 统一换行为 LF
    return text.replace("\r\n", "\n").replace("\r", "\n").lstrip("\ufeff")


def query_opensubtitles(imdb_id, is_movie=True, season=None, episode=None):
    """按 OpenSubtitles REST 字母序路径查询 zhe/chi/zht 候选，返回 [(lang, item), ...]。"""
    imdb_num = re.sub(r"\D+", "", str(imdb_id or ""))
    if not imdb_num:
        return []
    found = []
    for lang in ("zhe", "chi", "zht"):
        parts = []
        if not is_movie:
            if episode is not None:
                parts.append(f"episode-{int(episode)}")
            parts.append(f"imdbid-{imdb_num}")
            if season is not None:
                parts.append(f"season-{int(season)}")
        else:
            parts.append(f"imdbid-{imdb_num}")
        parts.append(f"sublanguageid-{lang}")
        # OpenSubtitles REST 严格要求 URL 段按字母升序
        parts.sort()
        url = "https://rest.opensubtitles.org/search/" + "/".join(parts)
        req = urllib.request.Request(url, headers={"X-User-Agent": OS_USER_AGENT, "User-Agent": "Mozilla/5.0"})
        try:
            with urllib.request.urlopen(req, timeout=12) as r:
                arr = json.loads(r.read(512 * 1024).decode("utf-8", "replace"))
            if isinstance(arr, list):
                for item in arr:
                    if isinstance(item, dict):
                        found.append((lang, item))
        except urllib.error.HTTPError as e:
            if e.code in (429, 503):
                raise
        except Exception:
            pass
        time.sleep(0.35)
        # 若已拿到足够优质的双语/简中结果，无需再查繁中
        if lang == "chi" and len(found) >= 3:
            break
    return found


def download_best_subtitle(cands, video_stem):
    ranked = sorted(
        [(score_candidate(item, video_stem, lang), lang, item) for lang, item in cands],
        key=lambda x: x[0],
        reverse=True,
    )
    for sc, lang, item in ranked[:4]:
        if sc < 0:
            break
        dl_url = str(item.get("SubDownloadLink") or "").strip()
        fmt = str(item.get("SubFormat") or "srt").strip().lower()
        try:
            req = urllib.request.Request(dl_url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=15) as r:
                raw = r.read(4 * 1024 * 1024)
        except Exception:
            continue
        txt = decode_and_validate_subtitle(raw, fmt=fmt)
        if txt:
            return {
                "text": txt,
                "fmt": fmt if fmt in TEXT_SUB_FORMATS else "srt",
                "lang": lang,
                "source_name": str(item.get("SubFileName") or ""),
                "score": round(sc, 1),
            }
    return None


def load_json_or(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default



_SUB_LANG_STRIP_RE = re.compile(r"(\.(?:zh|chs|cht|cn|sc|tc|en|eng|chi|und))?\.(?:srt|ass|ssa|vtt)$", re.I)


def gc_orphan_subs(strm_root=STRM_DIR, dry=False):
    """Remove orphaned subtitle files whose matching <stem>.strm no longer exists."""
    removed = 0
    root = pathlib.Path(strm_root)
    for cat in ("电影", "电视剧", "动漫"):
        cp = root / cat
        if not cp.is_dir():
            continue
        for dp, _dirs, files in os.walk(cp):
            strms = {f[:-5] for f in files if f.endswith(".strm")}
            for f in files:
                if os.path.splitext(f)[1].lower() not in SUB_EXTS:
                    continue
                base = _SUB_LANG_STRIP_RE.sub("", f)
                if base not in strms:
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
    parser.add_argument("--budget", type=int, default=90)
    parser.add_argument("--limit", type=int, default=25)
    parser.add_argument("--dry", action="store_true")
    args = parser.parse_args()

    lock_cm = acquire_shared_lock("ft_sub_fetcher.self.lock", timeout=0)
    try:
        lock_cm.__enter__()
    except (SharedLockBusy, OSError):
        log("另一 ft_sub_fetcher 实例正在运行，跳过")
        return 0

    try:
        return _run(args)
    finally:
        try:
            lock_cm.__exit__(None, None, None)
        except OSError:
            pass


def _run(args):
    nfo_st = load_json_or(NFO_STATE_FILE, {})
    dir_meta = nfo_st.get("dirs") or {}
    st = load_json_or(STATE_FILE, {"fetched": {}, "not_found": {}, "stats": {}})
    fetched = st.setdefault("fetched", {})
    not_found = st.setdefault("not_found", {})

    deadline = time.monotonic() + max(15, args.budget)
    now = time.time()

    # 收集待补字幕的外语正片（优先电影，其次近期新入库的外语剧集最新集）
    candidates = []
    for rel_dir, meta in dir_meta.items():
        if not isinstance(meta, dict) or meta.get("status") != "ok":
            continue
        imdb_id = str(meta.get("imdb_id") or "").strip()
        orig_lang = str(meta.get("original_language") or "").strip().lower()
        if not imdb_id or is_chinese_original(orig_lang):
            continue
        cat = rel_dir.split("/", 1)[0]
        is_movie = (cat == "电影") or (meta.get("media_type") == "movie")
        full_dir = pathlib.Path(STRM_DIR) / rel_dir
        if not full_dir.is_dir():
            continue
        dir_season = season_of(rel_dir) or 1
        strms = sorted(
            [x for x in full_dir.iterdir() if x.is_file() and x.name.endswith(".strm")],
            key=lambda x: x.stat().st_mtime,
            reverse=True,
        )
        # 剧集单轮最多排队最新 6 集，确保多部外语剧均衡覆盖
        for sf in (strms if is_movie else strms[:6]):
            rel_strm = f"{rel_dir}/{sf.name}"
            if HARD_ZH_SUB_RE.search(sf.name) or has_local_subtitle(sf):
                continue
            nf_ts = float(not_found.get(rel_strm) or 0)
            if now - nf_ts < NOT_FOUND_TTL:
                continue
            # 跳过未播占位短片
            try:
                if "_unaired_notice.mp4" in sf.read_text(encoding="utf-8", errors="ignore"):
                    continue
            except OSError:
                continue
            sn = None if is_movie else (season_of(sf.name) or dir_season)
            ep = None if is_movie else ep_of(sf.name)
            if (not is_movie) and (ep is None):
                continue
            candidates.append({
                "priority": 0 if is_movie else 1,
                "mtime": sf.stat().st_mtime,
                "rel_strm": rel_strm,
                "path": sf,
                "is_movie": is_movie,
                "imdb_id": imdb_id,
                "season": sn,
                "episode": ep,
                "lang": orig_lang,
            })

    candidates.sort(key=lambda x: (x["priority"], -x["mtime"]))

    done = 0
    hit_cnt = 0
    miss_cnt = 0
    rate_limited = False

    for c in candidates:
        if done >= args.limit or time.monotonic() >= deadline:
            break
        done += 1
        if args.dry:
            log(f"[dry] 待检索字幕: {c['rel_strm']} (imdb={c['imdb_id']} S={c['season']} E={c['episode']} lang={c['lang']})")
            continue
        try:
            os_cands = query_opensubtitles(c["imdb_id"], is_movie=c["is_movie"], season=c["season"], episode=c["episode"])
        except urllib.error.HTTPError as e:
            log(f"OpenSubtitles 限流 HTTP {e.code}，本轮提前结束等待下轮")
            rate_limited = True
            break

        best = download_best_subtitle(os_cands, c["path"].stem) if os_cands else None
        if best:
            dst = c["path"].with_name(f"{c['path'].stem}.zh.{best['fmt']}")
            tmp = str(dst) + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(best["text"])
            os.replace(tmp, str(dst))
            hit_cnt += 1
            fetched[c["rel_strm"]] = {
                "file": dst.name,
                "lang": best["lang"],
                "source": best["source_name"][:80],
                "score": best["score"],
                "ts": int(time.time()),
            }
            not_found.pop(c["rel_strm"], None)
            log(f"  ✅ 已补齐中字 [{best['lang']}|{best['score']}] {c['rel_strm']} -> {dst.name}")
        else:
            miss_cnt += 1
            not_found[c["rel_strm"]] = int(time.time())
        time.sleep(0.5)

    orphan_sub_gc = gc_orphan_subs(STRM_DIR, dry=args.dry)

    # 统计当前本地已存外挂字幕总数
    total_local_subs = 0
    for cat in ("电影", "电视剧", "动漫"):
        cp = pathlib.Path(STRM_DIR) / cat
        if cp.is_dir():
            for ext in SUB_EXTS:
                total_local_subs += sum(1 for _ in cp.rglob("*" + ext))

    had_fs_change = (hit_cnt + orphan_sub_gc) > 0
    prev_changed_at = int(st.get("content_changed_at") or 0)
    if had_fs_change or not prev_changed_at:
        st["content_changed_at"] = int(time.time())
    else:
        st["content_changed_at"] = prev_changed_at
    st["stats"] = {
        "updated_at": int(time.time()),
        "total_local_subs": total_local_subs,
        "pending_candidates": max(0, len(candidates) - done),
        "last_hit": hit_cnt,
        "last_miss": miss_cnt,
        "rate_limited": rate_limited,
    }
    if not args.dry and (had_fs_change or miss_cnt > 0 or not os.path.exists(STATE_FILE)):
        atomic_write_json(STATE_FILE, st)
    log(
        "sub_fetcher 完成: 候选=%d | 本轮检索=%d | 新增中字=%d | 暂无(7天冷却)=%d | 清理孤儿字幕=%d | 本地累计外挂字幕=%d%s"
        % (len(candidates), done, hit_cnt, miss_cnt, orphan_sub_gc, total_local_subs, " [dry]" if args.dry else "")
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
