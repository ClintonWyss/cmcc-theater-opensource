#!/usr/bin/env python3
"""ft_snapshot139.py —— 递归遍历 OpenList /139/家庭影院，重建云端文件体积快照。

输出：
  - ${FT_BASE_DIR}/_fill/sizes139.json（主归档，供巡检与审计读取）
  - /tmp/sizes139.json（兼容旧脚本路径）

2026-11-18 升级：
1. 统一接入 `OpenListClient` 共享令牌；
2. 根治 `/tmp/sizes139.json` 偶发属主漂移导致的 `PermissionError`（替换前安全兜底处理）。

2026-11-22 升级：
3. 新增 `--patch-dirs <csv_or_json>` 局部增量刷新模式：仅重扫发生删改的目录并原子更新快照与
   sha256 元数据（秒级完成，避免晨间 DAG 重复执行 3 次全量 7 分钟递归遍历）；若基线快照缺失、
   目录数 > 20 或局部查询出错，自动回退全量重建（fail-closed）。
"""
import concurrent.futures
import json
import os
import sys
import time
import hashlib
import fcntl

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from lib.ft_common import OpenListClient, PROJ, atomic_write_json

ARCHIVE = os.path.join(PROJ, "_fill", "sizes139.json")
MAX_PATCH_DIRS = 20


def arg(flag, default):
    if flag in sys.argv:
        i = sys.argv.index(flag)
        if i + 1 < len(sys.argv):
            return sys.argv[i + 1]
    return default


ROOT = arg("--root", "/家庭影院")
OUT = arg("--out", "/tmp/sizes139.json")


def listing(ol, path, tries=3, allow_not_found=False):
    last = None
    for i in range(tries):
        try:
            d = ol.fs_list(path, page=1, per_page=5000, refresh=(i > 0))
            if d.get("code") in (200, 0):
                data = d.get("data") or {}
                items = list(data.get("content") or [])
                total = int(data.get("total") or len(items))
                page = 2
                while len(items) < total:
                    extra = ol.fs_list(path, page=page, per_page=5000, refresh=False)
                    content = (extra.get("data") or {}).get("content") or []
                    if extra.get("code") not in (200, 0) or not content:
                        raise RuntimeError("目录分页不完整")
                    items.extend(content)
                    page += 1
                return items
            msg = str(d.get("message") or "")
            if allow_not_found and ("object not found" in msg.lower() or "not found" in msg.lower()):
                return None
            last = "code=%s %s" % (d.get("code"), msg)
        except Exception as e:
            last = "%s %s" % (type(e).__name__, str(e)[:80])
        time.sleep(1.5 * (i + 1))
    raise RuntimeError("list %s -> %s" % (path, last))


def _publish_snapshot(out, attempt, err_dirs):
    atomic_write_json(ARCHIVE, out)
    with open(ARCHIVE, "rb") as f:
        attempt["sha256"] = hashlib.sha256(f.read()).hexdigest()
    atomic_write_json(ARCHIVE + ".meta.json", attempt)
    atomic_write_json(ARCHIVE + ".attempt.json", attempt)
    try:
        tmp = f"{OUT}.tmp.{os.getpid()}"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(out, f, ensure_ascii=False)
        os.chmod(tmp, 0o644)
        os.replace(tmp, OUT)
    except PermissionError:
        try:
            if os.path.exists(OUT):
                os.unlink(OUT)
            os.replace(tmp, OUT)
        except Exception as e:
            print("WARN 写 %s 受限 (%s)，已写入 %s" % (OUT, e, ARCHIVE), file=sys.stderr)

    if os.path.exists(OUT):
        with open(OUT, "rb") as f:
            temp_meta = dict(attempt, sha256=hashlib.sha256(f.read()).hexdigest())
        atomic_write_json(OUT + ".meta.json", temp_meta)

    try:
        atomic_write_json(ARCHIVE + ".errs", sorted(err_dirs))
        with open(OUT + ".errs", "w", encoding="utf-8") as f:
            json.dump(sorted(err_dirs), f, ensure_ascii=False)
    except Exception:
        pass


def normalize_patch_dirs(raw_dirs):
    cleaned = []
    seen = set()
    for item in raw_dirs:
        p = str(item or "").strip()
        if not p:
            continue
        if p.startswith("/139/"):
            p = p[len("/139"):]
        p = p.rstrip("/")
        if not p.startswith("/家庭影院/"):
            continue
        if p not in seen:
            seen.add(p)
            cleaned.append(p)
    return cleaned


def _parse_patch_dirs_arg(spec):
    if os.path.isfile(spec):
        data = json.load(open(spec, encoding="utf-8"))
        if isinstance(data, list):
            return normalize_patch_dirs(data)
        if isinstance(data, dict) and isinstance(data.get("dirs"), list):
            return normalize_patch_dirs(data["dirs"])
        return []
    return normalize_patch_dirs([x for x in spec.split(",") if x.strip()])


def patch_snapshot(target_dirs, ol=None):
    t0 = time.time()
    dirs = normalize_patch_dirs(target_dirs)
    if not os.path.exists(ARCHIVE) or not os.path.exists(ARCHIVE + ".meta.json"):
        print("patch_snapshot: 基线快照缺失，回退全量重建", file=sys.stderr)
        return build_snapshot()
    try:
        with open(ARCHIVE, encoding="utf-8") as _f:
            out = json.load(_f)
        with open(ARCHIVE + ".meta.json", encoding="utf-8") as _mf:
            meta = json.load(_mf)
    except Exception:
        print("patch_snapshot: 基线快照损坏，回退全量重建", file=sys.stderr)
        return build_snapshot()
    if not isinstance(out, dict) or not meta.get("complete") or len(out) < 100:
        print("patch_snapshot: 基线快照不完整，回退全量重建", file=sys.stderr)
        return build_snapshot()
    if not dirs:
        print("patch_snapshot: 无变更目录，复用现有完整快照 (files=%d)" % len(out))
        return 0
    if len(dirs) > MAX_PATCH_DIRS:
        print("patch_snapshot: 变更目录 %d > %d，回退全量重建" % (len(dirs), MAX_PATCH_DIRS), file=sys.stderr)
        return build_snapshot()

    ol = ol or OpenListClient()
    removed_keys = 0
    added_keys = 0
    for d in dirs:
        prefix = d + "/"
        old_keys = [k for k in out if k.startswith(prefix)]
        for k in old_keys:
            del out[k]
        removed_keys += len(old_keys)

        stack = ["/139" + d]
        seen = set()
        while stack:
            p = stack.pop()
            if p in seen:
                continue
            seen.add(p)
            try:
                items = listing(ol, p, allow_not_found=(p == "/139" + d))
            except Exception as e:
                print("patch_snapshot ERR %s: %s -> 回退全量重建" % (p, str(e)[:120]), file=sys.stderr)
                return build_snapshot()
            if items is None:
                continue
            for it in items:
                name = it.get("name") or ""
                if not name:
                    continue
                if it.get("is_dir"):
                    stack.append(p.rstrip("/") + "/" + name)
                else:
                    key = p[len("/139"):].rstrip("/") + "/" + name
                    out[key] = int(it.get("size") or 0)
                    added_keys += 1

    attempt = {
        "started_at": t0,
        "finished_at": time.time(),
        "complete": True,
        "root": ROOT,
        "errors": [],
        "files": len(out),
        "dirs": int(meta.get("dirs") or 0),
        "mode": "patch",
        "patched_dirs": dirs,
    }
    _publish_snapshot(out, attempt, [])
    print("snapshot(patch): dirs=%d -%d/+%d files=%d 用时 %.1fs -> %s"
          % (len(dirs), removed_keys, added_keys, len(out), time.time() - t0, OUT))
    return 0


def build_snapshot(max_workers=3):
    t0 = time.time()
    ol = OpenListClient()
    out = {}
    errs = 0
    err_dirs = []
    wave = ["/139" + ROOT]
    seen = set()
    workers = max(1, int(max_workers or 1))
    while wave:
        batch = []
        for p in wave:
            if p not in seen:
                seen.add(p)
                batch.append(p)
        wave = []
        if not batch:
            break

        def _fetch(dir_p):
            try:
                return (dir_p, listing(ol, dir_p), None)
            except Exception as e:
                return (dir_p, None, e)

        if len(batch) == 1 or workers == 1:
            results = [_fetch(p) for p in batch]
        else:
            with concurrent.futures.ThreadPoolExecutor(max_workers=min(workers, len(batch))) as pool:
                results = list(pool.map(_fetch, batch))

        for p, items, exc in results:
            if exc is not None:
                errs += 1
                err_dirs.append(p)
                print("ERR %s: %s" % (p, str(exc)[:120]), file=sys.stderr)
                continue
            for it in (items or []):
                name = it.get("name") or ""
                if not name:
                    continue
                if it.get("is_dir"):
                    wave.append(p.rstrip("/") + "/" + name)
                else:
                    key = p[len("/139"):].rstrip("/") + "/" + name
                    out[key] = int(it.get("size") or 0)

    attempt = {"started_at": t0, "finished_at": time.time(), "complete": bool(out) and not errs,
               "root": ROOT, "errors": err_dirs, "files": len(out), "dirs": len(seen), "mode": "full"}
    atomic_write_json(ARCHIVE + ".attempt.json", attempt)
    atomic_write_json(ARCHIVE + ".errs", sorted(err_dirs))
    if not out or errs:
        print("FAIL: 快照不完整，保留最后完整快照；本次目录错误=%d" % errs, file=sys.stderr)
        return 1

    _publish_snapshot(out, attempt, err_dirs)
    print("snapshot: files=%d dirs=%d errs=%d 用时 %.1fs -> %s"
          % (len(out), len(seen), errs, time.time() - t0, OUT))
    return 0


def main():
    patch_spec = arg("--patch-dirs", None)
    if ROOT != "/家庭影院":
        print("全库快照只接受 /家庭影院；局部查询不得覆盖正式快照", file=sys.stderr)
        return 1
    with open(os.path.join(PROJ, "_fill", "snapshot139.lock"), "a+") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("已有快照任务在运行")
            return 75
        if patch_spec is not None:
            return patch_snapshot(_parse_patch_dirs_arg(patch_spec))
        return build_snapshot()


if __name__ == "__main__":
    sys.exit(main())
