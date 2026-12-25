"""``ToolRegistryCache`` — in-process TTL-кэш агрегации ``tools/list`` (неделя 11).

Проблема: до недели 11 шлюз выполнял fan-out ``tools/list`` во все downstream
MCP-серверы **на каждый запрос агента**. При N серверах и частых опросах от
нескольких агентов это лишние round-trip'ы, нагрузка на mcp-server'ы и задержка
первого ответа.

Решение: единый snapshot агрегации кэшируется в ``cachetools.TTLCache``
(maxsize=1) и обновляется двумя путями:
  * **фоновый poller** — ``start()`` запускает asyncio-задачу, которая каждые
    ``refresh_interval_s`` секунд вызывает ``aggregate()`` (cron-подобное
    расписание); агентские запросы почти всегда попадают в горячий кэш;
  * **ленивый refresh** — при истечении TTL ``get()`` пересобирает snapshot.

Отказоустойчивость кэша:
  * сбой refresh'а при наличии предыдущего удачного snapshot → отдаётся
    **stale-копия** (логи ``tool_cache.serving_stale``), а не ошибка агенту;
  * сбой без истории → исключение propagates (поведание как до кэша);
  * если серверы не ответили (например, шлюз стартовал раньше них), poller
    повторяет опрос каждые ``degraded_retry_s`` секунд, а пустой snapshot не
    отдаётся дольше этого срока;
  * ручная инвалидация — ``invalidate()`` / ``POST /admin/invalidate-cache``
    (например, после изменения реестра или деплоя mcp-server); через pub/sub
    она расходится по всем подам;
  * single-flight: параллельные промахи дают один fan-out, а номер поколения не
    позволяет обновлению, начатому до инвалидации, вернуть старые данные.

Multi-pod: если передан ``store``, fan-out делает только лидер и кладёт
результат в общий StateStore, остальные поды читают его оттуда (live fan-out —
только если записи нет).

Snapshot содержит три представления одного и того же состояния:
  * ``tools``   — wire-format список для ответа агенту (merge всех серверов,
                  коллизии имён уже разрешены агрегатором в ``<server>_<tool>``);
  * ``mapping`` — ``{exposed_tool_name: ToolEntry(server, url, description)}``
                  — таблица маршрутизации/индексации шлюза;
  * ``routes``  — ``{exposed: (server, original_tool)}`` для ``tools/call``.

``clock`` и ``sleeper`` инъектируемы — TTL и фоновый цикл тестируются без
реального времени.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import structlog
from cachetools import TTLCache

from core.leader import LeaderElector
from core.state_store.base import StateStore
from services.aggregator import AggregatedTools, ToolsAggregator
from services.registry import ServiceRegistry

logger = structlog.get_logger("mcp_gateway.tool_cache")

_CACHE_KEY = "snapshot"
SHARED_KEY = "__snapshot__"  # StateStore tool-cache entry holding the leader's result

Sleeper = Callable[[float], Awaitable[None]]
Clock = Callable[[], float]


@dataclass(frozen=True)
class ToolEntry:
    """Одна запись таблицы маршрутизации: инструмент → сервер-владелец."""

    server: str
    url: str
    description: str


@dataclass(frozen=True)
class CacheSnapshot:
    """Неизменяемый снимок одной успешной агрегации ``tools/list``."""

    tools: list[dict[str, Any]]
    mapping: dict[str, ToolEntry]
    routes: dict[str, tuple[str, str]]
    servers_ok: list[str]
    servers_failed: dict[str, str]
    fetched_at: float


class ToolRegistryCache:
    """TTL-кэш агрегированного списка инструментов с фоновым обновлением."""

    def __init__(
        self,
        registry: ServiceRegistry,
        aggregator: ToolsAggregator,
        *,
        ttl_s: float = 300.0,
        refresh_interval_s: float = 60.0,
        clock: Clock = time.monotonic,
        sleeper: Sleeper = asyncio.sleep,
        store: StateStore | None = None,
        elector: LeaderElector | None = None,
        shared_ttl: int = 300,
        degraded_retry_s: float = 5.0,
    ) -> None:
        self._degraded_retry_s = degraded_retry_s
        self._store = store
        self._elector = elector
        self._shared_ttl = shared_ttl
        self._generation = 0
        self._inflight: asyncio.Task[CacheSnapshot] | None = None
        self._registry = registry
        self._aggregator = aggregator
        self._clock = clock
        # maxsize=1: кэшируется ровно один (последний) snapshot агрегации.
        self._cache: TTLCache[str, CacheSnapshot] = TTLCache(maxsize=1, ttl=ttl_s, timer=clock)
        self._refresh_interval_s = refresh_interval_s
        self._sleeper = sleeper
        self._last_good: CacheSnapshot | None = None  # stale-копия для деградации
        self._task: asyncio.Task[None] | None = None

    # ------------------------------------------------------------------ public --

    @property
    def last_known(self) -> CacheSnapshot | None:
        """Последний известный snapshot (свежий или stale) — для диагностики."""
        return self._cache.get(_CACHE_KEY) or self._last_good

    async def get(self, *, force_refresh: bool = False) -> CacheSnapshot:
        """Свежий snapshot из кэша; при промахе/force — refresh со stale-fallback."""
        if not force_refresh:
            cached = self._cache.get(_CACHE_KEY)
            if cached is not None and not self._retry_due(cached):
                return cached
        try:
            return await self.refresh()
        except Exception as exc:  # noqa: BLE001 — деградация до stale-копии
            stale = self._last_good
            if stale is None:
                raise
            logger.warning(
                "tool_cache.serving_stale",
                reason=str(exc),
                tools=len(stale.tools),
                age_s=round(self._clock() - stale.fetched_at, 1),
            )
            return stale

    def _retry_due(self, snapshot: CacheSnapshot) -> bool:
        """Пустой из-за отказа серверов snapshot не держится весь TTL."""
        return (
            not snapshot.tools
            and bool(snapshot.servers_failed)
            and self._clock() - snapshot.fetched_at >= self._degraded_retry_s
        )

    def _next_delay(self) -> float:
        """Пока есть отказавшие серверы, poller опрашивает их чаще."""
        snapshot = self.last_known
        if snapshot is not None and snapshot.servers_failed:
            return min(self._refresh_interval_s, self._degraded_retry_s)
        return self._refresh_interval_s

    async def refresh(self) -> CacheSnapshot:
        """Один refresh на всех одновременных вызывающих (single-flight)."""
        task = self._inflight
        if task is None or task.done():
            task = self._inflight = asyncio.create_task(self._refresh(self._generation))
        # shield: отмена одного запроса не должна отменять общий refresh
        return await asyncio.shield(task)

    async def subscribe(self) -> None:
        """Следить за событиями других подов (только при общем store)."""
        if self._store is not None:
            await self._store.subscribe(self._store.events_channel(), self._on_event)

    async def _on_event(self, data: str) -> None:
        try:
            event = json.loads(data)
            kind = event.get("type")
        except (ValueError, TypeError, AttributeError):
            logger.warning("tool_cache.malformed_event")
            return
        if kind == "cache_invalidated" and event.get("server") == SHARED_KEY:
            self._drop()
        elif kind == "tools_updated" and self._elector is not None:
            if event.get("origin") != self._elector.pod_id:
                self._drop()

    def _is_follower(self) -> bool:
        return self._elector is not None and not self._elector.is_leader

    async def _fetch(self, generation: int) -> AggregatedTools:
        """Взять общий результат лидера или сделать собственный fan-out."""
        if self._store is not None and self._is_follower():
            shared = await self._store.get_tool_cache(SHARED_KEY)
            if shared:
                document = shared[0]
                return self._aggregator.publish_view(
                    document["per_server"], document["servers_ok"], document["servers_failed"]
                )
        aggregated = await self._aggregator.aggregate()
        if self._store is not None and not self._is_follower() and generation == self._generation:
            document = {
                "per_server": aggregated.per_server,
                "servers_ok": aggregated.servers_ok,
                "servers_failed": aggregated.servers_failed,
            }
            await self._store.set_tool_cache(SHARED_KEY, [document], self._shared_ttl)
            origin = self._elector.pod_id if self._elector is not None else ""
            await self._store.publish(
                self._store.events_channel(),
                json.dumps({"type": "tools_updated", "origin": origin}),
            )
        return aggregated

    async def _refresh(self, generation: int) -> CacheSnapshot:
        """Получить список инструментов и перестроить mapping/routes."""
        aggregated = await self._fetch(generation)

        descriptions = {
            str(tool.get("name", "")): str(tool.get("description", ""))
            for tool in aggregated.tools
            if isinstance(tool, dict)
        }
        mapping: dict[str, ToolEntry] = {}
        for exposed_name, (server_name, _original) in aggregated.routes.items():
            record = self._registry.get(server_name)
            mapping[exposed_name] = ToolEntry(
                server=server_name,
                url=str(record.url) if record is not None else "",
                description=descriptions.get(exposed_name, ""),
            )

        snapshot = CacheSnapshot(
            tools=aggregated.tools,
            mapping=mapping,
            routes=dict(aggregated.routes),
            servers_ok=list(aggregated.servers_ok),
            servers_failed=dict(aggregated.servers_failed),
            fetched_at=self._clock(),
        )
        if generation == self._generation:
            self._cache[_CACHE_KEY] = snapshot
            self._last_good = snapshot
        logger.debug(
            "tool_cache.refreshed",
            tools=len(snapshot.tools),
            servers_ok=snapshot.servers_ok,
            degraded=list(snapshot.servers_failed),
        )
        return snapshot

    def invalidate(self) -> int:
        """Ручная инвалидация (POST /admin/invalidate-cache). Возвращает число снятых записей."""
        cleared = len(self._cache)
        self._drop()
        return cleared

    def _drop(self) -> None:
        self._generation += 1
        self._inflight = None
        self._cache.clear()

    async def invalidate_everywhere(self) -> int:
        """Инвалидация на этом поде и, через общий store, на всех остальных."""
        cleared = self.invalidate()
        if self._store is not None:
            await self._store.invalidate_tool_cache(SHARED_KEY)
        return cleared

    def start(self) -> None:
        """Запускает фоновый poller (идемпотентно: повторный вызов — no-op)."""
        if self._task is not None:
            return
        self._task = asyncio.create_task(self._run())

    async def aclose(self) -> None:
        """Останавливает poller и дожидается его завершения (cancel-safe)."""
        task, self._task = self._task, None
        inflight, self._inflight = self._inflight, None
        for pending in (task, inflight):
            if pending is not None:
                pending.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await pending

    # --------------------------------------------------------------- internals --

    async def _run(self) -> None:
        """Цикл фонового обновления: sleep(interval) → refresh (ошибка не роняет цикл)."""
        while True:
            await self._sleeper(self._next_delay())
            try:
                await self.refresh()
            except Exception as exc:  # noqa: BLE001 — сбой фона ≠ падение шлюза
                logger.warning("tool_cache.background_refresh_failed", reason=str(exc))
