"""Regression tests for the load-test findings: per-user limit, overload replies, disconnects."""

from __future__ import annotations

import asyncio
from typing import Any

import httpx
import pytest
from starlette.types import Message

from core.config import MCPServerConfig
from core.observability import OVERLOAD_REJECTIONS
from main import create_app
from services.downstream_client import (
    BulkheadExhaustedError,
    DownstreamClient,
    UpstreamNetworkError,
    UserConcurrencyError,
)
from tests.conftest import make_settings
from tests.gateway_helpers import Gateway, reply, rpc

SERVER = MCPServerConfig(name="srv", url="http://srv/mcp")
OK = {"jsonrpc": "2.0", "id": 1, "result": {}}
PING = {"jsonrpc": "2.0", "id": 1, "method": "ping"}


class Held:
    """Downstream that answers only after ``release``."""

    def __init__(self) -> None:
        self.release = asyncio.Event()
        self.started = 0

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        self.started += 1
        await self.release.wait()
        return httpx.Response(200, json=OK)

    async def wait_for(self, count: int) -> None:
        while self.started < count:
            await asyncio.sleep(0)


def held_client(held: Held, per_user: int) -> DownstreamClient:
    settings = make_settings(downstream_max_concurrency_per_user=per_user)
    return DownstreamClient(settings, httpx.MockTransport(held))


async def test_one_user_cannot_take_every_slot() -> None:
    held = Held()
    client = held_client(held, per_user=2)
    mine = [asyncio.create_task(client.call(SERVER, PING, caller="a")) for _ in range(2)]
    await held.wait_for(2)

    with pytest.raises(UserConcurrencyError):
        await client.call(SERVER, PING, caller="a")
    other = asyncio.create_task(client.call(SERVER, PING, caller="b"))
    await held.wait_for(3)
    held.release.set()

    assert await asyncio.gather(*mine, other) == [OK, OK, OK]
    assert await client.call(SERVER, PING, caller="a") == OK  # slots were returned


async def test_slot_is_returned_after_a_failure() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down", request=request)

    settings = make_settings(downstream_max_concurrency_per_user=1)
    client = DownstreamClient(settings, httpx.MockTransport(handler))
    for _ in range(3):
        with pytest.raises(UpstreamNetworkError):
            await client.call(SERVER, PING, caller="a")


@pytest.mark.parametrize(("per_user", "caller"), [(0, "a"), (1, None)])
async def test_limit_can_be_off_or_not_apply(per_user: int, caller: str | None) -> None:
    held = Held()
    client = held_client(held, per_user)
    calls = [asyncio.create_task(client.call(SERVER, PING, caller=caller)) for _ in range(3)]
    await held.wait_for(3)
    held.release.set()

    assert len(await asyncio.gather(*calls)) == 3


@pytest.mark.parametrize(
    ("error", "reason"),
    [(BulkheadExhaustedError, "server_limit"), (UserConcurrencyError, "user_limit")],
)
def test_overload_reply_tells_the_client_to_retry(
    error: type[BulkheadExhaustedError], reason: str
) -> None:
    gateway = Gateway(lambda request: reply(request, {}))

    async def overloaded(*args: Any, **kwargs: Any) -> dict[str, Any]:
        raise error("busy", target_server="fs", url="http://fs/mcp")

    gateway.downstream.call = overloaded  # type: ignore[method-assign]
    counter = OVERLOAD_REJECTIONS.labels(server="fs", reason=reason)
    before = counter._value.get()

    response = gateway.post(rpc("tools/call", {"name": "x"}), x_mcp_server="fs")

    assert response.status_code == 200
    assert response.headers["retry-after"] == "1"
    assert response.json()["error"] == {
        "code": -32000,
        "message": "busy",
        "data": {"retryable": True, "retry_after_s": 1},
    }
    assert counter._value.get() == before + 1
    gateway.close()


async def test_disconnect_while_sending_the_body_is_not_an_error() -> None:
    app = create_app(make_settings())
    incoming: list[Message] = [
        {"type": "http.request", "body": b"{", "more_body": True},
        {"type": "http.disconnect"},
    ]
    sent: list[Message] = []

    async def receive() -> Message:
        return incoming.pop(0)

    async def send(message: Message) -> None:
        sent.append(message)

    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/mcp",
        "raw_path": b"/mcp",
        "query_string": b"",
        "root_path": "",
        "headers": [(b"content-type", b"application/json")],
        "client": ("127.0.0.1", 1),
        "server": ("127.0.0.1", 80),
    }
    await app(scope, receive, send)

    assert sent[0]["status"] == 400
