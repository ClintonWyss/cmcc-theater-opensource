#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ft_manifest_export.py —— 18TB 家庭影院全量资产指纹清单离线冷备导出器 (BLIND-07, 2026-11-18)

作用：当历史完结老剧的原始 139 分享链接失效后，若未来遭遇网盘侧误删目录或更换网盘账号，
凭此压缩资产清单（记录每部作品分类、标准目录名、core_name、年份、TMDB ID、总集数、最高清晰度规格、总字节数）
即可驱动 `casx_bulk` 按单全自动重搜重建整座家庭影院！
"""
import datetime
import glob
import gzip
import json
import os
import re
import sqlite3
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from lib.ft_common import DB_PATH, PROJ, core_name, ep_of, res_tier_of

MANIFEST_DIR = os.path.join(PROJ, "backups", "manifest")
LATEST_LINK = os.path.join(MANIFEST_DIR, "library_manifest_latest.json.gz")
KEEP_COPIES = 8


def main():
    os.makedirs(MANIFEST_DIR, mode=0o750, exist_ok=True)
    con = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=30)
    con.row_factory = sqlite3.Row

    # 聚合任务侧 TMDB 与启用元数据
    task_meta = {}
    for r in con.execute("SELECT savepath, tmdb_id, tmdb_media_type, enabled FROM tasks WHERE savepath IS NOT NULL"):
        sp = str(r["savepath"]).rstrip("/")
        cur = task_meta.setdefault(sp, {"tmdb_id": None, "media_type": None, "enabled": False})
        if r["tmdb_id"]:
            cur["tmdb_id"] = r["tmdb_id"]
            cur["media_type"] = r["tmdb_media_type"]
        if r["enabled"]:
            cur["enabled"] = True

    units = {}
    total_files = 0
    total_bytes = 0
    res_labels = {5: "8K", 4: "4K", 3: "2K", 2: "1080p", 1: "720p", 0: "unknown"}

    for r in con.execute(
        "SELECT full_path, name, size FROM drive_account_lsdir_cache WHERE is_dir=0 AND full_path LIKE '/家庭影院/%'"
    ):
        fp = r["full_path"] or ""
        nm = r["name"] or ""
        sz = int(r["size"] or 0)
        parts = fp.strip("/").split("/")
        if len(parts) < 3:
            continue
        cat = parts[1]
        # 若是电影合集系列，细化到第 4 级单元
        if len(parts) >= 5 and ("合集" in parts[2] or "系列" in parts[2]):
            unit_sp = "/" + "/".join(parts[:4])
            title_raw = f"{parts[2]}/{parts[3]}"
        else:
            unit_sp = "/" + "/".join(parts[:3])
            title_raw = parts[2]

        total_files += 1
        total_bytes += sz
        u = units.setdefault(unit_sp, {
            "category": cat,
            "savepath": unit_sp,
            "title": title_raw,
            "core_name": core_name(parts[3] if len(parts) >= 5 and ("合集" in parts[2] or "系列" in parts[2]) else parts[2]),
            "files": 0,
            "max_ep": 0,
            "max_res_tier": 0,
            "bytes": 0,
        })
        u["files"] += 1
        u["bytes"] += sz
        e = ep_of(nm)
        if e and e > u["max_ep"]:
            u["max_ep"] = e
        rt = max(res_tier_of(nm), res_tier_of(unit_sp))
        if rt > u["max_res_tier"]:
            u["max_res_tier"] = rt

    con.close()

    manifest_items = []
    for sp, u in sorted(units.items()):
        tm = task_meta.get(sp) or {}
        ym = re.search(r"\b(19\d{2}|20[0-3]\d)\b", sp)
        manifest_items.append({
            "category": u["category"],
            "title": u["title"],
            "core_name": u["core_name"],
            "year": int(ym.group(1)) if ym else None,
            "tmdb_id": tm.get("tmdb_id"),
            "active_chase": bool(tm.get("enabled")),
            "files": u["files"],
            "max_ep": u["max_ep"] or None,
            "resolution": res_labels.get(u["max_res_tier"], "unknown"),
            "gb": round(u["bytes"] / 1073741824.0, 2),
            "savepath": sp,
        })

    payload = {
        "exported_at": datetime.datetime.now().isoformat(timespec="seconds"),
        "total_units": len(manifest_items),
        "total_files": total_files,
        "total_tb": round(total_bytes / (1024**4), 3),
        "items": manifest_items,
    }

    stamp = datetime.datetime.now().strftime("%Y%m%d")
    out_file = os.path.join(MANIFEST_DIR, f"library_manifest_{stamp}.json.gz")
    raw_bytes = json.dumps(payload, ensure_ascii=False, indent=1).encode("utf-8")
    with gzip.open(out_file, "wb", compresslevel=6) as gf:
        gf.write(raw_bytes)
    with gzip.open(LATEST_LINK, "wb", compresslevel=6) as gf2:
        gf2.write(raw_bytes)

    old_files = sorted(glob.glob(os.path.join(MANIFEST_DIR, "library_manifest_20*.json.gz")), key=os.path.getmtime)
    for f in old_files[:-KEEP_COPIES]:
        try:
            os.unlink(f)
        except OSError:
            pass

    print(
        f"manifest 导出完成: {len(manifest_items)} 个影视单元 / {total_files} 个视频 / "
        f"{payload['total_tb']} TiB -> {os.path.basename(out_file)} ({os.path.getsize(out_file)//1024} KB)"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
