#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ops_checks.py — 模块化运维巡检 (#43–#47)."""
import collections
import contextlib
import hashlib
import ipaddress
import json
import os
import re
import sqlite3
import subprocess
import time

DEFAULT_PROJ = os.environ.get("FT_BASE_DIR") or os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _job_fail_threshold(every_min):
    """按调度周期分级失败阈值：日/周级关键任务单次失败即告警，小时级连挂2次，分钟级连挂3次防抖。"""
    ev = int(every_min or 60)
    if ev >= 1440:
        return 1
    if ev >= 60:
        return 2
    return 3


def _job_stale_allow_sec(every_min):
    """按调度周期分级超期窗口：低频任务（日/周）用 1.25x+6h 避免盲等 48h/14d。"""
    ev = int(every_min or 60)
    if ev >= 1440:
        return max(ev * 60 + 6 * 3600, int(ev * 60 * 1.25))
    return ev * 60 * 2 + 900


_INTERNAL_AUDIT_NETS = (
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("fe80::/10"),
    ipaddress.ip_network("fc00::/7"),
)


def _is_internal_audit_ip(raw_ip):
    """排除内网/回环/Docker 网桥探针 IP，防止误拉爆公网爆破峰值。"""
    s = str(raw_ip or "").strip()
    try:
        addr = ipaddress.ip_address(s)
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped:
        addr = addr.ipv4_mapped
    return any(addr in net for net in _INTERNAL_AUDIT_NETS)


def _bucket_audit_ip(raw_ip):
    """公网 IPv6 按 /64 聚合计数，IPv4 保持单地址，防止 /64 轮换逃逸 P0 阈值。"""
    s = str(raw_ip or "").strip()
    try:
        addr = ipaddress.ip_address(s)
    except ValueError:
        return s
    if isinstance(addr, ipaddress.IPv6Address):
        if addr.ipv4_mapped:
            return str(addr.ipv4_mapped)
        if not (addr.is_private or addr.is_loopback or addr.is_link_local):
            return str(ipaddress.ip_network(f"{addr}/64", strict=False))
    return str(addr)


def _quarantined_job_status(jname, every_min, proj):
    """Optional hook for quarantined maintenance jobs (disabled by default in open-source build)."""
    return None


def check_job_ledger(add, proj=DEFAULT_PROJ):
    """#43 调度任务台账（_fill/jobs.db，2026-11-30 按周期分级失败阈值 + err_tail 诊断）."""
    try:
        jdb = os.path.join(proj, "_fill", "jobs.db")
        if not os.path.exists(jdb):
            add("ok", "作业台账", "已部署，等待首批记录")
            return
        with contextlib.closing(sqlite3.connect("file:%s?mode=ro" % jdb, uri=True, timeout=10)) as jc:
            jnow = time.time()
            cols = {r[1] for r in jc.execute("PRAGMA table_info(runs)")}
            has_err_tail = "err_tail" in cols
            jstale, jfail, jlock, jtmo24, jn = [], [], [], [], 0
            jprotected, jproof = [], []
            for jname, jevery in jc.execute("select name, every_min from jobs").fetchall():
                jn += 1
                protected = _quarantined_job_status(jname, jevery, proj)
                if protected is True:
                    jprotected.append(jname)
                    continue
                if protected is False:
                    jproof.append(jname)
                allow = _job_stale_allow_sec(jevery)
                fail_need = _job_fail_threshold(jevery)
                first = jc.execute("select min(started_at) from runs where name=?", (jname,)).fetchone()[0] or jnow
                lastok = jc.execute(
                    "select max(ended_at) from runs where name=? and status in ('ok','finding')",
                    (jname,),
                ).fetchone()[0]
                if (lastok or first) < jnow - allow and first < jnow - allow:
                    jstale.append("%s(%.0fh)" % (jname, (jnow - (lastok or first)) / 3600))
                if has_err_tail:
                    last_rows = jc.execute(
                        "select status, err_tail from runs where name=? and status not in ('busy') order by started_at desc limit 6",
                        (jname,),
                    ).fetchall()
                else:
                    last_rows = [
                        (r[0], None)
                        for r in jc.execute(
                            "select status from runs where name=? and status not in ('busy') order by started_at desc limit 6",
                            (jname,),
                        ).fetchall()
                    ]
                last = [r[0] for r in last_rows]
                if len(last) >= fail_need and all(s in ("failed", "timeout") for s in last[:fail_need]):
                    et = next((str(r[1]).strip() for r in last_rows[:fail_need] if r[1]), "")
                    jfail.append(f"{jname}({et[:60]})" if et else jname)
                if len(last) >= 6 and all(s == "skipped_lock" for s in last):
                    jlock.append(jname)
                tmo_cnt = (
                    jc.execute(
                        "select count(*) from runs where name=? and status='timeout' and started_at >= ?",
                        (jname, jnow - 86400),
                    ).fetchone()[0]
                    or 0
                )
                if tmo_cnt >= 2:
                    jtmo24.append("%s(%d)" % (jname, tmo_cnt))
        jbad = jstale or jfail or jtmo24 or jproof  # 抢不到锁只作为超期原因注释，本身不单独告警
        add(
            "warn" if jbad else "ok",
            "作业台账",
            "隔离保护 %d（非业务成功）；" % len(jprotected) + "%d 个作业；超期未成功 %d / 连续失败 %d / 24h高频超时 %d（近6轮全抢不到锁 %d）"
            % (jn, len(jstale), len(jfail), len(jtmo24), len(jlock)),
            "; ".join(
                x
                for x in (
                    "隔离证明失效:" + ",".join(jproof) if jproof else "",
                    "隔离保护:" + ",".join(jprotected) if jprotected else "",
                    "超期:" + ",".join(jstale) if jstale else "",
                    "失败:" + ",".join(jfail) if jfail else "",
                    "24h超时:" + ",".join(jtmo24) if jtmo24 else "",
                    "锁:" + ",".join(jlock) if jlock else "",
                )
                if x
            ),
        )
    except Exception as e_job:
        add("warn", "作业台账", "状态不可读: " + type(e_job).__name__)


def check_strm_guard(add, proj=DEFAULT_PROJ):
    """#44 STRM 批量误删护栏（ft_strm_guard.py，每 5 分钟）."""
    try:
        with open(os.path.join(proj, "_fill", "strm_guard_state.json"), encoding="utf-8") as f:
            sg = json.load(f)
        sg_age = (time.time() - float(sg.get("last_check_at") or 0)) / 60.0
        sg_inc = float(sg.get("last_incident_at") or 0)
        sg_recent = sg_inc and time.time() - sg_inc < 24 * 3600
        pub_st_p = os.path.join(proj, "_fill", "strm_publish_state.json")
        pub_st = {}
        try:
            with open(pub_st_p, encoding="utf-8") as _pf:
                pub_st = json.load(_pf)
        except Exception:
            pub_st = {}
        pub_degraded = (
            pub_st.get("publish_status") == "degraded"
            or int(pub_st.get("invalid_raw_count") or 0) > 0
            or bool(pub_st.get("pending_placeholder_dirs"))
            or bool(pub_st.get("pending_replay"))
        )
        if sg.get("status") == "loop_blocked":
            add(
                "err",
                "STRM 批量误删护栏",
                "2h 内重复批量丢失，已停止自动回滚，需人工处理",
                str(sg.get("last_incident") or "")[:200],
                tier="P0",
            )
        elif sg.get("status") == "corrupt_detected":
            add(
                "err",
                "STRM 批量误删护栏",
                "检测到 %d 个损坏 STRM（已阻止污染基线快照）" % int(sg.get("corrupt_count") or 0),
                str(sg.get("last_incident") or "")[:200],
                tier="P0",
            )
        elif sg.get("status") == "corrupt_restored" and (time.time() - float(sg.get("last_incident_at") or 0) < 86400):
            add(
                "warn",
                "STRM 批量误删护栏",
                "24h 内检测到损坏 STRM 并已从好快照恢复 %d 个" % int(sg.get("corrupt_restored") or 0),
                str(sg.get("last_incident") or "")[:200],
                tier="P0",
            )
        elif pub_degraded:
            add(
                "warn",
                "STRM 批量误删护栏",
                "双缓冲发布降级（坏源 %d / 待重算目录 %d / 待重放 %s）" % (
                    int(pub_st.get("invalid_raw_count") or 0),
                    len(pub_st.get("pending_placeholder_dirs") or []),
                    "是" if pub_st.get("pending_replay") else "否",
                ),
                str((pub_st.get("placeholder_replay") or {}).get("err") or (pub_st.get("placeholder_manager") or {}).get("err") or (pub_st.get("invalid_raw_sample") or [""])[0])[:200],
                tier="P1",
            )
        elif sg_recent:
            add(
                "warn",
                "STRM 批量误删护栏",
                "24h 内发生批量丢失并已自动回滚",
                str(sg.get("last_incident") or "")[:200],
            )
        elif sg_age > 30:
            add("warn", "STRM 批量误删护栏", "护栏 %.0f 分钟未运行" % sg_age)
        else:
            add(
                "ok",
                "STRM 批量误删护栏",
                "快照 %s 条 / 当前 %s 条 / 阈值 %s"
                % (sg.get("snapshot_total", "?"), sg.get("total", "?"), sg.get("threshold", "?")),
            )
    except FileNotFoundError:
        add("ok", "STRM 批量误删护栏", "已部署，等待首次检查")
    except Exception as e_sg:
        add("warn", "STRM 批量误删护栏", "状态不可读: " + type(e_sg).__name__)


def check_api139_budget(add, proj=DEFAULT_PROJ):
    """#45 139 接口日调用预算（事前软预算；熔断器管 9596 事后）."""
    try:
        from lib.ft_guards import _budget_policy, api139_budget_level, api139_usage

        bu = api139_usage()
        blv = api139_budget_level()
        _probe_n = int(bu.get("dl302_probe") or 0)
        _probe_seg = (" · 内容探针 %d" % _probe_n) if _probe_n else ""
        bdesc = "今日 %d / 预算 %d（预览 %d · 转存 %d · 刷新 %d · OpenList %d%s）" % (
            bu.get("total", 0),
            _budget_policy(),
            bu.get("share_preview", 0),
            bu.get("task_run", 0),
            bu.get("lsdir_refresh", 0),
            bu.get("ol_list_refresh", 0) + bu.get("ol_write", 0) + bu.get("ol_get", 0),
            _probe_seg,
        )
        add(
            "ok" if blv == "ok" else "warn",
            "139 调用预算",
            bdesc,
            "" if blv == "ok" else "watchdog 已自动降频（tight=20min / over=45min）",
            tier=None if blv == "ok" else "P2",
        )
    except Exception as e_bu:
        add("warn", "139 调用预算", "状态不可读: " + type(e_bu).__name__)


# main 日志的匿名用户字段不证明 Authorization 缺失；仅识别已知探活形态，不能认证探针身份。
_SELF_PROBE_AUDIT_RE = re.compile(
    r'^\S+\s+-\s+-\s+\[[^\]]+\]\s+"HEAD /dav/? HTTP/(?:1\.[01]|2(?:\.0)?)"'
    r'\s+401\s+\d+\s+"-"\s+"curl/\d+(?:\.\d+){1,2}"(?:\s|$)'
)


def check_public_audit(add, proj=DEFAULT_PROJ, log_lines=None, today=None, now=None, local_v6_ips=None):
    """#46 公网入口异常审计（扫描当日全量行 + 单IP >=50 立即 P0）."""
    try:
        from ft_public_ban import _get_local_global_v6, normalize_ip
        from lib.ft_public_probe_receipts import receipt_budget, consume_receipt

        # 与自动封禁复用当前地址发现；只匹配单个 IPv6，不把本机 /64 或 IPv4-mapped 当白名单。
        local_v6 = _get_local_global_v6() if local_v6_ips is None else local_v6_ips
        local_v6 = frozenset(n for n in (normalize_ip(ip) for ip in local_v6) if n and ":" in n)
        today_ng = today or time.strftime("%d/%b/%Y")
        now_ts = time.time() if now is None else float(now)
        if log_lines is None:
            host_audit = os.path.join(proj, "logs", "nginx", "public-audit.log")
            if os.path.isfile(host_audit) and os.access(host_audit, os.R_OK):
                max_scan_bytes = 16 * 1024 * 1024
                raw_today = today_ng.encode("ascii", "ignore")
                lines = []
                for _ap in (host_audit + ".prev", host_audit):
                    if not (os.path.isfile(_ap) and os.access(_ap, os.R_OK)):
                        continue
                    with open(_ap, "rb") as hfb:
                        hfb.seek(0, os.SEEK_END)
                        fsize = hfb.tell()
                        if fsize > max_scan_bytes:
                            hfb.seek(fsize - max_scan_bytes)
                            hfb.readline()  # 对齐下一完整行
                        else:
                            hfb.seek(0)
                        lines.extend(
                            raw_ln.decode("utf-8", errors="replace")
                            for raw_ln in hfb
                            if raw_today in raw_ln
                        )
            else:
                ng_p = subprocess.run(
                    [
                        "docker",
                        "exec",
                        "cloud-auto-save-x",
                        "sh",
                        "-c",
                        "[ -r /var/log/nginx/public-audit.log ] || exit 2; "
                        f"grep -F '{today_ng}' /var/log/nginx/public-audit.log; rc=$?; [ $rc -le 1 ]",
                    ],
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                if ng_p.returncode != 0:
                    raise RuntimeError(f"docker_exec_rc={ng_p.returncode}")
                lines = (ng_p.stdout or "").splitlines()
        else:
            lines = list(log_lines)

        c401 = c403 = c404 = c302_dl = c429 = c5xx = 0
        self_probe_count = 0
        probe_receipts = receipt_budget(proj, now_ts)
        ip_auth_fail = collections.Counter()
        for ln in lines:
            if today_ng not in ln:
                continue
            raw_ip = ln.split(None, 1)[0]
            if _is_internal_audit_ip(raw_ip):
                continue
            m = re.search(r'"([^"]*)"\s+(\d{3})\s+', ln)
            if not m:
                continue
            req_s = m.group(1)
            sc = int(m.group(2))
            # 必须在 /64 归桶之前按精确 /128 排除；其余本机请求照常审计。
            if normalize_ip(raw_ip) in local_v6 and _SELF_PROBE_AUDIT_RE.match(ln):
                self_probe_count += 1
                continue
            if consume_receipt(ln, probe_receipts):
                self_probe_count += 1
                continue
            if sc == 401:
                c401 += 1
                ip_auth_fail[_bucket_audit_ip(raw_ip)] += 1
            elif sc == 403:
                c403 += 1
                ip_auth_fail[_bucket_audit_ip(raw_ip)] += 1
            elif sc == 404:
                c404 += 1
            elif sc == 302 and "/dl/" in req_s:
                c302_dl += 1
            elif sc == 429:
                c429 += 1
            elif sc >= 500:
                c5xx += 1

        max_ip_fail = max(ip_auth_fail.values(), default=0)
        ban_cnt = 0
        ban_state_path = os.path.join(proj, "_fill", "public_ban_state.json")
        if os.path.exists(ban_state_path):
            try:
                with open(ban_state_path, encoding="utf-8") as bf:
                    ban_st = json.load(bf)
                bans_map = ban_st.get("bans") if isinstance(ban_st, dict) else {}
                if isinstance(bans_map, dict):
                    ban_cnt = sum(
                        1
                        for v in bans_map.values()
                        if isinstance(v, dict) and float(v.get("expires_at") or 0) > now_ts
                    )
            except Exception:
                ban_cnt = 0

        verdict = "今日 401=%d · 403=%d · 404=%d · dl302=%d · 429=%d · 5xx=%d (单IP峰值=%d · 已封禁IP=%d · 自身预期探活=%d)" % (
            c401,
            c403,
            c404,
            c302_dl,
            c429,
            c5xx,
            max_ip_fail,
            ban_cnt,
            self_probe_count,
        )
        ng_brute_p0 = max_ip_fail >= 50
        ng_5xx_bad = c5xx >= 50
        ng_scan_spike = (c401 + c403) >= 200 or c429 >= 500
        if ng_brute_p0:
            add(
                "err",
                "公网入口异常审计",
                verdict,
                "单 IP 鉴权失败达到 P0 阈值，检查 /var/log/nginx/public-audit.log 与 public-deny.inc",
                tier="P0",
            )
        elif ng_5xx_bad or ng_scan_spike:
            add(
                "warn",
                "公网入口异常审计",
                verdict,
                (
                    "检查 /var/log/nginx/public-audit.log 与上游服务 5xx 异常"
                    if ng_5xx_bad
                    else "检查 /var/log/nginx/public-audit.log 是否存在外部扫描/爆破"
                ),
                tier="P1",
            )
        else:
            add("ok", "公网入口异常审计", verdict, "mv/dav 异常状态码处于正常基线")
    except Exception as e_ng:
        add("warn", "公网入口异常审计", "日志审计异常: " + type(e_ng).__name__, tier="P1")


def _reconcile_lagwatch_rows(rows, proj, budget_seconds=16):
    """Read-only recovery proof; never refresh the scan's timestamp or clear unknowns.

    Require every formerly missing episode in its exact live cloud leaf, a matching
    non-placeholder published STRM, and readable media with the expected size.
    Fail closed on database/API/probe errors and when the small work budget expires.
    """
    from pathlib import Path
    from urllib.parse import unquote
    from lib.ft_common import OpenListClient, VIDEO_EXTS, core_name, ep_of, season_of
    from lib.ft_safety import cloud_file_url, probe_media

    remaining, recovered = [], 0
    deadline = time.monotonic() + budget_seconds
    client = None
    listings = {}
    db_path = os.path.join(proj, "data", "app.db")
    try:
        db = sqlite3.connect("file:%s?mode=ro" % db_path, uri=True, timeout=1)
    except sqlite3.Error:
        return list(rows), 0
    with contextlib.closing(db):
        for row in rows:
            try:
                low, high = int(row["cloud"]), int(row["web"])
                if not 0 < low < high < 2000 or high - low > 256:
                    raise ValueError("invalid episode interval")
                ids = row.get("ids") or [row["id"]]
                paths = set()
                for tid in ids:
                    found = db.execute("SELECT savepath FROM tasks WHERE id=?", (int(tid),)).fetchone()
                    if found:
                        paths.add(str(found[0] or "").rstrip("/"))
                if len(paths) != 1:
                    raise ValueError("ambiguous task directories")
                target_season = season_of(row.get("name") or "")
                proved = set()
                for sp in sorted(paths):
                    parts = sp.split("/")
                    directory_season = season_of(parts[-1])
                    if (len(parts) != 4 or parts[:2] != ["", "家庭影院"]
                            or parts[2] not in ("动漫", "电视剧") or parts[-1] in ("", ".", "..")
                            or core_name(parts[-1]) != row.get("core")
                            or (target_season is not None and directory_season is not None
                                and target_season != directory_season)):
                        continue
                    if time.monotonic() >= deadline:
                        break
                    if client is None:
                        client = OpenListClient()
                    # Check every record: an earlier missing-token row must not
                    # leave a client that can start login on a subsequent row.
                    if not client._token:
                        break
                    if sp not in listings:
                        data = client.request(
                            "POST", "/api/fs/list",
                            payload={"path": "/139" + sp, "password": "", "page": 1,
                                     "per_page": 500, "refresh": True},
                            timeout=max(.1, min(4, deadline - time.monotonic())), _retry=False,
                        )
                        if data.get("code") != 200:
                            raise ValueError("live listing failed")
                        body = data.get("data")
                        items = body.get("content") if isinstance(body, dict) else None
                        if (not isinstance(items, list) or not isinstance(body.get("total"), int)
                                or body["total"] != len(items)):
                            raise ValueError("incomplete live listing")
                        listings[sp] = items
                    listed_seasons = {season_of(str(it.get("name") or "")) for it in listings[sp]
                                      if not it.get("is_dir") and str(it.get("name") or "").lower().endswith(VIDEO_EXTS)}
                    listed_seasons.discard(None)
                    if target_season is None and len(listed_seasons) > 1:
                        continue
                    for item in listings[sp]:
                        name = str(item.get("name") or "")
                        if (item.get("is_dir") or "/" in name or not name.lower().endswith(VIDEO_EXTS)
                                or int(item.get("size") or 0) <= 1048576):
                            continue
                        ep = ep_of(name)
                        file_season = season_of(name)
                        effective_season = file_season if file_season is not None else directory_season
                        if ((target_season is not None and effective_season != target_season)
                                or (file_season is not None and directory_season is not None
                                    and file_season != directory_season)):
                            continue
                        if ep is None or not low < ep <= high or ep in proved:
                            continue
                        local = Path(proj, "strm", *parts[2:], Path(name).stem + ".strm")
                        text = local.read_text(encoding="utf-8").strip()
                        expected = cloud_file_url(sp + "/" + name)
                        if len(text.splitlines()) != 1 or unquote(text) != unquote(expected):
                            continue
                        if time.monotonic() >= deadline:
                            break
                        proof = probe_media(text, int(item["size"]),
                                            timeout=max(.1, min(4, deadline - time.monotonic())))
                        if proof.get("status") == "available" and proof.get("actual_size") == int(item["size"]):
                            proved.add(ep)
                if all(ep in proved for ep in range(low + 1, high + 1)):
                    recovered += 1
                else:
                    remaining.append(row)
            except (OSError, ValueError, TypeError, KeyError, sqlite3.Error):
                remaining.append(row)
    return remaining, recovered


def _ids_from_records(seq):
    out = set()
    if isinstance(seq, dict):
        seq = list(seq.keys())
    for item in (seq or []):
        if isinstance(item, dict):
            for key in ("id", "task_id"):
                if item.get(key) is not None:
                    out.add(str(item[key]))
        elif isinstance(item, (str, int)):
            out.add(str(item))
    return {x for x in out if re.fullmatch(r"[0-9]{1,20}", x or "")}


def _lagwatch_evidence_ids(proj=DEFAULT_PROJ):
    """Read-only IDs proving a lag row is actionable rather than collection-count noise."""
    dead, pending, gap = set(), set(), set()
    try:
        with open(os.path.join(proj, "_fill", "stale_audit.json"), encoding="utf-8") as f:
            sa = json.load(f)
        if isinstance(sa, dict):
            dead |= _ids_from_records(sa.get("src_dead_enabled"))
            gap |= _ids_from_records(sa.get("enabled_gap"))
    except (OSError, ValueError, TypeError):
        pass
    try:
        with open(os.path.join(proj, "_fill", "audit_all.json"), encoding="utf-8") as f:
            au = json.load(f)
        for item in (au.get("items") or []) if isinstance(au, dict) else []:
            if isinstance(item, dict) and "GAP" in (item.get("flags") or []):
                gap |= _ids_from_records([item])
    except (OSError, ValueError, TypeError):
        pass
    try:
        with open(os.path.join(proj, "watch_state.json"), encoding="utf-8") as f:
            ws = json.load(f)
        for cur in ws.values() if isinstance(ws, dict) else []:
            if not isinstance(cur, dict):
                continue
            pending |= _ids_from_records(cur.get("pending"))
            summary = cur.get("pending_summary")
            if isinstance(summary, dict):
                pending |= _ids_from_records(summary.get("tasks"))
    except (OSError, ValueError, TypeError):
        pass
    paused = _watchdog_paused_task_ids(proj)
    return dead - paused, pending - paused, gap - paused


def _lag_sample(items, limit=4):
    return "、".join("%s(云%s/实%s)" % (x.get("name"), x.get("cloud"), x.get("web")) for x in items[:limit])


def check_lagwatch(add, proj=DEFAULT_PROJ):
    """#47 追更滞后监控；纯整季/合集计数差归 P2 周报，仅证据确凿才 P1."""
    try:
        lw_path = os.path.join(proj, "_fill", "lagwatch.json")
        with open(lw_path, encoding="utf-8") as f:
            lw = json.load(f)
        lw_age_h = (time.time() - os.path.getmtime(lw_path)) / 3600.0
        lw_items = lw.get("lag") or []
        recovered = 0
        if lw_items and lw_age_h <= 14:
            lw_items, recovered = _reconcile_lagwatch_rows(lw_items, proj)
        if lw_age_h > 14:
            add("warn", "追更滞后监控", "lagwatch 结果已 %.1fh 未更新" % lw_age_h, "检查 lagwatch cron", tier="P1")
        elif lw_items:
            dead_ids, pending_ids, gap_ids = _lagwatch_evidence_ids(proj)
            evidence = dead_ids | pending_ids | gap_ids
            p1_items, p2_items = [], []
            for x in lw_items:
                ids = {str(i) for i in ((x.get("ids") if isinstance(x.get("ids"), list) else []) or [x.get("id")]) if i is not None}
                (p1_items if ids & evidence else p2_items).append(x)
            if p1_items:
                extra = ("；其余 %d 部整季/合集计数差归P2周报" % len(p2_items)) if p2_items else ""
                add(
                    "warn",
                    "追更滞后监控",
                    "实测滞后 %d 部需处理（%s）%s" % (len(p1_items), _lag_sample(p1_items), extra),
                    "含 source_dead/watchdog pending/明确缺集证据；仅这些升级每日告警",
                    tier="P1",
                )
            else:
                add(
                    "warn",
                    "追更滞后监控",
                    "实测滞后 %d 部（%s）；P2周报·整季/合集计数差，未触发每日告警" % (
                        len(p2_items), _lag_sample(p2_items)),
                    "无 source_dead / watchdog pending / 明确缺集证据；仅按周报/静默台账汇总",
                    tier="P2",
                )
        else:
            add(
                "ok",
                "追更滞后监控",
                "实测滞后 0 部（已检 %s / 排播跳过 %s）%s" % (
                    lw.get("checked", 0), lw.get("skipped_sched", 0),
                    "；实时对账已追平 %s 部（云盘+正式STRM+媒体探针）" % recovered if recovered else "",
                ),
            )
    except FileNotFoundError:
        add("ok", "追更滞后监控", "等待首次 lagwatch 扫描")
    except Exception as e_lw:
        add("warn", "追更滞后监控", "状态不可读: " + type(e_lw).__name__, tier="P1")


_WATCHDOG_PENDING_ITEM = "追更重试闭环"
_WATCHDOG_REASONS = frozenset({
    "rate_limited", "auth_rejected_00010003", "run_failed", "no_file_progress",
    "execution_failed", "promotion_db_unavailable",
})


def _watchdog_paused_task_ids(proj=DEFAULT_PROJ):
    """Task IDs explicitly paused/observed or disabled in CASX; never alert daily.
    File schema: {"schema":1,"tasks":{"1575":{"reason":"paused_observation"}}}.
    A read failure is ignored so corrupt pause metadata cannot hide active failures.
    """
    paused = set()
    try:
        p = os.path.join(proj, "_fill", "watchdog_paused_observe.json")
        with open(p, encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            tasks = data.get("tasks")
            if isinstance(tasks, dict):
                paused.update(str(k) for k in tasks)
            elif isinstance(tasks, list):
                paused.update(str(k) for k in tasks)
            extra = data.get("paused_tasks")
            if isinstance(extra, (dict, list)):
                paused.update(str(k) for k in extra)
    except (FileNotFoundError, OSError, ValueError, TypeError):
        pass
    try:
        rp = os.path.join(proj, "_fill", "stall_remediation.json")
        with open(rp, encoding="utf-8") as f:
            rdata = json.load(f)
        rtasks = rdata.get("tasks") if isinstance(rdata, dict) else None
        if isinstance(rtasks, dict):
            for tid, rec in rtasks.items():
                if isinstance(rec, dict) and rec.get("status") in ("handled", "waiting_source", "alerted_no_source"):
                    paused.add(str(tid))
    except (FileNotFoundError, OSError, ValueError, TypeError):
        pass
    try:
        dbp = os.path.join(proj, "data", "app.db")
        if os.path.exists(dbp):
            with contextlib.closing(sqlite3.connect("file:%s?mode=ro" % dbp, uri=True, timeout=5)) as c:
                for tid, enabled in c.execute("select id, enabled from tasks"):
                    if enabled in (0, False):
                        paused.add(str(tid))
    except (OSError, sqlite3.Error):
        pass
    return {x for x in paused if re.fullmatch(r"[0-9]{1,20}", x or "")}


def check_watchdog_pending(add, proj=DEFAULT_PROJ):
    """Read-only pending health: bounded unknown grace; exhaustion needs a human.

    Prefer active pending over a potentially stale summary (write-ahead checkpoints
    can precede summary refresh). On summary-only input recompute from tasks, never
    trust counts to prove absence. Never render SID, names, URLs or raw reasons.
    """
    path = os.path.join(proj, "watch_state.json")
    try:
        with open(path, encoding="utf-8") as handle:
            state = json.load(handle)
    except FileNotFoundError:
        if not os.path.lexists(path):
            add("ok", _WATCHDOG_PENDING_ITEM, "旧版本未启用：watch_state.json 尚不存在")
            return
        add("warn", _WATCHDOG_PENDING_ITEM, "状态不可读", "reason=state_unreadable；人工检查 watchdog 状态文件", tier="P1")
        return
    except (OSError, ValueError, UnicodeError):
        add("warn", _WATCHDOG_PENDING_ITEM, "状态不可读", "reason=state_unreadable；人工检查 watchdog 状态文件", tier="P1")
        return

    try:
        if not isinstance(state, dict):
            raise ValueError("state shape")
        now = time.time()
        counts = collections.Counter()
        findings = []
        paused_ids = _watchdog_paused_task_ids(proj)
        paused_seen = []
        for cur in state.values():
            if not isinstance(cur, dict):
                raise ValueError("sid shape")
            summary = cur.get("pending_summary")
            if "pending_summary" in cur and (
                    not isinstance(summary, dict) or summary.get("schema_version") != 1
                    or not isinstance(summary.get("tasks"), dict)
                    or not isinstance(summary.get("counts"), dict)):
                raise ValueError("summary shape")
            active = "pending" in cur
            tasks = cur["pending"] if active else (summary or {}).get("tasks", {})
            if not isinstance(tasks, dict):
                raise ValueError("pending shape")
            # Sort only safe numeric IDs; never place untrusted identifiers in output.
            if any(not re.fullmatch(r"[0-9]{1,20}", key) for key in tasks):
                raise ValueError("task id")
            sid_counts = collections.Counter()
            for key in sorted(tasks, key=int):
                rec = tasks[key]
                if not isinstance(rec, dict):
                    raise ValueError("task shape")
                phase = rec.get("phase", "unknown")
                if phase not in ("unknown", "exhausted", "retry", "queued"):
                    raise ValueError("phase")
                attempts = rec.get("attempts", 0)
                if type(attempts) is not int or attempts < 0:
                    raise ValueError("attempts")
                if active:
                    successors = rec.get("successors", [])
                    if not isinstance(successors, list) or any(not isinstance(x, dict) for x in successors):
                        raise ValueError("successors")
                    queued = len(successors)
                else:
                    queued = rec.get("successor_count", 0)
                    if type(queued) is not int or queued < 0:
                        raise ValueError("successor count")
                counts[phase] += 1
                counts["queued"] += queued
                sid_counts[phase] += 1
                sid_counts["queued"] += queued
                stamp = rec.get("submitted_at")
                if phase == "unknown" and (type(stamp) not in (float, int)
                        or not 0 < stamp <= now):
                    raise ValueError("unknown timestamp")
                age = int(now - stamp) if type(stamp) in (float, int) and 0 < stamp <= now else 0
                is_paused = key in paused_ids
                if is_paused:
                    paused_seen.append(key)
                    continue
                if phase == "exhausted" or (phase == "unknown" and age >= 1800):
                    raw_reason = rec.get("reason")
                    reason = raw_reason if isinstance(raw_reason, str) and raw_reason in _WATCHDOG_REASONS else (
                        "other" if raw_reason else ("retry_exhausted" if phase == "exhausted" else "unknown"))
                    findings.append("taskID=%s phase=%s attempts=%d reason=%s wait_seconds=%d successor_count=%d"
                                    % (key, phase, attempts, reason, age, queued))
            if summary is not None and not active:
                declared = summary["counts"]
                if any(k not in ("unknown", "exhausted", "retry", "queued")
                       or type(v) is not int or v < 0 for k, v in declared.items()):
                    raise ValueError("summary counts")
                if {k: v for k, v in declared.items() if v} != {k: v for k, v in sid_counts.items() if v}:
                    raise ValueError("summary counts mismatch")
        verdict = "unknown=%d / exhausted=%d / retry=%d / queued=%d；需人工处理=%d" % (
            counts["unknown"], counts["exhausted"], counts["retry"], counts["queued"], len(findings))
        if paused_seen:
            verdict += "；已暂停观察=%d" % len(set(paused_seen))
        detail = "; ".join(findings[:20])
        if len(findings) > 20:
            detail += "; 其余异常=%d" % (len(findings) - 20)
        if findings:
            detail += "；若旧代 intent 缺失则属C类状态证据缺口；本项不证明STRM丢失；须核清意图/季集/对象身份；勿盲目重发或清除 exhausted"
            add("warn", _WATCHDOG_PENDING_ITEM, verdict, detail, tier="P1")
        elif paused_seen:
            add("warn", _WATCHDOG_PENDING_ITEM, verdict,
                "已暂停观察任务：" + ",".join("taskID=%s" % x for x in sorted(set(paused_seen), key=int))
                + "；不计入每日告警，归入周报/静默台账", tier="P2")
        else:
            add("ok", _WATCHDOG_PENDING_ITEM, verdict)
    except (ValueError, TypeError, OverflowError):
        add("warn", _WATCHDOG_PENDING_ITEM, "状态损坏或 schema 不兼容",
            "reason=state_invalid；人工检查 watchdog 状态结构，不自动清除 pending", tier="P1")


def run_ops_checks(add, proj=DEFAULT_PROJ):
    check_job_ledger(add, proj=proj)
    check_strm_guard(add, proj=proj)
    check_api139_budget(add, proj=proj)
    check_public_audit(add, proj=proj)
    check_lagwatch(add, proj=proj)
    check_watchdog_pending(add, proj=proj)
