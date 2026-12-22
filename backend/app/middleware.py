# Copyright 2027 Bodapati Bharat Chandra. All rights reserved.
# Licensed under the Apache License, Version 2.0
# SPDX-License-Identifier: Apache-2.0
# Project: FactCheckAI � https://github.com/BharatChandra-sys/fake-news-extension
"""
Security + observability middleware.

- Rate limiting (per-IP, per-route, in-memory sliding window)
- Request body size guard
- Security headers (HSTS, X-Frame-Options, etc.)
- Request ID injection (X-Request-ID header)
- Structured request logging (method, path, status, duration, request_id)
"""
import hashlib
import ipaddress
import os
import time
import uuid
import logging
from collections import defaultdict
from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware

logger = logging.getLogger(__name__)

# ── Rate limit config per route prefix ───────────────────────
_LIMITS = {
    "/auth/login":           (10,  60),
    "/auth/signup":          (5,   60),
    "/auth/forgot-password": (5,  300),
    "/auth/reset-password":  (5,   60),
    "/auth/google":          (10,  60),
    "/check/stream":         (15,  60),   # each check can cost two model calls
    "/message":              (20,  60),   # Lowered from 30 to protect AI limits
    "/feedback":             (20,  60),
    "/stats":                (30,  60),
    "/credibility":          (20,  60),
    "/history":              (60,  60),
}
_DEFAULT_LIMIT = (60, 60)

_store: dict = defaultdict(list)
last_activity = 0.0   # time of the last real request (health checks and keep-alive pings excluded)
MAX_BODY_BYTES = 2 * 1024 * 1024  # 2 MB — allows compressed image base64
_last_store_cleanup = 0.0
_STORE_CLEANUP_INTERVAL = 300  # prune every 5 minutes

# Security headers applied to every response
_SECURITY_HEADERS = {
    "X-Content-Type-Options":    "nosniff",
    "X-Frame-Options":           "DENY",
    "X-XSS-Protection":          "1; mode=block",
    "Referrer-Policy":           "strict-origin-when-cross-origin",
    "Strict-Transport-Security": "max-age=31536000; includeSubDomains",
    "Permissions-Policy":        "geolocation=(), microphone=(), camera=()",
    "Content-Security-Policy":   (
        "default-src 'self'; "
        "script-src 'self' 'unsafe-inline'; "
        "style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data: https:; "
        "connect-src 'self' https:; "
        "frame-ancestors 'none';"
    ),
}


def _get_limit(path: str):
    """The limit for a path and the bucket it counts against.

    The bucket is the matching route group, not the full path, so
    /history/sessions/1 and /history/sessions/2 share one allowance.
    """
    for prefix, limit in _LIMITS.items():
        if path.startswith(prefix):
            return limit, prefix
    return _DEFAULT_LIMIT, "/" + path.strip("/").split("/", 1)[0]


def _caller(request: Request, path: str) -> str:
    """Who to count a request against: the signed-in account when the token is
    valid, otherwise the IP. The token's signature is checked, because keying
    on the raw header would let a caller get a fresh allowance on every request
    by sending a made-up one. Sign-in routes always count by IP. X-Forwarded-For
    can be set by the client, which is why a verified account is the stronger key."""
    auth = request.headers.get("Authorization", "")
    if auth.startswith("Bearer ") and not path.startswith("/auth"):
        try:
            from app.auth import decode_token
            sub = decode_token(auth[7:].strip()).get("sub")
            if sub is not None:
                return f"u:{sub}"
        except Exception:
            pass    # invalid or expired: counted like an anonymous caller
    return _client_ip(request)


# ── Client IP behind proxies ─────────────────────────────────
# X-Forwarded-For is a list the client starts and each proxy appends to, so
# only the entries our own proxies added can be believed. Read it from the
# right, skip addresses that belong to a proxy, and the first one left is the
# client. The header is only used at all when the connection itself comes
# from a proxy; a direct caller's header is ignored. Taking the leftmost entry
# (as this used to) let anyone pick their own IP and dodge every per-IP limit.
#
# Proxies: private and loopback networks (Render's load balancer) and
# Cloudflare's published ranges (https://www.cloudflare.com/ips, fetched
# 2026-12-22), which Render uses in front of services. TRUSTED_PROXY_CIDRS
# adds more, comma-separated.
_CLOUDFLARE = (
    "173.245.48.0/20", "103.21.244.0/22", "103.22.200.0/22", "103.31.4.0/22", "141.101.64.0/18",
    "108.162.192.0/18", "190.93.240.0/20", "188.114.96.0/20", "197.234.240.0/22", "198.41.128.0/17",
    "162.158.0.0/15", "104.16.0.0/13", "104.24.0.0/14", "172.64.0.0/13", "131.0.72.0/22",
    "2400:cb00::/32", "2606:4700::/32", "2803:f800::/32", "2405:b500::/32", "2405:8100::/32",
    "2a06:98c0::/29", "2c0f:f248::/32",
)
_PROXY_NETS = tuple(
    ipaddress.ip_network(c.strip(), strict=False)
    for c in (*_CLOUDFLARE, *os.getenv("TRUSTED_PROXY_CIDRS", "").split(","))
    if c.strip()
)


def _parse_ip(value: str):
    value = (value or "").strip().strip('"')
    if value.startswith("[") and "]" in value:            # [v6]:port
        value = value[1:value.index("]")]
    elif value.count(":") == 1:                             # v4:port
        value = value.split(":", 1)[0]
    try:
        return ipaddress.ip_address(value)
    except ValueError:
        return None


def _is_proxy(ip) -> bool:
    if ip is None:
        return False
    if getattr(ip, "ipv4_mapped", None):
        ip = ip.ipv4_mapped
    return ip.is_private or ip.is_loopback or ip.is_link_local or any(ip in net for net in _PROXY_NETS)


_ip_shape_logged = False


def _log_ip_shape_once(peer_is_proxy: bool, hops: list, chosen) -> None:
    """One line per process describing the proxy chain (no addresses), so a
    deploy can confirm the client IP is read from the right place. If it says
    peer=public with a forwarded header, add the load balancer's range to
    TRUSTED_PROXY_CIDRS."""
    global _ip_shape_logged
    if _ip_shape_logged or not hops:
        return
    _ip_shape_logged = True
    kinds = ["proxy" if _is_proxy(_parse_ip(h)) else ("client" if _parse_ip(h) else "junk") for h in hops]
    logger.info("client-ip: peer=%s, X-Forwarded-For has %d entries %s, using %s",
                "proxy" if peer_is_proxy else "public", len(hops), kinds,
                "the peer" if chosen is None else f"entry {chosen + 1} from the right")


def _client_ip(request: Request) -> str:
    peer = request.client.host if request.client else ""
    hops = [h for h in request.headers.get("X-Forwarded-For", "").split(",") if h.strip()]
    if not _is_proxy(_parse_ip(peer)):
        _log_ip_shape_once(False, hops, None)
        return peer or "unknown"                            # direct caller: its header could say anything
    for n, hop in enumerate(reversed(hops)):
        ip = _parse_ip(hop)
        if ip is None:
            break                                           # junk: nothing to its left can be trusted
        if not _is_proxy(ip):
            _log_ip_shape_once(True, hops, n)
            return str(ip)
    _log_ip_shape_once(True, hops, None)
    return peer or "unknown"


class SecurityMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        path = request.url.path
        request_id = request.headers.get("X-Request-ID") or str(uuid.uuid4())[:8]
        start = time.perf_counter()

        # ── Skip health checks ────────────────────────────────
        if path.startswith("/health"):
            response = await call_next(request)
            return response
        global last_activity
        last_activity = time.time()

        # ── Request body size guard ───────────────────────────
        content_length = request.headers.get("content-length")
        if content_length and int(content_length) > MAX_BODY_BYTES:
            return JSONResponse(
                status_code=413,
                content={"detail": "Request body too large (max 2 MB)"},
            )

        # ── Rate limiting ─────────────────────────────────────
        (max_req, window), bucket = _get_limit(path)
        ip  = _client_ip(request)
        key = f"{_caller(request, path)}:{bucket}"
        now = time.time()

        # Periodic cleanup to prevent unbounded memory growth
        global _last_store_cleanup
        if now - _last_store_cleanup > _STORE_CLEANUP_INTERVAL:
            stale = [k for k, ts in _store.items() if not ts or ts[-1] < now - 3600]
            for k in stale:
                del _store[k]
            _last_store_cleanup = now

        _store[key] = [t for t in _store[key] if t > now - window]

        if len(_store[key]) >= max_req:
            logger.warning("rate_limit ip=%s path=%s request_id=%s", ip, path, request_id)
            return JSONResponse(
                status_code=429,
                content={"detail": "Too many requests. Please slow down."},
                headers={"Retry-After": str(window), "X-Request-ID": request_id},
            )
        _store[key].append(now)

        # ── Process request ───────────────────────────────────
        response = await call_next(request)
        duration_ms = round((time.perf_counter() - start) * 1000, 1)

        # ── Structured access log ─────────────────────────────
        logger.info(
            "request method=%s path=%s status=%s duration_ms=%s ip=%s request_id=%s",
            request.method, path, response.status_code, duration_ms, ip, request_id,
        )

        # ── Security headers ──────────────────────────────────
        for header, value in _SECURITY_HEADERS.items():
            response.headers[header] = value
        response.headers["X-Request-ID"] = request_id

        return response
