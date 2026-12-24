#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ft_strm_publish.py — 双缓冲增量 STRM 发布器（strm_raw -> strm）

设计目标：
1. CASX 容器写入 `./strm_raw`（挂载 `/strm`），本发布器作为宿主唯一写手将有效 `.strm`（与 CASX
   同出的外挂字幕）增量同步至 `./strm`（供 WebDAV 与本地审计使用）。
2. URL 在内存中即完成 `unquote -> quote(safe='/')` 百分号编码对齐；仅当目标字节变化或缺失时
   执行原子写，未变化文件 **零重写 / mtime 原封不动**，彻底消灭全库 11,482 文件写入风暴。
3. 发布前预检批量误删门控（> max(30, 2%) 或任一大类目跌 >50% 且不在允许清单时整体中止发布，
   绝不破坏现网 `./strm`）。
4. 保留已声明的前瞻占位 `.strm`、sidecar（`.nfo`/`.jpg`/字幕）与 `.unaired_notice_4k.mp4`；
   当新集真实落地替代前瞻占位时，先清理旧名占位，随后按需定向调用 `ft_placeholder_manager.py --dirs`
   与 `ft_placeholder_replay.py --if-needed`。
5. 仅在 `./strm` 真实发生变化时刷新 `_fill/strm_publish_state.json` 的 `published_at` 与 `signature`，
   零变化轮次保持签名不变，避免爆米花无效全量重扫。
6. 单独记录“已声明未来占位 → 真实 raw 正片到货”的到货信号（`raw_arrival_signature` /
   `raw_arrival_at` / `raw_arrival_dirs`）。占位由模板换集号生成，与真实到货同名同内容，
   单纯比对 `./strm` 字节与 `struct_signature` 会漏判；到货信号只依赖 raw 端真实文件的
   (rel, mtime_ns, size)，因此无需历史状态即可升级、且重复轮次保持稳定。
"""
import argparse
import fcntl
import hashlib
import json
import os
import subprocess
import sys
import time
import re
from urllib.parse import quote, unquote, urlsplit

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from lib.ft_common import PROJ, atomic_write_json, ep_of, season_of, send_feishu_notify  # noqa: E402
_ORIG_SEND_FEISHU = send_feishu_notify
# 导入时固化的真实项目根：任何模块级 `PROJ` 改写（离线测试/夹具/patch）都不得触发真实通知。
_PROJ_AT_IMPORT = os.path.abspath(PROJ)
from lib.ft_guards import load_strm_allow_prefixes  # noqa: E402
from lib.ft_episode_identity import episode_present  # noqa: E402
from lib.ft_safety import SharedLockBusy, WriterLockBusy, acquire_lock_file, mutation_lock, shared_lock_path  # noqa: E402

RAW_ROOT = os.path.join(PROJ, "strm_raw")
PUB_ROOT = os.path.join(PROJ, "strm")
STATE_FILE = os.path.join(PROJ, "_fill", "strm_publish_state.json")
META_CACHE_FILE = os.path.join(PROJ, "_fill", "strm_publish_meta_cache.json")
FAST_STATE_FILE = os.path.join(PROJ, "_fill", "strm_publish_fast.json")
FAST_FULL_WALK_INTERVAL = 300
PLIST_FILE = os.path.join(PROJ, "placeholder_list.json")
LOG_FILE = os.path.join(PROJ, "_fill", "strm_publish.log")
LOCK_FILE = shared_lock_path("ft_strm_publish.lock", create=False)
REPLAY_TS_FILE = "/tmp/ft_strm_publish_replay.ts"
PAUSE_PUBLISH_FILE = os.path.join(PROJ, "_fill", "strm_publish_paused.json")
GATE_ALERT_FILE = os.path.join(PROJ, "_fill", "strm_publish_gate_alert.ts")
from lib.ft_env import public_mv_base as _env_public_mv_base  # noqa: E402
PREFIX = _env_public_mv_base()
SUB_EXTS = frozenset({".srt", ".ass", ".ssa", ".vtt", ".sub", ".idx", ".sup"})
ABS_DELETE_GATE = 30
PCT_DELETE_GATE = 0.02
CAT_MIN = 50


def _gate_alert_is_isolated():
    """离线/夹具/非生产场景判定：任何一项不符即视为隔离，绝不发送真实通知。

    历史上 `_notify_gate_abort` 只比较 `PUB_ROOT != PROJ/strm`，而测试用 patch.multiple
    同时改写了 PROJ/PUB_ROOT，使该守卫形同失效；真实 sender 的 PROJ 仍是生产目录，
    于是测试夹具（40 条删除门控）真的把 P0 写进了生产个人 outbox。

    判定以**真实 sender 模块自己的 PROJ 闭包根**为准（`ft_clients.PROJ`）：
    只有本模块 PROJ、PUB_ROOT、GATE_ALERT_FILE 全部落在同一个 sender 根下，
    该次发送才可能真的写进队列。任一不符即隔离。
    - sender 已被替身替换（拿不到闭包根）→ 替身写不到真实队列，视为隔离。
    - sender 闭包根被重定向到临时夹具目录（其自带的 worktree 保护会拦生产路径），
      且本模块同样指向该目录 → 允许（这正是 sender 官方边界测试证明的路径）。
    """
    if send_feishu_notify is not _ORIG_SEND_FEISHU:
        # 替身触达不到真实队列（真实 sender 是唯一写队列的实现），允许调用；
        # 防抖 marker 仍由调用方把 GATE_ALERT_FILE 指向临时目录来隔离。
        return False
    sender_root = getattr(send_feishu_notify, "__globals__", {}).get("PROJ")
    if not sender_root:
        return True
    root = os.path.abspath(str(sender_root))
    if os.path.abspath(PROJ) != root:
        return True
    if os.path.abspath(os.path.join(root, "strm")) != os.path.abspath(PUB_ROOT):
        return True
    alert_dir = os.path.abspath(os.path.dirname(GATE_ALERT_FILE))
    if alert_dir != os.path.abspath(os.path.join(root, "_fill")):
        return True
    return False


def _notify_gate_abort(msg):
    if _gate_alert_is_isolated():
        # 隔离场景：只输出到 stdout。绝不用 log()，因为它会写 LOG_FILE——夹具若未改写
        # LOG_FILE 就会污染生产发布日志（历史上无回归覆盖的隐性副作用）。
        print("[ft_strm_publish] gate abort suppressed (isolated context): " + str(msg)[:200],
              flush=True)
        return
    now = time.time()
    try:
        if os.path.exists(GATE_ALERT_FILE):
            with open(GATE_ALERT_FILE, encoding="utf-8") as f:
                last = float(f.read().strip() or 0)
            if now - last < 3600:
                return
    except Exception:
        pass
    try:
        if not send_feishu_notify("🚨 [P0] 家庭影院 STRM 双缓冲发布门控拦截：" + msg, category="strm_publish"):
            return  # 未接受/被拒的告警不得写防抖 marker，否则会压掉下一个真实 P0
        os.makedirs(os.path.dirname(GATE_ALERT_FILE), exist_ok=True)
        with open(GATE_ALERT_FILE, "w", encoding="utf-8") as f:
            f.write(str(now))
    except Exception:
        pass


def log(msg):
    line = "[%s] %s" % (time.strftime("%F %T"), msg)
    print(line, flush=True)
    try:
        os.makedirs(os.path.dirname(LOG_FILE), exist_ok=True)
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


_VALID_VIDEO_EXT_RE = re.compile(
    r"\.(?:mkv|mp4|iso|ts|m2ts|mov|avi|flv|wmv|rmvb|webm|mpg|mpeg|m4v)$",
    re.I,
)


def validate_strm_text(raw_text, prefix=None, require_encoded=False):
    """严格校验 .strm 内容：必须为单行合法 HTTPS 播放入口 URL（/dl/<视频> 或 /_unaired_notice.mp4）。
    防止空文件、截断 URL、多行脏内容或错误域名覆盖正式 STRM。
    """
    pfx = PREFIX if prefix is None else prefix
    if not isinstance(raw_text, str):
        return False, "not_str"
    if "\x00" in raw_text:
        return False, "nul_byte"
    stripped = raw_text.strip("\r\n")
    if not stripped.strip():
        return False, "empty"
    if "\n" in stripped or "\r" in stripped or "\t" in stripped:
        return False, "multiline_or_tab"
    cur = stripped.strip()
    if require_encoded and (" " in cur):
        return False, "unencoded_space"
    if not cur.startswith(pfx + "/"):
        return False, "bad_prefix"
    try:
        sp = urlsplit(cur)
        want = urlsplit(pfx)
    except ValueError:
        return False, "urlsplit_error"
    if sp.scheme != want.scheme or sp.netloc != want.netloc:
        return False, "bad_origin"
    if sp.query or sp.fragment:
        return False, "unexpected_query_or_frag"
    path = sp.path or ""
    if "/../" in path or path.endswith("/..") or path.startswith("/.."):
        return False, "path_traversal"
    if path == "/_unaired_notice.mp4":
        return True, "ok"
    if not path.startswith("/dl/") or len(path) <= 5 or path.endswith("/"):
        return False, "bad_dl_path"
    if not _VALID_VIDEO_EXT_RE.search(path):
        return False, "bad_video_ext"
    return True, "ok"


def _read_stable_strm(path):
    """带前后 stat 稳定性校验的读取，防止读取 CASX 写入中途的半截文件。"""
    try:
        st1 = os.stat(path)
        with open(path, "rb") as f:
            raw_b = f.read()
        st2 = os.stat(path)
    except OSError as e:
        return None, None, f"io:{type(e).__name__}"
    if (st1.st_mtime_ns, st1.st_size) != (st2.st_mtime_ns, st2.st_size) or len(raw_b) != st2.st_size:
        return None, None, "unstable_write"
    try:
        txt = raw_b.decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        return None, None, "bad_utf8"
    return txt, [int(st2.st_mtime_ns), int(st2.st_size)], "ok"


def _err_tail_from_proc(proc):
    raw = (proc.stderr or "") or (proc.stdout or "")
    lines = [ln.strip() for ln in str(raw).splitlines() if ln.strip()]
    return (" | ".join(lines[-3:]))[-240:] if lines else "(no output)"


def normalize_strm_text(raw_text):
    """对 .strm URL 做幂等百分号编码规范化（保留合法 https://... 与斜杠）。"""
    cur = str(raw_text or "").strip()
    if not cur.startswith(PREFIX + "/"):
        return cur
    path = cur[len(PREFIX):]
    try:
        dec = unquote(path, encoding="utf-8", errors="strict")
    except Exception:
        return cur
    return PREFIX + quote(dec, safe="/")


def load_declared_placeholders(plist_file=PLIST_FILE, pub_root=PUB_ROOT):
    if not os.path.exists(plist_file):
        raise ValueError("placeholder declaration missing")
    try:
        with open(plist_file, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError) as exc:
        raise ValueError("placeholder declaration unreadable") from exc
    if not isinstance(data, dict) or not isinstance(data.get("items"), list):
        raise ValueError("invalid placeholder declaration")
    pub_norm = os.path.normpath(pub_root)
    decls = set()
    by_rel_dir = {}
    for item in (data.get("items") or []):
        if not isinstance(item, dict):
            raise ValueError("invalid placeholder item")
        d = os.path.normpath(str(item.get("dir") or ""))
        if not d:
            continue
        if d.startswith(pub_norm + os.sep):
            rel_d = d[len(pub_norm) + 1:].replace(os.sep, "/")
        elif d == pub_norm:
            rel_d = ""
        elif d.startswith("/家庭影院/"):
            rel_d = d[len("/家庭影院/"):].strip("/")
        else:
            rel_d = d.strip("/")
        sn = season_of(str(item.get("template") or ""), d)
        eps = item.get("eps", [])
        if not isinstance(eps, list):
            raise ValueError("invalid placeholder episodes")
        for e in eps:
            if isinstance(e, bool) or not isinstance(e, int) or e <= 0:
                raise ValueError("invalid placeholder episode")
            ei = int(e)
            decls.add((rel_d, sn, ei))
            by_rel_dir.setdefault(rel_d, set()).add(ei)
    return decls, by_rel_dir


def _manager_succeeded_dirs(stdout):
    """Consume this invocation's result, never a possibly stale state file."""
    for line in reversed(str(stdout or "").splitlines()):
        if not line.startswith("FT_PLACEHOLDER_RESULT:"):
            continue
        try:
            result = json.loads(line.split(":", 1)[1])
            values = result["succeeded_dirs"]
            if not isinstance(values, list) or any(not isinstance(d, str) for d in values):
                return set()
            return {os.path.normpath(d) for d in values}
        except (KeyError, TypeError, ValueError):
            return set()
    return None  # Compatible with an older manager during a staged deployment.


_HARD_SKIP_RAW_DIRS = frozenset({"_incoming", "_quarantine", ".去重隔离", ".受限补源复核", "受限补源暂存"})


def _scan_raw(raw_root):
    raw_strms = {}
    raw_subs = {}
    raw_eps_by_dir = {}
    if not os.path.isdir(raw_root):
        return raw_strms, raw_subs, raw_eps_by_dir
    for dp, ds, fs in os.walk(raw_root):
        ds[:] = [
            d for d in ds
            if not d.startswith(".")
            and d not in _HARD_SKIP_RAW_DIRS
            and not d.startswith(("stall-dup-", "去重隔离", "受限补源"))
        ]
        rel_dir = os.path.relpath(dp, raw_root).replace(os.sep, "/")
        if rel_dir == ".":
            rel_dir = ""
        from lib.ft_naming import has_explicit_episode_tag as _has_ep_tag, has_invalid_episode_year_tag as _bad_yr_ep
        _is_tv_dir = rel_dir.startswith("电视剧/")
        _is_series_dir = _is_tv_dir or rel_dir.startswith("动漫/")
        _dir_strms = [f for f in fs if not f.startswith(".") and os.path.splitext(f)[1].lower() == ".strm"]
        for fn in fs:
            if fn.startswith("."):
                continue
            fp = os.path.join(dp, fn)
            rel = (rel_dir + "/" + fn) if rel_dir else fn
            ext = os.path.splitext(fn)[1].lower()
            if ext == ".strm":
                if _is_series_dir and _bad_yr_ep(fn):
                    log(f"[tv-guard] blocked invalid year-as-episode STRM: {rel}")
                    continue
                if _is_tv_dir and len(_dir_strms) == 1 and not _has_ep_tag(fn):
                    log(f"[tv-guard] blocked single-file TV STRM missing explicit episode tag: {rel}")
                    continue
                raw_strms[rel] = fp
                ev = ep_of(fn)
                if ev is not None:
                    raw_eps_by_dir.setdefault(rel_dir, set()).add(int(ev))
            elif ext in SUB_EXTS:
                raw_subs[rel] = fp
    return raw_strms, raw_subs, raw_eps_by_dir


def _scan_pub(pub_root):
    pub_strms = {}
    pub_subs = {}
    if not os.path.isdir(pub_root):
        return pub_strms, pub_subs
    for dp, ds, fs in os.walk(pub_root):
        ds[:] = [d for d in ds if not d.startswith(".")]
        rel_dir = os.path.relpath(dp, pub_root).replace(os.sep, "/")
        if rel_dir == ".":
            rel_dir = ""
        for fn in fs:
            if fn.startswith("."):
                continue
            fp = os.path.join(dp, fn)
            rel = (rel_dir + "/" + fn) if rel_dir else fn
            ext = os.path.splitext(fn)[1].lower()
            if ext == ".strm":
                pub_strms[rel] = fp
            elif ext in SUB_EXTS:
                pub_subs[rel] = fp
    return pub_strms, pub_subs


def _cat_counts(rels):
    counts = {}
    for r in rels:
        top = r.split("/", 1)[0] if "/" in r else "."
        counts[top] = counts.get(top, 0) + 1
    return counts


def _compute_signature(pub_strms):
    h = hashlib.sha256()
    for rel in sorted(pub_strms):
        p = pub_strms[rel]
        try:
            st = os.stat(p)
            sz, mt = st.st_size, int(st.st_mtime)
        except OSError:
            sz, mt = -1, 0
        h.update(f"{rel}\t{sz}\t{mt}\n".encode("utf-8", "replace"))
    return h.hexdigest()


def _atomic_write_bytes(dst_path, data_bytes, mode=0o644):
    os.makedirs(os.path.dirname(dst_path), exist_ok=True)
    tmp = f"{dst_path}.tmp.{os.getpid()}"
    with open(tmp, "wb") as f:
        f.write(data_bytes)
    os.chmod(tmp, mode)
    os.replace(tmp, dst_path)


def _prune_empty_dirs(pub_root, candidate_dirs):
    pub_abs = os.path.abspath(pub_root)
    for rel_d in sorted(candidate_dirs, key=len, reverse=True):
        if not rel_d:
            continue
        p = os.path.abspath(os.path.join(pub_root, rel_d))
        while p != pub_abs and p.startswith(pub_abs + os.sep):
            try:
                if os.path.isdir(p) and not os.listdir(p):
                    os.rmdir(p)
                    p = os.path.dirname(p)
                else:
                    break
            except OSError:
                break


def _quick_inputs_sig():
    """O(1) 输入指纹：基于 strm_raw manifest/managed/根目录与占位/豁免文件 mtime+size 判断是否需全量 walk。

    额外纳入每个已声明占位目录在 `strm_raw/` 下的目录 mtime：真实正片到货只是在该子目录
    新增一个 raw `.strm`，不会改动 `strm_raw/` 根目录或生成器 manifest，缺了这部分探针
    会让 O(1) 短路长期掩盖到货。每个占位目录仅一次 stat，成本与占位数同阶（几十个）。
    """
    probes = [
        RAW_ROOT,
        os.path.join(RAW_ROOT, ".dl302_strm_manifest_auto.json"),
        os.path.join(RAW_ROOT, ".dl302_strm_managed_dirs_auto.json"),
        PLIST_FILE,
        os.path.join(PROJ, "_fill", "strm_allow_remove.json"),
        PAUSE_PUBLISH_FILE,
    ]
    probes.extend(_declared_raw_dir_probes())
    parts = []
    for p in probes:
        try:
            s = os.stat(p)
            parts.append(f"{p}:{int(s.st_mtime_ns)}:{int(s.st_size)}")
        except OSError:
            parts.append(f"{p}:missing")
    return hashlib.sha256("|".join(parts).encode("utf-8", "replace")).hexdigest()


def _declared_raw_dir_probes():
    """占位声明目录在 raw 侧的对应路径（去重、排序），用于 O(1) 到货探针。

    额外并入“已有到货事件”的目录：占位声明被管家推进/移除后，该目录仍可能继续
    落地新集，必须继续被探针覆盖，否则到货事件会长期被 O(1) 短路掩盖。
    """
    probes = []
    try:
        with open(PLIST_FILE, encoding="utf-8") as f:
            data = json.load(f)
        pub_norm = os.path.normpath(PUB_ROOT)
        rels = set()
        for item in (data.get("items") or []):
            if not isinstance(item, dict):
                continue
            d = os.path.normpath(str(item.get("dir") or ""))
            if not d:
                continue
            if d.startswith(pub_norm + os.sep):
                rels.add(d[len(pub_norm) + 1:].replace(os.sep, "/"))
            elif d.startswith("/家庭影院/"):
                rels.add(d[len("/家庭影院/"):].strip("/"))
        probes.extend(os.path.join(RAW_ROOT, r) for r in sorted(rels))
    except (OSError, ValueError, TypeError, AttributeError):
        probes = []
    probes.extend(_arrival_event_dir_probes())
    return sorted(set(probes))


def _arrival_event_dir_probes():
    """已在 state 中记录过到货事件的目录（raw 侧路径），保证事件不被短路掩盖。"""
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            st = json.load(f)
        dirs = st.get("raw_arrival_dirs") or {}
        if not isinstance(dirs, dict):
            return []
        out = []
        for d in dirs:
            rel = str(d).strip("/")
            if rel:
                out.append(os.path.join(RAW_ROOT, rel))
        return out
    except (OSError, ValueError, TypeError, AttributeError):
        return []


def _observe_raw_arrival(raw_strms, decls, known_dirs=()):
    """本轮按“当前占位声明”匹配到的真实 raw 正片：{相对目录: [rel...]}。

    注意：这只是**本轮观察**，不能直接作为到货信号。占位管家把声明 eps 推进
    （如 [2]→[3]）后，上一轮已到货的 ep2 不再匹配任何声明，观察结果会瞬间变空；
    若以观察结果直接覆盖信号，Mac 离线期间的到货就会永久丢失。

    `known_dirs`：已在事件表里出现过的目录 → 其已记录的最大集号 {dir: max_ep}。
    声明被管家完全回收后，该目录仍可能继续落地后续集，因此这类目录不再依赖声明，
    只有**集号大于已记录最大集号**的新 raw 文件才视为新到货（不会把历史集重复计入）。
    """
    if not raw_strms:
        return {}
    known_max = known_dirs if isinstance(known_dirs, dict) else {}
    files_by_dir = {}
    pairs_by_dir = {}
    explicit_by_dir = {}
    for rel in raw_strms:
        rel_dir, _, fn = rel.rpartition("/")
        ev = ep_of(fn)
        if ev is None:
            continue
        sn = season_of(fn, rel_dir)
        files_by_dir.setdefault(rel_dir, []).append((rel, sn, int(ev)))
        pairs_by_dir.setdefault(rel_dir, set()).add((sn, int(ev)))
        if sn is not None:
            explicit_by_dir.setdefault(rel_dir, set()).add(sn)
    arrived = {}
    for rel_dir, sn, ep in (decls or ()):
        files = files_by_dir.get(rel_dir)
        if not files:
            continue
        if not episode_present(sn, ep, pairs_by_dir.get(rel_dir, set()),
                               explicit_by_dir.get(rel_dir, set())):
            continue
        for rel, f_sn, f_ep in files:
            if f_ep != ep:
                continue
            if f_sn is not None and sn is not None and f_sn != sn:
                continue
            arrived.setdefault(rel_dir, set()).add(rel)
    for rel_dir, base_ep in known_max.items():
        for rel, _f_sn, f_ep in files_by_dir.get(rel_dir, []):
            if f_ep > int(base_ep):
                arrived.setdefault(rel_dir, set()).add(rel)
    return {d: sorted(v) for d, v in arrived.items()}


def _arrival_dir_sig(raw_strms, names):
    """单个到货目录的稳定指纹：该目录内真实 raw 文件的 (rel, mtime_ns, size) 全序。"""
    h = hashlib.sha256()
    for rel in sorted(names):
        # Arrival history intentionally survives rename/removal. An old key
        # absent from the current raw snapshot is a tombstone, not a crash.
        if rel not in raw_strms:
            h.update(f"{rel}\t0\t-1\n".encode("utf-8", "replace"))
            continue
        try:
            st = os.stat(raw_strms[rel])
            sz, mt = int(st.st_size), int(st.st_mtime_ns)
        except OSError:
            sz, mt = -1, 0
        h.update(f"{rel}\t{mt}\t{sz}\n".encode("utf-8", "replace"))
    return h.hexdigest()


def _merge_raw_arrival_events(prev_events, prev_dirs, observations, raw_strms, now_ts):
    """把本轮观察并入**持久**到货事件表，按目录单调递增 revision。

    语义：
    - 事件一旦记录就不会因“声明推进/声明消失/观察为空”而消失（Mac 离线不丢事件）；
    - 目录出现新的到货文件时 rev+=1（未被确认的历史事件仍保留在 files 中）；
    - 无变化轮次 rev/sig/at 全部保持，不抖动。
    返回 (events, changed_dirs)。
    """
    events = {}
    for d, ev in (prev_events or {}).items():
        if not isinstance(ev, dict):
            continue
        files = sorted({str(x) for x in (ev.get("files") or []) if str(x)})
        try:
            rev = int(ev.get("rev") or 0)
        except (TypeError, ValueError):
            rev = 0
        if rev <= 0 and not files:
            continue
        events[str(d)] = {
            "rev": max(1, rev),
            "sig": str(ev.get("sig") or ""),
            "at": int(ev.get("at") or 0),
            "files": files,
        }
    if not events and isinstance(prev_dirs, dict):
        # 旧状态升级：此前只写过 raw_arrival_dirs，没有 revision 历史，退化为 rev=1 基线
        for d, v in prev_dirs.items():
            files = []
            rev = 1
            if isinstance(v, list):
                files = sorted({str(x) for x in v})
            elif isinstance(v, dict):
                files = sorted({str(x) for x in (v.get("files") or [])})
                try:
                    rev = max(1, int(v.get("rev") or 1))
                except (TypeError, ValueError):
                    rev = 1
            if files:
                events[str(d)] = {"rev": rev, "sig": "", "at": 0, "files": files}
    changed = []
    for d in sorted(observations):
        obs = observations[d]
        prev = events.get(d)
        if prev is None:
            events[d] = {
                "rev": 1,
                "sig": _arrival_dir_sig(raw_strms, obs),
                "at": int(now_ts),
                "files": list(obs),
            }
            changed.append(d)
            continue
        if set(obs) - set(prev["files"]):
            merged = sorted(set(prev["files"]) | set(obs))
            events[d] = {
                "rev": int(prev["rev"]) + 1,
                "sig": _arrival_dir_sig(raw_strms, merged),
                "at": int(now_ts),
                "files": merged,
            }
            changed.append(d)
        elif not prev.get("sig"):
            # 旧状态升级出来的事件补指纹（不改 rev，不算新到货）
            prev["sig"] = _arrival_dir_sig(raw_strms, prev["files"])
            if prev["at"] <= 0:
                prev["at"] = int(now_ts)
    return events, changed


def _arrival_events_sig(events):
    """全局到货签名：所有目录 (dir, rev, sig) 全序；无事件时为空串。"""
    if not events:
        return ""
    h = hashlib.sha256()
    for d in sorted(events):
        ev = events[d]
        h.update(f"{d}\t{int(ev.get('rev') or 0)}\t{ev.get('sig') or ''}\n".encode("utf-8", "replace"))
    return h.hexdigest()


def _can_fast_skip(cur_sig, now_ts):
    if not os.path.exists(STATE_FILE) or not os.path.exists(FAST_STATE_FILE):
        return False
    # 必须具备 CASX 生成器 manifest 才允许 O(1) 短路（单测临时目录无 manifest 时自动走完整扫描）
    if not os.path.exists(os.path.join(RAW_ROOT, ".dl302_strm_manifest_auto.json")):
        return False
    try:
        with open(FAST_STATE_FILE, encoding="utf-8") as f:
            fast = json.load(f)
    except Exception:
        return False
    if fast.get("raw_root") != os.path.abspath(RAW_ROOT) or fast.get("pub_root") != os.path.abspath(PUB_ROOT):
        return False
    if fast.get("inputs_sig") != cur_sig:
        return False
    if now_ts - float(fast.get("last_walk_at") or 0) >= FAST_FULL_WALK_INTERVAL:
        return False
    return True


def _save_fast_state(cur_sig, now_ts):
    if not os.path.exists(os.path.join(RAW_ROOT, ".dl302_strm_manifest_auto.json")):
        return
    try:
        atomic_write_json(
            FAST_STATE_FILE,
            {
                "inputs_sig": cur_sig,
                "last_walk_at": int(now_ts),
                "raw_root": os.path.abspath(RAW_ROOT),
                "pub_root": os.path.abspath(PUB_ROOT),
            },
        )
    except Exception:
        pass


def _publish_unlocked(dry=False, force=False, no_hooks=False, full=False, additive=False):
    if not force and os.path.exists(PAUSE_PUBLISH_FILE):
        try:
            with open(PAUSE_PUBLISH_FILE, encoding="utf-8") as f:
                pinfo = json.load(f)
            pts = float(pinfo.get("ts") or 0)
            pttl = float(pinfo.get("ttl") or 7200)
            if time.time() - pts < pttl:
                log(f"skip: paused by strm_guard rollback ({pinfo.get('reason', '')[:80]})")
                return 0
        except Exception:
            pass
    prev_state = {}
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, encoding="utf-8") as f:
                prev_state = json.load(f)
        except Exception:
            prev_state = {}
    if not isinstance(prev_state, dict):
        prev_state = {}

    pending_arrival_file = os.path.join(os.path.dirname(STATE_FILE), "strm_publish_arrival_pending.json")
    pending_arrival_present = os.path.exists(pending_arrival_file)
    pending_arrival_events = {}
    if pending_arrival_present:
        try:
            with open(pending_arrival_file, encoding="utf-8") as f:
                pending_journal = json.load(f)
            pending_arrival_events = pending_journal.get("raw_arrival_revisions")
            if not isinstance(pending_journal, dict) or not isinstance(pending_arrival_events, dict):
                raise ValueError("invalid arrival journal")
        except (OSError, ValueError, AttributeError, TypeError) as exc:
            log(f"DEGRADED: pending arrival journal unreadable ({type(exc).__name__}); no files modified")
            return 1

    prev_pending_pm = [str(d) for d in (prev_state.get("pending_placeholder_dirs") or []) if str(d).strip()]
    prev_pending_rp = bool(prev_state.get("pending_replay"))
    prev_has_invalid = int(prev_state.get("invalid_raw_count") or 0) > 0
    prev_degraded = (
        prev_state.get("publish_status") == "degraded"
        or bool(prev_pending_pm)
        or prev_pending_rp
        or prev_has_invalid
        or pending_arrival_present
    )

    now_fast = time.time()
    quick_sig = _quick_inputs_sig()
    if not dry and not force and not full and not prev_degraded and _can_fast_skip(quick_sig, now_fast):
        # O(1) 短路时仍保留每 10 分钟轻量占位重放；仅成功才推进时间戳，失败向上传播并置 pending_replay
        if not no_hooks:
            rp_script = os.path.join(PROJ, "scripts", "ft_placeholder_replay.py")
            try:
                if os.path.exists(REPLAY_TS_FILE):
                    with open(REPLAY_TS_FILE, encoding="utf-8") as _rf0:
                        last_rp = float(_rf0.read().strip() or 0)
                else:
                    last_rp = 0.0
            except Exception:
                last_rp = 0.0
            if os.path.exists(rp_script) and (now_fast - last_rp >= 600):
                try:
                    r_rp_fast = subprocess.run(
                        [sys.executable, rp_script, "--if-needed"],
                        cwd=PROJ, capture_output=True, text=True, timeout=90,
                    )
                    if r_rp_fast.returncode == 0:
                        with open(REPLAY_TS_FILE, "w", encoding="utf-8") as _rf:
                            _rf.write(str(now_fast))
                    elif r_rp_fast.returncode == 75:
                        prev_state["pending_replay"] = True
                        prev_state["placeholder_replay"] = {"status": "busy", "rc": 75, "ts": int(now_fast), "err": "lock busy"}
                        atomic_write_json(STATE_FILE, prev_state)
                        return 75
                    else:
                        err_t = _err_tail_from_proc(r_rp_fast)
                        prev_state["publish_status"] = "degraded"
                        prev_state["pending_replay"] = True
                        prev_state["placeholder_replay"] = {"status": "failed", "rc": r_rp_fast.returncode, "ts": int(now_fast), "err": err_t}
                        atomic_write_json(STATE_FILE, prev_state)
                        log(f"DEGRADED fast-path placeholder_replay rc={r_rp_fast.returncode}: {err_t}")
                        print(f"[ft_strm_publish] placeholder_replay failed rc={r_rp_fast.returncode}: {err_t}", file=sys.stderr, flush=True)
                        return 1
                except Exception as e_rpf:
                    err_t = f"{type(e_rpf).__name__}: {str(e_rpf)[:160]}"
                    prev_state["publish_status"] = "degraded"
                    prev_state["pending_replay"] = True
                    prev_state["placeholder_replay"] = {"status": "failed", "rc": -1, "ts": int(now_fast), "err": err_t}
                    atomic_write_json(STATE_FILE, prev_state)
                    log(f"DEGRADED fast-path placeholder_replay exc: {err_t}")
                    print(f"[ft_strm_publish] placeholder_replay exc: {err_t}", file=sys.stderr, flush=True)
                    return 1
        return 0
    raw_strms, raw_subs, _ = _scan_raw(RAW_ROOT)
    pub_strms, pub_subs = _scan_pub(PUB_ROOT)
    try:
        decls, _ = load_declared_placeholders(PLIST_FILE, PUB_ROOT)
    except ValueError as exc:
        log("DEGRADED: " + str(exc) + "; no files modified")
        return 1

    if not raw_strms and len(pub_strms) > 50 and not force:
        msg = f"strm_raw empty while pub has {len(pub_strms)} strms"
        log("ABORT: " + msg)
        if not dry:
            _notify_gate_abort(msg)
        return 2
    meta_cache = {}
    if not full and os.path.exists(META_CACHE_FILE):
        try:
            with open(META_CACHE_FILE, encoding="utf-8") as _mf:
                meta_cache = json.load(_mf)
        except Exception:
            meta_cache = {}
    if not isinstance(meta_cache, dict):
        meta_cache = {}
    fast_meta = (meta_cache.get("raw_meta") or prev_state.get("raw_meta")) if not full else {}
    fast_sub_meta = (meta_cache.get("sub_meta") or prev_state.get("sub_meta")) if not full else {}
    if not isinstance(fast_meta, dict):
        fast_meta = {}
    if not isinstance(fast_sub_meta, dict):
        fast_sub_meta = {}

    to_write = []
    sub_writes = []
    new_meta = {}
    new_sub_meta = {}
    added_cnt = 0
    updated_cnt = 0
    unchanged_cnt = 0
    added_dirs = set()
    invalid_raw = []

    for rel, raw_p in sorted(raw_strms.items()):
        try:
            rst = os.stat(raw_p)
            rmeta = [int(rst.st_mtime_ns), int(rst.st_size)]
        except OSError as e:
            invalid_raw.append({"rel": rel, "reason": f"io:{type(e).__name__}", "preserved_pub": rel in pub_strms})
            continue
        pub_p = os.path.join(PUB_ROOT, rel)
        pub_size_ok = False
        if rel in pub_strms:
            try:
                pub_size_ok = os.path.getsize(pub_p) > 0
            except OSError:
                pub_size_ok = False
        if not full and rel in pub_strms and pub_size_ok and fast_meta.get(rel) == rmeta and rst.st_size > 0:
            new_meta[rel] = rmeta
            unchanged_cnt += 1
            continue
        raw_txt, stable_meta, read_status = _read_stable_strm(raw_p)
        if read_status != "ok":
            invalid_raw.append({"rel": rel, "reason": read_status, "preserved_pub": rel in pub_strms})
            continue
        ok_raw, why_raw = validate_strm_text(raw_txt, require_encoded=False)
        if not ok_raw:
            invalid_raw.append({"rel": rel, "reason": why_raw, "preserved_pub": rel in pub_strms})
            continue
        norm_txt = normalize_strm_text(raw_txt)
        ok_norm, why_norm = validate_strm_text(norm_txt, require_encoded=True)
        if not ok_norm:
            invalid_raw.append({"rel": rel, "reason": f"norm:{why_norm}", "preserved_pub": rel in pub_strms})
            continue
        new_meta[rel] = stable_meta
        norm_bytes = norm_txt.encode("utf-8")
        if rel not in pub_strms:
            added_cnt += 1
            rel_dir = rel.rpartition("/")[0]
            if rel_dir:
                added_dirs.add(rel_dir)
            to_write.append((rel, pub_p, norm_bytes, "add"))
        else:
            try:
                with open(pub_p, "rb") as f:
                    cur_bytes = f.read()
            except OSError:
                cur_bytes = None
            if cur_bytes != norm_bytes:
                updated_cnt += 1
                to_write.append((rel, pub_p, norm_bytes, "update"))
            else:
                unchanged_cnt += 1

    # Incremental subtitle mirror from strm_raw -> strm (never delete existing subtitles in pub,
    # and never overwrite newer local subtitles fetched by ft_sub_fetcher)
    for rel, raw_p in sorted(raw_subs.items()):
        try:
            sst = os.stat(raw_p)
            smeta = [int(sst.st_mtime_ns), int(sst.st_size)]
        except OSError:
            continue
        new_sub_meta[rel] = smeta
        pub_p = os.path.join(PUB_ROOT, rel)
        if not full and rel in pub_subs and fast_sub_meta.get(rel) == smeta:
            continue
        if os.path.exists(pub_p):
            try:
                pst = os.stat(pub_p)
                if pst.st_mtime_ns > sst.st_mtime_ns and pst.st_size > 0:
                    continue
            except OSError:
                pass
        try:
            with open(raw_p, "rb") as f:
                raw_b = f.read()
        except OSError:
            continue
        cur_b = None
        if os.path.exists(pub_p):
            try:
                with open(pub_p, "rb") as f:
                    cur_b = f.read()
            except OSError:
                cur_b = None
        if cur_b != raw_b:
            sub_writes.append((rel, pub_p, raw_b))

    # 到货证据：与 pub 字节/结构签名无关，纯 raw 侧真实文件指纹。
    # 关键：本轮观察只用于“发现新到货”，信号本身是跨轮持久累积的事件表（per-dir revision），
    # 因此占位声明被管家推进/移除后，早前类目的到货不会消失（Mac 离线多事件也不丢）。
    state_events_raw = prev_state.get("raw_arrival_revisions")
    state_events_raw = state_events_raw if isinstance(state_events_raw, dict) else {}
    # A journal may survive a successful commit when cleanup fails. Merge per directory;
    # never replace a newer committed revision with the stale pending snapshot.
    def event_rev(event):
        try:
            return int(event.get("rev") or 0) if isinstance(event, dict) else 0
        except (TypeError, ValueError, OverflowError):
            return 0

    prev_events_raw = dict(pending_arrival_events)
    for directory, event in state_events_raw.items():
        if not isinstance(event, dict):
            continue
        if directory not in prev_events_raw or event_rev(event) >= event_rev(prev_events_raw[directory]):
            prev_events_raw[directory] = event  # Committed state wins equal revisions.
    known_max_ep = {}
    for _d, _ev in prev_events_raw.items():
        if not isinstance(_ev, dict):
            continue
        eps = []
        for rel in (_ev.get("files") or []):
            ev = ep_of(str(rel).rpartition("/")[2])
            if ev is not None:
                eps.append(int(ev))
        if eps:
            known_max_ep[str(_d)] = max(eps)
    arrival_obs = _observe_raw_arrival(
        {rel: p for rel, p in raw_strms.items() if rel in new_meta}, decls, known_max_ep)
    prev_events = prev_events_raw
    prev_arrival_dirs = prev_state.get("raw_arrival_dirs")
    arrival_events, arrival_new_dirs = _merge_raw_arrival_events(
        prev_events,
        prev_arrival_dirs if isinstance(prev_arrival_dirs, dict) else {},
        arrival_obs,
        raw_strms,
        time.time(),
    )
    arrival_sig = _arrival_events_sig(arrival_events)
    prev_arrival_sig = str(prev_state.get("raw_arrival_signature") or "")
    arrival_changed = bool(arrival_new_dirs) or arrival_sig != prev_arrival_sig
    if arrival_events:
        arrival_at = int(time.time()) if arrival_changed else int(prev_state.get("raw_arrival_at") or 0) or int(time.time())
        arrival_dirs = {d: ev["files"] for d, ev in sorted(arrival_events.items())}
    else:
        arrival_at = 0
        arrival_dirs = {}

    # Invalid replacements may use a different name/season syntax from the last good STRM.
    # Defer all deletions in that directory until its raw files validate successfully.
    invalid_dirs = {item["rel"].rpartition("/")[0] for item in invalid_raw}
    raw_eps_by_dir = {}
    explicit_seasons_by_dir = {}
    for rel in set(pub_strms) | set(raw_strms):
        rel_dir, _, fn = rel.rpartition("/")
        sn = season_of(fn, rel_dir)
        if sn is not None:
            explicit_seasons_by_dir.setdefault(rel_dir, set()).add(sn)
    for rel in new_meta:
        rel_dir, _, fn = rel.rpartition("/")
        ev = ep_of(fn)
        if ev is not None:
            raw_eps_by_dir.setdefault(rel_dir, set()).add((season_of(fn, rel_dir), int(ev)))

    # Candidate deletions from pub_strms not in raw_strms (preserve declared unaired placeholders)
    stale_deletes = []
    kept_placeholders = 0
    for rel, pub_p in sorted(pub_strms.items()):
        if rel in raw_strms:
            continue
        rel_dir, _, fn = rel.rpartition("/")
        if rel_dir in invalid_dirs:
            continue
        ev = ep_of(fn)
        sn = season_of(fn, rel_dir)
        declared_seasons = {s for d, s, e in decls if d == rel_dir and e == ev}
        is_declared = bool(declared_seasons) and (sn is None or sn in declared_seasons or None in declared_seasons)
        if sn is None and len(declared_seasons) == 1:
            sn = next(iter(declared_seasons))
        arrived_real = ev is not None and episode_present(
            sn, int(ev), raw_eps_by_dir.get(rel_dir, set()), explicit_seasons_by_dir.get(rel_dir, set()))
        if is_declared and not arrived_real:
            kept_placeholders += 1
            continue
        stale_deletes.append((rel, pub_p))

    # M-01 Empty-mount / empty-raw safety gate: NEVER clean/delete pub when raw is empty or collapsed
    if not force:
        if len(pub_strms) > 0 and len(raw_strms) == 0:
            msg = f"EMPTY_MOUNT_GUARD_BLOCKED: raw_empty(0) while pub={len(pub_strms)} (0 files modified)"
            log("ABORT " + msg)
            if not dry:
                _notify_gate_abort(msg)
            return 2
        if os.path.normpath(str(PUB_ROOT)) == os.path.normpath(os.path.join(PROJ, "strm")) and os.path.normpath(str(RAW_ROOT)) == os.path.normpath(os.path.join(PROJ, "strm_raw")):
            from lib.ft_mount_gate import assert_media_tree_safe
            mg = assert_media_tree_safe(strm_dir=PUB_ROOT, raw_dir=RAW_ROOT, check_raw=True)
            if not mg["ok"]:
                reasons_s = ",".join(mg["reasons"])
                msg = f"EMPTY_MOUNT_GUARD_BLOCKED: {reasons_s} (0 files modified)"
                log("ABORT " + msg)
                if not dry:
                    _notify_gate_abort(msg)
                return 2

    # Pre-commit mass-delete gate
    allow = load_strm_allow_prefixes()
    gated_deletes = [rel for rel, _ in stale_deletes if not any(rel.startswith(p) for p in allow)]
    delete_limit = max(ABS_DELETE_GATE, int(PCT_DELETE_GATE * max(1, len(pub_strms))))
    pub_cats = _cat_counts(pub_strms)
    del_cats = _cat_counts(gated_deletes)
    cat_collapsed = [
        c for c, n in pub_cats.items()
        if c != "." and n >= CAT_MIN and del_cats.get(c, 0) > n * 0.5
    ]
    if (len(gated_deletes) > delete_limit or cat_collapsed) and not force:
        msg = (
            f"delete={len(gated_deletes)} > limit={delete_limit} "
            f"collapsed={cat_collapsed or 'none'} (0 files modified)"
        )
        log("ABORT pre-commit gate: " + msg)
        if not dry:
            if arrival_events and (arrival_changed or pending_arrival_present):
                try:
                    atomic_write_json(
                        pending_arrival_file,
                        {"raw_arrival_revisions": arrival_events},
                    )
                except Exception as exc:
                    log(f"ABORT pending arrival journal failed: {type(exc).__name__}: {str(exc)[:120]}")
                    return 1
            _notify_gate_abort(msg)
        return 2

    if additive and stale_deletes:
        log(f"deferred incremental publish: {len(stale_deletes)} stale paths require review")
        return 75
    if dry:
        log(
            f"[dry] raw={len(raw_strms)} pub={len(pub_strms)} add={added_cnt} update={updated_cnt} "
            f"sub_sync={len(sub_writes)} del={len(stale_deletes)} keep_ph={kept_placeholders} unchanged={unchanged_cnt}"
        )
        return 0

    for rel, pub_p, norm_bytes, _kind in to_write:
        _atomic_write_bytes(pub_p, norm_bytes, mode=0o644)
    for rel, pub_p, sub_b in sub_writes:
        _atomic_write_bytes(pub_p, sub_b, mode=0o644)
    pruned_dirs = set()
    for rel, pub_p in stale_deletes:
        try:
            os.unlink(pub_p)
            rel_dir = rel.rpartition("/")[0]
            if rel_dir:
                pruned_dirs.add(rel_dir)
        except OSError:
            pass
    if pruned_dirs:
        _prune_empty_dirs(PUB_ROOT, pruned_dirs)

    # 稳定指纹补齐：删除门控/降级轮次不会写状态，但本轮已读到稳定 (mtime_ns,size)，
    # 用它把事件指纹修正到最终值，保证“无新到货的轮次签名不抖动”。
    if arrival_events:
        stable_eps_by_dir = {}
        for _rel, _meta in new_meta.items():
            _dir, _, _fn = _rel.rpartition("/")
            _ev = ep_of(_fn)
            if _ev is None:
                continue
            stable_eps_by_dir.setdefault(_dir, {})[_rel] = _meta
        fixed = False
        for _d, _ev in arrival_events.items():
            per_file = stable_eps_by_dir.get(_d)
            if not per_file:
                continue
            names = [r for r in _ev["files"] if r in per_file]
            if not names:
                continue
            h = hashlib.sha256()
            for _rel in sorted(names):
                _mt, _sz = per_file[_rel][0], per_file[_rel][1]
                h.update(f"{_rel}\t{int(_mt)}\t{int(_sz)}\n".encode("utf-8", "replace"))
            new_sig = h.hexdigest()
            if new_sig != _ev.get("sig"):
                _ev["sig"] = new_sig
                fixed = True
        if fixed:
            arrival_sig = _arrival_events_sig(arrival_events)
            arrival_dirs = {d: ev["files"] for d, ev in sorted(arrival_events.items())}

    hooks_changed = False
    hook_errors = []
    hooks_busy = False
    now_hk = int(time.time())
    pm_rec = prev_state.get("placeholder_manager") if isinstance(prev_state.get("placeholder_manager"), dict) else {"status": "skipped", "rc": 0, "ts": 0}
    rp_rec = prev_state.get("placeholder_replay") if isinstance(prev_state.get("placeholder_replay"), dict) else {"status": "skipped", "rc": 0, "ts": 0}
    pending_pm_dirs = list(prev_pending_pm)
    pending_rp = prev_pending_rp

    if not no_hooks:
        # 占位管家必须收到“同名占位被真实到货回应”的目录，否则占位不会被重算/清理。
        # 只在到货签名刚刚变化时注入，避免每轮把手头所有到货目录重复送进管家造成抖动。
        arrival_pm_dirs = (
            set(arrival_new_dirs)
            if arrival_new_dirs
            else ({d for d in arrival_dirs if os.path.isdir(os.path.join(PUB_ROOT, d))} if arrival_changed else set())
        )
        pm_target_dirs = sorted(set(added_dirs) | arrival_pm_dirs | set(pending_pm_dirs))
        if pm_target_dirs:
            pub_dirs = [os.path.join(PUB_ROOT, d) for d in pm_target_dirs]
            pm_script = os.path.join(PROJ, "scripts", "ft_placeholder_manager.py")
            if os.path.exists(pm_script):
                try:
                    r_pm = subprocess.run(
                        [sys.executable, pm_script, "--dirs", *pub_dirs],
                        cwd=PROJ, capture_output=True, text=True, timeout=180,
                    )
                    succeeded = _manager_succeeded_dirs(r_pm.stdout)
                    if succeeded is None:
                        remaining_dirs = [] if r_pm.returncode == 0 else pm_target_dirs
                    else:
                        remaining_dirs = [d for d in pm_target_dirs
                                          if os.path.normpath(os.path.join(PUB_ROOT, d)) not in succeeded]
                    if r_pm.returncode == 0 and not remaining_dirs:
                        pending_pm_dirs = []
                        pm_rec = {"status": "ok", "rc": 0, "ts": now_hk, "dirs": len(pm_target_dirs)}
                        if "重算:" in (r_pm.stdout or "") or "移除过期占位" in (r_pm.stdout or ""):
                            hooks_changed = True
                    elif r_pm.returncode == 75:
                        pending_pm_dirs = pm_target_dirs
                        hooks_busy = True
                        pm_rec = {"status": "busy", "rc": 75, "ts": now_hk, "dirs": len(pm_target_dirs)}
                    else:
                        pending_pm_dirs = remaining_dirs or pm_target_dirs
                        err_t = _err_tail_from_proc(r_pm)
                        if r_pm.returncode == 0:
                            err_t = "manager result incomplete: " + err_t
                        pm_rec = {"status": "failed", "rc": r_pm.returncode, "ts": now_hk, "dirs": len(pm_target_dirs), "err": err_t}
                        hook_errors.append(f"placeholder_manager(rc={r_pm.returncode}): {err_t}")
                except Exception as e_pm:
                    pending_pm_dirs = pm_target_dirs
                    err_t = f"{type(e_pm).__name__}: {str(e_pm)[:160]}"
                    pm_rec = {"status": "failed", "rc": -1, "ts": now_hk, "dirs": len(pm_target_dirs), "err": err_t}
                    hook_errors.append(f"placeholder_manager(exc): {err_t}")
        rp_script = os.path.join(PROJ, "scripts", "ft_placeholder_replay.py")
        last_replay_ts = 0.0
        try:
            if os.path.exists(REPLAY_TS_FILE):
                with open(REPLAY_TS_FILE, encoding="utf-8") as _rf:
                    last_replay_ts = float(_rf.read().strip() or 0)
        except Exception:
            last_replay_ts = 0.0
        now_rp = time.time()
        if os.path.exists(rp_script) and (to_write or stale_deletes or full or pending_rp or (now_rp - last_replay_ts >= 600)):
            try:
                r_rp = subprocess.run(
                    [sys.executable, rp_script, "--if-needed"],
                    cwd=PROJ, capture_output=True, text=True, timeout=90,
                )
                if r_rp.returncode == 0:
                    pending_rp = False
                    rp_rec = {"status": "ok", "rc": 0, "ts": int(now_rp)}
                    try:
                        with open(REPLAY_TS_FILE, "w", encoding="utf-8") as _rf:
                            _rf.write(str(now_rp))
                    except OSError:
                        pass
                    if "written=" in (r_rp.stdout or "") and "written=0" not in (r_rp.stdout or ""):
                        hooks_changed = True
                elif r_rp.returncode == 75:
                    pending_rp = True
                    hooks_busy = True
                    rp_rec = {"status": "busy", "rc": 75, "ts": int(now_rp)}
                else:
                    pending_rp = True
                    err_t = _err_tail_from_proc(r_rp)
                    rp_rec = {"status": "failed", "rc": r_rp.returncode, "ts": int(now_rp), "err": err_t}
                    hook_errors.append(f"placeholder_replay(rc={r_rp.returncode}): {err_t}")
            except Exception as e_rp:
                pending_rp = True
                err_t = f"{type(e_rp).__name__}: {str(e_rp)[:160]}"
                rp_rec = {"status": "failed", "rc": -1, "ts": int(now_rp), "err": err_t}
                hook_errors.append(f"placeholder_replay(exc): {err_t}")

    degraded = bool(invalid_raw or hook_errors)
    pub_status = "degraded" if degraded else ("busy" if hooks_busy else "ok")

    struct_dirs_changed = set(added_dirs)
    for rel, _pub_p in stale_deletes:
        d = rel.rpartition("/")[0]
        if d:
            struct_dirs_changed.add(d)
    for rel, _pub_p, _sub_b in sub_writes:
        d = rel.rpartition("/")[0]
        if d:
            struct_dirs_changed.add(d)

    changed_any = bool(to_write or sub_writes or stale_deletes or hooks_changed or not prev_state)
    state_changed = bool(changed_any or full or degraded or hooks_busy or prev_degraded
                         or pending_arrival_present
                         or arrival_changed
                         or ("raw_arrival_signature" not in prev_state)
                         or (str(prev_state.get("raw_arrival_signature") or "") != arrival_sig))
    if state_changed:
        final_pub_strms, _ = _scan_pub(PUB_ROOT) if (to_write or stale_deletes or hooks_changed) else (pub_strms, pub_subs)
        now_i = int(time.time())
        struct_sig = hashlib.sha256("\n".join(sorted(final_pub_strms.keys())).encode("utf-8", "replace")).hexdigest()
        prev_struct_sig = str(prev_state.get("struct_signature") or "")
        struct_changed = (struct_sig != prev_struct_sig) or bool(sub_writes) or not prev_state
        if changed_any:
            sig = _compute_signature(final_pub_strms)
            pub_at = now_i
        else:
            sig = str(prev_state.get("signature") or _compute_signature(final_pub_strms))
            pub_at = int(prev_state.get("published_at") or now_i)
        struct_changed_at = now_i if struct_changed else int(prev_state.get("struct_changed_at") or pub_at)
        recent_dirs = {}
        for d, ts_d in (prev_state.get("recent_changed_dirs") or {}).items():
            try:
                if now_i - int(ts_d) <= 86400:
                    recent_dirs[str(d)] = int(ts_d)
            except Exception:
                pass
        for d in struct_dirs_changed:
            recent_dirs[d] = now_i
        state_out = {
            "publish_status": pub_status,
            "published_at": pub_at,
            "last_checked_at": now_i,
            "signature": sig,
            "struct_signature": struct_sig,
            "struct_changed_at": struct_changed_at,
            "recent_changed_dirs": recent_dirs,
            "total": len(final_pub_strms),
            "raw_total": len(raw_strms),
            "added": added_cnt,
            "updated": updated_cnt,
            "deleted": len(stale_deletes),
            "sub_synced": len(sub_writes),
            "kept_placeholders": kept_placeholders,
            "unchanged": unchanged_cnt,
            "invalid_raw_count": len(invalid_raw),
            "invalid_raw_sample": invalid_raw[:10],
            "placeholder_manager": pm_rec,
            "placeholder_replay": rp_rec,
            "pending_placeholder_dirs": pending_pm_dirs,
            "pending_replay": pending_rp,
            "raw_arrival_signature": arrival_sig,
            "raw_arrival_at": arrival_at,
            "raw_arrival_dirs": arrival_dirs,
            "raw_arrival_revisions": arrival_events,
        }
        atomic_write_json(STATE_FILE, state_out)
        # Commit the main event table first; a leftover journal is safely replayable after a crash.
        if pending_arrival_present:
            try:
                os.unlink(pending_arrival_file)
            except FileNotFoundError:
                pass
            except OSError as exc:
                log(f"pending arrival journal cleanup deferred: {type(exc).__name__}")
        # 派生 mtime/size 缓存独立以紧凑 JSON 落盘（不纳入每日加密备份，体积直降 ~70%）
        try:
            os.makedirs(os.path.dirname(META_CACHE_FILE), exist_ok=True)
            _mc_tmp = f"{META_CACHE_FILE}.tmp.{os.getpid()}"
            with open(_mc_tmp, "w", encoding="utf-8") as _mcf:
                json.dump({"raw_meta": new_meta, "sub_meta": new_sub_meta}, _mcf, ensure_ascii=False, separators=(",", ":"))
            os.chmod(_mc_tmp, 0o640)
            os.replace(_mc_tmp, META_CACHE_FILE)
        except OSError:
            pass

    if degraded:
        parts = []
        if invalid_raw:
            sample_s = ",".join(f"{x['rel']}({x['reason']})" for x in invalid_raw[:4])
            parts.append(f"invalid_raw={len(invalid_raw)}[{sample_s}]")
        if hook_errors:
            parts.extend(hook_errors[:3])
        msg = "; ".join(parts)
        log(f"publish DEGRADED: add={added_cnt} update={updated_cnt} del={len(stale_deletes)} | {msg}")
        print(f"[ft_strm_publish] DEGRADED: {msg}", file=sys.stderr, flush=True)
        return 1

    if to_write or sub_writes or stale_deletes or hooks_changed or full:
        log(
            f"publish ok: add={added_cnt} update={updated_cnt} del={len(stale_deletes)} "
            f"sub={len(sub_writes)} keep_ph={kept_placeholders} unchanged={unchanged_cnt}"
        )
    if hooks_busy:
        return 75
    if not dry:
        _save_fast_state(_quick_inputs_sig(), time.time())
    return 0


def publish(dry=False, force=False, no_hooks=False, full=False, additive=False):
    """Publish STRM; mutating runs hold the global _fill/writer.lock."""
    if dry:
        return _publish_unlocked(
            dry=True, force=force, no_hooks=no_hooks, full=full, additive=additive
        )
    lock_cm = mutation_lock(timeout=0)
    try:
        lock_cm.__enter__()
    except WriterLockBusy:
        log("skip: writer lock busy")
        return 75
    try:
        return _publish_unlocked(
            dry=False, force=force, no_hooks=no_hooks, full=full, additive=additive
        )
    finally:
        lock_cm.__exit__(None, None, None)


def main():
    ap = argparse.ArgumentParser(description="Dual-buffer incremental STRM publisher")
    ap.add_argument("--dry", action="store_true")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--no-hooks", action="store_true")
    ap.add_argument("--full", action="store_true")
    ap.add_argument("--additive", action="store_true")
    args = ap.parse_args()

    lock_cm = acquire_lock_file(LOCK_FILE, timeout=30)
    try:
        lock_cm.__enter__()
    except (SharedLockBusy, OSError):
        log("skip: publish lock busy")
        return 75
    try:
        return publish(dry=args.dry, force=args.force, no_hooks=args.no_hooks, full=args.full, additive=args.additive)
    finally:
        try:
            lock_cm.__exit__(None, None, None)
        except OSError:
            pass


if __name__ == "__main__":
    sys.exit(main())
