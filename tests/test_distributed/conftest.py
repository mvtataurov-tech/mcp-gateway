"""Fixtures: real Redis (testcontainers) + shared-memory variant; pod factory.

``make_pods(count, ttl=...)`` builds ``count`` simulated gateway pods:
  * **memory mode** — all pods share ONE :class:`InMemoryStateStore`; the lock
    table is the coordination primitive, so N electors on one store exercise
    exactly the same campaign/renew/steal logic as separate processes;
  * **redis mode** — one :class:`RedisStateStore` (own client + pump tasks)
    per pod against a real ``redis:7-alpine`` container, mirroring separate
    gateway processes sharing one Redis.
"""

from __future__ import annotations

import contextlib

import pytest
from testcontainers.redis import RedisContainer

from core.config import Settings
from core.leader import LeaderElector
from core.state_store import InMemoryStateStore, RedisStateStore
from tests.conftest import redis_connection_url

REDIS_IMAGE = "redis:7-alpine"


def make_settings(url: str | None = None) -> Settings:
    return Settings(
        state_store_mode="redis" if url else "memory",
        redis_url=url,
        auth_enabled=False,
        tool_cache_enabled=False,
    )


@pytest.fixture(scope="module")
def redis_container():
    with RedisContainer(REDIS_IMAGE) as container:
        yield container


@pytest.fixture(params=["memory", "redis"])
async def make_pods(request, redis_container):
    """``await make_pods(count, ttl=3)`` → list of :class:`LeaderElector` pods."""
    mode = request.param
    url = redis_connection_url(redis_container) if mode == "redis" else None
    created: list[tuple] = []  # (store, elector)

    async def _make(count: int = 3, *, ttl: int = 3) -> list[LeaderElector]:
        for i in range(count):
            if mode == "memory":
                store = next((s for s, _ in created), None) or InMemoryStateStore(make_settings())
            else:
                store = await RedisStateStore.create(make_settings(url))
            elector = LeaderElector(store, pod_id=f"pod-{i}", ttl=ttl)
            created.append((store, elector))
        return [elector for _, elector in created]

    yield _make
    for store, elector in created:
        with contextlib.suppress(Exception):
            await elector.stop()
        await store.close()
