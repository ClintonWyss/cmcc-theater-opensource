#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ft_mount_gate.py — 统一空挂载/目录非空安全门禁 & 多季正片去重集数统计（L1 安全基座）。

红线：
- 任何 STRM 生成/发布/回补、容器重启或媒体库扫库动作，必须前置校验目录非空与挂载存活；
- 严禁在云盘掉线或目录异常为空时放行清理缺失文件动作。
"""
import argparse
import base64
import json
import os
import re
import stat
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

PROJ = os.environ.get("FT_BASE_DIR") or os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if os.path.join(PROJ, "scripts") not in sys.path:
    sys.path.insert(0, os.path.join(PROJ, "scripts"))

from lib.ft_naming import NON_VIDEO_EXT_RE, ep_of, season_of  # noqa: E402

REQUIRED_CATEGORIES = ("电影", "电视剧", "动漫")
DEFAULT_MIN_RATIO = 0.80
DEFAULT_MIN_ABS = 1000

# 排除 S00 / SP / OVA / OAD / 特典 / 花絮 / 预告 / 番外等非正片文件
SPECIAL_EXTRA_RE = re.compile(
    r"(?:^|[^0-9A-Za-z])(?:S0*0(?:[._\- ]?E\d+)?|SP\d*|OVA\d*|OAD\d*|PV\d*|CM\d*|NCOP\d*|NCED\d*|"
    r"TRAILER|PREVIEW|TEASER|EXTRAS?|BONUS|MAKING|INTERVIEW|MENU)(?:[^0-9A-Za-z]|$)"
    r"|(?:花絮|特典|番外|预告|先导|特辑|彩蛋|幕后|访谈|总集篇|特别篇)",
    re.I,
)
S00_DIR_RE = re.compile(r"(?:^|/)(?:Season\s*0+|S00|Specials?|SPs?|Extras?|特典|花絮)(?:/|$)", re.I)


def is_special_or_extra(name, path_hint=""):
    """判定文件是否属于 S00/SP/OVA/花絮等非正片条目（必须从正片集数统计中排除）。"""
    n = os.path.basename(str(name or "")).strip()
    if not n or NON_VIDEO_EXT_RE.search(n):
        return True
    if S00_DIR_RE.search(str(path_hint or "")):
        return True
    if SPECIAL_EXTRA_RE.search(n):
        return True
    return False


def count_main_episodes(names, dir_hint=""):
    """排除 S00/SP/OVA/花絮，按 (season, episode) 去重统计正片实存集数。

    返回 dict:
      - max_ep: 单季或扁平命名中的最大集号
      - unique_main_eps: 按 (season, episode) 去重后的正片总集数
      - season_count: 显式识别到的不同正片季数（不含 S00）
      - effective_cloud: 多季目录取 max(max_ep, unique_main_eps)，单季目录取 max_ep（防双版本/特典掩盖缺集）
      - excluded_specials: 被排除的特典/非视频条目数
    """
    ep_pairs = set()
    seasons = set()
    max_ep = 0
    excluded = 0
    for item in (names or ()):
        if isinstance(item, tuple):
            full_p, base_n = str(item[0] or ""), str(item[1] or "")
        else:
            full_p, base_n = str(item or ""), os.path.basename(str(item or ""))
        if is_special_or_extra(base_n, full_p):
            excluded += 1
            continue
        e = ep_of(base_n)
        if not e or e <= 0:
            continue
        sn = season_of(base_n, full_p if "/" in full_p else dir_hint)
        if sn == 0:
            excluded += 1
            continue
        if sn is not None and sn > 0:
            seasons.add(int(sn))
        ep_pairs.add((int(sn) if sn else None, int(e)))
        if e > max_ep:
            max_ep = int(e)
    unique_cnt = len(ep_pairs)
    effective = max(max_ep, unique_cnt) if len(seasons) >= 2 else max_ep
    return {
        "max_ep": max_ep,
        "unique_main_eps": unique_cnt,
        "season_count": len(seasons),
        "effective_cloud": effective,
        "excluded_specials": excluded,
    }


def _scan_strm_tree(root_dir):
    root = Path(root_dir)
    if not root.is_dir():
        return None
    total = 0
    cats = {}
    for dp, _dns, fns in os.walk(root):
        rel = os.path.relpath(dp, root)
        top = "." if rel == "." else rel.split(os.sep, 1)[0]
        cnt = sum(1 for f in fns if f.endswith(".strm"))
        if cnt:
            total += cnt
            cats[top] = cats.get(top, 0) + cnt
    return {"total": total, "categories": cats}


def _load_anchor_total(proj=PROJ):
    for rel in ("_fill/strm_guard/last_good.json", "_fill/strm_guard_state.json"):
        p = Path(proj) / rel
        if p.is_file():
            try:
                d = json.loads(p.read_text(encoding="utf-8"))
                val = int(d.get("total") or d.get("snapshot_total") or 0)
                if val > 0:
                    return val
            except Exception:
                continue
    return 0


def _check_casx_health(proj=PROJ):
    from lib.ft_env import casx_api_url
    try:
        with urllib.request.urlopen(casx_api_url() + "/health", timeout=5) as r:
            body = json.loads(r.read().decode("utf-8", "replace"))
        db_ok = bool(body.get("db_connected") if "db_connected" in body else body.get("db"))
        if r.status != 200 or str(body.get("status") or "").lower() != "ok" or not db_ok:
            return False, f"casx_unhealthy(status={body.get('status')},db={db_ok})"
    except Exception as e:
        return False, f"casx_unreachable({type(e).__name__})"
    try:
        from lib.ft_common import CircuitBreaker139
        if CircuitBreaker139().is_open():
            return False, "cloud139_circuit_breaker_open"
    except Exception:
        pass
    return True, "ok"


def _check_webdav_non_empty(proj=PROJ, required_categories=REQUIRED_CATEGORIES):
    from lib.ft_env import casx_origin, dav_domain, webdav_url
    try:
        with urllib.request.urlopen(webdav_url() + "/ping", timeout=5) as r:
            if r.status != 200 or r.read(32).decode("utf-8", "replace").strip() != "pong":
                return False, "ft_webdav_ping_failed"
    except Exception as e:
        return False, f"ft_webdav_unreachable({type(e).__name__})"
    auth_file = Path(proj) / ".webdav_probe_auth"
    if not auth_file.is_file() or stat.S_IMODE(auth_file.stat().st_mode) != 0o600:
        return True, "ping_ok_auth_unconfigured"
    try:
        cred = auth_file.read_text(encoding="utf-8").strip()
        hdr = {
            "Host": dav_domain(),
            "X-Forwarded-Proto": "https",
            "Depth": "1",
            "Authorization": "Basic " + base64.b64encode(cred.encode("utf-8")).decode("ascii"),
        }
        req = urllib.request.Request(casx_origin() + "/dav/", method="PROPFIND", headers=hdr)
        with urllib.request.urlopen(req, timeout=8) as r:
            raw = r.read(65536).decode("utf-8", "replace")
            if r.status not in (200, 207):
                return False, f"webdav_propfind_http_{r.status}"
        decoded = urllib.parse.unquote(raw)
        missing = [c for c in required_categories if c not in decoded]
        if missing:
            return False, f"webdav_missing_categories({','.join(missing)})"
        return True, "propfind_207_non_empty"
    except Exception as e:
        return False, f"webdav_propfind_error({type(e).__name__})"


def assert_media_tree_safe(
    *,
    proj=PROJ,
    strm_dir=None,
    raw_dir=None,
    check_raw=True,
    require_casx=False,
    require_webdav=False,
    min_ratio=DEFAULT_MIN_RATIO,
    min_abs=DEFAULT_MIN_ABS,
    required_categories=REQUIRED_CATEGORIES,
    anchor_total=None,
):
    """统一空挂载/异常为空前置门禁。返回结构化 dict；ok=False 时调用方必须中止写/扫库操作。"""
    reasons = []
    counts = {}
    anchor = int(anchor_total) if anchor_total is not None else _load_anchor_total(proj)
    floor = max(int(min_abs), int(anchor * float(min_ratio))) if anchor > 0 else int(min_abs)

    pub_path = strm_dir or os.path.join(proj, "strm")
    pub_scan = _scan_strm_tree(pub_path)
    if pub_scan is None:
        reasons.append(f"strm_dir_missing:{pub_path}")
    else:
        counts["strm"] = pub_scan
        if pub_scan["total"] == 0:
            reasons.append("strm_dir_empty")
        elif pub_scan["total"] < floor:
            reasons.append(f"strm_below_floor:{pub_scan['total']}<{floor}")
        for cat in required_categories:
            if pub_scan["categories"].get(cat, 0) <= 0:
                reasons.append(f"strm_category_empty:{cat}")

    if check_raw:
        r_path = raw_dir or os.path.join(proj, "strm_raw")
        raw_scan = _scan_strm_tree(r_path)
        if raw_scan is None:
            reasons.append(f"strm_raw_dir_missing:{r_path}")
        else:
            counts["strm_raw"] = raw_scan
            if raw_scan["total"] == 0:
                reasons.append("strm_raw_dir_empty")
            elif raw_scan["total"] < floor:
                reasons.append(f"strm_raw_below_floor:{raw_scan['total']}<{floor}")
            for cat in required_categories:
                if raw_scan["categories"].get(cat, 0) <= 0:
                    reasons.append(f"strm_raw_category_empty:{cat}")

    if require_casx:
        ok_c, msg_c = _check_casx_health(proj)
        counts["casx"] = msg_c
        if not ok_c:
            reasons.append(msg_c)

    if require_webdav:
        ok_w, msg_w = _check_webdav_non_empty(proj, required_categories=required_categories)
        counts["webdav"] = msg_w
        if not ok_w:
            reasons.append(msg_w)

    ok = len(reasons) == 0
    return {
        "ok": ok,
        "code": "OK" if ok else "EMPTY_MOUNT_GUARD_BLOCKED",
        "anchor_total": anchor,
        "floor": floor,
        "reasons": reasons,
        "counts": counts,
    }


def main():
    ap = argparse.ArgumentParser(description="Home Theater empty-mount and media-tree safety gate")
    ap.add_argument("--proj", default=PROJ)
    ap.add_argument("--strm-dir", default=None)
    ap.add_argument("--raw-dir", default=None)
    ap.add_argument("--no-raw", action="store_true")
    ap.add_argument("--check-casx", action="store_true")
    ap.add_argument("--check-webdav", action="store_true")
    ap.add_argument("--min-ratio", type=float, default=DEFAULT_MIN_RATIO)
    ap.add_argument("--min-abs", type=int, default=DEFAULT_MIN_ABS)
    ap.add_argument("--anchor-total", type=int, default=None)
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()
    res = assert_media_tree_safe(
        proj=args.proj,
        strm_dir=args.strm_dir,
        raw_dir=args.raw_dir,
        check_raw=not args.no_raw,
        require_casx=args.check_casx,
        require_webdav=args.check_webdav,
        min_ratio=args.min_ratio,
        min_abs=args.min_abs,
        anchor_total=args.anchor_total,
    )
    if args.json:
        print(json.dumps(res, ensure_ascii=False))
    else:
        print(f"{res['code']} floor={res['floor']} reasons={res['reasons']}")
    return 0 if res["ok"] else 3


if __name__ == "__main__":
    sys.exit(main())
