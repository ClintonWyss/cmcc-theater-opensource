#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""2020 年份闸门 v3（并发 + 连载保护）— 用户策略 2026-10-16：后续不再入库 2020 年前的资源

用法：
  库函数:  from ft_yeargate import name_year, is_old
  巡检:    python3 ft_yeargate.py --audit [--days 7] [--dry] [--force] [--workers 6] [--refresh]

判年顺序：任务名年份 → 云端目录文件名年份 → TMDB 搜索（带名称相似度校验，结果缓存到 yeargate_seen.json）。
「连载保护」（默认开启，--force 关闭）：命中 <2020 但满足任一条件时**不停用**，只记入报告 protected：
  a) 任务名在 placeholder_list.json 在管连载    b) 名称/路径含 更新|更至|年番|连载
  c) 对应目录近 60 天有 ≥2 个成功转存文件（正在搬运/在更）
  d) TMDB 详情 status ∈ {Returning Series, In Production, Planned}
"""
import json, os, re, sys, time, sqlite3, datetime, urllib.request, urllib.error, urllib.parse
from concurrent.futures import ThreadPoolExecutor

if os.path.dirname(os.path.abspath(__file__)) not in sys.path:
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from lib.ft_env import casx_api_url as _env_casx_api_url  # noqa: E402

PROJ = os.environ.get("FT_BASE_DIR") or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BASE = _env_casx_api_url()
DB = os.path.join(PROJ, "data/app.db")
LOG = os.path.join(PROJ, "_fill/yeargate.log")
REPORT = os.path.join(PROJ, "_fill/yeargate_report.json")
SEEN = os.path.join(PROJ, "_fill/yeargate_seen.json")
MIN_YEAR = 2020

_NOISE = [
    (re.compile(r"S\d{1,2}\s*E\d{1,4}", re.I), " "),
    (re.compile(r"\bE[Pp]?\s*\d{1,4}\b"), " "),
    (re.compile(r"第\s*\d{1,4}\s*[集话回期部季]"), " "),
    (re.compile(r"\b\d{3,4}\s*[pPiI]\b"), " "),
    (re.compile(r"\b(?:4K|8K|2K)\b", re.I), " "),
    (re.compile(r"\d+\s*集(?:全|完)?"), " "),
    (re.compile(r"\b\d{3,4}\s*[x×]\s*\d{3,4}\b"), " "),
    (re.compile(r"\b((?:19|20)\d{2})[-/.]\d{1,2}[-/.]\d{1,2}\b"), r" \1 "),
    (re.compile(r"\b\d+(?:\.\d+)?\s*(?:GB|GiB|MB|TB|G|T)\b", re.I), " "),
    (re.compile(r"\b(?:H\.?26[45]|HEVC|HDR|DV|DDP?\d?(?:\.\d)?|AAC|EAC3|FLAC|REMUX|WEB[-_ ]?DL|BluRay|蓝光|原盘)\b", re.I), " "),
]
_YEAR = re.compile(r"(?<!\d)(19\d{2}|20[0-2]\d)(?!\d)")
_SER_RE = re.compile(r"更新|更至|年番|连载")


def years_in(text):
    s = text or ""
    for rx, rep in _NOISE:
        s = rx.sub(rep, s)
    return [int(m.group(1)) for m in _YEAR.finditer(s) if 1900 <= int(m.group(1)) <= 2029]


def name_year(text):
    ys = years_in(text)
    return max(ys) if ys else None


def is_old(text, min_year=MIN_YEAR):
    y = name_year(text)
    if y is None:
        return False, None
    return (y < min_year), y


def _norm(s):
    s = (s or "").lower()
    for ch in " 　（）()【】[]{}<>《》\"'·・.。!！?？,，:：;；-—_~/\\|":
        s = s.replace(ch, "")
    return s


def similar(a, b, thresh=0.55):
    a, b = _norm(a), _norm(b)
    if not a or not b:
        return False
    if a in b or b in a:
        return True
    sa, sb = set(a), set(b)
    return len(sa & sb) / max(1, len(sa | sb)) >= thresh


def _tmdb_key():
    try:
        con = sqlite3.connect("file:%s?mode=ro" % DB, uri=True)
        v = con.execute("SELECT config_json FROM tmdb_settings WHERE id=1").fetchone()
        con.close()
        return json.loads(v[0])["api_key"] if v else None
    except Exception:
        return None


def tmdb_by_id(tmdb_id, is_movie, key):
    if not key or not tmdb_id:
        return None, None
    kinds = ("movie", "tv") if is_movie else ("tv", "movie")
    for t in kinds:
        try:
            u = "https://api.tmdb.org/3/%s/%s?api_key=%s&language=zh-CN" % (t, int(tmdb_id), key)
            with urllib.request.urlopen(urllib.request.Request(u), timeout=12) as r:
                row = json.loads(r.read().decode())
            d = row.get("release_date") or row.get("first_air_date") or ""
            y = int(d[:4]) if len(d) >= 4 and d[:4].isdigit() else None
            st = "Released" if t == "movie" else row.get("status")
            if y:
                return y, st
        except Exception:
            continue
    return None, None


def tmdb_lookup(title, key, is_movie=False, tmdb_id=None):
    """返回 (year, status)"""
    if tmdb_id:
        y_id, st_id = tmdb_by_id(tmdb_id, is_movie, key)
        if y_id:
            return y_id, st_id
    if not key or not title:
        return None, None
    q = re.sub(r"[\{\[（(][^）)\]}]*[）)\]\}]", " ", title)
    q = re.sub(r"[._\-]+", " ", q).strip()[:60]
    kinds = ("movie", "tv") if is_movie else ("tv", "movie")
    for t in kinds:
        try:
            u = "https://api.tmdb.org/3/search/%s?api_key=%s&language=zh-CN&query=%s" % (
                t, key, urllib.parse.quote(q))
            with urllib.request.urlopen(urllib.request.Request(u), timeout=12) as r:
                rows = json.loads(r.read().decode()).get("results") or []
            for row in rows[:3]:
                nm = row.get("title") or row.get("name") or ""
                if not similar(title, nm):
                    continue
                d = row.get("release_date") or row.get("first_air_date") or ""
                y = int(d[:4]) if d else None
                if t == "movie":
                    return y, "Released"
                st = None
                try:
                    u2 = "https://api.tmdb.org/3/tv/%s?api_key=%s&language=zh-CN" % (row["id"], key)
                    with urllib.request.urlopen(urllib.request.Request(u2), timeout=12) as r2:
                        st = json.loads(r2.read().decode()).get("status")
                except Exception:
                    pass
                return y, st
        except Exception:
            continue
    return None, None


def cloud_years_map(savepaths):
    out = {}
    try:
        con = sqlite3.connect("file:%s?mode=ro" % DB, uri=True)
        for sp in savepaths:
            rows = con.execute(
                "SELECT name FROM drive_account_lsdir_cache WHERE full_path=? AND is_dir=0 LIMIT 40",
                (sp,)).fetchall()
            ys = []
            for (n,) in rows:
                ys.extend(years_in(n))
            if ys:
                out[sp] = max(ys)
        con.close()
    except Exception:
        pass
    return out


def recent_activity():
    """task_id -> (近 60 天成功文件数, 覆盖的 ISO 周数)
    跨越 >=3 周说明是「持续更新」（连载）；集中在 1-2 周说明是「一次性批量搬运」。"""
    try:
        con = sqlite3.connect("file:%s?mode=ro" % DB, uri=True)
        rows = con.execute("""
        SELECT t.id, COUNT(*), COUNT(DISTINCT strftime('%Y-%W', f.created_at))
        FROM task_execution_files f
        JOIN task_executions e ON f.task_execution_id = e.id
        JOIN tasks t ON e.task_id = t.id
        WHERE f.status='success' AND f.created_at >= datetime('now','localtime','-60 day')
        GROUP BY t.id""").fetchall()
        con.close()
        return {r[0]: (r[1], r[2]) for r in rows}
    except Exception:
        return {}


def protected_reason(name, sp, tid, serial_names, activity, status):
    """仅「真正在连载/持续更新」的内容受保护；一次性搬运的完结老片（含 4K 重制版）不再保护。"""
    if name in serial_names or any(s and len(s) > 1 and s in name for s in serial_names):
        return "placeholder"
    if _SER_RE.search(name or "") or _SER_RE.search(sp or ""):
        return "name-serial"
    if status in ("Returning Series", "In Production", "Planned"):
        return "tmdb:%s" % status
    cnt, weeks = activity.get(tid, (0, 0))
    if cnt >= 4 and weeks >= 3:
        return "ongoing-%dfiles/%dwks" % (cnt, weeks)
    return None


_CASX_CLIENT = None


def _client():
    global _CASX_CLIENT
    if _CASX_CLIENT is None:
        from lib.ft_common import CasxClient
        _CASX_CLIENT = CasxClient()
    return _CASX_CLIENT


def api(method, path, data=None, timeout=60):
    return _client().request(method, path, data=data, timeout=timeout)


def log(msg):
    line = "[%s] %s" % (datetime.datetime.now().strftime("%F %T"), msg)
    print(line, flush=True)
    try:
        with open(LOG, "a") as f:
            f.write(line + "\n")
    except Exception:
        pass


def load_json(p, default):
    try:
        return json.load(open(p))
    except Exception:
        return default


def serial_names_in_project():
    serial_names = set()
    ph = load_json(os.path.join(PROJ, "placeholder_list.json"), {})
    for item in (ph.get("items", []) if isinstance(ph, dict) else ph if isinstance(ph, list) else []):
        if not isinstance(item, dict):
            continue
        name = str(item.get("dir") or "").split("/strm/")[-1]
        if "/" in name:
            serial_names.add(name.split("/", 1)[1])
    return serial_names


def audit(days=7, dry=False, workers=6, use_cache=True, force=False, refresh=False):
    st, tasks = api("GET", "/tasks")
    if st != 200 or not isinstance(tasks, list):
        log("取任务失败: %s" % st)
        return 1
    cutoff = (datetime.datetime.now() - datetime.timedelta(days=days)).strftime("%Y-%m-%d")
    recent = [t for t in tasks if (t.get("created_at") or "") >= cutoff]
    seen = load_json(SEEN, {}) if use_cache else {}
    key = _tmdb_key()
    log("巡检任务 %d 个（>= %s），缓存 %d" % (len(recent), cutoff, sum(1 for t in recent if str(t.get("id")) in seen)))

    pending = []
    for t in recent:
        tid = str(t.get("id"))
        if tid in seen and not refresh:
            continue
        y = name_year(t.get("taskname") or "")
        src_tag = "taskname"
        if y is None:
            y = name_year(t.get("savepath") or "")
            src_tag = "savepath"
        if y is None:
            pending.append(t)
        else:
            seen[tid] = {"year": y, "src": src_tag, "name": t.get("taskname"),
                         "ts": datetime.datetime.now().isoformat()}
    cym = cloud_years_map([t.get("savepath") or "" for t in pending])
    still = []
    for t in pending:
        tid, sp = str(t.get("id")), (t.get("savepath") or "")
        if sp in cym:
            seen[tid] = {"year": cym[sp], "src": "cloudfile", "name": t.get("taskname"),
                         "ts": datetime.datetime.now().isoformat()}
        else:
            still.append(t)
    log("本地可判 %d，需 TMDB %d" % (len(recent) - len(still), len(still)))
    if still and key:
        done = 0
        with ThreadPoolExecutor(max_workers=workers) as ex:
            futs = {ex.submit(tmdb_lookup, (t.get("taskname") or ""), key, "/电影/" in (t.get("savepath") or ""), t.get("tmdb_id")): t for t in still}
            for f in futs:
                t = futs[f]
                try:
                    y, stt = f.result()
                except Exception:
                    y, stt = None, None
                seen[str(t.get("id"))] = {"year": y, "status": stt, "src": "tmdb" if y else "unknown",
                                          "name": t.get("taskname"), "ts": datetime.datetime.now().isoformat()}
                done += 1
                if done % 100 == 0:
                    log("  TMDB 进度 %d/%d" % (done, len(still)))
                    try:
                        json.dump(seen, open(SEEN, "w"), ensure_ascii=False)
                    except Exception:
                        pass

    # Shared with the post gate to keep the same protection evidence.
    serial_names = serial_names_in_project()
    activity = recent_activity()

    # 人工白名单（_fill/yeargate_whitelist.txt，一行一个关键词）：仍在连载/在追的剧，永不因年份被停用
    wl = []
    try:
        for ln in open(os.path.join(PROJ, "_fill/yeargate_whitelist.txt"), encoding="utf-8"):
            ln = ln.strip()
            if ln and not ln.startswith("#"):
                wl.append(ln)
    except Exception:
        pass

    hits, prot = [], []
    for t in recent:
        rec = seen.get(str(t.get("id"))) or {}
        y = rec.get("year")
        if y is None or y >= MIN_YEAR:
            continue
        name = t.get("taskname") or ""
        sp = t.get("savepath") or ""
        pr = None
        if not force:
            pr = protected_reason(name, sp, t.get("id"), serial_names, activity, rec.get("status"))
            if not pr and wl and any(w in (name or "") or w in (sp or "") for w in wl):
                # 2026-10-16: 衍生单片（剧场版/电影版）不享受连载保护
                # 原因：连载 IP 的剧场版多为老片（如柯南剧场版 2002-2018），关键词包含会误护
                if not any(k in (name or "") or k in (sp or "")
                           for k in ("剧场版", "剧场", "电影版", "電影版", "大电影")):
                    pr = "whitelist"
        item = {"id": t.get("id"), "taskname": name, "savepath": sp, "year": y,
                "src": rec.get("src"), "enabled": bool(t.get("enabled"))}
        if pr:
            prot.append(dict(item, reason=pr))
        else:
            hits.append(item)
    log("命中 2020 前 %d 个（其中 %d 个受连载保护跳过）" % (len(hits) + len(prot), len(prot)))

    stopped = []
    for h in hits:
        if not h["enabled"]:
            stopped.append(dict(h, action="already_disabled")); continue
        if dry:
            stopped.append(dict(h, action="dry")); continue
        st2, _ = api("PATCH", "/tasks/%d/status" % h["id"], {"enabled": False})
        stopped.append(dict(h, action="disabled" if st2 in (200, 201) else "fail:%s" % st2))
        log("停用 #%s %s (year=%s via %s) -> %s" % (h["id"], (h["taskname"] or "")[:34], h["year"], h["src"], st2))
        time.sleep(0.08)
    try:
        json.dump({"ts": datetime.datetime.now().isoformat(), "days": days, "scanned": len(recent),
                   "hits": stopped, "protected": prot}, open(REPORT, "w"), ensure_ascii=False, indent=1)
        json.dump(seen, open(SEEN, "w"), ensure_ascii=False)
    except Exception:
        pass
    return 0


if __name__ == "__main__":
    if "--audit" in sys.argv:
        def num(flag, dflt):
            return int(sys.argv[sys.argv.index(flag) + 1]) if flag in sys.argv else dflt
        sys.exit(audit(days=num("--days", 7), dry="--dry" in sys.argv, workers=num("--workers", 6),
                       use_cache="--no-cache" not in sys.argv, force="--force" in sys.argv,
                       refresh="--refresh" in sys.argv))
    tests = ["兰香如故 2026 4K 更新至12集", "老友记 1994 全10季", "三国演义（1994）4K HQ 84集全",
             "XXX S01E05 2160p WEB-DL", "某剧 更新至第84集 1080p", "蜡笔小新剧场版合集（1993-2024）32部全",
             "权力的游戏 2011 4K", "新剧 2026-10-16 更新", "余生 1999"]
    for s in tests:
        print("%-45s -> %s" % (s, is_old(s)))
