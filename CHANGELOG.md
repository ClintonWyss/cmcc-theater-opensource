# Changelog

All notable changes to CMCC Cloud Theater are documented in this file.

## [1.4.0] - 2026-12-24

### Added
- **Interactive First-Run Setup Wizard (`scripts/ft_setup_wizard.py`, `tests/test_setup_wizard.py`)**:
  - Zero-dependency Python 3.9+ CLI wizard covering all 72 `.env.example` keys with `--lang zh|en`, `--non-interactive --mode demo|core|full`, `--dry-run` redacted preview, strong random password/session secret generation, atomic `0600` `.env` writes with automatic timestamped backups, optional `ft_policy.json` bootstrap, and `--check [--json]` pre-flight validator (missing keys, placeholders, `0600` permissions, port conflicts, scheduler conflicts).
- **Bilingual Documentation & Top-15 Troubleshooting FAQ (`README.md`, `README_EN.md`, `docs/FAQ_TROUBLESHOOTING.md`, `tests/test_docs_v14_links.py`)**:
  - Added full English `README_EN.md`, Mermaid `flowchart LR` architecture diagram and 5-minute path selector in `README.md`, 15 grouped real-world troubleshooting recipes in `docs/FAQ_TROUBLESHOOTING.md`, and automated broken-link/privacy/Mermaid lint tests.
- **Full-Flow Offline Web Control Center E2E Suite (`tests/test_web_e2e_v14.py`)**:
  - Added 28 offline E2E smoke tests exercising Demo mode, isolated Live sandbox auth login/logout, security headers, trusted-proxy XFF boundaries, path-traversal fail-closed rejection, 53-check health matrix payloads, and secret-redaction guarantees.
- **Multi-Arch Docker Build CI & Compose Parity Tests (`.github/workflows/ci.yml`, `tests/test_docker_multiarch_ci.py`)**:
  - Added `docker-multiarch-build` CI matrix (`linux/amd64,linux/arm64` via QEMU + Buildx, no-push verification) for `ft-web` and `ft-worker`, `--env-file .env.example` Compose validation in CI, and 19 static/contract tests.

### Fixed & Hardened
- **`docker/docker-compose.playback-pilot.yml`**: Passed `FT_PLAYBACK_PILOT_PORT` into container environment so custom-port healthchecks probe the actual listening port instead of staying hardcoded to `9011`.
- **`docker/web/Dockerfile`**: Replaced `COPY package-lock.json*` + `npm ci || npm install` fallback with deterministic `COPY web/frontend/package-lock.json` and strict `npm ci`.

## [1.3.0] - 2026-12-24

### Added
- **Optional Multi-Drive Zero-Relay Pure-302 Gateway & Chase Engine (`multi-drive-gateway` addon)**:
  - Added `scripts/lib/ft_multidrive_catalog.py`, `scripts/ft_multidrive_gateway.py`, `scripts/ft_multidrive_ingest.py`, `scripts/ft_multidrive_chase.py`, and hardened read-only sidecar `docker/docker-compose.multidrive.yml` (parameterized via `lib/ft_env.py`, opt-in via `multidrive_strm` in `ft_policy.json`).
  - Supports zero-NAS-relay cloud ingest for secondary drives (GuangYa / 115), 10-minute unlimited fast-lane series chasing with soft deadline budgets (`time_budget_sec=340s`, 55s stop margin, incremental backoff persistence, per-run 115 dead-cookie fast-skip), automatic 139 failover, promote-to-139, and `/dl/auto/` cached-STRM fallback.
- **Fault-Injection & Security Regression Suites**: Added `tests/test_v130_fault_injection.py`, `tests/test_p2_auth_docker.py`, `tests/test_p2_locks_scheduler.py`, `tests/test_w8_4_security_p2.py`, and `tests/test_v130_multidrive_and_guards.py`.

### Fixed & Hardened
- **Tier-1 Dedup & Multi-Show Subfolder Identity Gate (`scripts/ft_relay_pipeline.py`, `scripts/lib/ft_llm_gate.py`)**:
  - `create_casx_tier1_task` now deduplicates against legacy savepaths using the `tmdb_id` field (not only `{tmdb-xxx}` in folder name), preserves `resolved_pdir_fid` (`pdir_fid`) during identity verification preview instead of stripping `?fid=` to share root, and evaluates top-3 ranked candidates in order.
  - Extended `heuristic_verify` deterministic wrong-title and variety-show mismatch guards from movies to TV series and anime using cross-episode common-character intersection so legitimate distinct episode titles are preserved while unrelated shows/variety packages are blocked fail-closed.
- **Placeholder `/dl/ph/` URL Isolation & Zero-Cache STRM Delivery (`scripts/ft_placeholder_replay.py`, `configs/nginx/mv-public-only.conf.template`)**:
  - Isolated future-episode placeholder URLs under `/dl/ph/` (with gateway fallback to published real arrivals) and added `Cache-Control: no-store, no-cache, must-revalidate, max-age=0` on `/dav/` WebDAV responses so players never serve stale cached unaired clips after a real episode lands.
- **Security, Locks & Scheduler Hardening (P2-4 / P2-5 / W3-1)**:
  - Hardened trusted-proxy `X-Forwarded-For` parsing, Docker secret hygiene, SSRF redirect validation, atomic `.env` lock handling, relay URL/path sanitization, shared `_fill/locks` with `O_NOFOLLOW`, `ft_scheduler_guard` in `ft_job.py`, and global `writer.lock` enforcement on write paths.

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
