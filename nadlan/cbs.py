"""Israel Central Bureau of Statistics (CBS / למ"ס) Price Indices API.

Official, documented, key-less: https://api.cbs.gov.il/index
Series 40010 = מדד מחירי הדירות (Housing Price Index).

Caveats that are part of the data, surfaced in every tool response: the index
is effectively bi-monthly (published mid-month from deals 2-3 months old),
and the last three index values are provisional and get revised.
"""

from __future__ import annotations

from typing import Any

import httpx

from .http_util import TIMEOUT, USER_AGENT, RateLimiter, TTLCache, request_with_retry

CBS_BASE = "https://api.cbs.gov.il/index"
HOUSING_SERIES = 40010
CACHE_CBS = 24 * 3600  # 1 day


class CBSClient:
    def __init__(self) -> None:
        self._cache = TTLCache()
        self._limiter = RateLimiter(2.0)
        self._client = httpx.Client(
            timeout=TIMEOUT,
            headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
        )

    def housing_price_index(self, periods: int = 12) -> dict:
        key = f"cbs:40010:{periods}"
        cached = self._cache.get(key)
        if cached is not None:
            return cached
        resp = request_with_retry(
            self._client,
            "GET",
            f"{CBS_BASE}/data/price",
            limiter=self._limiter,
            params={"id": HOUSING_SERIES, "format": "json"},
        )
        resp.raise_for_status()
        data = resp.json()
        series = (data.get("month") or [{}])[0]
        entries = series.get("date") or []
        points: list[dict[str, Any]] = []
        for e in entries[:periods]:
            base = e.get("currBase") or {}
            points.append(
                {
                    "year": e.get("year"),
                    "month": e.get("month"),
                    "month_name": e.get("monthDesc"),
                    "index_value": base.get("value"),
                    "index_base": base.get("baseDesc"),
                    "change_pct_monthly": e.get("percent"),
                    "change_pct_yearly": e.get("percentYear"),
                }
            )
        out = {
            "series_code": HOUSING_SERIES,
            "series_name": series.get("name"),
            "periods_returned": len(points),
            "points": points,
        }
        self._cache.set(key, out, CACHE_CBS)
        return out
