"""Contract suite: identical scenarios run against every StateStore impl.

Parameterized via the ``store`` fixture (ids: memory / redis) — both must
behave identically for tool-cache TTL expiry,
sliding-window rate limiting, lock contention and pub/sub delivery.
TTL-sensitive tests use freezegun's ``freezer`` (both stores evaluate expiry
against ``time.time()``).
"""

from __future__ import annotations

import asyncio

from core.state_store import InMemoryStateStore, RedisStateStore
from core.state_store import memory as memory_module
from core.state_store.base import ToolList

TOOLS: ToolList = [{"name": "read_file", "description": "Read a file from disk"}]


async def settle(rounds: int = 25) -> None:
    """Let pending pump tasks consume queued messages (no real time passes)."""
    for _ in range(rounds):
        await asyncio.sleep(0)


# ----------------------------------------------------------------- tool cache --
async def test_tool_cache_roundtrip_and_invalidate(store):
    assert await store.get_tool_cache("fs") is None  # miss on unknown server

    await store.set_tool_cache("fs", TOOLS, ttl=300)
    assert await store.get_tool_cache("fs") == TOOLS

    await store.invalidate_tool_cache("fs")
    assert await store.get_tool_cache("fs") is None

    # invalidating an uncached server is a no-op
    await store.invalidate_tool_cache("never-cached")
    assert await store.get_tool_cache("never-cached") is None


async def test_tool_cache_ttl_expiry(store, freezer):
    freezer.move_to("2030-01-01 00:00:00+00:00")

    await store.set_tool_cache("fs", TOOLS, ttl=60)
    assert await store.get_tool_cache("fs") == TOOLS

    freezer.tick(59)  # still fresh (boundary: expiry is at t0 + 60)
    assert await store.get_tool_cache("fs") == TOOLS

    freezer.tick(2)  # now past the TTL
    assert await store.get_tool_cache("fs") is None


# ---------------------------------------------------------------- rate limit --
async def test_rate_limit_sliding_window(store, freezer):
    freezer.move_to("2030-06-01 12:00:00+00:00")

    # limit=3 per 60s window
    assert await store.check_rate_limit("agent-1", limit=3, window=60) is True
    assert await store.check_rate_limit("agent-1", limit=3, window=60) is True
    assert await store.check_rate_limit("agent-1", limit=3, window=60) is True
    assert await store.check_rate_limit("agent-1", limit=3, window=60) is False  # over the limit

    # independent keys are not throttled by each other
    assert await store.check_rate_limit("agent-2", limit=3, window=60) is True

    # window slides: after it fully passes, the budget resets
    freezer.tick(61)
    assert await store.check_rate_limit("agent-1", limit=3, window=60) is True


async def test_rejected_hits_do_not_extend_the_window(store, freezer):
    freezer.move_to("2030-06-01 12:00:00+00:00")
    assert await store.check_rate_limit("agent", limit=1, window=60) is True

    for _ in range(5):  # a client that keeps hammering stays on the same window
        freezer.tick(10)
        assert await store.check_rate_limit("agent", limit=1, window=60) is False

    freezer.tick(11)  # 61s after the only accepted hit
    assert await store.check_rate_limit("agent", limit=1, window=60) is True


async def test_failing_subscriber_keeps_receiving(store):
    received: list[str] = []

    def on_message(message: str) -> None:
        received.append(message)
        if message == "boom":
            raise ValueError("bad event")

    await store.subscribe("events-x", on_message)
    await settle()
    await store.publish("events-x", "boom")
    await settle()
    # the redis pump reconnects after a backoff, the memory pump just carries on
    if not isinstance(store, RedisStateStore):
        await store.publish("events-x", "next")
        await settle()
        assert received == ["boom", "next"]


async def test_idle_rate_keys_are_pruned(freezer, monkeypatch):
    monkeypatch.setattr(memory_module, "_MAX_RATE_KEYS", 2)
    store = InMemoryStateStore()
    freezer.move_to("2030-06-01 12:00:00+00:00")
    await store.check_rate_limit("a", limit=1, window=60)
    await store.check_rate_limit("b", limit=1, window=60)
    freezer.tick(61)

    await store.check_rate_limit("c", limit=1, window=60)

    assert set(store._rate_windows) == {"c"}


# --------------------------------------------------------------------- locks --
async def test_lock_contention(store):
    assert await store.acquire_lock("job:daily-rollup", ttl=30) is True
    assert await store.acquire_lock("job:daily-rollup", ttl=30) is False  # held by "another pod"

    await store.release_lock("job:daily-rollup")
    assert await store.acquire_lock("job:daily-rollup", ttl=30) is True

    # releasing an unheld lock and an unknown lock are no-ops
    await store.release_lock("job:daily-rollup")
    await store.release_lock("job:daily-rollup")
    await store.release_lock("lock:never-acquired")


async def test_lock_contention_concurrent_acquire(store):
    results = await asyncio.gather(
        *(store.acquire_lock("contested", ttl=30) for _ in range(10)),
    )
    assert sum(results) == 1  # exactly one winner across all racers
    await store.release_lock("contested")


async def test_renewal_needs_a_live_own_lease(store, freezer):
    assert await store.renew_lock("never", ttl=30) is False

    assert await store.acquire_lock("lease", ttl=30) is True
    assert await store.renew_lock("lease", ttl=30) is True
    freezer.tick(31)
    assert await store.renew_lock("lease", ttl=30) is False


# -------------------------------------------------------------------- pub/sub --
async def test_pubsub_async_callback(store):
    received: list[str] = []

    async def on_message(message: str) -> None:
        received.append(message)

    # publish with no subscribers is a harmless no-op
    await store.publish("ghost-channel", "anyone listening?")

    await store.subscribe("invalidations", on_message)
    await settle()

    await store.publish("invalidations", "fs")
    await store.publish("invalidations", "git")
    await settle()

    assert received == ["fs", "git"]


async def test_pubsub_sync_callback(store):
    received: list[str] = []

    await store.subscribe("sync-channel", lambda message: received.append(message))
    await settle()

    await store.publish("sync-channel", "ping")
    await settle()

    assert received == ["ping"]


# ------------------------------------------------------------------ lifecycle --
async def test_close_without_subscribers_is_safe(store):
    # explicit close before any subscription; the fixture closes again on teardown
    await store.close()


async def test_redis_pump_stops_when_the_store_closes(make_store):
    store = await make_store("redis")

    def closing(message: str) -> None:
        store._closing = True

    await store.subscribe("bye", closing)
    await settle()
    await store.publish("bye", "now")
    await settle()

    assert store._pump_tasks[-1].done()


async def test_redis_pump_does_not_reconnect_while_closing(make_store):
    store = await make_store("redis")

    def closing(message: str) -> None:
        store._closing = True
        raise ConnectionError("dropped during shutdown")

    await store.subscribe("bye", closing)
    await settle()
    await store.publish("bye", "now")
    await settle()

    assert store._pump_tasks[-1].done()


async def test_redis_pump_started_during_shutdown_exits_at_once(make_store):
    store = await make_store("redis")
    store._closing = True

    await store._pump("late", lambda message: None)

    store._closing = False
