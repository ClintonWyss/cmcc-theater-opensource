# Core vs Optional Addons Boundary

To keep the baseline deployment simple, secure, and easy to maintain, CMCC Cloud Theater v1.2.0 separates all components into two explicit layers:

- **Core** (`configs/core.manifest.yaml`): Everything needed for a complete, safe CMCC 139 direct-play media library, atomic STRM publishing, content filtering, 53-item healthcheck, and the `ft-web` management console.
- **Optional Addons** (`addons/manifest.yaml`): Opt-in extensions (secondary-drive relay, Telegram channel intake, edge reverse proxy, playback pilot, Feishu personal DM alerts, and keyless offsite encrypted backups). Disabling or skipping any addon never breaks Core.

## Core Layer

| Component | Default Runtime | Responsibility |
| --- | --- | --- |
| `cloud-auto-save-x`, `openlist`, `ft-webdav`, `pansou` | Docker Compose (default) | Cloud drive transfer, 302 playback gateway, read-only WebDAV mount, search index |
| `ft-web` | Docker Compose (default) | Lightweight FastAPI + React console (zero Docker socket, read-mostly) |
| `ft-worker` | Docker Compose (`--profile worker`) | Optional decoupled background scheduler container coordinated via `FT_SCHEDULER_OWNER=worker` |
| `scripts/lib/ft_content_filter.py` | Core library | Blocks documentaries (TMDB `99`), news (`10763`), reality (`10764`), talk (`10767`), short vertical dramas, AI comic dramas, and N-in-1 compilations with configurable whitelist/blacklist |
| `scripts/ft_strm_publish.py` + `ft_strm_guard.py` | Core scripts | Double-buffer STRM publish with anti-mass-delete gate and staging-directory (`_incoming`, `_quarantine`, `.去重隔离*`, `stall-dup-*`) exclusion |
| `scripts/lib/ft_hash_dedup.py` + `scripts/ft_hash_dedup.py` | Core scripts | 3-layer SHA-256 full-tree dedup (keep priority + cross-TMDB conflict fail-closed) and cloud staging TTL GC (`hash_dedup` policy block, v1.2.2) |
| `scripts/ft_healthcheck.py` + `scripts/checks/*.py` | Core scripts | 53-item system, library, automation, and platform health verification |

## Decoupled Scheduler Ownership (`ft-worker` vs Host Cron)

`ft-web` is intentionally restricted to HTTP dashboard serving and safe config/status actions. Periodic automation runs in **one** scheduler owner selected via `FT_SCHEDULER_OWNER`:

1. `FT_SCHEDULER_OWNER=host` (default): Host cron (`configs/cron/crontab.example`) runs scheduled tasks. If `ft-worker` is started accidentally, `ft_worker.py` sees the owner mismatch, acquires no job lock, and yields cleanly (`status=yielded`).
2. `FT_SCHEDULER_OWNER=worker`: The decoupled `ft-worker` container (`docker compose -f docker/docker-compose.yml --env-file .env --profile worker up -d`) owns periodic execution of allowlisted jobs (`FT_WORKER_JOBS`: `healthcheck`, `transit_gc`, `hash_dedup`, `chart_sync`, `strm_publish`, `naming_audit`; default `healthcheck,transit_gc`) under `_fill/scheduler.lock`. Host cron wrappers do not consult `FT_SCHEDULER_OWNER`, so disable or remove host crontab entries before switching ownership to `worker`.
3. `FT_SCHEDULER_OWNER=disabled`: `ft-worker` yields cleanly every cycle (`status=yielded`); host cron entries must be disabled separately (host cron does not read this flag).

## Optional Addons

| Addon ID | How to Enable | Core Impact When Disabled |
| --- | --- | --- |
| `multi-drive-gateway` | Run `python3 scripts/ft_multidrive_gateway.py init-token`, start `docker/docker-compose.multidrive.yml`, enable `multidrive_strm` in `ft_policy.json`, and configure 10-minute chase / 2-hour failover & promote cron | None; pure 139 core works standalone |
| `multi-drive-relay` | Mount secondary drives in OpenList and configure `relay_pipeline` in `ft_policy.json` | None; 139 Tier 1 flow works standalone |
| `tg-channel-listener` | Configure channels and host cron for `scripts/ft_tglistener.py` | None; chart sync and manual tasks still work |
| `lucky-edge-proxy` | `docker compose -f docker/docker-compose.yml --env-file .env --profile edge up -d` | None; bring your own Nginx/Caddy/Traefik |
| `playback-pilot` | `docker compose -f docker/docker-compose.playback-pilot.yml --env-file .env up -d` | None |
| `feishu-vod-bot` | Set `FEISHU_APP_ID` and `FEISHU_APP_SECRET` in `.env` | None; health alerts remain in local JSON files |
| `offsite-age-backup` | Configure age public key and `offsite_config_backup_enabled: true` | None |
