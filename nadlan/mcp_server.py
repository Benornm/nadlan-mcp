"""Nadlan MCP server — Streamable HTTP at /mcp, OAuth 2.1 protected.

Tools (all read-only):
  nadlan.gov.il static data : search, get_settlement_overview,
                              get_neighborhood_overview, list_neighborhoods,
                              list_streets, list_property_types
  GovMap (individual deals) : get_street_deals, get_neighborhood_deals,
                              find_recent_deals_for_address
  CBS / למ"ס                 : get_housing_price_index

There is intentionally NO tool for the nadlan.gov.il dynamic transaction API:
it is reCAPTCHA-gated and this server never reproduces its request signing
or bypasses anti-bot protection.
"""

from __future__ import annotations

import functools
import os
import time
from datetime import date, timedelta
from typing import Annotated, Any, Callable

import httpx
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field
from starlette.requests import Request
from starlette.responses import JSONResponse

from . import oauth
from .cbs import CBSClient
from .client import NadlanClient
from .govmap import GovMapClient, GovMapGated, deal_stats, filter_outliers
from .hebrew import normalize_hebrew

SOURCE_NADLAN = "nadlan.gov.il (Israel Tax Authority, static data files)"
SOURCE_GOVMAP = "GovMap (www.govmap.gov.il) — individual reported transactions"
SOURCE_CBS = "CBS — Central Bureau of Statistics (למ\"ס), Price Indices API"

def _transport_security() -> Any:
    """DNS-rebinding protection with the deployed host allow-listed.

    The SDK defaults to localhost-only Host headers, which would 421 every
    request on Render. Allow the PUBLIC_BASE_URL host (when configured) plus
    local dev hosts."""
    from urllib.parse import urlparse

    from mcp.server.transport_security import TransportSecuritySettings

    hosts = ["localhost", "localhost:*", "127.0.0.1", "127.0.0.1:*", "[::1]", "[::1]:*"]
    public = os.environ.get("PUBLIC_BASE_URL", "")
    if public:
        netloc = urlparse(public).netloc
        if netloc:
            hosts += [netloc, f"{netloc}:*"] if ":" not in netloc else [netloc]
    return TransportSecuritySettings(allowed_hosts=hosts, allowed_origins=["*"])


mcp = FastMCP(
    "nadlan",
    instructions=(
        "Israeli government real-estate data. Start with `search` (Hebrew free text) "
        "to resolve places to ids. Trends/yields per settlement & neighborhood come "
        "from nadlan.gov.il; individual reported deals come from GovMap (currently "
        "reCAPTCHA-gated upstream — tools report that honestly); the CBS housing "
        "price index (series 40010) is the official trend cross-check. Prices in ILS (₪). "
        "Query in Hebrew for best results."
    ),
    stateless_http=True,
    json_response=True,
    streamable_http_path="/mcp",
    transport_security=_transport_security(),
)

_nadlan = NadlanClient()
_govmap = GovMapClient()
_cbs = CBSClient()


def _readonly(title: str) -> ToolAnnotations:
    return ToolAnnotations(title=title, readOnlyHint=True, openWorldHint=True)


def safe(fn: Callable) -> Callable:
    """Clean ToolErrors for the model — no URLs, no stack traces."""

    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return fn(*args, **kwargs)
        except GovMapGated as exc:
            raise ToolError(str(exc)) from None
        except ValueError as exc:
            raise ToolError(f"{fn.__name__}: {exc}") from None
        except httpx.HTTPStatusError as exc:
            code = exc.response.status_code
            if code in (403, 404):
                raise ToolError(
                    f"{fn.__name__}: no data for the given id (wrong or unavailable). "
                    "Use `search` to find a valid id."
                ) from None
            raise ToolError(f"{fn.__name__}: upstream returned HTTP {code}.") from None
        except httpx.RequestError:
            raise ToolError(f"{fn.__name__}: could not reach the upstream service.") from None

    return wrapper


def _to_float(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _trends_summary(trends: dict) -> dict:
    idx = trends.get("indexes") or {}
    rooms = []
    for room in trends.get("rooms") or []:
        summary = room.get("summary") or {}
        rooms.append(
            {
                "rooms": room.get("numRooms"),
                "last_year_median_ils": summary.get("lastYearAvgPrice"),
                "yoy_change_pct": _to_float(summary.get("priceDifferencePercentage")),
                "has_deals": bool(room.get("hasDeals")),
            }
        )
    return {
        "median_price_by_rooms": rooms,
        "price_change_pct_last_year": _to_float(idx.get("priceIncreases")),
        "median_rental_yield_pct": idx.get("yield"),
        "luxury_score_0_10": idx.get("luxury"),
    }


# --------------------------------------------------------------------------- #
# nadlan.gov.il tools
# --------------------------------------------------------------------------- #
@mcp.tool(annotations=_readonly("Search places"))
@safe
def search(
    query: Annotated[str, Field(description="Free-text Hebrew query, e.g. 'רוטשילד תל אביב' or a settlement name.")],
) -> dict:
    """Resolve a free-text Hebrew query to typed ids (SETTLEMENT / STREET /
    NEIGHBORHOOD / ADDRESS). Entry point for the other nadlan.gov.il tools."""
    hits = [{"type": r.type, "id": r.id, "label": r.label} for r in _nadlan.search(query)]
    return {
        "source": SOURCE_NADLAN + " via GovMap autocomplete",
        "results": hits,
        "note": "Falls back to settlement-name matching in the static index when the autocomplete host is unreachable.",
    }


@mcp.tool(annotations=_readonly("Settlement overview"))
@safe
def get_settlement_overview(
    settlement_code: Annotated[int, Field(description="Numeric settlement code, e.g. 5000 for Tel Aviv-Yafo.")],
    rent: Annotated[bool, Field(description="True for the rental market, False for sales.")] = False,
) -> dict:
    """Settlement overview: median price by rooms, YoY change, rental yield, luxury score."""
    summary = _nadlan.settlement_summary(settlement_code, rent=rent)
    return {
        "source": SOURCE_NADLAN,
        "settlement_code": summary.get("settlementID"),
        "name": summary.get("settlementName"),
        "neighborhood_count": len(summary.get("otherNeighborhoods") or []),
        "street_count": len(summary.get("otherSettlmentStreets") or []),
        "market": "rent" if rent else "buy",
        "trends": _trends_summary(summary.get("trends") or {}),
        "note": "Government-computed medians/trends (same figures the nadlan.gov.il site shows). Medians hide wide in-neighborhood dispersion.",
    }


@mcp.tool(annotations=_readonly("Neighborhood overview"))
@safe
def get_neighborhood_overview(
    uniq_id: Annotated[int, Field(description="Legacy neighborhood id (UNIQ_ID) from list_neighborhoods, e.g. 65210724.")],
    rent: Annotated[bool, Field(description="True for the rental market, False for sales.")] = False,
) -> dict:
    """Neighborhood overview: name, parent settlement, headline trends."""
    summary = _nadlan.neighborhood_summary(uniq_id, rent=rent)
    return {
        "source": SOURCE_NADLAN,
        "neighborhood_id": summary.get("neighborhoodId"),
        "name": summary.get("neighborhoodName"),
        "settlement_code": summary.get("settlementID"),
        "settlement_name": summary.get("settlementName"),
        "market": "rent" if rent else "buy",
        "trends": _trends_summary(summary.get("trends") or {}),
        "note": "Government-computed medians/trends (same figures the nadlan.gov.il site shows).",
    }


@mcp.tool(annotations=_readonly("List neighborhoods"))
@safe
def list_neighborhoods(
    settlement_code: Annotated[int, Field(description="Numeric settlement code, e.g. 5000.")],
) -> dict:
    """List a settlement's neighborhoods as {id, name}; id feeds get_neighborhood_overview."""
    summary = _nadlan.settlement_summary(settlement_code)
    return {
        "source": SOURCE_NADLAN,
        "neighborhoods": [
            {"id": h.get("id"), "name": h.get("title")}
            for h in (summary.get("otherNeighborhoods") or [])
        ],
    }


@mcp.tool(annotations=_readonly("List streets"))
@safe
def list_streets(
    settlement_code: Annotated[int, Field(description="Numeric settlement code, e.g. 5000.")],
    name_contains: Annotated[str | None, Field(description="Optional Hebrew substring filter (tolerant of geresh/final-letter variants).")] = None,
    limit: Annotated[int, Field(description="Max streets to return.", ge=1, le=500)] = 100,
) -> dict:
    """List a settlement's streets {id, name}, optionally filtered by Hebrew substring."""
    summary = _nadlan.settlement_summary(settlement_code)
    streets = [
        {"id": st.get("id"), "name": st.get("title")}
        for st in (summary.get("otherSettlmentStreets") or [])
    ]
    if name_contains:
        needle = normalize_hebrew(name_contains)
        streets = [st for st in streets if needle in normalize_hebrew(st["name"])]
    total = len(streets)
    return {
        "source": SOURCE_NADLAN,
        "total": total,
        "returned": min(total, limit),
        "streets": streets[:limit],
    }


@mcp.tool(annotations=_readonly("List property types"))
@safe
def list_property_types() -> dict:
    """Property-type ('deal nature') codes, e.g. 101 = דירה בבית קומות."""
    return {
        "source": SOURCE_NADLAN,
        "property_types": [
            {
                "code": d.get("DealNature"),
                "description": d.get("DealNatureDescription"),
                "category": d.get("NewDealNatureDescription"),
            }
            for d in _nadlan.deal_natures()
        ],
    }


# --------------------------------------------------------------------------- #
# GovMap tools (individual deals)
# --------------------------------------------------------------------------- #
def _deals_response(kind: str, polygon_id: str, limit: int, start_date: str | None,
                    end_date: str | None, deal_type: int) -> dict:
    fn = _govmap.street_deals if kind == "street" else _govmap.neighborhood_deals
    try:
        raw = fn(
            polygon_id, limit=limit, start_date=start_date, end_date=end_date, deal_type=deal_type
        )
    except GovMapGated as exc:
        return {
            "source": SOURCE_GOVMAP,
            "gated": True,
            "deals": [],
            "stats": {"deal_count": 0},
            "note": str(exc),
        }
    kept, removed = filter_outliers(raw)
    return {
        "source": SOURCE_GOVMAP,
        "gated": False,
        "polygon_id": str(polygon_id),
        "kind": kind,
        "raw_count": len(raw),
        "outliers_removed": removed,
        "stats": deal_stats(kept),
        "deals": kept[:limit],
        "note": "Prices are as *reported* to the Tax Authority (may include family/partial deals). Stats are computed after basic outlier filtering; medians, not just averages, are provided.",
    }


@mcp.tool(annotations=_readonly("Street deals (GovMap)"))
@safe
def get_street_deals(
    polygon_id: Annotated[str, Field(description="Numeric GovMap polygon id for the street.")],
    limit: Annotated[int, Field(description="Max deals to fetch.", ge=1, le=500)] = 50,
    start_date: Annotated[str | None, Field(description="Optional start, 'YYYY-MM'.")] = None,
    end_date: Annotated[str | None, Field(description="Optional end, 'YYYY-MM'.")] = None,
    deal_type: Annotated[int, Field(description="1 = first hand (new), 2 = second hand.", ge=1, le=2)] = 2,
) -> dict:
    """Individual reported transactions for a street polygon (GovMap), with
    outlier filtering and median statistics."""
    return _deals_response("street", polygon_id, limit, start_date, end_date, deal_type)


@mcp.tool(annotations=_readonly("Neighborhood deals (GovMap)"))
@safe
def get_neighborhood_deals(
    polygon_id: Annotated[str, Field(description="Numeric GovMap polygon id inside the neighborhood.")],
    limit: Annotated[int, Field(description="Max deals to fetch.", ge=1, le=500)] = 50,
    start_date: Annotated[str | None, Field(description="Optional start, 'YYYY-MM'.")] = None,
    end_date: Annotated[str | None, Field(description="Optional end, 'YYYY-MM'.")] = None,
    deal_type: Annotated[int, Field(description="1 = first hand (new), 2 = second hand.", ge=1, le=2)] = 2,
) -> dict:
    """Individual reported transactions for a neighborhood (GovMap), with
    outlier filtering and median statistics."""
    return _deals_response("neighborhood", polygon_id, limit, start_date, end_date, deal_type)


@mcp.tool(annotations=_readonly("Recent deals for address (GovMap)"))
@safe
def find_recent_deals_for_address(
    address: Annotated[str, Field(description="Hebrew address, e.g. 'רוטשילד 1 תל אביב'.")],
    years_back: Annotated[int, Field(description="How many years back to search.", ge=1, le=10)] = 2,
    radius_m: Annotated[int, Field(description="Polygon discovery radius in meters.", ge=25, le=1000)] = 100,
    max_deals: Annotated[int, Field(description="Max deals to return.", ge=1, le=200)] = 50,
    deal_type: Annotated[int, Field(description="1 = first hand (new), 2 = second hand.", ge=1, le=2)] = 2,
) -> dict:
    """Find recent individual deals near a Hebrew address via GovMap:
    autocomplete -> polygon discovery -> street deals, deduplicated."""
    results = _govmap.autocomplete(address)
    if not results:
        raise ToolError(f"find_recent_deals_for_address: no GovMap match for address {address!r}.")
    point = None
    matched = None
    for r in results[:3]:
        point = _govmap.point_from_result(r)
        if point:
            matched = r.get("text")
            break
    if not point:
        raise ToolError("find_recent_deals_for_address: GovMap returned no coordinates for this address.")
    end = date.today()
    start = end - timedelta(days=years_back * 365)
    try:
        polygons = _govmap.polygons_by_radius(point[0], point[1], radius_m)
        seen: set = set()
        deals: list[dict] = []
        for poly in polygons[:5]:
            pid = poly.get("polygon_id") or poly.get("polygonId")
            if not pid:
                continue
            for d in _govmap.street_deals(
                str(pid),
                limit=max_deals,
                start_date=start.strftime("%Y-%m"),
                end_date=end.strftime("%Y-%m"),
                deal_type=deal_type,
            ):
                key = (d.get("deal_id"), d.get("date"), d.get("price_ils"))
                if key not in seen:
                    seen.add(key)
                    deals.append(d)
            if len(deals) >= max_deals:
                break
    except GovMapGated as exc:
        return {
            "source": SOURCE_GOVMAP,
            "gated": True,
            "matched_address": matched,
            "deals": [],
            "stats": {"deal_count": 0},
            "note": str(exc),
        }
    deals.sort(key=lambda d: d.get("date") or "", reverse=True)
    kept, removed = filter_outliers(deals)
    return {
        "source": SOURCE_GOVMAP,
        "gated": False,
        "matched_address": matched,
        "raw_count": len(deals),
        "outliers_removed": removed,
        "stats": deal_stats(kept),
        "deals": kept[:max_deals],
        "note": "Prices are as *reported* to the Tax Authority (may include family/partial deals). Medians are computed after basic outlier filtering.",
    }


# --------------------------------------------------------------------------- #
# CBS tool
# --------------------------------------------------------------------------- #
@mcp.tool(annotations=_readonly("CBS housing price index"))
@safe
def get_housing_price_index(
    periods: Annotated[int, Field(description="How many monthly periods to return (newest first).", ge=1, le=60)] = 12,
) -> dict:
    """Official CBS Housing Price Index (series 40010): index value, monthly
    and yearly change. Cross-check for nadlan.gov.il trends."""
    out = _cbs.housing_price_index(periods)
    return {
        "source": SOURCE_CBS,
        **out,
        "note": (
            "PROVISIONAL: the last three index values are preliminary and are revised as more "
            "deals are reported. The index effectively lags the market by 2-3 months "
            "(published mid-month from deals closed 2-3 months earlier)."
        ),
    }


# --------------------------------------------------------------------------- #
# OAuth / discovery routes
# --------------------------------------------------------------------------- #
mcp.custom_route("/health", methods=["GET"])(oauth.health)
mcp.custom_route("/.well-known/oauth-protected-resource", methods=["GET"])(
    oauth.protected_resource_metadata
)
mcp.custom_route("/.well-known/oauth-authorization-server", methods=["GET"])(
    oauth.authorization_server_metadata
)
mcp.custom_route("/register", methods=["POST"])(oauth.register)
mcp.custom_route("/authorize", methods=["GET"])(oauth.authorize_get)
mcp.custom_route("/authorize", methods=["POST"])(oauth.authorize_post)
mcp.custom_route("/token", methods=["POST"])(oauth.token)
mcp.custom_route("/revoke", methods=["POST"])(oauth.revoke)


# --------------------------------------------------------------------------- #
# Auth + inbound rate-limit middleware (protects /mcp only)
# --------------------------------------------------------------------------- #
class OAuthMiddleware:
    """Pure-ASGI guard: /mcp requires a valid Bearer access token; everything
    else (health, well-known, OAuth endpoints) is public. Basic per-IP rate
    limiting on /mcp and /token."""

    def __init__(self, app: Any) -> None:
        self.app = app
        self._hits: dict[str, tuple[int, int]] = {}  # ip -> (window_start, count)

    def _rate_ok(self, ip: str, limit: int) -> bool:
        now = int(time.time())
        window = now - (now % 60)
        start, count = self._hits.get(ip, (window, 0))
        if start != window:
            start, count = window, 0
        count += 1
        self._hits[ip] = (start, count)
        return count <= limit

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        path = scope.get("path", "")
        headers = {k.decode().lower(): v.decode() for k, v in scope.get("headers", [])}
        ip = (scope.get("client") or ("?", 0))[0]
        if path in ("/mcp", "/mcp/") or path == "/token":
            limit = 120 if path.startswith("/mcp") else 30
            if not self._rate_ok(f"{path}:{ip}", limit):
                resp = JSONResponse({"error": "rate_limited"}, status_code=429)
                await resp(scope, receive, send)
                return
        if path == "/mcp" or path.startswith("/mcp/"):
            base = os.environ.get("PUBLIC_BASE_URL", "").rstrip("/")
            if not base:
                proto = headers.get("x-forwarded-proto", scope.get("scheme", "http"))
                host = headers.get("x-forwarded-host", headers.get("host", "localhost"))
                base = f"{proto}://{host}"
            auth = headers.get("authorization", "")
            token = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
            if not token or oauth.verify_access_token(token, base) is None:
                resp = JSONResponse(
                    {"error": "invalid_token", "error_description": "Bearer access token required."},
                    status_code=401,
                    headers={
                        "WWW-Authenticate": (
                            f'Bearer error="invalid_token", '
                            f'resource_metadata="{base}/.well-known/oauth-protected-resource", '
                            f'scope="{oauth.SCOPE}"'
                        )
                    },
                )
                await resp(scope, receive, send)
                return
        await self.app(scope, receive, send)


def main() -> None:
    import uvicorn

    if os.environ.get("MCP_TRANSPORT") == "stdio":
        mcp.run()
        return
    port = int(os.environ.get("PORT", "8000"))
    app = OAuthMiddleware(mcp.streamable_http_app())
    uvicorn.run(app, host="0.0.0.0", port=port)


if __name__ == "__main__":
    main()
