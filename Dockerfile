# Osiris (Egyptian Home Food Marketplace) — Cloud Run image.
# Prep only (Dec 21, 2026): built/tested locally, NOT deployed.
#
# Layout inside the image mirrors the repo root, which is what the code
# expects: backend/app/main.py walks up from itself to find frontend/,
# frontend-vendor/ sits beside frontend/, and photo_uploads.py defaults
# to <root>/frontend/img/uploads.
#
# Python 3.12.16 is the current 3.12.x security patch level (verified
# Dec 21, 2026: docs.python.org 3.12.16 + Docker Hub 3.12.16-slim).
# This intentionally diverges from render.yaml, which still pins
# PYTHON_VERSION 3.12.4 (June 2024) for the live Render service — the
# Cloud Run image should not inherit that stale patch level. Same
# 3.12 minor, so no app changes; bump this pin as 3.12.x patches land
# (or switch to floating python:3.12-slim if rebuilds become routine).
# Note: *-slim now tracks Debian trixie; 3.12.16-slim-bookworm exists
# if a future rebuild ever needs the older Debian base.
FROM python:3.12.16-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PORT=8080

WORKDIR /app

# Dependencies first (layer-cached unless requirements.txt changes).
# Every package in requirements.txt is pinned with ==.
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

# App code + both frontends. .dockerignore keeps secrets (.env*),
# databases (*.db), node_modules/.agents/Neon tooling, tests and
# runtime uploads out of the build context entirely. .gcloudignore
# mirrors it for `gcloud run deploy --source`, which filters the
# upload by .gcloudignore/.gitignore and does NOT read .dockerignore
# (Cloud Build then applies .dockerignore again — defense in depth).
COPY backend ./backend
COPY frontend ./frontend
COPY frontend-vendor ./frontend-vendor

# Run as non-root. The only path the app writes at runtime is the
# upload dir (photo_uploads.py mkdirs it at import), so create it and
# hand just that tree to the app user; code stays root-owned/read-only.
RUN useradd --create-home --uid 10001 appuser \
    && mkdir -p frontend/img/uploads/videos \
    && chown -R appuser:appuser frontend/img/uploads
USER appuser

EXPOSE 8080

# Cloud Run injects $PORT (default 8080). NO seed-on-boot: seeding a
# fresh database is a deliberate one-time manual step
# (`cd backend && python -m app.seed`, vendors/dishes only, no
# accounts — see DEPLOY.md). The app creates/migrates tables and
# removes legacy demo accounts on startup by itself.
#
# --no-proxy-headers is load-bearing for the rate limiter
# (app/ratelimit.py reads X-Forwarded-For itself, from the right).
# Uvicorn's default trusts a loopback peer and rewrites the client
# address from X-Forwarded-For verbatim, which would let a client
# choose its own rate-limit bucket whenever the peer is loopback.
# Behind Google's front end the peer is not loopback, so uvicorn
# already ignores proxy headers there and this flag changes nothing
# in production; it closes the loopback case (local runs of this
# image, same-host proxies). Pinned by
# backend/tests/test_ratelimit_client_ip.py -- do not drop it.
CMD ["sh", "-c", "cd backend && exec uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8080} --no-proxy-headers"]
