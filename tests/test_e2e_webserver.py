"""End-to-end tests of the public web server over real HTTP.

The server is started on a random local port with a fake AuthService, so the
whole aiohttp stack runs (routing, security middleware, headers, error pages)
without Discord, CAS or a database.
"""

from __future__ import annotations

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer

from bot.utils.webserver import OAuthWebServer

BROWSER_UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/126.0 Safari/537.36"


class FakeAuthService:
    def __init__(self, error: Exception | None = None):
        self.error = error
        self.calls: list[tuple[str, str]] = []

    async def process_cas_callback(self, ticket, state, **_kwargs):
        self.calls.append((ticket, state))
        if self.error:
            raise self.error
        return {"user_info": {"uid": "abc0123", "cn": "Test Student"}}


@pytest_asyncio.fixture
async def make_client(monkeypatch):
    monkeypatch.delenv("BOT_INTERNAL_TOKEN", raising=False)
    clients: list[TestClient] = []

    async def factory(auth=None):
        server = OAuthWebServer(auth or FakeAuthService())
        client = TestClient(TestServer(server.app))
        await client.start_server()
        clients.append(client)
        return client

    yield factory
    for client in clients:
        await client.close()


@pytest.mark.asyncio
async def test_health_is_ok_and_carries_security_headers(make_client):
    client = await make_client()
    resp = await client.get("/health")
    assert resp.status == 200
    assert await resp.json() == {"status": "ok"}
    assert resp.headers.get("X-Content-Type-Options") == "nosniff"


@pytest.mark.asyncio
async def test_root_is_neutral_and_never_starts_a_login(make_client):
    # A ?_=<discord id> on the root used to mint a CAS login URL for any ID;
    # it must stay a plain 200 that starts nothing.
    auth = FakeAuthService()
    client = await make_client(auth)
    resp = await client.get(
        "/", params={"_": "123456789012345678"}, headers={"User-Agent": BROWSER_UA}
    )
    assert resp.status == 200
    assert "cas" not in (await resp.text()).lower()
    assert auth.calls == []


@pytest.mark.asyncio
async def test_callback_without_params_is_a_quiet_400(make_client):
    auth = FakeAuthService()
    client = await make_client(auth)
    resp = await client.get("/callback", headers={"User-Agent": BROWSER_UA})
    assert resp.status == 400
    assert auth.calls == []


@pytest.mark.asyncio
async def test_callback_from_a_crawler_never_consumes_the_ticket(make_client):
    auth = FakeAuthService()
    client = await make_client(auth)
    resp = await client.get(
        "/callback",
        params={"ticket": "ST-1-abc", "state": "s" * 32},
        headers={"User-Agent": "Mozilla/5.0 (compatible; Googlebot/2.1)"},
    )
    assert resp.status == 200
    assert auth.calls == []


@pytest.mark.asyncio
async def test_successful_callback_shows_the_success_page(make_client):
    auth = FakeAuthService()
    client = await make_client(auth)
    resp = await client.get(
        "/callback",
        params={"ticket": "ST-1-abc", "state": "s" * 32},
        headers={"User-Agent": BROWSER_UA},
    )
    assert resp.status == 200
    assert auth.calls == [("ST-1-abc", "s" * 32)]
    assert "abc0123" in await resp.text()


@pytest.mark.asyncio
async def test_expired_state_renders_a_400_page_not_a_500(make_client):
    client = await make_client(FakeAuthService(error=ValueError("Invalid state")))
    resp = await client.get(
        "/callback",
        params={"ticket": "ST-1-abc", "state": "s" * 32},
        headers={"User-Agent": BROWSER_UA},
    )
    assert resp.status == 400
    assert "text/html" in resp.headers["Content-Type"]


@pytest.mark.asyncio
async def test_cas_rejection_is_reported_as_an_upstream_502(make_client):
    client = await make_client(
        FakeAuthService(error=RuntimeError("INVALID_TICKET: ticket not recognized"))
    )
    resp = await client.get(
        "/callback",
        params={"ticket": "ST-1-abc", "state": "s" * 32},
        headers={"User-Agent": BROWSER_UA},
    )
    assert resp.status == 502


@pytest.mark.asyncio
async def test_internal_endpoint_does_not_exist_without_a_token(make_client):
    client = await make_client()
    resp = await client.post("/internal/nudge", json={"co": "actions"})
    assert resp.status == 404


@pytest.mark.asyncio
async def test_unknown_path_is_404(make_client):
    client = await make_client()
    resp = await client.get("/wp-login.php", headers={"User-Agent": BROWSER_UA})
    assert resp.status == 404
