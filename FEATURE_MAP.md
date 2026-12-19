# Feature Map — CMCC Family Theater & ft-web Console

Single-page user and agent reference mapping UI entrypoints, stable `data-testid` selectors, HTTP API contracts, unified exit codes, and backend verification workflows.

## 1. Web Console Views & Interactive Selectors (`web/frontend/src/`)

| View / Flow | Entry Component | Navigation / Trigger `data-testid` | Primary UI Selectors (`data-testid`) | Expected Behavior |
| :--- | :--- | :--- | :--- | :--- |
| **Authentication Gate** | `components/LoginView.tsx` | Unauthenticated root `/` | `login-username`, `login-password`, `login-submit`, `login-error` | Bad credentials show `login-error` (HTTP 401); valid login redirects to Overview with `mode-badge` (`演示模式` / `运行模式`). |
| **TopBar & STRM Circuit Breaker** | `components/TopBar.tsx`, `CircuitBreakerBanner.tsx` | Always mounted after auth | `mode-badge`, `toggle-demo-breaker-btn` (demo), `strm-circuit-breaker-banner`, `action-toast` | Demo toggle activates red pause banner containing `自动暂停保护`; every controlled action renders plain-Chinese `action-toast` with zero Emojis. |
| **Overview & Topology** | `pages/OverviewPage.tsx` | Default tab (`overview`) | `mode-badge`, topology endpoint cards (`mv_endpoint`, `dav_endpoint`) | Displays live/demo service health, playback endpoints, STRM publish status, and telemetry summary. |
| **Media & Pipeline** | `pages/MediaPipelinePage.tsx` | `nav-media` | `poster-wall` (>= 8 SVG posters in demo), `vod-title-input`, `vod-enqueue-btn`, `action-strm-publish`, `action-relay-run`, `action-pilot-toggle` | VOD search/enqueue/delete, STRM dual-buffer publish, relay dry-run, and playback pilot toggle; blocked with `rc=78` when read-only. |
| **50-Item Health Matrix & Jobs** | `pages/HealthJobsPage.tsx` | `nav-health` | `health-group-core`, `health-group-library`, `health-group-ops`, `health-group-platform`, `health-filter-all`, `health-filter-warn`, `run-healthcheck-btn`, `job-row-*`, `job-detail-drawer`, `close-job-drawer` | Renders 4-group 50-item health matrix, filters by status, executes controlled healthcheck (`rc=2` -> `查出待处理项`), and opens sanitized job detail drawer. |
| **Configuration & Gateway** | `pages/ConfigGatewayPage.tsx` | `nav-config` | `config-tab-gateway`, `config-tab-extensions`, `cfg-input-FT_TMDB_API_KEY`, `render-nginx-btn`, `nginx-validation-status`, `nginx-preview-output` | Secrets are always masked (`type="password"`, raw values never returned to UI); Nginx render button validates template (`检查通过`) with zero unexpanded `${FT_*}` placeholders. |

## 2. FastAPI Route Contract (`web/backend/main.py` — 17 Routes)

| Method & Path | Auth Required | Write Gate | Purpose & Expected Contract |
| :--- | :---: | :---: | :--- |
| `GET /api/health` | No | Read-only | Liveness probe; returns `{"status": "ok", "mode": "demo" \| "live"}`. |
| `GET /api/auth/session` | No | Read-only | Current auth status, `mode`, and `writes_enabled` boolean. |
| `POST /api/auth/login` | No | Session | Validates credentials; HTTP 401 on mismatch, sets HTTP-only cookie on success. |
| `POST /api/auth/logout` | No | Session | Clears session cookie. |
| `GET /api/overview` | Yes (401) | Read-only | Service topology, endpoints, STRM circuit-breaker flag, summary metrics. |
| `GET /api/media` | Yes (401) | Read-only | Library poster items, VOD queue state, relay & pilot telemetry. |
| `GET /api/health-jobs` | Yes (401) | Read-only | 50-item health check matrix + sanitized job execution ledger. |
| `GET /api/config` | Yes (401) | Read-only | Allowlisted config fields with secret keys masked (`has_value`, never raw secret). |
| `PUT /api/config` | Yes (401) | `writes_enabled` | Persists allowlisted settings; returns `rc=78` / HTTP 403 fail-closed in read-only mode. |
| `POST /api/actions/healthcheck` | Yes (401) | Read-only | Runs health check summary; returns unified `exit_meta` (`rc=0` or `rc=2` finding). |
| `POST /api/actions/vod` | Yes (401) | `writes_enabled` | Controlled VOD action (`search` / `enqueue` / `delete`). |
| `POST /api/actions/strm-publish` | Yes (401) | `writes_enabled` | Triggers dual-buffer STRM publish (`strm_raw/` -> `strm/`). |
| `POST /api/actions/relay` | Yes (401) | `writes_enabled` | Runs controlled offline relay (`dry_run=true` default). |
| `POST /api/actions/pilot` | Yes (401) | `writes_enabled` | Toggles playback pilot state. |
| `POST /api/actions/render-nginx` | Yes (401) | Read-only | Renders `mv-public-only.conf.template` and checks rendered syntax/placeholders. |
| `POST /api/demo/circuit-breaker` | Yes (401) | Demo only | Toggles STRM pause banner in demo mode for UI/E2E verification. |
| `GET /{full_path:path}` | No | Read-only | Serves compiled Vite SPA (`index.html` with `#root` + static assets). |

## 3. Unified 6-Code Exit Contract (`web/backend/exit_codes.py`)

| Exit Code | Key | Plain-Chinese Label | Meaning |
| :---: | :--- | :--- | :--- |
| `0` | `ok` | 执行成功 | Command or check passed with zero findings. |
| `1` | `failed` | 运行出错 | Runtime error or failed assertion; inspect sanitized `stderr`. |
| `2` | `finding` | 查出待处理项 | Check completed normally and reported actionable warnings (not a crash). |
| `75` | `busy` | 系统正忙，稍后再试 | Single-writer `flock` already held; safe skip without corruption. |
| `78` | `blocked` | 当前为只读保护模式 | Fail-closed safety block (read-only mount or missing auth password). |
| `124` | `timeout` | 运行超时已取消 | Bounded deadline reached; process terminated cleanly. |

## 4. Core Backend Entrypoints & One-Command Verification CLI

- **One-Command Deterministic Verification**:
  - Standard check (lint + shell syntax + unit tests + frontend build + in-process Demo API smoke):
    `python3 scripts/ft_verify.py`
  - Full check including headless Playwright E2E (zero console/page/5xx/Emoji DOM assertions):
    `python3 scripts/ft_verify.py --with-e2e`
  - Machine-readable report for CI or agents:
    `python3 scripts/ft_verify.py --json`
- **Contract Lint Only**: `python3 -W error::SyntaxWarning scripts/ft_contract_lint.py`
- **Key Backend Pipeline Scripts**:
  - `scripts/ft_p0_probe.py`: P0 entry & 302/CDN Range 206 probe
  - `scripts/ft_healthcheck.py`: 50-item structured health audit
  - `scripts/ft_strm_publish.py`: Atomic dual-buffer STRM publisher with delete-limit circuit breaker
  - `scripts/ft_nas_alert.py`: Alert triage & L3 auto-heal breaker
  - `configs/nginx/render-nginx.sh`: Parameterized read-only WebDAV/302 Nginx template renderer
