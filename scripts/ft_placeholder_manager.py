#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""占位管家 ft_placeholder_manager.py v3.1 (2026-11-23)

修复：
1. 原版 `if isinstance(expected, int) and expected > cur_max: end = expected else: end = cur_max + ahead`
   在剧集完结瞬间（cur_max == expected）落入 else 分支继续产出 [expected+1, expected+2] 幽灵集！
   现修复为：`if isinstance(expected, int): end = min(expected, cur_max + ahead)`，完结即归零并自动删掉多余假 .strm。
2. 接入 ft_common 统一 ep_of 与 OpenListClient。
3. (2026-11-23) 修复新集以不同文件名到达云端时（fe <= cur_max），原 `if fe in extra and fe > cur_max`
   漏清旧占位 .strm 导致残留未声明孤儿与 404 的问题：结合实时云端文件列表与模板名，仅在确认
   目标云端文件不存在时清理过期假占位，绝不误删真实云端正片对应的 .strm。
"""
import argparse
import datetime
import json
import os
import re
import subprocess
import sys
import time
import urllib.parse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from lib.ft_common import DB_PATH, OpenListClient, PROJ, atomic_write_json, core_name, ep_of, replace_ep_token, season_of
from lib.ft_listing import list_directory_complete
from lib.ft_episode_identity import episode_present

LIST = f"{PROJ}/placeholder_list.json"
LOG = f"{PROJ}/placeholder.log"
REPLAY = f"{PROJ}/scripts/ft_placeholder_replay.py"
OL = OpenListClient()
STATE = f"{PROJ}/_fill/placeholder_manager_state.json"


def log(m):
    line = f"[{datetime.datetime.now().strftime('%F %T')}] {m}"
    print(line, flush=True)
    try:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def compute_cloud_max_ep(names, target_season=None, dir_hint=""):
    pairs = set()
    for nm in (names or ()):
        e = ep_of(nm)
        if not e:
            continue
        pairs.add((season_of(nm, dir_hint), int(e)))
    explicit = {sn for sn, _e in pairs if sn is not None}
    if target_season is None and len(explicit) > 1:
        return 0
    # Legacy unseasoned files can extend one known season, but cannot bridge
    # explicitly different seasons in a mixed directory.
    return max((e for sn, e in pairs
                if episode_present(target_season, e, {(sn, e)}, explicit)), default=0)


def cloud_dir_state(cloud_dir, target_season=None, timeout=45):
    if not cloud_dir:
        return None, None
    try:
        items = list_directory_complete(OL, cloud_dir, timeout=timeout)
        names = {it["name"] for it in items if not it["is_dir"]}
        return compute_cloud_max_ep(names, target_season=target_season, dir_hint=cloud_dir), names
    except (OSError, ValueError, RuntimeError, TimeoutError):
        return None, None


def cloud_max_ep(cloud_dir):
    mx, _names = cloud_dir_state(cloud_dir)
    return mx


def _strm_target_basename(fpath):
    try:
        with open(fpath, encoding="utf-8") as f:
            url = f.read().strip()
        if not url:
            return ""
        path = urllib.parse.unquote(urllib.parse.urlsplit(url).path)
        return os.path.basename(path)
    except OSError:
        return ""


def _expected_placeholder_names(template, extra):
    if not template or not extra:
        return {}
    tmpl_ep = ep_of(template)
    if tmpl_ep is None:
        return {}
    m_pad = re.search(r"[Ee](0\d+)|^(0\d+)|第\s*(0\d+)\s*[集话回]", template)
    ep_hint = next((g for g in (m_pad.groups() if m_pad else ()) if g), str(tmpl_ep))
    out = {}
    for ep in extra:
        fname = replace_ep_token(template, ep_hint, int(ep))
        if fname and fname != template:
            out[int(ep)] = fname
    return out


def cleanup_expired_placeholders(d, extra, cur_max, cloud_names=None, template="", dry=False):
    """清理已从前瞻清单移除的过期假占位 .strm，严格保护指向真实云端文件的 .strm。"""
    if not extra or not os.path.isdir(d):
        return 0
    extra_set = {int(e) for e in extra}
    cloud_names_set = set(cloud_names) if cloud_names is not None else None
    cloud_stems = {os.path.splitext(n)[0] for n in cloud_names_set} if cloud_names_set is not None else set()
    cloud_eps = {ep_of(n) for n in cloud_names_set if ep_of(n) is not None} if cloud_names_set is not None else set()
    expected_names = _expected_placeholder_names(template, extra_set)
    tmpl_season = season_of(template, d) if template else None
    rm_cnt = 0
    for fn in os.listdir(d):
        if not fn.endswith(".strm"):
            continue
        fe = ep_of(fn)
        if fe not in extra_set:
            continue
        fn_season = season_of(fn, d)
        if tmpl_season is not None and fn_season is not None and fn_season != tmpl_season:
            continue
        fpath = os.path.join(d, fn)
        target_name = _strm_target_basename(fpath)
        # 绝不删除指向云端真实存在文件的 STRM
        if cloud_names_set is not None and target_name and target_name in cloud_names_set:
            continue
        should_remove = False
        if fe > cur_max:
            should_remove = True
        elif cloud_names_set is not None:
            stem = os.path.splitext(fn)[0]
            if fn != template and stem not in cloud_stems:
                if fn == expected_names.get(fe) or fe in cloud_eps:
                    should_remove = True
        if not should_remove:
            continue
        if not dry:
            try:
                os.unlink(fpath)
                rm_cnt += 1
            except OSError:
                pass
        else:
            rm_cnt += 1
    return rm_cnt


def moegirl_total(name):
    if not name:
        return None
    try:
        u = ("https://moegirl.uk/api.php?action=query&prop=revisions&rvprop=content&rvslots=main&format=json&titles="
             + urllib.parse.quote(name))
        p = subprocess.run(
            ["curl", "-s", "-m", "40", "-A",
             "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36", "-L", u],
            capture_output=True, text=True, timeout=60,
        )
        d = json.loads(p.stdout or "{}")
        pages = ((d.get("query") or {}).get("pages") or {})
        for pid, pg in pages.items():
            if pid == "-1" or ("missing" in pg):
                continue
            content = ((((pg.get("revisions") or [{}])[0].get("slots")) or {}).get("main") or {}).get("*") or ""
            for m in re.finditer(r"\|\s*(总话数|总集数|话数|集数)\s*=\s*([^\n|}]{0,40})", content):
                v = m.group(2).strip()
                if re.fullmatch(r"\d{1,4}", v):
                    return int(v)
    except Exception:
        return None
    return None


def _parse_cli(argv=None):
    parser = argparse.ArgumentParser(description="Reconcile future episode placeholders with complete cloud listings.",
                                     allow_abbrev=False)
    parser.add_argument("--dry", action="store_true", help="preview changes without saving declarations or replaying")
    parser.add_argument("--audit-mappings", action="store_true", help="check local/cloud mapping declarations only")
    parser.add_argument("--dirs", nargs="+", action="append", metavar="DIRECTORY",
                        help="limit reconciliation to these local paths, cloud save paths, or directory names")
    args = parser.parse_args(argv)
    if args.dirs is not None and any(not value.strip().rstrip("/") for group in args.dirs for value in group):
        parser.error("--dirs requires nonempty directories")
    return args


def _selected_dirs(groups):
    if groups is None:
        return None
    out = set()
    for group in groups:
        for value in group:
            raw = value.strip().rstrip("/")
            out.add(raw)
            if raw.startswith("/家庭影院/"):
                out.add(os.path.join(PROJ, "strm", raw[len("/家庭影院/"):]).rstrip("/"))
    return out


def _load_ended_official_map():
    """读取已确认 TMDB Ended 且近 14 天无转存活动的剧集信息。"""
    lo_path = os.path.join(PROJ, "_fill", "lag_official.json")
    if not os.path.exists(lo_path):
        return {}, set()
    try:
        items = (json.load(open(lo_path, encoding="utf-8")) or {}).get("items") or {}
    except Exception:
        return {}, set()
    active_14d = set()
    try:
        import sqlite3
        if os.path.exists(DB_PATH):
            con = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=10)
            for (sp,) in con.execute(
                "SELECT DISTINCT t.savepath FROM tasks t "
                "JOIN task_executions e ON e.task_id=t.id "
                "JOIN task_execution_files f ON f.task_execution_id=e.id "
                "WHERE t.enabled=1 AND f.status='success' AND e.started_at >= datetime('now', 'localtime', '-14 day')"
            ):
                if sp:
                    active_14d.add(str(sp).rstrip("/"))
            con.close()
    except Exception:
        pass
    ended = {}
    for k, v in (items.items() if isinstance(items, dict) else []):
        if not isinstance(v, dict):
            continue
        if v.get("status") in ("Ended", "Canceled") and int(v.get("official_ep") or 0) > 0:
            for key_src in (k, v.get("title")):
                cn = core_name(key_src)
                if cn:
                    ended[cn] = int(v["official_ep"])
                    if str(v.get("tmdb_id") or "").isdigit():
                        ended[(cn, str(v["tmdb_id"]))] = int(v["official_ep"])
    return ended, active_14d


def mapping_issue(item, pub_root=None):
    """Return a repair hint, never silently retarget an existing declaration."""
    root = os.path.abspath(pub_root or os.path.join(PROJ, "strm"))
    raw_dir = str(item.get("dir") or "").rstrip("/")
    directory = os.path.abspath(raw_dir) if raw_dir else ""
    if not raw_dir or not os.path.isabs(raw_dir) or not directory.startswith(root + os.sep):
        return {"reason": "local_directory_outside_library", "dir": raw_dir}
    relative = directory[len(root) + 1:].replace(os.sep, "/")
    expected = "/139/家庭影院/" + relative
    cloud = str(item.get("cloud_dir") or "").rstrip("/")
    if cloud != expected:
        return {"reason": "cloud_dir_mismatch", "dir": directory,
                "cloud_dir": cloud, "expected_cloud_dir": expected}
    template = str(item.get("template") or "")
    if not template or os.path.basename(template) != template or template in (".", ".."):
        return {"reason": "invalid_template_name", "dir": directory}
    return None


def audit_mappings(items):
    return [problem for item in items if (problem := mapping_issue(item))]


def _load_config():
    with open(LIST, encoding="utf-8") as stream:
        data = json.load(stream)
    if not isinstance(data, dict) or not isinstance(data.get("items"), list):
        raise ValueError("items must be a list")
    for item in data["items"]:
        if not isinstance(item, dict):
            raise ValueError("invalid placeholder item")
        eps = item.get("eps", [])
        if not isinstance(eps, list) or any(isinstance(e, bool) or not isinstance(e, int) or e <= 0 for e in eps):
            raise ValueError("invalid placeholder episodes")
    return data


def _finish(outcomes, changed, dry, error="", *, only_dirs=None, config_valid=False):
    now = int(time.time())
    outcomes = [dict(o, checked_at=now) for o in outcomes]
    pending = [o["dir"] for o in outcomes if o["status"] in ("unknown", "failed")]
    requested = {o["dir"] for o in outcomes}
    if only_dirs is not None and not requested:
        for raw in only_dirs:
            d = (os.path.join(PROJ, "strm", raw[len("/家庭影院/"):])
                 if raw.startswith("/家庭影院/") else raw)
            requested.add(os.path.normpath(d if os.path.isabs(d) else os.path.join(PROJ, "strm", d)))
    result = {"checked_at": now, "status": "degraded" if pending or error else "ok",
              "scope": "full" if only_dirs is None else "targeted",
              "requested_dirs": sorted(requested),
              "changed": changed, "succeeded_dirs": sorted({o["dir"] for o in outcomes if o["status"] == "ok"}),
              "pending_dirs": sorted(set(pending)), "outcomes": outcomes}
    if error:
        result["error"] = error
    if not dry:
        try:
            with open(STATE, encoding="utf-8") as stream:
                prior = json.load(stream)
            if not isinstance(prior, dict):
                prior = {}
        except (OSError, ValueError):
            prior = {}
        # A targeted check may close only directories it actually covered.
        # Stdout remains this call's result so the publisher never consumes
        # stale successes; the persistent view retains unresolved work.
        if only_dirs is None and config_valid:
            merged = {o["dir"]: o for o in outcomes}
        else:
            prior_outcomes = prior.get("outcomes")
            merged = {o["dir"]: o for o in (prior_outcomes if isinstance(prior_outcomes, list) else [])
                      if isinstance(o, dict) and isinstance(o.get("dir"), str)
                      and o.get("status") in ("ok", "unknown", "failed")}
            merged.update({o["dir"]: o for o in outcomes})
        state = dict(result, outcomes=[merged[d] for d in sorted(merged)],
                     pending_dirs=sorted(d for d, o in merged.items() if o["status"] in ("unknown", "failed")))
        config_error = None if config_valid else prior.get("config_error")
        if error == "configuration_unreadable_or_invalid":
            config_error = {"reason": error, "checked_at": now}
        if config_error:
            state["config_error"] = config_error
        state["status"] = "degraded" if state["pending_dirs"] or error or config_error else "ok"
        for key in ("last_full_attempt_at", "last_full_success_at"):
            if key in prior:
                state[key] = prior[key]
        if only_dirs is None:
            state["last_full_attempt_at"] = now
            if state["status"] == "ok" and config_valid:
                state["last_full_success_at"] = now
        atomic_write_json(STATE, state)
    print("FT_PLACEHOLDER_RESULT:" + json.dumps(result, ensure_ascii=False, separators=(",", ":")), flush=True)
    return 1 if pending or error else 0


from lib.ft_safety import serialized_main

@serialized_main
def main():
    args = _parse_cli()
    dry = args.dry
    only_dirs = _selected_dirs(args.dirs)
    try:
        data = _load_config()
    except (OSError, ValueError, TypeError) as exc:
        log(f"manager: 读取配置失败 {type(exc).__name__}")
        return _finish([], 0, dry, "configuration_unreadable_or_invalid", only_dirs=only_dirs)
    if args.audit_mappings:
        issues = audit_mappings(data["items"])
        print(json.dumps({"checked_at": int(time.time()), "items": len(data["items"]), "issues": issues}, ensure_ascii=False))
        return 1 if issues else 0

    deadline = time.monotonic() + 120
    changed = 0
    outcomes = []
    selected = set()
    ended_official, active_14d = _load_ended_official_map()
    final_items = []
    for item in data["items"]:
        d = str(item.get("dir") or "").rstrip("/")
        mode = str(item.get("mode") or "static")
        if only_dirs is not None:
            sp = d.replace(PROJ + "/strm", "/家庭影院", 1) if d.startswith(PROJ + "/strm/") else d
            if not ({d, os.path.basename(d), sp} & only_dirs):
                final_items.append(item)
                continue
        selected.add(d)
        if mode != "auto":
            outcomes.append({"dir": d, "status": "ok", "reason": "static_declaration"})
            final_items.append(item)
            continue
        problem = mapping_issue(item)
        remaining = deadline - time.monotonic()
        if problem or not os.path.isdir(d) or remaining <= 0:
            result = problem or {"dir": d, "reason": "local_directory_missing" if remaining > 0 else "manager_deadline"}
            outcomes.append(dict(result, status="unknown"))
            log(f"manager: [{os.path.basename(d)}] {result['reason']}，保留原声明及占位")
            final_items.append(item)
            continue
        tmpl_name = str(item.get("template") or "")
        tmpl_season = season_of(tmpl_name, d)
        cur_max, cloud_names = cloud_dir_state(str(item.get("cloud_dir") or ""),
                                             target_season=tmpl_season, timeout=min(30, remaining))
        if cur_max is None or cur_max == 0:
            reason = "cloud_listing_unknown" if cur_max is None else "empty_or_missing_target_season"
            outcomes.append({"dir": d, "status": "unknown", "reason": reason})
            log(f"manager: [{os.path.basename(d)}] {reason}，保留原声明及占位")
            final_items.append(item)
            continue
        expected = item.get("expected")
        ahead = item.get("ahead", 2)
        if (isinstance(ahead, bool) or not isinstance(ahead, int) or not 1 <= ahead <= 100
                or (expected is not None and (isinstance(expected, bool) or not isinstance(expected, int) or expected <= 0))):
            outcomes.append({"dir": d, "status": "failed", "reason": "invalid_episode_bounds"})
            final_items.append(item)
            continue
        if item.get("moegirl"):
            got = moegirl_total(str(item.get("moegirl")))
            if got and expected != got:
                log(f"manager: [{os.path.basename(d)}] moegirl 预期 {expected} -> {got}")
                item["expected"] = got
                expected = got
                changed += 1
        if expected is None and "年番" not in os.path.basename(d) and "年番" not in str(item.get("note") or ""):
            name = os.path.basename(d)
            explicit_id = re.search(r"\{tmdb-(\d+)\}", name, re.I)
            key = (core_name(name), explicit_id[1]) if explicit_id else core_name(name)
            off_ep = ended_official.get(key)
            sp_guess = d.replace(PROJ + "/strm", "/家庭影院", 1)
            if off_ep and cur_max >= off_ep and sp_guess not in active_14d:
                log(f"manager: [{os.path.basename(d)}] TMDB已Ended且空闲>=14d ({cur_max}/{off_ep})，停止前瞻并毕业")
                expected = cur_max
                item["expected"] = cur_max
                changed += 1
        end = min(expected, cur_max + ahead) if isinstance(expected, int) else cur_max + ahead
        new_eps = list(range(cur_max + 1, end + 1)) if end > cur_max else []
        old_eps = item.get("eps") or []
        extra = [e for e in old_eps if e not in new_eps]
        if extra:
            rm_cnt = cleanup_expired_placeholders(d, extra, cur_max, cloud_names=cloud_names,
                                                  template=tmpl_name, dry=dry)
            log(f"manager: [{os.path.basename(d)}] 移除过期占位集 {extra} (清理假STRM={rm_cnt})")
        if sorted(new_eps) != sorted(old_eps):
            if not dry:
                item["eps"] = new_eps
            log(f"manager: [{os.path.basename(d)}] 重算: cloud_max={cur_max} expected={expected} -> {new_eps[:4]} (共{len(new_eps)})")
            changed += 1
        outcomes.append({"dir": d, "status": "ok", "cloud_max": cur_max, "cloud_files": len(cloud_names)})
        if isinstance(expected, int) and cur_max >= expected and not new_eps:
            log(f"manager: [{os.path.basename(d)}] 已达完结集数 {cur_max}/{expected}，移出前瞻占位清单")
            changed += 1
            continue
        final_items.append(item)

    # Publisher also invokes the hook for new directories without declarations.
    # Those are successful no-ops; a previously pending missing directory is not.
    for raw in sorted(only_dirs or ()):
        requested = os.path.join(PROJ, "strm", raw[len("/家庭影院/"):]) if raw.startswith("/家庭影院/") else raw
        if not os.path.isabs(requested):
            if any(os.path.basename(d) == raw for d in selected):
                continue
            requested = os.path.join(PROJ, "strm", raw)
        requested = os.path.normpath(requested)
        if requested in selected:
            continue
        selected.add(requested)
        in_scope = requested.startswith(os.path.join(PROJ, "strm") + os.sep)
        if in_scope:
            outcomes.append({"dir": requested,
                             "status": "ok",
                             "reason": "not_managed" if os.path.isdir(requested) else "not_managed_absent_noop"})
        else:
            outcomes.append({"dir": requested,
                             "status": "unknown",
                             "reason": "requested_directory_outside_library"})

    data["items"] = final_items
    if changed and not dry:
        atomic_write_json(LIST, data)
    if not dry and (only_dirs is None or changed):
        try:
            replay_result = subprocess.run([sys.executable, REPLAY], timeout=30, check=False)
            if replay_result.returncode != 0:
                raise RuntimeError("replay_rc=" + str(replay_result.returncode))
        except Exception as exc:
            for result in outcomes:
                if result["status"] == "ok":
                    result.update(status="failed", reason="placeholder_replay_failed")
            log("占位重放失败 " + type(exc).__name__)
            return _finish(outcomes, changed, dry, "placeholder_replay_failed", only_dirs=only_dirs, config_valid=True)
    log(f"manager 完成: 变更 {changed} 条, 当前清单 {len(final_items)} 条" + (" [dry]" if dry else ""))
    return _finish(outcomes, changed, dry, only_dirs=only_dirs, config_valid=True)


if __name__ == "__main__":
    # Help and invalid arguments must exit before serialized_main acquires or
    # creates the project writer lock. Parse again inside main for library users.
    _parse_cli()
    sys.exit(main())
