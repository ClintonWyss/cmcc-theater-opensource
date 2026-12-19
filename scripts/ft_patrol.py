#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ft_patrol: 全库巡逻 (每日)  [2026-10-09 缺口检测重构]
1) 滞后检测: 任务源最新 > 已存最新+1 → 自动 run 补跑（保留原逻辑）
2) 缺口检测: 基于 STRM 实际文件递归扫描 + 跨目录系列合并，检出内部缺口
   —— 修复旧版缺陷：旧版只按任务 savepath 第一层非目录文件扫描，
      子目录嵌套（凡人三段、沧元图 S1 的 4K 子目录、仙逆剧场版分卷）
      会被整段静默跳过，导致大量剧集从未被缺口检测覆盖。
      旧版用 `mx-100` 窗口且按任务粒度，跨目录/跨季系列无法合并判断。
3) 观察名单: 对未解决的剧搜索新源 → 记录
日志: patrol.log (静默, 仅改动/发现时记录)
"""
import os, re, sys, time, json, urllib.request, urllib.parse
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from lib.ft_preview_cache import cached_preview_batch
from lib.ft_common import CASX_BASE, OL_BASE, PROJ, CasxClient, OpenListClient, ep_of as _common_ep_of
from lib.ft_env import pansou_url as _env_pansou_url
_CASX_CLI = CasxClient()
_OL_CLI = OpenListClient()
CASX = CASX_BASE
OL = OL_BASE
LOG = os.path.join(PROJ, "patrol.log")
STRM_BASE = os.path.join(PROJ, "strm")
WATCH = [w.strip() for w in os.environ.get("FT_PATROL_WATCHLIST", "").split(",") if w.strip()]

# ---------- 系列缺口扫描（2026-10-09 新增，根治旧版漏扫） ----------
ROOTS = ["动漫", "电视剧", "电影", "纪录片(华语)", "少儿", "综艺"]
STRM = re.compile(r"\.strm$", re.I)
SKIP_NAME = re.compile(r"番外|特别版|加长|导演剪辑|未删减|重制|花絮|预告|特辑|访谈|幕后|\bPV\b|\bOP\b|\bED\b|\bost\b|\bOST\b", re.I)

def ep_of(name):
    return _common_ep_of(name)

def series_key(dirname):
    s = dirname
    s = re.sub(r"\{tmdbid-\d+\}", "", s, flags=re.I)
    s = re.sub(r"[（(][^）)]*[）)]", "", s)
    s = re.sub(r"\[[^\]]*\]", "", s)
    s = re.sub(r"更新至.*", "", s)
    s = re.sub(r"\d+\s*集全|\d+\s*集|全\s*\d+\s*集", "", s)
    s = re.sub(r"S\d{1,2}", "", s)
    s = re.sub(r"第\s*\d+\s*季", "", s)
    s = re.sub(r"\d{4}", "", s)
    s = re.sub(r"4K|1080|2160|HDR|杜比|DV|HQ|高码|高码率|臻彩|WEB-?DL|H265|AAC|全", "", s, flags=re.I)
    s = re.sub(r"[^一-龥A-Za-z0-9]", "", s)
    return s.strip()

def scan_series_gaps():
    """递归扫描 STRM，跨目录按系列合并，检出系列内部集号缺口。"""
    series = {}
    for cat in ROOTS:
        root = os.path.join(STRM_BASE, cat)
        if not os.path.isdir(root):
            continue
        for top in sorted(os.listdir(root)):
            top_path = os.path.join(root, top)
            if not os.path.isdir(top_path):
                continue
            key = series_key(top)
            if not key or len(key) < 2:
                continue
            bucket = series.setdefault(key, {"dirs": set(), "eps": set()})
            bucket["dirs"].add(top)
            for dp, dn, fns in os.walk(top_path):
                for f in fns:
                    if not STRM.search(f):
                        continue
                    if SKIP_NAME.search(f):
                        continue
                    e = ep_of(f)
                    if e is not None:
                        bucket["eps"].add(e)
    gaps = []
    for key, b in series.items():
        eps = sorted(b["eps"])
        if len(eps) < 3:
            continue
        lo, hi = eps[0], eps[-1]
        missing = [n for n in range(lo, hi + 1) if n not in b["eps"]]
        if missing:
            gaps.append((key, sorted(b["dirs"]), lo, hi, len(eps), missing))
    gaps.sort(key=lambda x: (-len(x[5]), x[0]))
    return gaps


def scan_head_gaps():
    """段头缺集扫描 (2026-10-13 新增): 检出"从中间开始"的系列（min 集号 > 1）。
    此类"历史段缺失"是旧缺口扫描(仅查段内洞)的盲区（如仙武传仅收 164+ 集）。"""
    series = {}
    for cat in ROOTS:
        root = os.path.join(STRM_BASE, cat)
        if not os.path.isdir(root):
            continue
        for top in sorted(os.listdir(root)):
            top_path = os.path.join(root, top)
            if not os.path.isdir(top_path):
                continue
            key = series_key(top)
            if not key or len(key) < 2:
                continue
            bucket = series.setdefault(key, {"dirs": set(), "eps": set()})
            bucket["dirs"].add(top)
            for dp, dn, fns in os.walk(top_path):
                for f in fns:
                    if not STRM.search(f):
                        continue
                    if SKIP_NAME.search(f):
                        continue
                    e = ep_of(f)
                    if e is not None:
                        bucket["eps"].add(e)
    heads = []
    for key, b in series.items():
        eps = sorted(b["eps"])
        if len(eps) < 3:
            continue
        if eps[0] > 1:
            heads.append((key, sorted(b["dirs"]), eps[0], eps[-1], len(eps)))
    heads.sort(key=lambda x: (-x[2], x[0]))
    return heads


def log(m):
    line = "[%s] %s" % (time.strftime("%F %T"), m)
    print(line, flush=True)
    with open(LOG, "a") as f:
        f.write(line + "\n")


def rotate_logs():
    """项目日志轮转（每日巡逻时执行）。

    策略：>MAX_BYTES 的日志就地截断、保留尾部 KEEP_BYTES；
    被丢弃的头部若 >=MIN_ARCHIVE_BYTES 则归档到 _logs_archive/，
    归档总量受 ARCHIVE_BUDGET_BYTES 约束、超出按最旧优先删除。

    就地截断（不 rename）以保持 inode 不变——运行中的进程持有旧 fd，
    inode 不变则后续追加不会丢；rename 会让旧 fd 指向已孤立文件。
    """
    import os
    import time
    base = PROJ
    MAX_BYTES = 2 * 1024 * 1024
    KEEP_BYTES = 256 * 1024
    MIN_ARCHIVE_BYTES = 256 * 1024
    ARCHIVE_BUDGET_BYTES = 32 * 1024 * 1024
    archive_dir = os.path.join(base, "_logs_archive")
    rotated = []
    for fn in os.listdir(base):
        if not fn.endswith(".log"):
            continue
        p = os.path.join(base, fn)
        try:
            size = os.path.getsize(p)
            if size <= MAX_BYTES:
                continue
            with open(p, "rb") as f:
                f.seek(max(0, size - KEEP_BYTES))
                tail = f.read()
            dropped = size - len(tail)
            if dropped >= MIN_ARCHIVE_BYTES:
                try:
                    os.makedirs(archive_dir, exist_ok=True)
                    with open(p, "rb") as f:
                        head = f.read(dropped)
                    stamp = time.strftime("%Y%m%d-%H%M%S")
                    ap = os.path.join(archive_dir, "%s.%s.rotated" % (fn, stamp))
                    with open(ap, "wb") as f:
                        f.write(head)
                except OSError as e:
                    print("[rotate_logs] archive %s: %s" % (fn, type(e).__name__))
            with open(p, "r+b") as f:
                f.seek(0)
                f.write(tail)
                f.truncate()
            rotated.append((fn, size, len(tail)))
        except OSError as e:
            print("[rotate_logs] %s: %s" % (fn, type(e).__name__))
    try:
        entries = []
        total = 0
        for afn in os.listdir(archive_dir):
            ap = os.path.join(archive_dir, afn)
            if os.path.isfile(ap):
                sz = os.path.getsize(ap)
                entries.append((ap, sz, os.path.getmtime(ap)))
                total += sz
        entries.sort(key=lambda x: x[2])
        for ap, sz, _mt in entries:
            if total <= ARCHIVE_BUDGET_BYTES:
                break
            try:
                os.remove(ap)
                total -= sz
            except OSError:
                pass
    except OSError:
        pass
    if rotated:
        for fn, before, after in rotated:
            print("[rotate_logs] %s %dB -> %dB" % (fn, before, after))


def oreq(method, path, payload=None, timeout=240):
    return _OL_CLI.request(method, path, payload=payload, timeout=timeout)


def casx(method, path, data=None, timeout=300):
    st_code, resp = _CASX_CLI.request(method, path, data=data, timeout=timeout)
    if not (200 <= st_code < 300):
        raise RuntimeError(f"CASX {method} {path} -> {st_code}")
    return resp


# ================= 主流程 =================
# 1) 系列缺口检测（新的递归+跨目录合并扫描，根治旧版漏扫）
log("巡逻开始")
sgaps = scan_series_gaps()
if sgaps:
    for key, dirs, lo, hi, cnt, missing in sgaps:
        log("系列缺口: %s | 已存%d集 范围%d-%d 缺%d集 | 目录: %s | 缺集: %s"
            % (key, cnt, lo, hi, len(missing), " + ".join(dirs), missing[:40]))
else:
    log("系列缺口: 无")

# 2) 滞后检测 + 单任务补跑（保留原逻辑，基于 CASX 任务）
tasks = casx("GET", "/tasks")
targets = [t for t in tasks if t.get("enabled") and t.get("task_type") == "drama"
           and str(t.get("savepath") or "").startswith("/家庭影院")]
urls = [t.get("shareurl") for t in targets if t.get("shareurl")]
prev = {}
for i in range(0, len(urls), 12):
    try:
        st_pb, r = cached_preview_batch(_CASX_CLI, urls[i:i + 12], ttl=2700, timeout=180)
        if st_pb != 200 or not isinstance(r, dict):
            continue
        for it in r.get("items") or []:
            prev[it.get("shareurl")] = it
    except Exception:
        pass

ran = 0
_lag_queue = []
for t in targets:
    sp = t.get("savepath")
    try:
        r = oreq("POST", "/api/fs/list", {"path": "/139" + sp, "password": "", "page": 1, "per_page": 500, "refresh": False})
        names = [x.get("name") for x in ((r.get("data") or {}).get("content") or []) if not x.get("is_dir")]
    except Exception:
        continue
    eps = sorted(set(e for e in (ep_of(n) for n in names) if e))
    if not eps:
        continue
    mx = max(eps)
    it = prev.get(t.get("shareurl")) or {}
    lv = (it.get("latest_video") or {}).get("name")
    smx = ep_of(str(lv)) if lv else None
    if smx and smx > mx + 1 and len(_lag_queue) < 20:
        # 2026-10-17：改为「只登记、不阻塞」。CASX 每 2 小时会全量轮转所有启用任务，
        # 落后源的任务会在下一轮自动补齐；patrol 里同步 run 单个大目录要 5-6 分钟，
        # 10 个就能把每日巡检拖成一小时，并和调度器抢 139 配额。
        _lag_queue.append({"id": t.get("id"), "name": t.get("taskname"), "local": mx, "remote": smx})
        log("滞后(待轮转补齐): #%s %s (存%s < 源%s)" % (t.get("id"), t.get("taskname"), mx, smx))
    time.sleep(0.2)

try:
    tmp_lq = os.path.join(PROJ, "_fill", "lag_queue.json.tmp")
    json.dump(_lag_queue, open(tmp_lq, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    os.replace(tmp_lq, os.path.join(PROJ, "_fill", "lag_queue.json"))
except Exception:
    pass

_PIPELINE_MODE = "--pipeline-mode" in sys.argv
# 3) 日志轮转（--pipeline-mode 下交由每日 ft_log_trim.py 统一处理，避免双套轮转）
if not _PIPELINE_MODE:
    try:
        rotate_logs()
    except Exception:
        pass

# 4) 观察名单
for kw in WATCH:
    try:
        url = _env_pansou_url() + "/api/search?kw=" + urllib.parse.quote(kw)
        req = urllib.request.Request(url)
        with urllib.request.urlopen(req, timeout=120) as resp:
            d = json.loads(resp.read().decode("utf-8", "replace"))
        ms = ((d.get("data") or {}).get("merged_by_type") or {}).get("mobile") or []
        top = sorted(ms, key=lambda x: str(x.get("datetime") or ""), reverse=True)[:2]
        log("观察[%s]: %d 个139源 | 最新: %s" % (kw, len(ms), "; ".join(str(x.get("note"))[:30] for x in top)))
    except Exception as e:
        log("观察[%s] EXC %s" % (kw, type(e).__name__))

# 5) 命名规范审计(2026-10-09嵌入,防新片源再犯爆米花丢集)
_naming_risks = []
try:
    import importlib.util
    _spec = importlib.util.spec_from_file_location("ft_naming_audit", os.path.join(os.path.dirname(os.path.abspath(__file__)), "ft_naming_audit.py"))
    _mod = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(_mod)
    _naming_risks = list(getattr(_mod, "HIGH_RISK_PARENTS", []) or [])
except Exception as _e:
    log("命名审计 载入失败: %s" % type(_e).__name__)

# 结构化落盘 patrol_summary.json 供周报上浮缺集与高危命名
try:
    _patrol_sum = {
        "ts": int(time.time()),
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "series_gaps": [
            {
                "key": key,
                "dirs": list(dirs),
                "count": cnt,
                "range": [lo, hi],
                "missing_count": len(missing),
                "missing_sample": missing[:20],
            }
            for key, dirs, cnt, lo, hi, missing in gaps
        ],
        "naming_risks": _naming_risks,
    }
    _ps_tmp = os.path.join(PROJ, "_fill", "patrol_summary.json.tmp")
    with open(_ps_tmp, "w", encoding="utf-8") as _psf:
        json.dump(_patrol_sum, _psf, ensure_ascii=False, indent=1)
    os.replace(_ps_tmp, os.path.join(PROJ, "_fill", "patrol_summary.json"))
except Exception:
    pass

# 6) 占位管家（2026-10-11: 重算占位 + 重放；2026-10-16 前挂 bulk 补齐新"更新中"目录）
try:
    import subprocess as _sp
    # 占位批量生成已统一收口至晨间 DAG Stage 4 的 ft_placeholder_bulk2 负责
    if not _PIPELINE_MODE:
        try:
            _r_ed = _sp.run(["python3", os.path.join(PROJ, "scripts", "ft_empty_dirs.py"), "--apply"],
                            timeout=300, check=False)
            if _r_ed.returncode not in (0, 2):
                log("空目录清理异常退出: rc=%s" % _r_ed.returncode)
        except Exception as _e:
            log("空目录清理失败: %s" % type(_e).__name__)
except Exception as _e:
    log("placeholder manager 调用失败: %s" % type(_e).__name__)

# 7) 段头缺集审计（2026-10-13 新增: 根治"从中间开始"的系列漏检——如仙武传仅收 164+）
try:
    _heads = scan_head_gaps()
    _state_f = os.path.join(PROJ, "_fill", "head_gap_state.txt")
    _cur = " | ".join("%s(min=%d,max=%d,n=%d)" % (h[0][:20], h[2], h[3], h[4]) for h in _heads)
    _old = ""
    try:
        _old = open(_state_f).read().strip()
    except Exception:
        pass
    if _cur != _old:
        log("段头缺集(%d个系列): %s" % (len(_heads), _cur))
        try:
            open(_state_f, "w").write(_cur)
        except Exception:
            pass
except Exception as _e:
    log("段头缺集审计失败: %s" % type(_e).__name__)

# 8) 年份闸门巡检（2026-10-16 用户策略：后续不入库 2020 年前资源）
try:
    _r_yg = _sp.run(["python3", os.path.join(PROJ, "scripts", "ft_yeargate.py"), "--audit", "--days", "7"],
                    timeout=900, check=False)
    if _r_yg.returncode not in (0, 2):
        log("年份闸门巡检异常退出: rc=%s" % _r_yg.returncode)
except Exception as _e:
    log("年份闸门巡检失败: %s" % type(_e).__name__)

# 8b) 综艺闸门巡检（2026-10-17 用户策略：不再保存综艺）
try:
    _sp.run(["python3", os.path.join(PROJ, "scripts", "ft_varietygate.py"),
             "--audit", "--days", "7"],
            timeout=300, check=False)
except Exception as _e:
    log("综艺闸门巡检失败: %s" % type(_e).__name__)

# 9) 回弹守门器（2026-10-17 新增）：同一目标文件反复被转存 = 去重删了、任务又拉回。
#    仅在「该集号已有另一种命名的版本」且任务无 pattern 时自动加"仅筛选"pattern 止损。
if not _PIPELINE_MODE:
    try:
        _r_rb = _sp.run(["python3", os.path.join(PROJ, "scripts", "ft_rebound_guard.py"), "--apply"],
                        timeout=600, check=False)
        if _r_rb.returncode not in (0, 2):
            log("回弹守门器异常退出: rc=%s" % _r_rb.returncode)
    except Exception as _e:
        log("回弹守门器失败: %s" % type(_e).__name__)

# 10) 健康巡检：结果落 _fill/healthcheck_last.log，供控制端守护脚本按需拉取与告警。
if "--skip-healthcheck" not in sys.argv:
    try:
        with open(os.path.join(PROJ, "_fill", "healthcheck_last.log"), "w") as _hf:
            _sp.run(["python3", "-X", "utf8", os.path.join(PROJ, "scripts", "ft_healthcheck.py")],
                    timeout=900, check=False, stdout=_hf, stderr=_hf,
                    env=dict(os.environ, PYTHONUTF8="1", LANG="C.UTF-8", LC_ALL="C.UTF-8"))
    except Exception as _e:
        log("健康巡检失败: %s" % type(_e).__name__)

# 11) 已完结任务归档（2026-10-17 新增）：名含「完结/集全/全集」且 14 天无新增转存 → 停用，
#     降低 139 每 2 小时全量轮转的压力（内容已在库，恢复只需 PATCH enabled=true）。
if not _PIPELINE_MODE:
    try:
        _r_cs = _sp.run(["python3", os.path.join(PROJ, "scripts", "ft_completed_scan.py"), "--apply"],
                        timeout=300, check=False)
        if _r_cs.returncode not in (0, 2):
            log("完结任务归档异常退出: rc=%s" % _r_cs.returncode)
    except Exception as _e:
        log("完结任务归档失败: %s" % type(_e).__name__)

# 12) 追更「外网滞后」扫描（2026-10-17 新增）：watchdog 只盯绑定源，源停滞时无感；
#     本步按剧名搜全渠道，比对库内最大集号，输出 _fill/lag_report.json（只报告不改动）。
try:
    _sp.run(["python3", "-X", "utf8", os.path.join(PROJ, "scripts", "ft_lagscan.py"), "--limit", "120"],
            timeout=1800, check=False,
            env=dict(os.environ, PYTHONUTF8="1", LANG="C.UTF-8", LC_ALL="C.UTF-8"))
except Exception as _e:
    log("追更滞后扫描失败: %s" % type(_e).__name__)

log("巡逻完成")
