"""Redis outage: the leader keeps serving local caches; renewal fails → demotion.

Own container (stopped mid-test), so the module-scoped fixture stays intact.
"""

from __future__ import annotations

import contextlib

from testcontainers.redis import RedisContainer

from core.cache_refresher import LocalCacheRefresher
from core.config import Settings
from core.leader import LeaderElector
from core.state_store import RedisStateStore
from services.registry import ServerRecord
from test_distributed.helpers import eventually
from tests.conftest import redis_connection_url

REDIS_IMAGE = "redis:7-alpine"


async def test_leader_survives_redis_outage():
    container = RedisContainer(REDIS_IMAGE)
    container.start()
    url = redis_connection_url(container)

    def settings() -> Settings:
        return Settings(state_store_mode="redis", redis_url=url, auth_enabled=False, tool_cache_enabled=False)

    store_a = await RedisStateStore.create(settings())
    store_b = await RedisStateStore.create(settings())
    elector_a = LeaderElector(store_a, pod_id="pod-a", ttl=3)
    elector_b = LeaderElector(store_b, pod_id="pod-b", ttl=3)
    refresher_a = LocalCacheRefresher(store_a)
    await refresher_a.start()
    try:
        elector_a.start()
        elector_b.start()
        assert await eventually(lambda: elector_a.is_leader or elector_b.is_leader, timeout_s=8.0)

        # warm the local caches while Redis is alive (any writer notifies all pods)
        fs = ServerRecord(name="fs", url="http://fs-mcp.internal/mcp")
        await store_a.set_service(fs)
        assert await eventually(lambda: "fs" in refresher_a.local_registry)

        # 💥 Redis dies mid-flight
        container.stop()

        # the leader keeps serving from its local cache…
        snapshot = refresher_a.get_registry_snapshot()
        assert set(snapshot) == {"fs"}

        # …but cannot renew: demotion within a heartbeat, and nobody can acquire
        # (fail-closed locks — no double-running background jobs)
        assert await eventually(lambda: not elector_a.is_leader and not elector_b.is_leader, timeout_s=6.0)

        # store reads degrade to the synced mirrors as well
        registry = await store_a.get_registry()
        assert set(registry) == {"fs"}
    finally:
        for elector in (elector_a, elector_b):
            with contextlib.suppress(Exception):
                await elector.stop()
        await store_a.close()
        await store_b.close()
        with contextlib.suppress(Exception):
            container.stop()  # already stopped — idempotency guard
