#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""全库追更体检 v2：递归下钻源分享（深度≤3），逐个启用任务检查
① EXPIRED 源分享失效 ② PATTERN_DEAD 规则匹配不到任何源文件 ③ GAP 源有比云端更新的集
④ SILENT 近期连续 0/0 执行。只读，输出 _fill/audit_all.json
"""
import json, os, re, sqlite3, sys, time, urllib.request, urllib.parse, urllib.error

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from lib.ft_common import CasxClient as _CasxClient, ep_of as _common_ep_of
from lib.ft_preview_cache import cached_preview

PROJ = os.environ.get("FT_BASE_DIR") or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB = PROJ + "/data/app.db"
OUT = PROJ + "/_fill/audit_all.json"
_AUDIT_CLI = _CasxClient()


def call(path, body=None, tok=None, form=False):
    if path in ("/api/tasks/share/preview", "/tasks/share/preview") and isinstance(body, dict) and body.get("shareurl"):
        st, resp = cached_preview(_AUDIT_CLI, body["shareurl"], pdir_fid=body.get("pdir_fid"), ttl=2700, timeout=90)
    else:
        st, resp = _AUDIT_CLI.request("POST" if body is not None else "GET", path, data=body, timeout=90)
    if 200 <= st < 300 and isinstance(resp, dict):
        return resp
    return {"__err": st, "body": str(resp)[:200]}


TOK = "managed"


def ep_of(name):
    return _common_ep_of(name)


def style_of(name):
    if re.search(r"第\s*\d{1,4}\s*[集话]", name):
        return "第N集"
    if re.search(r"[Ss]\d{1,2}[Ee]\d{1,4}", name):
        return "SxxExx"
    if re.match(r"\d{1,4}(?!\d)", name):
        return "裸集号"
    return "其他"


def future_episode_rule(rx, names, src_max, cloud_max):
    """Require a caught-up, uniform numbered source and the next two matches."""
    if not names or not (0 < src_max == cloud_max < 1500):
        return False
    parsed = [re.fullmatch(r'(\d{1,4})(\s+4[Kk]\.(?:mkv|mp4))', n) for n in names]
    if not all(parsed) or len({m[2] for m in parsed}) != 1:
        return False
    latest = max(parsed, key=lambda m: int(m[1]))
    if int(latest[1]) != src_max or any(rx.search(n) for n in names):
        return False
    for episode in (src_max + 1, src_max + 2):
        trial = str(episode).zfill(len(latest[1])) + latest[2]
        hit = rx.fullmatch(trial)
        if not hit or str(episode) not in hit.groups():
            return False
    return True


def collect(url, depth=0, acc=None, limit=500, trail=None):
    """递归收集分享里的文件名（深度≤3，最多 limit 个）。"""
    if acc is None:
        acc = []
    if trail is None:
        trail = []
    if depth > 3 or len(acc) >= limit:
        return acc
    r = call("/api/tasks/share/preview", {"shareurl": url}, TOK)
    if "__err" in r:
        return None
    items = r.get("items") or []
    for it in items:
        nm = it.get("name") or it.get("file_name") or ""
        isdir = bool(it.get("is_dir") or it.get("dir"))
        if isdir:
            fid = it.get("fid")
            if fid and len(acc) < limit:
                base = url.split("?")[0]
                trail.append(nm)
                collect(base + "?fid=" + str(fid), depth + 1, acc, limit, trail)
        else:
            acc.append(nm)
    return acc


con = sqlite3.connect(DB)
con.row_factory = sqlite3.Row
tasks = [dict(r) for r in con.execute(
    "select id,taskname,pattern,shareurl,savepath from tasks where coalesce(enabled,1)=1 order by id")]

cache = {}
for r in con.execute("select full_path,name from drive_account_lsdir_cache"):
    fp = r["full_path"] or ""
    cache.setdefault(fp.rsplit("/", 1)[0], []).append(r["name"])

out = []
for i, t in enumerate(tasks, 1):
    rec = {"id": t["id"], "name": (t["taskname"] or "")[:34], "savepath": t["savepath"], "shareurl": t["shareurl"], "flags": []}
    cnames = cache.get((t["savepath"] or "").rstrip("/"), [])
    ceps = [e for e in (ep_of(n) for n in cnames) if e and e <= 1500]
    rec["cloud_files"] = len(cnames)
    rec["cloud_max"] = max(ceps) if ceps else 0

    _trail = []
    names = collect(t["shareurl"], trail=_trail)
    if names is None:
        time.sleep(1.5)
        r = call("/api/tasks/share/preview", {"shareurl": t["shareurl"]}, TOK)
        if "__err" not in r:
            _trail = []
            names = collect(t["shareurl"], trail=_trail)
        if names is None:
            body = str(r.get("body", ""))
            _is_transient = ("远程服务器操作失败" in body) or ("超出系统限制" in body) or ("9596" in body) or ("timeout" in body.lower())
            if (not _is_transient) and (
                ("200000727" in body) or ("外链不存在" in body) or ("被分享者取消" in body)
                or ("分享已取消" in body) or ("分享已失效" in body) or ("share expired" in body)
            ):
                rec["flags"].append("EXPIRED")
            else:
                rec["flags"].append("PREVIEW_ERR")
            rec["preview"] = body[:120]
            names = []
    rec["src_files"] = len(names)
    seps = [e for e in (ep_of(n) for n in names) if e and e <= 1500]
    rec["src_max"] = max(seps) if seps else 0
    rec["src_style"] = style_of(max(names, key=lambda n: ep_of(n) or 0)) if names else None

    # 标题 vs 分享内剧目录 交叉校验（2026-10-31：bulk 收割会把 A 剧绑到 B 剧的分享上）
    if _trail:
        _dir = " ".join(_trail).lower()
        _toks = [x for x in re.split(r"[\s·、（）()：:/\-\[\]]+", (t["taskname"] or "")) if len(x) >= 2][:3]
        _hit = [k for k in _toks if k.lower() in _dir]
        rec["share_dir"] = " / ".join(_trail)[:60]
        if _toks and not _hit:
            rec["note_title"] = "share_dir 与标题无交集（疑似英文名/合集，需人工看）"

    if names and t["pattern"]:
        try:
            rx = re.compile(t["pattern"])
            hit = [n for n in names if rx.search(n)]
            rec["pattern_hits"] = len(hit)
            hit_eps = [e for e in (ep_of(n) for n in names if rx.search(n)) if e]
            rec["hit_max"] = max(hit_eps) if hit_eps else 0
            # 2026-11-15 修：负向排除型 pattern（^(?!...)）设计上就该让已有集全部不匹配，
            # 「全不命中」不是失效。只有正向筛选型全不命中才是真 DEAD。
            _pstrip = re.sub(r"^\(\?[a-z]+\)", "", (t["pattern"] or "").lstrip())
            _neg = bool(_pstrip) and _pstrip.startswith("^(?!")
            rec["pattern_neg"] = _neg
            if not hit and len(names) > 2 and not _neg:
                if future_episode_rule(rx, names, rec["src_max"], rec["cloud_max"]):
                    rec["next_pattern_verified"] = True
                else:
                    rec["flags"].append("PATTERN_DEAD")
            elif not hit and _neg and rec["src_max"] and rec["cloud_max"] and rec["src_max"] > rec["cloud_max"]:
                rec["flags"].append("GAP")
            elif hit_eps and rec["cloud_max"] and max(hit_eps) > rec["cloud_max"]:
                rec["flags"].append("GAP")
        except Exception as e:
            rec["pattern_hits"] = "BAD"
            rec["flags"].append("PATTERN_INVALID")
    elif rec["src_max"] and rec["cloud_max"] and rec["src_max"] > rec["cloud_max"]:
        rec["flags"].append("GAP")

    q = con.execute("select result_json from task_executions where task_id=? and started_at>=datetime('now','localtime','-3 day') "
                    "order by started_at desc limit 2", (t["id"],)).fetchall()
    zz = 0
    for row in q:
        try:
            c = (json.loads(row[0]).get("counts") or {})
            if c.get("transferred", 0) == 0 and c.get("skipped", 0) == 0:
                zz += 1
        except Exception:
            pass
    rec["recent00"] = zz
    _ph = rec.get("pattern_hits")
    _hm = rec.get("hit_max")
    blinded = bool(t["pattern"]) and rec.get("src_files", 0) > 2 and ((_ph == 0) or (_hm == 0))
    if zz >= 2 and not blinded:
        rec["flags"].append("SILENT")
    if blinded:
        rec["flags"].append("BLINDED(by-design)")

    out.append(rec)
    if i % 20 == 0:
        print("...", i, flush=True)
    time.sleep(0.1)

with open(OUT, "w", encoding="utf-8") as _out_f:
    json.dump({"ts": time.strftime("%F %T"), "total": len(out), "items": out},
              _out_f, ensure_ascii=False, indent=1)
bad = [o for o in out if o["flags"]]
print("TOTAL", len(out), "FLAGGED", len(bad))
for o in sorted(bad, key=lambda x: x["id"]):
    print(o["id"], ",".join(o["flags"]), o["name"], "| cloud", o.get("cloud_files"), "→", o.get("cloud_max"),
          "| src", o.get("src_files"), "→", o.get("src_max"), "| hits", o.get("pattern_hits"), "| hit_max", o.get("hit_max"))
