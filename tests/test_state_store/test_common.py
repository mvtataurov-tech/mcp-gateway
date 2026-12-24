"""Contract suite: identical scenarios run against every StateStore impl.

Parameterized via the ``store`` fixture (ids: memory / redis) — both must
behave identically for registry CRUD, TTL expiry, concurrent writes,
sliding-window rate limiting, lock contention and pub/sub delivery.
TTL-sensitive tests use freezegun's ``freezer`` (both stores evaluate expiry
against ``time.time()``).
"""

from __future__ import annotations

import asyncio

from core.state_store.base import Service, ToolList
from services.registry import ServerRecord

TOOLS: ToolList = [{"name": "read_file", "description": "Read a file from disk"}]


async def settle(rounds: int = 25) -> None:
    """Let pending pump tasks consume queued messages (no real time passes)."""
    for _ in range(rounds):
        await asyncio.sleep(0)


def make_service(name: str, url: str = "http://svc.internal/mcp") -> Service:
    return ServerRecord(name=name, url=url)


# ------------------------------------------------------------------ registry --
async def test_registry_roundtrip(store):
    fs = make_service("fs", "http://fs-mcp.internal/mcp")
    git = make_service("git", "http://git-mcp.internal/mcp")

    await store.set_service(fs)
    await store.set_service(git)

    registry = await store.get_registry()
    assert set(registry) == {"fs", "git"}
    assert registry["fs"].url == fs.url
    assert registry["git"].name == "git"

    # upsert replaces in place
    replacement = make_service("fs", "http://fs-mcp-v2.internal/mcp")
    await store.set_service(replacement)
    registry = await store.get_registry()
    assert set(registry) == {"fs", "git"}
    assert registry["fs"].url == replacement.url

    # remove: existing + unknown name (no-op)
    await store.remove_service("fs")
    assert set(await store.get_registry()) == {"git"}
    await store.remove_service("does-not-exist")
    assert set(await store.get_registry()) == {"git"}


async def test_concurrent_set_service(store):
    # distinct names: every write must land
    await asyncio.gather(
        *(store.set_service(make_service(f"svc-{i}")) for i in range(20)),
    )
    registry = await store.get_registry()
    assert set(registry) == {f"svc-{i}" for i in range(20)}

    # same name: last-write-wins, exactly one consistent entry remains
    racers = [make_service("hot", f"http://host-{i}.internal/mcp") for i in range(5)]
    await asyncio.gather(*(store.set_service(r) for r in racers))
    registry = await store.get_registry()
    assert "hot" in registry
    assert sum(name == "hot" for name in registry) == 1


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
