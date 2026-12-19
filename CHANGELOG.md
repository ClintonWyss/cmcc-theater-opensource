# Changelog

All notable changes to CMCC Cloud Theater are documented in this file.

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
