#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""library_checks.py — 片库重复、音频误入库、断更、名实规范与占位影子审计（原 #16–#27）."""
import collections
import contextlib
import os
import re
import sqlite3
import time

from checks import CountedVerdict
from lib.ft_common import ep_of as shared_ep_of
from lib.ft_variant_retention import retention_decision


def _load_live_task_states(db_path):
    """读取 tasks 表实时状态，用于剔除晨间审计快照中已被后续自愈（停用/换源）解决的历史项。"""
    if not db_path or not os.path.exists(db_path):
        return None
    try:
        with contextlib.closing(sqlite3.connect("file:%s?mode=ro" % db_path, uri=True, timeout=10)) as con:
            return {
                int(r[0]): (bool(r[1]), str(r[2] or ""), str(r[3] or "").strip())
                for r in con.execute("SELECT id, enabled, shareurl, shareurl_ban FROM tasks")
            }
    except Exception:
        return None


def _is_dead_entry_still_active(entry, live_states):
    if live_states is None:
        return True
    try:
        tid = int(entry.get("id"))
    except (TypeError, ValueError):
        return True
    st = live_states.get(tid)
    if st is None:
        return False
    enabled, live_url, live_ban = st
    if not enabled:
        return False
    audited_url = str(entry.get("shareurl") or "").strip()
    if audited_url and live_url and live_url != audited_url and not live_ban:
        return False
    return True


def _is_task_still_enabled(entry, live_states):
    if live_states is None:
        return True
    try:
        tid = int(entry.get("id"))
    except (TypeError, ValueError):
        return True
    st = live_states.get(tid)
    return bool(st and st[0])


def run_library_checks(ctx):
    add = ctx.add
    PROJ = ctx.proj
    _load_json = ctx.load_json

    # 16 跨季同集号「大小完全相同」重复待人工核对
    try:
        _rv = _load_json(PROJ + "/_fill/dup2_review.json") or []
        if not isinstance(_rv, list):
            _rv = []
    except Exception:
        _rv = []
    # Preserve the review ledger; only exact current groups with a reviewed
    # retain-all decision are already resolved. Changed media returns to review.
    try:
        _rv_catalog = _load_json(PROJ + "/_fill/sizes139.json") or {}
    except Exception:
        _rv_catalog = {}
    _retained = [x for x in _rv if retention_decision(PROJ, x.get("files") or [], _rv_catalog)]
    _rv = [x for x in _rv if x not in _retained]
    if _rv:
        _cross_same = [x for x in _rv if "跨季" in str(x.get("reason") or "")]
        _detail_rv = "; ".join(
            "%s(%s)" % ((x.get("show") or "")[:18], "/".join(os.path.basename(f[1]) for f in (x.get("files") or [])[:2]))
            for x in _rv[:3]
        )
        if _cross_same:
            add("warn", "跨季同大小重复", CountedVerdict("%d 组待人工核对" % len(_rv), len(_rv)), _detail_rv)
        else:
            add("warn", "跨季同大小重复", CountedVerdict("%d 组异体积多版本待核对（跨季同大小 0 组）" % len(_rv), len(_rv)), _detail_rv, tier="P2")
    else:
        add("ok", "跨季同大小重复", "0 组待核对；已核实并存 %d 组" % len(_retained))

    # 21 同集同大小重名重复
    try:
        _szd = _load_json(PROJ + "/_fill/sizes139.json") or {}
    except Exception:
        _szd = {}

    _dup_groups = []
    _bysize = collections.defaultdict(list)
    for _p, _s in _szd.items():
        if not isinstance(_s, int) or _s <= 0:
            continue
        _lw = _p.lower()
        if not _lw.endswith((".mkv", ".mp4", ".iso", ".ts", ".avi", ".rmvb", ".mov")):
            continue
        _dirn, _base = os.path.split(_p)
        _bysize[(_dirn, _s)].append(_base)
    for _k, _names in _bysize.items():
        if len(_names) < 2:
            continue
        _eps = set(shared_ep_of(_n) for _n in _names)
        if len(_eps) != 1 or None in _eps:
            continue
        _dup_groups.append(_k[0].split("/家庭影院/")[-1] + " :: " + " | ".join(_names))
    if _dup_groups:
        add(
            "warn",
            "同集同大小重名重复",
            "%d 组（源侧双份，白占空间 + 重复卡片）" % len(_dup_groups),
            "; ".join(_dup_groups[:3]) + "  → 删其一 + 任务加负向 pattern 防回弹",
        )
    else:
        add("ok", "同集同大小重名重复", "0 组")

    # 23 音频/有声书误入库
    _AUDIO_EXT = (".mp3", ".m4a", ".flac", ".aac", ".wav", ".ape", ".ogg")
    _aud_tx = []
    try:
        with contextlib.closing(ctx.ro_conn()) as _ac:
            _aud_tx = [
                dict(r)
                for r in _ac.execute(
                    "select e.task_id, t.taskname, t.savepath, t.pattern, count(*) n, max(f.created_at) ts "
                    "from task_execution_files f join task_executions e on e.id=f.task_execution_id "
                    "left join tasks t on t.id=e.task_id "
                    "where f.status='success' and f.created_at > datetime('now','localtime','-72 hours') "
                    "and coalesce(t.enabled,1)=1 "
                    "and (lower(f.origin_name) like '%.mp3' or lower(f.origin_name) like '%.m4a' "
                    "     or lower(f.origin_name) like '%.flac' or lower(f.origin_name) like '%.aac' "
                    "     or lower(f.origin_name) like '%.wav') "
                    "group by e.task_id order by n desc limit 10"
                )
            ]
        _aud_tx = [x for x in _aud_tx if not (x["n"] <= 2 and "mp3|flac" in str(x.get("pattern") or ""))]
    except Exception:
        _aud_tx = []
    _aud_dirs = {}
    for _p0, _s0 in (_szd or {}).items():
        if not str(_p0).lower().endswith(_AUDIO_EXT):
            continue
        _aud_dirs.setdefault(os.path.dirname(_p0), 0)
        _aud_dirs[os.path.dirname(_p0)] += 1
    _aud_dirs = {d: n for d, n in _aud_dirs.items() if d.count("/") <= 4 and n >= 10}
    if _aud_tx or _aud_dirs:
        _parts = []
        for _x in _aud_tx[:3]:
            _parts.append("t%s %s×%d 文件" % (_x["task_id"], (_x["taskname"] or "")[:16], _x["n"]))
        for _d, _n in list(_aud_dirs.items())[:3]:
            _parts.append("%s 音频 %d" % (_d.split("/家庭影院/")[-1][:30], _n))
        add(
            "warn",
            "音频/有声书误入库",
            "近72h 转存音频 %d 批 / 云端音频目录 %d 个" % (len(_aud_tx), len(_aud_dirs)),
            "; ".join(_parts) + "  → 核实是否名不符实，删云端目录 + 停用任务",
        )
    else:
        add("ok", "音频/有声书误入库", "近72h 无音频转存，云端无纯音频目录")

    _live_tasks = _load_live_task_states(getattr(ctx, "db", None) or (PROJ + "/data/app.db"))

    # 24 追更静默断更
    _sa_p = PROJ + "/_fill/stale_audit.json"
    _sa, _sa_age = None, None
    try:
        _sa = _load_json(_sa_p)
        _sa_age = (time.time() - time.mktime(time.strptime(_sa["ts"], "%Y-%m-%dT%H:%M:%S"))) / 3600.0
    except Exception:
        _sa, _sa_age = None, None
    if _sa is None:
        add("warn", "追更静默断更", "审计文件缺失，请运行 scripts/ft_stale_audit.py")
    elif _sa_age is not None and _sa_age > 36:
        add("warn", "追更静默断更", "审计结果 %.0fh 前生成，超 36h 未更新" % _sa_age, "检查晨间编排 morning_pipeline (05:10) 中 7a.stale_audit")
    else:
        _c = _sa.get("counts") or {}
        _silent_live = [x for x in (_sa.get("silent") or []) if _is_task_still_enabled(x, _live_tasks)]
        _gap_live = [x for x in (_sa.get("enabled_gap") or []) if _is_task_still_enabled(x, _live_tasks)]
        _dead_live = [x for x in (_sa.get("src_dead_enabled") or []) if _is_dead_entry_still_active(x, _live_tasks)]
        _cnt_silent = len(_silent_live) if (_sa.get("silent") is not None) else (_c.get("silent", 0) or 0)
        _cnt_gap = len(_gap_live) if (_sa.get("enabled_gap") is not None) else (_c.get("enabled_gap", 0) or 0)
        _cnt_dead = len(_dead_live) if (_sa.get("src_dead_enabled") is not None) else (_c.get("src_dead_enabled", 0) or 0)
        _bad = _cnt_silent + _cnt_gap + _cnt_dead
        if _bad:
            _parts = []
            for _x in _silent_live[:2]:
                _parts.append("静默0/0 t%s %s×%d" % (_x.get("id"), (_x.get("name") or "")[:14], _x.get("count", 0)))
            for _x in _gap_live[:2]:
                _parts.append("缺口 t%s %s 源%s>云%s" % (_x.get("id"), (_x.get("name") or "")[:14], _x.get("src_max"), _x.get("cloud_max")))
            for _x in _dead_live[:2]:
                _parts.append("源死 t%s %s" % (_x.get("id"), (_x.get("name") or "")[:14]))
            add(
                "warn",
                "追更静默断更",
                CountedVerdict("静默%d 缺口%d 源死%d" % (_cnt_silent, _cnt_gap, _cnt_dead), _bad),
                "; ".join(_parts) + "  → 换源/启用备份任务/改 pattern",
            )
        else:
            _reconciled = max(0, len(_sa.get("src_dead_enabled") or []) - len(_dead_live))
            _rec_note = "；已自愈核销 %d" % _reconciled if _reconciled else ""
            add(
                "ok",
                "追更静默断更",
                "静默0 缺口0 源死0（审计 %.0fh 前%s；僵尸空任务 %d 个不计）" % (_sa_age or 0, _rec_note, _c.get("zombie_empty", 0) or 0),
            )

    # 24b 外部源停滞巡检（stall_audit：含 disabled/源失效任务，PanSou 全云盘标注对比片库）
    # 官方已播集数核验：云端已追平/外部混合合集 -> P2 观察；confirmed_true_gap
    # 只有自动介入失败(needs_manual/failed)才升级 P1，其余自动接管只记台账。
    try:
        _st_p = PROJ + "/_fill/stall_audit.json"
        _st = _load_json(_st_p)
        _st_age = (time.time() - os.path.getmtime(_st_p)) / 3600.0
        _st_gaps = _st.get("gaps") or []
        if _st_age > 36:
            add("warn", "外部源停滞巡检", "结果已 %.0fh 未更新（超 36h）" % _st_age, "检查 scripts/ft_stall_audit.py 定时任务")
        elif _st_gaps:
            try:
                from lib.ft_stall_official import classify_stall_gap, load_official_items
                _official_items = load_official_items(PROJ)
            except Exception:
                classify_stall_gap, _official_items = None, {}
            _active_gaps, _inactive_gaps = [], []
            _seen_ac, _seen_in = set(), set()
            for _g in _st_gaps:
                _cn = (_g.get("core") or "").strip() or (_g.get("dir") or "")
                if _g.get("enabled") is True or _g.get("lifecycle") == "auto_stalled":
                    if _cn not in _seen_ac:
                        _seen_ac.add(_cn)
                        _active_gaps.append(_g)
                else:
                    if _cn not in _seen_in:
                        _seen_in.add(_cn)
                        _inactive_gaps.append(_g)
            _active_cls = []
            for _g in _active_gaps:
                if classify_stall_gap is not None:
                    try:
                        _c = classify_stall_gap(_g, _official_items)
                    except Exception:
                        _c = dict(_g)
                else:
                    _c = dict(_g)
                if not _c.get("classification"):
                    _c["classification"] = "official_unknown"
                    _c["tier"] = "P2"
                _rem = _g.get("remediation") if isinstance(_g.get("remediation"), dict) else {}
                _rem_status = str(_c.get("remediation_status") or _g.get("remediation_status") or _rem.get("status") or _c.get("remediation_status") or "")
                _needs_manual = bool(
                    _c.get("classification") == "confirmed_true_gap"
                    and (_rem_status in ("needs_manual", "failed") or _c.get("needs_manual") is True)
                )
                _c["_needs_manual"] = _needs_manual
                _c["_remediation_status"] = _rem_status
                _active_cls.append(_c)
            _manual = [_g for _g in _active_cls if _g.get("_needs_manual")]
            _p2_active = [_g for _g in _active_cls if not _g.get("_needs_manual")]
            def _st_fmt(_x):
                _cl = _x.get("effective_cloud") or _x.get("cloud_ep") or _x.get("cloud_max")
                return "%s(云%s/外%s)" % ((_x.get("core") or "")[:14], _cl, _x.get("ext_max"))
            if _manual:
                _parts = [_st_fmt(_g) for _g in _manual[:4]]
                _extra = ("；另有 %d 部已归 P2 观察" % len(_p2_active)) if _p2_active else ""
                _note = ("；停追归档 %d 部归 P2 观察" % len(_inactive_gaps)) if _inactive_gaps else ""
                add(
                    "warn",
                    "外部源停滞巡检",
                    CountedVerdict(
                        "活跃追更外部源领先 %d 部（需处理 %d 部）；另有 %d 部已归 P2 观察" % (
                            len(_active_cls), len(_manual), len(_p2_active)),
                        len(_manual),
                    ),
                    "、".join(_parts) + _extra + _note + "  → 自动介入失败：无干净可用源或触发 139 风控/熔断，需人工处理",
                    tier="P1",
                )
            elif _p2_active:
                _parts = [_st_fmt(_g) for _g in _p2_active[:4]]
                _note = ("；停追归档 %d 部归 P2 观察" % len(_inactive_gaps)) if _inactive_gaps else ""
                add(
                    "warn",
                    "外部源停滞巡检",
                    CountedVerdict(
                        "活跃追更外部源领先 %d 部；需处理 0 部，另有 %d 部已归 P2 观察" % (
                            len(_active_cls), len(_p2_active)),
                        len(_p2_active),
                    ),
                    "、".join(_parts) + _note + "  → 官方已播核验/自动介入接管，不触发每日 P1；仅自动介入失败才推送",
                    tier="P2",
                )
            elif _inactive_gaps:
                _parts = [_st_fmt(_g) for _g in _inactive_gaps[:4]]
                add(
                    "warn",
                    "外部源停滞巡检",
                    CountedVerdict("活跃追更 0 部滞后；需处理 0 部，另有 %d 部已归 P2 观察" % len(_inactive_gaps), len(_inactive_gaps)),
                    "、".join(_parts) + "  → 已降级 P2 观察（不触发实时告警）",
                    tier="P2",
                )
            else:
                add("ok", "外部源停滞巡检", "已检 %s 部，未发现活跃追更滞后" % _st.get("count", 0))
        else:
            add(
                "ok",
                "外部源停滞巡检",
                "已检 %s 部，未发现外部源领先片库（查询失败 %s）" % (_st.get("count", 0), _st.get("query_errors", 0)),
            )
    except FileNotFoundError:
        add("ok", "外部源停滞巡检", "等待首次 stall_audit 巡检")
    except Exception as _e_st:
        add("warn", "外部源停滞巡检", "状态不可读: " + type(_e_st).__name__)
    # 25 追更体检
    try:
        _au = _load_json(PROJ + "/_fill/audit_all.json")
        _items = _au.get("items") or []
        _now2 = time.time()
        _ats = time.mktime(time.strptime(_au.get("ts", "1970-01-01 00:00:00"), "%Y-%m-%d %H:%M:%S"))
        _b = {"EXPIRED": [], "PATTERN_DEAD": [], "GAP": [], "SILENT": []}
        _reconciled_au = 0
        for _o in _items:
            if not _is_task_still_enabled(_o, _live_tasks):
                if _o.get("flags"):
                    _reconciled_au += 1
                continue
            _fl = _o.get("flags") or []
            _dead = "PATTERN_DEAD" in _fl
            _blinded = any("BLINDED" in x for x in _fl)
            if _blinded and not _dead:
                continue
            _is_movie = "/电影" in (_o.get("savepath") or "")
            for _f in _fl:
                if _f not in _b:
                    continue
                if _f == "EXPIRED" and not _is_dead_entry_still_active(_o, _live_tasks):
                    _reconciled_au += 1
                    continue
                if _blinded and _f != "PATTERN_DEAD":
                    continue
                if _is_movie and _f in ("SILENT", "GAP"):
                    continue
                if _f == "GAP" and (_o.get("recent00") or 0) < 1:
                    continue
                _b[_f].append(_o)
        _msg = " / ".join("%s %d" % (k, len(v)) for k, v in _b.items() if v)
        if (_now2 - _ats) > 36 * 3600:
            add("warn", "追更体检", "audit_all.json %.0f 小时未更新（cron 可能挂了）" % ((_now2 - _ats) / 3600))
        elif _msg:
            _names = [o.get("name", "")[:16] for o in (_b["PATTERN_DEAD"] + _b["EXPIRED"] + _b["SILENT"] + _b["GAP"])][:4]
            add("warn", "追更体检", CountedVerdict(_msg, len({id(o) for group in _b.values() for o in group})), "; ".join(_names))
        else:
            _live_cnt = sum(1 for _o in _items if _is_task_still_enabled(_o, _live_tasks))
            _rec_au_note = "；已自愈核销 %d" % _reconciled_au if _reconciled_au else ""
            add("ok", "追更体检", "源侧无失效/无静默/无缺口（%d 个启用任务%s）" % (_live_cnt, _rec_au_note))
    except FileNotFoundError:
        add("warn", "追更体检", "缺少 _fill/audit_all.json（先跑 scripts/ft_audit_all.py）")
    except Exception as _e3:
        add("warn", "追更体检", "检查异常 %s" % type(_e3).__name__)

    # 25b 电影错片与连载裸集号刮削巡检
    try:
        with contextlib.closing(sqlite3.connect("file:%s/data/app.db?mode=ro" % PROJ, uri=True, timeout=15)) as _con25b:
            _m_mis, _s_bare = [], []
            _noise_re = re.compile(
                r"中英|双语|字幕|简繁|内封|官中|国英|双音|蓝光|原盘|杜比|视界|高码|流媒体|正式版|最终版|重译|精校|电影版|日影|韩影|佬友|远鉴|字幕组|年糕|封装|超能勇士崛起"
            )
            for _fp, _fn in _con25b.execute(
                "SELECT full_path, name FROM drive_account_lsdir_cache WHERE full_path LIKE '/家庭影院/电影/%' AND is_dir=0"
            ):
                if not re.search(r"\.(?:mkv|mp4|iso|ts|m2ts)$", _fn or "", re.I):
                    continue
                _fd = (_fp or "").rsplit("/", 1)[0].split("/")[-1]
                if any(_k in _fd for _k in ("系列", "合集")):
                    continue
                _cfd = re.sub(r"\s*[\(（]\d{4}[\)）].*|\s*\{tmdb-\d+\}.*", "", _fd).strip()
                _fn_cn = set(re.findall(r"[\u4e00-\u9fff]", _noise_re.sub("", _fn or "")))
                _fd_cn = set(re.findall(r"[\u4e00-\u9fff]", _cfd))
                if len(_fn_cn) >= 2 and len(_fd_cn) >= 2 and not (_fn_cn & _fd_cn):
                    _m_mis.append(f"{_cfd}->{_fn[:24]}")
            _s_dirs = {}
            for _fp, _fn in _con25b.execute(
                "SELECT full_path, name FROM drive_account_lsdir_cache "
                "WHERE (full_path LIKE '/家庭影院/动漫/%' OR full_path LIKE '/家庭影院/电视剧/%') AND is_dir=0"
            ):
                _d = (_fp or "").rsplit("/", 1)[0]
                _s_dirs.setdefault(_d, []).append(_fn or "")
            for _d, _fns in _s_dirs.items():
                if any(re.search(r"(?i)S\d+E\d+", x) for x in _fns):
                    _b3 = [x for x in _fns if not re.search(r"(?i)S\d+E\d+", x) and re.match(r"^\d{3}\b", x)]
                    if _b3:
                        _s_bare.append(f"{_d.replace('/家庭影院/', '')}({len(_b3)}集裸号)")
        if _m_mis or _s_bare:
            _parts = []
            if _m_mis:
                _parts.append("疑似错片 %d 部: %s" % (len(_m_mis), ", ".join(_m_mis[:3])))
            if _s_bare:
                _parts.append("SxxExx混入三位裸号 %d 处: %s" % (len(_s_bare), ", ".join(_s_bare[:3])))
            add("warn", "片源名实与集号规范", " | ".join(_parts))
        else:
            add("ok", "片源名实与集号规范", "电影无张冠李戴，SxxExx 连载无裸集号混入")
    except Exception as _e25b:
        add("warn", "片源名实与集号规范", "检查异常: %s" % _e25b)

    # 26 占位影子/未声明孤儿
    _sh_p = PROJ + "/_fill/shadow_report.json"
    try:
        _sh = _load_json(_sh_p)
        _sh_age = (time.time() - os.path.getmtime(_sh_p)) / 3600
        _sh_shadow = _sh.get("shadow") or []
        _sh_und = _sh.get("orphan_undeclared") or []
        _sh_unknown = _sh.get("unverified") or []
        if _sh_age > 36:
            add("warn", "占位影子/孤儿", "shadow_report.json %.0fh 未更新（cron 可能挂了）" % _sh_age, "检查 cron: 08:25 ft_shadow_audit.py --live")
        elif _sh_shadow or _sh_und or _sh_unknown:
            _names = ["%s E%s" % (x.get("show", "")[:12], x.get("ep")) for x in (_sh_shadow + _sh_und)][:4]
            add("warn", "占位影子/孤儿", "影子 %d / 未声明孤儿 %d / 待核实 %d" % (len(_sh_shadow), len(_sh_und), len(_sh_unknown)), "; ".join(_names))
        else:
            add(
                "ok",
                "占位影子/孤儿",
                "0 影子 / 0 未声明孤儿（%d 个 STRM；预期未来占位%d）" % (_sh.get("total_strm", 0), len(_sh.get("expected_future") or [])),
            )
    except FileNotFoundError:
        add("warn", "占位影子/孤儿", "缺少 _fill/shadow_report.json（先跑 scripts/ft_shadow_audit.py）")
    except Exception as _e4:
        add("warn", "占位影子/孤儿", "检查异常 %s" % type(_e4).__name__)

    # 27 重复/多版本总审计
    _d3_p = PROJ + "/_fill/dup3_report.json"
    try:
        _d3 = _load_json(_d3_p)
        _d3_age = (time.time() - os.path.getmtime(_d3_p)) / 3600
        _d3s = _d3.get("summary") or {}
        _d3_non_e_rows = [r for _c in ("A", "B", "C", "D") for r in (_d3.get(_c) or []) if r.get("same_size")]
        _d3_safe = sum(len(r["delete"]) if r["cls"] == "A" else sum(len(x["files"]) for x in r["delete"]) for r in _d3_non_e_rows)
        _d3_safe_gb = round(
            sum(r["reclaim"] if r["cls"] == "A" else sum(f[1] for x in r["delete"] for f in x["files"]) for r in _d3_non_e_rows) / (2**30),
            1,
        )
        _d3_other_gb = _d3s.get("report_only_gb", 0)
        _d3_groups = _d3s.get("A", 0) + _d3s.get("B", 0) + _d3s.get("C", 0) + _d3s.get("D", 0) + _d3s.get("E", 0)
        if _d3_age > 36:
            add("warn", "重复/多版本审计", "dup3_report.json %.0fh 未更新（cron 可能挂了）" % _d3_age, "检查 cron: 08:40 ft_dup3_audit.py")
        elif _d3_safe:
            _d3_names = [(r.get("dir") or r.get("keep") or "").replace("/家庭影院/", "") for r in _d3_non_e_rows]
            add("warn", "重复/多版本审计", "跨目录/电影同体积重复 %d 个文件 / %.1f GB 可安全删" % (_d3_safe, _d3_safe_gb), "; ".join(_d3_names[:4]))
        else:
            add("ok", "重复/多版本审计", "%d 组多版本，无同体积重复；异体积待定 %.1f GB" % (_d3_groups, _d3_other_gb))
    except FileNotFoundError:
        add("warn", "重复/多版本审计", "缺少 _fill/dup3_report.json（先跑 scripts/ft_dup3_audit.py）")
    except Exception as _e5:
        add("warn", "重复/多版本审计", "检查异常 %s" % type(_e5).__name__)
