"""Leader-only background jobs + the runner's leadership gating."""

from __future__ import annotations

import asyncio
import json
import time

import httpx

from core.background_tasks import (
    BackgroundTaskRunner,
    JwksRefreshJob,
    RegistryCleanupJob,
    ToolsRefreshJob,
)
from core.cache_refresher import LocalCacheRefresher
from core.config import MCPServerConfig, Settings
from core.leader import LeaderElector
from core.state_store import InMemoryStateStore
from services.aggregator import ToolsAggregator
from services.downstream_client import DownstreamClient
from services.registry import ServerRecord, ServiceRegistry
from test_distributed.helpers import eventually

TOOLS = [{"name": "read_file", "description": "Read a file from disk"}
]


def _memory_store() -> InMemoryStateStore:
    # Jobs are store-agnostic; memory keeps these tests fast and deterministic.
    return InMemoryStateStore(Settings(auth_enabled=False, tool_cache_enabled=False))


async def test_tools_refresh_job_writes_and_notifies():
    store = _memory_store()
    refresher = LocalCacheRefresher(store)
    await refresher.start()

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": "agg-fs", "result": {"tools": TOOLS}})

    client = DownstreamClient(Settings(auth_enabled=False), transport=httpx.MockTransport(handler))
    registry = ServiceRegistry([MCPServerConfig(name="fs", url="http://fs-mcp.internal/mcp")])
    job = ToolsRefreshJob(store, registry, ToolsAggregator(registry, client), interval_s=60, ttl=300)

    await job.run_once()

    # per-server list persisted in the store…
    assert await store.get_tool_cache("fs") == TOOLS
    # …and every pod notified → local cache re-read through the store
    assert await eventually(lambda: refresher.get_tools("fs") == TOOLS)
    # aggregate() marked success → cleanup job won't evict this server
    record = registry.get("fs")
    assert record is not None and record.last_success_at is not None


class _FakeJwksCache:
    def __init__(self) -> None:
        self.calls = 0

    async def refresh(self, force: bool = False) -> int:
        self.calls += 1
        return 3


async def test_jwks_refresh_job():
    store = _memory_store()
    received: list[str] = []
    await store.subscribe(store.events_channel(), lambda message: received.append(message))

    cache = _FakeJwksCache()
    job = JwksRefreshJob(store, cache, interval_s=3600)
    await job.run_once()

    assert cache.calls == 1
    assert await eventually(lambda: any(json.loads(m).get("type") == "jwks_refreshed" for m in received))


async def test_registry_cleanup_job_evicts_stale_only():
    store = _memory_store()
    now = time.time()
    await store.set_service(ServerRecord(name="stale", url="http://old.internal/mcp", last_success_at=now - 10_000))
    await store.set_service(ServerRecord(name="fresh", url="http://new.internal/mcp", last_success_at=now))
    await store.set_service(ServerRecord(name="never-fetched", url="http://young.internal/mcp"))

    job = RegistryCleanupJob(store, interval_s=300, stale_after_s=3600)
    await job.run_once()

    # stale evicted; fresh kept; never-successful kept (may simply be new)
    assert set(await store.get_registry()) == {"fresh", "never-fetched"}


class _RecordingJob:
    name = "recording"

    def __init__(self, interval_s: float = 0.02, fail: bool = False) -> None:
        self.interval_s = interval_s
        self.fail = fail
        self.runs = 0

    async def run_once(self) -> None:
        self.runs += 1
        if self.fail:
            raise RuntimeError("boom")


async def test_runner_gates_on_leadership():
    # follower (elector never started): the job must not run at all
    idle_elector = LeaderElector(_memory_store(), pod_id="idle", ttl=3)
    idle_job = _RecordingJob()
    runner = BackgroundTaskRunner(idle_elector, [idle_job])
    runner.start()
    await asyncio.sleep(0.15)
    assert idle_job.runs == 0
    await runner.aclose()

    # leader (single-pod store → elected on the first tick): jobs run repeatedly…
    lead_elector = LeaderElector(_memory_store(), pod_id="solo", ttl=3)
    lead_elector.start()
    assert await eventually(lambda: lead_elector.is_leader)

    ok_job = _RecordingJob(interval_s=0.02)
    bad_job = _RecordingJob(interval_s=0.02, fail=True)  # …and a failing job never kills the loop
    runner2 = BackgroundTaskRunner(lead_elector, [ok_job, bad_job])
    runner2.start()
    await asyncio.sleep(0.15)
    assert ok_job.runs >= 2
    assert bad_job.runs >= 1

    runner2.start()  # idempotent — no duplicate loops
    await runner2.aclose()
    await runner2.aclose()  # double close is safe
