"""Public base URL for canonical / Open Graph links (Dec 2026, Azure prep).

Behind a TLS-terminating proxy (Azure Container Apps ingress, Cloud Run,
Render) the app itself only ever sees plain HTTP, and uvicorn runs with
--no-proxy-headers (load-bearing for app/ratelimit.py), so
``request.base_url`` reports ``http://<host>/`` even for visitors who
arrived over HTTPS. The SEO shell built its canonical and og:url/og:image
from that, i.e. every public page canonicalised to an http:// URL that
redirects to https:// (verified locally Dec 28, 2026).

Resolution order for the public base:

1. ``FRONTEND_URL`` when set to a valid http(s) URL. This is the same
   variable Stripe redirects and email links already use, so one env var
   names the public site everywhere. It also pins the canonical domain
   while the same build is reachable on several hosts at once (Render
   public + Cloud Run proving + Azure): pages served from a proving host
   canonicalise to the real public domain instead of declaring
   themselves duplicates, and the Host header can no longer poison the
   canonical. At cutover, update FRONTEND_URL to the new public domain.
2. Otherwise the request's own base URL, with the scheme upgraded from
   ``X-Forwarded-Proto`` -- but ONLY when TRUST_PROXY_HEADERS is set,
   the same trust gate as the rate limiter. Azure Container Apps
   ingress overwrites X-Forwarded-Proto with the client's protocol (it
   cannot be spoofed through the ingress), and Cloud Run / Render set
   it likewise. With the flag off the header is ignored, exactly as
   X-Forwarded-For is.
"""
from __future__ import annotations

import os
from urllib.parse import urlsplit

_TRUTHY = {"1", "true", "yes", "on"}


def _frontend_url_base() -> str | None:
    raw = (os.environ.get("FRONTEND_URL") or "").strip().rstrip("/")
    if not raw:
        return None
    parts = urlsplit(raw)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return None  # malformed: fall back to the request, never guess
    return raw


def public_base_url(request) -> str:
    """Public origin of the site, no trailing slash (e.g. https://host)."""
    configured = _frontend_url_base()
    if configured:
        return configured
    base = str(request.base_url).rstrip("/")
    if os.environ.get("TRUST_PROXY_HEADERS", "").strip().lower() in _TRUTHY:
        # First entry only; Azure/Cloud Run/Render send a single value.
        proto = request.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower()
        if proto in ("http", "https"):
            parts = urlsplit(base)
            if parts.scheme != proto:
                base = parts._replace(scheme=proto).geturl().rstrip("/")
    return base
