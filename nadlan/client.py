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
GOVMAP_API = "https://www.govmap.gov.il/api"

# GovMap search-service result types we surface (poi/institutes/etc. are
# dropped — they are not entry points for the other tools).
_SEARCH_SERVICE_TYPES = {
    "settlement": "SETTLEMENT",
    "street": "STREET",
    "neighborhood": "NEIGHBORHOOD",
    "address": "ADDRESS",
}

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
        """Resolve a free-text query to typed ids.

        Primary: the GovMap search-service autocomplete
        (www.govmap.gov.il/api/search-service/autocomplete) — the same
        endpoint find_recent_deals_for_address uses successfully. Secondary:
        the legacy es.govmap.gov.il TldSearch autocomplete (that host drops
        connections from many egress IPs). Last resort: settlement-name
        matching against the static setl_types index."""
        key = f"search:{query}"
        cached = self._cache.get(key)
        if cached is not None:
            return cached
        results = self._search_service(query)
        if not results:
            results = self._search_tld(query)
        if not results:
            results = self._search_settlements_fallback(query)
        self._cache.set(key, results, 3600)
        return results

    def _search_service(self, query: str) -> list[SearchResult]:
        """Map www.govmap.gov.il search-service autocomplete results.

        Response shape (verified live): {"results": [{"id":
        "street|STREET_MID_POINT|36985|רוטשילד|תל אביב", "text": "רוטשילד
        תל אביב", "type": "street", "shape": "POINT(...)", ...}]}. The
        composite id's 3rd segment is a GovMap object id; where possible we
        enrich to the nadlan.gov.il ids the other tools consume (settlement
        code, static street id, neighborhood UNIQ_ID)."""
        try:
            resp = request_with_retry(
                self._client,
                "POST",
                f"{GOVMAP_API}/search-service/autocomplete",
                limiter=self._search_limiter,
                json={
                    "searchText": query,
                    "language": "he",
                    "isAccurate": False,
                    "maxResults": 10,
                },
            )
            resp.raise_for_status()
            data = resp.json()
        except Exception:
            return []
        out: list[SearchResult] = []
        for raw in (data.get("results") or [])[:10]:
            mapped = self._map_search_service_result(raw)
            if mapped is not None:
                out.append(mapped)
        return out

    def _map_search_service_result(self, raw: dict) -> SearchResult | None:
        type_name = _SEARCH_SERVICE_TYPES.get(str(raw.get("type") or "").lower())
        if type_name is None:
            return None
        label = str(raw.get("text") or raw.get("originalText") or "")
        parts = [p.strip() for p in str(raw.get("id") or "").split("|")]
        obj_id = parts[2] if len(parts) > 2 else ""
        name = parts[3] if len(parts) > 3 else ""
        hint = parts[4] if len(parts) > 4 else ""
        result_id = obj_id
        try:
            if type_name == "SETTLEMENT":
                code = self._resolve_settlement_code(label or name)
                if code:
                    result_id = code
            elif type_name == "STREET" and name:
                code = self._resolve_settlement_code(
                    self._settlement_hint(label, name) or hint
                )
                sid = self._static_street_id(code, name) if code else None
                if sid:
                    result_id = sid
            elif type_name == "NEIGHBORHOOD" and name:
                code = self._resolve_settlement_code(
                    self._settlement_hint(label, name) or hint
                )
                nid = self._static_neighborhood_id(code, name) if code else None
                if nid:
                    result_id = nid
        except Exception:
            result_id = obj_id
        return SearchResult(type=type_name, id=str(result_id), label=label)

    @staticmethod
    def _settlement_hint(label: str, name: str) -> str:
        """'רוטשילד תל אביב' + street 'רוטשילד' -> 'תל אביב' (normalised)."""
        from .hebrew import normalize_hebrew

        norm_label = normalize_hebrew(label)
        norm_name = normalize_hebrew(name)
        if norm_name and norm_label.startswith(norm_name + " "):
            return norm_label[len(norm_name) + 1 :]
        return ""

    def _resolve_settlement_code(self, hint: str) -> str | None:
        """Match a settlement-name hint against the static setl_types index:
        exact normalised match, else token-boundary prefix match either way
        ('תל אביב' -> 'תל אביב -יפו' / 5000)."""
        from .hebrew import normalize_hebrew

        needle = normalize_hebrew(hint or "")
        if not needle:
            return None
        extends: tuple[str, str] | None = None  # name extends the hint
        extended_by: tuple[str, str] | None = None  # hint extends the name
        for code, info in (self.settlement_types() or {}).items():
            name = normalize_hebrew((info or {}).get("SETL_NAME") or "")
            if not name:
                continue
            if name == needle:
                return str(code)
            if name.startswith(needle + " "):
                # e.g. hint 'תל אביב' -> 'תל אביב יפו' (5000); closest wins.
                if extends is None or len(name) < len(extends[1]):
                    extends = (str(code), name)
            elif len(name.split()) >= 2 and needle.startswith(name + " "):
                # Multi-token names only: a one-token name like 'תל' must not
                # swallow every hint that merely starts with it.
                if extended_by is None or len(name) > len(extended_by[1]):
                    extended_by = (str(code), name)
        chosen = extends or extended_by
        return chosen[0] if chosen else None

    def _static_street_id(self, settlement_code: str, street_name: str) -> str | None:
        from .hebrew import normalize_hebrew

        target = normalize_hebrew(street_name)
        if not target:
            return None
        summary = self.settlement_summary(int(settlement_code))
        for st in summary.get("otherSettlmentStreets") or []:
            if normalize_hebrew((st or {}).get("title")) == target:
                return str(st.get("id"))
        return None

    def _static_neighborhood_id(
        self, settlement_code: str, neighborhood_name: str
    ) -> str | None:
        from .hebrew import normalize_hebrew

        target = normalize_hebrew(neighborhood_name)
        if not target:
            return None
        summary = self.settlement_summary(int(settlement_code))
        for h in summary.get("otherNeighborhoods") or []:
            if normalize_hebrew((h or {}).get("title")) == target:
                return str(h.get("id"))
        return None

    def _search_tld(self, query: str) -> list[SearchResult]:
        """Legacy es.govmap.gov.il TldSearch autocomplete (native nadlan
        Key ids when it answers; the host is unreachable from many egress
        IPs, so any failure just yields no results)."""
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
