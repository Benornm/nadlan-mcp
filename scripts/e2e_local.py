"""End-to-end check against a locally running server.

Usage:
  MCP_OWNER_SECRET=dummy MCP_SECRET=dev PUBLIC_BASE_URL=http://127.0.0.1:8765 \
  PORT=8765 python -m nadlan.mcp_server &   # in another shell
  python scripts/e2e_local.py http://127.0.0.1:8765 dummy-owner-secret

Does: health -> 401 without token -> DCR -> authorize -> token (PKCE) ->
real MCP client handshake (initialize, tools/list, tools/call).
Owner secret is passed as argv (dummy values only, local testing).
"""

import asyncio
import base64
import hashlib
import json
import sys

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

BASE = sys.argv[1].rstrip("/") if len(sys.argv) > 1 else "http://127.0.0.1:8765"
OWNER_SECRET = sys.argv[2] if len(sys.argv) > 2 else "dummy-owner-secret"
CALLBACK = "https://agent.meta.ai/api/hatch/oauth/callback"
VERIFIER = "e2e-verifier-0123456789-abcdefghijklmnopqrstuvwxyz"
CHALLENGE = base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).rstrip(b"=").decode()


def main() -> None:
    with httpx.Client(base_url=BASE, timeout=30, follow_redirects=False) as c:
        r = c.get("/health")
        print("health:", r.status_code, r.json())
        r = c.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})
        print("mcp without token:", r.status_code, "| WWW-Authenticate:", r.headers.get("www-authenticate", "")[:110])
        assert r.status_code == 401

        reg = c.post("/register", json={"redirect_uris": [CALLBACK], "client_name": "e2e"}).json()
        print("registered client:", reg["client_id"][:18] + "…")
        params = {
            "response_type": "code", "client_id": reg["client_id"], "redirect_uri": CALLBACK,
            "code_challenge": CHALLENGE, "code_challenge_method": "S256", "state": "e2e",
        }
        r = c.post("/authorize", data={**params, "owner_secret": OWNER_SECRET})
        assert r.status_code == 302, r.text[:200]
        code = r.headers["location"].split("code=")[1].split("&")[0]
        print("auth code issued: yes (302 redirect)")
        r = c.post("/token", data={
            "grant_type": "authorization_code", "code": code, "redirect_uri": CALLBACK,
            "client_id": reg["client_id"], "client_secret": reg["client_secret"],
            "code_verifier": VERIFIER,
        })
        assert r.status_code == 200, r.text
        access = r.json()["access_token"]
        print("access token issued: yes (JWT, expires_in=%s)" % r.json()["expires_in"])

    async def mcp_calls() -> None:
        headers = {"Authorization": f"Bearer {access}"}
        async with streamablehttp_client(f"{BASE}/mcp", headers=headers) as (read, write, _):
            async with ClientSession(read, write) as session:
                await session.initialize()
                tools = await session.list_tools()
                print("tools/list:", len(tools.tools), [t.name for t in tools.tools])
                res = await session.call_tool("get_settlement_overview", {"settlement_code": 5000})
                print("call get_settlement_overview:", res.content[0].text[:220])
                res = await session.call_tool("get_housing_price_index", {"periods": 3})
                print("call get_housing_price_index:", res.content[0].text[:220])

    asyncio.run(mcp_calls())
    print("E2E OK")


if __name__ == "__main__":
    main()
