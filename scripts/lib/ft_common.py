#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ft_common.py — 移动云盘家庭影院公共基础库统一门面 (Facade)

2026-12-03 模块化拆分：
- `lib.ft_naming`: 集号解析、片名/TMDB 防重键、目录清洗与画质评分
- `lib.ft_clients`: CasxClient / OpenListClient / CircuitBreaker139 / DeadShareCache / StandbySourceStore / 通知队列
- `lib.ft_tmdb`: TMDBHelper 与纪录片/综艺类型过滤

本文件保留全部符号（含 `_` 前缀内部辅助函数）的 100% 向后兼容重导出及内置自测。
"""
import base64
import datetime
import fcntl
import hashlib
import json
import math
import os
import re
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

_SCRIPTS_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

from lib.ft_safety import serial_api_request
from lib.ft_guards import classify_api139, record_api139

from lib.ft_naming import (  # noqa: F401
    DEFAULT_MEDIA_GUARD_PATTERN,
    NON_VIDEO_EXT_RE,
    SUB_EXTS,
    VIDEO_EXTS,
    _BAD_NUMS,
    _CN_NUM,
    _MEDIA_EXT_RE,
    _TMDB_TAG_RE,
    _TS_DUP_RE,
    _edition_tags,
    _norm_tmdb_mtype,
    _replace_ep_in_leaf,
    build_known_tmdb_keys,
    clean_media_dirname,
    core_name,
    edition_key,
    ep_of,
    extract_tmdb_id,
    fmt_tiebreak,
    format_filmly_dirname,
    is_4k_source,
    is_default_media_guard,
    is_junk_filename,
    qscore,
    quality_rank,
    replace_ep_token,
    res_tier_of,
    resolve_media_category,
    season_of,
    series_key,
    tmdb_dedup_key,
)
from lib.ft_clients import (  # noqa: F401
    CASX_BASE,
    CB139_FILE,
    DB_PATH,
    DEAD_SHARE_FILE,
    OL_BASE,
    OL_PW_FILE,
    OL_TOKEN_FILE,
    PROJ,
    PW_FILE,
    STANDBY_FILE,
    STRM_DIR,
    TMDB_CACHE_FILE,
    TOKEN_FILE,
    CasxClient,
    CircuitBreaker139,
    DeadShareCache,
    OpenListClient,
    StandbySourceStore,
    _RAW_139_URL_RE,
    atomic_write_json,
    decode_139_token_expiry,
    extract_all_139_urls,
    extract_share_id,
    is_permanent_ban_text,
    normalize_139_share_url,
    schedule_tier,
    send_feishu_notify,
)
from lib.ft_tmdb import (  # noqa: F401
    BLOCKED_TMDB_GENRE_IDS,
    TMDBHelper,
    is_blocked_variety_or_doc,
)

def run_self_tests():
    ep_cases = [
        ("幻视任务.2026.S01E08.第9集.2160p.Disney+.WEB-DL.strm", 9),
        ("幻视任务.2026.S01E08.第10集.2160p.strm", 10),
        ("167 4K.mkv", 167),
        ("SGZ.34.4K.iso", 34),
        ("SGZ.33.4K.iso", 33),
        ("SGZ.S01E34.iso", 34),
        ("Tigers Sniff the Rose.S01E04.2026.2160p.iso", 4),
        ("第31集.strm", 31),
        ("11.strm", 11),
        ("CE053 Bubbles.strm", 53),
        ("01 the castle.strm", 1),
        ("海贼王 第1132话 4K.mkv", 1132),
        ("【tvzongheba】E03.mkv", 3),
        ("【tvzongheba】E08 END.mkv", 8),
        ("2026.strm", None),
        ("Movie.2024.2160p.H.265.4K.mkv", None),
        ("Movie.2024.DDP5.1.4K.mkv", None),
        ("Furiose.A.Med.Max.Saga.2024.UHD.2160p.BluRay.REMUX.7z.001", None),
    ]
    for fname, expected in ep_cases:
        got = ep_of(fname)
        assert got == expected, f"ep_of({fname!r}) == {got}, expected {expected}"

    # 验证占位替换免疫 10Bit / DDP5.1 / H265
    t1 = replace_ep_token("S01E10.2023.2160p.WEB-DL.10Bit.HEVC.DDP5.1.strm", "10", 11)
    assert t1 == "S01E11.2023.2160p.WEB-DL.10Bit.HEVC.DDP5.1.strm", t1
    t2 = replace_ep_token("第5集.2160p.DDP5.1.H265.strm", "5", 6)
    assert t2 == "第6集.2160p.DDP5.1.H265.strm", t2
    t3 = replace_ep_token("https://mv.example.com:8443/dl/auto/%E5%8A%A8%E6%BC%AB/S01E10.10Bit.DDP5.1.iso", "10", 12)
    assert t3 == "https://mv.example.com:8443/dl/auto/%E5%8A%A8%E6%BC%AB/S01E12.10Bit.DDP5.1.iso", t3

    # 验证画质评估：4K ISO 胜过 1080p MKV；22GB 高码 HDR 胜过 13GB 流媒体 DV
    assert quality_rank("S01E01.2160p.HDR.iso", 5 * 1024**3) > quality_rank("S01E01.1080p.mkv", 800 * 1024**2)
    assert quality_rank("Zootopia2.2160p.HQ.HDR.mkv", int(21.87 * 1024**3), is_series=False) > quality_rank(
        "Zootopia2.2160p.WEB-DL.DV.mp4", int(13.2 * 1024**3), is_series=False
    )
    assert quality_rank("SGZ.S01E34.iso", 1883242496, is_series=True) < quality_rank(
        "Tigers.S01E34.2160p.HDR.iso", 5217164803, is_series=True
    )

    assert core_name("【国漫】仙逆（2023）更新至第167集 4K高码") == "仙逆"
    assert core_name("名称：尚公主 (2026) 4k HDR 高码率 E01-E40 单集5GB 已完结") == "尚公主"
    assert core_name("尚公主 23 4K") == "尚公主"
    assert core_name("今天是太阳雨 24全 4K") == "今天是太阳雨"
    assert core_name("今天是太阳雨 首更03 4K") == "今天是太阳雨"
    assert edition_key("完美世界") != edition_key("完美世界剧场版：火之灰烬")
    assert edition_key("樱桃小丸子 第四季 上（中配）52集全 1080p高码") != edition_key(
        "樱桃小丸子 第四季 下（中配）73集全 1080p高码"
    )
    assert replace_ep_token("【tvzongheba】E03.mkv", "03", 9) == "【tvzongheba】E09.mkv"
    _sample_tok = "Basic " + base64.b64encode(b"pc:10000000000:abc|1|RCS|1800000000000|sig").decode()
    _dec = decode_139_token_expiry(_sample_tok, now_ts=1799000000)
    assert _dec["valid"] and _dec["acct_masked"] == "100****0000" and abs(_dec["days_left"] - 11.57) < 0.05
    _rx_mg = re.compile(DEFAULT_MEDIA_GUARD_PATTERN)
    assert len(DEFAULT_MEDIA_GUARD_PATTERN) < 220
    assert _rx_mg.search("S01E250.2160p.WEB-DL.H265.mp4") and not _rx_mg.search("吹梦到西洲.MP3") and not _rx_mg.search("Movie.7z.001")
    assert clean_media_dirname("名称：尚公主 (2026) 4k HDR 高码率 E01-E40 单集5GB 已完结 👉") == "尚公主 (2026)"
    assert format_filmly_dirname("名称：奥德赛 (2026) 4K UHD 原盘", tmdb_id=1368337) == "奥德赛 (2026) {tmdb-1368337}"
    assert format_filmly_dirname("蜘蛛侠：崭新之日 (2026) {tmdb-969681} 4K高码") == "蜘蛛侠：崭新之日 (2026) {tmdb-969681}"
    assert qscore("Dune.Part.Two.2024.2160p.UHD.BluRay.DV.Atmos.iso", 62 * 1024**3) > qscore(
        "Dune.Part.Two.2024.2160p.WEB-DL.DV.mkv", 15 * 1024**3
    )
    return True


if __name__ == "__main__":
    run_self_tests()
    print("ft_common Phase-2.1 self-tests PASSED (36 assertions ok)")
