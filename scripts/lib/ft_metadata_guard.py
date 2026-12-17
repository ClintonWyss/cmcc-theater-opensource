"""Conservative metadata identity checks; never rename or delete media."""
import hashlib
import json
import pathlib
import re
import time
from xml.etree import ElementTree as ET

from lib.ft_naming import core_name, extract_tmdb_id, season_of


def episode_count_facts(details):
    """Keep existing TMDB detail facts; no requests or inferred aired totals."""
    if not isinstance(details, dict):
        details = {}
    def positive(value):
        return not isinstance(value, bool) and str(value).isdigit() and int(value) > 0
    counts = {}
    for row in details.get("seasons") or []:
        if not isinstance(row, dict):
            continue
        season, count = row.get("season_number"), row.get("episode_count")
        if positive(season) and positive(count):  # Specials are a different scope.
            key = str(int(season))
            if key in counts and counts[key] != int(count):
                counts = {}
                break
            counts[key] = int(count)
    total = details.get("number_of_seasons")
    return {"season_episode_counts": counts,
            "number_of_seasons": int(total) if positive(total) else None}


def _source_episode_total(raw):
    if re.search(r"(?<![A-Za-z])(?:SP|OVA|OAD)(?![A-Za-z])|特别篇|特典|番外", raw, re.I):
        return None  # A collection including extras is not a regular-season total.
    totals = set()
    for pattern in (r"(?:全|共)\s*([1-9]\d{0,3})\s*[集话]",
                    r"(?<!\d)([1-9]\d{0,3})\s*[集话]\s*全",
                    r"总集数\s*[:：为]?\s*([1-9]\d{0,3})(?!\d)"):
        totals.update(int(x) for x in re.findall(pattern, raw))
    if len(totals) != 1:
        return None
    if re.search(r"(?:第\s*[一二三四五六七八九十\d]+|S\d{1,2}|Season[.\s_-]*\d{1,2})\s*[-~～至]\s*(?:第\s*|S|Season[.\s_-]*)?[一二三四五六七八九十\d]+", raw, re.I):
        return None
    markers = re.findall(r"第\s*[一二三四五六七八九十\d]{1,3}\s*季|\bSeason[.\s_-]*\d{1,2}\b|(?<![A-Za-z0-9])S\d{1,2}(?!\d)", raw, re.I)
    seasons = {season_of(marker) for marker in markers}
    if len(seasons) > 1 or None in seasons:
        return None
    return next(iter(totals)), next(iter(seasons)) if seasons else None


def episode_count_details_available(source_titles, meta):
    """A detail response must establish the count scope or an ongoing status."""
    claims = [claim for title in source_titles if (claim := _source_episode_total(str(title)))]
    if not claims or meta.get("media_type") != "tv":
        return True
    status = str(meta.get("status") or "").lower()
    if status in ("returning series", "planned", "in production", "pilot"):
        return True  # Explicitly ongoing, so its running count is not compared.
    if status not in ("ended", "canceled"):
        return False
    counts = meta.get("season_episode_counts")
    counts = counts if isinstance(counts, dict) else {}
    for _total, season in claims:
        if season is None:
            number = meta.get("number_of_seasons")
            if isinstance(number, bool) or not str(number).isdigit() or int(number) <= 0:
                return False
            if int(number) > 1:
                continue  # Known multi-season scope; unqualified totals stay unverified.
            if len(counts) != 1:
                return False
            count = next(iter(counts.values()))
        else:
            count = counts.get(str(season))
        if isinstance(count, bool) or not str(count).isdigit() or int(count) <= 0:
            return False
    return True


def needs_episode_count_details(source_titles, meta):
    """Refresh one old, ended TV detail only for an explicit final-count claim."""
    if (not isinstance(meta, dict) or meta.get("media_type") != "tv"
            or str(meta.get("status") or "").lower() not in ("ended", "canceled")):
        return False
    return not episode_count_details_available(source_titles, meta)


def _episode_total_conflicts(raw, meta):
    # TMDB's ongoing cumulative count is not a final total, even when the source
    # advertises a planned full season. Unknown/composite scopes stay unjudged.
    if meta.get("media_type") != "tv" or str(meta.get("status") or "").lower() not in ("ended", "canceled"):
        return []
    claim = _source_episode_total(raw)
    if claim is None:
        return []
    total, season = claim
    counts = meta.get("season_episode_counts")
    if not isinstance(counts, dict):
        return []
    if season is not None:
        expected = counts.get(str(season))
    elif meta.get("number_of_seasons") == 1 and len(counts) == 1:
        expected = next(iter(counts.values()))
    else:
        return []  # An unqualified multi-season collection has no comparable scope.
    if isinstance(expected, bool) or not str(expected).isdigit() or int(expected) <= 0:
        return []
    return ["source_episode_total_conflict"] if total != int(expected) else []


def metadata_conflicts(source_title, meta):
    """Return evidence codes, not a claim that the source or TMDB is correct."""
    if not isinstance(meta, dict):
        return []
    raw = str(source_title or "")
    selected = str(meta.get("title") or meta.get("name") or "")
    reasons = []
    source_id = extract_tmdb_id(raw)
    selected_id = meta.get("tmdb_id") or meta.get("id")
    if source_id and selected_id and str(source_id) != str(selected_id):
        reasons.append("explicit_tmdb_id_conflict")
    ym = re.search(r"[（(]\s*((?:19|20)\d{2})\s*[)）]", raw)
    # Later-season years need not equal a show's first-air year.
    if ym and meta.get("year") and (season_of(raw) or 1) <= 1 and "年番" not in raw:
        try:
            if abs(int(ym.group(1)) - int(meta["year"])) > 1:
                reasons.append("source_year_conflict")
        except (TypeError, ValueError):
            pass
    dynamic = r"动态漫(?:画)?|motion\s*comic"
    source_dynamic = bool(re.search(dynamic, raw, re.I))
    selected_dynamic = bool(re.search(dynamic, selected, re.I))
    if source_dynamic != selected_dynamic and (source_dynamic or not source_id):
        reasons.append("dynamic_comic_version_unconfirmed")
    if re.search(r"真人版?", raw) and 16 in (meta.get("genre_ids") or []):
        reasons.append("live_action_animation_conflict")
    if re.search(r"动画版?|动漫|国漫|日漫|\bAnime\b", raw, re.I):
        gids = meta.get("genre_ids") or []
        if gids and 16 not in gids:
            reasons.append("animation_live_action_conflict")
    reasons.extend(_episode_total_conflicts(raw, meta))
    return reasons


def source_metadata_conflicts(source_title, meta, identity_override=None):
    """Apply only an evidence-reviewed exact source-year alias for this identity.

    This is deliberately separate from generic lookup: later seasons/chapter
    dates cannot weaken intake checks for another title, path or target ID.
    Other ID/type/count conflicts are never waived by a year approval.
    """
    reasons = metadata_conflicts(source_title, meta)
    approved = identity_override or {}
    if ("source_year_conflict" not in reasons or not approved
            or (meta.get("media_type") and meta["media_type"] != approved.get("media_type"))
            or override_conflicts(meta, approved)):
        return reasons
    for row in approved.get("source_year_approvals", []):
        if row.get("source_title") == str(source_title):
            return [reason for reason in reasons if reason != "source_year_conflict"]
    return reasons


def review_record(title, reasons, candidates=()):
    safe_title = re.sub(r"https?://\S+", "[URL]", str(title or ""))[:500]
    return {"status": "pending", "source_title": safe_title,
            "reasons": list(dict.fromkeys(reasons)),
            "candidates": [{k: x.get(k) for k in ("tmdb_id", "title", "year", "media_type")}
                           for x in list(candidates)[:5]], "checked_at": int(time.time())}


def record_metadata_review(project, title, reasons, candidates=(), context=""):
    """Durable bounded queue, sharing a lock across intake and sidecar writers."""
    import fcntl
    from lib.ft_clients import atomic_write_json
    root = pathlib.Path(project) / "_fill"
    root.mkdir(parents=True, exist_ok=True)
    path = root / "metadata_review.json"
    key = hashlib.sha256((context + "\n" + str(title)).encode()).hexdigest()[:24]
    with (root / "metadata_review.lock").open("a+") as lock:
        deadline = time.monotonic() + 5
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise TimeoutError("metadata review queue lock busy")
                time.sleep(0.05)
        # Corruption must never discard outstanding reviews or permit a strong ID.
        state = json.loads(path.read_text()) if path.exists() else {"schema": 1, "items": {}}
        if not isinstance(state, dict) or not isinstance(state.get("items"), dict):
            raise ValueError("invalid metadata review queue")
        record = review_record(title, reasons, candidates)
        record["context"] = context
        old = state["items"].get(key) or {}
        record["first_seen_at"] = old.get("first_seen_at") or record["checked_at"]
        # Automatic checks may refresh their findings without discarding a
        # separately recorded manual investigation. A completed, explicit
        # compliance exemption remains resolved: it preserves the original
        # chapter naming and blocks TMDB overwrite on future rechecks.
        manual_review = old.get("manual_review")
        if isinstance(manual_review, dict):
            record["manual_review"] = manual_review
            if (manual_review.get("status") == "resolved"
                    and manual_review.get("keep_original_chapter_naming") is True
                    and manual_review.get("exempt_tmdb_overwrite") is True):
                record["status"] = "resolved"
                record["resolution"] = manual_review.get("resolution") or "manual_compliance_exemption"
                record["resolved_at"] = manual_review.get("resolved_at") or record["checked_at"]
        # Preserve an explicit, bounded identity decision only while the exact
        # reviewed record is unchanged. Any change reopens the pending finding.
        old_record = state["items"].get(key) or {}
        manual = old_record.get("manual_review") if isinstance(old_record, dict) else None
        binding = old_record.get("manual_binding") if isinstance(old_record, dict) else None
        if (isinstance(manual, dict) and manual.get("status") == "resolved"
                and isinstance(binding, dict) and set(binding) == {"version", "manual", "context", "source_title", "reasons", "candidates"}
                and binding.get("version") == 1):
            review = record["manual_review"]
            try:
                ref = re.fullmatch(r"tv/(\d+)/season/(\d+)", str(review.get("tmdb_ref") or ""))
                bound_candidates = sorted(tuple(x) for x in binding.get("candidates", [])
                                         if isinstance(x, list) and len(x) == 4 and all(isinstance(y, (str, int)) for y in x))
                current = sorted((str(x["tmdb_id"]), x["title"], x["year"], x["media_type"]) for x in record["candidates"])
                same = (
                    ref is not None and int(ref.group(2)) == int(season_of(record["source_title"]))
                    and set(manual) == {"status", "resolved_at", "source_title", "context", "tmdb_ref", "evidence", "preserve_paths", "write_media"}
                    and manual == binding.get("manual") and review == manual
                    and review.get("write_media") is False and review.get("preserve_paths") is True
                    and binding.get("context") == record["context"] == review.get("context")
                    and binding.get("source_title") == record["source_title"] == review.get("source_title")
                    and binding.get("reasons") == record["reasons"]
                    and isinstance(review.get("evidence"), str) and bool(review["evidence"].strip())
                    and type(review.get("resolved_at")) is int and 0 < review["resolved_at"] <= record["checked_at"]
                    and str(int(ref.group(1))) in {x[0] for x in bound_candidates}
                    and current == bound_candidates and bool(current)
                )
            except (TypeError, ValueError, KeyError):
                same = False
            if same:
                record["manual_binding"] = binding
                record.update(status="resolved", resolution="season_identity_verified",
                              resolved_at=manual["resolved_at"])
        # Never silently truncate unresolved identities.
        if key not in state["items"] and len(state["items"]) >= 2000:
            raise RuntimeError("metadata review queue full")
        state["items"][key] = record
        state["updated_at"] = record["checked_at"]
        atomic_write_json(str(path), state)
    return key


def load_identity_overrides(project):
    """Load exact path approvals. Corrupt approvals fail closed, never fall back."""
    path = pathlib.Path(project) / "_fill" / "metadata_identity_overrides.json"
    if not path.exists():
        return {}
    if path.is_symlink() or path.stat().st_size > 1048576:
        raise ValueError("invalid metadata identity overrides file")
    state = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(state, dict) or state.get("schema") != 1 or not isinstance(state.get("directories"), dict):
        raise ValueError("invalid metadata identity overrides")
    result = {}
    for key, value in state["directories"].items():
        if not isinstance(key, str):
            raise ValueError("override directory must be a string")
        parts = pathlib.PurePosixPath(key).parts
        if len(parts) < 2 or key.startswith("/") or ".." in parts or key != "/".join(parts):
            raise ValueError("override must name an exact library relative directory")
        if not isinstance(value, dict) or not str(value.get("tmdb_id") or "").isdigit() or not value.get("title") or value.get("media_type") not in ("tv", "movie"):
            raise ValueError("invalid approved metadata identity")
        if not re.fullmatch(r"(?:19|20)\d{2}", str(value.get("year") or "")):
            raise ValueError("approved metadata identity requires a year")
        approvals = value.get("source_year_approvals", [])
        if (not isinstance(approvals, list) or len(approvals) > 20
                or (approvals and value["media_type"] != "tv")):
            raise ValueError("invalid exact source-year approvals")
        titles = set()
        for row in approvals:
            if (not isinstance(row, dict) or not isinstance(row.get("source_title"), str)
                    or not row["source_title"] or len(row["source_title"]) > 1000
                    or row["source_title"] in titles
                    or not re.fullmatch(r"tv/" + re.escape(str(value["tmdb_id"]))
                                        + r"(?:/season/\d+(?:/episode/\d+)?)?", str(row.get("tmdb_ref") or ""))
                    or not isinstance(row.get("evidence"), str) or len(row["evidence"].strip()) < 20):
                raise ValueError("source-year approval requires exact provenance and pinned TMDB evidence")
            titles.add(row["source_title"])
        result[key] = dict(value, directory=key)
    return result


def override_conflicts(meta, identity_override):
    """An alias only approves its target identity; it cannot mask changed NFO IDs."""
    if not identity_override:
        return []
    reasons = []
    for field in ("tmdb_id", "year", "title"):
        if str(meta.get(field) or "") != str(identity_override.get(field) or ""):
            reasons.append("override_nfo_%s_conflict" % ("id" if field == "tmdb_id" else field))
    return reasons


def audit_directory(directory, source_titles=(), identity_override=None):
    """Bounded local audit for one changed directory; reads at most its primary NFO."""
    entry = pathlib.Path(directory)
    issues = []
    approved = identity_override or {}
    if approved:
        parts = pathlib.PurePosixPath(approved.get("directory") or "").parts
        if not parts or tuple(entry.parts[-len(parts):]) != parts:
            raise ValueError("identity override does not match exact directory")
    if any(entry.name.count(a) != entry.name.count(b) for a, b in [("[", "]"), ("(", ")"), ("【", "】"), ("（", "）")]):
        issues.append("unbalanced_directory_brackets")
    primary = next((entry / n for n in ("tvshow.nfo", "movie.nfo") if (entry / n).is_file()), None)
    meta = {}
    if primary:
        try:
            if primary.stat().st_size > 262144:
                raise ValueError("oversized NFO")
            root = ET.fromstring(primary.read_text(encoding="utf-8"))
            ids = {str(x.text) for x in list(root.findall("tmdbid")) + [x for x in root.findall("uniqueid") if x.get("type") == "tmdb"] if x.text}
            if len(ids) > 1:
                issues.append("nfo_multiple_tmdb_ids")
            tid = root.findtext("tmdbid") or next((x.text for x in root.findall("uniqueid") if x.get("type") == "tmdb"), "")
            meta = {"title": root.findtext("title") or "", "year": root.findtext("year"), "tmdb_id": tid,
                    "genre_ids": [16] if any(x.text in ("动画", "Animation", "动漫") for x in root.findall("genre")) else []}
            if approved:
                issues.extend(override_conflicts(meta, approved))
                if root.tag != ("movie" if approved["media_type"] == "movie" else "tvshow"):
                    issues.append("override_nfo_type_conflict")
                legacy = approved.get("legacy_path") or {}
                # Only the exact, explicitly approved old ID/year may be ignored.
                path_issues = metadata_conflicts(entry.name, meta)
                for reason in path_issues:
                    if reason == "explicit_tmdb_id_conflict" and str(extract_tmdb_id(entry.name) or "") == str(legacy.get("tmdb_id") or ""):
                        continue
                    ym = re.search(r"[（(]\s*((?:19|20)\d{2})\s*[)）]", entry.name)
                    if reason == "source_year_conflict" and ym and ym.group(1) == str(legacy.get("year") or ""):
                        continue
                    issues.append(reason)
                if legacy.get("allow_unbalanced_brackets"):
                    issues = [x for x in issues if x != "unbalanced_directory_brackets"]
            else:
                issues.extend(metadata_conflicts(entry.name, meta))
            # Official aliases can differ: report this as a review, never auto-correct it.
            if not approved and core_name(entry.name) and core_name(meta["title"]) and core_name(entry.name) != core_name(meta["title"]):
                issues.append("directory_nfo_title_needs_review")
            for title in source_titles:
                issues.extend(source_metadata_conflicts(title, meta, approved))
        except (OSError, ValueError, ET.ParseError):
            issues.append("invalid_primary_nfo")
    result = {"directory": entry.name, "primary_nfo": primary.name if primary else None,
              "issues": list(dict.fromkeys(issues)), "meta": meta, "checked_at": int(time.time())}
    if approved and primary and meta and not issues:
        result["accepted_legacy_path_alias"] = {"directory": approved["directory"],
            "tmdb_id": str(approved["tmdb_id"]), "logical_title": approved["title"],
            "logical_year": str(approved["year"]), "preserve_paths": True}
    return result
