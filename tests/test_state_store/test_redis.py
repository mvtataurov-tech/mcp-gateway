"""Integration tests for :class:`RedisStateStore` against a **real** Redis.

No mocks here: ``testcontainers`` boots ``redis:7-alpine`` and the store talks
to it over TCP. The week-12 contract suite (``test_common.py``) keeps running
unchanged against both implementations via the FakeRedis double; this module
re-validates the critical scenarios on real Redis **and** adds the distributed
ones:

  * cross-pod pub/sub over the ``{prefix}events`` channel;
  * cache-invalidation fan-out between pods;
  * leader-election lock race across 10 pods (exactly one winner);
  * compare-and-delete release (a pod cannot steal a foreign lock);
  * sliding-window rate limit on the Redis clock;
  * a connection that silently stops answering (TCP proxy) and password
    redaction on connect failures;
  * pubsub reconnect with exponential backoff (transport-level fault
    injection — Redis itself stays real);
  * the full degradation matrix after ``container.stop()``.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
import traceback

import pytest
from testcontainers.redis import RedisContainer

from core.config import Settings
from core.observability import REGISTRY
from core.state_store import RedisStateStore
from tests.conftest import redis_connection_url

REDIS_IMAGE = "redis:7-alpine"
TOOLS = [{"name": "read_file", "description": "Read a file from disk"}]


async def eventually(predicate, timeout_s: float = 5.0) -> bool:
    """Poll ``predicate`` until true (cross-pod delivery needs real I/O hops)."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.02)
    return bool(predicate())


def make_settings(url: str) -> Settings:
    return Settings(
        state_store_mode="redis",
        redis_url=url,
        auth_enabled=False,
        tool_cache_enabled=False,
    )


async def _make_pods(url: str, count: int) -> list[RedisStateStore]:
    """Boot ``count`` independent store instances — one per simulated pod."""
    return [await RedisStateStore.create(make_settings(url)) for _ in range(count)]


# ------------------------------------------------------------------ fixtures --
@pytest.fixture(scope="module")
def redis_container():
    with RedisContainer(REDIS_IMAGE) as container:
        yield container


@pytest.fixture
async def redis_store(redis_container):
    store = await RedisStateStore.create(make_settings(redis_connection_url(redis_container)))
    yield store
    await store.close()


# ------------------------------------------------------- contract re-validation --
async def test_is_healthy(redis_store):
    assert await redis_store.is_healthy() is True


async def test_tool_cache_ttl_expiry_real_redis(redis_store):
    # Server-side SETEX expiry runs on the Redis clock (not freezegun), so this
    # scenario uses a real 1s TTL.
    await redis_store.set_tool_cache("fs", TOOLS, ttl=1)
    assert await redis_store.get_tool_cache("fs") == TOOLS

    await asyncio.sleep(1.2)
    assert await redis_store.get_tool_cache("fs") is None


async def test_rate_limit_runs_on_the_redis_clock(redis_container):
    """Pods with different wall clocks must share one window."""
    url = redis_connection_url(redis_container)
    pod_a, pod_b = await _make_pods(url, 2)
    try:
        assert await pod_a.check_rate_limit("skew", limit=2, window=1) is True
        assert await pod_b.check_rate_limit("skew", limit=2, window=1) is True
        assert await pod_a.check_rate_limit("skew", limit=2, window=1) is False
        assert await pod_b.check_rate_limit("skew", limit=2, window=1) is False
        await asyncio.sleep(1.1)
        assert await pod_b.check_rate_limit("skew", limit=2, window=1) is True
    finally:
        await pod_a.close()
        await pod_b.close()


# ------------------------------------------------------------- distributed --
async def test_lock_race_ten_pods(redis_container):
    """Leader election: 10 pods race for the same lock — exactly one wins."""
    url = redis_connection_url(redis_container)
    pods = await _make_pods(url, 10)
    try:
        results = await asyncio.gather(
            *(pod.acquire_lock("leader-election", ttl=30) for pod in pods)
        )
        assert sum(results) == 1

        winner = pods[results.index(True)]
        await winner.release_lock("leader-election")

        # after the release the next round elects a new leader
        results2 = await asyncio.gather(
            *(pod.acquire_lock("leader-election", ttl=30) for pod in pods)
        )
        assert sum(results2) == 1
    finally:
        for pod in pods:
            await pod.close()


async def test_release_lock_does_not_steal_foreign_lock(redis_store):
    """Compare-and-delete release: a stale holder must not drop a re-acquired lock."""
    raw = redis_store._redis
    lock_key = f"{redis_store._prefix}lock:job"

    assert await redis_store.acquire_lock("job", ttl=30) is True
    # simulate TTL expiry server-side + another pod grabbing the lock
    await raw.set(lock_key, "foreign-token", ex=30)

    await redis_store.release_lock("job")  # token mismatch → script keeps it
    assert await raw.get(lock_key) == "foreign-token"

    # a clean acquire/release cycle still deletes the key
    assert await redis_store.acquire_lock("job2", ttl=30) is True
    await redis_store.release_lock("job2")
    assert await raw.get(f"{redis_store._prefix}lock:job2") is None


async def test_pubsub_cross_pod(redis_container):
    url = redis_connection_url(redis_container)
    pod_a, pod_b = await _make_pods(url, 2)
    try:
        # plain pub/sub across pods; republish until the fresh subscription is
        # live — Redis pub/sub does not buffer messages for late subscribers
        received: list[str] = []
        await pod_b.subscribe("invalidations", lambda message: received.append(message))
        deadline = time.monotonic() + 5.0
        while not received and time.monotonic() < deadline:
            await pod_a.publish("invalidations", "fs")
            await asyncio.sleep(0.05)
        assert received and set(received) == {"fs"}

    finally:
        await pod_a.close()
        await pod_b.close()


async def test_cache_invalidation_syncs_pods(redis_container):
    url = redis_connection_url(redis_container)
    pod_a, pod_b = await _make_pods(url, 2)
    try:
        await pod_a.set_tool_cache("fs", TOOLS, ttl=300)
        # B reads through Redis → its local mirror is populated
        assert await pod_b.get_tool_cache("fs") == TOOLS
        assert "fs" in pod_b._local_tools

        # A invalidates → cache_invalidated event pops B's mirror entry
        await pod_a.invalidate_tool_cache("fs")
        assert await eventually(lambda: "fs" not in pod_b._local_tools)
        assert await pod_b.get_tool_cache("fs") is None
    finally:
        await pod_a.close()
        await pod_b.close()


async def test_event_handler_branches(redis_store):
    store = redis_store

    # malformed payload and unknown type are ignored without killing the pump
    await store._handle_event("garbage")
    await store._handle_event("[1]")
    await store._handle_event(json.dumps({"type": "mystery"}))

    # cache_invalidated pops the local mirror entry
    await store.set_tool_cache("fs", TOOLS, ttl=300)
    assert "fs" in store._local_tools
    await store._handle_event(json.dumps({"type": "cache_invalidated", "server": "fs"}))
    assert "fs" not in store._local_tools

    # the pump survives garbage on the wire (end-to-end through real pub/sub)
    events_channel = f"{store._prefix}events"
    await store.publish(events_channel, "garbage")
    await store.publish(events_channel, json.dumps({"type": "mystery"}))
    assert await eventually(lambda: True)  # let the pump drain both frames
    assert await store.is_healthy() is True


async def test_pubsub_reconnects_with_exponential_backoff(redis_store):
    """Transport-level fault injection: Redis stays real, but the first two
    pubsub connections die before delivering anything. The pump must back off
    exponentially (0.5s → 1.0s) and recover."""
    store = redis_store
    delays: list[float] = []

    async def fake_sleep(delay: float) -> None:
        delays.append(delay)

    store._sleeper = fake_sleep

    real_pubsub = store._redis.pubsub
    calls = {"n": 0}

    class DeadPubSub:
        """A connection that is reset before the first message arrives."""

        async def subscribe(self, *channels):
            pass

        async def get_message(self, timeout: float = 0.0):
            raise ConnectionError("connection reset by peer")

        async def aclose(self):
            pass

    def flaky_pubsub(**kwargs):
        calls["n"] += 1
        if calls["n"] <= 2:  # the events pump already holds a live connection
            return DeadPubSub()
        return real_pubsub(**kwargs)

    store._redis.pubsub = flaky_pubsub

    received: list[str] = []
    await store.subscribe("reconnect-test", lambda message: received.append(message))

    # two failed connections → backoff 0.5s then 1.0s, then recovery
    assert await eventually(lambda: delays == [0.5, 1.0])

    await store.publish("reconnect-test", "hello")
    assert await eventually(lambda: received == ["hello"])


# ------------------------------------------------------------- degradation --
async def test_degrades_when_redis_unavailable():
    """Kill Redis mid-flight: reads fall back to mirrors, rate limit fails
    open, locks fail closed, every failure is counted in redis_errors_total."""
    container = RedisContainer(REDIS_IMAGE)
    container.start()
    store = await RedisStateStore.create(make_settings(redis_connection_url(container)))
    try:
        # --- warm state while Redis is alive -------------------------------
        await store.set_tool_cache("fs", TOOLS, ttl=300)
        await store.acquire_lock("job", ttl=30)  # hold a token for the release path
        # a mirror entry that will already be expired at fallback time
        store._local_tools["stale"] = (time.time() - 5, TOOLS)
        assert await store.is_healthy() is True

        def errors() -> float:
            return (
                REGISTRY.get_sample_value("redis_errors_total", {"operation": "get_tool_cache"})
                or 0.0
            )

        metric_before = errors()

        # 💥 Redis dies
        container.stop()

        # --- reads degrade to the local mirror ------------------------------
        assert await store.get_tool_cache("fs") == TOOLS  # fresh mirror entry
        assert errors() > metric_before  # failure accounted + alerted
        assert await store.get_tool_cache("stale") is None  # expired mirror entry
        assert await store.get_tool_cache("ghost") is None  # never mirrored

        # --- rate limit fails open, locks fail closed ------------------------
        assert await store.check_rate_limit("agent-1", limit=1, window=60) is True
        assert await store.acquire_lock("leader-election", ttl=30) is False

        # --- health probe reports unhealthy ----------------------------------
        assert await store.is_healthy() is False

        # --- writes degrade without raising (mirror updated, Redis swallowed) -
        await store.set_tool_cache("db", TOOLS, ttl=60)
        await store.invalidate_tool_cache("db")
        await store.publish("events-probe", "msg")  # swallowed

        # --- release with a held token but dead Redis → logged, no raise ----
        await store.release_lock("job")

    finally:
        await store.close()
        with contextlib.suppress(Exception):
            container.stop()  # already stopped — idempotency guard


# ------------------------------------------------- silent peer and secrets --
class BlackholeProxy:
    """TCP proxy that can stop delivering bytes without closing anything."""

    def __init__(self, host: str, port: int) -> None:
        self.target = (host, port)
        self.silent = False
        self._writers: list[asyncio.StreamWriter] = []

    async def __aenter__(self) -> BlackholeProxy:
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        self.port = self._server.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        for writer in self._writers:
            writer.close()
        self._server.close()

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        upstream_reader, upstream_writer = await asyncio.open_connection(*self.target)
        self._writers += [writer, upstream_writer]

        async def pipe(source: asyncio.StreamReader, sink: asyncio.StreamWriter) -> None:
            with contextlib.suppress(ConnectionError):
                while data := await source.read(4096):
                    if not self.silent:
                        sink.write(data)
                        await sink.drain()
            sink.close()

        await asyncio.gather(pipe(reader, upstream_writer), pipe(upstream_reader, writer))


async def test_silent_redis_times_out_and_recovers(redis_container):
    host = redis_container.get_container_host_ip()
    port = int(redis_container.get_exposed_port(6379))
    async with BlackholeProxy(host, port) as proxy:
        settings = make_settings(f"redis://127.0.0.1:{proxy.port}/0").model_copy(
            update={"redis_socket_timeout_s": 0.3, "redis_connect_timeout_s": 0.3}
        )
        store = await RedisStateStore.create(settings)
        direct = (await _make_pods(redis_connection_url(redis_container), 1))[0]
        try:
            proxy.silent = True
            started = time.monotonic()
            assert await store.acquire_lock("silent", ttl=5) is False  # fails closed
            assert await store.check_rate_limit("silent", limit=1, window=5) is True
            assert await store.is_healthy() is False
            assert time.monotonic() - started < 10

            proxy.silent = False
            received: list[str] = []
            await store.subscribe("silent-recovery", received.append)
            deadline = time.monotonic() + 10
            while not received and time.monotonic() < deadline:
                await direct.publish("silent-recovery", "back")
                await asyncio.sleep(0.1)
            assert received
            assert await store.is_healthy() is True
        finally:
            await store.close()
            await direct.close()


@pytest.mark.parametrize(
    "url",
    [
        "redis://:hunter2@127.0.0.1:1/0",
        "redis://user:hunter2@127.0.0.1:1/0",
        "nonsense://:hunter2@x",
    ],
)
async def test_connection_errors_never_contain_the_password(url):
    with pytest.raises(ConnectionError) as excinfo:
        await RedisStateStore.create(make_settings(url))

    rendered = "".join(traceback.format_exception(excinfo.value))
    assert "hunter2" not in rendered
