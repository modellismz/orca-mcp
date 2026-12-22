"""OAuth sign-in for clients that can't send a fixed token, such as claude.ai.

The MCP SDK implements the protocol: discovery, client registration, PKCE and the token endpoint. This
module adds what the SDK leaves open: storing clients and tokens, and the page where the owner approves a
sign-in with the server token. An OAuth token gives the same full control as the server token.
"""

import hashlib
import hmac
import logging
import os
import secrets
import sys
import time
from dataclasses import dataclass
from html import escape
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from mcp.server.auth.handlers.metadata import MetadataHandler
from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    OAuthAuthorizationServerProvider,
    RefreshToken,
    RegistrationError,
    construct_redirect_uri,
)
from mcp.server.auth.routes import (
    build_metadata,
    cors_middleware,
    create_auth_routes,
    create_protected_resource_routes,
)
from mcp.server.auth.settings import ClientRegistrationOptions, RevocationOptions
from mcp.server.transport_security import RequestBodyLimitMiddleware
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from pydantic import AnyHttpUrl, AnyUrl, BaseModel, ConfigDict, TypeAdapter, ValidationError
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response
from starlette.routing import Route, request_response

ACCESS_SECONDS = 3600
REFRESH_SECONDS = 30 * 86400  # restarts at every refresh
REUSE_GRACE_SECONDS = 60  # a client that missed the reply to a refresh may retry with the old token
SIGN_IN_SECONDS = 600
CODE_SECONDS = 300
MAX_WRONG_TOKENS = 5  # per address and window
WRONG_TOKEN_WINDOW = 900

# Anyone can register a client or start a sign-in, so what they can store is limited.
MAX_CLIENTS = 50
MAX_SIGN_INS = 100
MAX_REQUEST_CHARS = 10_000

CLAUDE_CALLBACKS = {"https://claude.ai/api/mcp/auth_callback", "https://claude.com/api/mcp/auth_callback"}
LOOPBACK = {"localhost", "127.0.0.1", "[::1]"}

log = logging.getLogger("orca_mcp.oauth")
# Keeps https://host free of a trailing slash; clients compare these addresses character by character.
url = TypeAdapter(AnyHttpUrl, config=ConfigDict(url_preserve_empty_path=True)).validate_python


def digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def remember(store: dict[str, Any], key: str, value: Any, limit: int) -> None:
    """Add to a dict that forgets its oldest entries."""
    store.pop(key, None)
    store[key] = value
    while len(store) > limit:
        del store[next(iter(store))]


def redirect_allowed(uri: AnyUrl) -> bool:
    return str(uri) in CLAUDE_CALLBACKS or (uri.scheme == "http" and uri.host in LOOPBACK)


class Grant(BaseModel):
    """One approved sign-in. Tokens are kept only as SHA-256 digests."""

    client_id: str
    client_name: str
    approved_at: int
    scopes: list[str]
    access: dict[str, int] = {}  # digest: expiry
    refresh: dict[str, int] = {}  # digest: expiry; used ones stay for a while so that reuse is noticed


class Saved(BaseModel):
    approved_with: str  # digest of the server token; a new server token cancels every grant
    clients: dict[str, OAuthClientInformationFull] = {}
    grants: list[Grant] = []


@dataclass
class SignIn:
    client: OAuthClientInformationFull
    params: AuthorizationParams
    expires: float


class OAuth(OAuthAuthorizationServerProvider[AuthorizationCode, RefreshToken, AccessToken]):
    def __init__(self, path: Path, server_token: str, public_host: str) -> None:
        self.path = path
        self.server_token = server_token.encode()
        self.base = f"https://{public_host}"
        self.sign_ins: dict[str, SignIn] = {}
        self.codes: dict[str, AuthorizationCode] = {}
        self.wrong_tokens: dict[str, list[float]] = {}
        self.saved = Saved(approved_with=digest(server_token))
        if path.exists():
            try:
                saved = Saved.model_validate_json(path.read_bytes())
            except ValidationError:
                sys.exit(f"{path} is damaged. Delete it, restart, and sign in again from each OAuth client.")
            if saved.approved_with != self.saved.approved_with:
                saved = Saved(approved_with=self.saved.approved_with, clients=saved.clients)
            self.saved = saved
        self.app = self._app()

    def _app(self) -> Starlette:
        issuer = url(self.base)
        registration = ClientRegistrationOptions(enabled=True)
        metadata = build_metadata(issuer, None, registration, RevocationOptions())
        # The SDK accepts clients without a secret, which is how Claude registers, but doesn't say so.
        metadata.token_endpoint_auth_methods_supported = ["none", "client_secret_post", "client_secret_basic"]
        return Starlette(
            routes=[
                Route(
                    "/.well-known/oauth-authorization-server",
                    cors_middleware(MetadataHandler(metadata).handle, ["GET", "OPTIONS"]),
                ),
                *create_auth_routes(self, issuer, client_registration_options=registration),
                # One per address a person may enter: with and without /mcp.
                *create_protected_resource_routes(url(f"{self.base}/mcp"), [issuer], resource_name="Orca"),
                *create_protected_resource_routes(issuer, [issuer], resource_name="Orca"),
                Route(
                    "/approve",
                    RequestBodyLimitMiddleware(request_response(self.approve), MAX_REQUEST_CHARS),
                    methods=["GET", "POST"],
                ),
            ]
        )

    def serves(self, path: str) -> bool:
        return path in ("/authorize", "/approve", "/token", "/register") or path.startswith("/.well-known/")

    def challenge(self, path: str, had_token: bool) -> str:
        """The WWW-Authenticate value that tells a client where to start signing in."""
        error = 'error="invalid_token", ' if had_token else ""
        resource = "" if path == "/" else "/mcp"
        return f'Bearer {error}resource_metadata="{self.base}/.well-known/oauth-protected-resource{resource}"'

    def accepts(self, token: str) -> bool:
        key, now = digest(token), time.time()
        return any(grant.access.get(key, 0) > now for grant in self.saved.grants)

    def save(self) -> None:
        now = time.time()
        for grant in self.saved.grants:
            grant.access = {key: expires for key, expires in grant.access.items() if expires > now}
        self.saved.grants = [g for g in self.saved.grants if g.access or max(g.refresh.values()) > now]
        temporary = self.path.with_suffix(".tmp")
        with os.fdopen(os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as file:
            file.write(self.saved.model_dump_json(indent=1, exclude_none=True))
        os.replace(temporary, self.path)

    # --- Clients ---

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        return self.saved.clients.get(client_id)

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        if not client_info.redirect_uris or not all(map(redirect_allowed, client_info.redirect_uris)):
            raise RegistrationError(
                "invalid_redirect_uri", "Only the claude.ai and claude.com callbacks and localhost are allowed"
            )
        if len(client_info.model_dump_json()) > MAX_REQUEST_CHARS:
            raise RegistrationError("invalid_client_metadata", "The client metadata is too long")
        clients = self.saved.clients
        clients[client_info.client_id] = client_info
        signed_in = {grant.client_id for grant in self.saved.grants}
        unused = [client_id for client_id in clients if client_id not in signed_in]
        for client_id in unused[:-MAX_CLIENTS]:
            del clients[client_id]
        self.save()

    # --- Approval ---

    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        if params.resource and params.resource.rstrip("/") not in (self.base, f"{self.base}/mcp"):
            raise AuthorizeError("invalid_target", "This server does not serve that resource")
        if len(params.model_dump_json()) > MAX_REQUEST_CHARS:
            raise AuthorizeError("invalid_request", "The request is too long")
        request_id = secrets.token_urlsafe(32)
        remember(self.sign_ins, request_id, SignIn(client, params, time.time() + SIGN_IN_SECONDS), MAX_SIGN_INS)
        return f"/approve?request={request_id}"

    async def approve(self, request: Request) -> Response:
        """Show the approval page, and issue a code once the owner enters the server token."""
        form = await request.form() if request.method == "POST" else request.query_params
        request_id, now = str(form.get("request", "")), time.time()
        sign_in = self.sign_ins.get(request_id)
        if sign_in is None or sign_in.expires < now:
            return page("This sign-in has expired", "<p>Go back to the app and connect again.</p>", 400)
        if request.method == "GET":
            return approval_page(request_id, sign_in)

        params = sign_in.params
        redirect_uri = str(params.redirect_uri)
        if form.get("action") == "cancel":
            del self.sign_ins[request_id]
            return RedirectResponse(construct_redirect_uri(redirect_uri, error="access_denied", state=params.state), 303)

        address = request.client.host if request.client else ""
        tries = [when for when in self.wrong_tokens.get(address, []) if when > now - WRONG_TOKEN_WINDOW]
        if len(tries) >= MAX_WRONG_TOKENS:
            minutes = int((tries[0] + WRONG_TOKEN_WINDOW - now) // 60) + 1
            return approval_page(request_id, sign_in, f"Too many wrong tokens. Try again in {minutes} min.", 429)
        if not hmac.compare_digest(str(form.get("token", "")).strip().encode(), self.server_token):
            remember(self.wrong_tokens, address, [*tries, now], 1000)
            log.warning("OAuth sign-in refused: wrong server token from %s", address)
            return approval_page(request_id, sign_in, "That is not the server token.", 403)

        del self.sign_ins[request_id]
        code = secrets.token_urlsafe(32)
        issued = AuthorizationCode(
            code=code,
            scopes=params.scopes or [],
            expires_at=now + CODE_SECONDS,
            client_id=sign_in.client.client_id,
            code_challenge=params.code_challenge,
            redirect_uri=params.redirect_uri,
            redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly,
        )
        remember(self.codes, code, issued, MAX_SIGN_INS)
        log.info("OAuth sign-in approved: %r at %s, from %s", client_name(sign_in.client), redirect_uri, address)
        return RedirectResponse(construct_redirect_uri(redirect_uri, code=code, state=params.state), 303)

    # --- Tokens ---

    def _issue(self, grant: Grant) -> OAuthToken:
        access, refresh, now = secrets.token_urlsafe(32), secrets.token_urlsafe(32), int(time.time())
        grant.access[digest(access)] = now + ACCESS_SECONDS
        remember(grant.refresh, digest(refresh), now + REFRESH_SECONDS, 10)
        self.save()
        return OAuthToken(
            access_token=access,
            expires_in=ACCESS_SECONDS,
            refresh_token=refresh,
            scope=" ".join(grant.scopes) or None,
        )

    async def load_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: str
    ) -> AuthorizationCode | None:
        return self.codes.get(authorization_code)

    async def exchange_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: AuthorizationCode
    ) -> OAuthToken:
        del self.codes[authorization_code.code]  # a code works once
        grant = Grant(
            client_id=client.client_id,
            client_name=client_name(client),
            approved_at=int(time.time()),
            scopes=authorization_code.scopes,
        )
        self.saved.grants.append(grant)
        return self._issue(grant)

    async def load_refresh_token(self, client: OAuthClientInformationFull, refresh_token: str) -> RefreshToken | None:
        key, now = digest(refresh_token), time.time()
        for grant in self.saved.grants:
            if grant.client_id == client.client_id and key in grant.refresh:
                if grant.refresh[key] > now:
                    return RefreshToken(token=refresh_token, client_id=grant.client_id, scopes=grant.scopes)
                # A replaced token came back, so someone may have stolen it: end this sign-in.
                log.warning("OAuth sign-in ended: %r used an old refresh token", grant.client_name)
                self.saved.grants.remove(grant)
                self.save()
                return None
        return None

    async def exchange_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: RefreshToken, scopes: list[str]
    ) -> OAuthToken:
        key = digest(refresh_token.token)
        grant = next(g for g in self.saved.grants if key in g.refresh)
        grant.refresh[key] = min(grant.refresh[key], int(time.time()) + REUSE_GRACE_SECONDS)
        return self._issue(grant)


# --- Pages --------------------------------------------------------------------------------------


def client_name(client: OAuthClientInformationFull) -> str:
    return (client.client_name or "An app")[:80]


def approval_page(request_id: str, sign_in: SignIn, error: str = "", status: int = 200) -> Response:
    redirect = urlsplit(str(sign_in.params.redirect_uri))
    if redirect.scheme == "http":
        target = f"an app on the device you are using now (<b>{escape(redirect.netloc)}</b>)"
    else:
        target = f"<b>{escape(redirect.netloc)}</b>"
    name = escape(client_name(sign_in.client))
    body = f"""
<p>If you approve, it gets <b>full control of the computer that runs Orca</b>, including running any command.</p>
<p>You will be sent to {target}. Only approve if you started this yourself, just now.</p>
<form method="post" action="/approve">
<input type="hidden" name="request" value="{escape(request_id)}">
<label for="token">Server token</label>
<input id="token" name="token" type="password" autocomplete="current-password" required autofocus
 aria-describedby="hint error">
<p id="hint">It is in <code>config/token</code> in the <code>orca-mcp</code> folder on that computer.</p>
<p id="error" role="alert">{escape(error)}</p>
<button name="action" value="approve">Approve</button>
<button name="action" value="cancel" formnovalidate class="quiet">Cancel</button>
</form>"""
    # Browsers apply form-action to the redirect after the form too, so the callback must be listed.
    return page(f"“{name}” wants to connect to Orca", body, status, f"{redirect.scheme}://{redirect.netloc}")


def page(title: str, body: str, status: int, form_target: str = "") -> Response:
    html = f"""<!doctype html>
<html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title}</title>
<style>
:root {{ color-scheme: light dark }}
body {{ font: 16px/1.5 system-ui, sans-serif; max-width: 26rem; margin: 12vh auto; padding: 0 1.25rem }}
h1 {{ font-size: 1.35rem; line-height: 1.3; overflow-wrap: anywhere }}
label {{ display: block; margin-top: 1.5rem; font-weight: 600 }}
input[type=password] {{ width: 100%; box-sizing: border-box; font: inherit; padding: .6rem; margin-top: .3rem }}
#hint {{ font-size: .875rem; margin: .4rem 0 }}
#error {{ color: light-dark(#b00020, #ff8a8a); font-weight: 600; margin: .4rem 0; min-height: 1.5rem }}
button {{ font: inherit; padding: .6rem 1.2rem; border-radius: .4rem; border: 1px solid #1f5fd0; background: #1f5fd0;
 color: #fff; cursor: pointer }}
button.quiet {{ background: none; color: inherit; border-color: currentColor }}
</style>
<h1>{title}</h1>{body}
</html>"""
    policy = f"default-src 'none'; style-src 'unsafe-inline'; form-action 'self' {form_target}; frame-ancestors 'none'"
    headers = {
        "Content-Security-Policy": f"{policy}; base-uri 'none'",
        "X-Frame-Options": "DENY",
        "Referrer-Policy": "no-referrer",
        "Cache-Control": "no-store",
    }
    return HTMLResponse(html, status, headers)
