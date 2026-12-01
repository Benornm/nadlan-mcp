"""GovMap individual-deals client (www.govmap.gov.il/api).

Design adapted from nitzpo/nadlan-mcp (MIT) — see README attribution; this is
an original httpx implementation written for this server, not a copy.

Endpoints (no auth):
- POST /search-service/autocomplete        address -> ITM/Web-Mercator point
- GET  /real-estate/deals/{x},{y}/{radius} polygon discovery
- GET  /real-estate/street-deals/{polygon_id}
- GET  /real-estate/neighborhood-deals/{polygon_id}

IMPORTANT (verified live 2026-12-02): the /real-estate/* endpoints currently
answer ``{"message": "reCAPTCHA token is required"}`` to programmatic
callers. We do NOT mint or bypass reCAPTCHA tokens — the tools surface this
honestly as `govmap_recaptcha_gated` with an empty deal list.
"""

from __future__ import annotations

import re
import statistics
from typing import Any

import httpx

from .http_util import TIMEOUT, USER_AGENT, RateLimiter, TTLCache, request_with_retry

GOVMAP_BASE = "https://www.govmap.gov.il/api"
CACHE_DEALS = 3600  # 1 hour


class GovMapGated(RuntimeError):
    """Raised when GovMap answers with its reCAPTCHA-required message."""


def _pick(raw: dict, *names: str) -> Any:
    for n in names:
        if raw.get(n) is not None:
            return raw[n]
    return None


def normalize_deal(raw: dict) -> dict | None:
    """Normalise one GovMap deal (camelCase API or snake_case fixture shape)."""
    price = _pick(raw, "dealAmount", "deal_amount")
    if price is None:
        return None
    try:
        price_f = float(price)
    except (TypeError, ValueError):
        return None
    date_raw = str(_pick(raw, "dealDate", "deal_date") or "")[:10]
    area = _pick(raw, "assetArea", "asset_area")
    try:
        area_f = float(area) if area is not None else None
    except (TypeError, ValueError):
        area_f = None
    ppsqm = round(price_f / area_f, 2) if area_f and area_f > 0 else None
    return {
        "deal_id": _pick(raw, "dealId", "objectid", "objectId"),
        "price_ils": price_f,
        "date": date_raw or None,
        "area_sqm": area_f,
        "rooms": _pick(raw, "assetRoomNum", "rooms"),
        "floor": _pick(raw, "floorNo", "floor"),
        "street": _pick(raw, "streetNameHeb", "street_name", "streetName"),
        "house_number": _pick(raw, "houseNum", "house_number"),
        "settlement": _pick(raw, "settlementNameHeb", "settlement_name_heb"),
        "neighborhood": _pick(raw, "neighborhood"),
        "property_type": _pick(
            raw, "dealNatureDescription", "propertyTypeDescription", "property_type_description"
        ),
        "price_per_sqm_ils": ppsqm,
    }


def _quantile(sorted_vals: list[float], q: float) -> float:
    if not sorted_vals:
        return 0.0
    pos = (len(sorted_vals) - 1) * q
    lo = int(pos)
    hi = min(lo + 1, len(sorted_vals) - 1)
    frac = pos - lo
    return sorted_vals[lo] * (1 - frac) + sorted_vals[hi] * frac


def filter_outliers(deals: list[dict]) -> tuple[list[dict], int]:
    """Basic sanity + IQR filtering. Returns (kept, removed_count).

    Hard bounds: price >= ₪100k; ₪/sqm within 1,000–150,000 when known.
    Then, with >=8 priced-per-sqm samples, a 1.5*IQR fence on ₪/sqm.
    """
    kept: list[dict] = []
    for d in deals:
        if d["price_ils"] < 100_000:
            continue
        ppsqm = d.get("price_per_sqm_ils")
        if ppsqm is not None and not (1_000 <= ppsqm <= 150_000):
            continue
        kept.append(d)
    removed = len(deals) - len(kept)
    ppsqms = sorted(d["price_per_sqm_ils"] for d in kept if d.get("price_per_sqm_ils"))
    if len(ppsqms) >= 8:
        q1, q3 = _quantile(ppsqms, 0.25), _quantile(ppsqms, 0.75)
        iqr = q3 - q1
        if iqr > 0:
            lo, hi = q1 - 1.5 * iqr, q3 + 1.5 * iqr
            before = len(kept)
            kept = [
                d
                for d in kept
                if d.get("price_per_sqm_ils") is None or lo <= d["price_per_sqm_ils"] <= hi
            ]
            removed += before - len(kept)
    return kept, removed


def deal_stats(deals: list[dict]) -> dict:
    prices = [d["price_ils"] for d in deals]
    ppsqms = [d["price_per_sqm_ils"] for d in deals if d.get("price_per_sqm_ils")]
    dates = sorted(d["date"] for d in deals if d.get("date"))
    return {
        "deal_count": len(deals),
        "median_price_ils": statistics.median(prices) if prices else None,
        "median_price_per_sqm_ils": statistics.median(ppsqms) if ppsqms else None,
        "date_range": {"from": dates[0], "to": dates[-1]} if dates else None,
    }


class GovMapClient:
    def __init__(self) -> None:
        self._cache = TTLCache()
        self._limiter = RateLimiter(4.0)  # GovMap: <= ~4 req/s
        self._client = httpx.Client(
            timeout=TIMEOUT,
            headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
        )

    def _request(self, method: str, url: str, **kwargs: Any) -> Any:
        resp = request_with_retry(self._client, method, url, limiter=self._limiter, **kwargs)
        # The reCAPTCHA gate answers 403 with a JSON message — check BEFORE
        # raise_for_status so callers get the honest gated signal, not a 403.
        try:
            data = resp.json()
        except Exception:
            data = None
        if isinstance(data, dict) and "reCAPTCHA" in str(data.get("message", "")):
            raise GovMapGated(
                "GovMap currently requires a reCAPTCHA token for this endpoint; "
                "programmatic access is gated and no deals are returned. "
                "This server does not bypass reCAPTCHA."
            )
        resp.raise_for_status()
        return data

    # -- autocomplete -------------------------------------------------------- #
    def autocomplete(self, address: str) -> list[dict]:
        key = f"gm:auto:{address}"
        cached = self._cache.get(key)
        if cached is not None:
            return cached
        data = self._request(
            "POST",
            f"{GOVMAP_BASE}/search-service/autocomplete",
            json={
                "searchText": address,
                "language": "he",
                "isAccurate": False,
                "maxResults": 10,
            },
        )
        results = data.get("results") or []
        self._cache.set(key, results, CACHE_DEALS)
        return results

    @staticmethod
    def point_from_result(result: dict) -> tuple[float, float] | None:
        shape = result.get("shape") or ""
        m = re.match(r"POINT\(\s*([\d.]+)\s+([\d.]+)\s*\)", shape)
        if not m:
            return None
        return float(m.group(1)), float(m.group(2))

    # -- polygon discovery ---------------------------------------------------- #
    def polygons_by_radius(self, x: float, y: float, radius: int) -> list[dict]:
        key = f"gm:radius:{x},{y}/{radius}"
        cached = self._cache.get(key)
        if cached is not None:
            return cached
        data = self._request("GET", f"{GOVMAP_BASE}/real-estate/deals/{x},{y}/{radius}")
        out = data if isinstance(data, list) else []
        self._cache.set(key, out, CACHE_DEALS)
        return out

    # -- deals ---------------------------------------------------------------- #
    def _deals(self, kind: str, polygon_id: str, *, limit: int, start_date: str | None,
               end_date: str | None, deal_type: int) -> list[dict]:
        if not str(polygon_id).isdigit():
            raise ValueError("polygon_id must be numeric")
        key = f"gm:{kind}:{polygon_id}:{limit}:{start_date}:{end_date}:{deal_type}"
        cached = self._cache.get(key)
        if cached is not None:
            return cached
        params: dict[str, Any] = {"limit": limit, "dealType": deal_type}
        if start_date:
            params["startDate"] = start_date
        if end_date:
            params["endDate"] = end_date
        data = self._request(
            "GET", f"{GOVMAP_BASE}/real-estate/{kind}-deals/{polygon_id}", params=params
        )
        raw_list = data.get("data") if isinstance(data, dict) else data
        deals = [d for d in (normalize_deal(r) for r in (raw_list or [])) if d]
        self._cache.set(key, deals, CACHE_DEALS)
        return deals

    def street_deals(self, polygon_id: str, **kw: Any) -> list[dict]:
        return self._deals("street", polygon_id, **kw)

    def neighborhood_deals(self, polygon_id: str, **kw: Any) -> list[dict]:
        return self._deals("neighborhood", polygon_id, **kw)
