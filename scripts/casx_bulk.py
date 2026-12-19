#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""CASX 批量扩量 v1 — 电影/电视剧/动漫 海量转存（运行于 NAS）

流程: 候选标题/关键词 → PanSou(139 链接) → preview-batch 验证+fid+尺寸 → 建追剧任务
用法: python3 casx_bulk.py [--phase anime,collections,generic,tv,movies] [--limit N]
      [--target-gb 21000] [--dry]
状态: bulk_state.json   日志: bulk.log   报告: bulk_report.json
"""
import json, os, re, sys, time, urllib.request, urllib.error, urllib.parse, datetime

import html as html_mod

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from lib.ft_preview_cache import cached_preview, cached_preview_batch
from lib.ft_common import (
    atomic_write_json,
    extract_all_139_urls,
    normalize_139_share_url,
    CasxClient as _CasxClient,
    StandbySourceStore as _StandbyStore,
    clean_media_dirname as _clean_dirname,
    edition_key as _edition_key,
    is_4k_source as _is_4k_source,
    qscore as _common_qscore,
)
from lib.ft_env import casx_api_url as _env_casx_api_url, pansou_url as _env_pansou_url

PROJ = os.environ.get("FT_BASE_DIR") or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BASE = _env_casx_api_url()
TOKEN_FILE = os.path.join(PROJ, ".session_token")
PW_FILE = os.path.join(PROJ, ".admin_pw")
STATE_FILE = os.path.join(PROJ, "bulk_state.json")
REPORT_FILE = os.path.join(PROJ, "bulk_report.json")
LOG = os.path.join(PROJ, "bulk.log")
STRM_DIR = os.path.join(PROJ, "strm")
PANSOU = _env_pansou_url() + "/api/search"
_CASX = _CasxClient()
DEFAULT_MEDIA_GUARD_PATTERN = (
    r"(?i)^(?!.*(?:扫码进群|防失联|公众号|在线文档地址|[-_.]temp[.]|_[0-9]{8}_[0-9]{6}))"
    r"(?!.*[-.](?:7z(?:[.][0-9]+)?|rar|zip|apk|exe|epub|pdf|mp3|flac|wav|m4a|aac|txt|nfo|jpe?g|png|webp|url|torrent)$).+"
)

DRY = "--dry" in sys.argv

def arg(name, default):
    if name in sys.argv:
        i = sys.argv.index(name)
        return sys.argv[i + 1] if i + 1 < len(sys.argv) else default
    return default

TARGET_GB = float(arg("--target-gb", "21000"))
LIMIT = int(arg("--limit", "100000"))
PHASES = [p.strip() for p in arg("--phase", "anime,collections,generic,tv,movies").split(",") if p.strip()]

# ---------------- configurable seed lists (loaded from external JSON, never hardcoded) ----------------
def _load_seed_config():
    seed_path = os.environ.get("FT_BULK_SEEDS_FILE", "").strip()
    if seed_path and os.path.isfile(seed_path):
        try:
            with open(seed_path, encoding="utf-8") as _sf:
                data = json.load(_sf)
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    return {}


_SEED_CFG = _load_seed_config()
ANIME_SEEDS = list(_SEED_CFG.get("anime_seeds") or [])
COLLECTIONS = [tuple(x) for x in (_SEED_CFG.get("collections") or []) if isinstance(x, (list, tuple)) and len(x) == 2]
GENERIC_KW = list(_SEED_CFG.get("generic_kw") or ["更新至", "完结", "集全", "4K", "电影", "剧场版"])
TME_CHANNELS = [tuple(x) for x in (_SEED_CFG.get("tme_channels") or []) if isinstance(x, (list, tuple)) and len(x) == 2]
MINER_KW = list(_SEED_CFG.get("miner_kw") or ["4K", "HDR", "WEB-DL", "REMUX", "中字"])
MINE_V4 = list(_SEED_CFG.get("mine_v4") or [])
MINE_V5 = list(_SEED_CFG.get("mine_v5") or ["4K HDR", "UHD", "Remux"])

BLACK = ["有声", "广播剧", "母带", "歌曲", "专辑", "伴奏", "铃声", "课程", "教程", "电子书", "写真", "壁纸", "软件",
         "素材包", "字体", "模板", "【漫画】", "漫画】", "动态漫画", "有声漫画", "动态漫", "小说", "配乐", "OST",
         ".7z", ".rar", "压缩包", "分卷"]

SKIP_ALWAYS = list(_SEED_CFG.get("skip_always") or [])

def log(msg):
    line = f"[{datetime.datetime.now().strftime('%F %T')}] {msg}"
    print(line, flush=True)
    try:
        with open(LOG, "a") as f:
            f.write(line + "\n")
    except Exception:
        pass

# ---------------- http helpers ----------------
TOKEN = ""

def load_token():
    global TOKEN
    TOKEN = _CASX._read_cached()

def login():
    global TOKEN
    TOKEN = _CASX.login()
    return TOKEN

def api(method, path, data=None, timeout=240, retry_login=True):
    return _CASX.request(method, path, data=data, timeout=timeout, _retry=retry_login)

def http_get(url, timeout=40, headers=None):
    r = urllib.request.Request(url)
    r.add_header("User-Agent", "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/126.0")
    for k, v in (headers or {}).items():
        r.add_header(k, v)
    try:
        with urllib.request.urlopen(r, timeout=timeout) as resp:
            return resp.status, resp.read().decode("utf-8", "replace")
    except Exception as e:
        return -1, str(e)[:200]

# ---------------- data helpers ----------------
def pansou_mobile(kw):
    st, body = http_get(PANSOU + "?kw=" + urllib.parse.quote(kw) + "&cloud_types=mobile")
    if st != 200:
        return []
    try:
        d = json.loads(body)
        return ((d.get("data") or {}).get("merged_by_type") or {}).get("mobile") or []
    except Exception:
        return []

SHARE_RE = re.compile(r"(?:yun\.139\.com/shareweb/#/w/i/|caiyun\.139\.com/[mw]/i/?[?]?)([A-Za-z0-9_-]+)")

def share_id(u):
    m = SHARE_RE.search(u or "")
    return m.group(1) if m else (u or "")

def note_bad(note):
    n = note or ""
    if any(b in n for b in BLACK):
        return True
    try:
        from lib.ft_content_filter import is_blocked_content as _bulk_is_blocked
        if _bulk_is_blocked(title=n, note=n):
            return True
    except Exception:
        pass
    return False

def link_score(l):
    n = l.get("note") or ""
    s = 0.0
    if re.search(r"(全\s*\d+\s*集|集全|全集|完结|全季)", n): s += 5
    if "4K" in n or "2160" in n or "臻彩" in n: s += 3
    if "高码" in n or "REMUX" in n or "BluRay" in n or "蓝光" in n: s += 2
    m = re.search(r"更新至\s*第?\s*(\d+)\s*集", n)
    if m: s += min(4.0, int(m.group(1)) / 50.0)
    if re.search(r"〔|【|\[", n) and re.search(r"\d+(\.\d+)?\s*(GB|G|TB|T)", n): s += 1  # 带尺寸标注
    dt = l.get("datetime") or ""
    l["_score"] = s
    return (s, dt)

def resolve_batch(urls):
    """urls -> {url: result}. 分批, 逐级降级。"""
    out = {}
    todo = list(urls)
    while todo:
        chunk = todo[:12]
        todo = todo[12:]
        st, resp = cached_preview_batch(_CASX, chunk, ttl=2700, timeout=180)
        ok_map = {}
        if st == 200 and isinstance(resp, dict):
            for it in (resp.get("items") or []):
                u = it.get("shareurl") or ""
                mp = it.get("media_profile") or {}
                ok_map[u] = {"ok": it.get("ok"), "videos": mp.get("video_count"),
                             "eps": mp.get("episode_count"),
                             "total": mp.get("total_size") or mp.get("max_file_size"),
                             "maxf": mp.get("max_file_size"),
                             "fid": it.get("resolved_pdir_fid")}
            for u in chunk:
                if u in ok_map:
                    out[u] = ok_map[u]
                else:
                    # 单条重试
                    st2, r2 = cached_preview_batch(_CASX, [u], ttl=2700, timeout=90)
                    if st2 == 200 and isinstance(r2, dict) and r2.get("items"):
                        it = r2["items"][0]
                        mp = it.get("media_profile") or {}
                        out[u] = {"ok": it.get("ok"), "videos": mp.get("video_count"),
                                  "eps": mp.get("episode_count"),
                                  "total": mp.get("total_size") or mp.get("max_file_size"),
                                  "maxf": mp.get("max_file_size"), "fid": it.get("resolved_pdir_fid")}
                    else:
                        out[u] = None
        else:
            for u in chunk:
                st2, r2 = cached_preview_batch(_CASX, [u], ttl=2700, timeout=90)
                if st2 == 200 and isinstance(r2, dict) and r2.get("items"):
                    it = r2["items"][0]
                    mp = it.get("media_profile") or {}
                    out[u] = {"ok": it.get("ok"), "videos": mp.get("video_count"),
                              "eps": mp.get("episode_count"),
                              "total": mp.get("total_size") or mp.get("max_file_size"),
                              "maxf": mp.get("max_file_size"), "fid": it.get("resolved_pdir_fid")}
                else:
                    out[u] = None
        time.sleep(0.25)
    return out

def build_task_url(u, fid):
    if not fid or fid in ("0", "root"):
        return u
    sep = "&" if ("?" in u) else "?"
    return f"{u}{sep}fid={fid}"

# ---------------- name utils ----------------
def clean_name(s, from_note=False):
    s = (s or "").replace("\u200e", "").replace("\u200f", "").strip()
    s = re.sub(r"https?://\S+", "", s)
    if from_note:
        s = re.sub(r"[〔\[【(]\s*\d+(\.\d+)?\s*[GgTt][Bb]?\s*[〕\]】)]", "", s)
        for _ in range(3):
            s2 = re.sub(r"^(?:[\s🗄📺🎬🎞️•·\-–—]+|\[[^\]]{1,10}\]\s*)", "", s)
            if s2 == s: break
            s = s2
        s = re.sub(r"\s*(点映礼|臻彩10bit|10bit)\s*", " ", s)
    s = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", s)
    s = re.sub(r"\s+", " ", s).strip(" ._-")
    return s[:80]

def norm(s):
    s2 = (s or "").lower()
    for ch in " 　\u200e\u200f（）()【】[]{}<>《》\"'·・.。!！?？,，:：;；-—_~/\\'\"|":
        s2 = s2.replace(ch, "")
    return s2

# ---------------- douban ----------------
def douban_search_subjects(typ, tag, limit=100):
    st, body = http_get(f"https://movie.douban.com/j/search_subjects?type={typ}&tag={urllib.parse.quote(tag)}&page_limit={limit}&page_start=0")
    if st != 200:
        return []
    try:
        return [s.get("title", "").strip() for s in json.loads(body).get("subjects", [])]
    except Exception:
        return []

def douban_new_search(tags, sort="U", rng=None, pages=3):
    out = []
    for p in range(pages):
        u = f"https://movie.douban.com/j/new_search_subjects?sort={sort}&tags={urllib.parse.quote(tags)}&start={p*20}&range=0,10"
        if rng:
            u = u.replace("range=0,10", f"range={rng}")
        st, body = http_get(u)
        if st != 200:
            break
        try:
            data = json.loads(body).get("data", [])
        except Exception:
            break
        if not data:
            break
        out += [d.get("title", "").strip() for d in data]
        if len(data) < 20:
            break
    return out

# ---------------- state ----------------
def load_state():
    if os.path.exists(STATE_FILE):
        try:
            return json.load(open(STATE_FILE))
        except Exception:
            pass
    return {"planned_bytes": 0, "created": 0, "processed": {}, "updated": None}

def save_state(st):
    st["updated"] = datetime.datetime.now().isoformat()
    # main and TG hold the same project transaction lease before reading state.
    atomic_write_json(STATE_FILE, st)

def build_known(state=None):
    known = set()
    for s in SKIP_ALWAYS:
        ek = _edition_key(s)
        if ek:
            known.add(ek)
    st, tasks = api("GET", "/tasks")
    if isinstance(tasks, list):
        for t in tasks:
            for raw in (t.get("taskname"), (t.get("savepath") or "").rsplit("/", 1)[-1]):
                ek = _edition_key(raw)
                if ek:
                    known.add(ek)
    if state:
        for k, e in (state.get("processed") or {}).items():
            if e.get("status") in ("created", "dup_skip"):
                ek = _edition_key(e.get("name") or k)
                if ek:
                    known.add(ek)
    try:
        for section in os.listdir(STRM_DIR):
            sec = os.path.join(STRM_DIR, section)
            if not os.path.isdir(sec):
                continue
            for d in os.listdir(sec):
                ek = _edition_key(d)
                if ek:
                    known.add(ek)
    except Exception:
        pass
    return known


def build_used_sids(state=None):
    """已用分享ID：来自现有任务 + 状态记录。"""
    used = set()
    st, tasks = api("GET", "/tasks")
    if isinstance(tasks, list):
        for t in tasks:
            for u in [t.get("shareurl")] + [
                (x.get("url") if isinstance(x, dict) else x) for x in (t.get("shareurls") or [])
            ]:
                sid = share_id(u or "")
                if sid:
                    used.add(sid)
    if state:
        for e in (state.get("processed") or {}).values():
            sid = share_id(e.get("url") or "")
            if sid:
                used.add(sid)
    return used

def is_known(name, known):
    """精确按 edition_key 防重（修复 >=3 字子串包含误杀剧场版/续季的 Bug）。"""
    ek = _edition_key(name)
    if not ek:
        return True
    return ek in known

# ---------------- queue builders ----------------
def build_queue(state, known):
    q = []

    def push(title, cat, src):
        t = (title or "").strip()
        if not t or len(t) < 2:
            return
        if is_known(t, known):
            return
        q.append({"title": t, "cat": cat, "src": src})

    if "anime" in PHASES:
        for n in ANIME_SEEDS:
            push(n, "anime", "seed")
        for t in douban_search_subjects("tv", "日本动画", 100):
            push(t, "anime", "douban_jp")
        for t in douban_new_search("动画", "U", pages=3):
            push(t, "anime", "douban_anim")
    if "collections" in PHASES:
        for cat, kws in COLLECTIONS:
            for k in kws:
                push(k, cat, "coll")
    if "generic" in PHASES:
        for k in GENERIC_KW:
            push(k, "auto", "generic")
    if "tv" in PHASES:
        for tag, lim in [("热门", 100), ("国产剧", 60), ("美剧", 60), ("英剧", 60), ("日剧", 60), ("韩剧", 60), ("港剧", 60)]:
            for t in douban_search_subjects("tv", tag, lim):
                push(t, "tv", "douban_tv")
        for t in douban_new_search("电视剧", "U", pages=5):
            push(t, "tv", "douban_tv_new")
    if "movies" in PHASES:
        for t in douban_new_search("电影", "U", pages=14):
            push(t, "movie", "douban_mv_hot")
        for t in douban_new_search("电影", "S", rng="9,10", pages=6):
            push(t, "movie", "douban_mv_top")
        for t in douban_new_search("电影", "S", rng="8,10", pages=6):
            push(t, "movie", "douban_mv_top")
        for t in douban_new_search("电影", "S", rng="7,10", pages=4):
            push(t, "movie", "douban_mv_top")
        for tag in ["华语", "欧美", "韩国", "日本"]:
            for t in douban_new_search(tag, "U", pages=3):
                push(t, "movie", "douban_mv_region")
        for tag in ["动作", "喜剧", "爱情", "科幻", "悬疑", "犯罪", "战争", "恐怖", "奇幻", "冒险",
                    "历史", "传记", "家庭", "儿童", "灾难", "歌舞", "武侠", "西部", "运动", "音乐"]:
            for t in douban_new_search(tag, "U", pages=2):
                push(t, "movie", "douban_mv_genre")

    # 去重（队列内）
    seen, out = set(), []
    for it in q:
        n = norm(it["title"])
        if n in seen:
            continue
        seen.add(n)
        out.append(it)
    return out

# ---------------- accept rules ----------------
def accept(item, best):
    cat = item["cat"]
    if cat == "movies":
        cat = "movie"
    v = best.get("videos") or 0
    t = best.get("total") or 0
    g = t / 1024**3
    # 合集/泛搜 模式：电影至少 5GB，其它走分类规则
    if item["src"] in ("coll", "generic"):
        if cat == "movie":
            return v >= 1 and g >= 5
        if cat == "anime":
            return (v >= 5 and g >= 6) or v >= 30
        if cat == "tv":
            return (v >= 4 and g >= 5) or v >= 20
    if cat == "anime":
        return (v >= 5 and g >= 6) or v >= 40 or (v >= 1 and g >= 12)
    if cat == "tv":
        return (v >= 4 and g >= 5) or v >= 20 or (v >= 2 and g >= 10)
    if cat == "movie":
        return v >= 1 and g >= 2.5
    if cat == "auto":
        return (v >= 1 and g >= 25) or v >= 60
    return False

def run_mine(state, known, used_sids):
    """矿工：对关键词做全链接收割（每词解析全部新链接）。"""
    created = 0
    if "minev4" in PHASES:
        kws = MINE_V4
    elif "minev5" in PHASES:
        kws = MINE_V5
    else:
        kws = MINER_KW
    log("===== mine 阶段开始 (%d kw) =====" % len(kws))
    for kw in kws:
        plan_gb = state["planned_bytes"] / 1024**3
        if plan_gb >= TARGET_GB:
            log(f"已达目标 {plan_gb:.0f}GB，mine 停止")
            break
        mob = pansou_mobile(kw)
        cand = []
        seen = set()
        for l in mob:
            u = l.get("url") or ""
            if "139.com" not in u:
                continue
            u = normalize_139_share_url(u, l.get("note", "")); l["url"] = u
            if note_bad(l.get("note")):
                continue
            sid = share_id(u)
            if sid in used_sids or sid in seen:
                continue
            seen.add(sid)
            cand.append(l)
        cand = cand[:36]
        if not cand:
            log(f"[mine] {kw}: 0 新链接")
            continue
        res = resolve_batch([l["url"] for l in cand])
        got = 0
        for l in cand:
            r = res.get(l["url"])
            if not r or not r.get("ok") or not (r.get("videos") or 0):
                continue
            v = r.get("videos") or 0
            g = (r.get("total") or 0) / 1024**3
            note = l.get("note") or ""
            name = clean_name(note, from_note=True)
            if not name or len(name) < 2:
                continue
            if re.search(r"动漫|动画|国漫|日漫|剧场版|新番|OVA|动漫剧", name):
                cat = "anime"
            elif re.search(r"电影|影片", name) and not re.search(r"电视剧|剧集", name):
                cat = "movie"
            else:
                cat = "tv"
            if cat == "anime":
                ok = (v >= 4 and g >= 6) or v >= 30
            elif cat == "tv":
                ok = (v >= 3 and g >= 5) or v >= 15
            else:
                ok = v >= 1 and g >= 4
            if not ok:
                continue
            if is_known(name, known):
                continue
            root = {"anime": "/家庭影院/动漫", "tv": "/家庭影院/电视剧", "movie": "/家庭影院/电影"}[cat]
            savepath = f"{root}/{name}"
            url = build_task_url(l["url"], r.get("fid"))
            if DRY:
                log(f"[mine-dry] {cat:6s} {name} v={v} {g:.1f}GB")
                state.setdefault("dry_plan", []).append({"name": name, "gb": round(g, 1)})
                continue
            payload = {
                "taskname": name, "shareurl": url, "shareurls": [url],
                "savepath": savepath, "pattern": DEFAULT_MEDIA_GUARD_PATTERN, "replace": None,
                "account_choice": "__AUTO__", "task_type": "drama",
                "enabled": True, "skip_transferred_history": "follow", "ignore_extension": True,
                "sort_index": 1, "runweek_mode": "manual", "runweek": [],
            }
            # R2_BULK_ALL_PATHS_GUARDED: fail-closed identity gate + strict created_task_id
            try:
                from lib.ft_llm_gate import verify_candidate as _m_verify
                _mg = _m_verify(name, share_url=url, share_note=note, files=[], cat={"anime":"动漫","tv":"电视剧","movie":"电影"}.get(cat, "电影"), use_llm=True)
                if not isinstance(_mg, dict) or _mg.get("match") is not True:
                    log(f"[Gate-mine] 拦截 {name}: {_mg.get('reason')}")
                    continue
            except Exception as _mexc:
                log(f"[Gate-mine] dependency_error={type(_mexc).__name__}; 暂缓建单 {name}")
                continue
            st, resp = api("POST", "/tasks", payload)
            from lib.ft_clients import created_task_id as _created_tid_m
            _new_tid_m = _created_tid_m(resp) if st == 200 else None
            if st == 200 and _new_tid_m is not None:
                created += 1
                got += 1
                used_sids.add(share_id(l["url"]))
                if _edition_key(name):
                    known.add(_edition_key(name))
                state["created"] = state.get("created", 0) + 1
                state["planned_bytes"] = state.get("planned_bytes", 0) + (r.get("total") or 0)
                state["processed"][norm(name) or name] = {"name": name, "cat": cat, "src": "mine",
                                                          "status": "created", "url": l["url"],
                                                          "videos": v, "total": r.get("total"),
                                                          "note": note, "ts": datetime.datetime.now().isoformat()}
                tot = state["planned_bytes"] / 1024**3
                log(f"[ok ] +{g:6.1f}GB {cat:6s} {name} | v={v} | mine:{kw} | 累计计划 {tot:.0f}GB / {TARGET_GB}GB")
        if got:
            save_state(state)
        log(f"[mine] {kw}: 新增 {got} / 候选 {len(cand)}")
        time.sleep(0.3)
    save_state(state)
    log(f"===== mine 阶段完成: 新建 {created} 个 =====")
    return created


def tme_fetch(ch, before=None):
    url = f"https://t.me/s/{ch}"
    if before:
        url += f"?before={before}"
    st, body = http_get(url, timeout=40)
    return body if st == 200 else ""


def tme_posts(htm, ch):
    """解析页内消息 → [(msgid, text, [urls])]"""
    out = []
    marks = [(m.start(), int(m.group(1))) for m in re.finditer(r'data-post="' + re.escape(ch) + r'/(\d+)"', htm, re.I)]
    if not marks:
        return out
    for i, (pos, mid) in enumerate(marks):
        end = marks[i + 1][0] if i + 1 < len(marks) else len(htm)
        seg = htm[pos:end]
        text = ""
        ti = seg.find('tgme_widget_message_text')
        if ti != -1:
            gt = seg.find('>', ti)
            if gt == -1:
                gt = ti
            rest = seg[gt + 1:]
            cut = len(rest)
            for marker in ['tgme_widget_message_footer', 'tgme_widget_message_bubble']:
                mi = rest.find(marker, 60)
                if mi != -1:
                    cut = min(cut, mi)
            t = rest[:cut]
            t = re.sub(r'<br\s*/?>', '\n', t)
            t = re.sub(r'<[^>]+>', '', t)
            t = html_mod.unescape(t)
            text = t.strip()
        urls = extract_all_139_urls(seg)
        seen, uu = set(), []
        for u in urls:
            if u not in seen:
                seen.add(u)
                uu.append(u)
        if uu:
            out.append((mid, text, uu))
    return out


def _make_from_resolved(note, u, r, state, known, used_sids, tag):
    """通用建任务（tme/mine/tglistener 共用），成功返回新建 task_id (int > 0)，否则返回 0。"""
    v = r.get("videos") or 0
    g = (r.get("total") or 0) / 1024**3
    raw_text = (note or "") + " " + clean_name(note or u, from_note=True)
    name = _clean_dirname(note or u) or clean_name(note or u, from_note=True)
    if not name or len(name) < 2:
        return 0
    has_ep_signal = bool(re.search(r"更新至|更至|首更|连载|集全|全集|全\s*\d+\s*集|第\s*\d+\s*[集话]|S\d{1,2}E\d{1,3}", raw_text, re.I))
    if re.search(r"动漫|动画|国漫|日漫|新番|OVA|动漫剧", raw_text):
        cat = "anime"
    elif (re.search(r"电影|影片", raw_text) and not re.search(r"电视剧|剧集", raw_text)) or (v == 1 and not has_ep_signal):
        cat = "movie"
    elif "剧场版" in raw_text:
        cat = "anime" if v > 1 else "movie"
    else:
        cat = "tv"
    if cat == "anime":
        ok = (v >= 4 and g >= 6) or v >= 30 or (v == 1 and g >= 3.5 and "剧场版" in raw_text)
    elif cat == "tv":
        ok = (v >= 3 and g >= 5) or v >= 15
    else:
        ok = v >= 1 and g >= 2.8
    _sid0 = share_id(u)
    if not ok or is_known(name, known) or (_sid0 and _sid0 in used_sids):
        return 0
    _pending_tk = None
    root = {"anime": "/家庭影院/动漫", "tv": "/家庭影院/电视剧", "movie": "/家庭影院/电影"}[cat]
    url = build_task_url(u, r.get("fid"))
    _metadata_blocked = False
    # 固化网易爆米花标准目录名（片名 (年份) {tmdb-xxxx}）+ 轻量名实核验防错片/有声书
    try:
        from lib.ft_common import TMDBHelper as _BulkTMDB, format_filmly_dirname as _fmt_filmly
        from lib.ft_llm_gate import verify_candidate as _bulk_verify
        _t_helper = _BulkTMDB()
        # Keep source year/version hints that directory cleaning deliberately removes.
        _meta = _t_helper.lookup(note or name, prefer_type=("movie" if cat == "movie" else "tv"))
        _t_helper.save()
        _review = getattr(_t_helper, "last_review", None)
        if _review:
            _metadata_blocked = True
            from lib.ft_metadata_guard import record_metadata_review
            record_metadata_review(PROJ, note or name, _review["reasons"], _review.get("candidates") or [], context="bulk-intake")
            log(f"[Metadata-Review] {tag} 暂缓入库 {name}: {','.join(_review['reasons'])}")
            return 0
        from lib.ft_common import is_blocked_variety_or_doc as _is_var_doc
        if _is_var_doc(_meta):
            log(f"[TMDB-Genre 拦截] {tag} 跳过纪录片/综艺 {name} (genres={_meta.get('genre_ids')})")
            return 0
        from lib.ft_content_filter import evaluate_content as _bulk_eval_cf
        _cf_blk, _cf_rsn = _bulk_eval_cf(title=name, note=note or name, meta=_meta, media_type=("movie" if cat == "movie" else "tv"))
        if _cf_blk:
            log(f"[Content-Filter 拦截] {tag} 跳过非正片/黑名单 {name} ({_cf_rsn})")
            return 0
        from lib.ft_content_filter import evaluate_content as _bulk_eval_cf
        _cf_blk, _cf_rsn = _bulk_eval_cf(title=name, note=note or name, meta=_meta, media_type=("movie" if cat == "movie" else "tv"))
        if _cf_blk:
            log(f"[Content-Filter 拦截] {tag} 跳过非正片/黑名单 {name} ({_cf_rsn})")
            return 0
        _yr = _meta.get("year") if _meta else None
        _tid_m = _meta.get("tmdb_id") if _meta else None
        if _tid_m:
            from lib.ft_common import (
                DB_PATH as _BULK_DB,
                STRM_DIR as _BULK_STRM,
                StandbySourceStore as _BulkStandby,
                build_known_tmdb_keys as _build_tmdb_keys,
                tmdb_dedup_key as _tmdb_dk,
            )
            _tk = _tmdb_dk(_tid_m, media_type=cat, raw_title=raw_text)
            if _tk:
                _lib_tmdb = _build_tmdb_keys(strm_dir=_BULK_STRM, db_path=_BULK_DB)
                if _tk in known or _tk in _lib_tmdb:
                    _hit = _lib_tmdb.get(_tk) or _tk
                    log(f"[TMDB-Dedup 拦截] {tag} 跳过异名/异体字重复 {name} ({_tk} 已在库: {_hit})，转存热备池")
                    try:
                        _sb = _BulkStandby()
                        _sb.record(name, url, videos=v, total_bytes=r.get("total") or 0, note=note or name)
                        _sb.save()
                    except Exception:
                        pass
                    known.add(_tk)
                    return 0
                _pending_tk = _tk
        _pvf = []
        if cat == "movie":
            _st_p, _pv = cached_preview(_CASX, url, ttl=2700, timeout=60)
            _pvf = [x for x in ((_pv.get("items") if (_st_p == 200 and isinstance(_pv, dict)) else []) or []) if not (x.get("is_dir") or x.get("dir"))]
        # QA-C10R-R01: Enforce identity gate across ALL categories (movie, tv, anime), fail-closed on denial/malformed/exception
        _cat_zh = {"movie": "电影", "tv": "电视剧", "anime": "动漫"}.get(cat, "电影")
        _g = _bulk_verify(name, share_url=url, share_note=note, files=_pvf, year=_yr, cat=_cat_zh, tmdb_id=_tid_m, use_llm=True)
        if not isinstance(_g, dict) or _g.get("match") is not True:
            log(f"[LLM-Gate 拦截] {tag} 跳过疑似错片/有声书 ({_cat_zh}) {name}: {_g.get('reason') if isinstance(_g, dict) else 'invalid_gate_result'}")
            return 0
        if root == "/家庭影院/电视剧" and isinstance(_meta, dict) and 16 in {int(g) for g in (_meta.get("genre_ids") or []) if str(g).isdigit()}:
            root = "/家庭影院/动漫"
        name = _fmt_filmly(name, year=_yr, tmdb_id=_tid_m) or name
    except Exception as exc:
        log(f"[Gate] {tag} dependency_error={type(exc).__name__}; 暂缓入库 {name}")
        return 0
    _task_pat, _task_rep = DEFAULT_MEDIA_GUARD_PATTERN, None
    if cat == "movie" and _pvf:
        try:
            from ft_filmly_normalizer import derive_initial_movie_rename as _derive_mv
            _pm, _rm = _derive_mv(name, sample_files=_pvf)
            if _pm and _rm:
                _task_pat, _task_rep = _pm, _rm
        except Exception:
            pass
    payload = {
        "taskname": name, "shareurl": url, "shareurls": [url],
        "savepath": f"{root}/{name}",
        "pattern": _task_pat, "replace": _task_rep,
        "account_choice": "__AUTO__", "task_type": "drama",
        "enabled": True, "skip_transferred_history": "follow", "ignore_extension": True,
        "sort_index": 1, "runweek_mode": "manual", "runweek": [],
    }
    if DRY:
        log(f"[{tag}-dry] {cat:6s} {name} v={v} {g:.1f}GB")
        return 0
    st, resp = api("POST", "/tasks", payload)
    if st != 200:
        log(f"[ERR] {tag} 建任务失败 {name}: {st} {str(resp)[:120]}")
        return 0
    from lib.ft_clients import created_task_id as _created_tid
    new_tid = _created_tid(resp)
    if new_tid is None:
        log(f"[ERR] {tag} create_unknown (missing/invalid task id) {name}; aborting bookkeeping")
        return 0
    used_sids.add(share_id(u))
    ek = _edition_key(name)
    if ek:
        known.add(ek)
    if _pending_tk:
        known.add(_pending_tk)
    state["created"] = state.get("created", 0) + 1
    state["planned_bytes"] = state.get("planned_bytes", 0) + (r.get("total") or 0)
    state["processed"][norm(name) or name] = {"name": name, "cat": cat, "src": tag,
                                              "status": "created", "url": u, "task_id": new_tid,
                                              "videos": v, "total": r.get("total"),
                                              "note": note, "ts": datetime.datetime.now().isoformat()}
    tot = state["planned_bytes"] / 1024**3
    log(f"[ok ] +{g:6.1f}GB {cat:6s} {name} (#{new_tid}) | v={v} | {tag} | 累计计划 {tot:.0f}GB / {TARGET_GB}GB")
    return new_tid


def run_tme(state, known, used_sids):
    """t.me 频道历史挖掘（翻页抓 139 链接）。"""
    created = 0
    seen_sids = set()
    log("===== tme 阶段开始 =====")
    for ch, max_pages in TME_CHANNELS:
        if state["planned_bytes"] / 1024**3 >= TARGET_GB:
            break
        before = None
        empty_streak = 0
        pages = 0
        batch = []
        ch_created = 0
        while pages < max_pages:
            htm = tme_fetch(ch, before)
            if not htm:
                log(f"[tme:{ch}] 抓页失败，跳过")
                break
            posts = tme_posts(htm, ch)
            if not posts:
                log(f"[tme:{ch}] 无消息，结束")
                break
            ids = [p[0] for p in posts]
            next_before = min(ids)
            new_links = 0
            for mid, text, urls in posts:
                for u in urls:
                    sid = share_id(u)
                    if sid in used_sids or sid in seen_sids:
                        continue
                    seen_sids.add(sid)
                    first_line = next((ln.strip() for ln in (text or "").splitlines() if ln.strip()), "")
                    batch.append((first_line, u))
                    new_links += 1
            empty_streak = empty_streak + 1 if new_links == 0 else 0
            pages += 1
            before = next_before
            if pages % 5 == 0 or new_links:
                log(f"[tme:{ch}] page{pages} msg<{before} new={new_links} 待解析={len(batch)}")
            if len(batch) >= 36:
                ch_created += _tme_flush(batch, state, known, used_sids)
                batch = []
                if state["planned_bytes"] / 1024**3 >= TARGET_GB:
                    break
            if empty_streak >= 8:
                log(f"[tme:{ch}] 连续 {empty_streak} 页无新链接，停止该频道")
                break
            time.sleep(0.6)
        if batch and state["planned_bytes"] / 1024**3 < TARGET_GB:
            ch_created += _tme_flush(batch, state, known, used_sids)
        created += ch_created
        save_state(state)
        log(f"[tme:{ch}] 完成 pages={pages} 本频道新建={ch_created}")
    log(f"===== tme 阶段完成: 新建 {created} 个 =====")
    return created


def _tme_flush(batch, state, known, used_sids):
    if not batch:
        return 0
    created = 0
    res = resolve_batch([u for _, u in batch])
    for note, u in batch:
        r = res.get(u)
        if not r or not r.get("ok") or not (r.get("videos") or 0):
            continue
        created += (1 if _make_from_resolved(note, u, r, state, known, used_sids, "tme") else 0)
    save_state(state)
    return created


# ---------------- main ----------------
from lib.ft_safety import serialized_main

@serialized_main
def main():
    load_token()
    if not TOKEN:
        login()
    st_check = api("GET", "/auth/me")
    if st_check[0] != 200:
        login()

    state = load_state()
    known = build_known(state)
    used_sids = build_used_sids(state)
    log(f"===== bulk 启动 dry={DRY} phases={PHASES} limit={LIMIT} target={TARGET_GB}GB 已知条目={len(known)} 已用分享={len(used_sids)} =====")

    queue = build_queue(state, known)
    log(f"队列: {len(queue)} 项")

    if "mine" in PHASES or "minev4" in PHASES or "minev5" in PHASES:
        run_mine(state, known, used_sids)
        state = load_state()
        known = build_known(state)

    if "tme" in PHASES:
        run_tme(state, known, used_sids)
        state = load_state()
        known = build_known(state)

    created = 0
    done = 0
    consecutive_err = 0
    phase_stat = {}
    start_planned = state.get("planned_bytes", 0)

    for item in queue:
        if done >= LIMIT:
            log("达到本次 limit，停止")
            break
        plan_gb = state["planned_bytes"] / 1024**3
        if plan_gb >= TARGET_GB:
            log(f"已达目标 {plan_gb:.0f}GB >= {TARGET_GB}GB，停止")
            break
        done += 1
        title, cat, src = item["title"], item["cat"], item["src"]

        try:
            mob = pansou_mobile(title)
        except Exception as e:
            log(f"! search 异常 [{title}]: {str(e)[:120]}")
            continue
        links = []
        seen_ids = set()
        for l in mob:
            u = l.get("url") or ""
            if "139.com" not in u:
                continue
            u = normalize_139_share_url(u, l.get("note", "")); l["url"] = u
            if note_bad(l.get("note")):
                continue
            sid = share_id(u)
            if sid in seen_ids:
                continue
            seen_ids.add(sid)
            links.append(l)
        if not links:
            state["processed"][norm(title) or title] = {"name": title, "cat": cat, "src": src, "status": "notfound",
                                                        "ts": datetime.datetime.now().isoformat()}
            log(f"[nf ] {cat:6s} {title}  (无139链接)")
            if done % 20 == 0:
                save_state(state)
            continue

        links.sort(key=link_score, reverse=True)
        links = links[:(6 if cat in ("anime", "tv") else 4)]
        links = [l for l in links if share_id(l["url"]) not in used_sids]
        if not links:
            state["processed"][norm(title) or title] = {"name": title, "cat": cat, "src": src, "status": "dup_skip",
                                                        "ts": datetime.datetime.now().isoformat()}
            log(f"[dup] {cat:6s} {title}  (链接已用过)")
            if done % 20 == 0:
                save_state(state)
            continue
        res = resolve_batch([l["url"] for l in links])
        cands = []
        for l in links:
            r = res.get(l["url"])
            if not r or not r.get("ok") or not (r.get("videos") or 0):
                continue
            if share_id(l["url"]) in used_sids:
                continue
            cands.append((r, l))
        if not cands:
            state["processed"][norm(title) or title] = {"name": title, "cat": cat, "src": src, "status": "resolve_fail",
                                                        "ts": datetime.datetime.now().isoformat()}
            log(f"[rf ] {cat:6s} {title}  解析或视频为空")
            if done % 20 == 0:
                save_state(state)
            continue
        def _cand_key(pair):
            rv, lv = pair
            eps = int(rv.get("eps") or rv.get("videos") or 0)
            tot = int(rv.get("total") or 0)
            note_s = lv.get("note") or ""
            is_mv = (cat in ("movie", "movies"))
            avg_b = tot / max(1, 1 if is_mv else eps)
            has4k = 1 if _is_4k_source(note_s, avg_b, is_series=(not is_mv)) else 0
            ep_band = 1 if is_mv else (eps // 2)
            return (ep_band, has4k, _common_qscore(note_s, avg_b), eps, tot)

        cands.sort(key=_cand_key, reverse=True)
        best, bl = cands[0]
        # 备胎链入池
        try:
            _sb = _StandbyStore()
            for _rv, _lv in cands[1:5]:
                _sb.record(title, build_task_url(_lv["url"], _rv.get("fid")), videos=_rv.get("videos") or 0, total_bytes=_rv.get("total") or 0, note=_lv.get("note") or "")
            _sb.save()
        except Exception:
            pass
        if not accept(item, best):
            state["processed"][norm(title) or title] = {"name": title, "cat": cat, "src": src, "status": "too_small",
                                                        "videos": best.get("videos"), "total": best.get("total"),
                                                        "ts": datetime.datetime.now().isoformat()}
            log(f"[sm ] {cat:6s} {title}  v={best.get('videos')} g={round((best.get('total') or 0)/1024**3,1)} 不达标")
            if done % 20 == 0:
                save_state(state)
            continue

        # name & savepath
        if item["src"] in ("coll", "generic"):
            name = _clean_dirname(bl.get("note") or title) or clean_name(bl.get("note") or title, from_note=True) or clean_name(title)
        else:
            name = _clean_dirname(title) or clean_name(title)
        root = {"anime": "/家庭影院/动漫", "tv": "/家庭影院/电视剧", "movie": "/家庭影院/电影", "movies": "/家庭影院/电影", "auto": None}[cat]
        if root is None:
            # auto: 根据 note + 视频数决定
            n = (bl.get("note") or "") + name
            if re.search(r"动漫|动画|漫\b|国漫|日漫", n):
                root = "/家庭影院/动漫"
            elif (best.get("videos") or 0) > 1 and re.search(r"剧|集", n) and not re.search(r"电影", n):
                root = "/家庭影院/电视剧"
            else:
                root = "/家庭影院/电影"
        savepath = f"{root}/{name}"

        if is_known(name, known):
            state["processed"][norm(name) or name] = {"name": name, "cat": cat, "src": src, "status": "dup_skip",
                                                      "ts": datetime.datetime.now().isoformat()}
            log(f"[dup] {cat:6s} {name}  (名称已存在)")
            continue

        url = build_task_url(bl["url"], best.get("fid"))
        payload = {
            "taskname": name,
            "shareurl": url,
            "shareurls": [url],
            "savepath": savepath,
            "pattern": DEFAULT_MEDIA_GUARD_PATTERN,
            "replace": None,
            "account_choice": "__AUTO__",
            "task_type": "drama",
            "enabled": True,
            "skip_transferred_history": "follow",
            "ignore_extension": True,
            "sort_index": 1,
            "runweek_mode": "manual",
            "runweek": [],
        }
        g = (best.get("total") or 0) / 1024**3
        if DRY:
            log(f"[dry] {cat:6s} {name} | v={best.get('videos')} {g:.1f}GB | {str(bl.get('note'))[:80]}")
            state.setdefault("dry_plan", []).append({"name": name, "gb": round(g, 1)})
            continue
        try:
            from lib.ft_llm_gate import verify_candidate as _main_verify
            _mg2 = _main_verify(name, share_url=payload["shareurl"], share_note=str(bl.get("note") or ""), files=[], cat={"anime":"动漫","tv":"电视剧","movie":"电影"}.get(cat, "电影"), use_llm=True)
            if not isinstance(_mg2, dict) or _mg2.get("match") is not True:
                log(f"[Gate-main] 拦截 {name}: {_mg2.get('reason')}")
                continue
        except Exception as _mexc2:
            log(f"[Gate-main] dependency_error={type(_mexc2).__name__}; 暂缓建单 {name}")
            continue
        st, resp = api("POST", "/tasks", payload)
        from lib.ft_clients import created_task_id as _created_tid_main
        _new_tid_main = _created_tid_main(resp) if st == 200 else None
        if st == 200 and _new_tid_main is not None:
            created += 1
            used_sids.add(share_id(bl["url"]))
            state["created"] = state.get("created", 0) + 1
            state["planned_bytes"] = state.get("planned_bytes", 0) + (best.get("total") or 0)
            state["processed"][norm(name) or name] = {"name": name, "cat": cat, "src": src, "status": "created",
                                                      "url": bl["url"], "videos": best.get("videos"),
                                                      "total": best.get("total"), "note": bl.get("note"),
                                                      "ts": datetime.datetime.now().isoformat()}
            if _edition_key(name):
                known.add(_edition_key(name))
            phase_stat[cat] = phase_stat.get(cat, 0) + 1
            tot = state["planned_bytes"] / 1024**3
            log(f"[ok ] +{g:6.1f}GB {cat:6s} {name} | v={best.get('videos')} | 累计计划 {tot:.0f}GB / {TARGET_GB}GB")
            consecutive_err = 0
        else:
            consecutive_err += 1
            log(f"[ERR] 建任务失败 {name}: {st} {str(resp)[:150]}")
            if consecutive_err >= 15:
                log("连续错误过多，保存并退出")
                save_state(state)
                return 1
            continue
        if done % 10 == 0:
            save_state(state)
    save_state(state)
    total_gb = state["planned_bytes"] / 1024**3
    added_gb = (state["planned_bytes"] - start_planned) / 1024**3
    log(f"===== 完成: 新建 {created} 个任务, 本次新增计划 {added_gb:.0f}GB, 累计计划 {total_gb:.0f}GB =====")
    report = {"when": datetime.datetime.now().isoformat(), "created": created, "planned_gb": round(total_gb, 1),
              "added_gb": round(added_gb, 1), "by_cat": phase_stat, "dry": DRY}
    json.dump(report, open(REPORT_FILE, "w"), ensure_ascii=False, indent=1)
    return 0

if __name__ == "__main__":
    sys.exit(main())
