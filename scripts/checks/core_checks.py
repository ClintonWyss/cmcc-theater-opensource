#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""core_checks.py — 核心基础设施、STRM、任务执行与备份/磁盘巡检（原 #1–#15 含 #18）."""
import collections
import contextlib
import glob
import importlib.util
import json
import os
import re
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request

from lib.ft_common import OpenListClient, ep_of as shared_ep_of
from lib.ft_safety import load_policy


from checks import CountedVerdict


def _tail_matching_line(path, needle):
    """Return the last line in `path` containing `needle` without invoking a shell."""
    if not path or not os.path.isfile(path):
        return ""
    last = ""
    try:
        with open(path, "rb") as fh:
            for raw in fh:
                line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
                if needle in line:
                    last = line
    except OSError:
        return ""
    return last.strip()


def run_core_checks(ctx):
    add = ctx.add
    sh = ctx.sh
    PROJ = ctx.proj
    STRM = ctx.strm
    CASX = ctx.casx
    SNAP = ctx.snap
    _load_json = ctx.load_json

    # 1 生成器
    err = sh(["bash", "-c", "timeout 40 docker logs --since 3h cloud-auto-save-x 2>&1 | grep -c 'STRM 写盘失败' || true"]).strip()
    try:
        n = int(err.splitlines()[-1]) if err.strip() else 0
    except Exception:
        n = -1
    tail = _tail_matching_line(os.path.join(PROJ, "maintain.log"), "STRM 状态")
    ok_status = ("completed" in tail) or ("success" in tail)
    add(
        "ok" if (n == 0 and ok_status) else "warn",
        "STRM 生成器",
        "无写盘失败" if n == 0 else "有 %s 条写盘失败" % n,
        tail[:150],
    )

    # CASX API 健康
    try:
        with urllib.request.urlopen(CASX + "/health", timeout=8) as _hresp:
            _hdata = json.loads(_hresp.read().decode("utf-8", "replace"))
        _casx_ok = _hdata.get("status") == "ok" and _hdata.get("db_connected") is True
        add(
            "ok" if _casx_ok else "err",
            "CASX API 健康",
            "status=%s db=%s" % (_hdata.get("status"), _hdata.get("db_connected")),
            "build=%s" % str(_hdata.get("build_tag") or "unknown"),
        )
    except Exception as _e:
        add("err", "CASX API 健康", "探针失败 %s" % type(_e).__name__)

    # 1b 可服务性：/health 走 store 池，legacy 单连接被占死时仍会返回 ok
    try:
        _hs = (
            subprocess.run(
                ["docker", "inspect", "-f", "{{.State.Health.Status}}", "cloud-auto-save-x"],
                capture_output=True,
                text=True,
                timeout=15,
            ).stdout.strip()
            or "unknown"
        )
    except Exception:
        _hs = "unknown"
    _api_ms = None
    _api_fail = []
    for _try in range(3):
        try:
            _t0 = time.time()
            with urllib.request.urlopen(CASX + "/setup/status", timeout=6) as _r:
                _r.read(1)
            _api_ms = int((time.time() - _t0) * 1000)
            break
        except Exception as _e:
            _api_fail.append(type(_e).__name__)
            if _try < 2:
                time.sleep(3)
    if _api_ms is not None:
        add(
            "ok" if _api_ms < 3000 else "warn",
            "CASX 可服务性",
            "API=%dms（容器内置健康=%s，重试 %d 次，仅供参考）" % (_api_ms, _hs, len(_api_fail)),
            "阈值：API>3000ms 需留意；超时 3/3 才判卡死",
        )
    else:
        add(
            "err",
            "CASX 可服务性",
            "API 无响应 %s（3/3 次超时）" % "/".join(_api_fail),
            "dbpool 单连接卡死典型表现；重启容器可恢复",
        )

    # 2 STRM 内容形态 + 数量（单次 os.walk 供 #2/#3/#13 复用）
    bad = 0
    total = 0
    dirs = 0
    _walked_strms = []
    for root, ds, fs in os.walk(STRM):
        dirs += 1
        rel = os.path.relpath(root, STRM)
        _d = "/家庭影院" + ("/" + rel if rel != "." else "")
        for f in fs:
            if f.endswith(".strm"):
                total += 1
                _fp = os.path.join(root, f)
                try:
                    _mt = os.path.getmtime(_fp)
                    with open(_fp, "rb") as fh:
                        if not fh.read(16).startswith(b"https"):
                            bad += 1
                except Exception:
                    _mt = 0.0
                    bad += 1
                _walked_strms.append((_d, f, _fp, _mt))
    add("ok" if bad == 0 else "warn", "STRM 内容", "%d 个 / %d 目录，异常 %d" % (total, dirs, bad))

    # 3 云端 vs 本地 + 孤儿
    orphan = "未跑（缺 /tmp/sizes139.json）"
    lvl = "warn"
    if os.path.exists(SNAP):
        try:
            cloud = _load_json(SNAP)
            cset = set()
            for k0 in cloud:
                k = k0 if k0.startswith("/家庭影院") else "/家庭影院" + k0
                d, _, nm = k.rpartition("/")
                cset.add((d, re.sub(r"\.(mkv|mp4|iso|ts|avi|rmvb|mov|flv|m2ts|wmv|strm|nfo|jpg|jpeg|png|srt|ass)$", "", nm, flags=re.I)))
            local = [(d, f) for d, f, _, _ in _walked_strms]
            stem = lambda x: re.sub(r"\.(mkv|mp4|iso|ts|avi|rmvb|mov|flv|m2ts|wmv|strm|nfo|jpg|jpeg|png|srt|ass)$", "", x, flags=re.I)
            orph = [(d, f) for d, f in local if (d, stem(f)) not in cset]
            pl = _load_json(PROJ + "/placeholder_list.json")
            ents = pl if isinstance(pl, list) else (pl.get("items") or pl.get("list") or [])
            ph = {}
            for e in ents:
                d = (e.get("dir") or "").rstrip("/")
                if d.startswith(STRM):
                    d = "/家庭影院" + d[len(STRM):]
                ph[d] = set(str(x) for x in (e.get("eps") or []))

            def epof(f):
                _v = shared_ep_of(f)
                return str(_v) if _v is not None else None

            _phset = [(d, f) for d, f in orph if (d in ph and epof(f) is not None and (epof(f) in ph[d] or str(int(epof(f))) in ph[d]))]
            real = [(d, f) for d, f in orph if (d, f) not in _phset]
            ph_excl = len(_phset)
            live_ok = 0
            live_unknown = []
            orphan_note = ""
            confirmed = []
            if real:
                try:
                    _ol_cli = OpenListClient()
                    _cache = {}
                    for d, f in real:
                        if d not in _cache:
                            try:
                                # A partial or failed directory response proves neither presence nor absence.
                                names = set()
                                page = 1
                                while True:
                                    _y = _ol_cli.fs_list("/139" + d, page=page, per_page=2000, refresh=True, timeout=60)
                                    data = _y.get("data")
                                    if _y.get("code") != 200 or not isinstance(data, dict) or not isinstance(data.get("content"), list):
                                        raise ValueError("directory_response_invalid")
                                    items = data["content"]
                                    names.update(stem(i.get("name") or "") for i in items)
                                    total = data.get("total")
                                    if type(total) is not int or total < 0:
                                        raise ValueError("directory_total_missing")
                                    if (page - 1) * 2000 + len(items) >= total:
                                        break
                                    if not items or page >= 100:
                                        raise ValueError("directory_listing_incomplete")
                                    page += 1
                                _cache[d] = names
                            except Exception:
                                _cache[d] = None
                        names = _cache.get(d)
                        if names is None:
                            live_unknown.append((d, f))
                        elif stem(f) in names:
                            live_ok += 1
                        else:
                            confirmed.append((d, f))
                    real = confirmed
                except Exception as _e:
                    live_unknown = list(real)
                    real = []
                    orphan_note = "（实时复核不可用：%s）" % type(_e).__name__
            _age_h = (time.time() - os.path.getmtime(SNAP)) / 3600.0
            _age = ("%.1f天" % (_age_h / 24.0)) if _age_h >= 24 else ("%.0f小时" % _age_h)
            orphan = "孤儿 %d / 占位排除 %d / 实时确认存在 %d / 待核实 %d（云端快照 %s）" % (len(real), ph_excl, live_ok, len(live_unknown), _age)
            lvl = "ok" if not real else ("err" if len(real) >= 20 else "warn")
            if live_unknown and lvl == "ok":
                lvl = "warn"
            if real:
                orphan += " 例: " + " | ".join("%s/%s" % (d, f) for d, f in real[:3])
            orphan += orphan_note
            if _age_h > 48:
                if lvl == "ok":
                    lvl = "warn"
                orphan += " ｜快照陈旧：跑 python3 scripts/ft_snapshot139.py 重建"
        except Exception as e:
            orphan = "检测异常 %s" % type(e).__name__
    add(lvl, "孤儿 STRM", orphan)

    # 4 占位
    plog = os.path.join(PROJ, "placeholder.log")
    last = _tail_matching_line(plog, "placeholder replay")
    if last and "failed=0" not in last:
        sh(["python3", os.path.join(PROJ, "scripts", "ft_placeholder_replay.py")], t=60)
        last = _tail_matching_line(plog, "placeholder replay")
    lvl = "ok" if "failed=0" in last else "warn"
    add(lvl, "占位 STRM 重放", last[-80:] or "(无日志)")

    with contextlib.closing(ctx.ro_conn()) as c:
        # 5 任务封禁
        banned = [dict(r) for r in c.execute("SELECT id, taskname FROM tasks WHERE enabled=1 AND shareurl_ban IS NOT NULL")]
        add(
            "ok" if not banned else "warn",
            "任务封禁(shareurl_ban)",
            "启用中被 ban %d" % len(banned),
            "; ".join("#%s" % b["id"] for b in banned[:8]),
        )

        # 6 任务与执行
        t_en = c.execute("SELECT COUNT(*) n FROM tasks WHERE enabled=1").fetchone()["n"]
        t_all = c.execute("SELECT COUNT(*) n FROM tasks").fetchone()["n"]
        fails = [
            dict(r)
            for r in c.execute(
                """
                SELECT t.id, t.taskname, e.started_at FROM tasks t JOIN task_executions e ON e.task_id=t.id
                WHERE t.enabled=1 AND e.status='failed' AND e.started_at >= datetime('now','localtime','-1 day')
                """
            )
        ]
        _streak = {}
        for r in c.execute(
            """
            SELECT task_id, status, id FROM (
              SELECT task_id, status, id,
                     row_number() OVER (PARTITION BY task_id ORDER BY id DESC) rn
              FROM task_executions WHERE task_id IN (SELECT id FROM tasks WHERE enabled=1)
            ) WHERE rn <= 3 ORDER BY task_id, id DESC
            """
        ):
            _streak.setdefault(r["task_id"], []).append(r["status"])
        _dead = [k for k, v in _streak.items() if len(v) == 3 and all(s == "failed" for s in v)]
        add(
            "ok" if not _dead else "warn",
            "任务连续失败",
            "连续3轮失败 %d 个 / 24h 失败执行 %d 次（启用 %d，总 %d）" % (len(_dead), len(fails), t_en, t_all),
            "; ".join("#%s" % i for i in _dead[:8]),
        )

        _exec24 = c.execute(
            """
            SELECT COUNT(*) total,
                   SUM(CASE WHEN status='failed' THEN 1 ELSE 0 END) failed
            FROM task_executions WHERE started_at >= datetime('now','localtime','-24 hour')
            """
        ).fetchone()
        _total24 = int(_exec24["total"] or 0)
        _failed24 = int(_exec24["failed"] or 0)
        _rate24 = (_failed24 / _total24) if _total24 else 0.0
        _rate_bad = (_total24 >= 20 and len(fails) >= 5 and _rate24 >= 0.25)
        add(
            "warn" if _rate_bad else "ok",
            "执行失败率(24h)",
            "%d/%d (%.2f%%)；启用任务失败 %d 次" % (_failed24, _total24, _rate24 * 100, len(fails)),
            "启用任务24h失败率偏高(>=25%)，请排查集中失链或源站故障" if _rate_bad else "",
            tier="P1" if _rate_bad else None,
        )

        # 7 空壳目录
        dirs_s, files_s = set(), set()
        for r in c.execute("SELECT full_path, is_dir FROM drive_account_lsdir_cache"):
            (dirs_s if r["is_dir"] else files_s).add(r["full_path"])
        fparents = set(f.rsplit("/", 1)[0] for f in files_s)
        TOP = {"/家庭影院", "/家庭影院/动漫", "/家庭影院/电影", "/家庭影院/电视剧", "/家庭影院/纪录片(华语)", "/家庭影院/纪录片"}
        leaf_empty = [d for d in dirs_s if not any(o != d and o.startswith(d + "/") for o in dirs_s) and d not in fparents and d not in TOP]
        en_tasks = [dict(r) for r in c.execute("SELECT id, savepath FROM tasks WHERE enabled=1")]
        risk = [d for d in leaf_empty if any((t["savepath"] or "").startswith(d + "/") or (t["savepath"] or "").rstrip("/") == d for t in en_tasks)]
        add("ok" if not risk else "warn", "空壳目录", "叶子空目录 %d（其中 %d 有启用任务指向）" % (len(leaf_empty), len(risk)), "; ".join(risk[:4]))

        # 8 size 回填
        z = c.execute("SELECT COUNT(*) n FROM drive_account_lsdir_cache WHERE is_dir=0 AND (size IS NULL OR size=0)").fetchone()["n"]
        fn = c.execute("SELECT COUNT(*) n FROM drive_account_lsdir_cache WHERE is_dir=0").fetchone()["n"] or 1
        tot = c.execute("SELECT SUM(size) s FROM drive_account_lsdir_cache WHERE is_dir=0").fetchone()["s"] or 0
        ratio = z / fn
        add(
            "ok" if ratio <= 0.5 else "warn",
            "缓存体积回填",
            "size=0 行 %d/%d（%.0f%%），累计 %.2f TB" % (z, fn, ratio * 100, tot / 1e12),
            "如需精确体积：容器内跑 m139_size.py → 再跑 ft_size_fill.py" if ratio > 0.5 else "",
        )

        # 9 回弹面（br139 类批量任务）
        br = c.execute("SELECT COUNT(*) n FROM tasks WHERE enabled=1 AND taskname LIKE 'br139-%'").fetchone()["n"]
        add("ok", "批量建任务回弹面", "br139 启用 %d" % br)

        # 10 2020 前残留
        old_units = []
        try:
            if os.path.exists(SNAP):
                _sz = _load_json(SNAP)
                _WL = []
                try:
                    with open(PROJ + "/_fill/yeargate_whitelist.txt", encoding="utf-8") as _wlf:
                        for _ln in _wlf:
                            _ln = _ln.strip()
                            if _ln and not _ln.startswith("#"):
                                _WL.append(_ln)
                except Exception:
                    pass
                _uf, _us = collections.Counter(), collections.Counter()
                for k0, v in _sz.items():
                    k = k0 if k0.startswith("/家庭影院") else "/家庭影院" + k0
                    parts = k.strip("/").split("/")
                    if len(parts) < 2:
                        continue
                    cat = parts[1]
                    unit = "/".join(parts[:5]) if (cat == "电影" and len(parts) > 4) else "/".join(parts[:4])
                    _uf[unit] += 1
                    _us[unit] += int(v or 0)
                _SER = re.compile(r"(更新|更至|年番|连载|未完|第\s*\d+\s*季\s*$|S\d+$)")
                _NEW = [
                    "名侦探柯南", "海贼王", "小猪佩奇", "喜羊羊", "熊出没", "汪汪队", "哆啦A梦",
                ]
                for u in _uf:
                    ys = [
                        int(m.group(1))
                        for m in re.finditer(
                            r"(?<!\d)(19[5-9]\d|20[0-4]\d)(?!\d)",
                            re.sub(
                                r"(1080p|2160p|720p|4K|8K|HDR|DV|x26\d|10bit|REMUX|BluRay|WEB-DL|DDP|Atmos|E\d{1,3}|S\d{1,2}E\d{1,3})",
                                " ",
                                u,
                            ),
                        )
                    ]
                    if not ys or max(ys) >= 2020 or _SER.search(u) or any(k in u for k in _NEW):
                        continue
                    if _WL and any(w in u for w in _WL):
                        continue
                    old_units.append({"unit": u, "files": _uf[u], "size": _us[u], "year": max(ys)})
        except Exception as e:
            add("warn", "2020 前残留", "扫描异常 %s" % type(e).__name__)
        else:
            add(
                "ok" if not old_units else "warn",
                "2020 前残留",
                CountedVerdict("%d 个疑似单元 / %.2f GB" % (len(old_units), sum(o["size"] for o in old_units) / 1e9), len(old_units)),
                "; ".join(os.path.basename(o["unit"])[:30] for o in old_units[:4]),
            )

        # 11 重复任务 / 同源多目录
        _rows = [dict(r) for r in c.execute("SELECT id,taskname,shareurl,savepath FROM tasks WHERE enabled=1")]
        _by_ss, _by_ssp = {}, {}
        for _r in _rows:
            _ss = (_r["shareurl"] or "").strip()
            _sp = (_r["savepath"] or "").rstrip("/")
            if not _ss:
                continue
            _by_ss.setdefault(_ss, []).append(_r)
            _by_ssp.setdefault((_ss, _sp), []).append(_r)
        _dup_same = [v for v in _by_ssp.values() if len(v) > 1]
        _dup_multi = [v for v in _by_ss.values() if len({(x["savepath"] or "").rstrip("/") for x in v}) > 1]
        add(
            "ok" if not (_dup_same or _dup_multi) else "warn",
            "重复任务/同源多目录",
            "同源同目录 %d 组 / 同源多目录 %d 组" % (len(_dup_same), len(_dup_multi)),
            "; ".join("#" + "/#".join(str(x["id"]) for x in v) for v in (_dup_same + _dup_multi)[:6]),
        )

        # 18 追剧联动名单
        try:
            _spec = importlib.util.spec_from_file_location("_wfs", PROJ + "/scripts/ft_workflow_sync.py")
            _wfs = importlib.util.module_from_spec(_spec)
            _spec.loader.exec_module(_wfs)
            _wtok = _wfs.login()
            _witems = _wfs.api("GET", "/api/workflows", _wtok).get("items") or []
            _en = set(str(r[0]) for r in c.execute("SELECT task_uid FROM tasks WHERE enabled=1 AND task_uid IS NOT NULL"))
            _bad, _seen = [], 0
            for _w in _witems:
                if (_w.get("trigger_type") or "") != "drama_hook":
                    continue
                _seen += 1
                _h = set(str(x) for x in (_w.get("hook_task_uids") or []))
                _miss, _stale = len(_en - _h), len(_h - _en)
                if _miss or _stale:
                    _bad.append("#%s 缺 %d / 停用 %d" % (_w.get("id"), _miss, _stale))
            add(
                "ok" if not _bad else "warn",
                "追剧联动名单",
                ("%d 个工作流，启用任务 %d 个全部纳入联动" % (_seen, len(_en))) if not _bad else "; ".join(_bad),
                "" if not _bad else "跑 scripts/ft_workflow_sync.py 自动补齐（cron 每 20 分钟）",
            )
        except Exception as _e:
            add("warn", "追剧联动名单", "检查异常 %s" % type(_e).__name__)

        # 12 回弹转存(12h)
        _reps = [
            dict(r)
            for r in c.execute(
                """
                SELECT e.task_id tid, t.taskname nm, t.pattern pt, f.target_name tn, COUNT(*) cc
                FROM task_execution_files f JOIN task_executions e ON e.id=f.task_execution_id
                LEFT JOIN tasks t ON t.id=e.task_id
                WHERE f.status='success' AND f.created_at >= datetime('now','localtime','-12 hour')
                GROUP BY e.task_id, f.target_name HAVING cc>=3 ORDER BY cc DESC
                """
            )
        ]
        _unmit = [r for r in _reps if not (r["pt"] or "").strip()]
        _churn_tasks = {r["tid"] for r in _unmit}
        add(
            "ok" if not _unmit else "warn",
            "回弹转存(12h)",
            "未设防 %d 任务 / %d 文件反复转存（已设防 %d 条历史）" % (len(_churn_tasks), len(_unmit), len(_reps) - len(_unmit)),
            "; ".join("#%s %s×%d" % (r["tid"], str(r["tn"])[:16], r["cc"]) for r in _unmit[:4]),
        )

    # 12b 去重回弹循环
    _dup_del, _dup_last = collections.Counter(), {}
    _now = time.time()
    try:
        with open(PROJ + "/dup2_exec2.log", encoding="utf-8", errors="replace") as _f:
            _pending_dirs = []
            for _line in _f:
                if "== 计划: 待删" in _line:
                    _pending_dirs = []
                    continue
                _m = re.match(r"^\[(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)\]   (/139/[^:]+): \d+ 个", _line)
                if _m:
                    _pending_dirs.append((_m.group(1), _m.group(2)))
                    continue
                if "删除完成:" in _line and _pending_dirs:
                    for _ts_s, _d_p in _pending_dirs:
                        _ts = time.mktime(time.strptime(_ts_s, "%Y-%m-%d %H:%M:%S"))
                        if _now - _ts <= 86400:
                            _dup_del[_d_p] += 1
                            _dup_last[_d_p] = _ts_s
                    _pending_dirs = []
        _loop = [
            (d, n)
            for d, n in _dup_del.items()
            if n >= 3 and (_now - time.mktime(time.strptime(_dup_last[d], "%Y-%m-%d %H:%M:%S"))) <= 9000
        ]
        add(
            "ok" if not _loop else "warn",
            "去重回弹循环",
            "24h 内无目录被反复清理" if not _loop else "%d 个目录 24h 内被反复清理（源侧仍在提供，删了又拉回）" % len(_loop),
            "; ".join("%s×%d" % (d.replace("/139/家庭影院/", ""), n) for d, n in sorted(_loop, key=lambda x: -x[1])[:4]) if _loop else "",
        )
    except Exception as _e2:
        add("warn", "去重回弹循环", "检查异常 %s" % type(_e2).__name__)

    # 13 播放探针(24h新增)
    _probe_bad, _probe_n, _probe_ph = [], 0, 0
    try:
        _ur = urllib.request
        _now = time.time()
        _new = [(_p, _f) for _d, _f, _p, _mt in _walked_strms if _mt and (_now - _mt < 86400)]
        _new.sort()
        _pl_eps = {}
        try:
            _pld = _load_json(PROJ + "/placeholder_list.json")
            for _e in _pld.get("items") or []:
                _d = (_e.get("dir") or "").rstrip("/")
                if _d.startswith(STRM):
                    _d = "/家庭影院" + _d[len(STRM):]
                _pl_eps[_d] = {str(x) for x in (_e.get("eps") or [])}
        except Exception:
            pass

        def _ep_no(fn):
            value = shared_ep_of(fn)
            return str(value) if value is not None else None

        _step = max(1, len(_new) // 12) if _new else 1
        for _p, _f in _new[::_step][:12]:
            _rel = "/家庭影院" + (os.path.dirname(_p)[len(STRM):] or "")
            _e = _ep_no(_f)
            if _e:
                _norm = lambda x: str(int(x)) if str(x).isdigit() else str(x)
                _eps = set(_norm(x) for x in _pl_eps.get(_rel.rstrip("/"), set()))
                if _norm(_e) in _eps:
                    _probe_ph += 1
                    continue
            try:
                with open(_p, encoding="utf-8", errors="ignore") as _sf:
                    _u = _sf.read().strip()
                _u = urllib.parse.quote(_u, safe=":/?&=%#@!$'()*+,;~")
                _rq = _ur.Request(_u, method="GET", headers={"Range": "bytes=0-0", "X-FT-Probe": "1"})

                class _NoRedirect(_ur.HTTPRedirectHandler):
                    def redirect_request(self, *a, **k):
                        return None

                _op = _ur.build_opener(_NoRedirect)
                _loc = ""
                try:
                    with _op.open(_rq, timeout=10) as _rs:
                        _code = _rs.status
                        _loc = str(_rs.headers.get("Location") or "")
                except urllib.error.HTTPError as _he:
                    _code = _he.code
                    _loc = str((_he.headers or {}).get("Location") or "")
                _probe_n += 1
                if _code not in (301, 302, 303, 307, 308, 200, 206) or "/_unaired_notice.mp4" in _loc:
                    _probe_bad.append("%s→%s" % (_f[:24], "404-notice" if "/_unaired_notice.mp4" in _loc else _code))
            except Exception as _e:
                _retry_ok = False
                try:
                    time.sleep(5)
                    _rq2 = _ur.Request(_u, method="GET", headers={"Range": "bytes=0-0", "X-FT-Probe": "1"})
                    _loc2 = ""
                    try:
                        with _op.open(_rq2, timeout=20) as _rs2:
                            _code2 = _rs2.status
                            _loc2 = str(_rs2.headers.get("Location") or "")
                    except urllib.error.HTTPError as _he2:
                        _code2 = _he2.code
                        _loc2 = str((_he2.headers or {}).get("Location") or "")
                    _retry_ok = _code2 in (301, 302, 303, 307, 308, 200, 206) and "/_unaired_notice.mp4" not in _loc2
                except Exception:
                    _retry_ok = False
                _probe_n += 1
                if not _retry_ok:
                    _probe_bad.append("%s→%s" % (_f[:20], type(_e).__name__))
        add(
            "ok" if not _probe_bad else "warn",
            "播放探针(24h新增)",
            "抽样 %d 个，异常 %d（前瞻占位已排除 %d 个）" % (_probe_n, len(_probe_bad), _probe_ph),
            "; ".join(_probe_bad[:4]),
        )
    except Exception as _e:
        add("warn", "播放探针(24h新增)", "探针异常 %s" % type(_e).__name__)

    # 14 备份策略 / 异机配置备份
    try:
        pol = load_policy(PROJ)
    except (OSError, ValueError, TypeError) as policy_error:
        add("err", "备份策略配置", "策略不可验证: %s" % type(policy_error).__name__, tier="P1")
        # Lost policy must not disable the previously deployed offsite monitor.
        pol = {"offsite_config_backup_enabled": True, "backup_enabled": False}
    if pol.get("offsite_config_backup_enabled") is True:
        try:
            _bk = _load_json(PROJ + "/_fill/backup_export_state.json")
            _bk_age = (time.time() - float(_bk.get("last_ok_at") or 0)) / 3600.0
        except Exception:
            _bk, _bk_age = {}, 1e9
        try:
            _ack = _load_json(PROJ + "/_fill/backup_offsite_ack.json")
            _ack_age = (time.time() - float(_ack.get("pushed_at") or 0)) / 3600.0
        except Exception:
            _ack, _ack_age = {}, 1e9
        _drill_ts = float(_ack.get("last_restore_drill_at") or 0)
        _drill_age_h = (time.time() - _drill_ts) / 3600.0 if _drill_ts > 0 else 1e9
        _drill_need = str(_bk.get("file") or "").endswith(".age") or _drill_ts > 0
        _drill_ok = (not _drill_need) or (_drill_age_h <= 240.0)
        _bk_ok = _bk_age <= 26 and _ack_age <= 50 and _drill_ok
        _bk_tier = "P2" if (not _bk_ok and _bk_age <= 26 and _ack_age >= 1e8) else ("P1" if not _bk_ok else None)
        _drill_txt = (" / 演练 %.1fd前" % (_drill_age_h / 24.0)) if _drill_ts > 0 else (" / 演练 无记录" if _drill_need else "")
        _bk_detail = ""
        if not _bk_ok:
            if _bk_tier == "P2":
                _bk_detail = "等待首次建库并推送异机私有仓（本地镜像已就绪）"
            elif _bk_age <= 26 and _ack_age <= 50 and not _drill_ok:
                _bk_detail = "7天端到端恢复演练超期(>10d)，检查异机同步脚本 ft_offsite_sync 与密钥配置"
            else:
                _bk_detail = "检查 ft_backup_export 与异机同步脚本 ft_offsite_sync"
        add(
            "ok" if _bk_ok else "warn",
            "异机配置备份",
            "加密导出 %s / 异机推送 %s%s"
            % (
                "%.1fh前 %.1fMB" % (_bk_age, (_bk.get("bytes") or 0) / 1e6) if _bk_age < 1e8 else "无记录",
                "%.1fh前 %s" % (_ack_age, _ack.get("target", "")) if _ack_age < 1e8 else "无记录",
                _drill_txt,
            ),
            _bk_detail,
            tier=_bk_tier,
        )
    elif pol.get("backup_enabled") is not True:
        add("ok", "备份策略", "按用户选择停用，媒体可丢；不检查备份新鲜度")
    else:
        _db_backups = sorted(glob.glob(PROJ + "/backups/db/app.db.20*.sqlite3"))
        if _db_backups:
            _latest_db_backup = max(_db_backups, key=os.path.getmtime)
            _backup_age_h = max(0.0, (time.time() - os.path.getmtime(_latest_db_backup)) / 3600.0)
            _backup_size = os.path.getsize(_latest_db_backup)
            _live_db_sz = os.path.getsize(PROJ + "/data/app.db") if os.path.exists(PROJ + "/data/app.db") else 0
            _min_expect = max(5 * 1024 * 1024, int(_live_db_sz * 0.6))
            _backup_ok = _backup_age_h <= 26 and _backup_size >= _min_expect
            add(
                "ok" if _backup_ok else "warn",
                "DB 备份",
                "%d 份，最新 %.1fh，%.1fMB" % (len(_db_backups), _backup_age_h, _backup_size / 1048576.0),
                "需运行 casx_maintain.py --backup-only --force-backup" if not _backup_ok else "",
            )
        else:
            add("warn", "DB 备份", "未发现 app.db 一致性备份", "需运行 casx_maintain.py --backup-only --force-backup")

    # 15 磁盘
    from lib.ft_env import data_volume as _env_data_volume
    _vol = _env_data_volume()
    df = sh(["df", "-h", _vol]).strip().splitlines()
    use = df[-1].split()[4] if len(df) > 1 else "?"
    add("ok" if use != "?" and int(use.rstrip("%")) < 90 else "warn", "磁盘水位", "%s 已用 %s" % (_vol, use), df[-1] if len(df) > 1 else "")
