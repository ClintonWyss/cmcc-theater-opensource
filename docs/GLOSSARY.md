# Plain-Language Glossary

This glossary explains project-specific terms referenced in the README and management console without assuming prior NAS or DevOps experience.

- **STRM File (`.strm`)**: A tiny plain-text pointer file containing a playback URL instead of gigabytes of local video data. Media players (Infuse, VidHub, Filmly/NetEase Popcorn, Emby, Jellyfin) scrape `.strm` files exactly like local videos.
- **302 Direct Play**: When a player requests a `.strm` URL, the gateway replies with an HTTP `302` redirect pointing directly to the cloud provider's official CDN. Video bytes flow straight from the cloud CDN to your TV/phone without saturating your home broadband upload.
- **Double-Buffer STRM Publish (`strm_raw/` -> `strm/`)**: Sync jobs write draft `.strm` files into `strm_raw/` first. `ft_strm_publish.py` validates every file, excludes staging folders (`_incoming/`, `_quarantine/`), and only publishes changes to the live `strm/` folder if everything passes integrity checks.
- **Anti-Mass-Delete Gate (`ft_strm_guard.py`)**: If a cloud API glitch returns an empty folder and threatens to delete more than the configured threshold of `.strm` files, publishing automatically pauses and preserves the last known-good library snapshot.
- **Unified Content Filter (`ft_content_filter.py`)**: A configurable rule layer in `ft_policy.json` that blocks non-scripted or unwanted categories (TMDB genres `99` Documentary, `10763` News, `10764` Reality, `10767` Talk, vertical micro-dramas, AI comic dramas, and N-in-1 compilation cuts) while respecting user whitelists and avoiding false positives on legitimate tags like `[AI简中]` subtitles.
- **Title Aliases (`title_aliases`)**: Optional alternate drama titles (for example, a show listed under one title on Douban and shared under a working title on cloud drives) searched with strict year guards so newly aired dramas are never missed.
- **Tier 1 / Tier 2 / Tier 3 Sources**:
  - *Tier 1*: Direct CMCC 139 cloud share links (fastest, zero local disk transit).
  - *Tier 2 / Tier 3 (Optional Addon)*: Secondary cloud drives (`guangya` / `115`) used as a nightly fallback when a show has no 139 share yet.
- **Decoupled Worker (`ft-worker`)**: An optional slim Python container (`--profile worker`) that runs periodic maintenance jobs outside `ft-web` and honors `FT_SCHEDULER_OWNER` so `ft-worker` stays passive when host cron owns scheduling. Host cron itself does not read `FT_SCHEDULER_OWNER`; disable host crontab entries when switching ownership to `worker`.
- **3-Layer Hash Dedup & Staging TTL GC (`hash_dedup`)**: Full-tree SHA-256 duplicate detection with deterministic keep priority, fail-closed cross-TMDB conflict reporting, and TTL-based cloud staging reclamation (`staging_ttl_days`, `protect_restricted_review`).
