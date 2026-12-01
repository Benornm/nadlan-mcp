"""Offline tests for NadlanClient.search mapping of the GovMap
search-service autocomplete (www.govmap.gov.il/api/search-service/
autocomplete) — the endpoint find_recent_deals_for_address uses
successfully. Fixture mirrors the live response shape captured
2026-12-02 for the query 'רוטשילד תל אביב'.

Regression covered: search previously relied only on the legacy
es.govmap.gov.il TldSearch host (unreachable from many egress IPs), and
its failure silently degraded to settlement-name matching only, so
street queries returned an empty list.
"""

import httpx

from nadlan.client import NadlanClient

SEARCH_SERVICE_PAYLOAD = {
    "resultsCount": 5,
    "results": [
        {
            "id": "street|STREET_MID_POINT|36985|רוטשילד|תל אביב",
            "text": "רוטשילד תל אביב",
            "type": "street",
            "score": 8.154423e32,
            "shape": "POINT(3871406.911338617 3772053.768985697)",
            "data": {},
            "originalText": "רוטשילד תל אביב-יפו",
        },
        {
            "id": "neighborhood|LAYER_NEIGHBORHOODS_AREA|65210724|לב העיר|תל אביב",
            "text": "לב העיר תל אביב",
            "type": "neighborhood",
            "score": 5000.0,
            "shape": "POINT(3871000.0 3772000.0)",
            "data": {},
        },
        {
            "id": "address|ADDR|64834989|רוטשילד|1|תל-אביב",
            "text": "רוטשילד 1 תל-אביב",
            "type": "address",
            "score": 2424.9336,
            "shape": "POINT(3870469.1352248313 3771587.622787273)",
            "data": {},
            "originalText": "רוטשילד 1 תל אביב-יפו",
        },
        {
            "id": "settlement|SETL_MID_POINT|1671|תל אביב ",
            "text": "תל אביב",
            "type": "settlement",
            "score": 100.0,
            "shape": "POINT(3870000.0 3771000.0)",
            "data": {},
        },
        {
            "id": "poi|POI_MID_POINT|2837",
            "text": "גן ילדים - גן רועי רוטשילד תל אביב-יפו",
            "type": "poi",
            "score": 2768.4429,
            "shape": "POINT(3876275.5708932413 3779441.427584006)",
            "data": {},
        },
    ],
    "aggregations": [
        {"key": "street", "count": 1},
        {"key": "address", "count": 1},
    ],
}


def _client(handler) -> NadlanClient:
    c = NadlanClient()
    transport = httpx.MockTransport(handler)
    c._client = httpx.Client(transport=transport, headers={"User-Agent": "test"})
    c._search_client = httpx.Client(transport=transport, headers={"User-Agent": "test"})
    # Static-index stubs (no network): Tel Aviv-Yafo only.
    c.settlement_types = lambda: {"5000": {"SETL_NAME": "תל אביב -יפו"}}
    c.settlement_summary = lambda code, rent=False: {
        "otherSettlmentStreets": [{"id": 50001103, "title": "רוטשילד"}],
        "otherNeighborhoods": [{"id": 65210724, "title": "לב העיר"}],
    }
    return c


def test_search_maps_search_service_street_result():
    seen_hosts = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_hosts.append(request.url.host)
        assert request.url.host == "www.govmap.gov.il"
        assert request.url.path == "/api/search-service/autocomplete"
        return httpx.Response(200, json=SEARCH_SERVICE_PAYLOAD)

    results = _client(handler).search("רוטשילד תל אביב")
    by_type = {r.type: r for r in results}

    # Street hit enriched to the nadlan static street id (as list_streets
    # returns it), not just the GovMap object id 36985.
    assert by_type["STREET"].id == "50001103"
    assert by_type["STREET"].label == "רוטשילד תל אביב"
    # Settlement hit enriched to the nadlan settlement code (5000), not the
    # GovMap SETL_MID_POINT object id (1671).
    assert by_type["SETTLEMENT"].id == "5000"
    # Neighborhood hit enriched to the static UNIQ_ID.
    assert by_type["NEIGHBORHOOD"].id == "65210724"
    # Address keeps its GovMap ADDR object id.
    assert by_type["ADDRESS"].id == "64834989"
    # POIs are not surfaced.
    assert "POI" not in by_type
    # The legacy TldSearch host is not consulted when the primary answers.
    assert "es.govmap.gov.il" not in seen_hosts


def test_search_street_without_static_match_keeps_govmap_id():
    payload = {
        "results": [
            {
                "id": "street|STREET_MID_POINT|40351|רוטשילד|חדרה",
                "text": "רוטשילד חדרה",
                "type": "street",
                "shape": "POINT(1 2)",
                "data": {},
            }
        ]
    }

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=payload)

    results = _client(handler).search("רוטשילד")
    assert len(results) == 1
    assert results[0].type == "STREET"
    # חדרה is not in the stubbed index -> GovMap object id is kept.
    assert results[0].id == "40351"
    assert results[0].label == "רוטשילד חדרה"


def test_resolve_settlement_code_not_swallowed_by_one_token_name():
    # Regression: the index contains a one-token settlement 'תל' (3912);
    # the hint 'תל אביב' must resolve to Tel Aviv-Yafo (5000), whose full
    # name 'תל אביב -יפו' extends the hint.
    c = NadlanClient()
    c.settlement_types = lambda: {
        "3912": {"SETL_NAME": "תל"},
        "5000": {"SETL_NAME": "תל אביב -יפו"},
    }
    assert c._resolve_settlement_code("תל אביב") == "5000"
    assert c._resolve_settlement_code("תל אביב יפו") == "5000"


def test_search_settlement_fallback_still_works():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "www.govmap.gov.il":
            return httpx.Response(200, json={"resultsCount": 0, "results": []})
        # Legacy TldSearch host unreachable, as from many egress IPs.
        return httpx.Response(500)

    results = _client(handler).search("תל אביב")
    assert [(r.type, r.id) for r in results] == [("SETTLEMENT", "5000")]
