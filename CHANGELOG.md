# Changelog

All notable changes to CMCC Cloud Theater are documented in this file.

## [1.2.2] - 2026-12-19

### Added
- **3-Layer Content-Hash Dedup & Cloud Staging TTL GC (`scripts/lib/ft_hash_dedup.py`, `scripts/ft_hash_dedup.py`)**:
  - **Layer 1 (Full-Tree Fingerprint Aggregation)**: Recursively scans the entire cloud theater root via native 139 API (`contentHash` SHA-256 + `size`), covering both formal directories (`电影`/`电视剧`/`动漫`) and all staging/quarantine directories (`_incoming`, `.去重隔离_*`, `.受限补源复核`, `_quarantine`, `stall-dup-*`).
  - **Layer 2 (Theater-Specific Keep Priority & Conflict Protection Red Line)**: Replaces naive "keep newest" with deterministic priority (`Formal Canonical {tmdb-xxx} + SxxExx` > `Formal Standard` > `Non-Formal Staging`, preferring clean ASCII punctuation and older established copies to preserve watch history). Automatically removes non-formal duplicates and same-work exact-hash copies, while failing closed to `_fill/hash_dedup_conflicts.json` whenever identical hashes appear across two different formal TMDB directories.
  - **Layer 3 (Cloud Staging TTL Automatic GC)**: Immediately reclaims staging directories whose files are 100% hash-covered in the formal library, reclaims expired orphan staging units (`staging_ttl_days`, default 7 days) with zero active relay/CASX references, cleans emptied staging subdirectories, and protects unique unpromoted restricted-review replacements by default (`protect_restricted_review: true`).
- **Pipeline, Worker & Policy Integration**: Wired `2b.hash_dedup_gc` into `scripts/ft_morning_pipeline.py`, added `hash_dedup` job to `scripts/ft_worker.py`, added `hash_dedup` config block to `configs/policy/ft_policy.example.json`, hardened `scripts/ft_strm_publish.py` staging skip prefixes, and added `tests/test_v122_hash_dedup_and_staging_gc.py`.

## [1.2.1] - 2026-12-19

### Fixed
- **Anti-Derivative Short-Alias Guard (`scripts/lib/ft_content_filter.py`, `scripts/casx_autopilot.py`, `scripts/ft_chart_sync.py`, `scripts/ft_relay_pipeline.py`)**: Added unified `title_matches_candidate_note()` verification across 139 discovery, chart sync, and 3-drive PanSou search so short aliases (e.g. 2-character titles) cannot match derivative colon/subtitle web-movies, unrelated fuzzy hits, or movie releases during TV searches.
- **TV Single-File Missing-Episode-Tag Hard Gate (`scripts/casx_autopilot.py`, `scripts/ft_filmly_normalizer.py`, `scripts/ft_relay_pipeline.py`, `scripts/ft_strm_publish.py`)**: Rejects single-file TV videos that carry no explicit episode marker (`SxxExx`, `Exx`, `EPxx`, `第N集`, `全N集`) across autopilot preview, initial rename derivation, relay package sanitization, and STRM raw scanning.
- **Anti-Year-As-Episode Parser & Range Guard (`scripts/lib/ft_naming.py`, `scripts/lib/ft_episode_naming.py`, `scripts/ft_filmly_normalizer.py`)**: Masks years (`19xx`/`20xx`), resolutions (`2160p`/`1080p`), framerates (`50fps`/`60fps`), bit-depth (`8bit`/`10bit`), and codecs (`H.264`/`H.265`) before numeric episode extraction; enforces `0 < episode < 1900` plus TMDB `number_of_episodes` ceiling checks and injects `(?!(?:19|20)\d{2}(?!\d))` into generated rename regexes so filenames such as `2026.2160p.WEB-DL.50fps.H.265.HDR.mp4` can never produce `S01E2026`.

## [1.2.0] - 2026-12-19

### Added
- **Unified Content Filter (`scripts/lib/ft_content_filter.py`)**: Configurable admission gate in `ft_policy.json` blocking TMDB genres `99` (Documentary), `10763` (News), `10764` (Reality), `10767` (Talk), short vertical micro-dramas, AI comic/short dramas, and N-in-1 compilations, with explicit `whitelist_titles` / `whitelist_tmdb_ids` / `blacklist_titles` / `blacklist_tmdb_ids` overrides and `[AI简中]` anti-false-positive protection.
- **Title Alias Expansion & Fresh Unrated Hot Drama Support**: Added `title_aliases` support (with strict year guard for short ambiguous aliases) and bounded freshly-aired unrated hot drama admission (`allow_unrated_hot_cn_tv`, `unrated_hot_cn_tv_daily_quota`, `tv_tier23_allow_ongoing_hot_cn`) in `ft_chart_sync.py`, `casx_autopilot.py`, and `ft_relay_pipeline.py`.
- **Decoupled Background Worker (`ft-worker`)**: Added `scripts/ft_worker.py`, `scripts/ft_scheduler_guard.py`, `docker/worker/Dockerfile`, and optional `--profile worker` service in `docker/docker-compose.yml` to decouple scheduled tasks from `ft-web` with single-owner locking (`FT_SCHEDULER_OWNER`).
- **Explicit Core vs Addons Boundary & Docs**: Added `configs/core.manifest.yaml`, `addons/manifest.yaml`, `docs/ADDONS.md`, `docs/GLOSSARY.md`, `SECURITY.md`, and `CHANGELOG.md`.
- **Runtime Import Smoke Test (`scripts/ft_import_smoke.py`)**: Verifies clean imports across `scripts/lib/`, `scripts/checks/`, worker/scheduler modules, and `web/backend/` in CI.

### Fixed
- **TMDB Subtitle-Edition Lookup (`scripts/lib/ft_tmdb.py`)**: Added base-title fallback for season/edition subtitles (e.g. `Title·SeasonSuffix`) so documentaries/reality shows with subtitle editions still resolve their canonical TMDB genre IDs; preserved `first_air_date` in lookup records.
- **Greater China Discovery & Cooldown Starvation (`scripts/casx_autopilot.py`)**: Fixed double-exclusion of Hong Kong / Taiwan / Macau dramas across `cn_tv` and `foreign_tv`; added scalar `rating` safety and cooldowns for `metadata_review` / `gate_rejected` / `variety_or_doc` / `content_filtered` / `pre2020` so unresolvable items cannot starve the `LIMIT=12` queue.
- **Relay Bad-Source Cooldown & Failed Transit Reclaim (`scripts/ft_relay_pipeline.py`, `scripts/ft_transit_gc.py`)**: Added 14-day permanent-failure source exclusion checking `last_error` / `reason` / `error` / `tried_sources`, immediate local + cloud transit directory cleanup on sanitize failure, and immediate GC reclaim of terminal `FAILED`/`PUBLISHED` transit folders when the pipeline lock is idle.
- **STRM Staging Leak Prevention (`scripts/ft_strm_publish.py`)**: Excluded `_incoming`, `_quarantine`, `.去重隔离`, and `stall-dup-*` staging directories during `_scan_raw`.
- **CI Cross-Service Port Uniqueness Bug (`.github/workflows/ci.yml`)**: Moved `seen = set()` outside the per-service loop so host port collisions across different services are properly caught; added `--profile worker` validation, worker Docker smoke test, and zero-skipped unittest enforcement.
- **Demo Loopback Binding (`README.md`)**: Tightened Demo Docker command from `-p 18080:8080` to `-p 127.0.0.1:18080:8080`.

## [1.1.2] - 2026-12-19
- Hardened single-file bind-mount `.env` atomic saves under non-root and Linux kernel `EBUSY`.
- Cleaned broken/private imports and aligned `FT_CLOUD_ROOT` and docs.

## [1.1.1] - 2026-12-18
- Polished healthcheck 53-item alignment, auth/config validation, and upstream notices.

## [1.1.0] - 2026-12-17
- Added Live mode smoke tests, honest UI status derivation, and writer lock inheritance.
