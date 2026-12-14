"""The OAuth 2.1 requests of the MCP authorization spec, with no state of their own (ADR-047).

After pi's `packages/mcp/src/oauth/discovery.ts` and `flow.ts` (themselves from the MCP SDK's `auth.ts`), with
httpx and no SDK: protected resource metadata (RFC 9728), authorization server metadata (RFC 8414 and OpenID
discovery), dynamic client registration (RFC 7591), PKCE (RFC 7636), the code exchange and refresh, and
revocation (RFC 7009). Every request goes through the `http` client it's given, which in production is behind the
address guard: these URLs come from a stranger's server. `sign_in.py` keeps the state and the tokens.
"""

import base64
import hashlib
import json
import re
import secrets
from typing import Any, Literal

import httpx
from pydantic import BaseModel, ValidationError

from agentspace.mcp.client import CLIENT_INFO, PROTOCOL_VERSION, McpError
from agentspace.mcp.http import read_capped, snippet

# Metadata and token answers are small; anything bigger isn't one.
MAX_BODY_BYTES = 256 * 1024
# OAuth error codes after which only a new sign-in helps (opencode's `rejections`).
SIGN_IN_AGAIN = frozenset({"invalid_grant", "invalid_client", "unauthorized_client"})

type ClientAuthMethod = Literal["none", "client_secret_post", "client_secret_basic"]


class OAuthError(McpError):
    """The authorization server refused a request, or couldn't be used; `code` is the OAuth error code."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


# TS: a Pydantic model is like a zod schema and its inferred type in one.
class AuthServer(BaseModel):
    """What discovery found: the authorization server's endpoints, and what to ask it for."""

    issuer: str
    authorization_endpoint: str
    token_endpoint: str
    registration_endpoint: str | None = None
    revocation_endpoint: str | None = None
    token_auth_methods: list[str] = []
    resource: str | None = None
    """The protected resource to ask a token for (RFC 8707), from its metadata; None when it had none."""
    scope: str | None = None


class OAuthClient(BaseModel):
    """Our client at one authorization server, registered for one redirect URI."""

    client_id: str
    client_secret: str | None = None
    auth_method: ClientAuthMethod = "none"
    redirect_uri: str


class Tokens(BaseModel):
    """A token answer: the access token, and maybe a refresh token and its lifetime."""

    access_token: str
    refresh_token: str | None = None
    expires_in: int | None = None
    scope: str | None = None


def new_pkce() -> tuple[str, str]:
    """A PKCE verifier and its S256 challenge."""
    verifier = secrets.token_urlsafe(32)
    digest = hashlib.sha256(verifier.encode()).digest()
    return verifier, base64.urlsafe_b64encode(digest).rstrip(b"=").decode()


def resource_metadata_url(challenge: str | None) -> str | None:
    """The `resource_metadata` URL in a 401's `WWW-Authenticate: Bearer ...`, if any."""
    if challenge is None or not is_bearer_challenge(challenge):
        return None
    match = re.search(r'(?:^|[,\s])resource_metadata=(?:"([^"]*)"|([^\s,]+))', challenge, re.IGNORECASE)
    return (match.group(1) or match.group(2)) if match else None


def is_bearer_challenge(challenge: str | None) -> bool:
    """Whether a 401's `WWW-Authenticate` asks for a bearer token, the sign that OAuth would help."""
    return challenge is not None and challenge.strip().lower().startswith("bearer")


def https_url(value: Any, what: str) -> str:
    """`value` if it's an https URL; an `OAuthError` otherwise (we send tokens there, or a browser)."""
    if not isinstance(value, str):
        raise OAuthError("invalid_metadata", f"The sign-in server's {what} is missing.")
    try:
        url = httpx.URL(value)
    except httpx.InvalidURL as exc:
        raise OAuthError("invalid_metadata", f"The sign-in server's {what} isn't a URL.") from exc
    if url.scheme != "https" or not url.host:
        raise OAuthError("invalid_metadata", f"The sign-in server's {what} doesn't use https, so it wasn't used.")
    return value


async def _get_json(http: httpx.AsyncClient, url: str) -> tuple[int, Any]:
    """GET `url`'s JSON: (status, body or None). Transport failures become `OAuthError("unreachable")`."""
    headers = {"Accept": "application/json", "MCP-Protocol-Version": PROTOCOL_VERSION}
    return await _send(http, http.build_request("GET", url, headers=headers))


async def _send(http: httpx.AsyncClient, request: httpx.Request) -> tuple[int, Any]:
    """Send `request` and read a small JSON answer: (status, body or None when it isn't JSON)."""
    try:
        response = await http.send(request, stream=True)
        try:
            data = await read_capped(response, MAX_BODY_BYTES)
        finally:
            await response.aclose()
    except httpx.TransportError as exc:
        raise OAuthError("unreachable", f"Couldn't reach {request.url.host}: {exc}") from exc
    except McpError as exc:  # too big, or a private address (the guard's `BlockedAddressError`)
        raise OAuthError("unreachable", str(exc)) from exc
    try:
        return response.status_code, json.loads(data)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return response.status_code, None


def _well_known(url: httpx.URL, kind: str) -> list[str]:
    """`/.well-known/<kind><path>`, then `/.well-known/<kind>` when the URL has a path (RFC 9728 §3.1)."""
    origin = f"{url.scheme}://{url.netloc.decode()}"
    path = url.path.rstrip("/")
    return [f"{origin}/.well-known/{kind}{path}"] + ([f"{origin}/.well-known/{kind}"] if path else [])


async def _resource_metadata(http: httpx.AsyncClient, server_url: str, hint: str | None) -> dict[str, Any] | None:
    """The MCP server's protected resource metadata, or None when it publishes none (an older server)."""
    for url in [hint] if hint else _well_known(httpx.URL(server_url), "oauth-protected-resource"):
        status, body = await _get_json(http, url)
        if status == 200 and isinstance(body, dict):
            return body
        # 4xx and 502 mean "not here": try the next place, as pi does.
        if not (400 <= status < 500 or status == 502):
            raise OAuthError("unreachable", f"The MCP server's sign-in details answered HTTP {status}.")
    return None


def _check_resource(server_url: str, resource: Any) -> str:
    """The resource the metadata names, if it's the server's URL or a parent of it (else a token could leak)."""
    if not isinstance(resource, str):
        raise OAuthError("invalid_metadata", "The MCP server's sign-in details name no resource.")
    asked, named = httpx.URL(server_url), httpx.URL(resource)
    same_site = (asked.scheme, asked.host, asked.port) == (named.scheme, named.host, named.port)
    if not same_site or not (asked.path.rstrip("/") + "/").startswith(named.path.rstrip("/") + "/"):
        raise OAuthError("invalid_metadata", f"The MCP server's sign-in details are for another address: {resource}")
    return resource


def _issuer_urls(issuer: str) -> list[str]:
    """Where an issuer's metadata may be (RFC 8414 §3.1, then OpenID discovery, with and without its path)."""
    url = httpx.URL(issuer)
    origin = f"{url.scheme}://{url.netloc.decode()}"
    path = url.path.rstrip("/")
    urls = [
        f"{origin}/.well-known/oauth-authorization-server{path}",
        f"{origin}/.well-known/openid-configuration{path}",
    ]
    return urls + ([f"{origin}{path}/.well-known/openid-configuration"] if path else [])


async def discover(http: httpx.AsyncClient, server_url: str, hint: str | None = None) -> AuthServer:
    """Find the authorization server for `server_url` and its endpoints; an `OAuthError` saying what's wrong.

    `hint` is the `resource_metadata` URL from the server's 401, which is read first when given.
    """
    resource_metadata = await _resource_metadata(http, server_url, hint)
    resource = None
    scope = None
    if resource_metadata is None:
        # An older server (MCP 2025-03-26): its own origin is the authorization server.
        url = httpx.URL(server_url)
        issuer = f"{url.scheme}://{url.netloc.decode()}"
    else:
        resource = _check_resource(server_url, resource_metadata.get("resource"))
        servers = resource_metadata.get("authorization_servers")
        if not isinstance(servers, list) or not servers or not isinstance(servers[0], str):
            raise OAuthError("invalid_metadata", "The MCP server doesn't say where to sign in.")
        issuer = https_url(servers[0], "address")
        scopes = resource_metadata.get("scopes_supported")
        if isinstance(scopes, list) and scopes:
            scope = " ".join(str(s) for s in scopes)
    for url in _issuer_urls(issuer):
        status, body = await _get_json(http, url)
        if status == 200 and isinstance(body, dict):
            return _auth_server(issuer, body, resource, scope)
        if not (400 <= status < 500 or status == 502):
            raise OAuthError("unreachable", f"The sign-in server answered HTTP {status}.")
    raise OAuthError("no_metadata", "This MCP server doesn't offer an OAuth sign-in we can find.")


def _auth_server(issuer: str, metadata: dict[str, Any], resource: str | None, scope: str | None) -> AuthServer:
    """Checked authorization server metadata: the issuer it claims and PKCE support, as the spec requires."""
    if str(metadata.get("issuer", "")).rstrip("/") != issuer.rstrip("/"):
        raise OAuthError("invalid_metadata", "The sign-in server's details name another issuer, so they weren't used.")
    methods = metadata.get("code_challenge_methods_supported")
    if isinstance(methods, list) and "S256" not in methods:
        raise OAuthError("invalid_metadata", "The sign-in server doesn't support PKCE (S256), which MCP requires.")
    registration = metadata.get("registration_endpoint")
    revocation = metadata.get("revocation_endpoint")
    auth_methods = metadata.get("token_endpoint_auth_methods_supported")
    return AuthServer(
        issuer=str(metadata["issuer"]),
        authorization_endpoint=https_url(metadata.get("authorization_endpoint"), "sign-in page"),
        token_endpoint=https_url(metadata.get("token_endpoint"), "token address"),
        registration_endpoint=None if registration is None else https_url(registration, "registration address"),
        revocation_endpoint=None if revocation is None else https_url(revocation, "revocation address"),
        token_auth_methods=[str(m) for m in auth_methods] if isinstance(auth_methods, list) else [],
        resource=resource,
        scope=scope,
    )


async def register(http: httpx.AsyncClient, server: AuthServer, redirect_uri: str) -> OAuthClient:
    """Register our client for `redirect_uri` (RFC 7591), as a public client when the server allows it."""
    if server.registration_endpoint is None:
        raise OAuthError(
            "no_registration",
            "This MCP server's sign-in needs a client id set up by hand, which isn't supported yet.",
        )
    public = not server.token_auth_methods or "none" in server.token_auth_methods
    body = {
        "client_name": "agentspace",
        "software_id": CLIENT_INFO["name"],
        "redirect_uris": [redirect_uri],
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "token_endpoint_auth_method": "none" if public else "client_secret_basic",
        **({"scope": server.scope} if server.scope else {}),
    }
    request = http.build_request(
        "POST", server.registration_endpoint, json=body, headers={"Accept": "application/json"}
    )
    status, answer = await _send(http, request)
    if not 200 <= status < 300 or not isinstance(answer, dict) or not isinstance(answer.get("client_id"), str):
        raise OAuthError("registration_failed", f"The sign-in server refused to register us (HTTP {status}).")
    secret = answer.get("client_secret")
    method = answer.get("token_endpoint_auth_method") or ("client_secret_basic" if secret else "none")
    if method not in ("none", "client_secret_post", "client_secret_basic"):
        method = "client_secret_post" if secret else "none"
    return OAuthClient(
        client_id=answer["client_id"],
        client_secret=secret if isinstance(secret, str) else None,
        auth_method=method,
        redirect_uri=redirect_uri,
    )


def authorization_url(server: AuthServer, client: OAuthClient, state: str, challenge: str) -> str:
    """Where to send the user's browser to sign in."""
    params = {
        "response_type": "code",
        "client_id": client.client_id,
        "redirect_uri": client.redirect_uri,
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        **({"resource": server.resource} if server.resource else {}),
        **({"scope": server.scope} if server.scope else {}),
    }
    return str(httpx.URL(server.authorization_endpoint).copy_merge_params(params))


async def _token_request(
    http: httpx.AsyncClient, server: AuthServer, client: OAuthClient, form: dict[str, str]
) -> Tokens:
    """POST to the token endpoint with the client's authentication; the tokens or an `OAuthError`."""
    form = {**form, **({"resource": server.resource} if server.resource else {})}
    headers = {"Accept": "application/json"}
    if client.auth_method == "client_secret_basic" and client.client_secret:
        pair = f"{client.client_id}:{client.client_secret}".encode()
        headers["Authorization"] = f"Basic {base64.b64encode(pair).decode()}"
    else:
        form["client_id"] = client.client_id
        if client.auth_method == "client_secret_post" and client.client_secret:
            form["client_secret"] = client.client_secret
    request = http.build_request("POST", server.token_endpoint, data=form, headers=headers)
    status, body = await _send(http, request)
    # Servers report OAuth errors with any status, so the body is checked first (pi does the same).
    if isinstance(body, dict) and isinstance(body.get("error"), str):
        description = body.get("error_description")
        detail = snippet(description) if isinstance(description, str) else ""
        raise OAuthError(body["error"], f"The sign-in server said {body['error']}{detail}")
    if not 200 <= status < 300:
        raise OAuthError("server_error", f"The sign-in server answered HTTP {status}.")
    if not isinstance(body, dict) or str(body.get("token_type", "")).lower() != "bearer":
        raise OAuthError("server_error", "The sign-in server's token answer isn't a bearer token.")
    try:
        return Tokens.model_validate(body)
    except ValidationError as exc:
        raise OAuthError("server_error", "The sign-in server's token answer can't be read.") from exc


async def exchange_code(
    http: httpx.AsyncClient, server: AuthServer, client: OAuthClient, code: str, verifier: str
) -> Tokens:
    """Trade the callback's code, with its PKCE verifier, for tokens."""
    form = {"grant_type": "authorization_code", "code": code, "code_verifier": verifier}
    return await _token_request(http, server, client, form | {"redirect_uri": client.redirect_uri})


async def refresh(http: httpx.AsyncClient, server: AuthServer, client: OAuthClient, refresh_token: str) -> Tokens:
    """New tokens for a refresh token; the old refresh token is kept when the server sends no new one."""
    tokens = await _token_request(http, server, client, {"grant_type": "refresh_token", "refresh_token": refresh_token})
    return tokens if tokens.refresh_token else tokens.model_copy(update={"refresh_token": refresh_token})


async def revoke(http: httpx.AsyncClient, server: AuthServer, client: OAuthClient, token: str, hint: str) -> None:
    """Ask the server to forget a token (RFC 7009); an `OAuthError` when it can't be done."""
    if server.revocation_endpoint is None:
        return
    form = {"token": token, "token_type_hint": hint, "client_id": client.client_id}
    if client.auth_method == "client_secret_post" and client.client_secret:
        form["client_secret"] = client.client_secret
    status, _ = await _send(http, http.build_request("POST", server.revocation_endpoint, data=form))
    if not 200 <= status < 300:
        raise OAuthError("server_error", f"Revoking answered HTTP {status}.")
