"""The OAuth sign-in, against the real server process and with a fake `orca`."""

import base64
import hashlib
import json
import re
import stat
import time
from urllib.parse import parse_qs, urlencode, urlsplit

import anyio
import httpx2
import pytest
from mcp import Client
from mcp.client.auth import AuthorizationCodeResult, OAuthClientProvider
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.auth import OAuthClientMetadata

import orca_oauth
from test_orca_mcp import INITIALIZE, fake_orca, initialize, server  # noqa: F401

CALLBACK = "https://claude.ai/api/mcp/auth_callback"
VERIFIER = "v" * 43
CHALLENGE = base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).decode().rstrip("=")
pytestmark = pytest.mark.parametrize("server", [["--public-host", "mcp.example.com"]], indirect=True)


class ToServer(httpx2.AsyncHTTPTransport):
    """Send requests for https://mcp.example.com to the test server, as the tunnel does."""

    def __init__(self, url):
        super().__init__()
        self.port = urlsplit(url).port

    async def handle_async_request(self, request):
        assert request.url.host == "mcp.example.com" and request.url.scheme == "https"
        local = request.url.copy_with(scheme="http", host="127.0.0.1", port=self.port)
        forwarded = httpx2.Request(
            request.method, local, headers=request.headers, stream=request.stream, extensions=request.extensions
        )
        return await super().handle_async_request(forwarded)


class Flow:
    """Each OAuth step as a plain HTTP request."""

    def __init__(self, server):
        self.mcp, self.token, self.config = server
        self.base = self.mcp.removesuffix("/mcp")
        self.http = httpx2.Client(base_url=self.base)

    def register(self, *redirects, **extra):
        body = {"redirect_uris": redirects or [CALLBACK], "client_name": "Claude", "token_endpoint_auth_method": "none"}
        return self.http.post("/register", json={**body, **extra})

    def authorize(self, client_id, redirect=CALLBACK, **extra):
        query = {
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": redirect,
            "code_challenge": CHALLENGE,
            "code_challenge_method": "S256",
            "state": "s&1",
            "resource": "https://mcp.example.com/mcp",
        }
        return self.http.get("/authorize?" + urlencode({**query, **extra}))

    def sign_in(self, client_id, **extra):
        location = self.authorize(client_id, **extra).headers["location"]
        assert location.startswith("/approve?request=")
        return parse_qs(urlsplit(location).query)["request"][0]

    def approve(self, request, token, **headers):
        return self.http.post("/approve", data={"request": request, "token": token, "action": "approve"}, headers=headers)

    def code(self, client_id):
        reply = self.approve(self.sign_in(client_id), self.token)
        assert reply.status_code == 303
        return parse_qs(urlsplit(reply.headers["location"]).query)["code"][0]

    def exchange(self, client_id, code, **extra):
        data = {"grant_type": "authorization_code", "code": code, "client_id": client_id, "redirect_uri": CALLBACK}
        return self.http.post("/token", data={**data, "code_verifier": VERIFIER, **extra})

    def refresh(self, client_id, token):
        return self.http.post("/token", data={"grant_type": "refresh_token", "refresh_token": token, "client_id": client_id})

    def signed_in(self):
        client_id = self.register().json()["client_id"]
        return client_id, self.exchange(client_id, self.code(client_id)).json()


@pytest.fixture
def flow(server):  # noqa: F811
    return Flow(server)


def test_discovery_starts_from_the_401(flow):
    for path, resource in [("/mcp", "https://mcp.example.com/mcp"), ("/", "https://mcp.example.com")]:
        reply = flow.http.post(path, json=INITIALIZE)
        assert reply.status_code == 401
        pointer = re.fullmatch(r'Bearer resource_metadata="https://mcp\.example\.com(.+)"', reply.headers["www-authenticate"])
        found = flow.http.get(pointer[1]).json()
        assert (found["resource"], found["authorization_servers"]) == (resource, ["https://mcp.example.com"])
    wrong = flow.http.post("/mcp", json=INITIALIZE, headers={"authorization": "Bearer nope"})
    assert wrong.status_code == 401 and 'error="invalid_token"' in wrong.headers["www-authenticate"]

    metadata = flow.http.get("/.well-known/oauth-authorization-server").json()
    assert metadata["issuer"] == "https://mcp.example.com"
    for name in ("authorization", "token", "registration"):
        assert metadata[f"{name}_endpoint"].startswith("https://mcp.example.com/")
    assert metadata["code_challenge_methods_supported"] == ["S256"]
    assert "none" in metadata["token_endpoint_auth_methods_supported"]
    assert flow.http.get("/.well-known/openid-configuration").status_code == 404


@pytest.mark.parametrize("address", ["https://mcp.example.com/mcp", "https://mcp.example.com"])
def test_an_mcp_client_signs_in_by_itself(flow, address):
    """The SDK's own OAuth client does discovery, registration, PKCE and the exchange."""
    seen = {}

    async def open_browser(url):
        async with httpx2.AsyncClient(transport=ToServer(flow.mcp), follow_redirects=True) as browser:
            page = await browser.get(url)
            request = re.search(r'name="request" value="([^"]+)"', page.text)[1]
            assert "wants to connect to Orca" in page.text and "claude.ai" in page.text
            form = {"request": request, "token": flow.token, "action": "approve"}
            done = await browser.post("https://mcp.example.com/approve", data=form, follow_redirects=False)
            seen["location"] = done.headers["location"]

    async def callback():
        assert seen["location"].startswith(CALLBACK + "?")
        query = parse_qs(urlsplit(seen["location"]).query)
        return AuthorizationCodeResult(code=query["code"][0], state=query["state"][0])

    class Memory:
        tokens = client = None

        async def get_tokens(self):
            return self.tokens

        async def set_tokens(self, tokens):
            self.tokens = tokens

        async def get_client_info(self):
            return self.client

        async def set_client_info(self, client_info):
            self.client = client_info

    async def session():
        auth = OAuthClientProvider(
            address,
            OAuthClientMetadata(redirect_uris=[CALLBACK], client_name="Test"),
            Memory(),
            redirect_handler=open_browser,
            callback_handler=callback,
        )
        async with httpx2.AsyncClient(auth=auth, transport=ToServer(flow.mcp)) as http:
            async with Client(streamable_http_client(address, http_client=http)) as client:
                return await client.call_tool("orca_help", {"command": "bot list"})

    result = anyio.run(session)
    assert json.loads(result.structured_content["result"])["args"] == ["bot", "list", "--help"]


def test_server_token_still_works_on_both_addresses(flow):
    assert initialize(flow.mcp, flow.token) == 200
    assert initialize(flow.base + "/", flow.token) == 200
    assert initialize(flow.base + "/") == 401
    assert initialize(flow.mcp, "wrong") == 401


def test_only_claude_and_localhost_can_receive_a_code(flow):
    for good in [CALLBACK, "https://claude.com/api/mcp/auth_callback", "http://localhost:3118/callback", "http://127.0.0.1:9/x"]:
        assert flow.register(good).status_code == 201
    for bad in [
        "https://evil.example/cb",
        "https://claude.ai.evil.example/api/mcp/auth_callback",
        "https://claude.ai/other",
        "https://claude.ai/api/mcp/auth_callback?next=//evil.example",
        "http://claude.ai/api/mcp/auth_callback",
        "http://localhost@evil.example/",
        "http://evil.example\\@localhost/",
        "javascript:alert(1)",
        "myapp://callback",
    ]:
        reply = flow.register(bad)
        assert (bad, reply.status_code) == (bad, 400)
        assert flow.register(CALLBACK, bad).status_code == 400
    client_id = flow.register().json()["client_id"]
    assert flow.authorize(client_id, redirect="https://claude.com/api/mcp/auth_callback").status_code == 400
    assert flow.authorize("unknown").status_code == 400


def test_wrong_approval_token_is_refused_and_limited(flow):
    client_id = flow.register().json()["client_id"]
    request = flow.sign_in(client_id)
    for wrong in ["", "nope", flow.token + "x", flow.token[:-1]]:
        reply = flow.approve(request, wrong)
        assert reply.status_code == 403 and "location" not in reply.headers
        assert "That is not the server token" in reply.text
    assert flow.approve(request, "fifth").status_code == 403
    locked = flow.approve(request, flow.token)  # even the right token, and in a new sign-in
    assert locked.status_code == 429 and "Too many wrong tokens" in locked.text
    assert flow.approve(flow.sign_in(client_id), flow.token).status_code == 429
    # Someone else guessing doesn't lock the owner out. Cloudflare adds the caller's address at the end.
    assert flow.approve(request, flow.token, **{"x-forwarded-for": "203.0.113.7"}).status_code == 303
    spoofed = {"x-forwarded-for": "198.51.100.1, 203.0.113.9"}
    for _ in range(5):
        assert flow.approve(flow.sign_in(client_id), "guess", **spoofed).status_code == 403
        spoofed["x-forwarded-for"] = f"198.51.100.{time.time_ns() % 250}, 203.0.113.9"
    assert flow.approve(flow.sign_in(client_id), "guess", **spoofed).status_code == 429


def test_approval_page(flow):
    client_id = flow.register(client_name="<script>alert(1)</script>").json()["client_id"]
    page = flow.http.get("/approve", params={"request": flow.sign_in(client_id)})
    assert page.status_code == 200
    assert "<script" not in page.text and "&lt;script&gt;" in page.text
    policy = page.headers["content-security-policy"]
    assert "form-action 'self' https://claude.ai;" in policy and "frame-ancestors 'none'" in policy
    assert page.headers["cache-control"] == "no-store"
    assert flow.http.get("/approve", params={"request": "gone"}).status_code == 400

    request = flow.sign_in(client_id)
    cancelled = flow.http.post("/approve", data={"request": request, "action": "cancel"})
    assert parse_qs(urlsplit(cancelled.headers["location"]).query) == {"error": ["access_denied"], "state": ["s&1"]}
    assert flow.approve(request, flow.token).status_code == 400


def test_code_needs_the_verifier_and_works_once(flow):
    client_id, other = (flow.register().json()["client_id"] for _ in range(2))
    code = flow.code(client_id)
    assert flow.exchange(client_id, code, code_verifier="x" * 43).json()["error"] == "invalid_grant"
    assert flow.exchange(other, code).json()["error"] == "invalid_grant"
    tokens = flow.exchange(client_id, code)
    assert tokens.status_code == 200 and tokens.json()["expires_in"] == 3600
    assert flow.exchange(client_id, code).json()["error"] == "invalid_grant"
    assert initialize(flow.mcp, tokens.json()["access_token"]) == 200
    assert initialize(flow.mcp, tokens.json()["refresh_token"]) == 401
    assert initialize(flow.mcp, code) == 401


def test_wrong_resource_is_refused(flow):
    client_id = flow.register().json()["client_id"]
    reply = flow.authorize(client_id, resource="https://other.example/mcp")
    assert reply.headers["location"].startswith(CALLBACK + "?error=invalid_target")


def test_refresh_replaces_the_token(flow):
    client_id, first = flow.signed_in()
    second = flow.refresh(client_id, first["refresh_token"]).json()
    assert initialize(flow.mcp, second["access_token"]) == 200
    retry = flow.refresh(client_id, first["refresh_token"]).json()  # the reply was lost, or two at once
    for tokens in (second, retry):
        assert flow.refresh(client_id, tokens["refresh_token"]).status_code == 200
    other = flow.register().json()["client_id"]
    assert flow.refresh(other, second["refresh_token"]).json()["error"] == "invalid_grant"


def test_saved_file_is_private_and_holds_no_tokens(flow):
    _, tokens = flow.signed_in()
    path = flow.config / "oauth.json"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    text = path.read_text()
    for secret in (flow.token, tokens["access_token"], tokens["refresh_token"]):
        assert secret not in text


def test_restart_keeps_sign_ins_and_a_new_server_token_ends_them(flow):
    client_id, tokens = flow.signed_in()
    path = flow.config / "oauth.json"
    same = orca_oauth.OAuth(path, flow.token, "mcp.example.com")
    assert same.accepts(tokens["access_token"])
    changed = orca_oauth.OAuth(path, "n" * 43, "mcp.example.com")
    assert not changed.accepts(tokens["access_token"])
    assert not changed.saved.grants and client_id in changed.saved.clients


def test_tokens_expire_and_old_refresh_tokens_end_the_sign_in(flow, monkeypatch):
    client_id, first = flow.signed_in()
    oauth = orca_oauth.OAuth(flow.config / "oauth.json", flow.token, "mcp.example.com")
    client = oauth.saved.clients[client_id]
    now = time.time()

    async def refresh(token):
        loaded = await oauth.load_refresh_token(client, token)
        return loaded and await oauth.exchange_refresh_token(client, loaded, [])

    async def scenario():
        monkeypatch.setattr(orca_oauth.time, "time", lambda: now + 3700)
        assert not oauth.accepts(first["access_token"])
        second = await refresh(first["refresh_token"])
        assert oauth.accepts(second.access_token)
        monkeypatch.setattr(orca_oauth.time, "time", lambda: now + 3700 + 120)
        assert await refresh(first["refresh_token"]) is None  # replaced two minutes ago
        assert not oauth.accepts(second.access_token) and await refresh(second.refresh_token) is None

    anyio.run(scenario)


def test_unused_sign_in_expires_after_thirty_days(flow, monkeypatch):
    client_id, tokens = flow.signed_in()
    oauth = orca_oauth.OAuth(flow.config / "oauth.json", flow.token, "mcp.example.com")
    later = time.time() + 31 * 86400
    monkeypatch.setattr(orca_oauth.time, "time", lambda: later)
    assert anyio.run(oauth.load_refresh_token, oauth.saved.clients[client_id], tokens["refresh_token"]) is None
    assert not oauth.saved.grants


def test_strangers_cannot_fill_the_disk(flow):
    owner, _ = flow.signed_in()
    assert flow.register(client_name="x" * 20_000).status_code == 400
    for _ in range(orca_oauth.MAX_CLIENTS + 5):
        assert flow.register().status_code == 201
    clients = json.loads((flow.config / "oauth.json").read_text())["clients"]
    assert owner in clients and len(clients) == orca_oauth.MAX_CLIENTS + 1
