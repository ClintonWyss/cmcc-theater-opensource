# Deployment Guide

## Prerequisites

- Linux host / NAS (single-host deployment) with Docker Engine & Docker Compose v2
- Independent third-party open-source upstream container images pinned in `docker/docker-compose.yml` (`ozoo0/cloud-auto-save-x:v1.0.9` [AGPL-3.0], `openlistteam/openlist:v4.2.10` [AGPL-3.0], `gdy666/lucky:v3.8.1` [MIT], and `ghcr.io/fish2018/pansou-web` [MIT]; see [`THIRD_PARTY_NOTICES.md`](../THIRD_PARTY_NOTICES.md))
- Python 3.10+ on the host for scheduled Cron orchestration (standard library only — no third-party pip dependencies required for core scripts)
- `curl`, `sqlite3`, `flock`, `xz`, `age` (for encrypted backups), and `ffprobe` (optional, for quality probes)
- Public IPv4/IPv6 with TLS certificate & reverse proxy (e.g., Lucky v3, Caddy, or Nginx)

## Step 1: Configure Environment & Policy

```bash
cp .env.example .env
chmod 600 .env
# Edit .env with your own domains, LAN IP, ports, and TMDB API key

cp configs/policy/ft_policy.example.json ft_policy.json
cp configs/llm.env.example .llm_env && chmod 600 .llm_env   # Optional LLM gate
```

### Policy File (`ft_policy.json`) Key Matrix

`ft_policy.json` is gitignored and loaded from the repository root by default; `scripts/lib/ft_content_filter.py` also honors `FT_POLICY_PATH` when set. Copy `configs/policy/ft_policy.example.json` and adjust thresholds as needed.

| Block / Key | Default (example) | Purpose |
|---|---|---|
| `content_filter.enabled` | `true` | Master switch for the unified content admission filter (v1.2.0) |
| `content_filter.blocked_genre_ids` | `[99, 10763, 10764, 10767]` | Blocked TMDB genres: Documentary, News, Reality, Talk |
| `content_filter.preserve_anime_without_variety` | `true` | Keep anime (genre 16) unless it also carries reality (`10764`) or talk (`10767`) genres |
| `content_filter.whitelist_titles`, `whitelist_tmdb_ids`, `blacklist_titles`, `blacklist_tmdb_ids`, `blocked_keywords` | `[]` | Operator overrides; whitelist takes precedence over blacklist and genre blocks |
| `title_aliases` | `{"Sample Show Canonical": ["Sample Show Working Title"]}` | Canonical title -> alternate titles used by discovery/search with strict year guards (v1.2.0) |
| `hash_dedup.enabled` | `true` | Master switch for 3-layer SHA-256 full-tree dedup and cloud staging TTL GC (v1.2.2) |
| `hash_dedup.staging_ttl_days` | `7` | Reclaim orphan staging units older than N days when no active relay/CASX reference exists |
| `hash_dedup.protect_restricted_review` | `true` | Preserve unique unpromoted restricted-review replacement files during TTL GC |
| `hash_dedup.include_non_video` | `false` | Only video files participate in exact-hash dedup unless enabled |
| `hash_dedup.workers` | `4` | Concurrent 139 directory listing workers (clamped to 1-6) |
| `relay_pipeline.enabled`, `allowed_providers`, `daily_write_limit_gib`, `min_free_pause_gib`, `min_free_resume_gib`, `tertiary_daily_max_jobs`, `night_window_start`, `night_window_end`, `chunk_size_mib` | `true`, `["139","secondary","115"]`, `150`, `100`, `150`, `5`, `00:15`, `06:30`, `100` | Optional multi-cloud relay guardrails (disk hysteresis, daily write cap, night window, chunk size) |
| `relay_pipeline.quality_gate.*` | see example | Rating/vote admission thresholds: `movie_cn_min_rating`, `movie_foreign_min_rating`, `movie_min_votes`, `tv_cn_min_rating`, `tv_foreign_min_rating`, `allow_unrated_movie`, `allow_unrated_hot_cn_tv`, `unrated_hot_cn_tv_max_age_days` |
| `relay_pipeline.auto_approve.*` | see example | Auto-approval thresholds/quotas: `enabled`, `tv_cn_min_rating`, `tv_foreign_min_rating`, `exclude_micro_drama`, `tv_tier1_auto_chase`, `tv_tier23_completed_only`, `allow_unrated_hot_cn_tv`, `unrated_hot_cn_tv_daily_quota`, `tv_tier23_allow_ongoing_hot_cn`, `tv_tier23_ongoing_daily_quota` |
| `backup_enabled`, `manifest_export_enabled`, `offsite_config_backup_enabled` | `false`, `false`, `true` | Backup/export feature switches |
| `content_audit_limit`, `content_audit_budget_seconds`, `content_audit_missing_outcome_percent`, `content_audit_workers`, `content_audit_max_age_hours`, `content_recheck_hours`, `snapshot_max_age_hours` | see example | Content audit budget and freshness thresholds |
| `preserve_future_placeholders`, `playback_auth_migration`, `ld_listener_enabled`, `tglistener_auto_movie_enabled`, `autopilot_movie_discovery_enabled`, `api139_daily_soft_budget` | see example | Placeholder, listener, discovery, and 139 API soft-budget switches |
| `library_audit_collection_prefixes`, `content_restricted_ack`, `variant_retention_registry`, `stale_gap_review_registry` | see example | Collection prefixes and operator acknowledgement/retention registries |

## Step 2: Render Hardened Nginx Gateway Config

```bash
bash configs/nginx/render-nginx.sh
```

This generates `nginx-public/mv-public-only.conf` (computing the exact Base64 Basic Auth prefix for `FT_WEBDAV_READONLY_USER`) and initializes `nginx-public/public-deny.inc`.

## Step 3: Start Core Services

```bash
mkdir -p data dav-data strm strm_raw nasfile logs/nginx _fill \
         runtime/openlist/data runtime/pansou/data runtime/_ft_transit
chmod 700 runtime/_ft_transit

docker compose -f docker/docker-compose.yml --env-file .env up -d --build
# Optional: include edge reverse proxy profile
# docker compose -f docker/docker-compose.yml --env-file .env --profile edge up -d
```

### Optional: Enable Decoupled Background Worker (`ft-worker`)

The optional `ft-worker` container runs allowlisted periodic maintenance jobs outside `ft-web` and requires `ft_policy.json` plus the shared `ft-net` network:

```bash
docker compose -f docker/docker-compose.yml --env-file .env --profile worker up -d --build
docker compose -f docker/docker-compose.yml --env-file .env --profile worker ps
docker exec ft-worker python3 /app/scripts/ft_worker.py --health --json
```

- Scheduler ownership: set `FT_SCHEDULER_OWNER=worker` in `.env` when `ft-worker` owns scheduled jobs (`host` is the default; `disabled` makes `ft-worker` yield every cycle). `ft-worker` checks this flag via `scripts/ft_scheduler_guard.py` and writes `_fill/scheduler.lock`, `_fill/scheduler_owner.json`, and `_fill/worker_heartbeat.json`.
- Important: host cron (`configs/cron/crontab.example` / `scripts/ft_job.py`) does not consult `FT_SCHEDULER_OWNER`. When switching to `worker`, disable or remove the host crontab entries first to avoid duplicate scheduled execution.
- Worker polling: `FT_WORKER_INTERVAL_SEC` (default `900`, minimum `30`).
- Allowlisted jobs (`FT_WORKER_JOBS`, default `healthcheck,transit_gc`): `healthcheck`, `transit_gc`, `hash_dedup`, `chart_sync`, `strm_publish`, `naming_audit`. Unknown job names fail fast at startup.
- Container healthcheck: `python3 /app/scripts/ft_worker.py --health` (exit 0 when `_fill/worker_heartbeat.json` is fresh, 1 otherwise).

### Optional: Build Panic-Fixed PanSou Image

If you encounter concurrent channel-close panics in upstream PanSou, apply `docker/pansou/panicfix/plugin-close-once.patch` when building from source, or place the compiled binary alongside `docker/pansou/panicfix/Dockerfile` and set `FT_PANSOU_IMAGE` in `.env`.

### Optional: Enable Isolated Playback Pilot Sidecar (`/pilot/`)

```bash
mkdir -p playback-pilot/runtime
python3 scripts/ft_playback_pilot.py --registry playback-pilot/runtime/registry.json init
docker compose -f docker/docker-compose.playback-pilot.yml --env-file .env up -d
```

## Step 4: Configure Container Accounts & Local Secret Files

Create restricted (`chmod 600`) local runtime credential files (all excluded by `.gitignore`):

1. **`.admin_pw` (CASX admin password)**
   - Visit `http://127.0.0.1:${FT_CASX_PORT}` after Step 3 to complete first-run setup (or check `docker logs cloud-auto-save-x` for the initial `admin` password).
   - Store the single-line password locally:
     ```bash
     printf '%s\n' '<YOUR_CASX_ADMIN_PASSWORD>' > .admin_pw && chmod 600 .admin_pw
     ```
   - Host scripts (`scripts/lib/ft_clients.py` `CasxClient.login()`) read `.admin_pw` to authenticate against `POST ${FT_CASX_URL}/auth/login` and automatically cache `.session_token` (`0600`).

2. **`${FT_OPENLIST_DIR}/.admin-password` and `.openlist_token` (OpenList backend credentials)**
   - Obtain or reset the backend `openlist` admin password:
     ```bash
     # Inspect initial generated password, or explicitly set a new one:
     docker exec openlist ./openlist admin set '<YOUR_OPENLIST_ADMIN_PASSWORD>'
     mkdir -p "${FT_OPENLIST_DIR:-runtime/openlist}"
     printf '%s\n' '<YOUR_OPENLIST_ADMIN_PASSWORD>' > "${FT_OPENLIST_DIR:-runtime/openlist}/.admin-password"
     chmod 600 "${FT_OPENLIST_DIR:-runtime/openlist}/.admin-password"
     ```
   - Initialize `.openlist_token` (cached JWT used by `scripts/lib/ft_clients.py` and `scripts/lib/ft_139_uploader.py`, auto-refreshed on HTTP 401 via `POST ${FT_OPENLIST_URL}/api/auth/login`):
     ```bash
     python3 -c 'import sys; sys.path.insert(0, "scripts"); from lib.ft_clients import OpenListClient; OpenListClient().login(); print("openlist_token ready")'
     chmod 600 .openlist_token
     ```

3. **`.webdav_probe_auth` and `.backup_age_recipient`**
   - `.webdav_probe_auth` (`chmod 600`) — `<FT_WEBDAV_READONLY_USER>:<password>` for `ft_p0_probe.py` read-only media checks.
   - `.backup_age_recipient` (`chmod 600`) — `age1...` public key (generated offline on your control node via `age-keygen`).

Inside `ft-webdav` (`http://127.0.0.1:${FT_WEBDAV_PORT}`):
1. Mount local storage `/data` (which maps `./strm:ro`) at mount path `${FT_CLOUD_ROOT}`.
2. Create the dedicated read-only user matching `FT_WEBDAV_READONLY_USER` with `base_path = ${FT_CLOUD_ROOT}` and WebDAV Read permission only.
3. Disable guest access and remove write permissions.

### Optional: Multi-Cloud Relay Mounts (115 / GuangYa)

By default, the system runs against China Mobile Cloud Drive (`/139`) only. Optional host-side fallback relay scripts (`scripts/ft_relay_pipeline.py`, `scripts/ft_offline_waterfall.py`) also support **115 Cloud Drive** (`/115`) and **GuangYa Cloud Drive** (`guangya`, mounted at `/guangya` in OpenList) when you explicitly add those storage mounts inside backend `openlist`. If `/guangya` or `/115` is not mounted, those relay branches remain inactive.

## Step 5: Configure Edge Reverse Proxy

Import or mirror `configs/reverse-proxy/lucky-rules.example.json` in your TLS gateway (Lucky / Caddy / Nginx):
- Forward `${FT_MV_DOMAIN}:${FT_PUBLIC_PORT}` -> `http://${FT_HOST_LAN_IP}:${FT_CASX_PORT}`
- Forward `${FT_DAV_DOMAIN}:${FT_PUBLIC_PORT}` -> `http://${FT_HOST_LAN_IP}:${FT_CASX_PORT}`
- Enable TLS 1.2+, preserve `Host` header, forward `X-Forwarded-For` and `X-Forwarded-Proto: https`, and configure regional/LAN allowlists as needed.

## Step 6: Install Scheduled Jobs & Verify Health

```bash
# Review and adjust FT_BASE_DIR in configs/cron/crontab.example, then install:
crontab configs/cron/crontab.example

# Run initial read-only verification:
python3 scripts/ft_healthcheck.py
python3 scripts/ft_p0_probe.py --dry
python3 scripts/ft_hash_dedup.py --dry-run --json   # read-only 3-layer hash dedup + staging GC plan
```

> Scheduler ownership: install the host crontab only when `FT_SCHEDULER_OWNER=host` (default). When using the `ft-worker` container (`--profile worker`, `FT_SCHEDULER_OWNER=worker`), remove or disable the host crontab entries first; host cron wrappers do not read `FT_SCHEDULER_OWNER`.

## Step 7: Disaster Recovery Verification

```bash
# Verify encrypted backup offline without touching production:
bash scripts/dr_restore.sh --verify _backup/export/ft-backup-YYYYMMDD-HHMMSS.tar.xz.age --key-file /path/to/age-key.txt
```

## Optional Control-Node & Advanced Environment Variables

These variables are optional or control-node/advanced-only. Defaults are used when unset; never place real secrets in tracked files.

| Variable | Default | Scope / Purpose |
|---|---|---|
| `FT_WEB_BIND_HOST` | `0.0.0.0` | Bind address for direct `python -m web.backend.main` runs (container image defaults to `0.0.0.0`) |
| `FT_WEB_LOGIN_MAX_ATTEMPTS` / `FT_WEB_LOGIN_WINDOW_SEC` / `FT_WEB_LOGIN_LOCKOUT_SEC` / `FT_WEB_RATE_LIMIT_MAX_KEYS` | `5` / `60` / `60` / `4096` | Optional Web Console login rate-limit tuning (`web/backend/auth.py`) |
| `FT_POLICY_PATH` | `<FT_BASE_DIR>/ft_policy.json` | Optional policy JSON override for `scripts/lib/ft_content_filter.py` |
| `FT_JOBS_DB` | `<FT_BASE_DIR>/_fill/jobs.db` | Job ledger SQLite path for `scripts/ft_job.py` |
| `FT_HEALTH_JSON_DEFAULT` | `/tmp/ft_health.json` | Default `ft_healthcheck.py --json` output path when no path argument is given |
| `FT_RELAY_TMP_DIR` | `<FT_BASE_DIR>/_relay_tmp` | Optional temporary directory for relay helpers (`scripts/lib/ft_env.py`) |
| `FT_WEBDAV_MEDIA_PREFIX` | `/dav/` | WebDAV probe media prefix for `scripts/ft_p0_probe.py` |
| `FT_HOST_SYSTEMD_TIMERS` | *(empty)* | Comma-separated optional host systemd timer units checked by platform healthcheck item 50 |
| `FT_PILOT_REGISTRY` / `FT_PILOT_CDN_HOSTS` / `FT_CASX_BACKEND_HOST` / `FT_CASX_BACKEND_PORT` | `/data/registry.json` / built-in CDN host list / `cloud-auto-save-x` / `9000` | Playback pilot sidecar registry path, allowed CDN host override, and internal CASX backend target |
| `FT_CLIENT_HOME` / `FT_CLIENT_CONFIG` | `~/.cmcc-theater` / `<FT_CLIENT_HOME>/config/client-ops.json` | Control-node CLI state directory and config file |
| `FT_AGE_KEY_FILE` / `FT_ENC_PASSPHRASE_FILE` / `FT_AGE_KEY_CMD` / `FT_GH_TOKEN` | *(empty)* | Control-node decryption key file/passphrase file/command and runtime-only GitHub token; keep offline, never commit |
| `FT_OPENLIST_ADMIN_PW` | *(empty)* | Optional control-node override for `cloud_session_check.py`; prefer a `0600` password file |
| `FT_CLOUD_PROBE_PATHS` | `/139/家庭影院` | Comma-separated OpenList mount paths checked by `scripts/client/cloud_session_check.py` |
| `FT_CASX_SUGGESTION_SOURCES` | `pansou,net` | Search suggestion sources for `ft_feishu_vod.py` / `casx_autopilot.py` |
| `FT_SSH_HOST` / `FT_PLAYER_CLI` / `FT_SCRAPER_LAUNCH_LABEL` / `FT_BMH_RUN_DEADLINE` | `theater-nas` / `/Applications/Filmly.app/Contents/MacOS/bmh` / `com.example.cmcc-theater.player-scrape` / runtime epoch | Optional macOS player auto-scrape control-node settings (`scripts/client/player_auto_scrape.sh`) |
| `FT_DEPLOY_PROD` / `FT_DEPLOY_WT` | `${FT_BASE_DIR:-<repo>}` / `${FT_DEPLOY_PROD}-worktree` | Worktree deployment helper paths (`scripts/ft_deploy_worktree.sh`) |
| `FT_PATROL_WATCHLIST` / `FT_RSS_FEED_URL` / `FT_139_PERSONAL_HOST` | *(empty)* / *(empty)* / `https://personal-kd-njs.yun.139.com/hcy` | Optional patrol watchlist, RSS listener feed URL, and 139 API host override |
| `FT_ENV_FILE`, `FT_PROJECT_ROOT`, `FT_WRITER_OWNER`, `FT_PIPELINE_ACTIVE`, `FT_JOB_NAME`, `FT_E2E_URL`, `FT_E2E_SCREENSHOT_DIR`, `FT_HC_NO_LOCK`, `FT_HC_REEXEC`, `FT_JSON_BEGIN`, `FT_PLACEHOLDER_RESULT`, `FT_RECORD_API139_TEST`, `FT_NATIVE_PREVIEW_*` | internal | Runtime/test-only plumbing set by scripts or tests; not user configuration |
