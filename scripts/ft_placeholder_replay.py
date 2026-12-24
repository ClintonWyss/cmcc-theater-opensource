#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""占位 STRM 重放器 v2.1 (ft_placeholder_replay.py, 2026-11-23)

彻底修复核心缺陷：
1. [BUG-06] 统一使用 `ft_common.replace_ep_token()` 结构化槽位替换。
2. [BUG-14] `--if-needed` 极速按需模式（全存在时 <10ms 静默秒退）。
3. [2026-11-23 防异名复活孤儿] 重放某集占位前，先检查目录中是否已有同季同集号的其他 `.strm`
   （例如新集已按新命名风格落盘），若已存在则直接跳过，绝不再把已过期的 404 假占位写回磁盘。
"""
import datetime
import functools
import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from lib.ft_common import PROJ, ep_of, replace_ep_token, season_of
from lib.ft_episode_identity import episode_present
from ft_strm_publish import validate_strm_text

LIST = os.path.join(PROJ, "placeholder_list.json")
LOG = os.path.join(PROJ, "placeholder.log")


def log(m):
    line = f"[{datetime.datetime.now().strftime('%F %T')}] {m}"
    print(line, flush=True)
    try:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def resolve_template(d, tmpl):
    if os.path.exists(os.path.join(d, tmpl)):
        return tmpl
    ep = ep_of(tmpl)
    if ep is None:
        return None
    try:
        names = os.listdir(d)
    except OSError:
        return None
    sn = season_of(tmpl, os.path.basename(os.path.normpath(d)))
    explicit = {season_of(n, os.path.basename(os.path.normpath(d))) for n in names if n.endswith(".strm")}
    explicit.discard(None)
    cands = [n for n in names if n.endswith(".strm") and ep_of(n) == ep
             and episode_present(sn, ep, {(season_of(n, os.path.basename(os.path.normpath(d))), ep)}, explicit)]
    return cands[0] if len(cands) == 1 else None


# Ancestor directories may be OS temp buckets (e.g. /var/folders/s2/).
# Only the media directory itself is a season hint; filenames take precedence.
def _existing_strm_eps(d):
    """返回目录现有 .strm 的 (all_eps, seasoned_pairs) 集合，用于拦截异名已到达集号的占位复活。"""
    all_eps = set()
    seasoned = set()
    try:
        names = os.listdir(d)
    except OSError:
        return all_eps, seasoned
    for n in names:
        if not n.endswith(".strm"):
            continue
        e = ep_of(n)
        if e is None:
            continue
        all_eps.add(int(e))
        seasoned.add((season_of(n, os.path.basename(os.path.normpath(d))), int(e)))
    return all_eps, seasoned


def _episode_already_present(ep, tmpl_season, all_eps, seasoned):
    return episode_present(tmpl_season, int(ep), seasoned)


def any_missing(items):
    """毫秒级快速探针：判断是否有任何在管前瞻占位 .strm 被生成器删掉而缺失。"""
    for item in items:
        d = str(item.get("dir") or "")
        tmpl = str(item.get("template") or "")
        eps = item.get("eps") or []
        if not eps:
            continue
        if not d or not tmpl or not os.path.isdir(d):
            return True
        resolved = resolve_template(d, tmpl)
        if not resolved:
            return True
        tmpl_ep = ep_of(resolved)
        if tmpl_ep is None:
            return True
        m_pad = re.search(r"[Ee](0\d+)|^(0\d+)|第\s*(0\d+)\s*[集话回]", resolved)
        ep_hint = next((g for g in (m_pad.groups() if m_pad else ()) if g), str(tmpl_ep))
        tmpl_season = season_of(resolved, os.path.basename(os.path.normpath(d)))
        all_eps, seasoned = _existing_strm_eps(d)
        for ep in eps:
            if _episode_already_present(ep, tmpl_season, all_eps, seasoned):
                continue
            fname = replace_ep_token(resolved, ep_hint, int(ep))
            if fname and fname != resolved and not os.path.exists(os.path.join(d, fname)):
                return True
    return False


from lib.ft_safety import mutation_lock


def load_items():
    with open(LIST, encoding="utf-8") as config:
        data = json.load(config)
    if not isinstance(data, dict) or not isinstance(data.get("items"), list):
        raise ValueError("invalid placeholder list")
    for item in data["items"]:
        if not isinstance(item, dict):
            raise ValueError("invalid placeholder item")
        eps = item.get("eps", [])
        if not isinstance(eps, list) or any(isinstance(ep, bool) or not isinstance(ep, int) or ep <= 0 for ep in eps):
            raise ValueError("invalid placeholder episodes")
    return data["items"]


def replay_from_config():
    items = load_items()
    if "--if-needed" in sys.argv and not any_missing(items):
        return 0
    return replay(items)


@functools.wraps(replay_from_config)
def main():
    if_needed = "--if-needed" in sys.argv
    try:
        if if_needed and not any_missing(load_items()):
            return 0
        with mutation_lock(timeout=0 if if_needed else 90):
            return replay_from_config()
    except TimeoutError as exc:
        print(str(exc), flush=True)
        return 75
    except (OSError, ValueError, AttributeError, TypeError) as exc:
        log("placeholder list unreadable or invalid: " + type(exc).__name__)
        return 1


def replay(items):
    written = skipped = failed = 0
    for item in items:
        d = str(item.get("dir") or "")
        tmpl = str(item.get("template") or "")
        eps = item.get("eps") or []
        if not eps:
            continue
        if not d or not tmpl or os.path.basename(tmpl) != tmpl:
            failed += 1
            continue
        resolved = resolve_template(d, tmpl)
        if resolved and resolved != tmpl:
            log(f"placeholder replay: 模板缺失，按集号找回 {tmpl} -> {resolved}（{d}）")
            tmpl = resolved
        tpath = os.path.join(d, tmpl)
        try:
            with open(tpath, encoding="utf-8") as stream:
                txt = stream.read().strip()
        except Exception as exc:
            log(f"placeholder replay FAIL [{os.path.basename(d)}] tmpl={tmpl} reason=read:{type(exc).__name__}")
            failed += 1
            continue
        tmpl_ep = ep_of(tmpl)
        if tmpl_ep is None:
            log(f"placeholder replay FAIL [{os.path.basename(d)}] tmpl={tmpl} reason=ep_of_none")
            failed += 1
            continue
        if not validate_strm_text(txt)[0]:
            log(f"placeholder replay FAIL [{os.path.basename(d)}] reason=invalid_template_url")
            failed += 1
            continue

        # 提取原始宽度提示（例如 S01E03 中的 "03"）
        m_pad = re.search(r"[Ee](0\d+)|^(0\d+)|第\s*(0\d+)\s*[集话回]", tmpl)
        ep_hint = next((g for g in (m_pad.groups() if m_pad else ()) if g), str(tmpl_ep))
        tmpl_season = season_of(tmpl, os.path.basename(os.path.normpath(d)))
        all_eps, seasoned = _existing_strm_eps(d)

        # Isolate future-episode placeholder URLs under /dl/ph/ so real arrivals
        # on 139 (/dl/auto/) or optional secondary drives (/dl/gy/, /dl/115/) never
        # collide with client Precache entries of the unaired notice clip.
        base_txt = txt
        for _src_pfx in ("/dl/auto/", "/dl/gy/", "/dl/115/"):
            if _src_pfx in base_txt:
                base_txt = base_txt.replace(_src_pfx, "/dl/ph/", 1)
                break

        for ep in eps:
            fname = replace_ep_token(tmpl, ep_hint, int(ep))
            if not fname or fname == tmpl:
                log(f"placeholder replay FAIL [{os.path.basename(d)}] tmpl={tmpl} ep={ep} reason=replace_fname_failed")
                failed += 1
                continue
            fpath = os.path.join(d, fname)
            if os.path.exists(fpath) or _episode_already_present(ep, tmpl_season, all_eps, seasoned):
                skipped += 1
                continue
            try:
                content = replace_ep_token(base_txt, ep_hint, int(ep))
                if not content or content == base_txt or not validate_strm_text(content)[0]:
                    log(f"placeholder replay FAIL [{os.path.basename(d)}] tmpl={tmpl} ep={ep} reason=replace_url_failed")
                    failed += 1
                    continue
                temporary = fpath + ".tmp." + str(os.getpid())
                with open(temporary, "w", encoding="utf-8") as wf:
                    wf.write(content + "\n")
                os.replace(temporary, fpath)
                written += 1
                all_eps.add(int(ep))
                seasoned.add((tmpl_season, int(ep)))
            except Exception:
                failed += 1

    log(f"placeholder replay: written={written} skipped={skipped} failed={failed}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
