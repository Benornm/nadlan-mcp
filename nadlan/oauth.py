"""OAuth 2.1 authorization server for this MCP server (same pattern as the
owner's Oura MCP connection):

- /.well-known/oauth-authorization-server + oauth-protected-resource
- Dynamic Client Registration at /register (toggle: MCP_ALLOW_REGISTRATION)
- Authorization code flow with PKCE S256 *required*
- Refresh tokens with rotation, /revoke
- /authorize approves only after the owner enters MCP_OWNER_SECRET
- Access tokens are stateless HS256 JWTs signed with MCP_SECRET (survive
  restarts). Clients / codes / refresh tokens persist in Upstash Redis REST
  when configured, otherwise in-memory (dev only, warning logged).
  All store keys are isolated under the ``nadlan:`` prefix
  (``nadlan:oauth:client|code|refresh:*``) so the Upstash database can be
  shared safely with the owner's other servers (e.g. Oura MCP).
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import html
import json
import logging
import os
import secrets
import time
from typing import Any

import httpx
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse

log = logging.getLogger("nadlan.oauth")

ALLOWED_REDIRECT_EXACT = "https://agent.meta.ai/api/hatch/oauth/callback"
SCOPE = "nadlan:read"
ACCESS_TTL = 3600
CODE_TTL = 600
REFRESH_TTL = 60 * 60 * 24 * 60  # 60 days


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64url_decode(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


# --------------------------------------------------------------------------- #
# Key/value store: Upstash Redis REST when configured, else in-memory.
# --------------------------------------------------------------------------- #
class KVStore:
    def __init__(self) -> None:
        self._url = os.environ.get("UPSTASH_REDIS_REST_URL", "").rstrip("/")
        self._token = os.environ.get("UPSTASH_REDIS_REST_TOKEN", "")
        self._mem: dict[str, tuple[float, str]] = {}
        self._upstash = bool(self._url and self._token)
        if not self._upstash:
            log.warning(
                "UPSTASH_REDIS_REST_URL/TOKEN not set — OAuth clients/codes/refresh "
                "tokens are kept IN MEMORY only (lost on restart). Dev mode."
            )

    def _cmd(self, *args: str) -> Any:
        with httpx.Client(timeout=10.0) as c:
            r = c.post(
                self._url,
                headers={"Authorization": f"Bearer {self._token}"},
                json=list(args),
            )
            r.raise_for_status()
            return r.json().get("result")

    def get(self, key: str) -> str | None:
        if self._upstash:
            try:
                return self._cmd("GET", key)
            except Exception as exc:  # fall back to memory rather than crash auth
                log.warning("upstash GET failed (%s); using memory", exc)
        item = self._mem.get(key)
        if item and item[0] > time.time():
            return item[1]
        return None

    def set(self, key: str, value: str, ttl: int) -> None:
        if self._upstash:
            try:
                self._cmd("SET", key, value, "EX", str(ttl))
                return
            except Exception as exc:
                log.warning("upstash SET failed (%s); using memory", exc)
        self._mem[key] = (time.time() + ttl, value)

    def delete(self, key: str) -> None:
        if self._upstash:
            try:
                self._cmd("DEL", key)
            except Exception:
                pass
        self._mem.pop(key, None)


store = KVStore()


# --------------------------------------------------------------------------- #
# JWT (HS256, stdlib only)
# --------------------------------------------------------------------------- #
def _secret() -> bytes:
    return os.environ.get("MCP_SECRET", "dev-only-insecure-secret").encode()


def make_access_token(base: str, client_id: str) -> str:
    now = int(time.time())
    header = _b64url(json.dumps({"alg": "HS256", "typ": "JWT"}).encode())
    payload = _b64url(
        json.dumps(
            {
                "iss": base,
                "aud": base + "/",
                "sub": "owner",
                "client_id": client_id,
                "scope": SCOPE,
                "iat": now,
                "exp": now + ACCESS_TTL,
                "jti": secrets.token_urlsafe(12),
            }
        ).encode()
    )
    sig = _b64url(hmac.new(_secret(), f"{header}.{payload}".encode(), hashlib.sha256).digest())
    return f"{header}.{payload}.{sig}"


def verify_access_token(token: str, base: str) -> dict | None:
    try:
        header, payload, sig = token.split(".")
        expected = _b64url(
            hmac.new(_secret(), f"{header}.{payload}".encode(), hashlib.sha256).digest()
        )
        if not hmac.compare_digest(expected, sig):
            return None
        claims = json.loads(_b64url_decode(payload))
        if claims.get("exp", 0) < int(time.time()):
            return None
        if claims.get("aud") != base + "/":
            return None
        return claims
    except Exception:
        return None


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def base_url(request: Request) -> str:
    configured = os.environ.get("PUBLIC_BASE_URL", "").rstrip("/")
    if configured:
        return configured
    proto = request.headers.get("x-forwarded-proto", request.url.scheme)
    host = request.headers.get("x-forwarded-host", request.url.netloc)
    return f"{proto}://{host}"


def allow_registration() -> bool:
    return os.environ.get("MCP_ALLOW_REGISTRATION", "true").lower() in ("1", "true", "yes")


def redirect_allowed(uri: str) -> bool:
    if uri == ALLOWED_REDIRECT_EXACT:
        return True
    return uri.startswith("http://localhost") or uri.startswith("http://127.0.0.1")


def _hash_secret(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


def _issue_token_pair(base: str, client_id: str) -> dict:
    refresh = "rt_" + secrets.token_urlsafe(40)
    store.set(
        f"nadlan:oauth:refresh:{refresh}",
        json.dumps({"client_id": client_id, "created": int(time.time())}),
        REFRESH_TTL,
    )
    return {
        "access_token": make_access_token(base, client_id),
        "token_type": "Bearer",
        "expires_in": ACCESS_TTL,
        "refresh_token": refresh,
        "scope": SCOPE,
    }


def _client_auth(request_form: dict, auth_header: str | None) -> dict | None:
    """Validate client credentials; returns the stored client record or None."""
    client_id = request_form.get("client_id", "")
    secret = request_form.get("client_secret", "")
    if auth_header and auth_header.lower().startswith("basic "):
        try:
            decoded = base64.b64decode(auth_header.split(" ", 1)[1]).decode()
            cid, _, sec = decoded.partition(":")
            client_id, secret = cid, sec
        except Exception:
            return None
    raw = store.get(f"nadlan:oauth:client:{client_id}") if client_id else None
    if not raw:
        return None
    client = json.loads(raw)
    if client.get("secret_hash"):
        if not secret or not hmac.compare_digest(client["secret_hash"], _hash_secret(secret)):
            return None
    return client


# --------------------------------------------------------------------------- #
# Endpoint handlers (registered as FastMCP custom routes)
# --------------------------------------------------------------------------- #
async def health(request: Request) -> JSONResponse:
    return JSONResponse({"status": "ok", "service": "nadlan-mcp", "version": "1.0.0"})


async def protected_resource_metadata(request: Request) -> JSONResponse:
    base = base_url(request)
    return JSONResponse(
        {
            "resource": base + "/",
            "authorization_servers": [base],
            "bearer_methods_supported": ["header"],
            "scopes_supported": [SCOPE],
            "resource_documentation": base + "/",
        }
    )


async def authorization_server_metadata(request: Request) -> JSONResponse:
    base = base_url(request)
    return JSONResponse(
        {
            "issuer": base,
            "authorization_endpoint": base + "/authorize",
            "token_endpoint": base + "/token",
            "registration_endpoint": base + "/register",
            "revocation_endpoint": base + "/revoke",
            "response_types_supported": ["code"],
            "grant_types_supported": ["authorization_code", "refresh_token"],
            "code_challenge_methods_supported": ["S256"],
            "token_endpoint_auth_methods_supported": [
                "client_secret_basic",
                "client_secret_post",
                "none",
            ],
            "scopes_supported": [SCOPE],
        }
    )


async def register(request: Request) -> JSONResponse:
    if not allow_registration():
        return JSONResponse(
            {"error": "registration_closed", "error_description": "Dynamic registration is disabled."},
            status_code=403,
        )
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid_request"}, status_code=400)
    redirect_uris = body.get("redirect_uris") or []
    if not redirect_uris or not all(redirect_allowed(u) for u in redirect_uris):
        return JSONResponse(
            {
                "error": "invalid_redirect_uri",
                "error_description": "redirect_uris must be the Muse callback or localhost.",
            },
            status_code=400,
        )
    method = body.get("token_endpoint_auth_method", "client_secret_post")
    if method not in ("client_secret_post", "client_secret_basic", "none"):
        method = "client_secret_post"
    client_id = "nadlan_" + secrets.token_urlsafe(16)
    client_secret = None if method == "none" else secrets.token_urlsafe(32)
    record = {
        "client_id": client_id,
        "secret_hash": _hash_secret(client_secret) if client_secret else None,
        "redirect_uris": redirect_uris,
        "token_endpoint_auth_method": method,
        "client_name": body.get("client_name", ""),
    }
    store.set(f"nadlan:oauth:client:{client_id}", json.dumps(record), 10 * 365 * 24 * 3600)
    out = {
        "client_id": client_id,
        "redirect_uris": redirect_uris,
        "token_endpoint_auth_method": method,
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "scope": SCOPE,
    }
    if client_secret:
        out["client_secret"] = client_secret
    return JSONResponse(out, status_code=201)


def _authorize_error(msg: str, status: int = 400) -> HTMLResponse:
    return HTMLResponse(f"<h1>Authorization error</h1><p>{html.escape(msg)}</p>", status_code=status)


def _login_page(params: dict, error: str = "") -> HTMLResponse:
    hidden = "".join(
        f'<input type="hidden" name="{html.escape(k)}" value="{html.escape(str(v))}">'
        for k, v in params.items()
    )
    err = f'<p style="color:red">{html.escape(error)}</p>' if error else ""
    return HTMLResponse(
        f"""<!DOCTYPE html><html lang="he"><head><meta charset="utf-8">
<title>Nadlan MCP — Authorize</title></head><body style="font-family:sans-serif;max-width:480px;margin:40px auto">
<h2>חיבור Nadlan MCP</h2>
<p>הזן את סיסמת הבעלים (MCP_OWNER_SECRET) כדי לאשר את החיבור. נדרש PKCE.</p>
{err}
<form method="post" action="/authorize">{hidden}
<label>Owner secret<br><input type="password" name="owner_secret" required style="width:100%"></label>
<br><br><button type="submit" style="padding:8px 20px">אישור חיבור</button></form>
</body></html>"""
    )


def _validate_authorize_params(params: dict) -> str | None:
    if params.get("response_type") != "code":
        return "response_type must be 'code'."
    raw = store.get(f"nadlan:oauth:client:{params.get('client_id','')}")
    if not raw:
        return "Unknown client_id. Register first."
    client = json.loads(raw)
    if params.get("redirect_uri") not in client["redirect_uris"]:
        return "redirect_uri is not registered for this client."
    if not params.get("code_challenge") or params.get("code_challenge_method") != "S256":
        return "PKCE with code_challenge_method=S256 is required."
    return None


async def authorize_get(request: Request) -> HTMLResponse:
    params = dict(request.query_params)
    err = _validate_authorize_params(params)
    if err:
        return _authorize_error(err)
    return _login_page(params)


async def authorize_post(request: Request):
    form = await request.form()
    params = {k: str(v) for k, v in form.items() if k != "owner_secret"}
    err = _validate_authorize_params(params)
    if err:
        return _authorize_error(err)
    owner_secret = os.environ.get("MCP_OWNER_SECRET", "")
    provided = str(form.get("owner_secret", ""))
    if not owner_secret or not hmac.compare_digest(provided, owner_secret):
        return _login_page(params, error="סיסמה שגויה / Owner secret mismatch.")
    code = secrets.token_urlsafe(32)
    store.set(
        f"nadlan:oauth:code:{code}",
        json.dumps(
            {
                "client_id": params["client_id"],
                "redirect_uri": params["redirect_uri"],
                "code_challenge": params["code_challenge"],
                "scope": params.get("scope", SCOPE),
            }
        ),
        CODE_TTL,
    )
    sep = "&" if "?" in params["redirect_uri"] else "?"
    location = f"{params['redirect_uri']}{sep}code={code}"
    if params.get("state"):
        location += f"&state={params['state']}"
    return RedirectResponse(location, status_code=302)


async def token(request: Request) -> JSONResponse:
    form = {k: str(v) for k, v in (await request.form()).items()}
    base = base_url(request)
    client = _client_auth(form, request.headers.get("authorization"))
    if not client:
        return JSONResponse({"error": "invalid_client"}, status_code=401)
    grant = form.get("grant_type")
    if grant == "authorization_code":
        raw = store.get(f"nadlan:oauth:code:{form.get('code','')}")
        if not raw:
            return JSONResponse({"error": "invalid_grant"}, status_code=400)
        record = json.loads(raw)
        store.delete(f"nadlan:oauth:code:{form.get('code','')}")
        if record["client_id"] != client["client_id"]:
            return JSONResponse({"error": "invalid_grant"}, status_code=400)
        if form.get("redirect_uri") != record["redirect_uri"]:
            return JSONResponse({"error": "invalid_grant"}, status_code=400)
        verifier = form.get("code_verifier", "")
        challenge = _b64url(hashlib.sha256(verifier.encode()).digest())
        if not verifier or not hmac.compare_digest(challenge, record["code_challenge"]):
            return JSONResponse(
                {"error": "invalid_grant", "error_description": "PKCE verification failed."},
                status_code=400,
            )
        return JSONResponse(_issue_token_pair(base, client["client_id"]))
    if grant == "refresh_token":
        rt = form.get("refresh_token", "")
        raw = store.get(f"nadlan:oauth:refresh:{rt}")
        if not raw:
            return JSONResponse({"error": "invalid_grant"}, status_code=400)
        record = json.loads(raw)
        if record["client_id"] != client["client_id"]:
            return JSONResponse({"error": "invalid_grant"}, status_code=400)
        store.delete(f"nadlan:oauth:refresh:{rt}")  # rotation: old token dies here
        return JSONResponse(_issue_token_pair(base, client["client_id"]))
    return JSONResponse({"error": "unsupported_grant_type"}, status_code=400)


async def revoke(request: Request) -> JSONResponse:
    form = {k: str(v) for k, v in (await request.form()).items()}
    tok = form.get("token", "")
    if tok:
        store.delete(f"nadlan:oauth:refresh:{tok}")
    return JSONResponse({})
