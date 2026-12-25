"""Tests: ToolRegistryCache (week 11) — 100% покрытие модуля кэширования.

Три слоя:
  1. Юнит-тесты ``ToolRegistryCache`` с инъекцией clock/sleeper: построение
     snapshot + mapping (merge инструментов разных серверов), отдача из кэша,
     устаревание TTL, force_refresh, stale-on-error, инвалидация, фоновый цикл
     (успех + переживание сбоя), start/aclose;
  2. Интеграция роутера: ``tools/list`` отдаётся из кэша (downstream не дёргается)
     и fallback на живую агрегацию без кэша;
  3. Админский эндпоинт ``POST /admin/invalidate-cache``: токен-гард и счётчик.
"""

from __future__ import annotations

import asyncio
import json as _json

import httpx
import pytest
from fastapi.testclient import TestClient

from main import create_app
from services.aggregator import AggregatedTools, ToolsAggregator
from services.downstream_client import DownstreamClient
from services.registry import ServiceRegistry
from services.tool_cache import ToolEntry, ToolRegistryCache
from tests.conftest import make_settings

# --------------------------------------------------------------------------- #
# Фейки
# --------------------------------------------------------------------------- #


class FakeClock:
    """Детерминированные часы для TTLCache(timer=...) и fetched_at."""

    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, delta: float) -> None:
        self.now += delta


class FakeAggregator:
    """Очередь исходов aggregate(): AggregatedTools или исключение.

    Последний исход повторяется после исчерпания очереди.
    """

    def __init__(self, outcomes: list) -> None:
        self._outcomes = list(outcomes)
        self.calls = 0

    async def aggregate(self) -> AggregatedTools:
        outcome = self._outcomes[min(self.calls, len(self._outcomes) - 1)]
        self.calls += 1
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


def make_aggregated(degraded: dict[str, str] | None = None) -> AggregatedTools:
    """Агрегат двух серверов: уникальные имена + коллизия 'search', разрешённая
    агрегатором в <server>_<tool> (кэш хранит результат как есть)."""
    return AggregatedTools(
        tools=[
            {"name": "read_file", "description": "Read a file"},
            {"name": "fs_search", "description": "fs search"},
            {"name": "git_search", "description": "git search"},
        ],
        routes={
            "read_file": ("fs", "read_file"),
            "fs_search": ("fs", "search"),
            "git_search": ("git", "search"),
        },
        servers_ok=["fs", "git"],
        servers_failed=degraded or {},
    )


def make_registry() -> ServiceRegistry:
    return ServiceRegistry.from_settings(make_settings())


def make_cache(agg: FakeAggregator, clock: FakeClock | None = None, **kwargs) -> ToolRegistryCache:
    return ToolRegistryCache(
        make_registry(),
        agg,
        ttl_s=kwargs.pop("ttl_s", 60.0),
        clock=clock or FakeClock(),
        **kwargs,
    )


# --------------------------------------------------------------------------- #
# 1. Юнит: snapshot / mapping / merge
# --------------------------------------------------------------------------- #


async def test_refresh_builds_snapshot_with_merged_mapping() -> None:
    agg = FakeAggregator([make_aggregated()])
    clock = FakeClock()
    cache = make_cache(agg, clock)

    snap = await cache.get()

    # merge инструментов обоих серверов (включая namespaced коллизию) сохранён
    assert [t["name"] for t in snap.tools] == ["read_file", "fs_search", "git_search"]
    assert set(snap.mapping) == {"read_file", "fs_search", "git_search"}
    entry = snap.mapping["fs_search"]
    assert isinstance(entry, ToolEntry)
    assert entry.server == "fs"
    assert entry.url == "http://fs-mcp.internal/mcp"  # URL из реестра
    assert entry.description == "fs search"
    assert snap.mapping["git_search"].server == "git"
    assert snap.routes["read_file"] == ("fs", "read_file")
    assert snap.fetched_at == clock.now


async def test_get_serves_from_cache_without_aggregator_call() -> None:
    agg = FakeAggregator([make_aggregated()])
    cache = make_cache(agg)

    first = await cache.get()
    second = await cache.get()

    assert agg.calls == 1  # второй запрос — из кэша, агрегатор не дёргался
    assert first is second


# --------------------------------------------------------------------------- #
# 2. Юнит: TTL / force / stale-on-error / инвалидация
# --------------------------------------------------------------------------- #


async def test_ttl_expiry_triggers_refresh() -> None:
    agg = FakeAggregator([make_aggregated(), make_aggregated(degraded={"git": "unreachable"})])
    clock = FakeClock()
    cache = make_cache(agg, clock, ttl_s=60.0)

    await cache.get()
    assert agg.calls == 1

    clock.advance(59.0)  # ещё внутри TTL
    await cache.get()
    assert agg.calls == 1

    clock.advance(2.0)  # TTL истёк → пересборка
    snap = await cache.get()
    assert agg.calls == 2
    assert snap.fetched_at == clock.now
    assert snap.servers_failed == {"git": "unreachable"}


async def test_force_refresh_bypasses_fresh_cache() -> None:
    agg = FakeAggregator([make_aggregated(), make_aggregated(degraded={"fs": "timed out"})])
    cache = make_cache(agg)

    await cache.get()
    snap = await cache.get(force_refresh=True)

    assert agg.calls == 2
    assert snap.servers_failed == {"fs": "timed out"}


async def test_empty_degraded_snapshot_is_retried_before_ttl() -> None:
    down = AggregatedTools(tools=[], routes={}, servers_ok=[], servers_failed={"fs": "unreachable"})
    agg = FakeAggregator([down, make_aggregated()])
    clock = FakeClock()
    cache = make_cache(agg, clock)
    assert (await cache.get()).tools == []
    clock.advance(4.9)
    assert (await cache.get()).tools == []
    assert agg.calls == 1
    clock.advance(0.1)
    assert len((await cache.get()).tools) == 3
    assert agg.calls == 2


async def test_poller_delay_is_short_while_a_server_is_down() -> None:
    agg = FakeAggregator([make_aggregated({"git": "timed out"}), make_aggregated()])
    cache = make_cache(agg, refresh_interval_s=60.0)
    assert cache._next_delay() == 60.0
    await cache.refresh()
    assert cache._next_delay() == 5.0
    await cache.refresh()
    assert cache._next_delay() == 60.0


async def test_stale_snapshot_served_on_refresh_failure() -> None:
    agg = FakeAggregator([make_aggregated(), RuntimeError("idp/mcp-server down")])
    clock = FakeClock()
    cache = make_cache(agg, clock, ttl_s=60.0)

    fresh = await cache.get()
    clock.advance(61.0)  # TTL истёк; следующий refresh падает
    stale = await cache.get()

    assert agg.calls == 2
    assert stale.tools == fresh.tools  # отдаётся stale-копия, а не ошибка
    assert cache.last_known is stale


async def test_refresh_failure_without_snapshot_raises() -> None:
    agg = FakeAggregator([RuntimeError("cold failure")])
    cache = make_cache(agg)

    with pytest.raises(RuntimeError, match="cold failure"):
        await cache.get()


async def test_invalidate_clears_entries_and_next_get_refreshes() -> None:
    agg = FakeAggregator([make_aggregated(), make_aggregated(degraded={"git": "at capacity"})])
    cache = make_cache(agg)

    await cache.get()
    assert cache.invalidate() == 1  # одна запись (snapshot) снята
    assert cache.invalidate() == 0  # повтор — уже пусто

    snap = await cache.get()
    assert agg.calls == 2
    assert snap.servers_failed == {"git": "at capacity"}


# --------------------------------------------------------------------------- #
# 3. Юнит: фоновый цикл и жизненный цикл задачи
# --------------------------------------------------------------------------- #


async def test_background_loop_refreshes_tolerates_failures_and_stops() -> None:
    agg = FakeAggregator([make_aggregated(), RuntimeError("transient"), RuntimeError("still down")])
    ticks = {"n": 0}

    async def sleeper(delay: float) -> None:
        assert delay == 5.0
        await asyncio.sleep(0)  # уступить управление задаче
        ticks["n"] += 1
        if ticks["n"] >= 3:
            raise asyncio.CancelledError  # имитация остановки на 3-м тике

    cache = make_cache(agg, refresh_interval_s=5.0, sleeper=sleeper)
    cache.start()

    for _ in range(100):
        task = cache._task  # noqa: SLF001 — проверка состояния задачи в тесте
        if task is not None and task.done():
            break
        await asyncio.sleep(0)

    assert cache._task is not None and cache._task.done()  # noqa: SLF001
    assert agg.calls == 2  # два refresh'а до отмены; сбой второго не убил цикл

    await cache.aclose()  # cancel уже завершённой задачи — no-op без исключений


async def test_aclose_without_start_is_noop() -> None:
    cache = make_cache(FakeAggregator([make_aggregated()]))
    await cache.aclose()  # задача не запускалась — не должно падать


async def test_start_twice_keeps_single_task_and_aclose_cancels() -> None:
    gate = asyncio.Event()

    async def blocking_sleeper(_delay: float) -> None:
        await gate.wait()  # задача висит в sleep до отмены

    cache = make_cache(FakeAggregator([make_aggregated()]), sleeper=blocking_sleeper)
    cache.start()
    first_task = cache._task  # noqa: SLF001
    cache.start()  # повторный start — идемпотентен
    assert cache._task is first_task  # noqa: SLF001

    await asyncio.sleep(0)
    await cache.aclose()
    assert first_task is not None and first_task.cancelled()  # noqa: SLF001


# --------------------------------------------------------------------------- #
# 4. Интеграция: роутер /mcp (cache-first + fallback) и admin-эндпоинт
# --------------------------------------------------------------------------- #


def build_test_client(handler, *, tool_cache=None, **settings_overrides) -> TestClient:
    """App с mock-transport downstream (паттерн test_mcp_router) + опциональный кэш."""
    settings = make_settings(**settings_overrides)
    app = create_app(settings, tool_cache=tool_cache)
    mock_client = DownstreamClient(settings, transport=httpx.MockTransport(handler))

    tc = TestClient(app)
    tc.__enter__()  # run lifespan
    app.state.downstream_client = mock_client
    app.state.aggregator = ToolsAggregator(app.state.registry, mock_client)
    return tc


def tools_handler(request: httpx.Request) -> httpx.Response:
    body = _json.loads(request.content)
    tools_by_host = {
        "fs-mcp.internal": [{"name": "read_file", "description": "Read a file"}],
        "git-mcp.internal": [{"name": "search", "description": "Search repos"}],
    }
    return httpx.Response(
        200,
        json={
            "jsonrpc": "2.0",
            "id": body.get("id"),
            "result": {"tools": tools_by_host[request.url.host]},
        },
    )


def test_router_serves_tools_list_from_cache_without_downstream_calls() -> None:
    downstream_calls = {"n": 0}

    def counting_handler(request: httpx.Request) -> httpx.Response:
        downstream_calls["n"] += 1
        return tools_handler(request)

    cache = make_cache(FakeAggregator([make_aggregated()]))
    tc = build_test_client(counting_handler, tool_cache=cache)

    resp = tc.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})

    assert resp.status_code == 200
    names = {t["name"] for t in resp.json()["result"]["tools"]}
    assert names == {"read_file", "fs_search", "git_search"}
    assert downstream_calls["n"] == 0  # мгновенная отдача из кэша


def test_router_includes_degraded_meta_from_snapshot() -> None:
    cache = make_cache(FakeAggregator([make_aggregated(degraded={"db": "unreachable"})]))
    tc = build_test_client(tools_handler, tool_cache=cache)

    resp = tc.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})

    meta = resp.json()["result"]["_gateway_meta"]
    assert set(meta["servers_ok"]) == {"fs", "git"}
    assert meta["degraded_servers"] == {"db": "unreachable"}


def test_router_falls_back_to_live_aggregation_without_cache() -> None:
    # tool_cache_enabled=False (дефолт conftest) и кэш не инжектился → fallback
    tc = build_test_client(tools_handler)

    resp = tc.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})

    assert resp.status_code == 200
    names = {t["name"] for t in resp.json()["result"]["tools"]}
    assert names == {"fs_read_file", "git_search"}  # живая агрегация через mock-transport


def test_admin_invalidate_requires_matching_token_when_configured() -> None:
    cache = make_cache(FakeAggregator([make_aggregated()]))
    asyncio.run(cache.refresh())  # наполнить кэш до входа в TestClient

    tc = build_test_client(tools_handler, tool_cache=cache, admin_token="s3cret")

    missing = tc.post("/admin/invalidate-cache")
    wrong = tc.post("/admin/invalidate-cache", headers={"x-admin-token": "wrong"})
    assert missing.status_code == 401
    assert wrong.status_code == 401

    granted = tc.post("/admin/invalidate-cache", headers={"x-admin-token": "s3cret"})
    assert granted.status_code == 200
    assert granted.json() == {"status": "invalidated", "entries_cleared": 1}


def test_admin_endpoint_is_closed_without_a_configured_token() -> None:
    tc = build_test_client(tools_handler)  # нет токена → эндпоинт закрыт

    resp = tc.post("/admin/invalidate-cache")

    assert resp.status_code == 403
    assert resp.json() == {"status": "admin_disabled"}
