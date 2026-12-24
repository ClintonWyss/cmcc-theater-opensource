# CMCC Cloud Theater

[中文](README.md) | English

[![CI](https://github.com/ClintonWyss/cmcc-theater-opensource/actions/workflows/ci.yml/badge.svg)](https://github.com/ClintonWyss/cmcc-theater-opensource/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Version 1.4.0](https://img.shields.io/badge/Version-1.4.0-0F766E.svg)](CHANGELOG.md)
[![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-3776AB.svg)](docs/DEPLOYMENT.md)
[![FastAPI](https://img.shields.io/badge/Backend-FastAPI-009688.svg)](web/backend/)
[![React + TypeScript](https://img.shields.io/badge/Console-React%20%2B%20TS-18181B.svg)](web/frontend/)

## Project Positioning

CMCC Cloud Theater is a self-hosted orchestration layer for a private media library backed by **China Mobile Cloud Drive (139)**, optional secondary cloud mounts (115 / GuangYa), multi-source search, and a native single-port Web console (`ft-web`) with an optional decoupled scheduler container (`ft-worker`).

The core design is deliberately simple and auditable:

- **Official CDN 302 direct play** - players receive an HTTP 302 redirect to the cloud provider's official CDN, so video bytes never traverse your home upload link.
- **Unified content admission** - configurable filters block documentaries, news, reality/talk shows, vertical micro-dramas, AI comic dramas, and N-in-1 compilation cuts before they enter the library.
- **Anti-mass-delete protection** - a dual-buffer STRM publisher validates every update and pauses automatically when a library update would delete an abnormal portion of the collection.
- **53-item health matrix** - a read-only checks across core services, library integrity, scheduled operations, and platform/runtime health.
- **Read-mostly Web console** - dashboards derive from local `_fill/` snapshots and bounded local probes; merely viewing the console never spends cloud-drive API quota.

## Architecture

```mermaid
flowchart LR
    subgraph SRC ["Multi-Drive Sources (optional mounts)"]
        M139["CMCC 139 primary library"]
        MOPT["115 / GuangYa (optional mounts)"]
        PS["PanSou discovery search"]
    end

    subgraph GUARD ["Admission / Dedup / Delete Guards"]
        CF["Unified content filter"]
        DD["3-layer SHA-256 dedup and staging GC"]
        SP["Dual-buffer STRM publisher and delete guard"]
        LK["Single-writer and single-scheduler locks"]
    end

    subgraph PLAY ["STRM / 302 Playback Path"]
        DAV["ft-webdav read-only /dav/"]
        GW["Nginx /dl/ 302 gateway"]
        CDN["Official cloud CDN"]
        PL["Players: Filmly / Infuse / VidHub / Emby"]
    end

    subgraph OBS ["53-Item Health + Web Console"]
        HC["ft_healthcheck 53 checks"]
        WEB["ft-web console"]
        ST["_fill local snapshots and job ledger"]
    end

    M139 --> CF
    MOPT --> CF
    PS --> CF
    CF --> DD --> SP
    LK -.-> SP
    SP --> DAV --> PL
    SP --> GW --> CDN --> PL
    HC --> ST
    WEB --> ST
```

A `.strm` file is only a tiny pointer URL. Media players browse the read-only WebDAV tree, then receive a 302 redirect to the official CDN when playback starts. Monitoring reads local snapshots and the `_fill/jobs.db` ledger, not remote cloud APIs. The 53 health checks live in `scripts/checks/` and are split into 20 core, 9 library, 6 operations, and 18 platform/runtime items.

## Key Highlights

- **Zero-relay 302 playback**: Filmly, Infuse, VidHub, Emby, or similar players see a normal media tree; actual video traffic goes from the official CDN to the player.
- **Dual-buffer STRM publishing**: `scripts/ft_strm_publish.py` is the single writer from `strm_raw/` to `strm/`, validates URL lines, preserves unchanged mtimes, and aborts on empty mounts or abnormal deletion ratios. `scripts/ft_strm_guard.py` maintains the last-good snapshot and pause sentinel.
- **Identity checks and placeholder isolation**: new follow tasks validate `tmdb_id` and subfolder `pdir_fid`, while unaired placeholders live under `/dl/ph/` with no-cache WebDAV responses so players do not replay stale notice clips.
- **Optional multi-drive 302 gateway**: if you mount 115 or GuangYa in OpenList, `multi-drive-gateway` adds zero-NAS-relay 302 playback, failover back to 139, and promote-to-139 flows. It stays inactive until explicitly configured.
- **Read-only observability and keyless backup**: the server stores health snapshots and alert outbox events locally, and `scripts/ft_backup_export.py` encrypts configuration/database backups with an `age` X25519 public key without holding the private key.
- **Hardened Web console**: HMAC-SHA256 signed `HttpOnly`, `SameSite=Lax` session cookies, constant-time credential checks, sliding-window login rate limiting (`HTTP 429` + `Retry-After`), secret masking, and fail-closed write gates when `FT_WEB_ADMIN_PASSWORD` is unset.
- **Six clear exit codes**: `0` ok, `1` failed, `2` findings, `75` busy/lock contention, `78` read-only/safety block, `124` timeout. The console and job ledger use the same semantics everywhere.

## Quickstart: Choose Your Path in 5 Minutes

| Path | What You Get | Best For | Entry Command | Time |
| --- | --- | --- | --- | --- |
| **Demo** | Local zero-cloud preview of all four console pages, the 53-item health matrix, poster wall, and pause banner | Evaluating the UI without a cloud account | `docker build -f docker/web/Dockerfile -t ft-web-demo . && docker run -d --rm -p 127.0.0.1:18080:8080 -e FT_WEB_DEMO_MODE=true --name ft-web-demo ft-web-demo` | 2 min |
| **Core + optional worker** | 139 official-CDN 302 playback, read-only WebDAV, PanSou search, `ft-web`, and the 53-item healthcheck; maintenance runs from host cron or `ft-worker` | A single Linux/NAS host with domains and TLS already available | `cp .env.example .env && chmod 600 .env && cp configs/policy/ft_policy.example.json ft_policy.json && bash configs/nginx/render-nginx.sh && docker compose -f docker/docker-compose.yml --env-file .env up -d --build` | 10 min |
| **Full** | Core plus host credential initialization, scheduled maintenance, optional multi-drive relay/gateway, edge TLS proxy, playback pilot, notifications, and keyless offsite encrypted backup | Long-running unattended library curation and disaster recovery | Start Core, then follow [`docs/DEPLOYMENT.md`](docs/DEPLOYMENT.md) and [`docs/ADDONS.md`](docs/ADDONS.md) | 20 min |

> **Interactive setup wizard**: run `python3 scripts/ft_setup_wizard.py` to generate `.env` interactively. If the current checkout does not yet contain that script, use `cp .env.example .env && chmod 600 .env` and fill in the commented template manually.
>
> **Troubleshooting**: see [`docs/FAQ_TROUBLESHOOTING.md`](docs/FAQ_TROUBLESHOOTING.md) for the top 15 issues (symptom, root cause, one verification command, minimal fix). The FAQ is written in Chinese; commands and identifiers are language-neutral.

### Core + Worker Startup

```bash
# 1. Configure environment, policy, and signing secret
cp .env.example .env && chmod 600 .env
cp configs/policy/ft_policy.example.json ft_policy.json
openssl rand -hex 32   # paste into FT_WEB_SESSION_SECRET

# 2. Render the hardened public Nginx gateway
bash configs/nginx/render-nginx.sh

# 3. Create runtime directories
mkdir -p data dav-data strm strm_raw nasfile logs/nginx _fill \
         runtime/openlist/data runtime/pansou/data runtime/_ft_transit
chmod 700 runtime/_ft_transit

# 4. Start the core stack
docker compose -f docker/docker-compose.yml --env-file .env up -d --build

# 5. Optional decoupled worker (set FT_SCHEDULER_OWNER=worker in .env first)
docker compose -f docker/docker-compose.yml --env-file .env --profile worker up -d --build
```

Important `.env` values:

- `FT_HOST_LAN_IP`: the template uses a documentation example address; replace it with your host LAN IP, or use `127.0.0.1` for local-only access.
- `FT_MV_DOMAIN`, `FT_DAV_DOMAIN`, `FT_PUBLIC_PORT`, `FT_PUBLIC_SCHEME`, `FT_WEBDAV_READONLY_USER`: public playback domain, read-only WebDAV domain, port, scheme, and dedicated reader account.
- `FT_WEB_PORT` (default `8080`), `FT_WEB_ADMIN_USER` (default `admin`), `FT_WEB_ADMIN_PASSWORD` (required in Live mode), `FT_WEB_SESSION_SECRET` (32+ random characters recommended).
- `FT_SCHEDULER_OWNER`: `host` (default), `worker`, or `disabled`. Both `scripts/ft_job.py` and `scripts/ft_worker.py` honor this single-owner switch; bare crontab commands that bypass `ft_job.py` do not. Keep only one scheduler owner and disable host crontab entries when switching to `worker`.

After startup, open `http://<FT_HOST_LAN_IP>:<FT_WEB_PORT>` on the LAN or behind your own HTTPS reverse proxy. The public `FT_MV_DOMAIN` gateway intentionally exposes only `/dl/*`, `/pilot/*`, and `/_unaired_notice.mp4`; it returns `404` for admin and API routes.

### Full Path Additions

The Full path adds host-side credential setup and optional addons:

- Initialise `.admin_pw`, `.openlist_token`, `.webdav_probe_auth`, and `.backup_age_recipient` on the host as described in [`docs/DEPLOYMENT.md`](docs/DEPLOYMENT.md).
- Install `configs/cron/crontab.example` for host-driven maintenance, or switch to `ft-worker` with `FT_SCHEDULER_OWNER=worker` and disable host crontab entries.
- Opt into addons from [`docs/ADDONS.md`](docs/ADDONS.md): multi-drive gateway/relay, TG channel listener, Lucky edge proxy (`--profile edge`), isolated playback pilot, Feishu DM notifications, and age-encrypted offsite backup.

## Web Console Screenshots (Demo Mode)

The console is a single FastAPI process serving a compiled React SPA. Demo mode (`FT_WEB_DEMO_MODE=true`) runs without any cloud account and marks every page with a Demo badge. All four screenshots below were captured from the Demo mode with Playwright at 2x resolution.

### 1. Overview and Playback Endpoints

Shows service health derived from real probes/snapshots (unknown when no live telemetry exists, never a fake green light), the multi-minute endpoint probe status, 139 API budget, 24-hour job activity, topology, and the automatic pause banner when the published library drops abnormally.

![Overview and playback endpoints (Demo mode)](docs/screenshots/overview-topology.png)

### 2. Media and Follow Center

A 2:3 poster wall for library lifecycle and relay progress, with read-only VOD source search and relay queue precheck. Host-only operations show honest read-only status and exact host CLI guidance inside the container.

![Media and follow center (Demo mode)](docs/screenshots/media-pipeline.png)

### 3. 53-Item Health Matrix and Job History

Displays the 53 checks in four groups (Core 20 / Library 9 / Operations 6 / Platform 18) aligned 1:1 with `scripts/checks/*.py`, with status filters, a container-safe health probe action, and sanitized job details in a side drawer.

![53-item health matrix and job history (Demo mode)](docs/screenshots/health-jobs.png)

### 4. Settings and Gateway Configuration

Every field has a plain-language label and one-line explanation. Passwords and keys are masked and never returned in plaintext. Saves preserve `0600` permissions, support Linux single-file bind mounts and passwords containing `$` or non-ASCII characters, and the pure-Python Nginx renderer validates that zero `${FT_*}` placeholders remain.

![Settings and gateway configuration (Demo mode)](docs/screenshots/config-gateway.png)

## Core vs Addons Boundary

The project keeps a small, dependable Core and puts everything else behind explicit opt-in switches. The machine-readable manifests are `configs/core.manifest.yaml` and `addons/manifest.yaml`; details are in [`docs/ADDONS.md`](docs/ADDONS.md).

**Core (default)**

- `cloud-auto-save-x`, `openlist`, `ft-webdav`, `pansou`, and `ft-web` containers.
- Unified content filter, 3-layer SHA-256 dedup and staging TTL GC, dual-buffer STRM publisher and delete guard, and the 53-item healthcheck.
- Optional `ft-worker` container is part of the core stack but only runs when the `worker` profile is enabled.
- Host cron template in `configs/cron/crontab.example` uses `ft_job.py` for locking, bounded timeout cleanup, and job ledger recording.

**Optional Addons (disabled by default)**

- `multi-drive-gateway` and `multi-drive-relay` for 115 / GuangYa zero-relay playback and fallback relay.
- `tg-channel-listener`, `lucky-edge-proxy` (`--profile edge`), `playback-pilot`, `feishu-vod-bot`, and `offsite-age-backup`.
- Skipping any addon never breaks the Core flow.

## Deployment Boundaries and Security Notes

1. **Single-host Linux / NAS design**: the default stack targets one Linux host or NAS with Docker Engine and Docker Compose v2. Host-side Python 3.10+ is only needed for cron scripts; CI and containers use Python 3.12 / Node 22.
2. **Independent upstream containers**: `cloud-auto-save-x` (`ozoo0/cloud-auto-save-x:v1.0.9`, AGPL-3.0), `openlist` / `ft-webdav` (`openlistteam/openlist:v4.2.10`, AGPL-3.0), `pansou` (MIT), and optional `lucky` (`gdy666/lucky:v3.8.1`, MIT) run as separate, unmodified upstream images. This repository itself is MIT-licensed and contains orchestration scripts, guards, gateway templates, encrypted backup tooling, and the native console; it does not contain upstream AGPL source code. See [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md).
3. **Console isolation**: `ft-web` does not mount host `data/`, `strm_raw/`, `.admin_pw`, or the Docker socket by default. `ft-web` and `ft-worker` run non-root with dropped capabilities and no Docker socket. For strict physical read-only observation, change the `_fill` and `.env` mounts from `:rw` to `:ro`; writes then fail with `rc=78` / `HTTP 403`.
4. **Public exposure**: the playback gateway exposes only `/dl/*`, `/pilot/*`, and `/_unaired_notice.mp4`; the read-only WebDAV gateway allows only `GET/HEAD/OPTIONS/PROPFIND` for the dedicated `FT_WEBDAV_READONLY_USER`. Failed-auth rate limiting and automatic scanner bans are built into the Nginx template and `scripts/ft_public_ban.py`. Always put the Web console behind HTTPS if accessed outside a trusted LAN.

## Verification and Tests

```bash
# Recommended: 7-stage end-to-end self-check (lint, shell syntax, tests, frontend build, demo API smoke, live stub smoke, optional Playwright E2E)
.venv/bin/python -B scripts/ft_verify.py --with-e2e

# Unit tests only
.venv/bin/python -B -m unittest discover -s tests -v

# v1.4 documentation contract test (links, privacy redlines, Mermaid closure, FAQ structure)
.venv/bin/python -B -m unittest discover -s tests -p 'test_docs_v14_links.py' -v
```

More detail: [`docs/DEPLOYMENT.md`](docs/DEPLOYMENT.md), [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md), [`docs/SYSTEM_CONTRACT.md`](docs/SYSTEM_CONTRACT.md), [`docs/GLOSSARY.md`](docs/GLOSSARY.md), and [`FEATURE_MAP.md`](FEATURE_MAP.md).

## License and Third-Party Notices

This repository is released under the **MIT License** (see [`LICENSE`](LICENSE)). Upstream container images remain under their respective licenses and are orchestrated only over Docker networks, shared volumes, and HTTP/WebDAV interfaces:

- `ozoo0/cloud-auto-save-x:v1.0.9` - AGPL-3.0 ([OzoO0/cloud-auto-save-x](https://github.com/OzoO0/cloud-auto-save-x))
- `openlistteam/openlist:v4.2.10` - AGPL-3.0 ([OpenListTeam/OpenList](https://github.com/OpenListTeam/OpenList))
- `ghcr.io/fish2018/pansou-web:latest` (configurable via `FT_PANSOU_IMAGE`) - MIT ([fish2018/pansou](https://github.com/fish2018/pansou))
- `gdy666/lucky:v3.8.1` (optional `edge` profile) - MIT ([gdy666/lucky](https://github.com/gdy666/lucky))

If you modify and publicly host or redistribute AGPL-3.0 upstream components, you are responsible for fulfilling their corresponding-source obligations. Full details and the optional GuangYa/115 disclosure are in [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md).

## Compliance and Disclaimer

1. **For personal learning and private media management only**: this project provides automation orchestration, reverse-proxy hardening, metadata organization, and observability tooling for lawful personal cloud storage and private home libraries. It does **not** include, host, or distribute copyrighted media, third-party subscription feeds, or cloud-share links.
2. **Respect terms of service and applicable law**: users are responsible for ensuring that stored and accessed media is lawful and compliant with cloud providers (such as China Mobile Cloud Drive), carriers, and local regulations. Control API request rates and do not use the project for commercial redistribution, public broadcast, piracy sharing, or bypassing billing/risk-control mechanisms.
3. **No warranty**: the project is provided "AS IS" under the MIT License. The authors and contributors are not liable for direct or indirect losses caused by misconfiguration, accidental deletion, account restrictions, or network changes. Validate in an isolated environment and keep offline backups before production use.
