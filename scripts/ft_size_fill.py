#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""回填 CASX 目录缓存的 size 字段（NAS 侧）

背景：drive_account_lsdir_cache.size 大量为 0（11441 个文件只累出 6.12TB，
实际约 21-23TB），导致任何"按体积"的统计/决策都不可信。

做法：读取 139strm 容器导出的 /tmp/sizes139.json（完整路径 -> size），
按 full_path 精确匹配 UPDATE，单事务 + 重试；只更新 size>0 且与现值不同的行。

用法：python3 ft_size_fill.py [--dry] [--json /tmp/sizes139.json]
"""
import json
import os
import sqlite3
import sys
import time

PROJ = os.environ.get("FT_BASE_DIR") or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB = os.path.join(PROJ, "data/app.db")


def main(dry=False, jf="/tmp/sizes139.json"):
    if not os.path.exists(jf):
        print("size 数据不存在：%s（先跑 m139_size.py）" % jf)
        return 1
    sizes = json.load(open(jf))
    # 2026-10-17 修复：m139_size.py 在 139strm 容器内遍历时根路径传空串，
    # 导出的 key 是相对路径（/动漫/xxx），而缓存 full_path 是 /家庭影院/动漫/xxx。
    # 不归一的话 sizes.get(fp) 全部 miss → "待回填 0 / 查不到 11518"，回填静默失效。
    if sizes and not any(str(k).startswith("/家庭影院") for k in list(sizes)[:50]):
        sizes = {"/家庭影院" + str(k): v for k, v in sizes.items()}
        print("已补 /家庭影院 前缀")
    print("size 数据 %d 条" % len(sizes))

    con = sqlite3.connect(DB, timeout=30)
    try:
        cur = con.execute("SELECT full_path, size FROM drive_account_lsdir_cache WHERE is_dir=0")
        rows = cur.fetchall()
    except Exception as e:
        print("读缓存失败", e)
        return 1
    print("缓存文件行 %d" % len(rows))

    upd = []
    miss = 0
    for fp, cur_size in rows:
        s = sizes.get(fp)
        if s is None:
            miss += 1
            continue
        if int(s or 0) != int(cur_size or 0):
            upd.append((int(s or 0), fp))
    print("待回填 %d（缓存中查不到对应文件的 %d）" % (len(upd), miss))
    if not upd:
        print("无需回填")
        return 0
    if dry:
        print("DRY：示例", upd[:3])
        return 0

    t0 = time.time()
    for attempt in range(5):
        try:
            con.execute("BEGIN IMMEDIATE")
            con.executemany("UPDATE drive_account_lsdir_cache SET size=? WHERE full_path=? AND is_dir=0", upd)
            con.commit()
            print("回填完成 %d 行 %.1fs" % (len(upd), time.time() - t0))
            break
        except Exception as e:
            con.rollback()
            print("重试 %d: %s" % (attempt + 1, type(e).__name__))
            time.sleep(2.0)
    else:
        print("回填失败（锁竞争）")
        return 1

    con2 = sqlite3.connect("file:%s?mode=ro" % DB, uri=True)
    tot = con2.execute("SELECT SUM(size) FROM drive_account_lsdir_cache WHERE is_dir=0").fetchone()[0]
    n0 = con2.execute("SELECT COUNT(*) FROM drive_account_lsdir_cache WHERE is_dir=0 AND (size IS NULL OR size=0)").fetchone()[0]
    con2.close()
    print("回填后：文件总体积 %.2f TB，size=0 的行 %d" % ((tot or 0) / 1e12, n0))
    con.close()
    return 0


if __name__ == "__main__":
    j = "/tmp/sizes139.json"
    if "--json" in sys.argv:
        j = sys.argv[sys.argv.index("--json") + 1]
    sys.exit(main("--dry" in sys.argv, j))
