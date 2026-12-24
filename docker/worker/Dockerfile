# ==============================================================================
# CMCC Cloud Theater — Decoupled Background Worker (ft-worker)
# Minimal Python 3.12 non-root runtime (no Node.js, no Docker socket)
# Multi-arch: pure Python runtime on the official multi-arch Python base
# (linux/amd64 and linux/arm64 via Buildx; no arch-specific binaries).
# ==============================================================================

FROM python:3.12-slim AS runtime
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONUTF8=1 \
    PYTHONPATH=/app:/app/scripts \
    FT_BASE_DIR=/app \
    FT_SCHEDULER_OWNER=worker \
    FT_WORKER_INTERVAL_SEC=900 \
    FT_WORKER_JOBS=healthcheck,transit_gc

WORKDIR /app

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates \
    && rm -rf /var/lib/apt/lists/*

COPY .env.example /app/.env.example
COPY scripts/ /app/scripts/
# Explicit whitelist only: never COPY the whole configs/ tree (host-local secrets must not be baked in).
COPY configs/policy/ft_policy.example.json /app/configs/policy/ft_policy.example.json
COPY configs/llm.env.example /app/configs/llm.env.example

RUN groupadd -g 1000 theater \
    && useradd -u 1000 -g 1000 -m -s /bin/sh theater \
    && mkdir -p /app/_fill /app/strm /app/strm_raw /app/runtime/_ft_transit \
    && chown -R 1000:1000 /app/_fill /app/strm /app/strm_raw /app/runtime/_ft_transit

USER 1000:1000

HEALTHCHECK --interval=60s --timeout=5s --start-period=30s --retries=3 \
    CMD python3 /app/scripts/ft_worker.py --health

CMD ["python3", "/app/scripts/ft_worker.py"]
