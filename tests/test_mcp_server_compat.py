"""Behaviour needed to run behind the gateway with mcp-server as the downstream."""

from __future__ import annotations

import asyncio
from typing import Any

import httpx
import pytest

from core.config import MCPServerConfig
from services.aggregator import ToolsAggregator
from services.downstream_client import (
    CircuitOpenError,
    DownstreamClient,
    UpstreamNetworkError,
    UpstreamTimeoutError,
)
from services.registry import ServiceRegistry
from tests.conftest import make_settings
from tests.gateway_helpers import Gateway, reply, rpc
from tests.test_auth import ScriptedJwksFetcher, auth_settings, bearer, make_token

SERVER = MCPServerConfig(name="srv", url="http://srv/mcp")
OK = {"jsonrpc": "2.0", "id": 1, "result": {}}


class Clock:
    now = 0.0

    def __call__(self) -> float:
        return self.now


def tool_call(name: str = "slow", **arguments: Any) -> dict[str, Any]:
    params = {"name": name, "arguments": arguments}
    return {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params}


def make_client(handler: Any, clock: Clock | None = None, **settings: Any) -> DownstreamClient:
    values: dict[str, Any] = {"circuit_failure_threshold": 2, **settings}
    return DownstreamClient(
        make_settings(**values),
        httpx.MockTransport(handler),
        time_func=clock or Clock(),
    )


def read_timeout_on(marker: bytes) -> Any:
    def handler(request: httpx.Request) -> httpx.Response:
        if marker in request.content:
            raise httpx.ReadTimeout("slow", request=request)
        return httpx.Response(200, json=OK)

    return handler


async def test_tool_calls_get_their_own_timeout() -> None:
    seen: dict[str, float] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen[str(request.content.count(b"tools/call"))] = request.extensions["timeout"]["read"]
        return httpx.Response(200, json=OK)

    client = make_client(handler)
    await client.call(SERVER, tool_call())
    await client.call(SERVER, {"jsonrpc": "2.0", "id": 1, "method": "ping"})

    assert seen == {"1": 35.0, "0": 10.0}


async def test_slow_tool_opens_only_its_own_breaker() -> None:
    client = make_client(read_timeout_on(b"slow"))
    for _ in range(2):
        with pytest.raises(UpstreamTimeoutError):
            await client.call(SERVER, tool_call("slow"))

    with pytest.raises(CircuitOpenError, match="tool"):
        await client.call(SERVER, tool_call("slow"))
    assert await client.call(SERVER, tool_call("fast")) == OK
    assert client.breaker_states() == {"srv": "closed"}


async def test_invoke_operation_is_split_by_operation() -> None:
    client = make_client(read_timeout_on(b"report"))
    for _ in range(2):
        with pytest.raises(UpstreamTimeoutError):
            await client.call(SERVER, tool_call("invoke_operation", operation_id="report"))

    assert await client.call(SERVER, tool_call("invoke_operation", operation_id="get")) == OK


async def test_connect_timeout_of_a_tool_call_counts_against_the_server() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("down", request=request)

    client = make_client(handler)
    for name in ("a", "b"):
        with pytest.raises(UpstreamTimeoutError):
            await client.call(SERVER, tool_call(name))

    assert client.breaker_states() == {"srv": "open"}


@pytest.mark.parametrize("outcome", ["success", "network", "slow"])
async def test_half_open_probes(outcome: str) -> None:
    clock, mode = Clock(), ["slow"]

    def handler(request: httpx.Request) -> httpx.Response:
        if mode[0] == "slow":
            raise httpx.ReadTimeout("slow", request=request)
        if mode[0] == "network":
            raise httpx.ConnectError("down", request=request)
        return httpx.Response(200, json=OK)

    client = make_client(handler, clock)
    for _ in range(2):
        with pytest.raises(UpstreamTimeoutError):
            await client.call(SERVER, tool_call())
        client.breaker("srv").record_failure()
    clock.now = 60.0  # both breakers are half-open now
    mode[0] = outcome

    if outcome == "success":
        assert await client.call(SERVER, tool_call()) == OK
    else:
        with pytest.raises((UpstreamTimeoutError, UpstreamNetworkError)):
            await client.call(SERVER, tool_call())
    # no probe stays reserved: after another window the tool is tried again
    clock.now = 120.0
    mode[0] = "success"
    assert await client.call(SERVER, tool_call()) == OK


async def test_open_tool_breaker_returns_the_server_probe() -> None:
    clock = Clock()
    client = make_client(read_timeout_on(b"slow"), clock)
    for _ in range(2):
        client.breaker("srv").record_failure()
    clock.now = 60.0
    tool = client._tool_breaker("srv", tool_call())
    assert tool is not None
    for _ in range(2):
        tool.record_failure()

    with pytest.raises(CircuitOpenError):
        await client.call(SERVER, tool_call())
    assert await client.call(SERVER, tool_call("fast")) == OK


async def test_total_deadline_of_a_tool_call_is_a_tool_failure() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(1)
        return httpx.Response(200, json=OK)

    client = make_client(
        handler,
        downstream_tool_timeout_s=0.01,
        downstream_connect_timeout_s=0.01,
        downstream_total_timeout_s=0.02,
    )
    for _ in range(2):
        with pytest.raises(UpstreamTimeoutError):
            await client.call(SERVER, tool_call())

    with pytest.raises(CircuitOpenError):
        await client.call(SERVER, tool_call())
    assert client.breaker_states() == {"srv": "closed"}


async def test_internal_tools_are_hidden_and_read_only_tools_are_known() -> None:
    tools = [
        {"name": "map", "_meta": {"fastmcp": {"tags": ["gateway-internal"]}}},
        {"name": "old_map", "_meta": {"_fastmcp": {"tags": ["gateway-internal"]}}},
        {"name": "get", "annotations": {"readOnlyHint": True}, "_meta": {"other": 1}},
        {"name": "post", "_meta": {"fastmcp": {"tags": ["agent"]}}},
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, json={"jsonrpc": "2.0", "id": "agg-srv", "result": {"tools": tools}}
        )

    aggregator = ToolsAggregator(ServiceRegistry([SERVER]), make_client(handler))
    view = await aggregator.aggregate()

    assert [t["name"] for t in view.tools] == ["get", "post"]
    assert aggregator.route("map") is None
    assert aggregator.is_read_only("srv", "get")
    assert not aggregator.is_read_only("srv", "post")


@pytest.mark.parametrize("servers", [1, 2])
@pytest.mark.parametrize("trusted", [True, False])
def test_read_only_hint_lowers_required_scopes_only_when_trusted(
    servers: int, trusted: bool
) -> None:
    tools = [{"name": "get", "annotations": {"readOnlyHint": True}}, {"name": "post"}]

    def handler(request: httpx.Request) -> httpx.Response:
        listing = b"tools/list" in request.content
        return reply(request, {"tools": tools} if listing else {})

    configured = [
        MCPServerConfig(
            name=name,
            url=f"http://{name}/mcp",
            scopes_read=["read"],
            scopes_write=["write"],
            trust_read_only_hints=trusted,
        )
        for name in ("one", "two")[:servers]
    ]
    settings = auth_settings()
    gateway = Gateway(
        handler,
        app_kwargs={"jwks_fetcher": ScriptedJwksFetcher()},
        auth_enabled=True,
        jwt_issuer=settings.jwt_issuer,
        jwt_audience=settings.jwt_audience,
        mcp_servers=configured,
    )
    reader = bearer(make_token(scope="read"))
    prefix = "one_" if servers == 2 else ""

    def allowed(tool: str) -> bool:
        call = rpc("tools/call", {"name": prefix + tool, "arguments": {}})
        return "result" in gateway.post(call, **reader).json()

    assert allowed("get") is trusted
    assert allowed("post") is False
