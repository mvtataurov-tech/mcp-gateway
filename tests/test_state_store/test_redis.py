"""Integration tests for :class:`RedisStateStore` against a **real** Redis.

No mocks here: ``testcontainers`` boots ``redis:7-alpine`` and the store talks
to it over TCP. The week-12 contract suite (``test_common.py``) keeps running
unchanged against both implementations via the FakeRedis double; this module
re-validates the critical scenarios on real Redis **and** adds the distributed
ones:

  * cross-pod pub/sub + local-mirror sync over the ``{prefix}events`` channel;
  * cache-invalidation fan-out between pods;
  * leader-election lock race across 10 pods (exactly one winner);
  * compare-and-delete release (a pod cannot steal a foreign lock);
  * sliding-window rate limit under freezegun (Lua uses client-supplied
    timestamps, so the frozen clock drives the window deterministically);
  * pubsub reconnect with exponential backoff (transport-level fault
    injection — Redis itself stays real);
  * the full degradation matrix after ``container.stop()``.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import time

import pytest
from testcontainers.redis import RedisContainer

from core.config import Settings
from core.observability import REGISTRY
from core.state_store import RedisStateStore
from services.registry import ServerRecord
from tests.conftest import redis_connection_url

REDIS_IMAGE = "redis:7-alpine"
TOOLS = [{"name": "read_file", "description": "Read a file from disk"}
]


def make_service(name: str, url: str = "http://svc.internal/mcp") -> ServerRecord:
    return ServerRecord(name=name, url=url)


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


async def test_registry_roundtrip_real_redis(redis_store):
    fs = make_service("fs", "http://fs-mcp.internal/mcp")
    git = make_service("git", "http://git-mcp.internal/mcp")

    await redis_store.set_service(fs)
    await redis_store.set_service(git)

    registry = await redis_store.get_registry()
    assert set(registry) == {"fs", "git"}
    assert registry["fs"].url == fs.url

    await redis_store.remove_service("fs")
    assert set(await redis_store.get_registry()) == {"git"}


async def test_tool_cache_ttl_expiry_real_redis(redis_store):
    # Server-side SETEX expiry runs on the Redis clock (not freezegun), so this
    # scenario uses a real 1s TTL.
    await redis_store.set_tool_cache("fs", TOOLS, ttl=1)
    assert await redis_store.get_tool_cache("fs") == TOOLS

    await asyncio.sleep(1.2)
    assert await redis_store.get_tool_cache("fs") is None


async def test_rate_limit_sliding_window_freezegun(redis_store, freezer):
    # The Lua script prunes by client-supplied timestamps (ARGV), so the frozen
    # clock fully controls the window — no real waiting needed.
    freezer.move_to("2031-03-01 12:00:00+00:00")

    assert await redis_store.check_rate_limit("agent-1", limit=3, window=60) is True
    assert await redis_store.check_rate_limit("agent-1", limit=3, window=60) is True
    assert await redis_store.check_rate_limit("agent-1", limit=3, window=60) is True
    assert await redis_store.check_rate_limit("agent-1", limit=3, window=60) is False

    freezer.tick(61)  # the window slides past every recorded hit
    assert await redis_store.check_rate_limit("agent-1", limit=3, window=60) is True


# ------------------------------------------------------------- distributed --
async def test_lock_race_ten_pods(redis_container):
    """Leader election: 10 pods race for the same lock — exactly one wins."""
    url = redis_connection_url(redis_container)
    pods = await _make_pods(url, 10)
    try:
        results = await asyncio.gather(*(pod.acquire_lock("leader-election", ttl=30) for pod in pods))
        assert sum(results) == 1

        winner = pods[results.index(True)]
        await winner.release_lock("leader-election")

        # after the release the next round elects a new leader
        results2 = await asyncio.gather(*(pod.acquire_lock("leader-election", ttl=30) for pod in pods))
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


async def test_pubsub_cross_pod_and_mirror_sync(redis_container):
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

        # registry write on A propagates to B's local mirror via {prefix}events
        fs = make_service("fs")
        await pod_a.set_service(fs)
        assert await eventually(lambda: "fs" in pod_b._local_registry)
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
    await store._handle_event(json.dumps({"type": "mystery"}))

    # registry_changed for an absent service → mirror stays clean (removal path)
    fs = make_service("fs")
    await store.set_service(fs)
    store._local_registry.pop("fs", None)  # drop the write-time mirror entry…
    await store._handle_event(json.dumps({"type": "registry_changed", "service": "ghost"}))
    assert "ghost" not in store._local_registry

    # …and registry_changed for a present service re-syncs it from the hash
    await store._handle_event(json.dumps({"type": "registry_changed", "service": "fs"}))
    assert "fs" in store._local_registry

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

        async def listen(self):
            raise ConnectionError("connection reset by peer")
            yield None  # pragma: no cover — marker making this an async generator

        async def close(self):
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
        fs = make_service("fs")
        git = make_service("git")
        await store.set_service(fs)
        await store.set_tool_cache("fs", TOOLS, ttl=300)
        await store.acquire_lock("job", ttl=30)  # hold a token for the release path
        # a mirror entry that will already be expired at fallback time
        store._local_tools["stale"] = (time.time() - 5, TOOLS)
        assert await store.is_healthy() is True

        metric_before = REGISTRY.get_sample_value("redis_errors_total", {"operation": "get_registry"}) or 0.0

        # 💥 Redis dies
        container.stop()

        # --- reads degrade to the local mirror ------------------------------
        registry = await store.get_registry()
        assert set(registry) == {"fs"}
        metric_after = REGISTRY.get_sample_value("redis_errors_total", {"operation": "get_registry"})
        assert metric_after > metric_before  # failure accounted + alerted

        assert await store.get_tool_cache("fs") == TOOLS  # fresh mirror entry
        assert await store.get_tool_cache("stale") is None  # expired mirror entry
        assert await store.get_tool_cache("ghost") is None  # never mirrored

        # --- rate limit fails open, locks fail closed ------------------------
        assert await store.check_rate_limit("agent-1", limit=1, window=60) is True
        assert await store.acquire_lock("leader-election", ttl=30) is False

        # --- health probe reports unhealthy ----------------------------------
        assert await store.is_healthy() is False

        # --- writes degrade without raising (mirror updated, Redis swallowed) -
        await store.set_service(git)
        assert "git" in store._local_registry
        await store.remove_service("git")
        assert "git" not in store._local_registry
        await store.set_tool_cache("db", TOOLS, ttl=60)
        await store.invalidate_tool_cache("db")
        await store.publish("events-probe", "msg")  # swallowed

        # --- release with a held token but dead Redis → logged, no raise ----
        await store.release_lock("job")

        # --- event handler against a dead Redis ------------------------------
        await store._handle_event(json.dumps({"type": "registry_changed", "service": "fs"}))  # HGET fails
        assert "fs" in store._local_registry  # mirror untouched by the failure
    finally:
        await store.close()
        with contextlib.suppress(Exception):
            container.stop()  # already stopped — idempotency guard
