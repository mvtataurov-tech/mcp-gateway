"""Redis outage: cached tool lists stay readable; renewal fails → demotion.

Own container (stopped mid-test), so the module-scoped fixture stays intact.
"""

from __future__ import annotations

import contextlib

from testcontainers.redis import RedisContainer

from core.config import Settings
from core.leader import LeaderElector
from core.state_store import RedisStateStore
from test_distributed.helpers import eventually
from tests.conftest import redis_connection_url

REDIS_IMAGE = "redis:7-alpine"


async def test_leader_survives_redis_outage():
    container = RedisContainer(REDIS_IMAGE)
    container.start()
    url = redis_connection_url(container)

    def settings() -> Settings:
        return Settings(
            state_store_mode="redis", redis_url=url, auth_enabled=False, tool_cache_enabled=False
        )

    store_a = await RedisStateStore.create(settings())
    store_b = await RedisStateStore.create(settings())
    elector_a = LeaderElector(store_a, pod_id="pod-a", ttl=3)
    elector_b = LeaderElector(store_b, pod_id="pod-b", ttl=3)
    try:
        elector_a.start()
        elector_b.start()
        assert await eventually(lambda: elector_a.is_leader or elector_b.is_leader, timeout_s=8.0)

        # warm the mirror while Redis is alive
        tools = [{"name": "read_file"}]
        await store_a.set_tool_cache("fs", tools, ttl=300)

        # 💥 Redis dies mid-flight
        container.stop()

        # reads are served from the local mirror…
        assert await store_a.get_tool_cache("fs") == tools

        # …but cannot renew: demotion within a heartbeat, and nobody can acquire
        # (fail-closed locks — no two leaders)
        assert await eventually(
            lambda: not elector_a.is_leader and not elector_b.is_leader, timeout_s=6.0
        )
    finally:
        for elector in (elector_a, elector_b):
            with contextlib.suppress(Exception):
                await elector.stop()
        await store_a.close()
        await store_b.close()
        with contextlib.suppress(Exception):
            container.stop()  # already stopped — idempotency guard
