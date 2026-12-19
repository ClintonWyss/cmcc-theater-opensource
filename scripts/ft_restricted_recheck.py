#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ft_restricted_recheck.py — 139 平台屏蔽项（cloud_restricted_ack）每周解封复测与跨盘替代源寻踪（2026-11-26）

只读探测，绝不自动删改片源：
1. 读取 ft_policy.json 的 content_restricted_ack 条目（支持单文件与目录前缀）；
2. 对每个受影响剧/片抽样 1 条 STRM 调 probe_media() 核查 139 是否已解除屏蔽（恢复 available）；
3. 查询本地 PanSou（115 / 移动 139 / 光鸭）检查是否出现新的候选替代链；
4. 结果写入 _fill/restricted_recheck.json；仅当检出「已解封」或「新增可替代线索」时，经 personal_feishu_outbox 低噪通知一次。
"""
import argparse
import json
import os
import re
import sqlite3
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from lib.ft_common import DB_PATH, PROJ, STRM_DIR, atomic_write_json, core_name, send_feishu_notify  # noqa: E402
from lib.ft_env import pansou_url as _env_pansou_url  # noqa: E402
from lib.ft_safety import load_policy, probe_media  # noqa: E402
from ft_content_audit import cloud_path  # noqa: E402

STATE = os.path.join(PROJ, "_fill", "restricted_recheck.json")
PANSOU = _env_pansou_url() + "/api/search"


def group_ack_targets(ack_map, strm_root=STRM_DIR):
    """按剧/片目录归并 content_restricted_ack，每组返回 (group_key, title_kw, sample_rel_strms)。"""
    root = Path(strm_root)
    groups = {}
    for key in sorted((ack_map or {}).keys()):
        if key.endswith("/"):
            rel_dir = key.rstrip("/")
            dpath = root / rel_dir
            samples = sorted(str(p.relative_to(root)) for p in dpath.glob("*.strm")) if dpath.is_dir() else []
            # 目录前缀：抽中间集（更可能落在区间屏蔽范围内）
            picked = [samples[len(samples) // 3]] if samples else []
        else:
            rel_dir = key.rsplit("/", 1)[0] if "/" in key else key
            picked = [key] if (root / key).is_file() else []
        g = groups.setdefault(rel_dir, {"keys": [], "samples": []})
        g["keys"].append(key)
        for s in picked:
            if s not in g["samples"]:
                g["samples"].append(s)
    out = []
    for rel_dir, info in sorted(groups.items()):
        leaf = rel_dir.rsplit("/", 1)[-1]
        kw = re.sub(r"\s*\{tmdb-\d+\}.*$", "", leaf).strip()
        kw = re.sub(r"\s*\([^)]*\)\s*", " ", kw).strip()
        kw = re.sub(r"\s+年番$", "", kw).strip()
        out.append({"dir": rel_dir, "title": kw or leaf, "keys": info["keys"], "samples": info["samples"][:2]})
    return out


def search_alt_leads(title):
    """向本地 PanSou 检索 115 / 光鸭 / 139 潜在替代线索（只读，不耗 139 配额）。"""
    kw = urllib.parse.quote(title)
    cn = core_name(title)
    leads = {"115": 0, "guangya": 0, "139": 0, "sample_urls": []}
    try:
        with urllib.request.urlopen(f"{PANSOU}?kw={kw}&cloud_types=115,mobile,other", timeout=20) as r:
            d = json.loads(r.read().decode("utf-8", "replace"))
    except Exception:
        return leads
    mbt = ((d.get("data") or {}).get("merged_by_type") or {})
    seen = set()
    for typ, arr in mbt.items():
        for it in (arr or []):
            u = str(it.get("url") or "").strip()
            note = str(it.get("note") or "") + " " + str(it.get("title") or "")
            if not u or u in seen:
                continue
            if cn and len(cn) >= 2 and cn not in core_name(note) and cn not in note.lower():
                continue
            seen.add(u)
            if "115.com" in u or "115cdn.com" in u or "anxia.com" in u:
                leads["115"] += 1
                if len(leads["sample_urls"]) < 3:
                    leads["sample_urls"].append(("115", u, note.strip()[:50]))
            elif any(tok in u.lower() for tok in ("guangya", "gy.139", "lightduck", "feijipan.com", "guangyapan")):
                leads["guangya"] += 1
                if len(leads["sample_urls"]) < 3:
                    leads["sample_urls"].append(("guangya", u, note.strip()[:50]))
            elif "139.com" in u:
                leads["139"] += 1
    return leads


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--budget", type=int, default=120)
    ap.add_argument("--limit", type=int, default=15)
    ap.add_argument("--dry", action="store_true")
    args = ap.parse_args(argv)

    t0 = time.monotonic()
    policy = load_policy(PROJ)
    ack_map = dict(policy.get("content_restricted_ack") or {})
    # 同步纳入 content_audit.json 中新发现但尚未 ack 的 cloud_restricted 条目，统一检索 115/光鸭替代源
    try:
        ca_path = os.path.join(PROJ, "_fill", "content_audit.json")
        if os.path.exists(ca_path):
            ca_data = json.load(open(ca_path, encoding="utf-8"))
            for k, v in (ca_data.get("findings") or {}).items():
                if isinstance(v, dict) and v.get("status") == "cloud_restricted" and k not in ack_map:
                    ack_map[k] = {"status": "cloud_restricted", "unacked": True}
    except Exception:
        pass
    if not ack_map:
        print("restricted_recheck: no restricted items")
        return 0

    try:
        with open(STATE, encoding="utf-8") as _pf:
            prev = json.load(_pf)
    except Exception:
        prev = {}
    prev_unblocked = set(prev.get("unblocked_dirs") or [])

    cloud = {}
    try:
        with sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=10) as con:
            cloud = dict(con.execute("SELECT full_path, size FROM drive_account_lsdir_cache WHERE is_dir=0 AND full_path LIKE '/家庭影院/%'"))
    except Exception:
        pass

    groups = group_ack_targets(ack_map)
    results = []
    unblocked_dirs = []
    alt_candidates = []

    for g in groups[: args.limit]:
        if time.monotonic() - t0 >= args.budget:
            break
        statuses = []
        for rel in g["samples"]:
            fp = Path(STRM_DIR) / rel
            if not fp.is_file():
                continue
            url = fp.read_text(encoding="utf-8", errors="ignore").strip()
            cp = cloud_path(url)
            res = probe_media(url, int(cloud.get(cp) or 0), timeout=12)
            statuses.append({"path": rel, "status": res.get("status")})
        all_avail = bool(statuses) and all(s["status"] == "available" for s in statuses)
        if all_avail:
            unblocked_dirs.append(g["dir"])
        leads = search_alt_leads(g["title"])
        if not all_avail and (leads["115"] > 0 or leads["guangya"] > 0):
            alt_candidates.append({"dir": g["dir"], "title": g["title"], "115": leads["115"], "guangya": leads["guangya"], "sample_urls": leads.get("sample_urls") or []})
        results.append({
            "dir": g["dir"],
            "title": g["title"],
            "keys": g["keys"],
            "probe": statuses,
            "unblocked": all_avail,
            "alt_leads": leads,
        })

    report = {
        "updated_at": int(time.time()),
        "checked_groups": len(results),
        "unblocked_dirs": unblocked_dirs,
        "alt_candidates": alt_candidates,
        "results": results,
    }
    if not args.dry:
        atomic_write_json(STATE, report)

    newly_unblocked = [d for d in unblocked_dirs if d not in prev_unblocked]
    if newly_unblocked and not args.dry:
        lines = ["🎉 家庭影院 139 屏蔽复测发现以下内容疑似已恢复可播（可复核后移出 content_restricted_ack）："]
        for d in newly_unblocked:
            lines.append(f"- `{d}`")
        send_feishu_notify("\n".join(lines), category="restricted_recheck")

    print(
        f"restricted_recheck: checked={len(results)} unblocked={len(unblocked_dirs)} "
        f"alt_115_or_gy={len(alt_candidates)} ({time.monotonic()-t0:.1f}s)"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
