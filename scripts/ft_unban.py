#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ft_unban.py v2 —— 智能分类解封与 200000727 死链自动换源器 (2026-11-18 Phase-2 升级版)

彻底修复原版『每 24h 盲目解封 200000727 永久取消死链，导致每 2h 轮转反复撞击 139 诱发 9596 限流』的 Bug：
1. 永久死链（200000727 / 外链不存在 / 被分享者取消）：
   - 立即登记入 DeadShareCache，绝不原链解封！
   - 自动调用 `ft_multisrc.py --apply --only <id> --allow-dead-cur` 尝试切向热备池/PanSou 同规格活源；
   - 回读确认新 shareurl 且 ban 清空才算换源成功；否则保留 enabled 和 ban 暂缓重试，不以退出码推断无源/完结并自动停用。
2. 临时瞬断错误（超时 / 5xx / 维护抖动）：保持 24h 冷却解封自愈，且受 139 全局 9596 熔断器保护。
"""
import json
import os
import sqlite3
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from lib.ft_common import (
    CircuitBreaker139,
    CasxClient,
    DB_PATH,
    DeadShareCache,
    PROJ,
    atomic_write_json,
    is_permanent_ban_text,
)

STATE = os.path.join(PROJ, "_fill", "unban_state.json")
STALE_AUDIT_JSON = os.path.join(PROJ, "_fill", "stale_audit.json")
AUDIT_ALL_JSON = os.path.join(PROJ, "_fill", "audit_all.json")
LOG = os.path.join(PROJ, "_fill", "unban.log")
COOLDOWN = 24 * 3600
CLIENT = CasxClient()


def log(m):
    line = "[%s] %s" % (time.strftime("%F %T"), m)
    print(line, flush=True)
    try:
        os.makedirs(os.path.dirname(LOG), exist_ok=True)
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


from lib.ft_safety import serialized_main

@serialized_main
def main():
    dry = "--dry" in sys.argv
    limit = int(sys.argv[sys.argv.index("--limit") + 1]) if "--limit" in sys.argv else 30

    if CircuitBreaker139().is_open() and not dry:
        log("139 限流熔断开启中，暂停解封操作以保护账号")
        return 0

    try:
        st = json.load(open(STATE, encoding="utf-8"))
    except Exception:
        st = {}

    now = time.time()
    con = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=30)
    rows = list(con.execute(
        "SELECT id, shareurl, taskname, shareurl_ban FROM tasks "
        "WHERE enabled=1 AND shareurl_ban IS NOT NULL AND shareurl_ban<>'' ORDER BY id"
    ))
    seen_tids = {r[0] for r in rows}
    persistent_quota_tids = set()
    # 同步吸纳 stale_audit.json / audit_all.json 检出的永久死链启用任务（避免任务尚未轮到 CASX 执行写 shareurl_ban 时漏自愈）
    try:
        if os.path.exists(STALE_AUDIT_JSON) and (now - os.path.getmtime(STALE_AUDIT_JSON)) <= 48 * 3600:
            with open(STALE_AUDIT_JSON, encoding="utf-8") as _sf:
                _sa = json.load(_sf)
            for _item in (_sa.get("src_dead_enabled") or []):
                _tid = _item.get("id")
                _url = str(_item.get("shareurl") or "")
                _err = str(_item.get("err") or "")
                _is_pq = bool(_item.get("persistent_quota_expired"))
                if not _tid or _tid in seen_tids or (not is_permanent_ban_text(_err) and not _is_pq):
                    continue
                _live = con.execute(
                    "SELECT id, shareurl, taskname FROM tasks WHERE id=? AND enabled=1",
                    (_tid,),
                ).fetchone()
                if _live and str(_live[1] or "") == _url:
                    rows.append((_live[0], _live[1], _live[2], _err))
                    seen_tids.add(_live[0])
                    if _is_pq:
                        persistent_quota_tids.add(_live[0])
    except Exception:
        pass
    try:
        if os.path.exists(AUDIT_ALL_JSON) and (now - os.path.getmtime(AUDIT_ALL_JSON)) <= 48 * 3600:
            with open(AUDIT_ALL_JSON, encoding="utf-8") as _af:
                _aa = json.load(_af)
            for _item in (_aa.get("items") or []):
                if "EXPIRED" not in (_item.get("flags") or []):
                    continue
                _tid = _item.get("id")
                _url = str(_item.get("shareurl") or "")
                _err = str(_item.get("preview") or "EXPIRED")
                if not _tid or _tid in seen_tids:
                    continue
                _live = con.execute(
                    "SELECT id, shareurl, taskname FROM tasks WHERE id=? AND enabled=1",
                    (_tid,),
                ).fetchone()
                if _live and str(_live[1] or "") == _url:
                    rows.append((_live[0], _live[1], _live[2], _err))
                    seen_tids.add(_live[0])
    except Exception:
        pass
    con.close()

    if not rows:
        log("无 banned 任务")
        return 0

    dead_cache = DeadShareCache()
    perm_rows = []
    trans_rows = []
    for tid, url, name, ban_txt in rows:
        if is_permanent_ban_text(ban_txt) or tid in persistent_quota_tids:
            perm_rows.append((tid, url, name, ban_txt))
        elif now - float(st.get(str(tid), 0)) > COOLDOWN:
            trans_rows.append((tid, url, name, ban_txt))

    log(f"banned 总数={len(rows)} (永久死链={len(perm_rows)}, 可解封临时瞬断={len(trans_rows)}){' [dry]' if dry else ''}")
    if dry:
        return 0

    switched_ok = disabled_dead = deferred_dead = unban_ok = fail = 0

    # 1) 处理永久死链：绝不原链解封 -> 记入负缓存 -> 尝试自动换活源 -> 未确认成功则暂缓
    for tid, url, name, ban_txt in perm_rows[:limit]:
        dead_cache.mark_if_permanent_dead(url, ban_txt)
        ms_rc = None
        ms_err = ""
        try:
            proc = subprocess.run(
                [
                    "python3", os.path.join(PROJ, "scripts", "ft_multisrc.py"),
                    "--apply", "--allow-dead-cur", "--force", "--only", str(tid),
                ],
                timeout=120, capture_output=True, text=True,
            )
            ms_rc = proc.returncode
        except subprocess.TimeoutExpired:
            ms_rc = 124
            ms_err = "timeout"
        except Exception as e:
            ms_rc = 1
            ms_err = type(e).__name__

        # 回读检查该任务是否已成功切换至新 shareurl 并清除 ban
        con2 = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=15)
        cur_row = con2.execute("SELECT shareurl, shareurl_ban FROM tasks WHERE id=?", (tid,)).fetchone()
        con2.close()
        if cur_row and cur_row[0] != url and not cur_row[1]:
            switched_ok += 1
            log(f"  ♻️ 死链任务 #{tid} 「{str(name)[:28]}」已自动切换至新活源复活！")
        else:
            # rc=0 也可能只是跳过/未换源，不能证明无活源或完结；无明确人工决策不自动停用。
            # 未确认切换成功时保留 enabled 和 ban，避免重新轮询旧死链触发风控。
            deferred_dead += 1
            log(f"  ⏳ 死链任务 #{tid} 「{str(name)[:28]}」未确认换源成功 (rc={ms_rc}{':' + ms_err if ms_err else ''})，保留 enabled 与 ban，暂缓至下轮重试")

    # 2) 处理瞬断误封：冷却后安全解封
    remain_budget = max(0, limit - len(perm_rows))
    for tid, url, name, _ban_txt in trans_rows[:remain_budget]:
        code, _ = CLIENT.request("PATCH", f"/tasks/{tid}", {"shareurl": url})
        st[str(tid)] = now
        if code == 200:
            unban_ok += 1
        else:
            fail += 1
            log(f"  瞬断解封失败 #{tid} {str(name)[:30]} -> {code}")

    dead_cache.save()
    atomic_write_json(STATE, st)

    # 若停用了死链任务，立即同步追剧联动工作流名单，杜绝留下「追剧联动名单: 停用 N」瞬态漂移
    if disabled_dead > 0:
        try:
            wf_p = subprocess.run(
                ["python3", os.path.join(PROJ, "scripts", "ft_workflow_sync.py"), "--force"],
                timeout=45, capture_output=True, text=True,
            )
            if wf_p.returncode != 0:
                log(f"  ⚠️ 停用后同步工作流名单返回 rc={wf_p.returncode}")
        except Exception as e:
            log(f"  ⚠️ 停用后同步工作流名单异常: {type(e).__name__}")

    log(f"处理完成: 死链换源复活={switched_ok}, 死链无源停用={disabled_dead}, 暂缓重试={deferred_dead}, 瞬断解封={unban_ok}, 失败={fail}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
