#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ft_naming.py — 剧集集号解析、片名防重键、网易爆米花目录清洗与科学画质评估。

由 `lib.ft_common` 拆出的纯命名/画质领域模块（无网络/文件写副作用），
`lib.ft_common` 保持 100% 向后兼容重导出。
"""
import math
import os
import re
import sqlite3
import urllib.parse

VIDEO_EXTS = (
    ".mkv", ".mp4", ".iso", ".ts", ".m2ts", ".mov", ".avi",
    ".flv", ".wmv", ".rmvb", ".webm", ".mpg", ".mpeg", ".m4v",
)
SUB_EXTS = (".srt", ".ass", ".ssa", ".sub", ".idx", ".vtt", ".sup")
# 统一使用 [.] 字符类（严禁 \. 避免 CASX PATCH 二次转义），(?i) 置于首字符兼容 Python 3.11 re.compile，总长 184 < 255 上限
DEFAULT_MEDIA_GUARD_PATTERN = (
    r"(?i)^(?!.*(?:扫码进群|防失联|公众号|在线文档地址|[-_.]temp[.]|_[0-9]{8}_[0-9]{6}))"
    r"(?!.*[-.](?:7z(?:[.][0-9]+)?|rar|zip|apk|exe|epub|pdf|mp3|flac|wav|m4a|aac|txt|nfo|jpe?g|png|webp|url|torrent)$).+"
)
NON_VIDEO_EXT_RE = re.compile(
    r"\.(?:7z(?:\.\d+)?|rar|zip|tar|gz|xz|apk|exe|dmg|pkg|pdf|epub|mobi|azw3|"
    r"mp3|flac|wav|m4a|ogg|aac|wma|jpg|jpeg|png|gif|webp|bmp|txt|nfo|html?|url|torrent)$",
    re.I,
)
_MEDIA_EXT_RE = re.compile(
    r"\.(strm|mkv|mp4|iso|ts|m2ts|avi|mov|flv|wmv|rmvb|webm|mpg|mpeg|m4v|cas)$",
    re.I,
)
_TS_DUP_RE = re.compile(r"_(\d{8}_\d{6})")
_CN_NUM = {
    "一": 1, "二": 2, "三": 3, "四": 4, "五": 5,
    "六": 6, "七": 7, "八": 8, "九": 9, "十": 10,
    "十一": 11, "十二": 12, "十三": 13, "十四": 14, "十五": 15,
}
_BAD_NUMS = {264, 265, 480, 576, 720, 1080, 1440, 2160, 4320}


def is_default_media_guard(pat):
    """判断 pattern 是否仅为系统默认媒体扩展名/广告守门正则（而非专有剧集筛选规则）。"""
    p = str(pat or "").strip()
    if not p:
        return True
    return (
        p == DEFAULT_MEDIA_GUARD_PATTERN
        or p.startswith("^(?!.*\\.(")
        or (p.startswith("(?i)^(?!.*(?:扫码进群") and "mp3|flac" in p)
    )


def is_junk_filename(name):
    """识别分卷压缩包、纯音频、电子书、引流广告假视频。"""
    n = os.path.basename(str(name or "")).strip()
    if not n:
        return False
    if re.search(r"\.(?:7z(?:\.\d+)?|rar|zip|apk|exe|epub|mobi|pdf|torrent)$", n, re.I):
        return True
    if re.search(r"扫码进群|防失联|关注公众号|引流|加微|免费领|资源群", n):
        return True
    return False


# ==============================================================================
# 1. 集号、季号与结构化占位替换（修复 SGZ.34.4K.iso 漏检与 10Bit/DDP5.1 篡改）
# ==============================================================================
_TECH_NUM_MASK_RE = re.compile(
    r"(?i)(?:(?<!\d)(?:19\d{2}|20\d{2})(?!\d)"
    r"|[HhXx]\.?26[45]"
    r"|(?:2160|1080|720|480|360)[pPiI]"
    r"|\d{2,3}\s*fps"
    r"|(?:8|10|12)\s*bit)"
)

_EXPLICIT_EP_PATTERNS = (
    re.compile(r"[Ss]\d{1,2}\s*[._-]?\s*[Ee]0*(\d{1,4})(?!\d)"),
    re.compile(r"(?:^|[^A-Za-z0-9])E(?:P)?\s*[._-]?\s*0*(\d{1,4})(?=[._\s\-\[\(\]\)】]|$)", re.I),
    re.compile(r"\bEpisode\s*[._-]?\s*0*(\d{1,4})\b", re.I),
    re.compile(r"第\s*0*(\d{1,4})\s*[集话回]"),
    re.compile(r"全\s*0*(\d{1,4})\s*集"),
)

_INVALID_YEAR_EP_RE = re.compile(
    r"(?:[Ss]\d{1,2}\s*[._-]?\s*[Ee]|(?<![A-Za-z0-9])E(?:P)?\s*[._-]?\s*|第\s*)0*(19\d{2}|20\d{2}|[2-9]\d{3})(?!\d)",
    re.I,
)


def _mask_non_episode_tokens(text: str) -> str:
    """Replace years, codecs (H.265/H264), resolutions, fps, bit-depth with safe placeholders."""
    def _repl(m: re.Match[str]) -> str:
        tok = m.group(0)
        # Keep resolution/codec/fps words as non-digit markers so lookaheads like (?=...2160p) still work!
        if re.fullmatch(r"(?:19\d{2}|20\d{2})", tok):
            return "YEAR"
        if re.fullmatch(r"(?i)[HhXx]\.?26[45]", tok):
            return "CODEC"
        return tok
    return _TECH_NUM_MASK_RE.sub(_repl, str(text or ""))


def is_valid_episode_number(ep: int | None, *, tmdb_total_ep: int | None = None, is_anime: bool = False) -> bool:
    """Reject non-positive, year-like (>= 1900), or wildly out-of-range episode numbers."""
    if ep is None or isinstance(ep, bool):
        return False
    try:
        v = int(ep)
    except (TypeError, ValueError):
        return False
    if v <= 0 or v >= 1900:
        return False
    if tmdb_total_ep is not None:
        try:
            tot = int(tmdb_total_ep)
            if tot > 0:
                ceiling = max(tot + 30, int(tot * 2.5), 100)
                if not is_anime:
                    ceiling = min(ceiling, max(tot + 60, 300))
                if v > ceiling:
                    return False
        except (TypeError, ValueError):
            pass
    return True


def has_invalid_episode_year_tag(filename: str) -> bool:
    """Return True if filename explicitly carries a year-like episode tag such as S01E2026."""
    s = os.path.basename(str(filename or ""))
    m = _INVALID_YEAR_EP_RE.search(s)
    if not m:
        return False
    try:
        return int(m.group(1)) >= 1900
    except ValueError:
        return False


def has_explicit_episode_tag(filename: str) -> bool:
    """Return True ONLY when filename contains an explicit, valid episode marker (SxxExx/Exx/EPxx/第N集/全N集)."""
    raw_base = os.path.basename(str(filename or "")).strip()
    if not raw_base or has_invalid_episode_year_tag(raw_base):
        return False
    base = _MEDIA_EXT_RE.sub("", raw_base).strip()
    if not base:
        return False
    for rx in _EXPLICIT_EP_PATTERNS:
        m = rx.search(base)
        if m:
            try:
                v = int(m.group(1))
            except ValueError:
                continue
            if is_valid_episode_number(v) and v not in _BAD_NUMS:
                return True
    return False


def ep_of(name):
    """全库唯一权威集号提取：
    1) 「第N集/话/回」最高优先（修复 S01E08.第9集 双标错位）；不含「期」（综艺交给 varietygate）。
    2) SxxExx / Episode / CE / EPxx。
    3) <前缀>.<集号>.<4K/2160p/HDR...>（修复 SGZ.34.4K.iso 漏识别，同时严防 H.265.4K / DDP5.1 误判）。
    4) 纯数字或行首集号。
    """
    if not name:
        return None
    raw_base = os.path.basename(str(name)).strip()
    if not raw_base or NON_VIDEO_EXT_RE.search(raw_base):
        return None
    base = _MEDIA_EXT_RE.sub("", raw_base).strip()
    if not base:
        return None
    base_clean = _TS_DUP_RE.sub("", base).strip()

    if re.fullmatch(r"\d{1,4}", base_clean):
        v = int(base_clean)
        if not is_valid_episode_number(v):
            return None
        return v

    # 1) 中文集号最优先
    m = re.search(r"第\s*0*(\d{1,4})\s*[集话回]", base_clean)
    if m:
        v = int(m.group(1))
        return v if is_valid_episode_number(v) else None

    # 2) SxxExx（严防 S01E2026 年份误判）
    m = re.search(r"[Ss]\d{1,2}\s*[._-]?\s*[Ee]0*(\d{1,4})(?!\d)", base_clean)
    if m:
        v = int(m.group(1))
        return v if is_valid_episode_number(v) else None

    # 3) CE / Episode / EP / E
    for pat in (
        r"\bCE0*(\d{1,4})\b",
        r"\bEpisode\s*[._-]?\s*0*(\d{1,4})\b",
        r"(?:^|[^A-Za-z0-9])EP\s*[._-]?\s*0*(\d{1,4})(?!\d)",
        r"(?:^|[._\s\-\[\(【\]\)】}])E0*(\d{1,4})(?=[._\s\-\[\(\]\)】]|$)",
    ):
        m = re.search(pat, base_clean, re.I)
        if m:
            v = int(m.group(1))
            if is_valid_episode_number(v) and v not in _BAD_NUMS:
                return v

    # 在进入裸数字匹配前，先剥离/屏蔽年份(19xx/20xx)、分辨率、帧率、位深、编码词
    # 彻底防止 `2026.2160p.WEB-DL.50fps.H.265.HDR.mp4` 等纯参数文件名被误认出集号
    tech_masked = _mask_non_episode_tokens(base_clean)

    # 4) 点/空/横线分隔后紧跟清晰度/编码词（如 SGZ.34.4K.iso, 167 4K.mkv, Show.08.2160p.mkv）
    #    严防 H.265.4K / x.264.4K / DDP5.1.4K / AAC2.0.4K / 2026.2160p 误命中
    m = re.search(
        r"(?<![HhXx]\.)(?:^|(?<!\d)\.|[_\s\-—–−\[\(【])0*(\d{1,3})"
        r"(?=[._\s\-\]\)】]+(?:4K|2160[pPiI]?|1080[pPiI]?|720[pPiI]?|UHD|HDR10?\+?|DV|DoVi|"
        r"杜比|高码|HQ|臻彩|WEB[-_]?DL|BluRay|REMUX|HEVC|AVC|60fps|50fps|60帧|10bit|8bit|国语|中字)(?=\b|_))",
        tech_masked,
        re.I,
    )
    if m:
        v = int(m.group(1))
        if is_valid_episode_number(v) and v < 1500 and v not in _BAD_NUMS:
            return v

    # 5) 行首裸数字（如 "01 the castle"、"13 4K"、"105_xxx"；先排除行首 4 位年份如 2026.xxx）
    if not re.match(r"^(?:19\d{2}|20\d{2})(?:\D|$)", base_clean):
        m = re.match(r"^0*(\d{1,3})(?=(?:[.\s_—–−-]+(?![0-9])|$))", tech_masked)
        if m:
            v = int(m.group(1))
            if is_valid_episode_number(v) and v < 1500 and v not in _BAD_NUMS:
                return v

    return None


def season_of(name, path=""):
    """提取季号；无明确季标返回 None。"""
    s = str(name or "")
    p = str(path or "")
    m = re.search(r"[Ss](\d{1,2})\s*[._-]?\s*[Ee]\d{1,4}", s)
    if m:
        return int(m.group(1))
    m = re.search(r"\bSeason[.\s_-]*(\d{1,2})\b", s, re.I)
    if m:
        return int(m.group(1))
    for target in (s, p):
        m = re.search(r"第\s*([一二三四五六七八九十\d]{1,3})\s*季", target)
        if m:
            v = m.group(1)
            if v.isdigit():
                return int(v)
            if v in _CN_NUM:
                return _CN_NUM[v]
        m2 = re.search(r"(?:^|/|[._\s\-\[\(])S(\d{1,2})(?:/|[._\s\-\]\)]|$)", target, re.I)
        if m2:
            return int(m2.group(1))
        m3 = re.search(r"([ⅡⅢⅣⅤⅥⅦⅧⅨⅩ])(?=$|[\s\]）)】」》.,_/+-])", target)
        if m3:
            return {"Ⅱ": 2, "Ⅲ": 3, "Ⅳ": 4, "Ⅴ": 5, "Ⅵ": 6, "Ⅶ": 7, "Ⅷ": 8, "Ⅸ": 9, "Ⅹ": 10}[m3.group(1)]
    return None


def _replace_ep_in_leaf(leaf_name, new_ep_int, min_width=1):
    """仅在单个文件名（非完整 URL）内部精准替换集号槽位，绝不触碰 10Bit / DDP5.1 / H265 / 年份。"""
    ext_m = re.search(r"(\.[A-Za-z0-9]{2,5})$", leaf_name)
    ext = ext_m.group(1) if ext_m else ""
    stem = leaf_name[:-len(ext)] if ext else leaf_name

    def _fmt(old_digits):
        w = max(min_width, len(old_digits) if (old_digits.startswith("0") and len(old_digits) > 1) else 0)
        return str(int(new_ep_int)).zfill(w) if w > 1 else str(int(new_ep_int))

    # 按 ep_of 严格同序定位唯一集号捕获组
    rules = [
        (r"(第\s*)(\d{1,4})(\s*[集话回])", False),
        (r"([Ss]\d{1,2}\s*[._-]?\s*[Ee])(\d{1,4})(?!\d)", True),
        (r"(\b(?:Episode|CE)\s*[._-]?\s*)(\d{1,4})(\b)", False),
        (r"((?:^|[^A-Za-z0-9])EP\s*[._-]?\s*)(\d{1,4})(?!\d)", False),
        (r"((?:^|[._\s\-\[\(【\]\)】}])E)(\d{1,4})(?=[._\s\-\[\(\]\)】]|$)", True),
        (
            r"((?<![HhXx]\.)(?:^|(?<!\d)\.|[_\s\-—–−\[\(【]))(0*\d{1,3})"
            r"(?=[._\s\-\]\)】]+(?:4K|2160[pPiI]?|1080[pPiI]?|720[pPiI]?|UHD|HDR10?\+?|DV|DoVi|"
            r"杜比|高码|HQ|臻彩|WEB[-_]?DL|BluRay|REMUX|HEVC|AVC|60fps|60帧|10bit|国语|中字)(?=\b|_))",
            False,
        ),
        (r"(^)(0*\d{1,4})($)", False),
        (r"(^)(0*\d{1,3})(?=[.\s_—–−-]+(?![0-9]))", False),
    ]
    for pat, force_pad2 in rules:
        m = re.search(pat, stem, re.I)
        if not m:
            continue
        old_d = m.group(2)
        val = int(old_d)
        if pat.startswith("(^)(0*\\d{1,4})") and 1900 <= val <= 2035:
            continue
        if val in _BAD_NUMS and "[Ee]" not in pat and "第" not in pat and "EP" not in pat:
            continue
        w = max(
            min_width,
            len(old_d) if (force_pad2 or (old_d.startswith("0") and len(old_d) > 1)) else 0,
        )
        rep_d = str(int(new_ep_int)).zfill(w) if w > 1 else str(int(new_ep_int))
        suffix = m.group(3) if m.lastindex and m.lastindex >= 3 else ""
        new_stem = stem[:m.start()] + m.group(1) + rep_d + suffix + stem[m.end():]
        # 同步更新同文件名中携带相同旧集号的 SxxExx / 第N集 孪生令牌（如 S02E03.第03集 -> S02E04.第04集）
        if "第" in pat:
            m_sxx = re.search(r"([Ss]\d{1,2}\s*[._-]?\s*[Ee])(\d{1,4})(?!\d)", new_stem)
            if m_sxx and int(m_sxx.group(2)) == val:
                w2 = max(2, len(m_sxx.group(2)))
                rep2 = str(int(new_ep_int)).zfill(w2)
                new_stem = new_stem[:m_sxx.start()] + m_sxx.group(1) + rep2 + new_stem[m_sxx.end():]
        elif "[Ee]" in pat:
            m_zh = re.search(r"(第\s*)(\d{1,4})(\s*[集话回])", new_stem)
            if m_zh and int(m_zh.group(2)) == val:
                w2 = len(m_zh.group(2)) if (m_zh.group(2).startswith("0") and len(m_zh.group(2)) > 1) else 0
                rep2 = str(int(new_ep_int)).zfill(w2) if w2 > 1 else str(int(new_ep_int))
                new_stem = new_stem[:m_zh.start()] + m_zh.group(1) + rep2 + m_zh.group(3) + new_stem[m_zh.end():]
        return new_stem + ext

    return None


def replace_ep_token(text, old_ep_str, new_ep_int):
    """安全替换模板文件名或 STRM URL 中的集号（兼容百分号编码 URL，彻底修复 replace_last 10Bit/DDP5.1 炸弹）。"""
    s = str(text or "").strip()
    if not s:
        return s
    min_w = len(str(old_ep_str)) if (str(old_ep_str).startswith("0") and len(str(old_ep_str)) > 1) else 1
    if s.startswith(("http://", "https://")):
        prefix, sep, leaf_enc = s.rpartition("/")
        if not sep:
            return s
        leaf_dec = urllib.parse.unquote(leaf_enc)
        new_leaf = _replace_ep_in_leaf(leaf_dec, new_ep_int, min_width=min_w)
        if not new_leaf:
            return s
        return prefix + "/" + urllib.parse.quote(new_leaf, safe="")
    new_name = _replace_ep_in_leaf(s, new_ep_int, min_width=min_w)
    return new_name if new_name else s


# ==============================================================================
# 2. 名称清洗与防重键（适配网易爆米花刮削与跨目录对齐）
# ==============================================================================
def core_name(s):
    """剧名核心归一化：去掉【前缀】/年份/更新进度/季集标/清晰度标签，用于精确识别同一 IP。"""
    s = (s or "").replace("\u200e", "").replace("\u200f", "").strip()
    # 常见防和谐形近字/谐音归一（如 宔珠 -> 宝珠、疾S追杀 -> 疾速追杀）
    # 中置罗马数字（如 系列Ⅱ副标题 -> 系列2副标题）归一为阿拉伯数字；末尾罗马季号交由 _edition_tags 提取为 #s2
    s = s.replace("宔", "宝")
    _ROMAN_MID = {
        "Ⅰ": "1", "Ⅱ": "2", "Ⅲ": "3", "Ⅳ": "4", "Ⅴ": "5",
        "Ⅵ": "6", "Ⅶ": "7", "Ⅷ": "8", "Ⅸ": "9", "Ⅹ": "10",
        "ⅰ": "1", "ⅱ": "2", "ⅲ": "3", "ⅳ": "4", "ⅴ": "5",
        "ⅵ": "6", "ⅶ": "7", "ⅷ": "8", "ⅸ": "9", "ⅹ": "10",
    }
    s = re.sub(r"([Ⅰ-Ⅹⅰ-ⅹ])(?=[\s:：·\-—]*[一-龥A-Za-z])", lambda m: _ROMAN_MID[m.group(1)], s)
    s = re.sub(r"疾S追杀", "疾速追杀", s, flags=re.I)
    s = re.sub(r"^(?:名称|片名|剧名|资源名称)[：:\s]+", "", s)
    s = re.sub(r"^br139[-_]", "", s, flags=re.I)
    for _ in range(4):
        s2 = re.sub(r"^(?:[\s🗄📺🎬🎞️🔥✨👉•·\-–—]+|【[^】]{1,24}】\s*|\[[^\]]{1,24}\]\s*)", "", s)
        if s2 == s:
            break
        s = s2
    s = re.sub(r"\{tmdb(?:id)?-\d+\}", " ", s, flags=re.I)
    # 剥离中间或末尾的题材/画质/国别方括号标签（如 [美国 武术 动作]、【搬运】）
    s = re.sub(r"\[[^\]]{1,30}\]|【[^】]{1,30}】", " ", s)
    s = re.sub(r"[《》]", " ", s)
    s = re.sub(r"[（(]\s*(?:19|20)\d{2}\s*[)）]", " ", s)
    # 剥离纯括号英文副标题（如 剑来 (Jian Lai)）及 动画版/真人版/TV版 括号后缀
    s = re.sub(r"[（(]\s*[A-Za-z][A-Za-z0-9\s:'\-&,.!?]{2,}\s*[)）]", " ", s)
    s = re.sub(r"[（(]\s*(?:动画版?|真人版?|TV版|重制版|重置版|未删减版?)\s*[)）]", " ", s, flags=re.I)
    s = re.sub(r"[\s·・\-_]+(?:动画版|真人版|TV版)(?=$|[\s·・\-_])", " ", s, flags=re.I)
    s = re.split(
        r"(更新至|更至|更新\d|首更|点映|已完结|完结|集全|全集|\b\d{1,3}\s*全(?![一-龥A-Za-z0-9])|全\s*\d+\s*[集话部季]|"
        r"第\s*[\d一二三四五六七八九十]+(?:\s*[-~至]\s*[\d一二三四五六七八九十]+)?\s*[集话期季部]|"
        r"Season\s*\d+|S\d{1,2}\s*E\d{1,4}|\bS\d{1,2}\b|\bE\d{1,4}\s*[-~]\s*E?\d{1,4}\b|\bEP?\d{1,4}\b|"
        r"4K|8K|2160[pP]?|1080[pP]?|720[pP]?|UHD|高码率?|HQ|臻彩|帧享|杜比|HDR|DV|WEB-?DL|REMUX|BluRay|蓝光|原盘|单集\s*[\d.]+)",
        s,
        flags=re.I,
    )[0]
    s = re.sub(r"\b(?:19|20)\d{2}\b", " ", s)
    s = re.sub(r"[\s\-—_·]+\d{1,3}\s*$", "", s)
    # 中文主标题（≥2字）后紧跟空格+纯英文副标题时取中文主标题（如 宝珠 Taming the Husband -> 宝珠）
    s = re.sub(r"^([一-龥][一-龥0-9·]{1,})\s+[A-Za-z][A-Za-z0-9\s:'\-&,.!?]{2,}$", r"\1", s.strip())
    s = re.sub(r"[^一-龥A-Za-z0-9]+", "", s)
    return s.lower().strip()


def series_key(dirname):
    return core_name(dirname)


def _edition_tags(raw):
    """提取季号/分篇/剧场版/特别篇标签（供 edition_key 与 tmdb_dedup_key 共用）。"""
    raw = str(raw or "")
    tags = []
    sn = season_of(raw)
    if sn and sn > 1:
        tags.append(f"s{sn}")
    pm = (
        re.search(r"(?:第\s*[一二三四五六七八九十\d]{1,3}\s*[季部篇卷]|Season\s*\d{1,2})\s*([上下中])(?![一-龥])", raw, re.I)
        or re.search(r"[\[（(【]\s*([上下中])\s*[\]）)】]", raw)
        or re.search(r"(前篇|后篇|上篇|下篇|上部|下部|终章\s*[上下]|终章|\bpart\s*[12]\b)", raw, re.I)
    )
    if pm:
        tags.append(re.sub(r"\s+", "", pm.group(1)).lower())
    if re.search(r"剧场版|电影版|大电影", raw):
        tags.append("movie_ed")
    elif __import__("lib.ft_dedup_policy", fromlist=["is_protected_chapter"]).is_protected_chapter(raw):
        tags.append("sp")
    return tags


def edition_key(s):
    """细粒度防重键：在 core_name 基础上保留「季号」「上/中/下半季/篇」与「剧场版/特别篇」，
    既防止 3 字短名子串误杀《完美世界剧场版》或将《第四季 上/下》误合并，又防止同季重复建任务。"""
    cn = core_name(s)
    if not cn:
        return ""
    tags = _edition_tags(s)
    return cn + ("#" + "+".join(tags) if tags else "")


_TMDB_TAG_RE = re.compile(r"[{\[]\s*tmdb[-:=\s]*(\d{1,10})\s*[}\]]", re.I)


def extract_tmdb_id(text):
    """从目录名/任务名/路径提取 `{tmdb-xxxx}` 数字 ID，未命中返回 None。"""
    m = _TMDB_TAG_RE.search(str(text or ""))
    return m.group(1) if m else None


def _norm_tmdb_mtype(media_type="", path_hint=""):
    mt = str(media_type or "").strip().lower()
    ph = str(path_hint or "")
    if mt in ("movie", "film", "电影") or "/电影/" in ph or ph.endswith("/电影"):
        return "movie"
    return "tv"


def tmdb_dedup_key(tmdb_id, media_type="", raw_title=""):
    """基于 TMDB ID 的主键防重标识（跨异体字/中英别名防重复建单，同时保留季号/剧场版区分）。"""
    if tmdb_id is None:
        return ""
    tid = re.sub(r"\D+", "", str(tmdb_id))
    if not tid:
        return ""
    mtype = _norm_tmdb_mtype(media_type, raw_title)
    tags = _edition_tags(raw_title) if mtype != "movie" else []
    return f"tmdb:{mtype}:{tid}" + ("#" + "+".join(tags) if tags else "")


def build_known_tmdb_keys(tasks=None, strm_dir=None, db_path=None):
    """从在库任务、本地 STRM 目录及可选云端缓存构建 `tmdb_dedup_key -> 已有条目标签` 索引。"""
    known = {}
    for t in (tasks or []):
        if not isinstance(t, dict):
            continue
        sp = str(t.get("savepath") or "")
        tn = str(t.get("taskname") or "")
        leaf = sp.rstrip("/").rsplit("/", 1)[-1]
        tid = t.get("tmdb_id") or extract_tmdb_id(leaf) or extract_tmdb_id(tn) or extract_tmdb_id(sp)
        if not tid:
            continue
        tk = tmdb_dedup_key(tid, media_type="", raw_title=f"{sp} {tn}")
        if tk:
            known.setdefault(tk, leaf or tn or f"task#{t.get('id')}")
    if strm_dir and os.path.isdir(strm_dir):
        try:
            for cat in os.listdir(strm_dir):
                cp = os.path.join(strm_dir, cat)
                if not os.path.isdir(cp):
                    continue
                for d in os.listdir(cp):
                    tid = extract_tmdb_id(d)
                    if not tid:
                        continue
                    tk = tmdb_dedup_key(tid, media_type=cat, raw_title=f"/{cat}/{d}")
                    if tk:
                        known.setdefault(tk, f"{cat}/{d}")
        except OSError:
            pass
    if db_path and os.path.exists(db_path):
        try:
            con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5)
            for (fp,) in con.execute(
                "SELECT full_path FROM drive_account_lsdir_cache WHERE is_dir=1 AND full_path LIKE '/家庭影院/%{tmdb-%'"
            ):
                leaf = str(fp or "").rstrip("/").rsplit("/", 1)[-1]
                tid = extract_tmdb_id(leaf)
                if tid:
                    tk = tmdb_dedup_key(tid, media_type="", raw_title=fp)
                    if tk:
                        known.setdefault(tk, str(fp))
            con.close()
        except Exception:
            pass
    return known


def clean_media_dirname(raw_title, year=None):
    """将网盘分享脏标题清洗为网易爆米花秒识别的『片名 (年份)』或『片名 第N季 (年份)』。"""
    s = (raw_title or "").replace("\u200e", "").replace("\u200f", "").strip()
    s = re.sub(r"https?://\S+", "", s)
    s = re.sub(r"^(?:名称|片名|剧名|标题)[：:\s]+", "", s)
    for _ in range(4):
        s2 = re.sub(r"^(?:[\s🗄📺🎬🎞️🔥✨👉•·\-–—]+|【[^】]{1,20}】\s*|\[[^\]]{1,20}\]\s*)", "", s)
        if s2 == s:
            break
        s = s2
    if year is None:
        ym = re.search(r"[（(]\s*((?:19|20)\d{2})\s*[)）]", s) or re.search(r"\b(20[12]\d|19\d{2})\b", s)
        if ym:
            year = int(ym.group(1))
    sn = season_of(s)
    s = re.sub(r"[《》“”‘’]", " ", s)
    s = re.sub(r"[（(]\s*(?:19|20)\d{2}\s*[)）]", " ", s)
    s = re.sub(r"[（(]\s*(?:1080[pP]?|2160[pP]?|4K|720[pP]?)\s*[)）]", " ", s, flags=re.I)
    s = re.sub(r"\s*\[[^\]]{4,}\]", " ", s)
    s = re.split(
        r"(更新至|更至|更新\d|首更|点映|已完结|完结|集全|全集|全\s*\d+\s*集|"
        r"\bE\d{1,4}\s*[-~]\s*E?\d{1,4}\b|S\d{1,2}E\d{1,4}|"
        r"4K|8K|2160[pP]?|1080[pP]?|720[pP]?|UHD|高码率?|HQ|臻彩|帧享|杜比|HDR10?\+?|DV|"
        r"WEB-?DL|REMUX|BluRay|蓝光|原盘|单集\s*[\d.]+\s*[GM]B?|共\s*[\d.]+\s*[GT]B?|"
        r"[〔\[【(]\s*\d+(?:\.\d+)?\s*[GgTt][Bb]?\s*[〕\]】)]|"
        r"(?:^|\s)\d+(?:\.\d+)?\s*[GgTt][Bb]?(?:\s|$))",
        s,
        flags=re.I,
    )[0]
    s = re.sub(r"\b(?:19|20)\d{2}\b", " ", s)
    s = re.sub(r'[\\/:*?"<>|\x00-\x1f\U0001F300-\U0001FAFF\u2600-\u27BF\uFE0F]', " ", s)
    s = re.sub(r"\s+0\d(?:\s|$)", " ", s)
    s = re.sub(r"[\s\-—_·:：,，\[【(（〔{]+$", "", s)
    s = re.sub(r"\s+", " ", s).strip(" ._-")
    if not s:
        s = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", (raw_title or "").strip())[:50]
    if sn and sn > 1 and not re.search(r"第\s*[一二三四五六七八九十\d]+\s*季|Season\s*\d+|\bS\d{1,2}\b", s, re.I):
        s = f"{s} 第{sn}季"
    if year and 1950 <= int(year) <= 2035 and f"({year})" not in s and f"（{year}）" not in s:
        s = f"{s} ({year})"
    return s[:72].strip()


def format_filmly_dirname(raw_title, year=None, tmdb_id=None):
    """生成网易爆米花零分裂标准目录名：『片名 (年份) {tmdb-xxxx}』（无 tmdb_id 时退化为『片名 (年份)』）。"""
    raw_s = str(raw_title or "")
    if not tmdb_id:
        m_tid = re.search(r"\{tmdb(?:id)?-(\d+)\}", raw_s, re.I)
        if m_tid:
            tmdb_id = int(m_tid.group(1))
    cleaned_input = re.sub(r"\{tmdb(?:id)?-\d+\}", " ", raw_s, flags=re.I).strip()
    base = clean_media_dirname(cleaned_input, year=year)
    if tmdb_id and int(tmdb_id) > 0:
        return f"{base} {{tmdb-{int(tmdb_id)}}}"
    return base


def resolve_media_category(tmdb_meta=None, title="", note="", preview_videos=1, default="电视剧"):
    """统一影视目录分类决策：优先信任 TMDB media_type 与 Animation genre(16)，杜绝动漫误落电视剧。"""
    raw = f"{title or ''} {note or ''}"
    meta = tmdb_meta if isinstance(tmdb_meta, dict) else {}
    mtype = str(meta.get("media_type") or "").lower()
    gids = {int(g) for g in (meta.get("genre_ids") or []) if str(g).isdigit()}
    if mtype == "movie":
        return "电影"
    if 16 in gids:
        return "动漫"
    if re.search(r"动漫|动画|国漫|日漫|番剧|新番", raw) and int(preview_videos or 0) > 1:
        return "动漫"
    if mtype == "tv":
        return "动漫" if re.search(r"动画|动漫|番", raw) else "电视剧"
    if int(preview_videos or 0) == 1 and not re.search(r"第\d+[集季]|更新至|S\d{1,2}E\d{1,3}", raw, re.I):
        return "电影"
    return default


# ==============================================================================
# 3. 科学画质评估引擎（废除 .mkv > .iso 倒挂，修复低码 DV > 蓝光 REMUX/高码 HDR）
# ==============================================================================
def res_tier_of(name):
    s = (name or "").lower()
    if re.search(r"4320|8k", s):
        return 5
    if re.search(r"2160|4k|uhd", s):
        return 4
    if re.search(r"1440|2k", s):
        return 3
    if re.search(r"1080|fhd", s):
        return 2
    if re.search(r"720|\bhd\b", s):
        return 1
    return 0


def fmt_tiebreak(name):
    """容器仅作最后平手微调，绝不压倒分辨率、源级或码率！.iso 与 .mp4 平级。"""
    n = (name or "").lower()
    if n.endswith(".mkv"):
        return 3
    if n.endswith((".iso", ".mp4", ".m2ts", ".mov")):
        return 2
    if n.endswith((".ts", ".webm", ".avi")):
        return 1
    return 0


def quality_rank(name, size=0, is_series=True):
    """返回可比较的科学画质元组（越大越优）：
    (有效分辨率档位, 介质源级, 码率分桶(1.35x对数阶), HDR动态范围, 非时间戳标志, 修正版标志, 精确字节数, 容器平手微调)
    """
    s = (name or "").lower()
    sz = int(size or 0)
    gb = sz / 1073741824.0

    # 1) 有效分辨率：不给无标签低码文件白送 maxres；仅当无标签文件单集>=2.8GB(剧)或>=12GB(影)才推断为 4K
    rt = res_tier_of(s)
    if rt == 0 and sz > 0:
        if (is_series and gb >= 2.8) or ((not is_series) and gb >= 12.0):
            rt = 4
        elif (is_series and gb >= 0.75) or ((not is_series) and gb >= 3.0):
            rt = 2

    # 2) 介质源级：原盘/REMUX(4) > 蓝光压制(3) > 高码流媒体/60帧/大体积(2) > 普通流媒体(1)
    if re.search(r"remux|原盘|bdmv|uhd[.\s_-]*blu-?ray", s):
        src = 4
    elif re.search(r"bluray|blu-ray|blu‐ray|蓝光", s):
        src = 3
    elif (
        re.search(r"臻彩|帧享|高码|hq\b|imax|edr|60fps|60帧|50fps", s)
        or (is_series and gb >= 3.5)
        or ((not is_series) and gb >= 15.0)
    ):
        src = 2
    else:
        src = 1

    # 3) 码率/体积对数分桶（以 1.35 倍为一阶：体积高出 >=35% 即跨阶胜出，防 13G 流媒体 DV 击败 22G 高码 HDR）
    br_bucket = int(math.log(max(sz, 1048576), 1.35)) if sz > 0 else 0

    # 4) 同码率阶内比动态范围：DV+HDR双层(3) > DV/HDR10+(2) > HDR(1) > SDR(0)
    has_dv = bool(re.search(r"\bdv\b|dolby\s*vision|dovi|杜比视界", s))
    has_hdr10p = bool(re.search(r"hdr10\+|hdr10p", s))
    has_hdr = bool(re.search(r"hdr", s))
    if has_dv and has_hdr:
        hdr = 3
    elif has_dv or has_hdr10p:
        hdr = 2
    elif has_hdr:
        hdr = 1
    else:
        hdr = 0

    clean_no_ts = 0 if _TS_DUP_RE.search(name or "") else 1
    ver_v2 = 1 if re.search(r"(?:^|[._\-\[])v2(?:[._\-\]]|$)|proper|repack|修正", s) else 0
    return (rt, src, br_bucket, hdr, clean_no_ts, ver_v2, sz, fmt_tiebreak(name))


def qscore(name, size=0):
    """适配网易爆米花原生硬解优势的整数评分模型：4K 蓝光 .iso 原盘 / UHD DV REMUX 最高权重。"""
    s = (name or "").lower()
    sz = int(size or 0)
    gb = sz / 1073741824.0
    sc = 0
    rt = res_tier_of(s)
    if rt == 0 and gb >= 18.0:
        rt = 4
    sc += {5: 58, 4: 42, 3: 30, 2: 20, 1: 10, 0: 0}[rt]
    is_iso = bool(re.search(r"\.iso(?:\b|$)|原盘|bdmv", s))
    if re.search(r"remux|原盘|bdmv|uhd[.\s_-]*blu-?ray", s) or (is_iso and gb >= 20.0):
        sc += 20 if is_iso else 18
    elif re.search(r"bluray|blu-ray|蓝光", s) or (is_iso and rt >= 4):
        sc += 14
    elif re.search(r"臻彩|帧享|高码|hq\b|imax", s):
        sc += 9
    if re.search(r"\bdv\b|dolby\s*vision|dovi|杜比视界", s):
        sc += 6
    if re.search(r"hdr", s):
        sc += 5
    if re.search(r"truehd|atmos|dts-?hd", s):
        sc += 4
    if re.search(r"60fps|60帧", s):
        sc += 3
    if re.search(r"h\.?265|x265|hevc|10bit", s):
        sc += 2
    if gb >= 35.0:
        sc += 6
    elif gb >= 20.0:
        sc += 4
    return sc


def is_4k_source(text, avg_ep_bytes=0, is_series=True):
    if res_tier_of(text) >= 4:
        return True
    gb = (avg_ep_bytes or 0) / 1073741824.0
    return (gb >= 2.2) if is_series else (gb >= 9.0)

