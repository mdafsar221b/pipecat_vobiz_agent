"""Development-only API authentication, call-ownership guards, and rate limiting."""

from __future__ import annotations

import hmac
import time
from collections import defaultdict, deque

from fastapi import HTTPException, Request, status

from app.config import Settings, is_placeholder_secret
from app.db.models import CallRecord


class SlidingWindowRateLimiter:
    """Thread/async-safe per-key sliding-window HTTP rate limiter."""

    def __init__(self, *, max_requests: int = 240, window_seconds: float = 60.0) -> None:
        self._max_requests = max(1, int(max_requests))
        self._window = max(1.0, float(window_seconds))
        self._hits: dict[str, deque[float]] = defaultdict(deque)

    def check(self, key: str) -> bool:
        """Record a hit and return True if allowed, False if rate-limited."""
        now = time.monotonic()
        cutoff = now - self._window
        bucket = self._hits[key]
        while bucket and bucket[0] < cutoff:
            bucket.popleft()
        if len(bucket) >= self._max_requests:
            return False
        bucket.append(now)
        return True


def verify_dev_bearer_token(request: Request, settings: Settings) -> str:
    """Enforce development environment + Bearer token authentication."""
    if settings.APP_ENV not in ("development", "testing"):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Development endpoints are disabled outside development/testing environments.",
        )

    expected = settings.API_BEARER_TOKEN.get_secret_value()
    if is_placeholder_secret(expected):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="API_BEARER_TOKEN is not configured for development access.",
        )

    auth_header = request.headers.get("Authorization") or ""
    if not auth_header.startswith("Bearer "):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing Bearer authentication token.",
        )

    supplied = auth_header[7:].strip()
    if not supplied or not hmac.compare_digest(supplied, expected):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid development authentication token.",
        )
    return supplied


def verify_call_ownership(call_record: CallRecord, request: Request) -> None:
    """Validate optional X-Operator call ownership when call metadata specifies an owner."""
    owner = str(call_record.metadata.get("owner") or "").strip()
    if not owner:
        return
    requester = (request.headers.get("X-Operator") or "").strip()
    if requester and not hmac.compare_digest(requester, owner):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Caller does not own this call record.",
        )
