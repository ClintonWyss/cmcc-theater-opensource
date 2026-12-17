#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ft_nas_alert.py v3.0 — 先自愈后告警 + P0/P1/P2 三级分层状态快照生成器（零外部通知调用，只写本地发件箱）

隔离设计：
- 本脚本运行在服务端本机，不直接持有外部告警凭据或调用外部通知接口。
- 每 3 小时（及晨间串行 DAG 末尾 `--from-cache`）执行健康巡检：
  1) 检出可自愈的 P1 异常时，优先触发对应自愈脚本（受时间预算保护），再复查一次巡检；已治愈项 100% 静默并记入 `_fill/autoheal_history.jsonl`。
  2) 严格按 P0 / P1 / P2 分级与 2 轮防抖过滤：
     - P0（服务挂死/Token告急/容量/播放探针/❌错误）：立即或连续 2 轮写入发件箱；
     - P1（可自愈/自动收敛项）：自愈失败且连续 2 轮仍存在才升级入队；
     - P2（139 平台单方屏蔽 cloud_restricted、全网进度限时未完、异体积多版本待核对）：永久不触发实时告警，汇总至周日晚报。
  3) 仅将结构化告警快照原子写入 `_fill/nas_alert_state.json`，由控制端守护 (`scripts/client/ft_health_guard.py`) 或 Web 管理台消费投递。
"""
import fcntl
import datetime
import json
import os
import re
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from lib.ft_common import PROJ, atomic_write_json
from lib.ft_safety import load_policy

STATE = os.path.join(PROJ, "_fill", "nas_alert_state.json")
LOG = os.path.join(PROJ, "_fill", "nas_alert.log")
HC_LOG = os.path.join(PROJ, "_fill", "healthcheck_last.log")
AUTOHEAL_LOG = os.path.join(PROJ, "_fill", "autoheal_history.jsonl")
STALE_SCAN_JSON = os.path.join(PROJ, "_fill", "stale_scan.json")
L3_BREAKER_STATE = os.path.join(PROJ, "_fill", "l3_breaker_state.json")
HEALTH_SNAPSHOT_JSON = os.path.join(PROJ, "_fill", "ft_health_snapshot.json")
L3_BREAKER_WINDOW_SEC = 86400
L3_BREAKER_MAX_ATTEMPTS = 2
UTF8_ENV = dict(os.environ, PYTHONUTF8="1", LANG="C.UTF-8", LC_ALL="C.UTF-8")

AUTO_HEAL_BUDGET_SECONDS = 240
FAST_RECHECK_DELAY_SECONDS = 45

# 巡检项 -> (自愈命令, 单项超时秒, 标签)
AUTO_HEALERS = {
    "任务封禁(shareurl_ban)": (
        ["/usr/bin/python3", os.path.join(PROJ, "scripts", "ft_unban.py"), "--limit", "30"],
        150,
        "ft_unban",
    ),
    "追更静默断更": (
        ["/usr/bin/python3", os.path.join(PROJ, "scripts", "ft_unban.py"), "--limit", "30"],
        150,
        "ft_unban",
    ),
    "追更体检": (
        ["/usr/bin/python3", os.path.join(PROJ, "scripts", "ft_unban.py"), "--limit", "30"],
        150,
        "ft_unban",
    ),
    "追剧联动名单": (
        ["/usr/bin/python3", os.path.join(PROJ, "scripts", "ft_workflow_sync.py"), "--force"],
        45,
        "ft_workflow_sync",
    ),
    "网易爆米花体验闭环": (
        ["/usr/bin/python3", os.path.join(PROJ, "scripts", "ft_filmly_normalizer.py")],
        60,
        "ft_filmly_normalizer",
    ),
    "占位 STRM 重放": (
        ["/usr/bin/python3", os.path.join(PROJ, "scripts", "ft_placeholder_replay.py"), "--if-needed"],
        45,
        "ft_placeholder_replay",
    ),
    "STRM生成与自动回补": (
        ["/usr/bin/python3", os.path.join(PROJ, "scripts", "ft_strm_recover.py"), "--apply"],
        90,
        "ft_strm_recover",
    ),
    "影院库纯净度": (
        ["/usr/bin/python3", os.path.join(PROJ, "scripts", "ft_media_cleaner.py"), "--apply"],
        60,
        "ft_media_cleaner",
    ),
    "孤儿 STRM": (
        ["/usr/bin/python3", os.path.join(PROJ, "scripts", "ft_placeholder_manager.py")],
        90,
        "ft_placeholder_manager",
    ),
    "占位影子/孤儿": (
        ["/usr/bin/python3", os.path.join(PROJ, "scripts", "ft_placeholder_manager.py")],
        90,
        "ft_placeholder_manager",
    ),
}

P0_IMMEDIATE_ITEMS = frozenset({
    "CASX API 健康",
    "139 云盘容量与令牌",
    "磁盘水位",
    "STRM 生成器",
    "播放探针(24h新增)",
})

P0_DEBOUNCED_ITEMS = frozenset({
    "CASX 可服务性",
    "IPv6播放入口",
    "云端快照完整性",
    "专职 WebDAV(ft-webdav)",
})


def log(msg):
    line = "[%s] %s" % (time.strftime("%F %T"), msg)
    try:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def append_autoheal_history(records):
    if not records:
        return
    try:
        os.makedirs(os.path.dirname(AUTOHEAL_LOG), exist_ok=True)
        with open(AUTOHEAL_LOG, "a", encoding="utf-8") as f:
            for rec in records:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except OSError:
        pass


def load_state():
    try:
        with open(STATE, encoding="utf-8") as _f:
            return json.load(_f)
    except Exception:
        return {}


def parse_warn_name(line):
    body = str(line or "").lstrip("⚠️❌ \t")
    return body.split(":")[0].split("  ")[0].strip()


def extract_warns(out):
    raw = [ln.strip() for ln in str(out or "").splitlines() if ln.strip().startswith(("⚠️", "❌"))]
    warns, seen = [], set()
    for ln in raw:
        name = parse_warn_name(ln)
        if name in seen:
            continue
        seen.add(name)
        warns.append(ln)
    return warns


def classify_warn(name, line, stale_scan_age_hours=None):
    """返回 (tier, debounce_rounds)：
    - ("P2", 0): 仅汇总至周报，永不触发实时飞书告警；
    - ("P0", 1): 立即推送实时飞书告警；
    - ("P0", 2): 瞬态敏感核心项，连续 2 轮异常即推送；
    - ("P1", 2): 可自愈/自动收敛项，自愈后仍连续 2 轮异常才升级推送。
    """
    text = str(line or "").strip()
    is_err = text.startswith("❌")

    # P2: 平台单方屏蔽 / 限时轮检正常推进 / 异体积多版本台账（均不属实时故障）
    if not is_err:
        if (
            name == "正片内容可用性"
            and "其他已知异常0" in text
            and "本轮待核实0" in text
            and "轮检已过期" not in text
            and "最新轮检未完成" not in text
            and "不可用" not in text
        ):
            return ("P2", 0)
        if (
            name == "全网进度轮检"
            and "待核实" in text
            and "不可用" not in text
            and (stale_scan_age_hours is None or stale_scan_age_hours <= 36.0)
        ):
            return ("P2", 0)
        if (
            name == "重复/多版本审计"
            and "无同体积重复" in text
            and "未更新" not in text
            and "缺少" not in text
            and "异常" not in text
        ):
            return ("P2", 0)
        if name == "LD源RSS监听" and ("CF 403" in text or "连续拉取失败" in text):
            return ("P2", 0)
        if name == "LLM名实校验门控":
            return ("P2", 0)

    # This item already applies a 30-minute grace or terminal retry budget.
    if name == "追更重试闭环":
        if "已暂停观察" in text and "需人工处理=0" in text:
            return ("P2", 0)
        return ("P1", 1)
    if name == "追更滞后监控" and "P2周报" in text and "整季/合集计数差" in text:
        return ("P2", 0)
    if name == "外部源停滞巡检" and "P2周报" in text and "整季/合集计数差" in text:
        return ("P2", 0)
    if name == "外部源停滞巡检" and ("需处理 0 部" in text or ("P2 观察" in text and "需处理" not in text) or ("P2观察" in text and "需处理 0" in text)):
        return ("P2", 0)
    if is_err or name in P0_IMMEDIATE_ITEMS:
        return ("P0", 1)
    if name in P0_DEBOUNCED_ITEMS:
        return ("P0", 2)
    return ("P1", 2)


def _load_structured_health_map(path="/tmp/ft_health.json", max_age_seconds=1800):
    try:
        with open(path, encoding="utf-8") as _f:
            data = json.load(_f)
        if data.get("complete") is not True:
            return {}
        if abs(time.time() - float(data.get("generated_at") or 0)) > max_age_seconds:
            return {}
        out = {}
        for r in (data.get("results") or []):
            if isinstance(r, dict) and r.get("item"):
                out[str(r["item"]).strip()] = r
        return out
    except Exception:
        return {}


def evaluate_tiered_warns(warns, prev_streaks=None, stale_scan_age_hours=None, structured_map=None):
    """基于 P0/P1/P2 分级与连续轮次防抖，筛选真正需要推飞书的告警列表。"""
    prev = prev_streaks if isinstance(prev_streaks, dict) else {}
    escalated = []
    p2_items = []
    debounced = []
    new_streaks = {}

    meta_lines = []
    for line in (warns or []):
        name = parse_warn_name(line)
        if name == "晨间编排状态" and not str(line or "").strip().startswith("❌"):
            meta_lines.append(line)
            continue
        srec = (structured_map or {}).get(name) if isinstance(structured_map, dict) else None
        if isinstance(srec, dict) and srec.get("tier") in ("P0", "P1", "P2"):
            stier = srec["tier"]
            if stier == "P2":
                if name == "全网进度轮检" and stale_scan_age_hours is not None and stale_scan_age_hours > 36.0:
                    tier, need_rounds = ("P1", 2)
                else:
                    tier, need_rounds = ("P2", 0)
            elif stier == "P0":
                need_rounds = 1 if (srec.get("level") == "err" or name in P0_IMMEDIATE_ITEMS) else 2
                tier = "P0"
            else:
                tier, need_rounds = ("P1", 1 if name == "追更重试闭环" else 2)
        else:
            tier, need_rounds = classify_warn(name, line, stale_scan_age_hours=stale_scan_age_hours)
        if tier == "P2":
            p2_items.append(line)
            continue
        streak = int(prev.get(name) or 0) + 1
        new_streaks[name] = streak
        if streak >= max(1, int(need_rounds)):
            escalated.append(line)
        else:
            debounced.append({"item": name, "tier": tier, "streak": streak, "need": need_rounds, "line": line})

    # 若无任何真实 P0/P1 异常，且晨间编排本身无失败/阻塞阶段（仅因 P2 发现项如 cloud_restricted 降级），
    # 则晨间编排状态随同降为 P2，防止 P2 项借壳元告警绕过静音滤网。
    live_bad_names = {parse_warn_name(w) for w in escalated} | {d["item"] for d in debounced}
    has_real_non_p2 = bool(escalated or debounced)
    for line in meta_lines:
        name = parse_warn_name(line)
        srec = (structured_map or {}).get(name) if isinstance(structured_map, dict) else None
        meta_detail = str((srec or {}).get("detail") or "").strip()
        if not meta_detail and "|" in str(line or ""):
            meta_detail = str(line).rsplit("|", 1)[1].strip()
        meta_steps = {x.strip() for x in meta_detail.split(",") if x.strip()}
        only_hc_finding = bool(meta_steps) and meta_steps <= {"8a.healthcheck"}
        only_resolved_audit_or_hc = (
            bool(meta_steps)
            and meta_steps <= {"7h.content_audit", "8a.healthcheck"}
            and ("正片内容可用性" not in live_bad_names)
            and (not escalated)
        )
        if ("阶段失败/阻塞0" in str(line or "")) and (
            ((not has_real_non_p2) and (bool(p2_items) or only_hc_finding))
            or only_resolved_audit_or_hc
        ):
            p2_items.append(line)
            continue
        tier, need_rounds = classify_warn(name, line, stale_scan_age_hours=stale_scan_age_hours)
        streak = int(prev.get(name) or 0) + 1
        new_streaks[name] = streak
        if streak >= max(1, int(need_rounds)):
            escalated.append(line)
        else:
            debounced.append({"item": name, "tier": tier, "streak": streak, "need": need_rounds, "line": line})

    return {
        "escalated": escalated,
        "p2_items": p2_items,
        "debounced": debounced,
        "new_streaks": new_streaks,
    }


def _stale_scan_age_hours():
    try:
        if os.path.exists(STALE_SCAN_JSON):
            return (time.time() - os.path.getmtime(STALE_SCAN_JSON)) / 3600.0
    except OSError:
        pass
    return None


def get_health_output(force_live=False):
    if (not force_live) and ("--from-cache" in sys.argv):
        try:
            with open("/tmp/ft_health.json", encoding="utf-8") as _f:
                cached = json.load(_f)
            if cached.get("complete") is True and 0 <= time.time() - float(cached.get("generated_at") or 0) < 1800:
                results = cached["results"]
                bad = [r for r in results if r.get("level") != "ok"]
                lines = [
                    ("%s %s  %s%s" % (
                        {"ok": "✅", "warn": "⚠️", "err": "❌"}[r["level"]],
                        r["item"],
                        r["verdict"],
                        ("  | " + str(r["detail"])) if r.get("detail") else "",
                    ))
                    for r in results
                ]
                lines.append("=== 小结：%d 项检查，%d 项需关注 ===" % (len(results), len(bad)))
                return (1 if bad else 0), "\n".join(lines)
        except (OSError, ValueError, KeyError, TypeError):
            pass
    try:
        p = subprocess.run(
            ["/usr/bin/python3", "-X", "utf8", os.path.join(PROJ, "scripts", "ft_healthcheck.py")],
            cwd=PROJ, capture_output=True, text=True, timeout=900, env=UTF8_ENV,
        )
        out = (p.stdout or "") + (p.stderr or "")
        try:
            with open(HC_LOG, "w", encoding="utf-8") as f:
                f.write(out)
        except OSError:
            pass
        return p.returncode, out
    except Exception as e:
        return 255, f"EXC {type(e).__name__}: {e}"


def _healer_precondition_ok(name, line):
    """精准前置条件匹配：消除非 ban 告警盲调 ft_unban 或缺失=0 盲调 ft_strm_recover 的空转。"""
    txt = str(line or "")
    if name == "追更静默断更":
        return "源死" in txt
    if name == "追更体检":
        return "EXPIRED" in txt
    if name == "STRM生成与自动回补":
        return "已确认缺失0" not in txt and "已证实缺失0" not in txt
    return True


def _load_l3_breaker(path=L3_BREAKER_STATE):
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {"entries": {}}
    except Exception:
        return {"entries": {}}


def _check_and_record_l3_breaker(item, tag, now_ts, *, record=False, path=L3_BREAKER_STATE):
    """滑动 24h 内同一 (item, healer) 自动恢复 >=2 次仍复发即硬熔断，禁止继续重启/自愈止痛。"""
    data = _load_l3_breaker(path)
    entries = data.setdefault("entries", {})
    key = "%s::%s" % (item, tag)
    rec = entries.get(key) if isinstance(entries.get(key), dict) else {"attempts": [], "breaker_open": False}
    cutoff = now_ts - L3_BREAKER_WINDOW_SEC
    recent = [float(t) for t in (rec.get("attempts") or []) if float(t) >= cutoff]
    if len(recent) >= L3_BREAKER_MAX_ATTEMPTS:
        rec["attempts"] = recent
        rec["breaker_open"] = True
        rec["tripped_at"] = rec.get("tripped_at") or int(now_ts)
        entries[key] = rec
        atomic_write_json(path, data)
        return False, len(recent)
    if record:
        recent.append(float(now_ts))
        rec["attempts"] = recent
        rec["breaker_open"] = False
        entries[key] = rec
        atomic_write_json(path, data)
    return True, len(recent)


def run_auto_healers(warns, budget_seconds=AUTO_HEAL_BUDGET_SECONDS, breaker_tripped_out=None):
    """对可自愈告警先执行定向修复（带前置条件过滤与 24h>=2 次 L3 硬熔断），返回执行记录列表。"""
    matched = []
    seen_tags = set()
    now_ts = time.time()
    for ln in warns:
        name = parse_warn_name(ln)
        if name in AUTO_HEALERS:
            if not _healer_precondition_ok(name, ln):
                log("auto-heal skipped (precondition_unmatched) for %s" % name)
                continue
            spec = AUTO_HEALERS[name]
            if spec[2] in seen_tags:
                continue
            allowed, recent_cnt = _check_and_record_l3_breaker(name, spec[2], now_ts, record=False)
            if not allowed:
                log("L3_BREAKER_OPEN [%s] for %s (24h_attempts=%d>=%d): skip auto-heal, switch to read-only L3" % (spec[2], name, recent_cnt, L3_BREAKER_MAX_ATTEMPTS))
                if isinstance(breaker_tripped_out, list):
                    breaker_tripped_out.append({"item": name, "healer": spec[2], "attempts_24h": recent_cnt, "line": ln[:180]})
                continue
            seen_tags.add(spec[2])
            matched.append((name, spec))
    if not matched:
        return []

    attempts = []
    deadline = time.monotonic() + max(15, int(budget_seconds))
    for name, (cmd, item_timeout, tag) in matched:
        remain = int(deadline - time.monotonic())
        if remain < 10:
            log(f"auto-heal budget exhausted before {tag} ({name})")
            break
        tmo = min(int(item_timeout), remain)
        started = time.time()
        _check_and_record_l3_breaker(name, tag, started, record=True)
        try:
            p = subprocess.run(cmd, cwd=PROJ, capture_output=True, text=True, timeout=tmo, env=UTF8_ENV)
            rc = p.returncode
            tail = ((p.stdout or "") + " " + (p.stderr or "")).strip().splitlines()
            summary = tail[-1][:140] if tail else ""
        except subprocess.TimeoutExpired:
            rc = 124
            summary = f"timeout>{tmo}s"
        except Exception as e:
            rc = 255
            summary = f"EXC {type(e).__name__}: {str(e)[:100]}"
        log(f"auto-heal [{tag}] for {name} rc={rc} ({time.time()-started:.1f}s) {summary}")
        attempts.append({
            "ts": int(started),
            "at": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(started)),
            "item": name,
            "healer": tag,
            "rc": rc,
            "summary": summary,
        })
    return attempts


def _pipeline_busy():
    for lk in ("/tmp/ft_morning_pipeline.lock", "/tmp/dup2_clean.lock"):
        if not os.path.exists(lk):
            continue
        try:
            fd = os.open(lk, os.O_RDWR)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(fd, fcntl.LOCK_UN)
            except BlockingIOError:
                return lk
            finally:
                os.close(fd)
        except OSError:
            pass
    return None


def main():
    from_cache = "--from-cache" in sys.argv
    no_heal = "--no-heal" in sys.argv
    if not from_cache:
        busy_lk = _pipeline_busy()
        if busy_lk:
            log(f"defer periodic check: {busy_lk} is actively running")
            return 0
        # 2026-12-02 优化：ft_content_audit 已解耦为独立低频 cron（早/晚各 1 次），避免每 3h 刷爆 playback_records 与 SQLite 锁竞争；
        # 仅在显式传 --with-content-audit 时顺带执行。
        if "--with-content-audit" in sys.argv:
            try:
                check = subprocess.run(["/usr/bin/python3", os.path.join(PROJ, "scripts", "ft_content_audit.py")],
                                       cwd=PROJ, capture_output=True, text=True, timeout=180, env=UTF8_ENV)
                log("content audit rc=%s %s" % (check.returncode, (check.stdout or "").strip()[-160:]))
            except Exception as e:
                log("content audit failed " + type(e).__name__)

    rc, out = get_health_output()
    st = load_state()
    now = time.time()

    raw_warns = extract_warns(out)
    auto_healed = []
    l3_breaker_tripped = []
    if (not no_heal) and ("=== 小结" in out) and raw_warns:
        attempts = run_auto_healers(raw_warns, breaker_tripped_out=l3_breaker_tripped)
        if attempts:
            rc2, out2 = get_health_output(force_live=True)
            if "=== 小结" in out2:
                rc, out = rc2, out2
                after_warns = extract_warns(out)
                # 若首轮自愈（如 ft_unban 停用死链任务）触发了新的可自愈副作用（如追剧联动名单漂移），再补跑一轮增量自愈
                tried_items = {rec["item"] for rec in attempts}
                followup_warns = [
                    w for w in after_warns
                    if parse_warn_name(w) in AUTO_HEALERS and parse_warn_name(w) not in tried_items
                ]
                if followup_warns:
                    attempts2 = run_auto_healers(followup_warns, budget_seconds=60)
                    if attempts2:
                        attempts.extend(attempts2)
                        rc3, out3 = get_health_output(force_live=True)
                        if "=== 小结" in out3:
                            rc, out = rc3, out3
                            after_warns = extract_warns(out)
                after_names = {parse_warn_name(w) for w in after_warns}
                for rec in attempts:
                    rec["resolved"] = rec["item"] not in after_names
                    if rec["resolved"] and rec["item"] not in auto_healed:
                        auto_healed.append(rec["item"])
                append_autoheal_history(attempts)
                raw_warns = after_warns
                log(f"post-heal recheck: resolved={auto_healed} remaining_raw={len(raw_warns)}")

    if "=== 小结" not in out:
        streak = int(st.get("run_streak") or 0) + 1
        tail = out.strip().splitlines()[-1][:160] if out.strip() else "(空)"
        new_st = {
            "alert_schema": 3,
            "last_run_at": now,
            "rc": rc,
            "complete": False,
            "run_streak": streak,
            "total_checks": int(st.get("total_checks") or 40),
            "warns_count": len(raw_warns),
            "warns": raw_warns[:12],
            "raw_warns_count": len(raw_warns),
            "raw_warns": raw_warns[:12],
            "p2_digest_items": [],
            "suppressed_debounced": [],
            "auto_healed": auto_healed,
            "item_streaks": st.get("item_streaks") or {},
            "sig": "run-failed",
            "tail": tail,
        }
        new_st["manifest_export_enabled"] = load_policy(PROJ).get("manifest_export_enabled") is True
        atomic_write_json(STATE, new_st)
        log(f"healthcheck incomplete rc={rc} streak={streak}")
        return 1

    m_cnt = re.search(r"=== 小结：(\d+)\s*项检查", out)
    total_checks = int(m_cnt.group(1)) if m_cnt else 40
    orig_streaks = dict(st.get("item_streaks") or {})
    structured_map = _load_structured_health_map()
    tiered = evaluate_tiered_warns(
        raw_warns,
        prev_streaks=orig_streaks,
        stale_scan_age_hours=_stale_scan_age_hours(),
        structured_map=structured_map,
    )
    # P0 瞬态敏感项（如 ft-webdav / IPv6 播放入口）首次异常时不盲等下一轮 3h，当轮原地复测确认即刻升级 P0；
    # 注意：仅对 fast_p0_candidates 传递本轮累加后的 streak，无关 P1 项仍沿用 orig_streaks，防止 45s 复测绕过 P1 的 3h 防抖。
    fast_p0_candidates = [
        d["item"] for d in tiered["debounced"]
        if d.get("tier") == "P0" and d.get("item") in P0_DEBOUNCED_ITEMS
    ]
    if fast_p0_candidates and ("--no-fast-recheck" not in sys.argv) and FAST_RECHECK_DELAY_SECONDS > 0:
        log(f"P0 fast-recheck scheduled in {FAST_RECHECK_DELAY_SECONDS}s for: {fast_p0_candidates}")
        time.sleep(FAST_RECHECK_DELAY_SECONDS)
        rc_fr, out_fr = get_health_output(force_live=True)
        if "=== 小结" in out_fr:
            rc, out = rc_fr, out_fr
            raw_warns = extract_warns(out)
            m_cnt = re.search(r"=== 小结：(\d+)\s*项检查", out)
            total_checks = int(m_cnt.group(1)) if m_cnt else total_checks
            structured_map = _load_structured_health_map()
            recheck_prev = dict(orig_streaks)
            for _p0_nm in fast_p0_candidates:
                if _p0_nm in tiered["new_streaks"]:
                    recheck_prev[_p0_nm] = tiered["new_streaks"][_p0_nm]
            tiered = evaluate_tiered_warns(
                raw_warns,
                prev_streaks=recheck_prev,
                stale_scan_age_hours=_stale_scan_age_hours(),
                structured_map=structured_map,
            )
            log(f"P0 fast-recheck done: escalated={len(tiered['escalated'])} remaining_debounced={len(tiered['debounced'])}")
    escalated = tiered["escalated"]
    escalated_meta = []
    sig_parts = []
    for w in escalated:
        nm = parse_warn_name(w)
        srec = structured_map.get(nm) if isinstance(structured_map, dict) else None
        bucket = (srec or {}).get("severity_bucket") or "1-3"
        tier_v = (srec or {}).get("tier") or ("P0" if str(w).strip().startswith("❌") else "P1")
        escalated_meta.append({"item": nm, "tier": tier_v, "bucket": bucket, "line": w})
        sig_parts.append(f"{nm}:{bucket}")
    sig = "|".join(sig_parts) if sig_parts else "ok"

    _collected_at = now
    _hdata_valid = None
    try:
        with open("/tmp/ft_health.json", encoding="utf-8") as _hf:
            _hdata = json.load(_hf)
        if isinstance(_hdata, dict) and _hdata.get("complete") is True and float(_hdata.get("generated_at") or 0) > 0:
            _collected_at = float(_hdata["generated_at"])
            if isinstance(_hdata.get("results"), list) and len(_hdata["results"]) == total_checks:
                _hdata_valid = _hdata
                atomic_write_json(HEALTH_SNAPSHOT_JSON, _hdata)
    except Exception:
        pass
    _cst = datetime.timezone(datetime.timedelta(hours=8))
    _collected_cst = datetime.datetime.fromtimestamp(_collected_at, _cst).strftime("%Y-%m-%d %H:%M:%S")
    new_st = {
        "alert_schema": 4,
        "escalated_meta": escalated_meta[:12],
        "last_run_at": now,
        "collected_at": _collected_at,
        "collected_at_cst": _collected_cst,
        "rc": rc,
        "complete": True,
        "run_streak": 0,
        "total_checks": total_checks,
        "warns_count": len(escalated),
        "warns": escalated[:12],
        "raw_warns_count": len(raw_warns),
        "raw_warns": raw_warns[:20],
        "p2_digest_items": tiered["p2_items"][:12],
        "suppressed_debounced": tiered["debounced"][:12],
        "auto_healed": auto_healed,
        "l3_breaker_tripped": l3_breaker_tripped[:12],
        "health_snapshot_file": HEALTH_SNAPSHOT_JSON if _hdata_valid else None,
        "item_streaks": tiered["new_streaks"],
        "sig": sig,
        "tail": "",
    }
    new_st["manifest_export_enabled"] = load_policy(PROJ).get("manifest_export_enabled") is True
    atomic_write_json(STATE, new_st)
    log(
        "local_state_updated: escalated=%d/%d raw=%d p2=%d debounced=%d auto_healed=%d sig=%s"
        % (
            len(escalated), total_checks, len(raw_warns),
            len(tiered["p2_items"]), len(tiered["debounced"]),
            len(auto_healed), "ok" if not escalated else "warn",
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
