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
python3 scripts/ft_p0_probe.py --dry-run
```

## Step 7: Disaster Recovery Verification

```bash
# Verify encrypted backup offline without touching production:
bash scripts/dr_restore.sh --verify _backup/export/ft-backup-YYYYMMDD-HHMMSS.tar.xz.age --key-file /path/to/age-key.txt
```
