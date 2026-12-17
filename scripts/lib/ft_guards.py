# -*- coding: utf-8 -*-
"""ft_guards.py — 把 SKILL「血教训」固化为代码护栏（2026-11-23 建立）

1. assert_leaf_media_dir()：类目级/根路径一律拒绝（11-20 对 /家庭影院/电影 刷新 → removed=3330 事故）
2. refresh_lsdir_and_wait()：定向 lsdir 刷新 + 按 savepath 精确判完成（不再用文本匹配 "running"）
3. allow_strm_removal()：合法批量删片（/删片）向 STRM 守护登记豁免，避免被当成事故回滚
4. casx_db_schema_ok()：外部脚本直写 CASX app.db 前校验表结构，CASX 升级改表时拒写而不是静默写坏
"""
import datetime
import fcntl
import json
import os
import sqlite3
import time

PROJ = os.environ.get("FT_BASE_DIR") or os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
DB_PATH = os.path.join(PROJ, "data", "app.db")
LIB_ROOT = "/家庭影院"
CATEGORIES = ("动漫", "电影", "电视剧", "纪录片", "纪录片(华语)", "综艺")
STRM_ALLOW_FILE = os.path.join(PROJ, "_fill", "strm_guard_allow.json")
ALLOW_TTL = 24 * 3600


class GuardError(ValueError):
    pass


def norm_lib_path(path):
    p = "/" + str(path or "").strip().strip("/")
    while "//" in p:
        p = p.replace("//", "/")
    if p.startswith("/139/"):
        p = p[4:]
    return p


def assert_leaf_media_dir(path):
    """必须是 /家庭影院/<类目>/<片名…> 及更深；根、类目层一律拒绝。返回规范化路径。"""
    p = norm_lib_path(path)
    parts = [x for x in p.split("/") if x]
    if len(parts) < 3 or parts[0] != LIB_ROOT.strip("/"):
        raise GuardError("拒绝对非剧/片级目录执行破坏性操作: %r（至少需 /家庭影院/<类目>/<片名>）" % path)
    if any(x in (".", "..") for x in parts):
        raise GuardError("路径含 . 或 ..: %r" % path)
    return p


def casx_db_schema_ok(con, table="drive_account_lsdir_cache", need=("full_path",)):
    cols = {r[1] for r in con.execute("PRAGMA table_info(%s)" % table)}
    return bool(cols) and all(c in cols for c in need)


def _escape_like(s):
    return str(s).replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def purge_lsdir_cache_rows(target_path, db_path=None):
    """删除叶子目录的缓存行以强制重扫（仅叶子；表结构不符则拒写）。返回删除行数。"""
    p = assert_leaf_media_dir(target_path)
    con = sqlite3.connect(db_path or DB_PATH, timeout=20)
    try:
        con.execute("PRAGMA busy_timeout=15000")
        if not casx_db_schema_ok(con):
            raise GuardError("drive_account_lsdir_cache 表结构不符（CASX 升级？），拒绝直写")
        like_prefix = _escape_like(p.rstrip("/")) + "/%"
        cur = con.execute(
            "DELETE FROM drive_account_lsdir_cache WHERE full_path = ? OR full_path LIKE ? ESCAPE '\\'",
            (p, like_prefix),
        )
        con.commit()
        return cur.rowcount
    finally:
        con.close()


def purge_lsdir_cache_entries(entries, db_path=None):
    """按已确认从云端删除的 (dir_path, name) 精确清理 drive_account_lsdir_cache 残留行。

    解决 CASX 对 /家庭影院 做增量 lsdir-cache/refresh 时对外部（OpenList）删除条目
    返回 cached=0 dirs=0，导致已删文件在后续 strm/generate 时幽灵复活为孤儿 STRM 的问题。

    安全护栏：
    - 每条目标路径须通过 assert_leaf_media_dir()（拒绝根/类目级路径）
    - 写库前校验 casx_db_schema_ok(con, need=("full_path", "is_dir"))
    - 仅精确删除已确认删除的文件（或子目录子树），绝不触碰同目录保留文件
    - 若某叶子父目录删后在缓存中已无任何剩余子项，逐级清理空叶子目录行（绝不触碰类目层）
    返回累计删除行数。
    """
    normalized = []
    candidate_parents = set()
    for item in (entries or []):
        if isinstance(item, dict):
            parent_raw = item.get("savepath") or item.get("dir") or item.get("parent") or ""
            name_raw = item.get("deleted_name") or item.get("name") or ""
        else:
            parent_raw, name_raw = item
        name = str(name_raw or "").strip()
        if not name or "/" in name or "\\" in name or name in (".", ".."):
            raise GuardError("非法删除条目名: %r" % (name_raw,))
        parent = norm_lib_path(parent_raw)
        target = assert_leaf_media_dir(parent.rstrip("/") + "/" + name)
        normalized.append(target)
        cur_p = parent
        while True:
            try:
                leaf_p = assert_leaf_media_dir(cur_p)
            except GuardError:
                break
            candidate_parents.add(leaf_p)
            cur_p = leaf_p.rsplit("/", 1)[0]

    if not normalized:
        return 0

    con = sqlite3.connect(db_path or DB_PATH, timeout=20)
    try:
        con.execute("PRAGMA busy_timeout=15000")
        if not casx_db_schema_ok(con, need=("full_path", "is_dir")):
            raise GuardError("drive_account_lsdir_cache 表结构不符（CASX 升级？），拒绝直写")
        deleted = 0
        for target in sorted(set(normalized)):
            like_prefix = _escape_like(target.rstrip("/")) + "/%"
            cur = con.execute(
                "DELETE FROM drive_account_lsdir_cache WHERE full_path = ? OR full_path LIKE ? ESCAPE '\\'",
                (target, like_prefix),
            )
            deleted += cur.rowcount
        for parent in sorted(candidate_parents, key=len, reverse=True):
            like_prefix = _escape_like(parent.rstrip("/")) + "/%"
            rem = con.execute(
                "SELECT 1 FROM drive_account_lsdir_cache WHERE full_path LIKE ? ESCAPE '\\' LIMIT 1",
                (like_prefix,),
            ).fetchone()
            if rem is None:
                cur = con.execute(
                    "DELETE FROM drive_account_lsdir_cache WHERE full_path = ? AND is_dir = 1",
                    (parent,),
                )
                deleted += cur.rowcount
        con.commit()
        return deleted
    finally:
        con.close()


def _refresh_stamp(value):
    try:
        stamp = datetime.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return stamp.astimezone(datetime.timezone.utc)
    except (ValueError, TypeError, OverflowError):
        return None


def _fresh_terminal(item, submitted_at):
    state = str(item.get("status") or "").lower()
    if state not in ("completed", "success", "failed", "error"):
        return None
    # finished_at alone can belong to an older job finishing after this submit.
    stamp = _refresh_stamp(item.get("queued_at") or item.get("started_at"))
    submitted = _refresh_stamp(submitted_at)
    return state if stamp is not None and submitted is not None and stamp >= submitted else None


def refresh_lsdir_and_wait(casx, target_path, timeout=600, purge_rows=False, log=print):
    """定向刷新叶子目录并等待其 **本次** 刷新到终态。成功 True，失败/超时 False（调用方不得继续 generate）。"""
    p = assert_leaf_media_dir(target_path)
    if purge_rows:
        try:
            n = purge_lsdir_cache_rows(p)
            log("lsdir 缓存行清理 %s: %d 行" % (p, n))
        except GuardError:
            raise
        except Exception as e:
            log("lsdir 缓存行清理提示: %s" % e)
    submitted_at = datetime.datetime.now().astimezone().isoformat()
    st, resp = casx.request("POST", "/drive-accounts/1/lsdir-cache/refresh", {"target_path": p}, timeout=60)
    if not (isinstance(st, int) and 200 <= st < 300):
        log("lsdir 刷新提交失败 %s: %s %s" % (p, st, str(resp)[:120]))
        return False
    job = resp.get("data", resp) if isinstance(resp, dict) else {}
    job_id = next((str(job[k]) for k in ("job_id", "task_id", "id") if isinstance(job, dict) and job.get(k) is not None), None)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        time.sleep(2)
        st, s = casx.request("GET", "/drive-accounts/lsdir-cache/status", timeout=20)
        if st != 200 or not isinstance(s, dict):
            continue
        item = next((x for x in (s.get("items") or [])
                     if isinstance(x, dict) and (x.get("savepath") or "").rstrip("/") == p.rstrip("/")
                     and (job_id is None or any(str(x.get(k)) == job_id for k in ("job_id", "task_id", "id")))
                     and _fresh_terminal(x, submitted_at) is not None), None)
        if not item:
            continue  # queued 期间 items 可能为空：继续等，绝不判完成
        state = _fresh_terminal(item, submitted_at)
        if state in ("completed", "success"):
            return True
        if state in ("failed", "error"):
            log("lsdir 刷新失败 %s: %s" % (p, str(item.get("last_error"))[:120]))
            return False
    log("lsdir 刷新超时 %s（%ss）" % (p, timeout))
    return False


def allow_strm_removal(rel_dirs, reason="", ttl=ALLOW_TTL):
    """登记合法的 STRM 批量删除（相对 strm/ 的目录），ft_strm_guard 在 ttl 内不把它们算作事故损失。"""
    now = time.time()
    os.makedirs(os.path.dirname(STRM_ALLOW_FILE), exist_ok=True)
    with open(STRM_ALLOW_FILE + ".lock", "w") as lk:
        fcntl.flock(lk.fileno(), fcntl.LOCK_EX)
        try:
            with open(STRM_ALLOW_FILE, encoding="utf-8") as _f:
                items = json.load(_f)
            if not isinstance(items, list):
                items = []
        except Exception:
            items = []
        items = [x for x in items if now - float(x.get("ts") or 0) < ttl]
        for d in rel_dirs:
            d = str(d).strip("/")
            if d:
                items.append({"ts": now, "prefix": d + "/", "reason": str(reason)[:120]})
        tmp = STRM_ALLOW_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(items[-500:], f, ensure_ascii=False, indent=1)
        os.replace(tmp, STRM_ALLOW_FILE)


def load_strm_allow_prefixes(ttl=ALLOW_TTL):
    now = time.time()
    try:
        with open(STRM_ALLOW_FILE, encoding="utf-8") as _f:
            items = json.load(_f)
    except Exception:
        return []
    return [x["prefix"] for x in items if isinstance(x, dict) and now - float(x.get("ts") or 0) < ttl and x.get("prefix")]


# ==============================================================================
# 139 接口日调用预算（2026-11-23）：熔断器只在 9596 出现后才起作用，这里做事前软预算
# ==============================================================================
API139_FILE = os.path.join(PROJ, "_fill", "api139_budget.json")
API139_DEFAULT_BUDGET = 15000
API139_TIGHT_RATIO = 0.7


def _budget_policy():
    try:
        pol = json.load(open(os.path.join(PROJ, "ft_policy.json"), encoding="utf-8"))
        return int(pol.get("api139_daily_soft_budget") or API139_DEFAULT_BUDGET)
    except Exception:
        return API139_DEFAULT_BUDGET


def classify_api139(client, method, path, payload=None):
    """返回 (kind, n)；不触达 139 的请求返回 (None, 0)。"""
    p = str(path or "")
    m = str(method or "").upper()
    if client == "casx":
        if "/share/preview-batch" in p:
            urls = (payload or {}).get("shareurls") if isinstance(payload, dict) else None
            return "share_preview", max(1, len(urls or []))
        if "/share/preview" in p:
            return "share_preview", 1
        if m == "POST" and (p.endswith("/run") or p.endswith("/run-all")):
            return "task_run", 1
        if m == "POST" and p.endswith("/lsdir-cache/refresh"):
            return "lsdir_refresh", 1
        return None, 0
    if client == "openlist" and isinstance(payload, dict):
        paths = [str(payload.get(k) or "") for k in ("path", "dir", "src_dir", "dst_dir")]
        if not any(x.startswith("/139") for x in paths):
            return None, 0
        if p == "/api/fs/list":
            return ("ol_list_refresh", 1) if payload.get("refresh") else (None, 0)
        if p in ("/api/fs/remove", "/api/fs/rename", "/api/fs/move", "/api/fs/copy", "/api/fs/mkdir"):
            return "ol_write", 1
        if p in ("/api/fs/get", "/api/fs/other"):
            return "ol_get", 1
    return None, 0


def record_api139(kind, n=1):
    if not kind or n <= 0:
        return
    day = datetime.date.today().isoformat()
    try:
        os.makedirs(os.path.dirname(API139_FILE), exist_ok=True)
        with open(API139_FILE + ".lock", "w") as lk:
            fcntl.flock(lk.fileno(), fcntl.LOCK_EX)
            try:
                with open(API139_FILE, encoding="utf-8") as _f:
                    d = json.load(_f)
                if not isinstance(d, dict):
                    d = {}
            except Exception:
                d = {}
            today = d.setdefault(day, {})
            today[kind] = int(today.get(kind) or 0) + int(n)
            today["total"] = int(today.get("total") or 0) + int(n)
            for k in sorted(k for k in d if k != day)[:-13]:
                d.pop(k, None)
            tmp = API139_FILE + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(d, f, ensure_ascii=False)
            os.replace(tmp, API139_FILE)
    except Exception:
        pass  # 计数绝不能影响业务请求


def api139_usage(day=None):
    day = day or datetime.date.today().isoformat()
    try:
        with open(API139_FILE, encoding="utf-8") as _f:
            return dict(json.load(_f).get(day) or {})
    except Exception:
        return {}


def api139_budget_level():
    """ok / tight（≥70%）/ over（≥100%）。"""
    used = int(api139_usage().get("total") or 0)
    budget = max(1, _budget_policy())
    if used >= budget:
        return "over"
    if used >= budget * API139_TIGHT_RATIO:
        return "tight"
    return "ok"
