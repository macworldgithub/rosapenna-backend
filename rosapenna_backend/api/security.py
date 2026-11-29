"""Shared API-key and per-client rate-limit dependencies."""

import hmac
import ipaddress
import threading
import time
from collections import OrderedDict, deque
from typing import Optional

from fastapi import Depends, Header, HTTPException, Request

from rosapenna_backend.config import settings

_rate_buckets: OrderedDict[str, deque[float]] = OrderedDict()
_rate_lock = threading.Lock()


def verify_api_key(x_api_key: Optional[str] = Header(default=None, alias="X-API-Key")):
    if settings.environment.strip().lower() != "production" and settings.security_bypass_in_dev:
        if x_api_key and settings.api_key and not hmac.compare_digest(x_api_key, settings.api_key):
            raise HTTPException(status_code=401, detail="Missing or invalid X-API-Key header")
        return
    if not settings.api_key:
        raise HTTPException(status_code=503, detail="API authentication is not configured")
    if not x_api_key or not hmac.compare_digest(x_api_key, settings.api_key):
        raise HTTPException(status_code=401, detail="Missing or invalid X-API-Key header")

def rate_limit(request: Request):
    if settings.environment.strip().lower() != "production" and settings.security_bypass_in_dev:
        return
    peer_ip = request.client.host if request.client else "unknown"
    client_ip = peer_ip
    try:
        peer = ipaddress.ip_address(peer_ip)
        trusted = any(peer in ipaddress.ip_network(cidr.strip(), strict=False)
                      for cidr in settings.trusted_proxy_cidrs.split(",") if cidr.strip())
        forwarded = request.headers.get("x-forwarded-for", "")
        if trusted and forwarded:
            chain = [part.strip() for part in forwarded.split(",")]
            chain.append(peer_ip)
            while len(chain) > 1:
                candidate = chain.pop()
                try:
                    candidate_ip = ipaddress.ip_address(candidate)
                except ValueError:
                    client_ip = peer_ip
                    break
                if not any(candidate_ip in ipaddress.ip_network(cidr.strip(), strict=False)
                           for cidr in settings.trusted_proxy_cidrs.split(",") if cidr.strip()):
                    client_ip = str(candidate_ip)
                    break
                client_ip = str(candidate_ip)
    except ValueError:
        client_ip = peer_ip
    with _rate_lock:
        now = time.monotonic()
        cutoff = now - 60.0
        while _rate_buckets:
            oldest_client, oldest_bucket = next(iter(_rate_buckets.items()))
            if oldest_bucket[-1] >= cutoff:
                break
            del _rate_buckets[oldest_client]
        bucket = _rate_buckets.setdefault(client_ip, deque())
        while bucket and bucket[0] < cutoff:
            bucket.popleft()
        if len(bucket) >= settings.rate_limit_per_minute:
            raise HTTPException(status_code=429, detail="Rate limit exceeded, slow down")
        bucket.append(now)
        _rate_buckets.move_to_end(client_ip)

COMMON_DEPS = [Depends(rate_limit), Depends(verify_api_key)]
