# Third-Party Notices & Upstream License Boundaries

This repository (`cmcc-theater-opensource`) is licensed under the **MIT License** (see [`LICENSE`](LICENSE)).
Its Docker Compose stack orchestrates several **independent third-party open-source upstream container images** at runtime over Docker networks and HTTP/WebDAV interfaces. Their source code is **not** bundled into or linked with this repository.

## Upstream Container Services

| Compose Service | Container Image (Default) | Upstream Repository | Upstream License | Boundary & Usage Notes |
| :--- | :--- | :--- | :--- | :--- |
| `cloud-auto-save-x` | `ozoo0/cloud-auto-save-x:v1.0.9` | [OzoO0/cloud-auto-save-x](https://github.com/OzoO0/cloud-auto-save-x) | **AGPL-3.0** | Run as an unmodified external container image. This repository interacts with it strictly over HTTP APIs, shared volumes, and read-only SQLite inspection without redistributing or modifying its source. |
| `ft-webdav` / `openlist` | `openlistteam/openlist:v4.2.10` | [OpenListTeam/OpenList](https://github.com/OpenListTeam/OpenList) | **AGPL-3.0** | Run as unmodified external container images for read-only WebDAV and cloud storage mounting. No upstream OpenList source code is modified or redistributed here. |
| `pansou` | `ghcr.io/fish2018/pansou-web:latest` *(configurable via `FT_PANSOU_IMAGE`; upstream GHCR publishes `latest`/`main`/`sha-*` tags only)* | [fish2018/pansou](https://github.com/fish2018/pansou) | **MIT** | Optional local search container. `docker/pansou/panicfix/` provides an optional MIT-compatible Go channel-close patch and unit test for users who build from upstream source. |
| `lucky` *(optional `edge` profile)* | `gdy666/lucky:v3.8.1` | [gdy666/lucky](https://github.com/gdy666/lucky) | **MIT** | Optional edge TLS/DDNS reverse proxy container; only started when `--profile edge` is explicitly enabled. |

## Optional External Cloud Drive Relay Integrations

Primary media storage targets China Mobile Cloud Drive (`139`). Several optional host-side relay and availability scripts also support secondary cloud drives when explicitly mounted in OpenList:

- **GuangYa Cloud Drive (`guangya`, `https://api.guangyapan.com`)** and **115 Cloud Drive (`/115`)**: referenced strictly inside optional host-side relay/waterfall scripts (`scripts/ft_relay_pipeline.py`, `scripts/ft_offline_waterfall.py`, `scripts/ft_chart_sync.py`, `scripts/ft_restricted_recheck.py`, `scripts/ft_stall_remediate.py`, `scripts/ft_weekly_report.py`, `scripts/ft_feishu_vod.py`, `scripts/client/ft_offline_plan.py`).
- **Inactive by default**: these relay code paths require an active `/guangya` or `/115` storage mount in your local OpenList database and never execute unless explicitly configured by the operator. No third-party cloud credentials or tokens are bundled in this repository.

## Compliance Reminder

- If you modify and publicly host or redistribute **AGPL-3.0** upstream components (`cloud-auto-save-x` or `openlist`), you are responsible for fulfilling the upstream AGPL-3.0 corresponding-source obligations.
- All upstream trademarks, names, and licenses remain the property of their respective authors.
