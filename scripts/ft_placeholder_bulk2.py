#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""占位清单批量同步与垃圾回收 v10 (2026-11-18)。

改进：
1. 双向收敛（新增活跃追剧 + 回收已停用/墓碑完结剧）：
   - 对 placeholder_list.json 中已无任何 enabled=1 任务、或任务已打 `^NOMATCH$` 墓碑的条目执行 GC；
   - 删除残留假占位 .strm 前必先查询云端真实最大集号 cmax，仅删除 ep > cmax 的未落地前瞻占位，绝不误伤真实剧集！
2. 接入 ft_common 统一 ep_of 与 OpenListClient。
用法: python3 ft_placeholder_bulk2.py [--dry] [--days 30]
"""
import datetime
import os
import re
import sqlite3
import stat
import urllib.parse
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from lib.ft_common import DB_PATH, OpenListClient, PROJ, atomic_write_json, ep_of, season_of, VIDEO_EXTS, replace_ep_token

from ft_completed_scan import fresh_tree_files
from ft_strm_publish import validate_strm_text

LIST = f"{PROJ}/placeholder_list.json"
ROOT_STRM = f"{PROJ}/strm"
OL = OpenListClient()

DAYS = 30
for i, a in enumerate(sys.argv):
    if a == "--days" and i + 1 < len(sys.argv):
        DAYS = int(sys.argv[i + 1])

BAD_NAME = re.compile(
    r"完结|集全|全集|\bEND\b|全\d+集|\d+\s*全(?![一-龥])|第\d+-\d+季|电子书|有声|音频|MP3|小说|"
    r"日番合集|资源合集|电影合集",
    re.I,
)
BAD_TEMPLATE = re.compile(r"结局|完结|最终话|最终回|\bEND\b|\bFinal\b", re.I)
_DUAL_EP = re.compile(r"S\d{1,2}E\d{1,4}.*第\s*\d{1,4}\s*[集话]|第\s*\d{1,4}\s*[集话].*S\d{1,2}E\d{1,4}", re.I)
_TITLE_TAIL = re.compile(r"第\s*\d{1,4}\s*[集话]\s+(\S.{3,})")
_TECH = re.compile(
    r"WEB-?DL|BluRay|REMUX|H\.?26[45]|HEVC|AVC|AAC|DDP|Atmos|"
    r"\d{3,4}p|10bit|8bit|60fps|HDR|DoVi|SDR|NF|AMZN|DSNP|"
    r"ATVP|Hulu|iQIYI|IQ|CR|friDay|MKV|MP4|ISO",
    re.I,
)


def bad_template(tmpl: str) -> bool:
    return bool(BAD_TEMPLATE.search(tmpl))


def cloud_list(path):
    """Compatibility summary derived only from a fresh, complete tree."""
    try:
        files = [f for f in fresh_tree_files(OL, path)
                 if f["name"].lower().endswith(VIDEO_EXTS)]
        return len(files), max((ep_of(f["name"]) or 0 for f in files), default=0)
    except Exception:
        return None, None


def _safe_local_dir(local_dir):
    root, directory = os.path.abspath(ROOT_STRM), os.path.abspath(local_dir)
    if (not os.path.isabs(local_dir) or ".." in local_dir.split(os.sep)
            or os.path.commonpath([root, directory]) != root or directory == root
            or os.path.realpath(directory) != directory or os.path.realpath(root) != root):
        return False
    current = directory
    while current != os.path.dirname(current):
        if os.path.islink(current):
            return False
        current = os.path.dirname(current)
    return os.path.isdir(directory)


def _open_library_dir(local_dir):
    """Walk each library component by descriptor so symlink swaps cannot escape."""
    fd = os.open(ROOT_STRM, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for component in os.path.relpath(local_dir, ROOT_STRM).split(os.sep):
            next_fd = os.open(component, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = next_fd
        return fd
    except BaseException:
        os.close(fd)
        raise


def purge_forward_strms(local_dir, cloud_dir, declared_eps, dry=False, template=None):
    """Delete only proved generated placeholders in the library, never real URLs.

    Legacy declarations without a verifiable template are intentionally retained.
    """
    if not _safe_local_dir(local_dir) or not template or os.path.basename(template) != template:
        return 0
    relative = os.path.relpath(local_dir, ROOT_STRM).replace(os.sep, "/")
    if cloud_dir.rstrip("/") != "/139/家庭影院/" + relative:
        return 0
    if not isinstance(declared_eps, list) or any(type(x) is not int or x < 1 for x in declared_eps):
        return 0
    declared_set = set(declared_eps)
    if not declared_set:
        return 0
    try:
        files = [f for f in fresh_tree_files(OL, cloud_dir)
                 if f["name"].lower().endswith(VIDEO_EXTS)]
        directory_fd = _open_library_dir(local_dir)
    except Exception:
        return 0
    removed = 0
    try:
        def read_entry(name):
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=directory_fd)
            with os.fdopen(fd, "r", encoding="utf-8") as stream:
                info = os.fstat(stream.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_size > 16384:
                    raise ValueError("not a small regular STRM")
                return stream.read().strip(), info
        txt, _ = read_entry(template)
        if not validate_strm_text(txt)[0]:
            return 0
        url = urllib.parse.urlsplit(txt)
        target = urllib.parse.unquote(url.path)
        if os.path.dirname(target) != "/dl/auto" + cloud_dir.rstrip("/"):
            return 0
        template_ep = ep_of(template)
        season = season_of(template, local_dir)
        seasons = {season_of(f["name"], f["full_path"]) for f in files}
        seasons.discard(None)
        if template_ep is None or (season is None and len(seasons) > 1):
            return 0
        matching = [f for f in files if season_of(f["name"], f["full_path"]) == season
                    or (season_of(f["name"], f["full_path"]) is None and not (seasons - {season}))]
        # The template must itself point to an existing same-season cloud video.
        if not any(f["full_path"] == target[len("/dl/auto"):] for f in matching):
            return 0
        cmax = max((ep_of(f["name"]) or 0 for f in matching), default=0)
        m_pad = re.search(r"[Ee](0\d+)|^(0\d+)|第\s*(0\d+)\s*[集话回]", template)
        hint = next((g for g in (m_pad.groups() if m_pad else ()) if g), str(template_ep))
        for ep in sorted(declared_set):
            if ep <= cmax:
                continue
            filename = replace_ep_token(template, hint, ep)
            expected = replace_ep_token(txt, hint, ep)
            if not filename or filename == template or not expected or expected == txt:
                continue
            if not validate_strm_text(expected)[0] or season_of(filename, local_dir) != season:
                continue
            try:
                actual, before = read_entry(filename)
                if actual != expected:
                    continue
                now = os.stat(filename, dir_fd=directory_fd, follow_symlinks=False)
                if (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) != (
                        now.st_dev, now.st_ino, now.st_size, now.st_mtime_ns):
                    continue
                if not dry:
                    os.unlink(filename, dir_fd=directory_fd)
                removed += 1
            except (OSError, ValueError, UnicodeError):
                continue
    except (OSError, ValueError, UnicodeError):
        return 0
    finally:
        os.close(directory_fd)
    return removed


from lib.ft_safety import serialized_main

@serialized_main
def main():
    import json
    dry = "--dry" in sys.argv
    data = json.load(open(LIST, encoding="utf-8"))
    items = data.setdefault("items", [])

    cutoff = (datetime.datetime.utcnow() - datetime.timedelta(days=DAYS)).strftime("%Y-%m-%dT%H:%M:%SZ")

    con = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)
    all_enabled = list(con.execute(
        "SELECT id, taskname, savepath, pattern, task_type, transferred_progress_saved_at "
        "FROM tasks WHERE enabled=1 ORDER BY id"
    ))
    con.close()

    # 构建仍在有效追更的 savepath 集合（排除 ^NOMATCH$ 墓碑）
    live_savepaths = set()
    rows = []
    for tid, name, savepath, pat, ttype, ts in all_enabled:
        sp = str(savepath or "").rstrip("/")
        pat_s = str(pat or "").strip()
        is_tombstone = (pat_s == "^NOMATCH$")
        if sp and not is_tombstone:
            live_savepaths.add(sp)
        if ttype == "drama" and not is_tombstone:
            rows.append((tid, name, sp, ts))

    # 读取 audit_all.json 中已确认完结且 BLINDED(by-design) 的 savepath（如我不是大师 24/24、花开锦绣 36/36）
    blinded_done_sps = set()
    audit_all_p = os.path.join(PROJ, "_fill", "audit_all.json")
    if os.path.exists(audit_all_p):
        try:
            aj = json.load(open(audit_all_p, encoding="utf-8"))
            entries = aj.get("items") or aj.get("flagged") or (aj if isinstance(aj, list) else [])
            for ent in entries:
                if not isinstance(ent, dict):
                    continue
                fl = " ".join(ent.get("flags") or []) if isinstance(ent.get("flags"), list) else str(ent.get("flags") or "")
                c_max = ent.get("cloud_max") or 0
                s_max = ent.get("src_max") or 0
                sp_e = str(ent.get("savepath") or "").rstrip("/")
                if "BLINDED" in fl and sp_e and c_max > 0 and c_max >= s_max:
                    blinded_done_sps.add(sp_e)
        except Exception:
            pass

    # Phase A: GC 回收已停用/已完结墓碑剧的占位配置与重复条目
    kept_items = []
    seen_dirs = set()
    gc_items = 0
    gc_strms = 0
    for it in items:
        lp = str(it.get("dir") or "").rstrip("/")
        if lp and lp in seen_dirs:
            gc_items += 1
            print(f"[GC] 清理重复占位条目: {lp}")
            continue
        if lp:
            seen_dirs.add(lp)
        sp = lp.replace(ROOT_STRM, "/家庭影院", 1) if lp.startswith(ROOT_STRM) else ""
        cdir = str(it.get("cloud_dir") or ("/139" + sp if sp else ""))
        has_live = any(
            sp == lsp or sp.startswith(lsp + "/") or lsp.startswith(sp + "/")
            for lsp in live_savepaths
        ) if sp else False
        is_blinded_done = (sp in blinded_done_sps)
        if (not has_live) or is_blinded_done:
            rm_n = purge_forward_strms(lp, cdir, it.get("eps"), dry=dry, template=it.get("template"))
            if rm_n == 0:
                kept_items.append(it)  # unknown / real STRM: retain declaration for review
                continue
            gc_items += 1
            gc_strms += rm_n
            reason = "BLINDED完结" if is_blinded_done else "无启用追更任务"
            print(f"[GC] 移除过期占位 ({reason}, 清理假STRM={rm_n}): {sp or lp}")
            continue
        kept_items.append(it)

    items = kept_items
    data["items"] = items
    have = {str(it.get("dir") or "").rstrip("/") for it in items}

    # Phase B: 增量补齐新活跃追更剧
    active = {r[0] for r in rows if r[3] and r[3] >= cutoff}
    print(f"启用非墓碑 drama {len(rows)} | 近 {DAYS} 天活跃 {len(active)} | GC后保留条目 {len(items)} (本次GC {gc_items} 项 / {gc_strms} 个假STRM)")

    pre = []
    sk = {"badname": 0, "inactive": 0, "nodir": 0, "nostrm": 0, "notshow": 0}
    for tid, name, sp, ts in rows:
        if not re.match(r"^/家庭影院/(动漫|电视剧)/", sp):
            sk["notshow"] += 1
            continue
        if sp in blinded_done_sps:
            sk["badname"] += 1
            continue
        lp = (ROOT_STRM + sp.replace("/家庭影院", "", 1)).rstrip("/")
        if lp in have:
            continue
        dirname = os.path.basename(lp)
        if BAD_NAME.search(dirname) or BAD_NAME.search(str(name or "")):
            sk["badname"] += 1
            continue
        if tid not in active:
            sk["inactive"] += 1
            continue
        if not os.path.isdir(lp):
            sk["nodir"] += 1
            continue
        strms = [f for f in os.listdir(lp) if f.endswith(".strm")]
        if not strms:
            sk["nostrm"] += 1
            continue
        _target_s = season_of(str(name or "") + " " + str(sp or ""))
        _season_strms = [s for s in strms if season_of(s) in (None, _target_s)] if _target_s else strms
        scored = sorted((ep_of(s) or -1, s) for s in (_season_strms or strms))
        ep, tmpl = scored[-1]
        if ep < 0:
            sk["nostrm"] += 1
            continue
        if bad_template(tmpl):
            sk["badname"] += 1
            continue
        pre.append((tid, name, sp, lp, ep, tmpl))

    cand = []
    sk_cloud = 0
    for tid, name, sp, lp, ep, tmpl in pre:
        nfiles, cmax = cloud_list("/139" + sp)
        if nfiles is None or nfiles == 0 or cmax < ep:
            sk_cloud += 1
            continue
        cand.append({
            "dir": lp,
            "cloud_dir": "/139" + sp,
            "template": tmpl,
            "mode": "auto",
            "expected": None,
            "ahead": 2,
            "eps": [max(ep, cmax) + 1, max(ep, cmax) + 2],
            "note": f"bulk10-2026-11-18({DAYS}d活跃)",
        })

    print(f"待补 {len(cand)} | 跳过: 非剧集 {sk['notshow']} 黑名单 {sk['badname']} "
          f"非活跃 {sk['inactive']} 无目录 {sk['nodir']} 无strm {sk['nostrm']} 云端不合格 {sk_cloud}")

    if dry:
        print("[dry] 不写入")
        return 0

    if cand or gc_items:
        items.extend(cand)
        atomic_write_json(LIST, data)
        print(f"已更新 placeholder_list.json：当前共 {len(items)} 条（新增 {len(cand)}，GC移除 {gc_items}）")

    r = subprocess.run(
        ["python3", f"{PROJ}/scripts/ft_placeholder_manager.py"],
        capture_output=True, text=True, timeout=2400,
    )
    if r.stdout:
        print(r.stdout[-2000:])
    return 0


if __name__ == "__main__":
    sys.exit(main())
