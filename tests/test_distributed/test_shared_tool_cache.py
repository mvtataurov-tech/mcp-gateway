"""Shared ``tools/list`` cache: the leader fans out, every pod serves its result.

Runs on both stores (see ``make_pods``): memory pods share one store, redis pods
talk through a real Redis.
"""

from __future__ import annotations

import asyncio
import json

import httpx

from services.aggregator import ToolsAggregator
from services.downstream_client import DownstreamClient
from services.registry import ServiceRegistry
from services.tool_cache import SHARED_KEY, ToolRegistryCache
from test_distributed.helpers import eventually, wait_for_single_leader
from tests.conftest import FS_SERVER, GIT_SERVER, make_settings


class Downstream:
    def __init__(self) -> None:
        self.fan_outs: list[str] = []
        self.version = 1

    def handler(self, pod: str):
        def handle(request: httpx.Request) -> httpx.Response:
            self.fan_outs.append(pod)
            body = json.loads(request.content)
            tool = {"name": f"tool_v{self.version}"}
            return httpx.Response(
                200, json={"jsonrpc": "2.0", "id": body["id"], "result": {"tools": [tool]}}
            )

        return handle


async def make_caches(electors, downstream: Downstream) -> list[ToolRegistryCache]:
    settings = make_settings(mcp_servers=[FS_SERVER, GIT_SERVER])
    caches = []
    for elector in electors:
        registry = ServiceRegistry.from_settings(settings)
        client = DownstreamClient(
            settings, transport=httpx.MockTransport(downstream.handler(elector.pod_id))
        )
        cache = ToolRegistryCache(
            registry,
            ToolsAggregator(registry, client),
            store=elector.state_store,
            elector=elector,
        )
        await cache.subscribe()
        caches.append(cache)
    return caches


def names(snapshot) -> set[str]:
    return {tool["name"] for tool in snapshot.tools}


async def test_only_the_leader_fans_out_and_invalidation_reaches_every_pod(make_pods):
    electors = await make_pods(3)
    for elector in electors:
        elector.start()
    leader = await wait_for_single_leader(electors)
    downstream = Downstream()
    caches = await make_caches(electors, downstream)
    leader_cache = caches[electors.index(leader)]
    followers = [cache for cache in caches if cache is not leader_cache]
    try:
        await leader_cache.invalidate_everywhere()  # forget earlier tests' documents
        await asyncio.sleep(0.2)  # let the invalidation echo land before refreshing
        await leader_cache.refresh()
        for follower in followers:
            snapshot = await follower.get(force_refresh=True)
            assert names(snapshot) == {"fs_tool_v1", "git_tool_v1"}
            assert snapshot.routes["fs_tool_v1"] == ("fs", "tool_v1")
        assert set(downstream.fan_outs) == {leader.pod_id}

        # a new leader result drops the followers' local snapshots
        downstream.version = 2
        await leader_cache.get(force_refresh=True)
        assert await eventually(lambda: all(not f._cache for f in followers))
        assert names(await followers[0].get()) == {"fs_tool_v2", "git_tool_v2"}

        # invalidation on a follower reaches all pods and the shared document
        await followers[1].get()
        await followers[0].invalidate_everywhere()
        assert await eventually(lambda: all(not cache._cache for cache in caches))
        assert await leader.state_store.get_tool_cache(SHARED_KEY) is None

        # no shared document yet: a follower falls back to a live fan-out
        downstream.fan_outs.clear()
        await followers[0].get()
        assert set(downstream.fan_outs) == {electors[caches.index(followers[0])].pod_id}
    finally:
        for cache in caches:
            await cache.aclose()


async def test_foreign_and_malformed_events_are_ignored(make_pods):
    electors = await make_pods(1)
    downstream = Downstream()
    (cache,) = await make_caches(electors, downstream)
    try:
        await cache.refresh()
        for event in ("garbage", "[1]", json.dumps({"type": "cache_invalidated", "server": "x"})):
            await cache._on_event(event)
        await cache._on_event(json.dumps({"type": "tools_updated", "origin": electors[0].pod_id}))
        assert cache._cache
    finally:
        await cache.aclose()
