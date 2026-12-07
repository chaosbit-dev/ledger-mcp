"""The connector as the claude.ai connector sees it: Cloudflare Access first, then three tools.

The app is driven through its real ASGI stack and the real MCP client, with the Access signing
keys served by a mock transport.
"""

from __future__ import annotations

import asyncio
import base64
import json
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any

import anyio
import httpx2
from cryptography.hazmat.primitives.asymmetric import rsa
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.types import LATEST_PROTOCOL_VERSION

from ledger_mcp.config import Settings
from ledger_mcp.server import TOOLS, build_app
from tests.conftest import AUDIENCE, HOST, TEAM_DOMAIN, WITHHELD, AccessKeys, Ledger

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from mcp.types import CallToolResult
    from starlette.types import ASGIApp, Message

JWT_HEADER = "Cf-Access-Jwt-Assertion"
BASE_URL = f"http://{HOST}"
DEADLINE = 20.0
INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": LATEST_PROTOCOL_VERSION,
        "capabilities": {},
        "clientInfo": {"name": "test_server", "version": "0"},
    },
}
MCP_HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}


def settings_for(ledger: Ledger) -> Settings:
    return Settings(
        ledger_dir=ledger.path,
        team_domain=TEAM_DOMAIN,
        audience=AUDIENCE,
        allowed_hosts=(HOST,),
    )


@asynccontextmanager
async def lifespan(app: ASGIApp) -> AsyncIterator[None]:
    """Run the app's ASGI lifespan, as uvicorn would, around the block."""
    to_app: asyncio.Queue[Message] = asyncio.Queue()
    from_app: asyncio.Queue[Message] = asyncio.Queue()

    async def receive() -> Message:
        return await to_app.get()

    async def send(message: Message) -> None:
        await from_app.put(message)

    scope: dict[str, Any] = {"type": "lifespan", "asgi": {"version": "3.0"}, "state": {}}

    async def run() -> None:
        await app(scope, receive, send)

    task = asyncio.create_task(run())
    await to_app.put({"type": "lifespan.startup"})
    assert (await from_app.get())["type"] == "lifespan.startup.complete"
    try:
        yield
    finally:
        await to_app.put({"type": "lifespan.shutdown"})
        assert (await from_app.get())["type"] == "lifespan.shutdown.complete"
        await task


@asynccontextmanager
async def http(
    ledger: Ledger, access_keys: AccessKeys, headers: dict[str, str] | None = None
) -> AsyncIterator[httpx2.AsyncClient]:
    app = build_app(settings_for(ledger), access_transport=access_keys.transport())
    async with lifespan(app):
        transport = httpx2.ASGITransport(app=app)
        async with httpx2.AsyncClient(
            transport=transport, base_url=BASE_URL, headers=headers or {}
        ) as client:
            yield client


@asynccontextmanager
async def mcp_session(ledger: Ledger, access_keys: AccessKeys) -> AsyncIterator[ClientSession]:
    headers = {JWT_HEADER: access_keys.token()}
    async with http(ledger, access_keys, headers) as client:
        with anyio.fail_after(DEADLINE):
            async with (
                streamable_http_client(f"{BASE_URL}/mcp", http_client=client) as (read, write),
                ClientSession(read, write) as session,
            ):
                await session.initialize()
                yield session


def payload(result: CallToolResult) -> dict[str, Any]:
    assert not result.is_error, result
    text = "".join(getattr(part, "text", "") for part in result.content)
    data: dict[str, Any] = json.loads(text)
    return data


# --- the tools --------------------------------------------------------------------------------


# @spec HUB-CONN-001, HUB-CONN-002
async def test_exactly_three_read_tools(ledger: Ledger, access_keys: AccessKeys) -> None:
    assert set(TOOLS) == {"claims", "threads", "sessions"}
    async with mcp_session(ledger, access_keys) as session:
        listed = await session.list_tools()
    assert {tool.name for tool in listed.tools} == {"claims", "threads", "sessions"}
    for tool in listed.tools:
        assert tool.annotations is not None and tool.annotations.read_only_hint is True


# @spec HUB-CONN-002
async def test_a_write_tool_is_refused_as_unknown(ledger: Ledger, access_keys: AccessKeys) -> None:
    before = {p.name: p.read_bytes() for p in ledger.path.iterdir()}
    async with mcp_session(ledger, access_keys) as session:
        refused = await session.call_tool(
            "claim", {"session": "x", "scope": "repo:x", "what": "w"}
        )
        control = await session.call_tool("claims", {})
    assert refused.is_error
    assert payload(control)["claims"]
    assert {p.name: p.read_bytes() for p in ledger.path.iterdir()} == before


# @spec HUB-CONN-001
async def test_tools_pass_their_filters(ledger: Ledger, access_keys: AccessKeys) -> None:
    async with mcp_session(ledger, access_keys) as session:
        claims = payload(await session.call_tool("claims", {"scope": "repo:gonk-infra"}))
        threads = payload(await session.call_tool("threads", {"session": "def456"}))
        sessions = payload(await session.call_tool("sessions", {}))
    assert [c["scope"] for c in claims["claims"]] == ["repo:gonk-infra/k8s"]
    assert [t["id"] for t in threads["threads"]] == [2]
    assert {s["ref"] for s in sessions["sessions"]} == {"abc123", "def456"}


# @spec HUB-CONN-005, HUB-CONN-006
async def test_tool_answers_withhold_ids_and_carry_the_read_time(
    ledger: Ledger, access_keys: AccessKeys
) -> None:
    async with mcp_session(ledger, access_keys) as session:
        answers = [await session.call_tool(name, {}) for name in ("claims", "threads", "sessions")]
    for result in answers:
        text = json.dumps(payload(result))
        assert '"read_at"' in text
        for value in WITHHELD:
            assert value not in text


# @spec HUB-CONN-008
async def test_a_bad_file_is_a_tool_error_naming_it(
    ledger: Ledger, access_keys: AccessKeys
) -> None:
    (ledger.path / "claims.json").write_text("{not json")
    async with mcp_session(ledger, access_keys) as session:
        bad = await session.call_tool("claims", {})
        good = await session.call_tool("threads", {})
    assert bad.is_error
    assert "claims.json" in "".join(getattr(p, "text", "") for p in bad.content)
    assert payload(good)["threads"]


# --- Cloudflare Access ------------------------------------------------------------------------


def b64url(data: dict[str, Any]) -> str:
    raw = json.dumps(data, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def assert_refused_before_mcp(response: httpx2.Response) -> None:
    assert response.status_code in (401, 403)
    assert "mcp-session-id" not in response.headers
    assert '"jsonrpc"' not in response.text
    for value in WITHHELD:
        assert value not in response.text


async def post_initialize(client: httpx2.AsyncClient, token: str | None) -> httpx2.Response:
    headers = dict(MCP_HEADERS)
    if token is not None:
        headers[JWT_HEADER] = token
    with anyio.fail_after(DEADLINE):
        return await client.post("/mcp", json=INITIALIZE, headers=headers)


# @spec HUB-CONN-012
async def test_a_request_without_an_access_token_is_refused(
    ledger: Ledger, access_keys: AccessKeys
) -> None:
    async with http(ledger, access_keys) as client:
        assert_refused_before_mcp(await post_initialize(client, None))
        assert_refused_before_mcp(await post_initialize(client, ""))


# @spec HUB-CONN-012
async def test_a_token_this_team_did_not_sign_is_refused(
    ledger: Ledger, access_keys: AccessKeys
) -> None:
    stranger = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    async with http(ledger, access_keys) as client:
        assert_refused_before_mcp(await post_initialize(client, access_keys.token(key=stranger)))


# @spec HUB-CONN-012
async def test_a_token_for_another_access_application_is_refused(
    ledger: Ledger, access_keys: AccessKeys
) -> None:
    async with http(ledger, access_keys) as client:
        other = access_keys.token(aud=["aud-holocron"])
        assert_refused_before_mcp(await post_initialize(client, other))


# @spec HUB-CONN-012
async def test_an_expired_token_is_refused(ledger: Ledger, access_keys: AccessKeys) -> None:
    async with http(ledger, access_keys) as client:
        old = access_keys.token(iat=1, nbf=1, exp=2)
        assert_refused_before_mcp(await post_initialize(client, old))


# @spec HUB-CONN-012
async def test_a_valid_token_reaches_the_tools(ledger: Ledger, access_keys: AccessKeys) -> None:
    async with http(ledger, access_keys) as client:
        response = await post_initialize(client, access_keys.token())
    assert response.status_code == 200


# @spec HUB-CONN-012
async def test_a_host_that_is_not_allowed_is_refused(
    ledger: Ledger, access_keys: AccessKeys
) -> None:
    async with http(ledger, access_keys) as client:
        headers = {**MCP_HEADERS, JWT_HEADER: access_keys.token(), "Host": "evil.test"}
        with anyio.fail_after(DEADLINE):
            response = await client.post("/mcp", json=INITIALIZE, headers=headers)
    assert response.status_code == 421
    assert '"jsonrpc"' not in response.text


# @spec HUB-CONN-012
async def test_a_token_from_another_issuer_is_refused(
    ledger: Ledger, access_keys: AccessKeys
) -> None:
    async with http(ledger, access_keys) as client:
        other = access_keys.token(iss="https://other.cloudflareaccess.test")
        assert_refused_before_mcp(await post_initialize(client, other))


# @spec HUB-CONN-012
async def test_an_unsigned_or_keyless_token_is_refused(
    ledger: Ledger, access_keys: AccessKeys
) -> None:
    claims = {"aud": [AUDIENCE], "iss": f"https://{TEAM_DOMAIN}", "exp": 2**31}
    header = {"alg": "none", "typ": "JWT", "kid": access_keys.current}
    unsigned = f"{b64url(header)}.{b64url(claims)}."
    keyless = f"{b64url({'alg': 'RS256', 'typ': 'JWT', 'kid': None})}.{b64url(claims)}.c2ln"
    async with http(ledger, access_keys) as client:
        assert_refused_before_mcp(await post_initialize(client, unsigned))
        assert_refused_before_mcp(await post_initialize(client, keyless))
        assert_refused_before_mcp(await post_initialize(client, "not.a.token"))


# @spec HUB-CONN-012
async def test_a_rotated_signing_key_is_fetched_and_accepted(
    ledger: Ledger, access_keys: AccessKeys
) -> None:
    now = [1000.0]
    app = build_app(
        settings_for(ledger), access_transport=access_keys.transport(), access_clock=lambda: now[0]
    )
    async with lifespan(app):
        transport = httpx2.ASGITransport(app=app)
        async with httpx2.AsyncClient(transport=transport, base_url=BASE_URL) as client:
            first = await post_initialize(client, access_keys.token())
            access_keys.rotate()
            # Within a minute of the last fetch an unknown key id is not looked up again...
            early = await post_initialize(client, access_keys.token())
            now[0] += 61
            # ...after it, the new key is fetched and accepted.
            later = await post_initialize(client, access_keys.token())
    assert first.status_code == 200
    assert early.status_code == 401
    assert later.status_code == 200


# @spec HUB-CONN-012
async def test_no_signing_keys_means_no_entry(ledger: Ledger, access_keys: AccessKeys) -> None:
    def down(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(503)

    app = build_app(settings_for(ledger), access_transport=httpx2.MockTransport(down))
    async with lifespan(app):
        transport = httpx2.ASGITransport(app=app)
        async with httpx2.AsyncClient(transport=transport, base_url=BASE_URL) as client:
            assert_refused_before_mcp(await post_initialize(client, access_keys.token()))


async def test_health_needs_no_token_and_fails_without_the_ledger(
    ledger: Ledger, access_keys: AccessKeys
) -> None:
    async with http(ledger, access_keys) as client:
        ok = await client.get("/healthz", headers={"Host": "10.0.0.7"})
        ledger.path.rename(ledger.path.with_name("moved"))
        gone = await client.get("/healthz", headers={"Host": "10.0.0.7"})
    assert ok.status_code == 200
    assert gone.status_code == 503


# @spec HUB-CONN-015
async def test_a_missing_ledger_is_a_tool_error_not_an_empty_answer(
    ledger: Ledger, access_keys: AccessKeys
) -> None:
    async with mcp_session(ledger, access_keys) as session:
        ledger.path.rename(ledger.path.with_name("moved"))
        result = await session.call_tool("claims", {})
    assert result.is_error
