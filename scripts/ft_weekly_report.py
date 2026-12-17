#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ft_weekly_report.py — 飞书家庭影院每周战报生成器 (2026-11-18 网易爆米花专版)

用法：
  python3 scripts/ft_weekly_report.py --stdout   # 直接输出 Markdown（供飞书 /report 实时查询）
  python3 scripts/ft_weekly_report.py --send     # 生成并投递至个人飞书队列（现有 Cron：每周日 21:00）
"""
import collections
import datetime
import json
import os
import re
import sqlite3
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from lib.ft_common import (
    CasxClient,
    DB_PATH,
    PROJ,
    VIDEO_EXTS,
    decode_139_token_expiry,
    send_feishu_notify,
)




def _local_probe_ips_and_suffixes():
    """Detect host self IPv4/IPv6 addresses and host suffixes so internal probes never pollute viewing stats."""
    from lib.ft_env import host_lan_ip
    ips = {"127.0.0.1", "::1", host_lan_ip(), "172.17.0.1"}
    suffixes = set()
    try:
        import subprocess
        out = subprocess.check_output(["ip", "-o", "addr", "show"], text=True, timeout=5)
        for line in out.splitlines():
            parts = line.split()
            if "inet" in parts:
                addr = parts[parts.index("inet") + 1].split("/")[0]
                ips.add(addr)
            elif "inet6" in parts:
                addr = parts[parts.index("inet6") + 1].split("/")[0].lower()
                ips.add(addr)
                if "::" in addr and not addr.startswith(("fe80:", "::1")):
                    suf = addr.split("::", 1)[1]
                    if suf and len(suf) <= 8:
                        suffixes.add("::" + suf)
    except Exception:
        pass
    return ips, suffixes


def _is_internal_probe(real_ip, path, local_ips, local_v6_suffixes):
    p = str(path or "")
    if "__hc_" in p or "_probe" in p.lower():
        return True
    ip = str(real_ip or "").strip().lower()
    if not ip:
        return True
    if ip in local_ips:
        return True
    if ip.startswith("172."):
        try:
            oct2 = int(ip.split(".")[1])
            if 16 <= oct2 <= 31:
                return True
        except Exception:
            pass
    if any(ip.endswith(suf) for suf in local_v6_suffixes):
        return True
    return False


def _report_timestamp(value):
    try:
        return datetime.datetime.fromtimestamp(float(value), datetime.timezone(datetime.timedelta(hours=8))).isoformat()
    except (ValueError, TypeError, OSError, OverflowError):
        return '未记录'


def _llm_status_line():
    """Read only the dedicated key source; never expose values or call a model."""
    config = {}
    try:
        with open(os.path.join(PROJ, '.llm_env'), encoding='utf-8') as stream:
            for raw in stream:
                line = raw.strip()
                if line and not line.startswith('#') and '=' in line:
                    key, value = line.split('=', 1)
                    config[key.strip()] = value.strip().strip('\x27\"')
    except OSError:
        pass
    configured = any(os.environ.get(k) for k in ('FT_LLM_API_KEY', 'COMMANDCODE_API_KEY')) or any(
        config.get(k) for k in ('FT_LLM_API_KEY', 'OPENAI_API_KEY', 'COMMANDCODE_API_KEY'))
    if not configured:
        return '- LLM 名实校验：独立密钥未配置，当前走确定性规则兜底'
    try:
        with open(os.path.join(PROJ, '_fill', 'llm_gate_stats.json'), encoding='utf-8') as stream:
            stats = json.load(stream)
        if not isinstance(stats, dict):
            raise ValueError('invalid stats')
    except (OSError, ValueError):
        return '- LLM 名实校验：已配置，尚无有效调用记录；不表示正在运行'
    outcome = str(stats.get('last_outcome') or '未记录')
    # Outcome names are internal enums. Do not copy last_detail (may contain
    # user inputs, URLs or remote errors) into operational reports.
    if not re.fullmatch('[a-z_]{1,40}', outcome):
        outcome = '未记录'
    return f"- LLM 名实校验：已配置；最近结果 {outcome}，时间 {_report_timestamp(stats.get('last_ts'))}（记录不代表正在运行）"


def _collect_p2_and_autoheal_digest(days=7):
    """汇总近 N 天静默自愈次数与 P2 非紧急台账（139平台屏蔽/异体积多版本待核对）。"""
    cutoff = datetime.datetime.now().timestamp() - days * 86400
    out = []

    # 1. 近 N 天静默自愈统计
    ah_file = os.path.join(PROJ, "_fill", "autoheal_history.jsonl")
    healed_cnt = collections.Counter()
    failed_cnt = 0
    if os.path.exists(ah_file):
        try:
            with open(ah_file, encoding="utf-8") as f:
                for ln in f:
                    ln = ln.strip()
                    if not ln:
                        continue
                    try:
                        rec = json.loads(ln)
                    except Exception:
                        continue
                    if float(rec.get("ts") or 0) < cutoff:
                        continue
                    if rec.get("resolved"):
                        healed_cnt[str(rec.get("item") or rec.get("healer") or "unknown")] += 1
                    else:
                        failed_cnt += 1
        except OSError:
            pass
    if healed_cnt:
        desc = "、".join(f"{k}×{v}" for k, v in healed_cnt.most_common(5))
        out.append(f"- 静默自愈：**{sum(healed_cnt.values())}** 次（{desc}）" + (f"；未彻底收敛 {failed_cnt} 次" if failed_cnt else ""))
    else:
        out.append("- 静默自愈：本周未记录成功自愈事件（不能据此推断全时段无故障）")

    # 2. 139 平台单方屏蔽 (cloud_restricted) P2 账本
    ca_file = os.path.join(PROJ, "_fill", "content_audit.json")
    if os.path.exists(ca_file):
        try:
            with open(ca_file, encoding="utf-8") as content_stream:
                ca = json.load(content_stream)
            findings = ca.get("findings") or {}
            restricted_shows = collections.Counter()
            other_cnt = 0
            for k, v in findings.items():
                if not isinstance(v, dict):
                    continue
                if v.get("status") == "cloud_restricted":
                    parts = str(k).strip("/").split("/")
                    show = parts[1] if len(parts) >= 2 else parts[0]
                    restricted_shows[show] += 1
                else:
                    other_cnt += 1
            _cs = ca.get("coverage_stats") if isinstance(ca.get("coverage_stats"), dict) else {}
            if _cs and int(_cs.get("real_strm_count") or 0) > 0:
                _cov_str = (
                    f"；历史尝试覆盖 **{_cs.get('checked_ever_count')}/{_cs.get('real_strm_count')}** ({_cs.get('checked_ever_pct')}%，不是可播率) · "
                    f"14d/30d={_cs.get('cov_14d_pct')}%/{_cs.get('cov_30d_pct')}% · "
                    f"未检盲区 {_cs.get('never_checked_real_count')} "
                    f"(按每天两轮满额且55%用于盲区的条件估算：{_cs.get('est_backlog_clear_days')}天)"
                )
                if "observed_unique_real_per_day" in _cs:
                    _cov_str += (
                        f"；旧短窗口{_cs.get('observed_window_days')}日去重探测 {_cs.get('observed_unique_real_per_day')}/天"
                        f"，14日超期/未检 {_cs.get('overdue_14d_real_count')}"
                        f"；本轮老片 {_cs.get('rotation_checked_this_run')}/{_cs.get('rotation_target_this_run')}"
                    )
                    if "observed_7d_conclusive_real_count" in _cs:
                        _cov_str += f"；窗口内取得明确结果 {_cs.get('observed_7d_conclusive_real_count')} 条（含已确认异常）"
                if "container_confirmed_real_count" in _cs:
                    _cov_str += (f"；新版容器头证据 {_cs.get('container_confirmed_real_count')} 条"
                                 f"，明确结论记录 {_cs.get('conclusive_recorded_real_count')} 条"
                                 f"，缺结果 {_cs.get('evidence_not_recorded_real_count', '未记录')} 条"
                                 f"（历史仅记探测时间的条目不追认内容验证，未做全片解码/身份核验）")
                    for _w, _net in (_cs.get("net_backlog_windows") or {}).items():
                        if _net.get("observed_calendar_days", 0) > 0:
                            _cov_str += (f"；{_w}日窗口实际{_net['observed_calendar_days']}日未检净变化"
                                         f" {_net.get('never_attempted_change', 0):+d}"
                                         f"（片库变化 {_net.get('real_catalog_change', 0):+d}）")
            else:
                _cat_cnt = int(ca.get("catalog_strm_count") or 0)
                _chk_cnt = len(ca.get("checked") or {})
                _cov_str = f"；旧历史尝试覆盖 **{_chk_cnt}/{_cat_cnt}** ({_chk_cnt*100.0/_cat_cnt:.1f}%，不是可播率)" if _cat_cnt > 0 else ""
            if restricted_shows:
                top_r = "、".join(f"《{s}》({n}集)" for s, n in restricted_shows.most_common(4))
                out.append(f"- 139 平台屏蔽台账（P2 仅汇总不实时打扰）：共 **{sum(restricted_shows.values())}** 集（{top_r}）{_cov_str}")
            elif _cov_str:
                out.append(f"- 正片可用性探针：{_cov_str.lstrip('；')}")
            progress = _cs.get('evidence_progress') or {}
            if progress:
                counts = progress.get('today_counts') or {}
                cohort = progress.get('legacy_cohort') or {}
                out.append(f"- 新证据产出（北京时间 {progress.get('today')}，开始 {_report_timestamp(progress.get('tracking_started_at'))}）："
                           f"首次明确 {counts.get('first_conclusive_count', 0)}、首次容器成功 {counts.get('first_container_success_count', 0)}、"
                           f"复测 {counts.get('recheck_count', 0)}；旧库固定队列尚缺明确结果 "
                           f"{cohort.get('remaining_without_conclusive_count', 0)}/{cohort.get('initial_missing_outcome_count', 0)}。"
                           "首次按路径/源URL/缓存大小版本计；不追认旧尝试，unknown后首次明确可同时是复测。")
            _ack_deltas = ca.get("ack_dir_deltas") if isinstance(ca.get("ack_dir_deltas"), dict) else {}
            if _ack_deltas:
                _d_parts = [f"{k.rstrip('/').split('/')[-1]}(+{len(v)}集)" for k, v in _ack_deltas.items() if v]
                if _d_parts:
                    out.append(f"- 目录级屏蔽豁免新增波动（P2 复核）：{'、'.join(_d_parts[:4])}")
            if other_cnt:
                out.append(f"- 待跟进内容异常：**{other_cnt}** 条（详见 `_fill/content_audit.json`）")
        except Exception:
            pass

    # Only read the dedicated ledger. Report generation never starts a window.
    try:
        with open(os.path.join(PROJ, "_fill", "longterm_metrics", "summary.json"), encoding="utf-8") as stream:
            lm = json.load(stream)
        out.append(f"- 固定窗口验收：T0 {lm.get('started_at_local')}；完整日从 {lm.get('window_start_local')} 起算（T0 当日仅部分基线）；"
                   f"采集状态 {lm.get('collection_status', 'missing')}；更新时间 {_report_timestamp(lm.get('generated_at'))}；"
                   "结束后冻结存档，不代表最近7/30日状态")
        for span in ("7", "14"):
            window = (lm.get("windows") or {}).get(span) or {}
            out.append(f"  · {span}日验收：{window.get('status', 'missing')}，真实轮检日 {window.get('actual_audit_days', 0)}/{span}；"
                       f"到期 {window.get('due_at_local')}；缺证据 {len(window.get('missing') or [])} 项，未达标 {len(window.get('failed') or [])} 项")
    except (OSError, ValueError, TypeError):
        out.append("- 长期实测：尚无有效独立账本，旧短窗口不代表 7/14 日验收通过")

    # The rolling ledger is separate from the immutable acceptance window.
    try:
        with open(os.path.join(PROJ, '_fill', 'rolling_ops_metrics.json'), encoding='utf-8') as stream:
            rolling = json.load(stream)
        updated = rolling.get('generated_at')
        try:
            freshness = '新鲜' if 0 <= time.time() - float(updated) <= 7200 else '已过期'
        except (ValueError, TypeError, OverflowError):
            freshness = '时间缺失'
        out.append(f"- 持续运维采样：状态 {rolling.get('status', 'missing')}/{freshness}；开始 {_report_timestamp(rolling.get('started_at'))}，更新 {_report_timestamp(updated)}（小时采样，不是连续SLA）")
        for span, window in (rolling.get('windows') or {}).items():
            maturity = '已满窗口' if window.get('window_fully_elapsed') is True else '观察未满窗口'
            out.append(f"  · 滚动{span}日（{maturity}）：实际/应采小时样本 {window.get('sampled_hours', 0)}/{window.get('expected_hours', 0)}，缺采 {window.get('missing_hours', 0)}；P0失败/缺证据 "
                       f"{window.get('p0_failed_hours', 0)}/{window.get('p0_missing_hours', 0)}；"
                       f"Mac待确认延迟P50/P95 {window.get('mac_pending_seconds_p50')}/{window.get('mac_pending_seconds_p95')} 秒；"
                       "不是全链路到片耗时")
    except (OSError, ValueError, TypeError):
        out.append('- 持续运维采样：尚无滚动账本，不复用固定验收结论')

    # 2b. 139 屏蔽跨盘（115/光鸭）替代源与解封复测线索
    rr_file = os.path.join(PROJ, "_fill", "restricted_recheck.json")
    if os.path.exists(rr_file):
        try:
            rr = json.load(open(rr_file, encoding="utf-8"))
            unb = rr.get("unblocked_dirs") or []
            alts = rr.get("alt_candidates") or []
            if unb:
                out.append(f"- 🎉 139 疑似解封可播：**{len(unb)}** 部（" + "、".join(str(x).split("/")[-1] for x in unb[:4]) + "）")
            if alts:
                alt_desc = "、".join(
                    f"《{x.get('title') or str(x.get('dir','')).split('/')[-1]}》(115:{x.get('115',0)}/光鸭:{x.get('guangya',0)})"
                    for x in alts[:4]
                )
                out.append(f"- 🔎 屏蔽内容跨盘替代线索：**{len(alts)}** 部（{alt_desc}，详见 `_fill/restricted_recheck.json`）")
        except Exception:
            pass

    # 3. 异体积多版本待核对（高清择优自动化 review）
    qc_file = os.path.join(PROJ, "_fill", "quality_cleanup.json")
    if os.path.exists(qc_file):
        try:
            qc = json.load(open(qc_file, encoding="utf-8"))
            rev = qc.get("review") or []
            if rev:
                titles = []
                for item in rev[:4]:
                    if isinstance(item, dict):
                        t = item.get("title") or item.get("dir") or item.get("path") or ""
                        titles.append(os.path.basename(str(t).rstrip("/")))
                    else:
                        titles.append(os.path.basename(str(item).rstrip("/")))
                titles = [x for x in titles if x]
                t_str = "、".join(f"《{x}》" for x in titles) if titles else ""
                out.append(f"- 多版本保留待核对（同分辨率异剪辑/音轨）：**{len(rev)}** 组" + (f"（{t_str}）" if t_str else ""))
        except Exception:
            pass

    # 4. 本地 NFO/海报预刮削与外挂中文字幕覆盖度
    nfo_f = os.path.join(PROJ, "_fill", "nfo_sidecar_state.json")
    sub_f = os.path.join(PROJ, "_fill", "sub_fetcher_state.json")
    nfo_part = ""
    sub_part = ""
    if os.path.exists(nfo_f):
        try:
            ns = (json.load(open(nfo_f, encoding="utf-8")).get("stats") or {})
            if ns.get("total_dirs"):
                nfo_part = f"本地 NFO/海报已覆盖 **{ns.get('dirs_with_nfo', 0)}/{ns.get('total_dirs', 0)}** 目录"
        except Exception:
            pass
    if os.path.exists(sub_f):
        try:
            ss = (json.load(open(sub_f, encoding="utf-8")).get("stats") or {})
            sub_part = f"自动外挂中字累计 **{ss.get('total_local_subs', 0)}** 条"
        except Exception:
            pass
    if nfo_part or sub_part:
        out.append("- 爆米花体验增强：" + " · ".join(x for x in (nfo_part, sub_part) if x))

    # 4. 本地 NFO Sidecar 未匹配 TMDB (fallback) 目录台账
    if os.path.exists(nfo_f):
        try:
            ns = json.load(open(nfo_f, encoding="utf-8"))
            fb_dirs = [
                k for k, v in (ns.get("dirs") or {}).items()
                if isinstance(v, dict) and v.get("status") == "fallback"
            ]
            if fb_dirs:
                sample = "、".join(os.path.basename(x) for x in fb_dirs[:6])
                out.append(f"- NFO 未匹配 TMDB：**{len(fb_dirs)}** 个目录（如：{sample}）")
        except Exception:
            pass

    # 5. LLM 名实校验门控状态（物理隔离独立配置）
    out.append(_llm_status_line())

    # 6. 影库结构治理（patrol 缺集/高危命名 + library_audit 错类目/动漫归类债）
    ps_file = os.path.join(PROJ, "_fill", "patrol_summary.json")
    if os.path.exists(ps_file):
        try:
            with open(ps_file, encoding="utf-8") as _psf:
                ps = json.load(_psf)
            sgaps = ps.get("series_gaps") or []
            nrisks = ps.get("naming_risks") or []
            if sgaps:
                g_desc = "、".join(
                    f"《{(g.get('dirs') or [g.get('key','')])[0]}》(缺{g.get('missing_count',0)}集)"
                    for g in sgaps[:4]
                )
                out.append(f"- 影库中间缺集（patrol）：共 **{len(sgaps)}** 部（{g_desc}）")
            if nrisks:
                out.append(f"- 爆米花丢集高危结构（多子目录无季标）：**{len(nrisks)}** 个（{'、'.join(nrisks[:3])}）")
        except Exception:
            pass

    la_file = os.path.join(PROJ, "_fill", "library_audit.json")
    if os.path.exists(la_file):
        try:
            with open(la_file, encoding="utf-8") as _laf:
                la = json.load(_laf)
            las = la.get("summary") or {}
            mf = int(las.get("misfiled") or 0)
            ait = int(las.get("anime_in_tv") or 0)
            parts_la = []
            if mf:
                mf_names = [os.path.basename(str(x.get("dir") or "")) for x in (la.get("misfiled") or [])[:3]]
                parts_la.append(f"错归类 **{mf}** 个（{'、'.join(x for x in mf_names if x)}）")
            if ait:
                ait_names = [str(x).split(" (")[0] for x in (la.get("anime_in_tv") or [])[:4]]
                parts_la.append(f"电视剧目录下动漫 **{ait}** 部（如：{'、'.join(ait_names)}）")
            if parts_la:
                out.append("- 影库分类治理债（P2）：" + " · ".join(parts_la))
        except Exception:
            pass

    return out


def build_report(days=7):
    now = datetime.datetime.now()
    since = (now - datetime.timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
    con = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=20)
    con.row_factory = sqlite3.Row

    # 1. 本周转存统计
    q_trans = """
        SELECT t.savepath, t.taskname, tef.target_name, tef.size, tef.created_at
        FROM task_execution_files tef
        JOIN task_executions te ON te.id = tef.task_execution_id
        JOIN tasks t ON t.id = te.task_id
        WHERE tef.status IN ('success', 'transferred') AND tef.created_at >= ?
    """
    new_movies = []
    series_eps = collections.Counter()
    total_trans_bytes = 0
    total_trans_files = 0
    seen_mv = set()

    for r in con.execute(q_trans, (since,)):
        fn = str(r["target_name"] or "")
        if os.path.splitext(fn)[1].lower() not in VIDEO_EXTS:
            continue
        sz = int(r["size"] or 0)
        total_trans_files += 1
        total_trans_bytes += sz
        sp = str(r["savepath"] or "")
        leaf = sp.rstrip("/").rsplit("/", 1)[-1] or str(r["taskname"] or "")
        if "/电影/" in sp:
            if leaf not in seen_mv:
                seen_mv.add(leaf)
                new_movies.append((leaf, round(sz / 1073741824.0, 1)))
        else:
            series_eps[leaf] += 1

    # 2. 本周网易爆米花 / 302 播放表现（过滤 NAS 本机/Docker 内部探针流量）
    local_ips, local_v6_suffixes = _local_probe_ips_and_suffixes()
    q_play = """
        SELECT path, status_code, total_ms, real_ip
        FROM playback_records
        WHERE created_at >= ?
    """
    play_shows = collections.Counter()
    ok_plays = 0
    probe_plays = 0
    latencies = []
    for r in con.execute(q_play, (since,)):
        code = int(r["status_code"] or 0)
        p = str(r["path"] or "")
        if code in (200, 206, 301, 302, 307, 308):
            if _is_internal_probe(r["real_ip"], p, local_ips, local_v6_suffixes):
                probe_plays += 1
                continue
            ok_plays += 1
            if r["total_ms"] is not None:
                latencies.append(float(r["total_ms"]))
            parts = [x for x in p.split("/") if x and x not in ("dl", "auto", "电影", "电视剧", "动漫")]
            if parts:
                play_shows[parts[0]] += 1

    # 3. 全库资产规模
    tot_vids = con.execute(
        "SELECT COUNT(*) FROM drive_account_lsdir_cache WHERE is_dir=0 AND full_path LIKE '/家庭影院/%' "
        "AND (lower(name) LIKE '%.mkv' OR lower(name) LIKE '%.mp4' OR lower(name) LIKE '%.iso' OR lower(name) LIKE '%.ts')"
    ).fetchone()[0]
    con.close()

    # 4. 4K 洗版记录
    upg_list = []
    ap_file = os.path.join(PROJ, "autopilot_state.json")
    if os.path.exists(ap_file):
        try:
            ap = json.load(open(ap_file, encoding="utf-8"))
            for k, v in ap.items():
                if str(k).startswith("upg:") and isinstance(v, dict) and v.get("status") == "upgraded":
                    ts = str(v.get("ts") or "")[:19]
                    if ts >= since[:19].replace(" ", "T")[:10]:
                        upg_list.append(f"{k[4:]} ({v.get('old_gb')}G ➔ {v.get('new_gb')}G)")
        except Exception:
            pass

    # 5. 139 容量与令牌健康度
    cap_line = "未知"
    try:
        casx = CasxClient()
        st, accs = casx.request("GET", "/drive-accounts", timeout=15)
        acc_list = accs if isinstance(accs, list) else ((accs.get("items") or accs.get("data") or []) if isinstance(accs, dict) else [])
        m_acc = next((a for a in acc_list if a.get("enabled") and a.get("drive_type") == "cloud139"), None)
        if st == 200 and m_acc:
            used_tb = (m_acc.get("used_space") or 0) / (1024**4)
            tot_tb = (m_acc.get("total_space") or 0) / (1024**4)
            ratio = float(m_acc.get("usage_ratio") or 0) * 100.0
            tmeta = decode_139_token_expiry(((m_acc.get("config") or {}).get("authorization")) or "")
            tdays = f" · Token 剩余 `{tmeta['days_left']:.1f}` 天" if tmeta.get("valid") else ""
            cap_line = f"`{used_tb:.2f} / {tot_tb:.2f} TiB` (`{ratio:.1f}%`){tdays}"
    except Exception:
        pass

    p50_ms = int(sorted(latencies)[len(latencies) // 2]) if latencies else 0
    period_str = f"{(now - datetime.timedelta(days=days)).strftime('%m.%d')} ~ {now.strftime('%m.%d')}"

    lines = [
        f"🍿 **家庭影院周度战报（{period_str} · 网易爆米花专版）**",
        "",
        f"📊 **核心概览**",
        f"- 全库可播正片：**`{tot_vids:,}`** 部/集（OpenList WebDAV 零缓存直通）",
        f"- 近 {days} 天新增入库：**`{total_trans_files}`** 个视频（共 **`{total_trans_bytes / 1073741824.0:.1f} GB`**）",
        f"- 302 直链点播请求：**`{ok_plays}`** 次成功响应（中位解析耗时 **`{p50_ms} ms`**）",
        f"- 139 云盘水位：{cap_line}",
    ]

    if new_movies:
        mv_str = "、".join(f"《{m}》({g}G)" for m, g in new_movies[:8])
        lines.extend(["", f"🎬 **新入库电影（共 {len(new_movies)} 部）**", f"- {mv_str}"])

    if series_eps:
        top_s = "、".join(f"《{k}》(+{v}集)" for k, v in series_eps.most_common(8))
        lines.extend(["", f"📺 **自动追更热剧/国漫（共 {len(series_eps)} 部有更新）**", f"- {top_s}"])

    if upg_list:
        lines.extend(["", f"✨ **4K 蓝光 ISO / REMUX 自动洗版升级**", f"- {'、'.join(upg_list[:6])}"])

    if play_shows:
        top_p = "、".join(f"《{k}》({v}次)" for k, v in play_shows.most_common(5))
        lines.extend(["", f"🔥 **本周观影热榜**", f"- {top_p}"])

    p2_lines = _collect_p2_and_autoheal_digest(days=days)
    if p2_lines:
        lines.extend(["", "🛡️ **本周自愈与 P2 账本摘要**"] + p2_lines)

    lines.extend([
        "",
        "💡 *飞书快捷指令：发 `/点播 片名` 或 `/want 片名` 搜片点播 · `/选源 序号` 入库 · `/删片 片名` 回收空间 · `/report` 看战报*",
    ])
    return "\n".join(lines)


def main():
    days = int(sys.argv[sys.argv.index("--days") + 1]) if "--days" in sys.argv else 7
    md = build_report(days=days)
    if "--stdout" in sys.argv or "--send" not in sys.argv:
        print(md)
    if "--send" in sys.argv:
        ok = send_feishu_notify(md)
        print(f"[weekly_report] send_feishu_notify -> {ok}")
        return 0 if ok else 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
