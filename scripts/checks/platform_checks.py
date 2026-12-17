#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""platform_checks.py — 139 云盘、爆米花闭环、内容轮检、IPv6、搜片/回补与 LLM 门控（原 #28–#42）."""
import collections
import contextlib
import json
import hashlib
import os
import sqlite3
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from ipaddress import IPv6Address

from lib.ft_common import CasxClient, CircuitBreaker139, decode_139_token_expiry
from lib.ft_safety import load_policy, snapshot_guard


def _real_ipv6(text):
    try:
        ip = IPv6Address(text)
    except ValueError:
        return None
    return ip if ip.is_global and not ip.is_multicast and ip.ipv4_mapped is None else None


from checks import CountedVerdict


def run_platform_checks(ctx):
    add = ctx.add
    PROJ = ctx.proj
    STRM = ctx.strm
    DB = ctx.db
    SNAP = ctx.snap
    _load_json = ctx.load_json
    _ur = urllib.request

    # 28 139 云盘容量水位、账号状态与令牌到期倒计时
    try:
        _hc_cli = CasxClient()
        _st_acc, _accs = _hc_cli.request("GET", "/drive-accounts", timeout=20)
        _acc_list = _accs if isinstance(_accs, list) else ((_accs.get("items") or _accs.get("data") or []) if isinstance(_accs, dict) else [])
        _m_acc = next((a for a in _acc_list if a.get("enabled") and a.get("drive_type") == "cloud139"), None)
        if _st_acc == 200 and _m_acc:
            _tot_tb = (_m_acc.get("total_space") or 0) / (1024**4)
            _used_tb = (_m_acc.get("used_space") or 0) / (1024**4)
            _ratio = float(_m_acc.get("usage_ratio") or 0) * 100.0
            _rstat = _m_acc.get("runtime_status") or "unknown"
            _warn_th = float(_m_acc.get("capacity_warning_threshold") or 85)
            _tmeta = decode_139_token_expiry(((_m_acc.get("config") or {}).get("authorization")) or "")
            _tdays = _tmeta.get("days_left") if _tmeta.get("valid") else None
            _texp = _tmeta.get("exp_short") if _tmeta.get("valid") else "?"
            _tok_tag = (" | Token剩%.1f天[%s]" % (_tdays, _texp)) if _tdays is not None else ""
            if _rstat != "active":
                add("err", "139 云盘容量与令牌", "账号状态异常 %s%s" % (_rstat, _tok_tag), str(_m_acc.get("last_error") or "")[:120])
            elif _tdays is None:
                _unknown_expiry_msg = "139 Token 有效期无法解析，无法确认到期保护"
                if _ratio >= _warn_th:
                    _unknown_expiry_msg += " | 空间告警 %.1f%% >= %.0f%%" % (_ratio, _warn_th)
                add(
                    "warn",
                    "139 云盘容量与令牌",
                    _unknown_expiry_msg,
                    "已用 %.2f / %.2f TiB (%.1f%%)；核对 CASX 账号授权与 ft_token_sync139.py 状态；active 不代表令牌有效期已验证" % (_used_tb, _tot_tb, _ratio),
                )
            elif _tdays is not None and _tdays < 7.0:
                add(
                    "err",
                    "139 云盘容量与令牌",
                    "139 Token 即将过期（仅剩 %.1f 天，%s 到期）" % (_tdays, _tmeta.get("exp_cst")),
                    "OpenList 自动续期可能已滞后，请运行 ft_token_sync139.py 或提前复登 139",
                    tier="P0",
                )
            elif _ratio >= _warn_th:
                add("warn", "139 云盘容量与令牌", "空间告警 %.1f%% >= %.0f%%%s" % (_ratio, _warn_th, _tok_tag), "%.2f / %.2f TiB" % (_used_tb, _tot_tb))
            else:
                add("ok", "139 云盘容量与令牌", "active | 已用 %.2f / %.2f TiB (%.1f%%)%s" % (_used_tb, _tot_tb, _ratio, _tok_tag))
        else:
            add("warn", "139 云盘容量与令牌", "读取账号接口返回 %s" % _st_acc)
    except Exception as _e6:
        add("warn", "139 云盘容量与令牌", "检查异常 %s" % type(_e6).__name__)

    # 29 139 全局 9596 限流熔断器状态
    try:
        _cb_sum = CircuitBreaker139().status_summary()
        if _cb_sum["is_open"]:
            add("warn", "139 限流熔断器", "9596 退避中（剩余 %ds）" % _cb_sum["remaining_sec"], _cb_sum["last_reason"][:120])
        else:
            add("ok", "139 限流熔断器", "closed 正常（近期9596=%d 累计熔断=%d）" % (_cb_sum["recent_9596_hits"], _cb_sum["trip_count"]))
    except Exception as _e7:
        add("warn", "139 限流熔断器", "检查异常 %s" % type(_e7).__name__)

    # 30 影院库纯净度
    try:
        with contextlib.closing(ctx.ro_conn()) as _c30:
            _arch_n = _c30.execute(
                """
                SELECT COUNT(*) FROM drive_account_lsdir_cache
                WHERE is_dir=0 AND full_path LIKE '/家庭影院/%'
                  AND (lower(name) LIKE '%.7z%' OR lower(name) LIKE '%.rar' OR lower(name) LIKE '%.zip' OR lower(name) LIKE '%.apk')
                """
            ).fetchone()[0]
            _ab_n = _c30.execute(
                """
                SELECT COUNT(DISTINCT full_path) FROM drive_account_lsdir_cache
                WHERE is_dir=1 AND full_path LIKE '/家庭影院/%'
                  AND (name LIKE '%有声%' OR name LIKE '%电子书%' OR name LIKE '%广播剧%')
                """
            ).fetchone()[0]
        if _arch_n == 0 and _ab_n == 0:
            add("ok", "影院库纯净度", "0 压缩包废件 / 0 有声电子书混入")
        else:
            add("warn", "影院库纯净度", "检出压缩包=%d 有声电子书目录=%d" % (_arch_n, _ab_n), "运行 ft_media_cleaner.py --apply")
    except Exception as _e8:
        add("warn", "影院库纯净度", "检查异常 %s" % type(_e8).__name__)

    # 31 网易爆米花刮削与占位体验闭环
    try:
        from ft_filmly_normalizer import GENERIC_DUMP_DIRS as _FN_DUMP, is_nameless_or_censored_movie as _fn_nameless

        _nameless_mvs = []
        with contextlib.closing(ctx.ro_conn()) as _c31:
            for _fp31, _nm31 in _c31.execute("SELECT full_path, name FROM drive_account_lsdir_cache WHERE is_dir=0 AND full_path LIKE '/家庭影院/电影/%'"):
                _dl31 = (_fp31 or "").rsplit("/", 1)[0].rsplit("/", 1)[-1]
                if any(_g in _dl31 for _g in _FN_DUMP):
                    continue
                if _fn_nameless(_nm31 or ""):
                    _nameless_mvs.append(f"{_dl31}/{_nm31}")

        _st_d31, _cfg31 = CasxClient().request("GET", "/dl302/config", timeout=15)
        _sub_ok = _st_d31 == 200 and isinstance(_cfg31, dict) and bool(_cfg31.get("subtitle_enabled")) and bool(_cfg31.get("subtitle_extensions"))

        _mp4_ok = os.path.isfile(os.path.join(STRM, ".unaired_notice_4k.mp4"))
        _redir_ok = False
        if _mp4_ok:
            from lib.ft_env import casx_origin as _env_casx_origin, public_mv_host_header as _env_mv_host_hdr
            _rq31 = _ur.Request(
                _env_casx_origin() + "/dl/auto/%E7%94%B5%E8%A7%86%E5%89%A7/__hc_unaired_probe.mkv",
                headers={"Host": _env_mv_host_hdr(), "X-Forwarded-Proto": "https"},
            )

            class _NoR31(_ur.HTTPRedirectHandler):
                def redirect_request(self, *a, **k):
                    return None

            try:
                with _ur.build_opener(_NoR31).open(_rq31, timeout=5):
                    pass
            except urllib.error.HTTPError as _he31:
                _redir_ok = _he31.code == 302 and "_unaired_notice.mp4" in str(_he31.headers.get("Location") or "")

        _sched_p31 = os.path.join(PROJ, "_fill", "airing_schedule.json")
        _sched_ok = os.path.exists(_sched_p31) and (time.time() - os.path.getmtime(_sched_p31) < 36 * 3600)

        if not _nameless_mvs and _sub_ok and _mp4_ok and _redir_ok and _sched_ok:
            add("ok", "网易爆米花体验闭环", "0 无片名电影 | 外挂字幕已开启 | 未播占位 3.5s 4K 提示短片正常 | Bangumi 分频排程新鲜")
        else:
            _issues31 = []
            if _nameless_mvs:
                _issues31.append(f"无片名电影={len(_nameless_mvs)}({', '.join(_nameless_mvs[:2])})")
            if not _sub_ok:
                _issues31.append("dl302字幕后缀未开启")
            if not (_mp4_ok and _redir_ok):
                _issues31.append("未播302提示短片异常")
            if not _sched_ok:
                _issues31.append("airing_schedule过期或缺失")
            add("warn", "网易爆米花体验闭环", " ; ".join(_issues31))
    except Exception as _e31:
        add("warn", "网易爆米花体验闭环", "检查异常 %s: %s" % (type(_e31).__name__, str(_e31)[:80]))

    # 32 云端快照完整性
    _snapshot_ok, _snapshot_reason, _snapshot_meta = snapshot_guard(SNAP)
    add("ok" if _snapshot_ok else "warn", "云端快照完整性", _snapshot_reason)

    # 33 正片内容可用性
    try:
        _content_path = PROJ + "/_fill/content_audit.json"
        from checks import CountedVerdict  # Also used by isolated execution of check #33.
        _content = _load_json(_content_path)
        _attempt = _load_json(_content_path + ".attempt.json")
        _content_age = time.time() - float(_content.get("generated_at") or 0)
        _raw_findings = _content.get("findings") or {}
        _issues = dict(_raw_findings)
        _ca_pol = load_policy(PROJ)
        _ca_max_age_sec = float(_ca_pol.get("content_audit_max_age_hours") or 16) * 3600.0
        _ack = set((_ca_pol.get("content_restricted_ack") or {}).keys())
        _ack_deltas = _content.get("ack_dir_deltas") if isinstance(_content.get("ack_dir_deltas"), dict) else {}
        _delta_paths = {n for values in _ack_deltas.values() if isinstance(values, list) for n in values}
        if _ack:
            _files = {k for k in _ack if not k.endswith("/")}
            _prefixes = tuple(k for k in _ack if k.endswith("/"))
            _issues = {
                k: v
                for k, v in _issues.items()
                if k in _delta_paths or not (v.get("status") == "cloud_restricted" and (k in _files or (_prefixes and k.startswith(_prefixes))))
            }
        _attempt_failed = _attempt.get("complete") is not True and float(_attempt.get("started_at") or 0) >= float(_content.get("generated_at") or 0)
        _unknown = int(_content.get("unknown_this_run") or 0)
        _content_bad = bool(_issues) or _unknown > 0 or _content_age > _ca_max_age_sec or _attempt_failed
        _kinds = collections.Counter(v.get("status") for v in _issues.values())
        _parts = [
            "云盘限制展示%d" % _kinds.get("cloud_restricted", 0),
            # Acknowledged restricted inventory is routed to Track 5; do not embed it in live alerts.
            "其他已知异常%d" % (len(_issues) - _kinds.get("cloud_restricted", 0)),
            "本轮待核实%d" % _unknown,
        ]
        if _content_age > _ca_max_age_sec:
            _parts.append("轮检已过期")
        if _attempt_failed:
            _parts.append("最新轮检未完成")
        _delta_cnt = len(_delta_paths)
        _content_bad = _content_bad or _delta_cnt > 0
        _detail_33 = "; ".join(list(_issues)[:3]) if _issues else "限额轮检；不代表全库完整解码通过"
        if _delta_cnt > 0:
            _detail_33 = f"目录级豁免新增屏蔽 +{_delta_cnt} 集 | " + _detail_33
        _p2_only = bool(_issues) and all(v.get("status") == "cloud_restricted" for v in _issues.values()) and not (_unknown or _attempt_failed or _content_age > _ca_max_age_sec)
        add(
            "warn" if _content_bad else "ok",
            "正片内容可用性",
            CountedVerdict(" / ".join(_parts), len(_issues) + _unknown + len(_delta_paths - set(_issues))),
            _detail_33,
            **({"tier": "P2"} if _p2_only else {}),
        )
    except Exception as _e_content:
        add("warn", "正片内容可用性", "轮检结果不可用: " + type(_e_content).__name__)

    # 34 晨间编排状态
    try:
        _pipe = _load_json(PROJ + "/_fill/morning_pipeline_state.json")
        _pipe_age = time.time() - float(_pipe.get("started_at") or 0)
        _failed_steps = [k for k, v in (_pipe.get("steps") or {}).items() if v.get("status") in ("failed", "blocked", "interrupted")]
        _finding_steps = [k for k, v in (_pipe.get("steps") or {}).items() if v.get("status") == "findings"]
        _issue_steps = _failed_steps + _finding_steps
        _pipe_hb_age = time.time() - float(_pipe.get("updated_at") or _pipe.get("started_at") or 0)
        _hung = _pipe.get("status") in ("running", "checking") and _pipe_hb_age > 3600
        _degraded = _pipe.get("status") == "degraded"
        _terminal_or_unknown = _pipe.get("status") not in ("ok", "running", "checking", "degraded")
        _pipe_bad = bool(_failed_steps) or _degraded or _terminal_or_unknown or _hung or _pipe_age > 36 * 3600
        add(
            "warn" if _pipe_bad else "ok",
            "晨间编排状态",
            "阶段失败/阻塞%d/告警%d；状态=%s" % (len(_failed_steps), len(_finding_steps), _pipe.get("status")),
            ",".join(_issue_steps[:6]),
        )
    except FileNotFoundError:
        add("ok", "晨间编排状态", "新编排已部署，等待05:10首次定时运行记录")
    except Exception as _e_pipe:
        add("warn", "晨间编排状态", "状态读取异常: " + type(_e_pipe).__name__)

    # 35 全网进度轮检
    try:
        _ss = _load_json(PROJ + "/_fill/stale_scan.json")
        _ss_age = time.time() - os.path.getmtime(PROJ + "/_fill/stale_scan.json")
        _ss_pending = len(_ss.get("pending") or [])
        _ss_bad = _ss_age > 36 * 3600 or _ss.get("complete") is not True
        add(
            "warn" if _ss_bad else "ok",
            "全网进度轮检",
            "待核实%d；本轮检查%d" % (_ss_pending, _ss.get("checked", 0)),
            "限时断点续查；未完成不能解释为无缺口" if _ss_bad else "",
        )
    except Exception as _e_ss:
        add("warn", "全网进度轮检", "状态不可用: " + type(_e_ss).__name__)

    # 36 IPv6 播放入口
    try:
        from lib.ft_env import mv_domain as _env_mv_domain, public_mv_base as _env_public_mv_base, public_port as _env_public_port
        _v6_host = _env_mv_domain()
        _v6_port = _env_public_port()
        _v6_target = _env_public_mv_base() + "/_unaired_notice.mp4"
        _v6_ok, _v6_detail, _v6_pin = False, "", None
        for _v6_try in range(5):
            _v6_dns_note = ""
            if _v6_try in (1, 3):
                try:
                    _v6_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                    _v6_query = urllib.parse.urlencode({"name": _v6_host, "type": "AAAA"})
                    _v6_ifs = json.loads(subprocess.check_output(["ip", "-j", "-6", "addr", "show", "scope", "global"], timeout=3))
                    _v6_local = {
                        _real_ipv6(v.get("local") or "")
                        for iface in _v6_ifs
                        for v in iface.get("addr_info", [])
                        if isinstance(v, dict) and v.get("local")
                    }
                    _v6_pin = None
                    _v6_doh_ok = False
                    for _doh_base in (
                        "https://cloudflare-dns.com/dns-query?",
                        "https://doh.pub/dns-query?",
                        "https://dns.alidns.com/resolve?",
                    ):
                        try:
                            _v6_req = urllib.request.Request(_doh_base + _v6_query, headers={"Accept": "application/dns-json"})
                            with _v6_opener.open(_v6_req, timeout=5) as _v6_res:
                                _v6_dns = json.loads(_v6_res.read(32768))
                            _v6_doh_ok = True
                            _v6_pin = next(
                                (
                                    ip
                                    for v in (_v6_dns.get("Answer") or [])
                                    if v.get("type") == 28
                                    for ip in [_real_ipv6(v.get("data", ""))]
                                    if _v6_dns.get("Status") == 0 and ip is not None and ip in _v6_local
                                ),
                                None,
                            )
                            if _v6_pin is not None:
                                break
                        except (OSError, ValueError, KeyError, TypeError):
                            continue
                    if _v6_pin is None:
                        _v6_dns_note = "公开 AAAA 未匹配 NAS 地址；" if _v6_doh_ok else "公开 DoH 查询均失败；"
                except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as _v6_err:
                    _v6_pin = None
                    _v6_dns_note = "公开 AAAA 查询异常 " + type(_v6_err).__name__ + "；"
            _v6_args = [
                "curl", "-6", "--noproxy", "*", "-sS", "--connect-timeout", "4", "--max-time", "8",
                "--range", "0-0", "--max-filesize", "4096", "-o", "/dev/null",
                "-w", "%{http_code} %{ssl_verify_result} %{remote_ip}",
            ]
            if _v6_pin:
                _v6_args += ["--resolve", "%s:%d:[%s]" % (_v6_host, _v6_port, _v6_pin)]
            _v6_res = subprocess.run(_v6_args + [_v6_target], capture_output=True, text=True, timeout=12)
            _v6_fields = _v6_res.stdout.split()
            _v6_peer = _real_ipv6(_v6_fields[2]) if len(_v6_fields) == 3 else None
            _v6_ok = (
                _v6_res.returncode == 0
                and _v6_fields[:2] == ["206", "0"]
                and _v6_peer is not None
                and (_v6_pin is None or _v6_peer == _v6_pin)
            )
            if _v6_ok:
                _v6_detail = ("公开 AAAA 定向" if _v6_pin else "系统 DNS") + "：实际 IPv6 对端，HTTP 206，TLS 校验通过"
                break
            _v6_detail = _v6_dns_note + "rc=%s out=%s err=%s" % (
                _v6_res.returncode,
                _v6_res.stdout.strip()[:70],
                (_v6_res.stderr or "").strip()[:80],
            )
            if _v6_try < 4:
                time.sleep(2)
        add("ok" if _v6_ok else "warn", "IPv6播放入口", "IPv6 HTTPS可达且证书有效" if _v6_ok else "真实 IPv6 Range/TLS 探针连续失败", _v6_detail)
    except Exception as _e_v6:
        add("warn", "IPv6播放入口", "探测异常: " + type(_e_v6).__name__)

    # 37 自动搜片队列
    try:
        _queue_path = PROJ + "/tgl_state.json"
        _queue = _load_json(_queue_path)
        _queue_age = time.time() - os.path.getmtime(_queue_path)
        _pending_queue = _queue.get("pending") or []
        _queue_limit = ctx.queue_limit
        _in_morning_pipe = ctx.in_morning_pipe
        _queue_stale = _queue_age > _queue_limit
        add(
            "warn" if _queue_stale else "ok",
            "自动搜片队列",
            "持久待处理%d；频道水位%s" % (len(_pending_queue), "已启用队列保护" if _queue.get("queue_schema") == 1 else "等待监听器下轮迁移"),
            ("监听状态超过%d分钟未更新" % (_queue_limit // 60))
            if _queue_stale
            else ("晨间编排让行中，结束后自动恢复" if (_in_morning_pipe and _queue_age > 1800) else "超出单轮配额留队，临时失败退避重试"),
        )
    except Exception as _e_queue:
        add("warn", "自动搜片队列", "队列状态不可读: " + type(_e_queue).__name__)

    # 38 高清择优自动化
    # Approved Round 2-7 quarantine: inspect bytes only; NEVER execute/import cleanup.
    # A changed/missing entry fails closed, even if an old business report looks fresh.
    try:
        with open(PROJ + "/scripts/ft_quality_cleanup.py", "rb") as _quality_entry:
            _quality_fingerprint = hashlib.sha256(_quality_entry.read()).hexdigest()
        if _quality_fingerprint == "98ab0a4414f7b009e10c011b185cf3fdd3b7ee2a24ff7a50e2225920e2434670":
            add(
                "ok", "高清择优自动化", "保护态 blocked_dry_run（刻意隔离，入口指纹已核实）",
                "Round 2-7 保护：不进入业务链、无生产 I/O；旧业务 generated_at 不适用6小时基线；人工核对项保留，未启用自动删重",
            )
        else:
            _quality_state = _load_json(PROJ + "/_fill/quality_cleanup.json")
            _quality_age = time.time() - float(_quality_state.get("generated_at") or 0)
            _quality_bad = bool(_quality_state.get("errors")) or _quality_state.get("post_ok") is not True or not 0 <= _quality_age <= 6 * 3600
            add(
                "warn", "高清择优自动化",
                "隔离入口指纹不匹配 / 业务状态异常=%s / 待核对%d"
                % (_quality_bad, len(_quality_state.get("review") or [])),
                "保护证据不足，须人工核查；保留错误、post_ok与6小时新鲜度检查，不可自动放行删重",
            )
    except FileNotFoundError:
        add("warn", "高清择优自动化", "入口或状态缺失，无法证明隔离保护")
    except Exception as _e_quality:
        add("warn", "高清择优自动化", "保护证据不可读: " + type(_e_quality).__name__)

    # 39 STRM 生成与自动回补
    try:
        with contextlib.closing(sqlite3.connect("file:%s?mode=ro" % DB, uri=True, timeout=5)) as _recovery_db:
            _workflow_rules = _recovery_db.execute("SELECT enabled,on_failure FROM workflows WHERE trigger_type='drama_hook'").fetchall()
        _wf_safe = bool(_workflow_rules) and all(bool(enabled) and failure == "stop" for enabled, failure in _workflow_rules)
        _recovery_state = _load_json(PROJ + "/_fill/strm_recover.json")
        _recovery_status = _recovery_state.get("status")
        _recovery_age = time.time() - float(_recovery_state.get("updated_at") or 0)
        _missing_key = "remaining_missing_count" if _recovery_status in ("recovered", "failed") else "confirmed_missing_count"
        _recovery_missing = _recovery_state.get(_missing_key)
        _recovery_unknown = _recovery_state.get("unknown_count")
        if _recovery_status in ("ok", "healthy") and "remaining_missing_count" in _recovery_state:
            _remaining = _recovery_state["remaining_missing_count"]
            if type(_remaining) is not int or _remaining < 0:
                raise ValueError("recovery_remaining_invalid")
            if type(_recovery_missing) is not int or _recovery_missing < 0:
                raise ValueError("recovery_confirmed_invalid")
            _recovery_missing = max(_recovery_missing, _remaining)
        if type(_recovery_missing) is not int or _recovery_missing < 0 or type(_recovery_unknown) is not int or _recovery_unknown < 0:
            raise ValueError("recovery_counts_invalid")
        _placeholder_state = _load_json(PROJ + "/_fill/placeholder_manager_state.json")
        _publish_state = _load_json(PROJ + "/_fill/strm_publish_state.json")
        _placeholder_pending = sorted(set(_placeholder_state.get("pending_dirs") or []) |
                                      set(_publish_state.get("pending_placeholder_dirs") or []))
        _placeholder_bad = bool(_placeholder_pending) or _placeholder_state.get("status") in ("failed", "unknown", "partial", "degraded")
        _recovery_limit = ctx.recovery_limit
        _recovery_bad = (
            not _wf_safe
            or _recovery_state.get("complete") is not True
            or _placeholder_bad
            or _recovery_status not in ("ok", "healthy", "recovered")
            or _recovery_missing != 0
            or _recovery_unknown != 0
            or not 0 <= _recovery_age <= _recovery_limit
        )
        _placeholder_reasons = collections.Counter()
        for _outcome in (_placeholder_state.get("outcomes") or []):
            if isinstance(_outcome, dict) and _outcome.get("dir") in _placeholder_pending:
                _reason = _outcome.get("reason")
                _placeholder_reasons[_reason if _reason in ("manager_deadline", "cloud_listing_unknown") else "other_pending"] += 1
        _pending_detail = ",".join("%s=%d" % (_reason, _count) for _reason, _count in sorted(_placeholder_reasons.items())) or "未提供逐项原因"
        add(
            "warn" if _recovery_bad else "ok",
            "STRM生成与自动回补",
            "工作流失败即停止=%s / 已确认缺失%d / 待核实%d / 回补状态=%s / 证据完整=%s" % (_wf_safe, _recovery_missing, _recovery_unknown, _recovery_status, _recovery_state.get("complete") is True),
            "每10分钟检查，已证实缺失才有退避地重建；占位待核目录=%d（%s）；占位待核不等同现存STRM丢失" % (len(_placeholder_pending), _pending_detail),
        )
    except FileNotFoundError:
        add("warn", "STRM生成与自动回补", "状态缺失，尚无完整恢复证据")
    except Exception as _e_recovery:
        add("warn", "STRM生成与自动回补", "状态不可读: " + type(_e_recovery).__name__)

    # Identity reviews are explicit P2 findings, independent of the morning scan timestamp.
    try:
        _meta_state = _load_json(PROJ + "/_fill/metadata_review.json")
        _meta_pending = sum(isinstance(r, dict) and r.get("status") == "pending"
                            for r in (_meta_state.get("items") or {}).values())
        add("warn" if _meta_pending else "ok", "媒体身份待核队列",
            CountedVerdict("待核%d / 队列更新时间=%s" % (_meta_pending, _meta_state.get("updated_at") or "尚无记录"), _meta_pending),
            "源年份/版本/并列候选矛盾暂停强写TMDB；审计时间不代表之后入库已验证", tier="P2")
    except Exception as _meta_error:
        add("warn", "媒体身份待核队列", "状态不可读: " + type(_meta_error).__name__, tier="P2")

    # 40 LD 源 RSS 监听
    try:
        _ld_log = os.path.join(PROJ, "ld_listen.log")
        if load_policy(PROJ).get("ld_listener_enabled") is False:
            add("ok", "LD源RSS监听", "已按策略停用（源站 CF 拦截；不绕过反爬），TG 渠道生效")
        elif os.path.exists(_ld_log):
            with open(_ld_log, encoding="utf-8", errors="ignore") as _lf:
                _ld_tail = [ln.strip() for ln in _lf.readlines()[-20:] if ln.strip()]
            _ld_recent = _ld_tail[-6:]
            _ld_cf = sum(1 for ln in _ld_recent if "cf_challenge" in ln or "http=403" in ln or "RSS 拉取失败" in ln)
            if _ld_recent and _ld_cf == len(_ld_recent):
                add("warn", "LD源RSS监听", f"最近{_ld_cf}轮连续拉取失败（CF 403拦截），仅TG渠道生效", "属外部源CF策略变化，汇总至周报不触发实时告警")
            else:
                add("ok", "LD源RSS监听", f"最近{len(_ld_recent)}轮拉取正常（失败{_ld_cf}次）")
        else:
            add("ok", "LD源RSS监听", "未启用或暂无日志")
    except Exception as _e_ld:
        add("warn", "LD源RSS监听", "日志不可读: " + type(_e_ld).__name__)

    # 42 LLM 名实校验门控健康度（物理隔离自检：仅读影院独立 .llm_env）
    try:
        _llm_env = os.path.join(PROJ, ".llm_env")
        _llm_configured = False
        if os.environ.get("FT_LLM_API_KEY") or os.environ.get("COMMANDCODE_API_KEY"):
            _llm_configured = True
        elif os.path.exists(_llm_env):
            with open(_llm_env, encoding="utf-8", errors="ignore") as _lf:
                for _ln in _lf:
                    _s = _ln.strip()
                    if _s and not _s.startswith("#") and "=" in _s:
                        _k, _v = _s.split("=", 1)
                        if _k.strip() in ("FT_LLM_API_KEY", "OPENAI_API_KEY", "COMMANDCODE_API_KEY") and _v.strip().strip("'\""):
                            _llm_configured = True
                            break
        _llm_st_f = os.path.join(PROJ, "_fill", "llm_gate_stats.json")
        _llm_st = _load_json(_llm_st_f) if os.path.exists(_llm_st_f) else {}
        _llm_cnts = _llm_st.get("counts") if isinstance(_llm_st.get("counts"), dict) else {}
        _llm_ok = int(_llm_cnts.get("llm_ok") or 0)
        _llm_fb = int(_llm_cnts.get("heuristic_fallback") or 0)
        _llm_last = str(_llm_st.get("last_detail") or "")
        if not _llm_configured:
            add("ok", "LLM名实校验门控", "未配置密钥，按设计走确定性规则兜底", "可填独立密钥至 .llm_env 启用 LLM 复核")
        elif _llm_fb >= 3 and _llm_fb > _llm_ok:
            add("warn", "LLM名实校验门控", f"LLM降级率偏高(成功{_llm_ok}/降级{_llm_fb}，最近={_llm_last})", "请核查 .llm_env 密钥或模型可用性", tier="P2")
        else:
            add("ok", "LLM名实校验门控", f"独立 .llm_env 已隔离配置（累计成功{_llm_ok}/降级{_llm_fb}）")
    except Exception as _e_llm:
        add("warn", "LLM名实校验门控", "状态不可读: " + type(_e_llm).__name__, tier="P2")
    # 48 专职 WebDAV (ft-webdav) 连通与公网网关鉴权门控
    try:
        from lib.ft_env import casx_origin as _env_casx_origin48, dav_domain as _env_dav_domain48, webdav_url as _env_webdav_url48
        _wd_ping_ok = False
        _wd_ping_msg = ""
        try:
            with urllib.request.urlopen(urllib.request.Request(_env_webdav_url48() + "/ping"), timeout=5) as _rwd:
                _body_wd = _rwd.read(64).decode("utf-8", "replace").strip()
                _wd_ping_ok = (_rwd.status == 200 and _body_wd == "pong")
                _wd_ping_msg = f"HTTP {_rwd.status} {_body_wd}"
        except Exception as _ewd1:
            _wd_ping_msg = f"{type(_ewd1).__name__}: {str(_ewd1)[:60]}"

        _wd_gw_code = 0
        _wd_gw_msg = ""
        try:
            _req_gw = urllib.request.Request(
                _env_casx_origin48() + "/dav/",
                method="HEAD",
                headers={"Host": _env_dav_domain48(), "X-Forwarded-Proto": "https"},
            )
            with urllib.request.urlopen(_req_gw, timeout=5) as _rgw:
                _wd_gw_code = _rgw.status
        except urllib.error.HTTPError as _hgw:
            _wd_gw_code = _hgw.code
        except Exception as _egw:
            _wd_gw_msg = f"{type(_egw).__name__}: {str(_egw)[:60]}"

        _wd_gw_ok = (_wd_gw_code == 401)
        if _wd_ping_ok and _wd_gw_ok:
            add("ok", "专职 WebDAV(ft-webdav)", "容器 /ping=pong | nginx→ft-webdav /dav/ 鉴权门控=401")
        elif not _wd_ping_ok:
            add("err", "专职 WebDAV(ft-webdav)", f"ft-webdav 探活失败 ({_wd_ping_msg})", "网易爆米花 WebDAV 同步已中断，请检查容器 ft-webdav", tier="P0")
        else:
            add("warn", "专职 WebDAV(ft-webdav)", f"容器存活但网关 /dav/ 异常 (HTTP {_wd_gw_code or _wd_gw_msg})", "检查 mv-public-only.conf 与 ft-net 网桥", tier="P0")
    except Exception as _e_wd:
        add("warn", "专职 WebDAV(ft-webdav)", "检查异常: " + type(_e_wd).__name__, tier="P0")

    # 49 PanSou 搜源引擎健康与 TG 通道可达性
    try:
        from lib.ft_env import pansou_url as _env_pansou_url49
        with urllib.request.urlopen(urllib.request.Request(_env_pansou_url49() + "/api/health"), timeout=8) as _rps:
            _ps_data = json.loads(_rps.read().decode("utf-8", "replace"))
        _ps_ok = str(_ps_data.get("status") or "").lower() == "ok"
        _tg_info = _ps_data.get("tg") if isinstance(_ps_data.get("tg"), dict) else {}
        _tg_ok = _tg_info.get("reachable") is not False
        _ch_cnt = int(_ps_data.get("channels_count") or 0)
        _pl_cnt = int(_ps_data.get("plugin_count") or 0)
        _lv = _ps_data.get("liveness") if isinstance(_ps_data.get("liveness"), dict) else {}
        _fail_pl = int(_lv.get("failing_plugin_count") or 0)
        _fail_names = [
            str(p.get("name") or "") for p in (_lv.get("failing_plugins") or [])
            if isinstance(p, dict) and p.get("name")
        ]
        if _ps_ok and _tg_ok and _fail_pl < 2:
            add("ok", "PanSou 搜源引擎", f"status=ok | TG可达 | 频道{_ch_cnt} / 插件{_pl_cnt}(异常{_fail_pl})")
        elif _ps_ok and _tg_ok:
            add(
                "warn",
                "PanSou 搜源引擎",
                f"status=ok | TG可达 | 插件{_pl_cnt}中有{_fail_pl}个持续失败",
                ("待裁剪失效插件: " + ",".join(_fail_names[:6])) if _fail_names else "检查 PanSou /api/health liveness",
                tier="P2",
            )
        else:
            add(
                "warn",
                "PanSou 搜源引擎",
                f"status={_ps_data.get('status')} | TG可达={_tg_ok}",
                str(_tg_info.get("reason") or "检查 pansou 容器与代理连通性")[:120],
                tier="P1",
            )
    except Exception as _e_ps:
        add("warn", "PanSou 搜源引擎", f"不可达 ({type(_e_ps).__name__})", "multisrc/gapscan/飞书点播搜源受影响，请检查 pansou 容器", tier="P1")

    # 50 宿主机守护定时 (optional systemd timers via FT_HOST_SYSTEMD_TIMERS)
    try:
        _raw_timers = os.environ.get("FT_HOST_SYSTEMD_TIMERS", "").strip()
        _timers = tuple(t.strip() for t in _raw_timers.split(",") if t.strip()) if _raw_timers else ()
        if not _timers:
            add("ok", "宿主机守护定时(systemd)", "未配置可选宿主机 systemd 定时单元（按需设置 FT_HOST_SYSTEMD_TIMERS）")
        else:
            _bad_t = []
            _ok_t = []
            for _tm in _timers:
                _tp = subprocess.run(["systemctl", "is-active", _tm], capture_output=True, text=True, timeout=5)
                _tst = (_tp.stdout or "").strip() or f"rc={_tp.returncode}"
                if _tp.returncode == 0 and _tst == "active":
                    _ok_t.append(_tm.replace(".timer", ""))
                else:
                    _bad_t.append(f"{_tm}={_tst}")
            if not _bad_t:
                add("ok", "宿主机守护定时(systemd)", "active: " + " / ".join(_ok_t))
            else:
                add("warn", "宿主机守护定时(systemd)", "异常: " + ", ".join(_bad_t), "请检查 systemctl status 对应 timer 单元", tier="P1")
    except Exception as _e_tm:
        add("warn", "宿主机守护定时(systemd)", f"检查异常 ({type(_e_tm).__name__})", tier="P1")
