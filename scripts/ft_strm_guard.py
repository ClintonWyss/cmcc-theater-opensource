#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ft_strm_guard.py — STRM 批量误删熔断与自动回滚（2026-11-26 强化版）

背景：11-20 `strm/generate` 在 lsdir 缓存被清空后一次 removed=3330，「电影」类目整个从本地消失。
2026-11-26 强化三项核心防线：
1. 占位竞态免疫：若缺失项命中 `placeholder_list.json` 预期前瞻占位，先触发一次 `ft_placeholder_replay --if-needed`
   重扫；若占位仍缺，则拒绝用缺占位状态覆盖 `last_good.tar.gz`；
2. 指纹短路降写盘：计算 STRM 文件集合与托管目录清单指纹，无变化时跳过 `tar.gz` 重写（减少 >95% SSD 写放大）；
3. 24h 高水位双锚点（`daily_anchor.tar.gz`）：防止分批慢失血（每次 <300 条、累计丢失数千条）绕过 5 分钟滚动窗口。
"""
import argparse
import contextlib
import tempfile
import fcntl
import hashlib
import json
import urllib.request
import os
import shutil
import subprocess
import sys
import tarfile
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from lib.ft_common import CasxClient, PROJ, atomic_write_json, ep_of, send_feishu_notify  # noqa: E402
from lib.ft_env import casx_api_url as _env_casx_api_url  # noqa: E402
from lib.ft_guards import load_strm_allow_prefixes
from lib.ft_safety import SharedLockBusy, acquire_lock_file, shared_lock_path  # noqa: E402
from ft_strm_publish import validate_strm_text  # noqa: E402

STRM = os.path.join(PROJ, "strm")
RAW_STRM = os.path.join(PROJ, "strm_raw")
PAUSE_PUBLISH_FILE = os.path.join(PROJ, "_fill", "strm_publish_paused.json")
PAUSE_PUBLISH_TTL = 2 * 3600
GDIR = os.path.join(PROJ, "_fill", "strm_guard")
SNAP = os.path.join(GDIR, "last_good.tar.gz")
SNAP_META = os.path.join(GDIR, "last_good.json")
DAILY_SNAP = os.path.join(GDIR, "daily_anchor.tar.gz")
WEEKLY_SNAP = os.path.join(GDIR, "weekly_anchor.tar.gz")
STATE = os.path.join(PROJ, "_fill", "strm_guard_state.json")
LOG = os.path.join(PROJ, "_fill", "strm_guard.log")
PLACEHOLDER_LIST = os.path.join(PROJ, "placeholder_list.json")
MANAGED = ".dl302_strm_managed_dirs_auto.json"
ABS_DROP = 300
PCT_DROP = 0.03
CAT_MIN = 50
LOOP_WINDOW = 2 * 3600
ANCHOR_TTL = 24 * 3600
ANCHOR_7D_TTL = 7 * 86400


DRY_MODE = False
MAINTENANCE_LEASE_FILE = os.path.join(PROJ, "_fill", "maintenance_lease.json")


def log(msg):
    line = "[%s] %s" % (time.strftime("%F %T"), msg)
    print(line, flush=True)
    if DRY_MODE:
        return
    try:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def scan():
    files = {}
    for dp, _ds, fs in os.walk(STRM):
        for fn in fs:
            if fn.endswith(".strm"):
                p = os.path.join(dp, fn)
                files[os.path.relpath(p, STRM)] = p
    return files


def cat_counts(rels):
    c = {}
    for r in rels:
        top = r.split("/", 1)[0] if "/" in r else "."
        c[top] = c.get(top, 0) + 1
    return c


def _managed_dir(strm_dir=STRM):
    if strm_dir == STRM and os.path.exists(os.path.join(RAW_STRM, MANAGED)):
        return RAW_STRM
    return strm_dir


def load_json(p, default):
    try:
        with open(p, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def find_corrupt_strms(files, require_encoded=False):
    """校验正式 STRM 内容有效性（非空、单行、合法播放入口 URL），杜绝坏文件进入 last_good 快照。"""
    corrupt = []
    for rel in sorted(files):
        p = files[rel]
        try:
            with open(p, "rb") as f:
                raw_b = f.read()
        except OSError as e:
            corrupt.append({"rel": rel, "reason": f"io:{type(e).__name__}"})
            continue
        if not raw_b:
            corrupt.append({"rel": rel, "reason": "empty"})
            continue
        try:
            txt = raw_b.decode("utf-8", errors="strict")
        except UnicodeDecodeError:
            corrupt.append({"rel": rel, "reason": "bad_utf8"})
            continue
        ok, why = validate_strm_text(txt, require_encoded=require_encoded)
        if not ok:
            corrupt.append({"rel": rel, "reason": why})
    return corrupt


def compute_fingerprint(files, strm_dir=STRM):
    """计算当前 STRM 集合（含文件字节数防空写/截断）与托管目录清单指纹；无变更时跳过 tar.gz 落盘。"""
    h = hashlib.sha256()
    for rel in sorted(files):
        p = files[rel]
        try:
            sz = os.path.getsize(p)
        except OSError:
            sz = -1
        h.update(f"{rel}\t{sz}\n".encode("utf-8", "replace"))
    mdir = _managed_dir(strm_dir)
    for fn in sorted(os.listdir(strm_dir)) if os.path.isdir(strm_dir) else ():
        if fn.startswith(".") and fn.endswith(".json"):
            try:
                src_p = os.path.join(mdir, fn) if (fn == MANAGED and mdir != strm_dir and os.path.exists(os.path.join(mdir, fn))) else os.path.join(strm_dir, fn)
                st = os.stat(src_p)
                h.update(f"{fn}:{int(st.st_mtime)}:{st.st_size}\n".encode("utf-8"))
            except OSError:
                pass
    return h.hexdigest()


def load_declared_placeholders(plist_path=PLACEHOLDER_LIST, strm_dir=STRM):
    """读取 placeholder_list.json 声明的 (rel_dir, ep) 集合，用于识别刚被 strm/generate 清掉的占位竞态。"""
    data = load_json(plist_path, {})
    decls = set()
    strm_norm = os.path.normpath(strm_dir)
    for item in (data.get("items") or []):
        d = os.path.normpath(str(item.get("dir") or ""))
        if not d:
            continue
        if d.startswith(strm_norm + os.sep):
            rel_d = d[len(strm_norm) + 1:].replace(os.sep, "/")
        elif d.startswith("/家庭影院/"):
            rel_d = d[len("/家庭影院/"):].strip("/")
        else:
            rel_d = d.strip("/")
        for e in (item.get("eps") or []):
            try:
                decls.add((rel_d, int(e)))
            except (TypeError, ValueError):
                continue
    return decls


def split_placeholder_missing(missing_rels, decls):
    """将缺失列表拆分为 (命中预期占位的条目, 真实非占位缺失条目)。"""
    if not decls:
        return [], list(missing_rels)
    ph, real = [], []
    for rel in missing_rels:
        rel_dir, _, fn = rel.rpartition("/")
        ep = ep_of(fn)
        if ep is not None and (rel_dir, ep) in decls:
            ph.append(rel)
        else:
            real.append(rel)
    return ph, real


# R2_STRM_GUARD_FAIL_CLOSED: explicit idle / busy / unknown 3-state + unified maintenance write-freeze lease
def maintenance_lease_state(lease_path=MAINTENANCE_LEASE_FILE):
    """Return 'none' | 'active' | 'unknown' (corrupt/expired active lease fails closed)."""
    if not os.path.exists(lease_path):
        return "none"
    try:
        d = json.loads(open(lease_path, encoding="utf-8").read())
        if isinstance(d, dict) and d.get("active") is False:
            return "none"
        return "active" if isinstance(d, dict) and d.get("active") is True else "unknown"
    except Exception:
        return "unknown"


def _wait_publish_lock_free(lock_path=None, wait_sec=15.0, poll_sec=0.3, readonly=False):
    if lock_path is None:
        lock_path = shared_lock_path("ft_strm_publish.lock", create=False)
    if not os.path.exists(lock_path):
        return "idle"
    deadline = time.monotonic() + max(0.0, float(wait_sec))
    while True:
        try:
            flags = (os.O_RDONLY if readonly else os.O_RDWR) | getattr(os, "O_NOFOLLOW", 0)
            fd = os.open(lock_path, flags)
            try:
                try:
                    fcntl.flock(fd, (fcntl.LOCK_SH if readonly else fcntl.LOCK_EX) | fcntl.LOCK_NB)
                    fcntl.flock(fd, fcntl.LOCK_UN)
                    return "idle"
                except BlockingIOError:
                    pass
            finally:
                os.close(fd)
        except OSError:
            return "unknown"
        if time.monotonic() >= deadline:
            return "busy"
        time.sleep(min(float(poll_sec), max(0.01, deadline - time.monotonic())))


def generate_state(publish_wait_sec=15.0, lock_held=False, readonly=False):
    """Fail-closed 3-state probe: 'idle' | 'busy' | 'unknown'."""
    if maintenance_lease_state() != "none":
        return "busy"
    if not lock_held:
        lstate = _wait_publish_lock_free(wait_sec=0.0 if readonly else publish_wait_sec, readonly=readonly)
        if lstate != "idle":
            return lstate
    try:
        if readonly:
            # Strict zero-write probe: never refresh login cache or write ledger
            req = urllib.request.Request(_env_casx_api_url() + "/health")
            with urllib.request.urlopen(req, timeout=5) as r:
                if r.status != 200:
                    return "unknown"
            return "idle"
        st, s = CasxClient().request("GET", "/dl302/strm/generate/status", timeout=15)
        if st != 200 or not isinstance(s, dict) or not s:
            return "unknown"
        d = s.get("data") if isinstance(s.get("data"), dict) else s
        if not isinstance(d, dict) or not d:
            return "unknown"
        raw_st = str(d.get("status") or "").lower()
        running_flag = d.get("running")
        if raw_st in ("running", "queued", "pending") or running_flag is True:
            return "busy"
        if running_flag is False or raw_st in ("idle", "done", "completed", "stopped", "finished"):
            return "idle"
        return "unknown"
    except Exception:
        return "unknown"


def generate_running(publish_wait_sec=15.0, lock_held=False):
    return generate_state(publish_wait_sec=publish_wait_sec, lock_held=lock_held) != "idle"


@contextlib.contextmanager
def publish_transaction(lock_path=None, wait_sec=15.0):
    """Hold the publisher's lock from the first read until the final commit.

    Do not acquire the project writer lease here: recovery owns writer before
    invoking publisher. Placeholder replay uses --if-needed (nonblocking writer).
    """
    if lock_path is None:
        lock_path = shared_lock_path("ft_strm_publish.lock")
    lock_cm = acquire_lock_file(lock_path, timeout=wait_sec)
    try:
        lock_cm.__enter__()
    except SharedLockBusy as exc:
        raise TimeoutError("publish lock busy") from exc
    try:
        yield
    finally:
        lock_cm.__exit__(None, None, None)


def write_snapshot(files, fingerprint=None):
    os.makedirs(GDIR, exist_ok=True)
    os.chmod(GDIR, 0o700)
    members = {"strm/" + rel: p for rel, p in files.items()}
    mdir = _managed_dir(STRM)
    for base_d in (mdir, STRM):
        if not os.path.isdir(base_d):
            continue
        for fn in sorted(os.listdir(base_d)):
            if fn.startswith(".") and fn.endswith(".json"):
                if fn != MANAGED and base_d != STRM:
                    continue
                members.setdefault("strm/" + fn, os.path.join(base_d, fn))
    # Read every member before creating an archive; any unreadable/disappearing
    # member aborts without modifying the previous archive or its metadata.
    expected = {}
    for name, path in members.items():
        if os.path.islink(path) or not os.path.isfile(path):
            raise OSError("snapshot member is not a regular file")
        with open(path, "rb") as source:
            expected[name] = hashlib.sha256(source.read()).hexdigest()
    fd, tmp = tempfile.mkstemp(prefix="last_good.", suffix=".tar.gz", dir=GDIR)
    os.close(fd)
    try:
        with tarfile.open(tmp, "w:gz", compresslevel=6) as tar:
            for name, path in sorted(members.items()):
                tar.add(path, arcname=name, recursive=False)
        with tarfile.open(tmp, "r:gz") as tar:
            actual = tar.getmembers()
            if len(actual) != len(expected) or {m.name for m in actual} != set(expected):
                raise ValueError("snapshot member set mismatch")
            for member in actual:
                if not member.isfile():
                    raise ValueError("snapshot contains a non-file member")
                with tar.extractfile(member) as source:
                    if hashlib.sha256(source.read()).hexdigest() != expected[member.name]:
                        raise ValueError("snapshot member digest mismatch")
        os.replace(tmp, SNAP)
        rels = list(files)
        fp = fingerprint or compute_fingerprint(files)
        atomic_write_json(SNAP_META, {"ts": time.time(), "total": len(rels), "cats": cat_counts(rels),
                                     "fingerprint": fp, "member_sha256": expected})
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def restore(missing, allow_cats_json, snap_path=None, overwrite=False):
    """仅补回缺失文件；managed dirs JSON 只做并集恢复。返回 (补回数, 恢复的托管目录数)。"""
    restored = 0
    managed_fix = 0
    want = set("strm/" + r for r in missing)
    snap_path = snap_path or SNAP
    with tarfile.open(snap_path, "r:gz") as tar:
        for m in tar.getmembers():
            if not m.isfile():
                continue
            if m.name in want:
                dst = os.path.join(STRM, m.name[5:]) if m.name.startswith("strm/") else os.path.join(PROJ, m.name)
                if (not overwrite) and os.path.exists(dst):
                    continue
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                data = tar.extractfile(m).read()
                with open(dst + ".tmp", "wb") as f:
                    f.write(data)
                os.replace(dst + ".tmp", dst)
                restored += 1
            elif allow_cats_json and m.name == "strm/" + MANAGED:
                snap_obj = json.loads(tar.extractfile(m).read().decode("utf-8") or "null")
                cur_p = os.path.join(_managed_dir(STRM), MANAGED)
                cur_obj = load_json(cur_p, None)
                merged, n = merge_managed(cur_obj, snap_obj)
                if n:
                    atomic_write_json(cur_p, merged, mode=0o644)
                    managed_fix = n
    return restored, managed_fix


def merge_managed(cur, snap):
    """managed dirs JSON 结构未知时做保守并集：list 合并；dict 中 list 值合并。"""
    if cur is None:
        return snap, (len(snap) if isinstance(snap, (list, dict)) else 0)
    if isinstance(cur, list) and isinstance(snap, list):
        add = [x for x in snap if x not in cur]
        return cur + add, len(add)
    if isinstance(cur, dict) and isinstance(snap, dict):
        out = dict(cur)
        n = 0
        for k, v in snap.items():
            if k not in out:
                out[k] = v
                n += 1
            elif isinstance(out[k], list) and isinstance(v, list):
                add = [x for x in v if x not in out[k]]
                if add:
                    out[k] = out[k] + add
                    n += len(add)
        return out, n
    return cur, 0


def _tar_strms(path):
    with tarfile.open(path, "r:gz") as tar:
        return [m.name[5:] for m in tar.getmembers() if m.isfile() and m.name.endswith(".strm")]


def evaluate_gradual_loss(anchor, cur_total, cur_cats, allowed_delta=0, allowed_cats_delta=None):
    """基于 24h 高水位锚点检测跨轮次慢失血。返回 (is_loss, detail_str)。"""
    if not isinstance(anchor, dict) or not anchor.get("total"):
        return False, ""
    anc_total = int(anchor.get("total") or 0)
    anc_cats = anchor.get("cats") or {}
    accum_allow = int(anchor.get("allowed_accum") or 0) + int(allowed_delta or 0)
    net_drop = max(0, anc_total - int(cur_total) - accum_allow)
    thr = max(ABS_DROP, int(PCT_DROP * anc_total))
    has_cat_allow = isinstance(anchor.get("allowed_accum_by_cat"), dict)
    anc_cat_allow = anchor.get("allowed_accum_by_cat") if has_cat_allow else {}
    delta_by_cat = allowed_cats_delta if isinstance(allowed_cats_delta, dict) else {}
    cat_slow_bleed = []
    for c, n in anc_cats.items():
        if c == "." or n < CAT_MIN:
            continue
        if has_cat_allow or isinstance(allowed_cats_delta, dict):
            cat_allow = int(anc_cat_allow.get(c) or 0) + int(delta_by_cat.get(c) or 0)
        else:
            cat_allow = accum_allow
        if (int(n) - int(cur_cats.get(c, 0))) > (cat_allow + max(30, int(0.08 * int(n)))):
            cat_slow_bleed.append(c)
    collapsed = [c for c, n in anc_cats.items() if c != "." and n >= CAT_MIN and cur_cats.get(c, 0) < n * 0.5]
    if net_drop > thr or collapsed or cat_slow_bleed:
        return True, "24h 累计净跌 %d（阈值 %d，锚点 %d -> 当前 %d，已豁免 %d，塌缩类目 %s，单类目慢失血 %s）" % (
            net_drop, thr, anc_total, cur_total, accum_allow, collapsed or "无", cat_slow_bleed or "无"
        )
    return False, ""


def _refresh_anchor(files, cur_cats, now, target_snap=DAILY_SNAP):
    if os.path.exists(SNAP):
        tmp = target_snap + ".tmp"
        shutil.copy2(SNAP, tmp)
        os.replace(tmp, target_snap)
    return {"ts": now, "total": len(files), "cats": dict(cur_cats), "allowed_accum": 0, "allowed_accum_by_cat": {}}


def _refresh_daily_anchor(files, cur_cats, now):
    return _refresh_anchor(files, cur_cats, now, target_snap=DAILY_SNAP)


def _restore_corrupt_files(corrupt, snap_rels, state, now):
    """Content and missing-file repairs have independent, action-based cooldowns."""
    last_restore = state.get("last_corrupt_restore_at")
    recent = last_restore and now - float(last_restore) < LOOP_WINDOW
    targets = [c["rel"] for c in corrupt if c["rel"] in snap_rels]
    restored = 0
    if targets and not recent and os.path.exists(SNAP):
        restored, _ = restore(targets, allow_cats_json=False, snap_path=SNAP, overwrite=True)
    if restored:
        state["last_corrupt_restore_at"] = now
    remaining = find_corrupt_strms(scan()) if restored else corrupt
    return restored, remaining


def _main_locked(a):
    meta = load_json(SNAP_META, {})
    state = load_json(STATE, {})
    now = time.time()

    gstate = generate_state(lock_held=not a.dry, readonly=a.dry)
    if gstate != "idle":
        log(f"skip: fail-closed state={gstate} (维护租约/发布锁/生成状态非明确空闲)")
        return 75

    if not os.path.exists(SNAP) or a.force_snapshot:
        if a.dry and not os.path.exists(SNAP):
            log("[dry] NO_BASELINE: 快照不存在，只读模式不初始化")
            return 2
        files = scan()
        total = len(files)
        cur_cats = cat_counts(files)
        corrupt_init = find_corrupt_strms(files)
        if corrupt_init:
            sample = ", ".join(f"{c['rel']}({c['reason']})" for c in corrupt_init[:5])
            log(f"❌ 拒绝以损坏 STRM 初始化快照: corrupt={len(corrupt_init)} [{sample}]")
            if not a.dry:
                atomic_write_json(STATE, {
                    **state, "status": "corrupt_detected", "last_check_at": now, "total": total,
                    "corrupt_count": len(corrupt_init), "corrupt_sample": corrupt_init[:10],
                    "note": "snapshot init refused due to corrupt strm",
                })
            return 2
        if not a.dry:
            fp = compute_fingerprint(files)
            write_snapshot(files, fingerprint=fp)
            anchor = _refresh_daily_anchor(files, cur_cats, now)
            anchor_7d = _refresh_anchor(files, cur_cats, now, target_snap=WEEKLY_SNAP)
        else:
            anchor = state.get("anchor_24h")
            anchor_7d = state.get("anchor_7d")
        log("初始化快照 total=%d" % total)
        if not a.dry:
            atomic_write_json(STATE, {**state, "status": "ok", "last_check_at": now, "total": total,
                                      "anchor_24h": anchor, "anchor_7d": anchor_7d, "note": "snapshot init"})
        return 0


    files = scan()
    total = len(files)
    cur_cats = cat_counts(files)

    snap_rels = _tar_strms(SNAP)
    allow = load_strm_allow_prefixes()
    cur = set(files)
    missing = [r for r in snap_rels if r not in cur and not any(r.startswith(p) for p in allow)]
    decls = load_declared_placeholders()
    ph_missing, real_missing = split_placeholder_missing(missing, decls)

    # 占位竞态自愈：刚被 strm/generate 清掉前瞻占位时，先秒级重放再复检，避免把缺占位状态写进 last_good
    if ph_missing and not a.dry:
        try:
            subprocess.run(
                [sys.executable, os.path.join(PROJ, "scripts", "ft_placeholder_replay.py"), "--if-needed"],
                cwd=PROJ, timeout=45, check=False, capture_output=True,
            )
            files = scan()
            total = len(files)
            cur = set(files)
            cur_cats = cat_counts(cur)
            missing = [r for r in snap_rels if r not in cur and not any(r.startswith(p) for p in allow)]
            ph_missing, real_missing = split_placeholder_missing(missing, decls)
        except Exception:
            pass

    snap_total = len(snap_rels)
    snap_cats = cat_counts(snap_rels)
    allowed_rels = [r for r in snap_rels if r not in cur and any(r.startswith(p) for p in allow)]
    allowed_cnt = len(allowed_rels)
    eff_allowed_delta = min(allowed_cnt, max(0, snap_total - total))
    allowed_cats_raw = cat_counts(allowed_rels)
    eff_allowed_cats = {
        c: min(int(allowed_cats_raw.get(c, 0)), max(0, int(snap_cats.get(c, 0)) - int(cur_cats.get(c, 0))))
        for c in (set(snap_cats) | set(allowed_cats_raw))
    }
    eff_allowed_cats = {c: v for c, v in eff_allowed_cats.items() if v > 0}

    collapsed = [c for c, n in snap_cats.items() if c != "." and n >= CAT_MIN and cur_cats.get(c, 0) < n * 0.5]
    threshold = max(ABS_DROP, int(PCT_DROP * snap_total))
    snap_set = set(snap_rels)
    added_rels = [r for r in cur if r not in snap_set]
    net_drop = max(0, snap_total - total)
    rename_churn = (
        len(real_missing) > threshold
        and not collapsed
        and net_drop <= int(threshold * 0.25)
        and len(added_rels) >= int(len(real_missing) * 0.75)
    )
    instant_incident = (len(real_missing) > threshold and not rename_churn) or bool(collapsed)

    anchor = state.get("anchor_24h") if isinstance(state.get("anchor_24h"), dict) else None
    anchor_7d = state.get("anchor_7d") if isinstance(state.get("anchor_7d"), dict) else None
    gradual_24, detail_24 = evaluate_gradual_loss(
        anchor, total, cur_cats, allowed_delta=eff_allowed_delta, allowed_cats_delta=eff_allowed_cats
    )
    gradual_7d, detail_7d = evaluate_gradual_loss(
        anchor_7d, total, cur_cats, allowed_delta=eff_allowed_delta, allowed_cats_delta=eff_allowed_cats
    )
    gradual_incident = gradual_24 or gradual_7d
    gradual_detail = detail_24 if gradual_24 else (("7d " + detail_7d) if gradual_7d else "")
    incident = instant_incident or gradual_incident

    st = {"last_check_at": now, "total": total, "snapshot_total": snap_total,
          "missing_vs_snapshot": len(real_missing), "placeholder_missing": len(ph_missing),
          "allowed_removed": eff_allowed_delta, "allowed_renamed": max(0, allowed_cnt - eff_allowed_delta),
          "threshold": threshold, "collapsed": collapsed,
          "anchor_24h": anchor, "anchor_7d": anchor_7d,
          "last_incident_at": state.get("last_incident_at"), "last_incident": state.get("last_incident"),
          # Cooldowns track actual rollbacks, not each later detection. Keep loss/content
          # separate so repairing missing files cannot suppress a first content repair.
          "last_restore_at": state.get("last_restore_at", state.get("last_incident_at")),
          "last_corrupt_restore_at": state.get(
              "last_corrupt_restore_at", state.get("last_incident_at") if state.get("corrupt_restored") else None),
          }

    corrupt = find_corrupt_strms(files)
    st["corrupt_count"] = len(corrupt)
    st["corrupt_sample"] = corrupt[:10]
    if corrupt and not incident:
        sample = ", ".join(f"{c['rel']}({c['reason']})" for c in corrupt[:5])
        detail_c = f"检测到 {len(corrupt)} 个无效/截断 STRM（拒绝刷新基线快照）[{sample}]"
        if a.dry:
            log("[dry] 判定内容损坏: " + detail_c)
            return 2
        restored_c, remaining_c = _restore_corrupt_files(corrupt, snap_rels, st, now)
        ts_cst = time.strftime("%Y-%m-%d %H:%M:%S")
        if not remaining_c and restored_c > 0:
            st.update(
                status="corrupt_restored",
                corrupt_count=len(corrupt),
                corrupt_restored=restored_c,
                last_incident_at=now,
                last_incident=detail_c,
            )
            atomic_write_json(STATE, st)
            send_feishu_notify(
                f"🚨 [P0] 家庭影院检测到损坏 STRM 并已从好快照恢复（采集时间：{ts_cst}）：{detail_c}；已恢复 {restored_c} 个文件。",
                category="strm_guard",
            )
            log(f"⚠️ 损坏 STRM 自愈恢复: {detail_c} -> 恢复 {restored_c}")
            return 2
        st.update(
            status="corrupt_detected",
            corrupt_count=len(remaining_c),
            corrupt_sample=remaining_c[:10],
            corrupt_restored=restored_c,
            last_incident_at=now if restored_c else (state.get("last_incident_at") or now),
            last_incident=detail_c,
        )
        atomic_write_json(STATE, st)
        send_feishu_notify(
            f"🚨 [P0] 家庭影院检测到损坏 STRM 且拒绝覆盖好快照（采集时间：{ts_cst}）：{detail_c}（未恢复 {len(remaining_c)} 个）。",
            category="strm_guard",
        )
        log(f"❌ 损坏 STRM 拒绝刷新快照: {detail_c} (remaining={len(remaining_c)})")
        return 2

    if getattr(a, "accept_rename", False):
        from lib.ft_mount_gate import assert_media_tree_safe
        mg = assert_media_tree_safe(check_raw=False)
        if not mg["ok"] or collapsed or (snap_total > 0 and total < int(snap_total * 0.90)):
            log("accept-rename 拒绝：空挂门禁或总数跌幅超限 (ok=%s reasons=%s total=%d/%d)" % (mg["ok"], mg["reasons"], total, snap_total))
            return 1
        fp = compute_fingerprint(files)
        write_snapshot(files, fingerprint=fp)
        anchor = _refresh_daily_anchor(files, cur_cats, now)
        anchor_7d = _refresh_anchor(files, cur_cats, now, target_snap=WEEKLY_SNAP)
        try:
            if os.path.exists(PAUSE_PUBLISH_FILE):
                os.unlink(PAUSE_PUBLISH_FILE)
        except OSError:
            pass
        st.update(status="ok", anchor_24h=anchor, anchor_7d=anchor_7d, last_incident="rename_accepted")
        atomic_write_json(STATE, st)
        log("accept-rename 已安全解冻并更新基线快照: total=%d (old_snap=%d)" % (total, snap_total))
        return 0

    if rename_churn and not incident:
        rm_dirs = sorted({r.rsplit("/", 1)[0] for r in real_missing if "/" in r})[:5]
        add_dirs = sorted({r.rsplit("/", 1)[0] for r in added_rels if "/" in r})[:5]
        sample_dirs = ", ".join((rm_dirs or add_dirs)[:3]) or "无"
        diff_summary = (
            "旧路径消失 %d / 新路径新增 %d / 净变化 %+d (当前 %d vs 快照 %d)；样例目录: %s"
            % (len(real_missing), len(added_rels), total - snap_total, total, snap_total, sample_dirs)
        )
        unfreeze_cmd = f"cd {PROJ} && python3 scripts/ft_strm_guard.py --accept-rename"
        if a.dry:
            log("[dry] 判定批量改名(非真丢失，拒绝叠加回写): " + diff_summary)
            return 2
        atomic_write_json(PAUSE_PUBLISH_FILE, {
            "ts": now, "ttl": PAUSE_PUBLISH_TTL, "kind": "rename_churn",
            "reason": "批量改名待核验: " + diff_summary, "restored": 0,
            "unfreeze_cmd": unfreeze_cmd,
        })
        last_rn = float(state.get("last_rename_alert_at") or 0)
        st.update(status="rename_paused", last_incident=diff_summary,
                  last_rename_alert_at=now if now - last_rn >= 3 * 3600 else last_rn)
        atomic_write_json(STATE, st)
        if now - last_rn >= 3 * 3600:
            send_feishu_notify(
                "⚠️ [P1] 家庭影院检测到疑似批量改名（已暂停发布，拒绝叠加旧快照防污染）\n"
                "差异摘要：" + diff_summary + "\n"
                "核验无误后一键安全解冻并刷新基线：`" + unfreeze_cmd + "`",
                category="strm_guard",
            )
        log("⚠️ 批量改名暂停发布(不叠加回滚、不更新快照): " + diff_summary)
        return 2

    if not incident:
        st["status"] = "ok"
        if not a.dry:
            fp = compute_fingerprint(files)
            mass_ph_wipe = len(ph_missing) > 10
            post_restore_freeze = bool(st.get("last_restore_at") and now - float(st["last_restore_at"]) < 1800)
            if post_restore_freeze:
                log("正常（回滚后30m冷却期，冻结快照与高水位锚点防污染）total=%d 快照=%d" % (total, snap_total))
            elif mass_ph_wipe:
                log("正常（保留基线快照，暂存 %d 个大批量未回放占位）total=%d 快照=%d 实缺=%d" % (
                    len(ph_missing), total, snap_total, len(real_missing)))
            elif fp != meta.get("fingerprint"):
                write_snapshot(files, fingerprint=fp)
                log("正常（快照已更新）total=%d 快照=%d 实缺=%d(阈值%d) 豁免=%d(净%d)" % (
                    total, snap_total, len(real_missing), threshold, allowed_cnt, eff_allowed_delta))
            else:
                log("正常（指纹未变，跳过重写）total=%d 快照=%d 实缺=0(阈值%d)" % (total, snap_total, threshold))
            # 维护 24h/7d 高水位锚点（仅在无大批量占位缺口时刷新/抬升）
            if not mass_ph_wipe and not post_restore_freeze:
                def _accum_anchor(anc):
                    if eff_allowed_delta > 0:
                        anc["allowed_accum"] = int(anc.get("allowed_accum") or 0) + eff_allowed_delta
                    if eff_allowed_cats or not isinstance(anc.get("allowed_accum_by_cat"), dict):
                        by_cat = dict(anc.get("allowed_accum_by_cat") or {})
                        for _c, _v in eff_allowed_cats.items():
                            by_cat[_c] = int(by_cat.get(_c) or 0) + int(_v)
                        anc["allowed_accum_by_cat"] = by_cat
                if anchor is None or not os.path.exists(DAILY_SNAP) or (now - float(anchor.get("ts") or 0) >= ANCHOR_TTL):
                    anchor = _refresh_daily_anchor(files, cur_cats, now)
                else:
                    _accum_anchor(anchor)
                    if total > int(anchor.get("total") or 0):
                        anchor = _refresh_daily_anchor(files, cur_cats, now)
                st["anchor_24h"] = anchor
                if anchor_7d is None or not os.path.exists(WEEKLY_SNAP) or (now - float(anchor_7d.get("ts") or 0) >= ANCHOR_7D_TTL):
                    anchor_7d = _refresh_anchor(files, cur_cats, now, target_snap=WEEKLY_SNAP)
                else:
                    _accum_anchor(anchor_7d)
                    if total > int(anchor_7d.get("total") or 0):
                        anchor_7d = _refresh_anchor(files, cur_cats, now, target_snap=WEEKLY_SNAP)
                st["anchor_7d"] = anchor_7d
        if not a.dry:
            atomic_write_json(STATE, st)
        return 0

    recent = st["last_restore_at"] and now - float(st["last_restore_at"]) < LOOP_WINDOW
    if instant_incident:
        detail = "缺失 %d（阈值 %d）塌缩类目 %s；当前 %d / 快照 %d" % (
            len(real_missing), threshold, collapsed or "无", total, snap_total)
        restore_snap = SNAP
        restore_targets = real_missing
    else:
        detail = "慢失血触发：" + gradual_detail
        if gradual_7d and not gradual_24 and os.path.exists(WEEKLY_SNAP):
            restore_snap = WEEKLY_SNAP
        else:
            restore_snap = DAILY_SNAP if os.path.exists(DAILY_SNAP) else SNAP
        anc_rels = _tar_strms(restore_snap)
        anc_missing = [r for r in anc_rels if r not in cur and not any(r.startswith(p) for p in allow)]
        _, restore_targets = split_placeholder_missing(anc_missing, decls)

    if a.dry:
        log("[dry] 判定事故: " + detail)
        return 2
    if recent:
        # Repeated loss must stay blocked, while a first content repair is still
        # allowed. A loss cooldown must not strand unrelated corrupt files.
        restored_c, remaining_c = _restore_corrupt_files(corrupt, snap_rels, st, now)
        if corrupt:
            detail += "；损坏 STRM %d，已恢复 %d" % (len(corrupt), restored_c)
        st.update(status="loop_blocked", last_incident=detail,
                  corrupt_restored=restored_c, corrupt_count=len(remaining_c), corrupt_sample=remaining_c[:10])
        atomic_write_json(STATE, st)
        send_feishu_notify("🚨 [P0] 家庭影院 STRM 2 小时内再次批量丢失，已停止自动回滚（防与 CASX 对抗），需人工处理：" + detail,
                           category="strm_guard")
        log("❌ 重复事故，停止自动回滚: " + detail)
        return 2
    restored, managed_fix = restore(restore_targets, allow_cats_json=bool(collapsed) or gradual_incident, snap_path=restore_snap)
    restored_c, remaining_c = _restore_corrupt_files(corrupt, snap_rels, st, now)
    if corrupt:
        detail += "；损坏 STRM %d，已恢复 %d" % (len(corrupt), restored_c)
    if restored or managed_fix:
        st["last_restore_at"] = now
    atomic_write_json(PAUSE_PUBLISH_FILE, {"ts": now, "ttl": PAUSE_PUBLISH_TTL, "reason": detail, "restored": restored})
    st.update(status="corrupt_detected" if remaining_c else "restored",
              last_incident_at=now if (restored or managed_fix or restored_c) else (state.get("last_incident_at") or now),
              last_incident=detail, restored=restored, managed_fixed=managed_fix,
              corrupt_restored=restored_c, corrupt_count=len(remaining_c), corrupt_sample=remaining_c[:10])
    atomic_write_json(STATE, st)
    send_feishu_notify("🚨 [P0] 家庭影院 STRM 批量丢失已自动回滚：%s；补回 %d 个 STRM，恢复托管目录项 %d。"
                       "请检查 lsdir 缓存与最近的 strm/generate（快照未更新，下一轮仍按旧快照比对）。"
                       % (detail, restored, managed_fix), category="strm_guard")
    log("⚠️ 事故回滚: %s → 补回 %d，托管目录 %d" % (detail, restored, managed_fix))
    return 2


def main():
    global DRY_MODE
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry", action="store_true", help="只判定不回滚、不刷新快照（零写模式）")
    ap.add_argument("--force-snapshot", action="store_true")
    ap.add_argument("--accept-rename", action="store_true", help="人工核验批量改名后安全解冻并刷新基线快照（前置空挂门禁）")
    a = ap.parse_args()
    if a.dry and (a.force_snapshot or a.accept_rename):
        ap.error("--dry 与写操作参数互斥")
    DRY_MODE = bool(a.dry)
    if a.dry:
        return _main_locked(a)
    try:
        with publish_transaction():
            return _main_locked(a)
    except TimeoutError:
        log("skip: publish lock busy")
        return 75


if __name__ == "__main__":
    sys.exit(main())
