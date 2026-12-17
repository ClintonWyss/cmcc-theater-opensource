#!/usr/bin/env python3
# [DEPRECATED BY POLICY: ld_listener_enabled=false; retained read-only for test compatibility]
# -*- coding: utf-8 -*-
"""ft_ldlistener v2: Linux DO「移动云盘」tag 监听器 (2026-11-18 Phase-2 升级版)
修复与提升：
1. 补齐 edition_key 全库任务 + STRM 目录同剧防重（修复原版仅看本地 400 条 sid 导致重复建目录的 Bug）
2. 修复 extract_share_id 带参数污染问题，接入 CircuitBreaker139 与 StandbySourceStore
3. 新任务统一附加反压缩包/反音频/反引流负向过滤 pattern，并规范化目录名为『片名 (年份)』适配网易爆米花
4. 新建任务后立即同步 workflow_sync 并单任务触发首轮转存，消除最长 2h20m 入库空窗
"""
import json
import os
import re
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from lib.ft_safety import load_policy
from lib.ft_common import (
    CasxClient,
    CircuitBreaker139,
    DeadShareCache,
    PROJ,
    StandbySourceStore,
    TMDBHelper,
    atomic_write_json,
    build_known_tmdb_keys,
    clean_media_dirname,
    edition_key,
    format_filmly_dirname,
    tmdb_dedup_key,
    extract_share_id,
    normalize_139_share_url,
)

try:
    import ft_yeargate as _yg
    import ft_varietygate as _vg
except Exception:
    _yg = None
    _vg = None

RSS_URL = os.environ.get("FT_RSS_FEED_URL", "")
STATE = os.path.join(PROJ, "ld_state.json")
LOG = os.path.join(PROJ, "ld_listen.log")
STRM_DIR = os.path.join(PROJ, "strm")
UA = "Mozilla/5.0 (X11; Linux x86_64) CMCC-Theater-RSSListener/2.0"
BODY_TMP = "/tmp/ld_rss_body.xml"
FETCH_INTERVAL = 1800
RETRY_INTERVAL = 900
MAX_BACKOFF_SECONDS = 6 * 3600
DEFAULT_MEDIA_GUARD_PATTERN = (
    r"(?i)^(?!.*(?:扫码进群|防失联|公众号|在线文档地址|[-_.]temp[.]|_[0-9]{8}_[0-9]{6}))"
    r"(?!.*[-.](?:7z(?:[.][0-9]+)?|rar|zip|apk|exe|epub|pdf|mp3|flac|wav|m4a|aac|txt|nfo|jpe?g|png|webp|url|torrent)$).+"
)

_CASX = CasxClient()
DRY = "--dry" in sys.argv
BASELINE = "--baseline" in sys.argv
MAX_NEW = 5
for _a in sys.argv:
    if _a.startswith("--max"):
        try:
            MAX_NEW = int(_a.split("=")[-1].split()[0])
        except Exception:
            pass


def log(m):
    line = "[%s] %s" % (time.strftime("%F %T"), m)
    print(line, flush=True)
    try:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def _fetch_once(url, timeout=60):
    tmp = f"{BODY_TMP}.{os.getpid()}"
    try:
        if os.path.exists(tmp):
            os.unlink(tmp)
    except OSError:
        pass
    try:
        p = subprocess.run(
            [
                "curl", "-sS", "--http1.1", "--connect-timeout", "15", "-m", str(timeout), "-A", UA,
                "-H", "Accept: application/rss+xml,application/xml;q=0.9,*/*;q=0.8",
                "-o", tmp, "-w", "%{http_code}", url,
            ],
            capture_output=True, text=True, timeout=timeout + 15,
        )
        code = (p.stdout or "").strip()
        try:
            body = open(tmp, encoding="utf-8", errors="replace").read() if os.path.exists(tmp) else ""
        except Exception:
            body = ""
        if code != "200" and (p.stderr or "").strip():
            code = f"{code or '000'}(rc={p.returncode}:{(p.stderr or '').strip().splitlines()[-1][:60]})"
        return code, body
    finally:
        try:
            if os.path.exists(tmp):
                os.unlink(tmp)
        except OSError:
            pass


def http_get(url, timeout=60, attempts=3):
    last = ""
    for i in range(attempts):
        if i:
            time.sleep(6 * (2 ** (i - 1)))
        try:
            code, body = _fetch_once(url, timeout)
        except Exception as e:
            last = f"curl_exc: {type(e).__name__}"
            continue
        if code == "200" and len(body) >= 2000 and "Just a moment" not in body[:2000]:
            return body
        if code == "429" or "Just a moment" in body[:2000]:
            last = f"cf_challenge http={code} len={len(body)}"
        else:
            last = f"http={code} len={len(body)}"
    raise RuntimeError(last or "unknown")


def load_state():
    try:
        d = json.load(open(STATE, encoding="utf-8"))
    except Exception:
        d = {}
    d.setdefault("seen", [])
    d.setdefault("created_sids", [])
    return d


def save_state(st, last_fetch_ts=None):
    st["seen"] = st["seen"][-500:]
    st["created_sids"] = st["created_sids"][-1000:]
    st["last_fetch_ts"] = last_fetch_ts if last_fetch_ts is not None else time.time()
    atomic_write_json(STATE, st)


def casx(method, path, data=None, timeout=180):
    st_code, resp = _CASX.request(method, path, data=data, timeout=timeout)
    if not (200 <= st_code < 300):
        raise RuntimeError(f"CASX {method} {path} -> {st_code}: {str(resp)[:120]}")
    return resp


def parse_rss(xml):
    items = re.findall(r"<item>(.*?)</item>", xml, re.S)
    out = []
    for it in items:
        def g(tag):
            m = re.search(r"<%s[^>]*>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</%s>" % (tag, tag), it, re.S)
            return m.group(1) if m else ""
        link = g("link").strip()
        m = re.search(r"/t/topic/(\d+)", link)
        if not m:
            continue
        out.append({
            "topic_id": m.group(1),
            "title": re.sub(r"<[^>]+>", "", g("title")).strip(),
            "link": link,
            "pub": g("pubDate").strip(),
            "html": g("description"),
        })
    return out


_LD_139_RE = re.compile(
    r"https?://[^\"'<>\s]*?(?:yun\.139\.com/(?:shareweb/#/w/i/|link/w/i/)|caiyun\.139\.com/[mw]/i/?[?]?)[A-Za-z0-9_-]+",
    re.I,
)


def extract_139(html):
    idx = html.rfind("移动云盘")
    seg = html[idx:idx + 1500] if idx >= 0 else html
    m = _LD_139_RE.search(seg)
    if not m:
        m = _LD_139_RE.search(html)
        seg = html
    if not m:
        return None, None
    raw_u = m.group(0)
    tail = html[m.end():m.end() + 300]
    cm = re.search(r"(?:提取码|访问码|密码|passcode)[：:.\s]*([a-zA-Z0-9]{4,8})", tail, re.I)
    if not cm:
        cm = re.search(r"(?:提取码|访问码|密码|passcode)[：:.\s]*([a-zA-Z0-9]{4,8})", seg, re.I)
    code = cm.group(1) if cm else None
    return normalize_139_share_url(raw_u), code


TITLE_WHITELIST = re.compile(
    r"动漫|动画|国漫|日漫|番剧|新番|剧场版|电影|电视剧|剧集|美剧|韩剧|英剧|国剧|纪录片|"
    r"更新|全集|集全|全\d+集|\d+集|第[\d一二三四五六七八九十百零]+[集话]|S\d{1,2}|E\d{1,3}|4K|2160p",
    re.I,
)
TITLE_BLACKLIST = re.compile(
    r"TikTok|APK|安装包|软件|教程|课程|游戏|galgame|音乐|专辑|书籍|电子书|有声|广播剧|小说|壁纸|图标|字体|插件|脚本|系统|镜像",
    re.I,
)


def classify(title, videos=0):
    t = title or ""
    if re.search(r"动漫|国漫|日漫|番剧|新番|动画", t):
        return "动漫"
    if re.search(r"电视剧|美剧|韩剧|英剧|国剧|连续剧", t):
        return "电视剧"
    if videos == 1 and not re.search(r"更新至|更至|首更|连载|第\s*\d+\s*[集话]|S\d{1,2}E\d{1,3}", t, re.I):
        return "电影"
    if re.search(r"[集话]|更新|S\d{1,2}|E\d{1,3}[\s集]|季", t, re.I):
        return "动漫" if re.search(r"剧场版|OVA", t, re.I) else "电视剧"
    return "电影"


def load_known_library():
    used_sids = set()
    known_editions = set()
    task_list = []
    try:
        tasks = casx("GET", "/tasks")
        task_list = tasks if isinstance(tasks, list) else []
        for t in task_list:
            for u in [t.get("shareurl")] + [
                (x.get("url") if isinstance(x, dict) else x) for x in (t.get("shareurls") or [])
            ]:
                sid = extract_share_id(u)
                if sid:
                    used_sids.add(sid)
            for s in (t.get("taskname"), (t.get("savepath") or "").rsplit("/", 1)[-1]):
                ek = edition_key(s)
                if len(ek) >= 2:
                    known_editions.add(ek)
    except Exception:
        pass
    try:
        for cat in os.listdir(STRM_DIR):
            cp = os.path.join(STRM_DIR, cat)
            if not os.path.isdir(cp):
                continue
            for d in os.listdir(cp):
                ek = edition_key(d)
                if len(ek) >= 2:
                    known_editions.add(ek)
    except Exception:
        pass
    known_tmdb = build_known_tmdb_keys(tasks=task_list, strm_dir=STRM_DIR)
    return used_sids, known_editions, known_tmdb


def make_task(name, url, fid, cat):
    u2 = url
    if fid and str(fid) not in ("0", "root"):
        u2 = url + ("&fid=" + str(fid) if "?" in url.split("#")[-1] else "?fid=" + str(fid))
    savepath = f"/家庭影院/{cat}/{name}"
    payload = {
        "taskname": name,
        "shareurl": u2,
        "shareurls": [u2],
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
    return casx("POST", "/tasks", payload)


def compute_backoff_seconds(fail_streak):
    streak = max(1, int(fail_streak or 1))
    return min(MAX_BACKOFF_SECONDS, RETRY_INTERVAL * (2 ** min(streak - 1, 5)))


def main():
    policy = load_policy()
    if policy.get("ld_listener_enabled") is False and "--force" not in sys.argv:
        return
    st = load_state()
    now = time.time()
    if not DRY and "--force" not in sys.argv:
        next_retry = float(st.get("next_retry_ts") or 0)
        if next_retry > now:
            return
        if now - float(st.get("last_fetch_ts") or 0) < FETCH_INTERVAL:
            return
    if CircuitBreaker139().is_open() and not DRY:
        log("139 限流退避中，跳过本轮 LD 监听")
        return

    seen = set(st.get("seen") or [])
    created_sids = set(st.get("created_sids") or [])
    dead_cache = DeadShareCache()
    standby = StandbySourceStore()

    try:
        xml = http_get(RSS_URL)
    except Exception as e:
        streak = int(st.get("fail_streak") or 0) + 1
        wait_sec = compute_backoff_seconds(streak)
        log("RSS 拉取失败(streak=%d, backoff=%dm): %s" % (streak, wait_sec // 60, e))
        if not DRY:
            st["fail_streak"] = streak
            st["next_retry_ts"] = time.time() + wait_sec
            st["last_error"] = str(e)[:160]
            save_state(st, last_fetch_ts=time.time())
        return
    st["fail_streak"] = 0
    st["next_retry_ts"] = 0
    st["last_error"] = ""

    items = parse_rss(xml)
    log("RSS 条目 %d | 已知 %d" % (len(items), len(seen)))
    new_items = [it for it in items if it["topic_id"] not in seen]
    if not DRY and (BASELINE or not st.get("last_fetch_ts")):
        for it in new_items:
            seen.add(it["topic_id"])
        st["seen"] = list(seen)
        save_state(st)
        log("首跑基线化: %d 帖标记已见（不处理）" % len(new_items))
        return

    used_sids, known_editions, known_tmdb = load_known_library() if new_items else (set(), set(), {})
    tmdb_helper = TMDBHelper() if new_items else None
    created_tids = []
    processed = 0

    for it in new_items:
        if processed >= MAX_NEW:
            break
        tid = it["topic_id"]
        title = it["title"]
        seen.add(tid)
        processed += 1
        if TITLE_BLACKLIST.search(title) or not TITLE_WHITELIST.search(title):
            log("跳过(非影视): %s" % title[:50])
            continue
        url, code = extract_139(it["html"])
        if not url:
            log("跳过(无139链接): %s" % title[:50])
            continue
        sid = extract_share_id(url)
        if not sid or sid in created_sids or sid in used_sids:
            log("跳过(链接已用): %s" % title[:50])
            continue
        if dead_cache.is_dead(url):
            log("跳过(死链缓存): %s" % title[:50])
            continue
        if _yg:
            try:
                old1, y1 = _yg.is_old(title)
                if old1:
                    log("跳过(yeargate %s<2020): %s" % (y1, title[:44]))
                    continue
            except Exception:
                pass
        if _vg:
            try:
                vg1, vw1 = _vg.is_variety(title)
                if vg1:
                    log("跳过(综艺 %s): %s" % (vw1, title[:44]))
                    continue
            except Exception:
                pass

        u2 = url + (("?pwd=" + code if "?" not in url.split("#")[-1] else "&pwd=" + code) if (code and "pwd=" not in url) else "")
        try:
            pv = casx("POST", "/tasks/share/preview-batch", {"shareurls": [u2]})
        except Exception as e:
            log("preview EXC: %s | %s" % (type(e).__name__, title[:40]))
            time.sleep(1)
            continue

        item0 = (pv.get("items") or [{}])[0]
        ok = bool(item0.get("ok"))
        fid = item0.get("resolved_pdir_fid")
        mp = item0.get("media_profile") or {}
        v = int(mp.get("video_count") or 0)
        tot = int(mp.get("total_size") or mp.get("max_file_size") or 0)
        if not ok or not v:
            dead_cache.mark_if_permanent_dead(u2, item0.get("error") or item0.get("message") or "")
            log("跳过(preview不通过 ok=%s v=%s): %s" % (ok, v, title[:40]))
            continue

        full_u = u2 + (("&fid=" + str(fid) if "?" in u2.split("#")[-1] else "?fid=" + str(fid)) if (fid and str(fid) not in ("0", "root")) else "")
        standby.record(title, full_u, videos=v, total_bytes=tot, note=title)

        ek = edition_key(title)
        if len(ek) >= 2 and ek in known_editions:
            log("跳过(同剧已在库，已记入热备源池): %s" % title[:50])
            created_sids.add(sid)
            continue

        name = clean_media_dirname(title)
        cat = classify(title, videos=v)
        ld_tk = ""
        if tmdb_helper is not None:
            try:
                tm = tmdb_helper.lookup(name, prefer_type=("movie" if cat == "电影" else "tv"))
                from lib.ft_common import is_blocked_variety_or_doc as _ld_is_var_doc
                if _ld_is_var_doc(tm):
                    log("跳过(TMDB 纪录片/综艺拦截 genres=%s): %s" % (tm.get("genre_ids"), title[:50]))
                    created_sids.add(sid)
                    continue
                if tm and tm.get("tmdb_id"):
                    ld_tk = tmdb_dedup_key(tm.get("tmdb_id"), media_type=(tm.get("media_type") or cat), raw_title=title)
                    if ld_tk and ld_tk in known_tmdb:
                        log("跳过(同 TMDB %s 已在库 %s，已记入热备源池): %s" % (ld_tk, known_tmdb[ld_tk], title[:50]))
                        created_sids.add(sid)
                        continue
                    name = format_filmly_dirname(name, year=tm.get("year"), tmdb_id=tm.get("tmdb_id")) or name
            except Exception:
                pass
        if DRY:
            log("[dry] 将建: [%s] %s | v=%s | %s" % (cat, name[:50], v, u2[:80]))
        else:
            try:
                r = make_task(name, u2, fid, cat)
                new_id = r.get("id") or (r.get("data") or {}).get("id")
                log("已建任务 #%s [%s] %s (v=%s)" % (new_id, cat, name[:44], v))
                created_sids.add(sid)
                if ek:
                    known_editions.add(ek)
                if ld_tk:
                    known_tmdb[ld_tk] = name
                if new_id:
                    created_tids.append(int(new_id))
            except Exception as e:
                log("建任务 EXC: %s | %s" % (type(e).__name__, name[:40]))
        time.sleep(2)

    if created_tids and not DRY:
        try:
            subprocess.run(["python3", os.path.join(PROJ, "scripts", "ft_workflow_sync.py")], timeout=60, capture_output=True)
        except Exception:
            pass
        for ntid in created_tids:
            try:
                _CASX.request("POST", f"/tasks/{ntid}/run", {}, timeout=30)
                log(f"已触发新任务 #{ntid} 立即转存")
            except Exception:
                pass

    st["seen"] = list(seen)
    st["created_sids"] = list(created_sids)
    dead_cache.save()
    standby.save()
    if tmdb_helper is not None:
        try:
            tmdb_helper.save()
        except Exception:
            pass
    if not DRY:
        save_state(st)
    log("完成: 新帖 %d, 处理 %d, 新建 %d%s" % (len(new_items), processed, len(created_tids), " [dry]" if DRY else ""))


if __name__ == "__main__":
    main()
