# System Contract (`SYSTEM_CONTRACT.md`)

> **Purpose**: Standard runtime interface specification for the **CMCC Cloud Theater** engine, designed as the stable backend contract for **Phase 2 Native Web Management Console** development.
>
> All configuration values flow from `.env` via `scripts/lib/ft_env.py` (stdlib-only, zero external dependencies). Web APIs should either import `scripts/lib/` directly or invoke the CLI entrypoints below using argument arrays (never shell string interpolation).

---

## 1. Core Environment Variables (`.env`)

All scripts load `.env` automatically from `FT_ENV_FILE` or `<FT_BASE_DIR>/.env` via `scripts/lib/ft_env.py`. Process-level environment variables always override `.env`.

| Variable | Default | Scope | Description |
|---|---|---|---|
| `FT_BASE_DIR` | `<repo_root>` | Global | Absolute deployment root directory |
| `FT_STATE_DIR` | `${FT_BASE_DIR}/_fill` | Global | Runtime state snapshots, ledgers, and alert outbox |
| `FT_DATA_DIR` | `${FT_BASE_DIR}/data` | CASX | CASX SQLite (`app.db`, `dl302.db`) and secret files |
| `FT_STRM_RAW_DIR` | `${FT_BASE_DIR}/strm_raw` | STRM | Staging STRM output written by CASX container |
| `FT_STRM_PUB_DIR` | `${FT_BASE_DIR}/strm` | STRM | Published read-only STRM library served via `ft-webdav` |
| `FT_TRANSIT_DIR` | `${FT_BASE_DIR}/runtime/_ft_transit` | Relay | Isolated multi-cloud download/upload staging (`0700`) |
| `FT_OPENLIST_DIR` | `${FT_BASE_DIR}/runtime/openlist` | OpenList | Backend OpenList mount data root |
| `FT_PANSOU_DIR` | `${FT_BASE_DIR}/runtime/pansou` | PanSou | PanSou search engine data root |
| `FT_LUCKY_DIR` | `${FT_BASE_DIR}/runtime/lucky` | Edge Proxy | Optional Lucky reverse-proxy config root |
| `FT_HOST_LAN_IP` | `127.0.0.1` | Network | Host LAN IPv4 for internal binding & Nginx `set_real_ip_from` |
| `FT_CASX_URL` | `http://127.0.0.1:5115/api` | API | Internal CASX REST API base URL |
| `FT_OPENLIST_URL` | `http://127.0.0.1:5245` | API | Internal OpenList backend API base URL |
| `FT_WEBDAV_URL` | `http://127.0.0.1:5246` | API | Dedicated rootless `ft-webdav` health & WebDAV upstream |
| `FT_PANSOU_URL` | `http://127.0.0.1:17080` | API | Local PanSou search API base URL |
| `FT_MV_DOMAIN` | `mv.example.com` | Public | Public hostname for `/dl/*` (302 CDN redirect) & `/pilot/*` |
| `FT_DAV_DOMAIN` | `dav.example.com` | Public | Public hostname for read-only `/dav/*` WebDAV |
| `FT_PUBLIC_PORT` | `8443` | Public | External HTTPS port exposed by edge reverse proxy |
| `FT_PUBLIC_SCHEME` | `https` | Public | Public URL scheme (`https` recommended) |
| `FT_WEBDAV_READONLY_USER` | `media_reader` | Public | Only WebDAV Basic-Auth username permitted on `FT_DAV_DOMAIN` |
| `FT_CLOUD_ROOT` | `/家庭影院` | Cloud | Root media folder path in CMCC 139 Cloud Drive |
| `FT_CLOUD_MOUNT_139` | `/139` | Cloud | OpenList mount prefix for CMCC 139 drive |
| `FT_TMDB_API_KEY` | *(empty)* | Metadata | TMDB v3 API key for airing schedule, NFO & sync |
| `FT_LLM_API_KEY` | *(empty)* | Optional | OpenAI-compatible key for LLM title/media verification gate |
| `FT_LLM_URL` | `https://api.openai.com/v1/chat/completions` | Optional | LLM completion endpoint |
| `FT_LLM_MODEL` | `gpt-4o-mini` | Optional | LLM model identifier |
| `FT_TG_CHANNELS` | *(empty)* | Discovery | Comma-separated public channel names for `ft_tglistener.py` |
| `FT_BULK_SEEDS_FILE` | *(empty)* | Discovery | Path to optional external JSON seed file for `casx_bulk.py` |
| `FT_NOTIFY_TARGET` | *(empty)* | Alerts | Destination chat/channel ID for client alert relay |
| `FEISHU_APP_ID` / `FEISHU_APP_SECRET` | *(empty)* | Alerts | Runtime-only Feishu app credentials on control node |
| `FT_WEB_PORT` | `8080` | Web Console | Single-port FastAPI + React SPA binding port |
| `FT_WEB_ADMIN_USER` | `admin` | Web Console | Admin username for HttpOnly Session Cookie login |
| `FT_WEB_ADMIN_PASSWORD` | *(empty)* | Web Console | Admin password (unset in LIVE mode enforces fail-closed read-only write gate) |
| `FT_WEB_SESSION_SECRET` | *(empty)* | Web Console | HMAC-SHA256 signing secret for `ft_web_session` cookies |
| `FT_WEB_DEMO_MODE` | `false` | Web Console | Enables zero-NAS high-fidelity DEMO preview (`true` / `false`) |
| `FT_WEB_BIND_HOST` | `0.0.0.0` | Web Console | Bind address for direct `python -m web.backend.main` runs (container image defaults to `0.0.0.0`) |
| `FT_WEB_LOGIN_MAX_ATTEMPTS` / `FT_WEB_LOGIN_WINDOW_SEC` / `FT_WEB_LOGIN_LOCKOUT_SEC` / `FT_WEB_RATE_LIMIT_MAX_KEYS` | `5` / `60` / `60` / `4096` | Web Console | Optional login sliding-window rate-limit tuning |
| `FT_SCHEDULER_OWNER` | `host` | Scheduler | `host` (default) / `worker` (`ft-worker` container) / `disabled`; enforced by `ft_worker.py` via `ft_scheduler_guard.py` (host cron does not consult it) |
| `FT_WORKER_INTERVAL_SEC` | `900` | Scheduler | `ft-worker` polling interval in seconds (minimum `30`) |
| `FT_WORKER_JOBS` | `healthcheck,transit_gc` | Scheduler | Comma-separated allowlisted jobs: `healthcheck`, `transit_gc`, `hash_dedup`, `chart_sync`, `strm_publish`, `naming_audit` |
| `FT_POLICY_PATH` | `<FT_BASE_DIR>/ft_policy.json` | Policy | Optional policy JSON override for `scripts/lib/ft_content_filter.py` |
| `FT_JOBS_DB` | `<FT_BASE_DIR>/_fill/jobs.db` | Observability | Job ledger SQLite path for `scripts/ft_job.py` |
| `FT_HEALTH_JSON_DEFAULT` | `/tmp/ft_health.json` | Health | Default `ft_healthcheck.py --json` output path when no path argument is given |
| `FT_DNS_PRIMARY` / `FT_DNS_SECONDARY` | `223.5.5.5` / `119.29.29.29` | Network | Container DNS servers (docker-compose) |
| `FT_CASX_PORT` / `FT_OPENLIST_PORT` / `FT_WEBDAV_PORT` / `FT_PANSOU_PORT` / `FT_PLAYBACK_PILOT_PORT` / `FT_PROXY_ADMIN_PORT` | `5115` / `5245` / `5246` / `17080` / `9011` / `16601` | Ports | Host/internal service ports |
| `FT_CASX_ORIGIN` / `FT_PANSOU_EDGE_URL` | `http://127.0.0.1:${FT_CASX_PORT}` / *(empty)* | API | CASX root URL override and optional remote PanSou fallback |
| `FT_WEBDAV_USER_B64_PREFIX` / `FT_TRUSTED_PROXY_IP` | auto-computed / *(empty)* | Gateway | Nginx Basic-Auth prefix and trusted proxy IP/CIDR |
| `FT_CLOUD_MOUNT_SECONDARY` / `FT_CLOUD_MOUNT_TERTIARY` / `FT_139_ACCOUNT_NAME` | `/secondary_cloud` / `/115` / `CMCC-139-Main` | Cloud | Optional relay mount prefixes and 139 display label |
| `FT_PANSOU_IMAGE` / `FT_PANSOU_CHANNELS` / `FT_PANSOU_PLUGINS` | `ghcr.io/fish2018/pansou-web:latest` / *(empty)* / *(empty)* | Search | PanSou image and channel/plugin configuration |
| `FT_NET_IFACE` / `FT_IPV6_SUFFIX` / `FT_IPV6_PROBE_TARGETS` / `FT_IPV6_COOLDOWN_FILE` / `FT_IPV6_COOLDOWN_SEC` | `eth0` / *(empty)* / `2400:3200::1,2400:3200:baba::1` / `/run/cmcc-theater-ipv6-guard.last_rebind` / `180` | IPv6 Guard | Optional host IPv6 guard settings |
| `FT_PROXY_ADMIN_URL` | `http://127.0.0.1:${FT_PROXY_ADMIN_PORT}` | Edge Proxy | Optional Lucky admin URL override |

Additional control-node and advanced variables (`FT_CLIENT_HOME`, `FT_CLIENT_CONFIG`, `FT_AGE_KEY_FILE`, `FT_ENC_PASSPHRASE_FILE`, `FT_GH_TOKEN`, `FT_OPENLIST_ADMIN_PW`, `FT_HOST_SYSTEMD_TIMERS`, `FT_PILOT_REGISTRY`, `FT_PILOT_CDN_HOSTS`, `FT_CASX_BACKEND_HOST`, `FT_CASX_BACKEND_PORT`, `FT_RELAY_TMP_DIR`, `FT_WEBDAV_MEDIA_PREFIX`, etc.) are documented in [`DEPLOYMENT.md`](DEPLOYMENT.md#optional-control-node--advanced-environment-variables). Internal/test-only variables (`FT_ENV_FILE`, `FT_PROJECT_ROOT`, `FT_WRITER_OWNER`, `FT_PIPELINE_ACTIVE`, `FT_JOB_NAME`, `FT_E2E_*`, `FT_HC_*`, `FT_NGINX_OUT_DIR`, `FT_CASX_CONTAINER`, `FT_NATIVE_PREVIEW_*`) are set by scripts or tests and are not user configuration.

---

## 2. Service Topology & Internal Endpoints

| Service | Container | Internal Bind | Health Endpoint | Role |
|---|---|---|---|---|
| **CASX + Nginx** | `cloud-auto-save-x` | `${FT_HOST_LAN_IP:-127.0.0.1}:${FT_CASX_PORT:-5115}` | `GET /api/health` | Auto-save engine, raw STRM generator, `/dl/*` 302 gateway (internal CASX backend `:9000`) |
| **Read-Only WebDAV** | `ft-webdav` | `127.0.0.1:${FT_WEBDAV_PORT:-5246}` | `GET /ping` (`pong`) | Rootless OpenList mounting `./strm:/data:ro` exclusively |
| **Cloud Backend** | `openlist-theater` | `${FT_HOST_LAN_IP:-127.0.0.1}:${FT_OPENLIST_PORT:-5245}` | `GET /ping` (`pong`) | Cloud drive mounts (`/139`, secondary, `/115`) & API |
| **Resource Search** | `pansou` | `${FT_HOST_LAN_IP:-127.0.0.1}:${FT_PANSOU_PORT:-17080}` | `GET /api/health` | Multi-channel search aggregation |
| **Playback Pilot** | `ft-playback-pilot` | `ft-net:9011` *(internal only)* | `GET /healthz` | Revocable per-device playback token sidecar |
| **Web Console** | `ft-web` | `${FT_HOST_LAN_IP:-127.0.0.1}:${FT_WEB_PORT:-8080}` | `GET /api/health` | Native single-port FastAPI + React SPA operations console |
| **Background Worker** *(opt)* | `ft-worker` | `ft-net` *(internal only, no published ports)* | `python3 /app/scripts/ft_worker.py --health` | Optional decoupled scheduler (`--profile worker`), `FT_SCHEDULER_OWNER` + `_fill/scheduler.lock` |
| **Edge Proxy** *(opt)* | `lucky-edge` | host network `:${FT_PUBLIC_PORT}` | `GET /` on `:${FT_PROXY_ADMIN_PORT:-16601}` | TLS termination, DDNS, CN+LAN geo-allowlist |

---

## 3. Unified Exit Code Semantics

All scheduled jobs and Web API wrappers **MUST** interpret exit codes consistently:

| Exit Code | Meaning | Web Console / Alert Behavior |
|---|---|---|
| `0` | Success / Clean (no findings) | Mark job `ok` |
| `1` | Script failure / unhandled runtime error | Mark job `error`, inspect `err_tail` in `_fill/jobs.db` |
| `2` | Audit completed cleanly **with findings** | NOT a crash — parse structured JSON report and display findings |
| `75` | Lock busy (`flock` non-blocking contention) | Normal concurrency deferral; do not raise P0 outage |
| `78` | Fail-closed safety block (missing confirmation/binding) | Display safety block message to operator |
| `124` | Execution timeout (process group terminated cleanly) | Alert if recurring (`>=2` timeouts within 24h) |

---

## 4. Script CLI Entrypoints (Web API Mapping Reference)

### 4.1 Job Runner & Orchestration
- `python3 scripts/ft_job.py --name <job> --every <min> [--lock <path>] [--timeout <sec>] [--finding-rc 2] -- <cmd...>`
  - Unified wrapper: manages `flock`, process-group timeout (`SIGTERM -> SIGKILL`), and records run telemetry (`rc`, `duration`, `err_tail`) into `_fill/jobs.db`.
- `python3 scripts/ft_morning_pipeline.py`
  - Daily serial+parallel maintenance DAG (maintain → dedup → `2b.hash_dedup_gc` → archive → placeholders → 139 snapshot → patrol → audits → healthcheck).
- `python3 scripts/ft_worker.py [--once] [--dry-run] [--health] [--jobs <csv>] [--interval <sec>] [--json]`
  - Optional `ft-worker` container scheduler: runs allowlisted jobs (`healthcheck`, `transit_gc`, `hash_dedup`, `chart_sync`, `strm_publish`, `naming_audit`) under `_fill/scheduler.lock` and writes `_fill/worker_heartbeat.json`; `--health` checks heartbeat freshness.
- `python3 scripts/ft_scheduler_guard.py --caller {host|worker} [--json]`
  - Single-owner guard for `FT_SCHEDULER_OWNER` (`host` / `worker` / `disabled`); exits `0` when allowed, `78` when blocked. Honored by `ft_worker.py`; host cron does not call it automatically.

### 4.2 Health Checks, Probes & Alerting
- `python3 scripts/ft_healthcheck.py [--json [output_path]]`
  - Read-only 53-item modular health check (`scripts/checks/{core,library,ops,platform}_checks.py`: 20 core + 9 library + 6 ops + 18 platform; emits 5-module `source_sha256`).
- `python3 scripts/ft_p0_probe.py [--dry] [--with-302] [--no-recheck]`
  - Bounded 5-minute P0 liveness probe: CASX `/api/health`, `ft-webdav` `/ping` + `/dav/` auth gate + PROPFIND/Range GET, IPv6 TLS (`mv` + `dav`), and real STRM `302 -> 139 CDN` 64 KiB Range 206 verification (with restricted-clip SHA-256 detection).
- `python3 scripts/ft_nas_alert.py [--from-cache]`
  - Runs self-heal actions first, applies P0/P1/P2 debounce rules, writes `_fill/nas_alert_state.json` and `_fill/personal_feishu_outbox.json`. Zero external network credentials required on server.
- `python3 scripts/ft_content_audit.py [--ack-path "<rel_path>"]`
  - Rotating bounded real-media Range probe across the STRM library with restricted-file detection and acknowledgement tracking.
- `python3 scripts/ft_weekly_report.py --stdout | --send`
  - Generates Markdown/card summary of library growth, viewing stats, coverage, and self-heal history.
- `python3 scripts/client/cloud_session_check.py`
  - Outputs single-line JSON checking OpenList auth, configured cloud mount paths, and disk free watermark.

### 4.3 Dual-Buffer STRM Publishing & Public Edge Guards
- `python3 scripts/ft_strm_publish.py`
  - **Single writer** for `strm_raw/ -> strm/`. Enforces strict single-line HTTPS URL validation, percent-encoding normalization, anti-mass-delete circuit breaker (`>max(30, 2%)` or category drop `>50%`), zero-rewrite mtime preservation, and future-episode placeholder coordination.
- `python3 scripts/ft_strm_guard.py [--accept-rename]`
  - Monitors published STRM integrity & high-watermarks; automatically restores from `last_good` snapshot and writes `_fill/strm_publish_paused.json` on mass-delete/corruption anomalies.
- `python3 scripts/ft_strm_recover.py [--apply]`
  - Detects and repairs missing STRM files for recent successful transfers.
- `python3 scripts/ft_public_ban.py`
  - Tails `/var/log/nginx/public-audit.log` (bounded reverse chunk read), aggregates IPv4 `/32` and public IPv6 `/64`, auto-bans `401/403/404/429/dl302` abuse into `nginx-public/public-deny.inc` (24h TTL) and reloads Nginx.
- `python3 scripts/ft_minute_guards.py`
  - 1-minute scheduler combining `ft_public_ban.py` and `ft_strm_publish.py`.
- `python3 scripts/ft_playback_pilot.py --registry <path> {init|bind|issue|revoke|status|export|serve}`
  - Manages revocable per-device playback capability tokens and runs the isolated `/pilot/` sidecar HTTP server.

### 4.4 Auto-Save, Watchdog, Gap Healing & Multi-Cloud Relay
- `python3 scripts/ft_watchdog.py [--no-spawn-subjobs]`
  - Active series episode update detector with source signature caching and bounded backoff.
- `python3 scripts/ft_multisrc.py [--apply] [--only <task_id>] [--limit 25] [--allow-dead-cur] [--allow-stalled]`
  - Automatic 139 share source switcher with quality guard and 7-day negative candidate cache.
- `python3 scripts/ft_stall_audit.py [--quiet]` & `python3 scripts/ft_stall_remediate.py`
  - Cross-checks enabled & auto-stalled tasks against live TMDB aired episode counts (detecting middle episode gaps `1..official`) and queues clean 139 switch or multi-cloud relay remediation.
- `python3 scripts/ft_chart_sync.py [--auto-enqueue] [--notify] [--json]`
  - Chart-driven discovery, TMDB dedup, and 3-cloud availability probe.
- `python3 scripts/ft_relay_pipeline.py {self-test|plan|enqueue|run-once|run-night-window|status} [--execute] [--dry-run] [--json]`
  - Controlled 3-cloud relay pipeline (139 direct → secondary → 115 low-frequency fallback) via isolated `FT_TRANSIT_DIR` with disk watermarks (`<100 GiB` pause, `>=150 GiB` resume, `<=150 GiB/day` write cap), `lib/ft_139_uploader.py` native 100 MiB chunked 139 upload, byte-size + 64 KiB Range verification, and restricted-clip hash interception.
- `python3 scripts/ft_hash_dedup.py [--dry-run|--apply] [--cloud-root <path>] [--ttl-days <days>] [--include-non-video] [--no-protect-restricted-review] [--scan-json <path>] [--resolve-delete-fid <fid>] [--purge-unit <path>] [--finding-rc] [--json]`
  - 3-layer SHA-256 full-tree dedup and cloud staging TTL GC (v1.2.2): Layer 1 full-tree `contentHash` scan, Layer 2 theater keep-priority with cross-TMDB conflict fail-closed report (`_fill/hash_dedup_conflicts.json`), Layer 3 staging TTL GC (`staging_ttl_days`, default 7) with `protect_restricted_review` default true; policy block `hash_dedup` in `ft_policy.json`.
- `python3 scripts/ft_transit_gc.py [--apply]`
  - Reclaims expired (`>24h`) orphan files strictly inside `FT_TRANSIT_DIR` (refuses to touch OpenList temp dirs).
- `python3 scripts/ft_episode_normalize.py [--dry-run] [--publish] (--task-id <id> | --savepath <path>) [--title <title>] [--year <year>] [--episodes <spec>]`
  - Standardizes messy cloud filenames to `Title (Year) - S01E##.ext` via 0-byte cloud rename + STRM rebuild.
- `python3 scripts/ft_feishu_vod.py --stdin-json`
  - JSON stdin interface for VOD search, delete preview, and task lookup (recommended primary integration point for Phase-2 Web VOD search).

### 4.5 Metadata, Subtitles, Maintenance & DR
- `python3 scripts/ft_nfo_sidecar.py --budget 120 --limit 80` — Local NFO & artwork sidecar generator.
- `python3 scripts/ft_sub_fetcher.py --budget 90 --limit 25` — External Chinese subtitle (`.zh.srt`/`.zh.ass`) fetcher.
- `python3 scripts/ft_tmdb_sync.py` — Official TMDB episode count & missing `tmdb_id` backfill.
- `python3 scripts/casx_db_retention.py` — Prunes old execution/playback records and triggers SQLite `VACUUM`.
- `python3 scripts/ft_backup_export.py [--dry]` — Zero-private-key `age` X25519 encrypted config/DB backup export (uses `noswap` tmpfs workspace).
- `bash scripts/dr_restore.sh --verify <archive> --key-file <key>` — Offline integrity, SHA-256, and SQLite verification.

---

## 5. State Files, Databases & Locks Contract

Phase-2 Web Management Console should treat `_fill/` and `data/` files as **read-only** from the Web UI layer, and delegate all mutations through serialized CLI/library calls respecting the locks below.

| Path | Type | Owner / Writer | Web API Read Usage |
|---|---|---|---|
| `data/app.db` | SQLite (RO for Web) | `cloud-auto-save-x` | Tasks, drive accounts, transfer history, playback records |
| `data/dl302.db` | SQLite (RO for Web) | `cloud-auto-save-x` | 302 link cache & STRM metadata |
| `_fill/jobs.db` | SQLite | `ft_job.py` | Cron execution ledger, durations, failure rates, `err_tail` |
| `_fill/nas_alert_state.json` | JSON | `ft_nas_alert.py` | Latest 53-item healthcheck status & P0/P1/P2 summary |
| `_fill/personal_feishu_outbox.json` | JSON | `lib/ft_personal_outbox.py` | Pending/acked alert events queue |
| `_fill/p0_probe_state.json` | JSON | `ft_p0_probe.py` | 5-min P0 availability & 302 CDN latency/status |
| `_fill/strm_publish_state.json` | JSON | `ft_strm_publish.py` | Published STRM counts, `publish_status`, `struct_signature`, arrival signals |
| `_fill/strm_publish_paused.json` | JSON (sentinel) | `ft_strm_guard.py` | Present when auto-publish is circuit-broken; Web UI should show prominent banner |
| `_fill/content_audit.json` | JSON | `ft_content_audit.py` | Rotating playability coverage (`7d/14d/30d`) & restricted-clip findings |
| `_fill/api139_budget.json` | JSON | `lib/ft_guards.py` | Daily 139 Cloud API request counter vs soft budget (`15000`) |
| `_fill/task_lifecycle.json` | JSON | `lib/ft_task_lifecycle.py` | `manual_abandoned` vs `auto_stalled` task lifecycle state |
| `_fill/relay_queue.json` / `waterfall_jobs.json` | JSON | `ft_relay_pipeline.py` | Multi-cloud relay queue, job status, daily GiB budget |
| `_fill/hash_dedup_report.json` | JSON | `ft_hash_dedup.py` | Latest 3-layer hash dedup & staging GC plan/execution report |
| `_fill/hash_dedup_conflicts.json` | JSON | `ft_hash_dedup.py` | Fail-closed cross-TMDB conflict groups and protected restricted-review units |
| `_fill/worker_heartbeat.json` | JSON | `ft_worker.py` | Last worker cycle status, configured owner, job results, freshness timestamp |
| `_fill/scheduler.lock` / `scheduler_owner.json` | `flock` lock / JSON | `ft_scheduler_guard.py` | Single-owner scheduler lock and last owner metadata |
| `_fill/web_live_probe.json` / `web_healthcheck.json` | JSON | `web/backend/action_runner.py` | Latest container probe snapshot / host healthcheck JSON from Web Console actions |
| `_fill/backup_export_state.json` & `backup_offsite_ack.json` | JSON | `ft_backup_export.py` / `ft_offsite_sync.py` | Latest encrypted backup timestamp, size, and restore-drill freshness |
| `_fill/writer.lock` | `flock` lock | `lib/ft_safety.py` | Serializes mutating theater operations — **NEVER force-delete** |
| `/tmp/ft_139_circuit_breaker.json` | JSON | `lib/ft_clients.py` | Global 139 Cloud rate-limit circuit breaker status |

---

## 6. Native Web Management Console API Contract (`web/backend/`)

Implemented in `web/backend/main.py` (single-port FastAPI serving built React SPA from `web/dist/`):
1. **Authentication, Rate Limit & Fail-Closed Write Gate**:
   - `GET /api/health`: Unauthenticated container health endpoint (`status`, `mode`, `version`).
   - `GET /api/auth/session`, `POST /api/auth/login`, `POST /api/auth/logout`: HMAC-SHA256 signed (tamper-evident, not encrypted) `HttpOnly`, `SameSite=Lax` cookie (`ft_web_session`) with constant-time UTF-8 credential comparison and sliding-window login rate limiting (`429` + `Retry-After`). All other defined `/api/*` routes return `401` unless authenticated; unknown `/api/*` paths return `404` JSON (`{"detail": "API endpoint not found"}`).
   - In `LIVE` mode without `FT_WEB_ADMIN_PASSWORD`, login and mutating endpoints fail closed (`401`/`403`) with explicit operator guidance; mounting `_fill/` read-only (`:ro`) additionally enforces `rc=78` (`SAFETY_BLOCKED`) on writer-lock mutations.
2. **Zero-139-API Telemetry Endpoints** (local `_fill/*` & `jobs.db?mode=ro` read-only):
   - `GET /api/overview`: Probe/snapshot-derived topology nodes (`unknown` when no live telemetry exists; never hardcoded `ok`), STRM circuit-breaker banner (`strm_publish_paused.json`), P0 probe state, 139 API budget series, 24h job trend, content audit coverage, encrypted backup status, and local outbox.
   - `GET /api/media`: Media lifecycle wall (`task_lifecycle.json` + `relay_ledger.json` + `content_audit.json`), dynamic `available_statuses` (zero ghost tabs), relay queue, and read-only `/pilot/` status.
   - `GET /api/health-jobs`: 53-item modular health matrix (`nas_alert_state.json`) and execution ledger (`jobs.db`) with unified 6-code exit semantics (`0/1/2/75/78/124`) and sanitized `err_tail`.
3. **Masked Configuration & Pure-Python Nginx Gateway Validation**:
   - `GET /api/config` & `PUT /api/config`: Strictly allowlisted against `.env.example`; secret fields are never returned in plaintext (`••••••••` + 4-char hint only); LIVE updates use atomic `0600` temp-file replacement with `$`/whitespace-safe quoting.
   - `POST /api/actions/render-nginx`: Runs `configs/nginx/render-nginx.sh` (`shell=False`, pure-Python `.env` parser — never shell-sources `.env`) and verifies zero unresolved `${FT_*}` placeholders.
4. **Controlled Script Execution (`shell=False` + `FT_WRITER_OWNER` Lock Inheritance)**:
   - Container-safe actions: `POST /api/actions/healthcheck` (bounded HTTP probes across `ft-net` services when host `data/app.db` is unmounted, or full `ft_healthcheck.py --json <path>` on host), `POST /api/actions/vod` (`action="search"` via `FT_PANSOU_URL`), and `POST /api/actions/relay` (`dry_run=true` via `ft_relay_pipeline.py status --json`).
   - Host-only actions (`vod:enqueue`/`delete`, `strm-publish`, `relay` execute, `pilot` sidecar toggle) fail closed honestly with `rc=78` and exact host CLI commands when required host mounts/sidecars are absent; when executed on host, `_fill/writer.lock` propagates `FT_WRITER_OWNER` so child `mutation_lock()` calls inherit the lease without deadlocking.
5. **Credential & UI Hygiene**: Output sanitizer strips any accidental Bearer/Basic tokens, PATs, signed `cmecloud.cn` CDN URLs, and Unicode Emojis (including `U+20E3` combining keycaps) before returning responses to the browser.
