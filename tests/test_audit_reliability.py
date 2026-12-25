"""Audit items about reliability and performance of downstream and IdP calls."""

from __future__ import annotations

import asyncio
import contextlib
import json
import time

import httpx
import pytest

from core.auth import AuthError, JwksCache
from core.config import MCPServerConfig
from core.readiness import ReadinessMonitor
from core.resilience import CircuitState
from services.aggregator import ToolsAggregator
from services.downstream_client import (
    CircuitOpenError,
    UpstreamBadResponseError,
    UpstreamNetworkError,
    UpstreamTimeoutError,
)
from services.registry import ServerRecord, ServiceRegistry
from services.tool_cache import ToolRegistryCache
from tests.conftest import FS_SERVER, GIT_SERVER, make_client, make_settings
from tests.gateway_helpers import Gateway, reply, rpc, tools_reply
from tests.test_auth import JWKS_URL, jwks_document


# ---------------------------------------------------------- JWKS (IdP down) --
class FlakyIdp:
    def __init__(self) -> None:
        self.calls = 0
        self.failure: Exception | None = None
        self.document: object = jwks_document()

    async def __call__(self):
        self.calls += 1
        await asyncio.sleep(0)
        if self.failure:
            raise self.failure
        return self.document


def jwks(idp: FlakyIdp, now: list[float], **kwargs) -> JwksCache:
    return JwksCache(JWKS_URL, ttl_s=300, fetcher=idp, time_func=lambda: now[0], **kwargs)


async def test_known_keys_survive_an_idp_outage_until_max_stale():
    idp, now = FlakyIdp(), [0.0]
    cache = jwks(idp, now, max_stale_s=600)
    await cache.get_signing_key("key-1")
    idp.failure = httpx.ConnectError("down")

    now[0] = 301
    assert (await cache.get_signing_key("key-1")).key_id == "key-1"
    now[0] = 899
    assert (await cache.get_signing_key("key-1")).key_id == "key-1"
    now[0] = 901
    with pytest.raises(AuthError, match="too old"):
        await cache.get_signing_key("key-1")


async def test_random_kids_do_not_hammer_the_idp():
    idp, now = FlakyIdp(), [0.0]
    cache = jwks(idp, now)
    await cache.get_signing_key("key-1")

    for i in range(100):
        with pytest.raises(AuthError):
            await cache.get_signing_key(f"random-{i}")
    assert idp.calls == 1

    now[0] = 31
    results = await asyncio.gather(
        *(cache.get_signing_key("nope") for _ in range(50)), return_exceptions=True
    )
    assert all(isinstance(r, AuthError) for r in results)
    assert idp.calls == 2  # single-flight


async def test_failures_back_off():
    idp, now = FlakyIdp(), [0.0]
    idp.failure = httpx.ConnectError("down")
    cache = jwks(idp, now)
    for second in range(0, 600):
        now[0] = second
        with contextlib.suppress(AuthError):
            await cache.get_signing_key("key-1")

    assert idp.calls <= 6  # 0, 30, 90, 210, 450


@pytest.mark.parametrize("document", [{"keys": []}, {"keys": [{"kty": "bad"}]}, {"keys": 1}, 7])
async def test_bad_documents_are_auth_errors(document):
    idp = FlakyIdp()
    idp.document = document

    with pytest.raises(AuthError):
        await jwks(idp, [0.0]).refresh(force=True)


async def test_refresh_without_url_and_when_fresh():
    with pytest.raises(AuthError, match="no jwks url"):
        await JwksCache(None).refresh(force=True)
    idp = FlakyIdp()
    cache = jwks(idp, [0.0])
    assert cache.age_s() == 0.0
    assert await cache.refresh() == 1
    assert await cache.refresh() == 1
    assert idp.calls == 1


# ----------------------------------------------------------- circuit breaker --
@pytest.mark.parametrize("status", [400, 401, 403, 404, 422, 429])
async def test_client_errors_do_not_open_the_breaker(status):
    client = make_client(lambda request: httpx.Response(status))

    for _ in range(20):
        with pytest.raises(UpstreamBadResponseError):
            await client.call(FS_SERVER, rpc("ping"))

    assert client.breaker("fs").state is CircuitState.CLOSED


@pytest.mark.parametrize("status", [408, 500, 503])
async def test_server_errors_open_the_breaker(status):
    client = make_client(lambda request: httpx.Response(status))

    for _ in range(client.breaker("fs").failure_threshold):
        with pytest.raises(UpstreamBadResponseError):
            await client.call(FS_SERVER, rpc("tools/call"))

    assert client.breaker("fs").state is CircuitState.OPEN


async def test_half_open_admits_exactly_one_probe():
    now = [0.0]
    mode = {"status": 500}
    gate = asyncio.Event()

    async def handler(request: httpx.Request) -> httpx.Response:
        if mode["status"] != 200:
            return httpx.Response(mode["status"])
        await gate.wait()
        return reply(request, {})

    client = make_client(handler, time_func=lambda: now[0])
    for _ in range(client.breaker("fs").failure_threshold):
        with pytest.raises(UpstreamBadResponseError):
            await client.call(FS_SERVER, rpc("tools/call"))
    mode["status"], now[0] = 200, 100.0

    calls = [asyncio.create_task(client.call(FS_SERVER, rpc("tools/call"))) for _ in range(10)]
    await asyncio.sleep(0.05)
    gate.set()
    results = await asyncio.gather(*calls, return_exceptions=True)

    assert sum(isinstance(r, CircuitOpenError) for r in results) == 9
    assert client.breaker("fs").state is CircuitState.CLOSED


@pytest.mark.parametrize("outcome", ["cancel", "throttled"])
async def test_unjudged_probe_is_released(outcome):
    now = [0.0]
    mode = {"value": "fail"}

    async def handler(request: httpx.Request) -> httpx.Response:
        if mode["value"] == "cancel":
            await asyncio.sleep(10)
        return httpx.Response(429 if mode["value"] == "throttled" else 500)

    client = make_client(handler, time_func=lambda: now[0])
    for _ in range(client.breaker("fs").failure_threshold):
        with pytest.raises(UpstreamBadResponseError):
            await client.call(FS_SERVER, rpc("tools/call"))
    mode["value"], now[0] = outcome, 100.0

    task = asyncio.create_task(client.call(FS_SERVER, rpc("tools/call")))
    await asyncio.sleep(0.05)
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError, UpstreamBadResponseError):
        await task

    assert client.breaker("fs").allow_request()  # the slot is free for the next probe


# -------------------------------------------------- deadlines, size, bulkhead --
def settings(**overrides):
    return make_settings(**overrides)


class Endless(httpx.AsyncByteStream):
    def __init__(self, chunk: bytes, pause: float) -> None:
        self.chunk, self.pause = chunk, pause

    async def __aiter__(self):
        while True:
            yield self.chunk
            await asyncio.sleep(self.pause)


@pytest.mark.parametrize("content_type", ["text/event-stream", "application/json"])
async def test_endless_keepalive_hits_the_total_deadline(content_type):
    client = make_client(
        lambda request: httpx.Response(
            200, headers={"content-type": content_type}, stream=Endless(b": ping\n\n", 0.02)
        ),
        settings(downstream_total_timeout_s=0.2),
    )
    started = time.monotonic()

    with pytest.raises(UpstreamTimeoutError):
        await client.call(FS_SERVER, rpc("ping"))

    assert time.monotonic() - started < 2
    assert not client.bulkhead("fs").is_full()


@pytest.mark.parametrize("content_type", ["text/event-stream", "application/json"])
async def test_huge_response_is_cut_off(content_type):
    client = make_client(
        lambda request: httpx.Response(
            200, headers={"content-type": content_type}, stream=Endless(b"x" * 1024, 0)
        ),
        settings(downstream_max_response_bytes=10_000),
    )

    with pytest.raises(UpstreamBadResponseError, match="too large"):
        await client.call(FS_SERVER, rpc("ping"))


async def test_deadline_bounds_retries():
    calls = []
    client = make_client(
        lambda request: calls.append(1) or httpx.Response(503),
        settings(downstream_total_timeout_s=0.5, retry_base_delay_s=5, retry_max_delay_s=5),
    )

    with pytest.raises(UpstreamBadResponseError):
        await client.call(FS_SERVER, rpc("tools/list"), allow_retry=True)

    assert len(calls) == 1


async def test_backoff_does_not_hold_the_bulkhead():
    occupied: list[bool] = []

    async def sleep(delay: float) -> None:
        occupied.append(client.bulkhead("fs").is_full())

    client = make_client(
        lambda request: httpx.Response(503),
        settings(downstream_max_concurrency_per_server=1),
        sleep=sleep,
    )

    with pytest.raises(UpstreamBadResponseError):
        await client.call(FS_SERVER, rpc("tools/list"), allow_retry=True)

    assert occupied and not any(occupied)


@pytest.mark.parametrize(
    ("raised", "expected"),
    [
        (httpx.RemoteProtocolError("cut"), UpstreamNetworkError),
        (httpx.ProxyError("proxy"), UpstreamNetworkError),
        (httpx.DecodingError("gzip"), UpstreamBadResponseError),
    ],
)
async def test_every_transport_failure_is_typed(raised, expected):
    def handler(request: httpx.Request) -> httpx.Response:
        raise raised

    with pytest.raises(expected):
        await make_client(handler).call(FS_SERVER, rpc("ping"))


async def test_chunked_response_cut_by_a_real_server():
    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await reader.read(65536)
        writer.write(
            b"HTTP/1.1 200 OK\r\ncontent-type: application/json\r\n"
            b'transfer-encoding: chunked\r\n\r\n10\r\n{"jsonrpc":"2.0"\r\n'
        )
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    gateway = Gateway(
        lambda request: httpx.Response(500),
        mcp_servers=[MCPServerConfig(name="fs", url=f"http://127.0.0.1:{port}/mcp")],
    )
    from services.downstream_client import DownstreamClient

    client = DownstreamClient(gateway.settings)
    try:
        with pytest.raises(UpstreamNetworkError):
            await client.call(gateway.app.state.registry.get("fs"), rpc("ping"))
    finally:
        await client.aclose()
        server.close()


# ---------------------------------------------------------------- readiness --
async def test_hung_server_does_not_delay_readiness():
    async def probe(server: ServerRecord) -> bool:
        if server.name == "git":
            await asyncio.sleep(30)
        if server.name == "db":
            raise RuntimeError("boom")
        return True

    monitor = ReadinessMonitor(probe, ttl_s=60, wait_s=0.1)
    servers = [ServerRecord(name=n, url="http://x/mcp") for n in ("fs", "git", "db")]
    started = time.monotonic()

    assert await monitor.healthy(servers) == ["fs"]
    assert await monitor.healthy(servers) == ["fs"]  # no second probe of the hung one
    assert time.monotonic() - started < 0.5
    await monitor.aclose()


@pytest.mark.parametrize(("status", "ready"), [(200, 200), (400, 200), (401, 503), (500, 503)])
def test_readyz_reflects_the_probe(status, ready):
    def handler(request: httpx.Request) -> httpx.Response:
        if status == 200:
            return tools_reply(request, "x")
        return httpx.Response(status)

    gateway = Gateway(handler)

    assert gateway.client.get("/readyz").status_code == ready
    assert gateway.downstream.breaker_states().get("fs") != "open"


# ------------------------------------------------------------- tools/list --
async def test_parallel_listings_share_one_fan_out():
    calls: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.host)
        await asyncio.sleep(0.05)
        return tools_reply(request, "read")

    registry = ServiceRegistry.from_settings(make_settings())
    cache = ToolRegistryCache(registry, ToolsAggregator(registry, make_client(handler)))

    await asyncio.gather(*(cache.get() for _ in range(100)))

    assert len(calls) == 2  # one per server


async def test_refresh_started_before_invalidation_is_discarded():
    gate = asyncio.Event()
    version = {"name": "old"}

    async def handler(request: httpx.Request) -> httpx.Response:
        name = version["name"]
        await gate.wait()
        return tools_reply(request, name)

    registry = ServiceRegistry.from_settings(make_settings(mcp_servers=[FS_SERVER]))
    cache = ToolRegistryCache(registry, ToolsAggregator(registry, make_client(handler)))
    stale = asyncio.create_task(cache.get())
    await asyncio.sleep(0.02)
    cache.invalidate()
    version["name"] = "new"
    fresh = asyncio.create_task(cache.get())
    await asyncio.sleep(0.02)
    gate.set()
    await asyncio.gather(stale, fresh)

    assert [t["name"] for t in (await cache.get()).tools] == ["new"]
    await cache.aclose()


async def test_total_outage_keeps_the_last_good_list():
    state = {"down": False}
    now = [0.0]

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500) if state["down"] else tools_reply(request, "read")

    registry = ServiceRegistry.from_settings(make_settings(mcp_servers=[FS_SERVER, GIT_SERVER]))
    aggregator = ToolsAggregator(
        registry, make_client(handler), stale_max_age_s=60, time_func=lambda: now[0]
    )
    names = [t["name"] for t in (await aggregator.aggregate()).tools]
    state["down"] = True

    assert [t["name"] for t in (await aggregator.aggregate()).tools] == names
    now[0] = 61
    assert (await aggregator.aggregate()).tools == []


async def test_jsonrpc_id_of_aggregation_is_checked():
    body = json.dumps({"jsonrpc": "2.0", "id": "other", "result": {"tools": []}})
    registry = ServiceRegistry.from_settings(make_settings(mcp_servers=[FS_SERVER]))
    aggregator = ToolsAggregator(
        registry,
        make_client(
            lambda request: httpx.Response(
                200, content=body, headers={"content-type": "application/json"}
            )
        ),
    )

    assert (await aggregator.aggregate()).servers_failed


# -------------------------------------------------------------- edge branches --
async def test_stale_but_throttled_refresh_serves_the_cached_key():
    idp, now = FlakyIdp(), [0.0]
    cache = JwksCache(JWKS_URL, ttl_s=10, fetcher=idp, time_func=lambda: now[0])
    await cache.get_signing_key("key-1")
    now[0] = 11

    await cache.get_signing_key("key-1")

    assert idp.calls == 1 and cache.key_count == 1


async def test_jwks_without_key_ids_is_refused():
    idp = FlakyIdp()
    key = {k: v for k, v in jwks_document()["keys"][0].items() if k != "kid"}
    idp.document = {"keys": [key]}

    with pytest.raises(AuthError, match="empty jwks"):
        await jwks(idp, [0.0]).refresh(force=True)


async def test_interrupted_sse_before_the_response_is_a_bad_response():
    class Cut(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b"data: {"
            raise httpx.ReadError("cut")

    client = make_client(
        lambda request: httpx.Response(
            200, headers={"content-type": "text/event-stream"}, stream=Cut()
        )
    )

    with pytest.raises(UpstreamBadResponseError, match="incomplete SSE"):
        await client.call(FS_SERVER, rpc("ping"))


async def test_readiness_with_fresh_results_does_not_probe_again():
    calls: list[str] = []

    async def probe(server: ServerRecord) -> bool:
        calls.append(server.name)
        return True

    monitor = ReadinessMonitor(probe, ttl_s=60)
    servers = [ServerRecord(name="fs", url="http://x/mcp")]

    assert await monitor.healthy(servers) == await monitor.healthy(servers) == ["fs"]
    assert calls == ["fs"]


def test_view_and_registry_ignore_unknown_names():
    registry = ServiceRegistry.from_settings(make_settings())
    aggregator = ToolsAggregator(registry, make_client(lambda request: httpx.Response(500)))

    assert aggregator.publish_view({}, ["fs"], {}).tools == []
    registry.mark_success("ghost", [])
    assert registry.mark_failure("ghost") == 0


def test_breaker_exposes_its_limits():
    breaker = make_client(lambda request: httpx.Response(500)).breaker("fs")

    assert breaker.failure_threshold > 0 and breaker.recovery_timeout_s > 0


def test_listing_and_calling_through_the_tool_cache():
    def handler(request: httpx.Request) -> httpx.Response:
        if json.loads(request.content)["method"] == "tools/list":
            return tools_reply(request, "read")
        return reply(request, {"host": request.url.host})

    gateway = Gateway(handler)
    gateway.app.state.tool_cache = ToolRegistryCache(
        gateway.app.state.registry, gateway.app.state.aggregator
    )

    response = gateway.post(rpc("tools/call", {"name": "git_read"}))

    assert response.json()["result"] == {"host": "git-mcp.internal"}


async def test_waiter_reuses_the_fetch_that_finished_meanwhile():
    idp, now = FlakyIdp(), [0.0]
    cache = jwks(idp, now)
    await cache._lock.acquire()
    waiter = asyncio.create_task(cache.get_signing_key("key-1"))
    await asyncio.sleep(0)
    await cache._load()  # someone else fetched while the waiter queued
    cache._lock.release()

    assert (await waiter).key_id == "key-1" and idp.calls == 1
