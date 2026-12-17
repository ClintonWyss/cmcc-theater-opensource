#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ft_token_sync139.py — 移动云盘(139) 令牌主动续期同步与到期防护器 (2026-11-18)

根因背景：
- OpenList 的 `139Yun` 存储驱动 (`/139`) 会定期刷新同一移动云盘账号的 `Basic` 签名令牌（每次延展至 ~30 天后）；
- 但 CASX (`cloud-auto-save-x`) 的 `drive_accounts` #1 注入的是静态 `authorization` 字符串，本身不走自动换签，
  一旦到达内嵌时间戳（如原 `2026-11-25 16:28`），全库 11,600+ 个 STRM 302 播放与全部追更转存会瞬间同时瘫痪，
  而外部 `cloud-session-check.py` 因只测 OpenList `/139` 仍会误报 `m139: ok`！

本脚本实现：
1. 解析 CASX 账号 #1 与 OpenList `/139` 挂载的 `Basic` 令牌到期时间及账号哈希（全程脱敏，不打明文令牌/手机号）；
2. 当 CASX 剩余有效期 < 14 天，或 OpenList 持有同账号且有效期比 CASX 新 ≥ 2 天的健康令牌时：
   - 先实测 OpenList `/139/家庭影院` 可正常列目录；
   - 将旧令牌加密/权限 `0600` 备份至 `_backup/token139/`；
   - 保留 CASX 原有全部 `config` 字段，通过 `PATCH /api/drive-accounts/1` 无缝注入新令牌；
   - 立即调用 `POST /api/drive-accounts/1/probe` 验证 `active` 状态；若探测异常，毫秒级自动回滚旧配置！

用法：
  python3 scripts/ft_token_sync139.py [--dry] [--force]
"""
import datetime
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from lib.ft_common import (
    CasxClient,
    OpenListClient,
    PROJ,
    atomic_write_json,
    decode_139_token_expiry,
)

LOG = os.path.join(PROJ, "_fill", "token_sync139.log")
STATE = os.path.join(PROJ, "_fill", "token_sync139_state.json")
BAK_DIR = os.path.join(PROJ, "_backup", "token139")


def log(msg):
    line = "[%s] %s" % (datetime.datetime.now().strftime("%F %T"), msg)
    print(line, flush=True)
    try:
        os.makedirs(os.path.dirname(LOG), exist_ok=True)
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def normalize_basic(auth_str):
    s = (auth_str or "").strip()
    if not s:
        return ""
    if not s.lower().startswith("basic "):
        return "Basic " + s
    return "Basic " + s[6:].strip()


from lib.ft_safety import serialized_main

@serialized_main
def main():
    dry = "--dry" in sys.argv
    force = "--force" in sys.argv

    casx = CasxClient()
    ol = OpenListClient()

    st_c, accs = casx.request("GET", "/drive-accounts", timeout=30)
    acc_list = accs if isinstance(accs, list) else ((accs.get("items") or accs.get("data") or []) if isinstance(accs, dict) else [])
    m_acc = next((a for a in acc_list if a.get("enabled") and a.get("drive_type") == "cloud139"), None)
    if st_c != 200 or not m_acc:
        log(f"ERROR: 无法读取 CASX cloud139 账号 (status={st_c})")
        return 1

    acc_id = int(m_acc["id"])
    casx_cfg = dict(m_acc.get("config") or {})
    casx_auth = normalize_basic(casx_cfg.get("authorization") or "")
    casx_meta = decode_139_token_expiry(casx_auth)

    # 读取 OpenList /139 存储配置
    ol_resp = ol.request("GET", "/api/admin/storage/list", timeout=30)

    storages = (ol_resp.get("data") or {}).get("content") or []
    ol_139 = next((s for s in storages if s.get("mount_path") == "/139" and not s.get("disabled")), None)
    if not ol_139:
        log("WARN: OpenList 未找到启用中的 /139 存储挂载")
        return 1

    ol_add = json.loads(ol_139.get("addition") or "{}")
    ol_auth = normalize_basic(ol_add.get("authorization") or "")
    ol_meta = decode_139_token_expiry(ol_auth)

    summary = {
        "ts": time.strftime("%FT%T"),
        "casx": {k: v for k, v in casx_meta.items() if k != "acct_hash"},
        "openlist_139": {k: v for k, v in ol_meta.items() if k != "acct_hash"},
        "synced": False,
        "action": "none",
    }

    if not casx_meta.get("valid") or not ol_meta.get("valid"):
        log(f"WARN: 令牌解析不完整 casx={casx_meta.get('reason')} ol={ol_meta.get('reason')}")
        atomic_write_json(STATE, summary)
        return 1

    if casx_meta.get("acct_hash") != ol_meta.get("acct_hash"):
        log("SKIP: CASX 与 OpenList /139 并非同一手机号账号，拒绝跨号同步")
        summary["action"] = "skip_acct_mismatch"
        atomic_write_json(STATE, summary)
        return 0

    casx_days = casx_meta["days_left"]
    ol_days = ol_meta["days_left"]
    gain_days = round(ol_days - casx_days, 2)

    if not force and gain_days < 1.0:
        log(f"OK: 无需同步 | CASX 剩 {casx_days:.1f}天 ({casx_meta['exp_cst']}) | OpenList 剩 {ol_days:.1f}天")
        summary["action"] = "already_up_to_date"
        atomic_write_json(STATE, summary)
        return 0

    if not force and casx_days >= 14.0 and gain_days < 2.0:
        log(f"OK: CASX 令牌充裕 ({casx_days:.1f}天)，暂不切换")
        summary["action"] = "sufficient_ttl"
        atomic_write_json(STATE, summary)
        return 0

    # 同步前先验证 OpenList /139 实时列目录确实可用
    chk = ol.fs_list("/139/家庭影院", page=1, per_page=10, refresh=True)
    if chk.get("code") != 200:
        log(f"ERROR: OpenList /139 实时探测未通过 (code={chk.get('code')})，放弃同步")
        summary["action"] = "abort_ol_unhealthy"
        atomic_write_json(STATE, summary)
        return 1

    if dry:
        log(f"DRY-RUN: 将把 CASX #{acc_id} ({casx_meta['acct_masked']}) 令牌从 {casx_meta['exp_cst']} ({casx_days:.1f}d) 升级至 {ol_meta['exp_cst']} ({ol_days:.1f}d, +{gain_days:.1f}d)")
        summary["action"] = "dry_run_ready"
        atomic_write_json(STATE, summary)
        return 0

    # 权限 0600 备份旧配置以便故障秒级回滚
    os.makedirs(BAK_DIR, mode=0o700, exist_ok=True)
    bak_path = os.path.join(BAK_DIR, f"account{acc_id}_{time.strftime('%Y%m%dT%H%M%S')}.json")
    old_umask = os.umask(0o177)
    try:
        with open(bak_path, "w", encoding="utf-8") as bf:
            json.dump(
                {
                    "id": acc_id,
                    "name": m_acc.get("name"),
                    "enabled": bool(m_acc.get("enabled", True)),
                    "is_default": bool(m_acc.get("is_default", True)),
                    "config": casx_cfg,
                },
                bf,
                ensure_ascii=False,
                indent=1,
            )
        os.chmod(bak_path, 0o600)
    finally:
        os.umask(old_umask)

    new_cfg = dict(casx_cfg)
    new_cfg["authorization"] = ol_auth
    from lib.ft_env import account_name_139
    patch_body = {
        "name": m_acc.get("name") or account_name_139(),
        "config": new_cfg,
        "enabled": bool(m_acc.get("enabled", True)),
        "is_default": bool(m_acc.get("is_default", True)),
    }
    st_p, resp_p = casx.request("PATCH", f"/drive-accounts/{acc_id}", patch_body, timeout=45)
    if not (200 <= st_p < 300):
        log(f"ERROR: PATCH /drive-accounts/{acc_id} 失败 status={st_p}")
        summary["action"] = f"patch_failed_{st_p}"
        atomic_write_json(STATE, summary)
        return 1

    # 立即触发 CASX 官方账号在线探针验证
    st_pr, resp_pr = casx.request("POST", f"/drive-accounts/{acc_id}/probe", {}, timeout=60)
    probe_ok = (200 <= st_pr < 300) and (
        not isinstance(resp_pr, dict) or (resp_pr.get("runtime_status") in (None, "active") and not resp_pr.get("last_error"))
    )
    if not probe_ok:
        log(f"ERROR: 新令牌 probe 异常 ({st_pr})，立即自动回滚旧令牌！")
        rollback_body = dict(patch_body, config=casx_cfg)
        casx.request("PATCH", f"/drive-accounts/{acc_id}", rollback_body, timeout=45)
        casx.request("POST", f"/drive-accounts/{acc_id}/probe", {}, timeout=60)
        summary["action"] = "rolled_back"
        atomic_write_json(STATE, summary)
        return 1

    summary["synced"] = True
    summary["action"] = f"upgraded_+{gain_days}d"
    summary["casx"] = {k: v for k, v in ol_meta.items() if k != "acct_hash"}
    atomic_write_json(STATE, summary)
    log(
        f"SUCCESS: CASX #{acc_id} ({casx_meta['acct_masked']}) 令牌已自动续期同步: "
        f"{casx_meta['exp_cst']} ({casx_days:.1f}天) -> {ol_meta['exp_cst']} ({ol_days:.1f}天, +{gain_days:.1f}天)"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
