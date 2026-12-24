# Feature Map — CMCC Cloud Theater & ft-web Console

Single-page user and agent reference mapping UI entrypoints, stable `data-testid` selectors, HTTP API contracts, unified exit codes, container vs host execution boundaries, and verification workflows.

## 1. Web Console Views & Interactive Selectors (`web/frontend/src/`)

| View / Flow | Entry Component | Navigation / Trigger `data-testid` | Primary UI Selectors (`data-testid`) | Expected Behavior |
| :--- | :--- | :--- | :--- | :--- |
| **Authentication Gate** | `components/LoginView.tsx` | Unauthenticated root `/` | `login-username`, `login-password`, `login-submit`, `login-error` | Bad credentials show `login-error` (HTTP 401; burst failures return HTTP 429 with `Retry-After`); UTF-8 / `$` passwords supported; valid login sets HMAC-SHA256 signed `HttpOnly` cookie and shows `mode-badge` (`演示模式` / `运行模式`). |
| **TopBar & STRM Circuit Breaker** | `components/TopBar.tsx`, `CircuitBreakerBanner.tsx` | Always mounted after auth | `mode-badge`, `toggle-demo-breaker-btn` (demo), `strm-circuit-breaker-banner`, `action-toast` | Demo toggle activates red pause banner containing `自动暂停保护`; every action renders plain-Chinese `action-toast` with zero Emojis (including `U+20E3`). |
| **Overview & Topology** | `pages/OverviewPage.tsx` | Default tab (`overview`) | `mode-badge`, topology endpoint cards (`mv_endpoint`, `dav_endpoint`) | Displays real probe/snapshot-derived service health (reports `unknown` when no live telemetry exists; never hardcodes `ok`), official CDN 302 playback endpoints, STRM publish status, and telemetry summary. |
| **Media & Pipeline** | `pages/MediaPipelinePage.tsx` | `nav-media` | `poster-wall` / `poster-wall-empty`, `media-filter-*`, `vod-title-input`, `vod-search-btn`, `action-relay-status`, `pilot-readonly-status` | Container-safe read-only VOD search (`FT_PANSOU_URL`) and relay status precheck (`ft_relay_pipeline.py status --json`); live poster wall dynamically renders only real telemetry-backed filter tabs (zero ghost tabs); host-only mutations display honest read-only status and host CLI commands. |
| **53-Item Health Matrix & Jobs** | `pages/HealthJobsPage.tsx` | `nav-health` | `health-group-core`, `health-group-library`, `health-group-ops`, `health-group-platform`, `health-filter-all`, `health-filter-warn`, `run-healthcheck-btn`, `job-row-*`, `job-detail-drawer`, `close-job-drawer` | Renders 4-group 53-item health matrix (`core` 20, `library` 9, `ops` 6, `platform` 18) aligned 1:1 with `scripts/checks/*.py`, filters by status, executes container-safe live service probes (or full host 53-item `ft_healthcheck.py` when `data/app.db` is present), and opens sanitized job detail drawer. |
| **Configuration & Gateway** | `pages/ConfigGatewayPage.tsx` | `nav-config` | `config-tab-gateway`, `config-tab-extensions`, `cfg-input-FT_TMDB_API_KEY`, `save-config-btn`, `render-nginx-btn`, `nginx-validation-status`, `nginx-preview-output` | Secrets are always masked (`type="password"`, raw values never returned to UI); atomic `0600` `.env` persistence safely quotes `$`/spaces; pure-Python Nginx renderer validates template (`检查通过`) with zero unexpanded `${FT_*}` placeholders. |

## 2. FastAPI Route Contract (`web/backend/main.py` — 17 Routes)

| Method & Path | Auth Required | Write Gate / Container Scope | Purpose & Expected Contract |
| :--- | :---: | :--- | :--- |
| `GET /api/health` | No | Read-only | Liveness probe; returns `{"status": "ok", "mode": "demo" \| "live", "version": "2.0.0"}`. |
| `GET /api/auth/session` | No | Read-only | Current auth status, `mode`, `writes_enabled`, `password_configured`, demo-only `demo_hint`, and unified 6-code `exit_code_catalog`. |
| `POST /api/auth/login` | No | Rate-limited (429) | Constant-time UTF-8 credential check; 401 on mismatch, 429 on burst failure, sets HMAC-SHA256 signed `HttpOnly` cookie on success. |
| `POST /api/auth/logout` | No | Session | Clears session cookie. |
| `GET /api/overview` | Yes (401) | Read-only | Probe/snapshot-derived topology (`unknown` if absent), endpoints, STRM circuit-breaker flag, summary metrics. |
| `GET /api/media` | Yes (401) | Read-only | Library lifecycle & relay ledger poster items, `available_statuses`, relay queue, read-only pilot state. |
| `GET /api/health-jobs` | Yes (401) | Read-only | 53-item health check matrix (`_fill/nas_alert_state.json`) + sanitized job execution ledger (`_fill/jobs.db`). |
| `GET /api/config` | Yes (401) | Read-only | Allowlisted config fields with secret keys masked (`configured`/`hint`, never raw secret). |
| `PUT /api/config` | Yes (401) | `writes_enabled` + `.env:rw` | Persists allowlisted settings atomically (`0600`, `$`-safe quoting); 403 fail-closed when password unset or `.env` read-only. |
| `POST /api/actions/healthcheck` | Yes (401) | Container-safe | Runs bounded HTTP probes across `ft-net` services (or full 53-item `ft_healthcheck.py` when host `data/app.db` is present); returns unified `exit_meta`. |
| `POST /api/actions/vod` | Yes (401) | `search`: Read-only; `enqueue`/`delete`: `writes_enabled` + Host-only | `search` queries `FT_PANSOU_URL/api/search` (zero Emoji/Markdown); Live `enqueue`/`delete` fail closed with `rc=78` + host CLI guide. |
| `POST /api/actions/strm-publish` | Yes (401) | `writes_enabled` + Host-only (`strm_raw/` + `strm/`) | Runs `ft_strm_publish.py` with `FT_WRITER_OWNER` lock inheritance on host; returns `rc=78` + host CLI guide inside default container. |
| `POST /api/actions/relay` | Yes (401) | `dry_run=true`: Container-safe; `false`: `writes_enabled` + Host-only | `dry_run=true` runs `ft_relay_pipeline.py status --json`; `dry_run=false` runs `run-night-window --execute --ignore-window --json` on host or returns `rc=78` in default container. |
| `POST /api/actions/pilot` | Yes (401) | `writes_enabled` + Host-only sidecar | In Live mode returns `rc=78` + read-only `pilot_enabled` + `docker-compose.playback-pilot.yml` CLI command (never ignores `enabled`). |
| `POST /api/actions/render-nginx` | Yes (401) | `writes_enabled` + `writer.lock` | Runs pure-Python `.env` Nginx renderer (`render-nginx.sh`) and checks rendered syntax / zero `${FT_*}` placeholders. |
| `POST /api/demo/circuit-breaker` | Yes (401) | Demo only (404 in Live) | Toggles STRM pause banner in demo mode for UI/E2E verification. |
| `GET /{full_path:path}` | No | Read-only | Serves compiled Vite SPA (`index.html` with `#root` + static assets); unknown `/api/*` paths return `404` JSON `{"detail": "API endpoint not found"}`. |

Request body schemas: `POST /api/auth/login` `{username, password}`; `POST /api/actions/vod` `{action: "search"|"delete"|"enqueue", title, media_type: "movie"|"tv"|"anime", priority: "normal"|"high", confirm: bool}`; `POST /api/actions/relay` `{dry_run: bool}`; `POST /api/actions/pilot` `{enabled: bool}`; `PUT /api/config` `{updates: dict[str, str]}`; `POST /api/demo/circuit-breaker` `{enabled: bool | null}`.

## 3. Unified 6-Code Exit Contract (`web/backend/exit_codes.py`)

| Exit Code | Key | Plain-Chinese Label | Meaning |
| :---: | :--- | :--- | :--- |
| `0` | `ok` | 执行成功 | Command or check passed with zero findings. |
| `1` | `failed` | 运行出错 | Runtime error or failed assertion; inspect sanitized `stderr`. |
| `2` | `finding` | 查出待处理项 | Check completed normally and reported actionable warnings (not a crash). |
| `75` | `busy` | 系统正忙，稍后再试 | Single-writer `flock` already held; safe skip without corruption. |
| `78` | `blocked` | 当前为只读保护模式 | Fail-closed safety block (read-only mount, missing auth password, or host-only action). |
| `124` | `timeout` | 运行超时已取消 | Bounded deadline reached; process terminated cleanly. |

## 4. Core Backend Entrypoints & One-Command Verification CLI

- **One-Command Deterministic Verification (7 stages)**:
  - Standard check (lint + shell syntax + unit tests + frontend build + Demo API smoke + Live mode stub smoke):
    `python3 scripts/ft_verify.py`
  - Full check including headless Playwright E2E (zero console/page/5xx/Emoji DOM assertions):
    `python3 scripts/ft_verify.py --with-e2e`
  - Machine-readable report for CI or agents:
    `python3 scripts/ft_verify.py --json`
- **Contract Lint Only**: `python3 -W error::SyntaxWarning scripts/ft_contract_lint.py`
- **Decoupled Worker Smoke**: `python3 scripts/ft_worker.py --once --dry-run --json` (and `--health --json` to check `_fill/worker_heartbeat.json` freshness)
- **Key Backend Pipeline Scripts (Host Cron / CLI)**:
  - `scripts/ft_p0_probe.py`: P0 entry & 302/CDN Range 206 probe
  - `scripts/ft_healthcheck.py`: 53-item structured health audit (`--json [path]`, 5-module `source_sha256`)
  - `scripts/ft_strm_publish.py`: Atomic dual-buffer STRM publisher with delete-limit circuit breaker
  - `scripts/ft_nas_alert.py`: Alert triage & L3 auto-heal breaker
  - `scripts/ft_hash_dedup.py` + `scripts/lib/ft_hash_dedup.py`: 3-layer SHA-256 full-tree dedup and cloud staging TTL GC (`hash_dedup` policy block)
  - `scripts/ft_worker.py` + `scripts/ft_scheduler_guard.py`: Optional `ft-worker` container scheduler (`--profile worker`) and `FT_SCHEDULER_OWNER` single-owner guard
  - `scripts/ft_multidrive_gateway.py` + `scripts/ft_multidrive_ingest.py` + `scripts/ft_multidrive_chase.py` + `scripts/lib/ft_multidrive_catalog.py`: Optional multi-drive zero-NAS-relay pure-302 gateway, 10-minute unlimited fast-lane series chase, failover acquire, and promote-to-139 (`docker/docker-compose.multidrive.yml`)
  - `configs/nginx/render-nginx.sh`: Pure-Python `.env` parameterized read-only WebDAV/302 Nginx template renderer (includes `/dl/ph/` placeholder isolation and `Cache-Control: no-store` on `/dav/`)
