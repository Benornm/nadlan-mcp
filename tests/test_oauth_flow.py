"""OAuth 2.1 flow tests against the real ASGI app (in-memory store):
DCR -> authorize (owner secret) -> token (PKCE) -> /mcp call; wrong PKCE is
rejected; no token -> 401 with WWW-Authenticate; refresh rotation; revoke."""

import base64
import hashlib

import pytest
from starlette.testclient import TestClient

from nadlan.mcp_server import OAuthMiddleware, mcp

CALLBACK = "https://agent.meta.ai/api/hatch/oauth/callback"
VERIFIER = "test-verifier-0123456789-abcdefghijklmnopqrstuvwxyz"
CHALLENGE = base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).rstrip(b"=").decode()


@pytest.fixture(scope="module")
def client():
    app = OAuthMiddleware(mcp.streamable_http_app())
    with TestClient(app) as c:
        yield c


def _register(client) -> dict:
    r = client.post("/register", json={"redirect_uris": [CALLBACK], "client_name": "test"})
    assert r.status_code == 201, r.text
    return r.json()


def _authorize(client, reg, secret="dummy-owner-secret") -> str:
    params = {
        "response_type": "code",
        "client_id": reg["client_id"],
        "redirect_uri": CALLBACK,
        "code_challenge": CHALLENGE,
        "code_challenge_method": "S256",
        "state": "xyz",
    }
    r = client.get("/authorize", params=params)
    assert r.status_code == 200 and "owner_secret" in r.text
    r = client.post("/authorize", data={**params, "owner_secret": secret}, follow_redirects=False)
    assert r.status_code == 302, r.text
    location = r.headers["location"]
    assert "code=" in location and "state=xyz" in location
    return location.split("code=")[1].split("&")[0]


def _token(client, reg, code, verifier=VERIFIER):
    return client.post(
        "/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": CALLBACK,
            "client_id": reg["client_id"],
            "client_secret": reg["client_secret"],
            "code_verifier": verifier,
        },
    )


def test_metadata_endpoints(client):
    r = client.get("/health")
    assert r.status_code == 200 and r.json()["status"] == "ok"
    r = client.get("/.well-known/oauth-protected-resource")
    assert r.json()["resource"] == "http://testserver/"
    r = client.get("/.well-known/oauth-authorization-server")
    body = r.json()
    assert body["code_challenge_methods_supported"] == ["S256"]
    assert body["registration_endpoint"].endswith("/register")


def test_full_flow_and_mcp_call(client):
    reg = _register(client)
    code = _authorize(client, reg)
    r = _token(client, reg, code)
    assert r.status_code == 200, r.text
    tokens = r.json()
    access = tokens["access_token"]

    # /mcp without token -> 401 + WWW-Authenticate
    r = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})
    assert r.status_code == 401
    assert "resource_metadata=" in r.headers.get("www-authenticate", "")

    # /mcp with token -> initialize + tools/list work
    headers = {
        "Authorization": f"Bearer {access}",
        "Accept": "application/json, text/event-stream",
    }
    r = client.post(
        "/mcp",
        headers=headers,
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "pytest", "version": "1.0"},
            },
        },
    )
    assert r.status_code == 200, r.text
    r = client.post(
        "/mcp", headers=headers, json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}
    )
    assert r.status_code == 200, r.text
    names = {t["name"] for t in r.json()["result"]["tools"]}
    assert "get_housing_price_index" in names and len(names) == 10

    # refresh rotation: old refresh token dies after use
    r = client.post(
        "/token",
        data={
            "grant_type": "refresh_token",
            "refresh_token": tokens["refresh_token"],
            "client_id": reg["client_id"],
            "client_secret": reg["client_secret"],
        },
    )
    assert r.status_code == 200, r.text
    new_tokens = r.json()
    r = client.post(
        "/token",
        data={
            "grant_type": "refresh_token",
            "refresh_token": tokens["refresh_token"],
            "client_id": reg["client_id"],
            "client_secret": reg["client_secret"],
        },
    )
    assert r.status_code == 400  # rotated away

    # revoke kills the new refresh token
    r = client.post("/revoke", data={"token": new_tokens["refresh_token"]})
    assert r.status_code == 200
    r = client.post(
        "/token",
        data={
            "grant_type": "refresh_token",
            "refresh_token": new_tokens["refresh_token"],
            "client_id": reg["client_id"],
            "client_secret": reg["client_secret"],
        },
    )
    assert r.status_code == 400


def test_wrong_pkce_rejected(client):
    reg = _register(client)
    code = _authorize(client, reg)
    r = _token(client, reg, code, verifier="wrong-verifier-0123456789-abcdefghijklm")
    assert r.status_code == 400
    assert r.json()["error"] == "invalid_grant"


def test_wrong_owner_secret_rejected(client):
    reg = _register(client)
    params = {
        "response_type": "code",
        "client_id": reg["client_id"],
        "redirect_uri": CALLBACK,
        "code_challenge": CHALLENGE,
        "code_challenge_method": "S256",
    }
    r = client.post("/authorize", data={**params, "owner_secret": "nope"}, follow_redirects=False)
    assert r.status_code == 200  # login page re-rendered with error, no code issued
    assert "code=" not in r.text


def test_bad_redirect_uri_rejected_at_registration(client):
    r = client.post("/register", json={"redirect_uris": ["https://evil.example.com/cb"]})
    assert r.status_code == 400
