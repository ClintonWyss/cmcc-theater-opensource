# System Architecture

## End-to-End Official CDN 302 Direct Playback Architecture

This project implements a decoupled, zero-bandwidth-relay home theater pipeline built on **China Mobile Cloud Drive (CMCC 139)**, **Cloud Auto Save X (CASX)**, **OpenList**, and **PanSou**:

```text
[Public Media Players: Filmly / Infuse / VidHub / Emby]
       │
       ├── 1. Browse & Scrape (.strm / .nfo / .srt)
       │      HTTPS :${FT_PUBLIC_PORT} -> Edge TLS Proxy (CN+LAN Allowlist)
       │      -> Nginx (${FT_DAV_DOMAIN}/dav/*, Read-Only Basic Auth)
       │      -> ft-webdav (Rootless OpenList, ./strm:/data:ro)
       │
       └── 2. Stream Video Playback
              HTTPS :${FT_PUBLIC_PORT} -> Edge TLS Proxy
              -> Nginx (${FT_MV_DOMAIN}/dl/auto/*, Rate-Limited + Auto-Ban)
              -> CASX Backend (:9000)
              -> HTTP 302 Redirect -> CMCC 139 Official CDN (*.cmecloud.cn / *.mcloud.139.com)
              (Actual 4K video traffic streams directly from CMCC official CDN!)
```

## Key Engineering Guarantees

1. **Dual-Buffer STRM Publishing (`strm_raw/ -> strm/`)**:
   - CASX writes raw STRM updates to `./strm_raw`.
   - `scripts/ft_strm_publish.py` is the **sole host writer** to `./strm`, validating every URL line, normalizing percent-encoding in memory, preserving `mtime` on unchanged files, and enforcing an anti-mass-delete circuit breaker (`>max(30, 2%)` or `>50%` category drop).
   - `scripts/ft_strm_guard.py` independently monitors published STRM snapshots and performs automatic rollback on unexpected drops or corruption.
2. **Public Attack Surface Minimization**:
   - `${FT_MV_DOMAIN}` exposes **only** `/dl/*`, `/pilot/*`, and `/_unaired_notice.mp4`. All management/API routes return `404` through `try_files` (PRECONTENT phase) so `limit_req` and `public-deny.inc` cannot be bypassed.
   - `${FT_DAV_DOMAIN}` enforces `GET/HEAD/OPTIONS/PROPFIND` only, restricts Basic Auth to the single read-only account `FT_WEBDAV_READONLY_USER`, blocks dotfiles, and isolates failed-auth rate limiting on unpublished loopback `127.0.0.1:5116`.
   - `scripts/ft_public_ban.py` parses sanitized audit logs (no raw filenames or tokens logged), buckets IPv6 by `/64`, and automatically bans scanners/brute-forcers for 24h.
3. **Controlled 3-Cloud Relay & Native 139 Chunked Upload**:
   - Prefers direct CMCC 139 share saving; falls back to controlled multi-cloud relay via isolated `FT_TRANSIT_DIR` (`0700`, disk watermark hysteresis `<100 GiB` pause / `>=150 GiB` resume, daily write cap `150 GiB`).
   - `scripts/lib/ft_139_uploader.py` implements native 100 MiB chunked upload with checkpoint resume, EOS expired-URL refresh, byte-size verification, 64 KiB Range verification, and known restricted-clip SHA-256 interception.
4. **Zero-Credential Server Alerting & Zero-Private-Key Encrypted Backup**:
   - The server writes structured health snapshots (`_fill/nas_alert_state.json`) and outbox events (`_fill/personal_feishu_outbox.json`) without holding external notification tokens.
   - Daily encrypted backups (`scripts/ft_backup_export.py`) use `age` X25519 public-key encryption inside a `noswap` tmpfs workspace — the server holds only the public key, never the decryption private key.
5. **Independent Third-Party Upstream Containers**:
   - Runtime container services (`cloud-auto-save-x`, `openlist` / `ft-webdav`, `pansou`, and optional `lucky`) are orchestrated as independent unmodified upstream open-source images over Docker networks and HTTP APIs; see [`THIRD_PARTY_NOTICES.md`](../THIRD_PARTY_NOTICES.md) for upstream repositories and license boundaries (AGPL-3.0 / MIT).
