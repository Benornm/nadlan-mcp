"""Shared HTTP plumbing: TTL cache, outbound rate limiting, split timeouts,
one retry with backoff, and Retry-After handling.

Also sanitises NO_PROXY at import time: some sandboxes export bracketed IPv6
entries (``[::1]``) that make httpx raise ``InvalidURL: Invalid port`` for
*every* request. Stripping the brackets is harmless elsewhere.
"""

from __future__ import annotations

import os
import threading
import time
from typing import Any

import httpx


def _sanitize_no_proxy() -> None:
    for key in ("NO_PROXY", "no_proxy"):
        raw = os.environ.get(key)
        if raw and "[" in raw:
            parts = [p.strip().strip("[]") for p in raw.split(",") if p.strip()]
            # keep it minimal and always valid for httpx's parser
            keep = [p for p in parts if p in ("localhost", "127.0.0.1", "::1")]
            os.environ[key] = ",".join(keep or ["localhost", "127.0.0.1"])


_sanitize_no_proxy()

USER_AGENT = "NadlanMCP/1.0 (personal use; read-only Israeli real-estate data)"
TIMEOUT = httpx.Timeout(connect=5.0, read=20.0, write=10.0, pool=5.0)


class TTLCache:
    """Thread-safe in-memory cache with per-entry TTL (seconds)."""

    def __init__(self) -> None:
        self._data: dict[str, tuple[float, Any]] = {}
        self._lock = threading.Lock()

    def get(self, key: str) -> Any | None:
        now = time.monotonic()
        with self._lock:
            item = self._data.get(key)
            if item and item[0] > now:
                return item[1]
            if item:
                del self._data[key]
        return None

    def set(self, key: str, value: Any, ttl: float) -> None:
        with self._lock:
            self._data[key] = (time.monotonic() + ttl, value)


class RateLimiter:
    """Minimum-interval limiter (~N requests/second), thread-safe."""

    def __init__(self, max_per_second: float) -> None:
        self._interval = 1.0 / max_per_second
        self._next_ok = 0.0
        self._lock = threading.Lock()

    def wait(self) -> None:
        with self._lock:
            now = time.monotonic()
            delay = max(0.0, self._next_ok - now)
            self._next_ok = max(now, self._next_ok) + self._interval
        if delay:
            time.sleep(delay)


def request_with_retry(
    client: httpx.Client,
    method: str,
    url: str,
    *,
    limiter: RateLimiter | None = None,
    **kwargs: Any,
) -> httpx.Response:
    """One retry (with backoff) on 5xx / network errors; honours Retry-After."""
    last_exc: Exception | None = None
    for attempt in (0, 1):
        if limiter:
            limiter.wait()
        try:
            resp = client.request(method, url, **kwargs)
        except httpx.RequestError as exc:
            last_exc = exc
            if attempt == 0:
                time.sleep(0.8)
                continue
            raise
        if resp.status_code >= 500 and attempt == 0:
            retry_after = resp.headers.get("Retry-After")
            delay = 0.8
            if retry_after:
                try:
                    delay = min(float(retry_after), 5.0)
                except ValueError:
                    pass
            time.sleep(delay)
            continue
        if resp.status_code == 429 and attempt == 0:
            retry_after = resp.headers.get("Retry-After")
            delay = 1.5
            if retry_after:
                try:
                    delay = min(float(retry_after), 10.0)
                except ValueError:
                    pass
            time.sleep(delay)
            continue
        return resp
    assert last_exc is not None
    raise last_exc


def get_json(client: httpx.Client, url: str, *, limiter: RateLimiter | None = None, **kwargs: Any) -> Any:
    resp = request_with_retry(client, "GET", url, limiter=limiter, **kwargs)
    resp.raise_for_status()
    return resp.json()
