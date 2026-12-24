# ==============================================================================
# CMCC Cloud Theater — Native Web Management Console (ft-web)
# Multi-stage build: React/Vite SPA -> Single-port FastAPI runtime
# Multi-arch: pure Node/Python build (no arch-specific binaries); works with
# Buildx for linux/amd64 and linux/arm64 using the official multi-arch bases.
# ==============================================================================

FROM node:22-alpine AS frontend-builder
WORKDIR /build/web/frontend

# Lockfile is tracked: require deterministic `npm ci` (no silent fallback).
COPY web/frontend/package.json web/frontend/package-lock.json ./
RUN npm ci --no-audit --no-fund

# Copy only frontend source & build configs (never host node_modules or dist)
COPY web/frontend/index.html \
     web/frontend/tsconfig.json \
     web/frontend/vite.config.ts \
     web/frontend/tailwind.config.ts \
     web/frontend/postcss.config.js ./
COPY web/frontend/src/ ./src/
RUN npm run build


FROM python:3.12-slim AS runtime
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONUTF8=1 \
    PYTHONPATH=/app \
    FT_BASE_DIR=/app \
    FT_WEB_PORT=8080 \
    FT_WEB_BIND_HOST=0.0.0.0

WORKDIR /app

RUN apt-get update \
    && apt-get install -y --no-install-recommends bash ca-certificates \
    && rm -rf /var/lib/apt/lists/*

COPY web/backend/requirements.txt /app/web/backend/requirements.txt
RUN pip install --no-cache-dir -r /app/web/backend/requirements.txt

COPY .env.example /app/.env.example
COPY scripts/ /app/scripts/
# Explicit whitelist only: never COPY the whole configs/ tree (host-local secrets must not be baked in).
COPY configs/nginx/render-nginx.sh /app/configs/nginx/render-nginx.sh
COPY configs/nginx/mv-public-only.conf.template /app/configs/nginx/mv-public-only.conf.template
COPY web/__init__.py /app/web/__init__.py
COPY web/backend/ /app/web/backend/
COPY --from=frontend-builder /build/web/dist/ /app/web/dist/

RUN groupadd -g 1000 theater \
    && useradd -u 1000 -g 1000 -m -s /bin/bash theater \
    && mkdir -p /app/_fill /app/nginx-public \
    && chown -R 1000:1000 /app/_fill /app/nginx-public

USER 1000:1000
EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD python3 -c "import os, urllib.request; urllib.request.urlopen(f'http://127.0.0.1:{os.environ.get(\"FT_WEB_PORT\", \"8080\")}/api/health', timeout=4)"

CMD ["sh", "-c", "exec python3 -m uvicorn web.backend.main:app --host ${FT_WEB_BIND_HOST:-0.0.0.0} --port ${FT_WEB_PORT:-8080} --no-access-log"]
