"""LocalCacheRefresher: every pod's local caches converge via pub/sub events."""

from __future__ import annotations

import json

from core.cache_refresher import LocalCacheRefresher
from services.registry import ServerRecord
from test_distributed.helpers import eventually

TOOLS = [{"name": "read_file", "description": "Read a file from disk"}
]


def make_service(name: str) -> ServerRecord:
    return ServerRecord(name=name, url="http://svc.internal/mcp")


async def test_registry_change_propagates_to_all_pods(make_pods):
    pods = await make_pods(3)
    refreshers = [LocalCacheRefresher(pod.state_store) for pod in pods]
    for refresher in refreshers:
        await refresher.start()

    # any writer (here: pod-0's store) notifies every subscriber
    fs = make_service("fs")
    await pods[0].state_store.set_service(fs)
    for refresher in refreshers:
        assert await eventually(lambda r=refresher: "fs" in r.local_registry)
        assert refresher.get_registry_snapshot().keys() >= {"fs"}

    # removals converge too (registry_changed → full re-read)
    await pods[0].state_store.remove_service("fs")
    for refresher in refreshers:
        assert await eventually(lambda r=refresher: "fs" not in r.local_registry)


async def test_tools_invalidation_flow(make_pods):
    """Leader writes fresh data, then notifies → pods re-read through the store."""
    pods = await make_pods(2)
    refresher = LocalCacheRefresher(pods[0].state_store)
    await refresher.start()

    store = pods[0].state_store
    await store.set_tool_cache("fs", TOOLS, ttl=300)
    await store.publish(
        store.events_channel(),
        json.dumps({"type": "cache_invalidated", "server": "fs"}),
    )

    assert await eventually(lambda: refresher.get_tools("fs") == TOOLS)


async def test_malformed_and_unknown_events(make_pods):
    """Garbage on the wire and unknown types never break the consumer."""
    pods = await make_pods(1)
    refresher = LocalCacheRefresher(pods[0].state_store)
    await refresher.start()

    await refresher._on_message("garbage")  # malformed JSON          # noqa: SLF001
    await refresher._on_message("[1, 2]")  # valid JSON, not an object  # noqa: SLF001
    await refresher.on_event({"type": "leader_changed", "pod": "pod-x"})  # counted + ignored
    await refresher.on_event({"type": "cache_invalidated"})  # missing server → guarded

    assert refresher.local_registry == {}
    assert refresher.get_tools("nobody") is None
