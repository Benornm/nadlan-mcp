"""Client for the public, unauthenticated nadlan.gov.il *static* data files
and the GovMap autocomplete search the site itself uses.

Based on Etelis/nadlan-mcp (MIT) — see README attribution. Deliberate changes
in this fork:
- The signed dynamic API (api.nadlan.gov.il /deal-data) is NOT implemented at
  all: it is gated by reCAPTCHA Enterprise and we do not reproduce its HMAC
  signing scheme or otherwise touch its anti-bot protection.
- Honest User-Agent (no browser spoofing, no forged Origin/Referer).
- In-memory TTL caching, outbound rate limiting, split timeouts, one retry.
- The relaxed TLS context (SECLEVEL=1) is kept ONLY for es.govmap.gov.il,
  whose legacy cipher suite is rejected by Python's default security level;
  certificate verification stays ON. Documented in README.
"""

from __future__ import annotations

import json
import ssl
from dataclasses import dataclass
from typing import Any

import httpx

from .http_util import TIMEOUT, USER_AGENT, RateLimiter, TTLCache, request_with_retry

DATA_BASE = "https://data.nadlan.gov.il/api"
GOVMAP_SEARCH = "https://es.govmap.gov.il/TldSearch/api"

CACHE_STATIC = 6 * 3600  # settlement / neighborhood files
CACHE_INDEX = 24 * 3600  # lookup indexes


def _relaxed_ssl_context() -> ssl.SSLContext:
    """SECLEVEL=1 context for es.govmap.gov.il only (legacy ciphers there are
    rejected at the default level). Verification is NOT disabled."""
    ctx = ssl.create_default_context()
    ctx.set_ciphers("DEFAULT@SECLEVEL=1")
    return ctx


@dataclass
class SearchResult:
    type: str
    id: str
    label: str


class NadlanClient:
    def __init__(self) -> None:
        self._cache = TTLCache()
        self._limiter = RateLimiter(5.0)  # nadlan static: <=5 req/s
        self._search_limiter = RateLimiter(4.0)
        headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
        self._client = httpx.Client(timeout=TIMEOUT, headers=headers)
        self._search_client = httpx.Client(
            timeout=TIMEOUT, headers=headers, verify=_relaxed_ssl_context()
        )

    # -- search (GovMap autocomplete, no auth) ------------------------------ #
    def search(self, query: str) -> list[SearchResult]:
        """Primary: the GovMap autocomplete the site uses. Fallback (when that
        host is unreachable / drops the connection, as some egress IPs see):
        settlement-name matching against the static setl_types index."""
        key = f"search:{query}"
        cached = self._cache.get(key)
        if cached is not None:
            return cached
        results: list[SearchResult] = []
        try:
            resp = request_with_retry(
                self._search_client,
                "GET",
                f"{GOVMAP_SEARCH}/AutoComplete",
                limiter=self._search_limiter,
                params={"query": query, "ids": "276267023", "gid": "govmap"},
            )
            resp.raise_for_status()
            data = resp.json()
            for type_name, hits in (data.get("res") or {}).items():
                for hit in hits or []:
                    results.append(
                        SearchResult(
                            type=type_name,
                            id=str(hit.get("Key", "")),
                            label=hit.get("Value", ""),
                        )
                    )
        except Exception:
            results = []
        if not results:
            results = self._search_settlements_fallback(query)
        self._cache.set(key, results, 3600)
        return results

    def settlement_types(self) -> dict:
        return self._get_static_json(f"{DATA_BASE}/index/setl_types.json", CACHE_INDEX)

    def _search_settlements_fallback(self, query: str) -> list[SearchResult]:
        from .hebrew import normalize_hebrew

        needle = normalize_hebrew(query)
        if not needle:
            return []
        out: list[SearchResult] = []
        for code, info in (self.settlement_types() or {}).items():
            name = (info or {}).get("SETL_NAME") or ""
            norm_name = normalize_hebrew(name)
            # Whole-phrase, token-boundary match only (avoid 'תל' matching
            # inside 'תל אביב' queries and vice versa).
            if len(norm_name) >= 3 and (
                f" {needle} " in f" {norm_name} " or f" {norm_name} " in f" {needle} "
            ):
                out.append(SearchResult(type="SETTLEMENT", id=str(code), label=name))
            if len(out) >= 20:
                break
        return out

    # -- static files -------------------------------------------------------- #
    def _get_static_json(self, url: str, ttl: float) -> Any:
        cached = self._cache.get(url)
        if cached is not None:
            return cached
        resp = request_with_retry(self._client, "GET", url, limiter=self._limiter)
        resp.raise_for_status()
        data = json.loads(resp.content.decode("utf-8-sig"))  # some files have a BOM
        self._cache.set(url, data, ttl)
        return data

    @staticmethod
    def _numeric_id(value: int | str, field: str) -> str:
        s = str(value).strip()
        if not s.isdigit():
            raise ValueError(f"{field} must be numeric, got {value!r}")
        return s

    def settlement_summary(self, settlement_code: int, *, rent: bool = False) -> dict:
        code = self._numeric_id(settlement_code, "settlement_code")
        kind = "rent" if rent else "buy"
        return self._get_static_json(
            f"{DATA_BASE}/pages/settlement/{kind}/{code}.json", CACHE_STATIC
        )

    def neighborhood_summary(self, neighborhood_id: int, *, rent: bool = False) -> dict:
        nid = self._numeric_id(neighborhood_id, "uniq_id")
        kind = "rent" if rent else "buy"
        return self._get_static_json(
            f"{DATA_BASE}/pages/neighborhood/{kind}/{nid}.json", CACHE_STATIC
        )

    def deal_natures(self) -> list[dict]:
        return self._get_static_json(
            f"{DATA_BASE}/index/dealNatureIndex.json", CACHE_INDEX
        )
