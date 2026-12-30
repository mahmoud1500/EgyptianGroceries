"""Tiny in-memory sliding-window rate limiter for abuse-prone endpoints.

Protects login/register/forgot-password/reset/change-password against
credential stuffing and email bombing. No external dependencies.

Notes/limits of this approach (see README production checklist):
- Buckets live in process memory: with multiple uvicorn workers each worker
  enforces its own counters. For production behind a proxy/CDN, enforce
  rate limiting at the edge as well.
- Client IP: by default the direct TCP peer (request.client.host) and
  X-Forwarded-For is ignored, because it is client-spoofable. That is the
  safe setting for local dev / direct exposure -- PROVIDED uvicorn is
  started with --no-proxy-headers, as both shipped start commands do
  (render.yaml, Dockerfile; pinned by tests). Uvicorn's default trusts a
  loopback peer and rewrites scope["client"] from X-Forwarded-For
  verbatim, so without the flag a loopback peer (local dev, same-host
  nginx/tunnel/sidecar) lets the client choose its own bucket in BOTH
  modes: header supposedly ignored yet honoured when the flag is off,
  and an attacker-chosen string as the "peer fallback" when it is on.
  Behind Render's / Google's proxies the peer is not loopback, uvicorn
  already ignores proxy headers there, and the flag is a no-op.
- IPv6 clients are bucketed by /64 prefix, not /128: one residential
  /64 otherwise yields effectively unlimited fresh buckets by rotating
  the host part (privacy addresses do this routinely). IPv4 stays /32;
  IPv4-mapped IPv6 collapses to the IPv4 form first.
- Behind a trusted proxy the peer is the proxy, so every visitor would
  share one bucket (limits go global). Set TRUST_PROXY_HEADERS=1 there,
  plus TRUST_PROXY_HOPS = how many entries from the RIGHT of
  X-Forwarded-For the trusted infrastructure vouches for:
    hops=1  rightmost entry is the client. Google Cloud Run called
            directly (run.app): the Google front end appends the real
            client IP as the last entry. Azure Container Apps direct
            ingress is the same shape (Microsoft Learn, "Ingress in
            Azure Container Apps": X-Forwarded-For is appended to if
            the client sent one, and only the rightmost IP is provided
            by Azure) -- so Azure also uses hops=1, NOT Render's 2.
            Copying Render's hops=2 to Azure would bucket on a
            client-supplied entry whenever one is prepended.
    hops=2  second-from-right is the client. Render today: the chain
            arrives as "<client-supplied...>, <client>, <cloudflare>"
            (all Render traffic passes through Cloudflare first), and
            likewise a GCP external Application Load Balancer appends
            "<client>, <load-balancer-ip>".
  Entries left of the trusted position are whatever the client sent and
  are never used, so prepending forged entries cannot change the bucket.
  ONLY enable this when the app is reachable solely through that proxy:
  anyone who can connect directly can forge the whole header. Do not
  "fix" this with uvicorn --forwarded-allow-ips=* instead; that trusts
  the leftmost (client-chosen) entry.
"""
from __future__ import annotations

import ipaddress
import os
import time
from collections import defaultdict, deque

from fastapi import HTTPException, Request

# scope:ip -> deque of monotonic timestamps of recent hits
_buckets: dict[str, deque[float]] = defaultdict(deque)
_MAX_BUCKETS = 20000  # safety cap on distinct keys held in memory

_TRUTHY = {"1", "true", "yes", "on"}
_MAX_TRUSTED_HOPS = 10


def _trust_proxy_headers() -> bool:
    # Anything unrecognised (including "0"/"false"/unset) means OFF:
    # fail safe to the TCP peer rather than trusting a spoofable header.
    return os.environ.get("TRUST_PROXY_HEADERS", "").strip().lower() in _TRUTHY


def _trusted_hops() -> int:
    try:
        hops = int(os.environ.get("TRUST_PROXY_HOPS", "1").strip())
    except ValueError:
        return 1
    if hops < 1:
        return 1
    return min(hops, _MAX_TRUSTED_HOPS)


def _parse_ip(entry: str) -> str | None:
    """Normalise one IP to its rate-limit bucket key, or None if not an IP.

    IPv4 -> itself. IPv4-mapped IPv6 -> the IPv4 form. Other IPv6 ->
    its /64 network (e.g. "2001:db8::/64"), so rotating host parts
    inside one /64 cannot mint fresh buckets.
    """
    entry = entry.strip()
    if entry.startswith("["):  # bracketed IPv6, optionally with :port
        closing = entry.find("]")
        if closing == -1:
            return None
        entry = entry[1:closing]
    entry = entry.split("%", 1)[0]  # drop IPv6 zone id, if any
    try:
        ip = ipaddress.ip_address(entry)
    except ValueError:
        # Some proxies append "ipv4:port"; a bare IPv6 has many colons,
        # so only retry the host part when there is exactly one colon.
        if entry.count(":") == 1:
            return _parse_ip(entry.rsplit(":", 1)[0])
        return None
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            return str(ip.ipv4_mapped)
        network = ipaddress.IPv6Network((ip, 64), strict=False)
        return f"{network.network_address}/64"
    return str(ip)


def _forwarded_client_ip(request: Request) -> str | None:
    # Join ALL X-Forwarded-For field lines in order. headers.get() would
    # return only the first line, which can be entirely client-supplied
    # if a proxy appends its own line instead of extending the existing
    # one; the trusted entries are at the end of the combined list.
    values = [
        value.decode("latin-1")
        for name, value in request.scope.get("headers", [])
        if name.lower() == b"x-forwarded-for"
    ]
    if not values:
        return None
    entries = [e.strip() for e in ",".join(values).split(",") if e.strip()]
    hops = _trusted_hops()
    if len(entries) < hops:
        # Chain shorter than the trusted infrastructure should produce:
        # do not fall back to a left (client-chosen) entry.
        return None
    # Malformed trusted entry -> None, caller falls back to the TCP peer.
    # Never walk left looking for a parseable entry: that is spoofable.
    return _parse_ip(entries[-hops])


def client_ip(request: Request) -> str:
    """Bucket key for this request's client (see module docstring)."""
    if _trust_proxy_headers():
        forwarded = _forwarded_client_ip(request)
        if forwarded is not None:
            return forwarded
    if request.client is not None and request.client.host:
        # Normalise the peer the same way (IPv6 /64, mapped-v4). A peer
        # host that does not parse as an IP means something upstream
        # rewrote it from client input (uvicorn proxy-headers without
        # --no-proxy-headers); never bucket on an attacker-chosen
        # string -- fall through to the shared "unknown" bucket.
        peer = _parse_ip(request.client.host)
        if peer is not None:
            return peer
    return "unknown"


def check_rate_limit(request: Request, scope: str, limit: int, window_seconds: int) -> None:
    """Allow `limit` hits per `window_seconds` for this scope+IP. Raises 429."""
    key = f"{scope}:{client_ip(request)}"
    now = time.monotonic()
    bucket = _buckets[key]
    cutoff = now - window_seconds
    while bucket and bucket[0] <= cutoff:
        bucket.popleft()
    if len(bucket) >= limit:
        raise HTTPException(
            status_code=429,
            detail="Too many attempts — please wait a bit and try again.",
            headers={"Retry-After": str(window_seconds)},
        )
    bucket.append(now)
    if len(_buckets) > _MAX_BUCKETS:
        # Memory safety valve: drop all counters (fail open, briefly).
        _buckets.clear()
