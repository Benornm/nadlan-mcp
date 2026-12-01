"""Offline tests: tool surface, projections, Hebrew normalisation, GovMap
deal normalisation/outlier filtering. (Adapted in part from Etelis/nadlan-mcp
offline tests, MIT.)"""

import asyncio

from nadlan import mcp_server
from nadlan.govmap import deal_stats, filter_outliers, normalize_deal
from nadlan.hebrew import normalize_hebrew
from nadlan.mcp_server import _to_float, _trends_summary, list_streets, mcp

EXPECTED_TOOLS = {
    "search",
    "get_settlement_overview",
    "get_neighborhood_overview",
    "list_neighborhoods",
    "list_streets",
    "list_property_types",
    "get_street_deals",
    "get_neighborhood_deals",
    "find_recent_deals_for_address",
    "get_housing_price_index",
}


def _tools():
    return {t.name: t for t in asyncio.run(mcp.list_tools())}


def test_all_tools_registered():
    assert set(_tools()) == EXPECTED_TOOLS


def test_tools_are_read_only():
    for tool in _tools().values():
        assert tool.annotations is not None
        assert tool.annotations.readOnlyHint is True


def test_no_signing_module():
    """The reCAPTCHA/HMAC signing path must not exist in this fork."""
    import nadlan

    import importlib

    try:
        importlib.import_module("nadlan.signing")
        raise AssertionError("nadlan.signing must not exist")
    except ModuleNotFoundError:
        pass
    assert not hasattr(nadlan, "signing")


def test_trends_summary_projects_and_coerces():
    blob = {
        "rooms": [{"numRooms": 3, "hasDeals": 1, "summary": {"lastYearAvgPrice": 100, "priceDifferencePercentage": "-1.5"}}],
        "indexes": {"priceIncreases": "2.0", "yield": 2.7, "luxury": 9},
    }
    out = _trends_summary(blob)
    assert out["median_price_by_rooms"][0]["yoy_change_pct"] == -1.5
    assert out["price_change_pct_last_year"] == 2.0
    assert out["median_rental_yield_pct"] == 2.7
    assert _to_float("n/a") is None


def test_normalize_hebrew():
    assert normalize_hebrew("ג׳בוטינסקי") == normalize_hebrew("ג'בוטינסקי")
    assert normalize_hebrew("שלום") == normalize_hebrew("שלומ")  # final mem
    assert normalize_hebrew(None) == ""


def test_list_streets_filter_hebrew_variants(monkeypatch):
    monkeypatch.setattr(
        mcp_server._nadlan,
        "settlement_summary",
        lambda code, rent=False: {
            "otherSettlmentStreets": [
                {"id": 1, "title": "ג׳בוטינסקי"},
                {"id": 2, "title": "רוטשילד"},
                {"id": 3, "title": None},
            ]
        },
    )
    out = list_streets(5000, name_contains="ג'בוטינסקי")
    assert out["total"] == 1
    assert out["streets"][0]["id"] == 1
    assert out["source"].startswith("nadlan.gov.il")


def test_normalize_deal_camel_and_snake():
    d = normalize_deal(
        {"dealAmount": 1_650_000, "dealDate": "2022-08-17T00:00:00", "assetArea": 59,
         "assetRoomNum": 2, "floorNo": "ראשונה", "streetNameHeb": "סוקולוב", "houseNum": 32}
    )
    assert d["price_ils"] == 1_650_000
    assert d["date"] == "2022-08-17"
    assert d["price_per_sqm_ils"] == round(1_650_000 / 59, 2)
    assert normalize_deal({"foo": 1}) is None


def test_filter_outliers_and_stats():
    deals = [
        {"price_ils": 50_000, "price_per_sqm_ils": 2_000, "date": "2024-01-01"},  # below min price
        {"price_ils": 1_000_000, "price_per_sqm_ils": 20_000, "date": "2024-02-01"},
        {"price_ils": 1_100_000, "price_per_sqm_ils": 21_000, "date": "2024-03-01"},
        {"price_ils": 900_000, "price_per_sqm_ils": 19_000, "date": "2024-04-01"},
    ]
    kept, removed = filter_outliers(deals)
    assert removed == 1 and len(kept) == 3
    stats = deal_stats(kept)
    assert stats["deal_count"] == 3
    assert stats["median_price_ils"] == 1_000_000
    assert stats["date_range"] == {"from": "2024-02-01", "to": "2024-04-01"}
