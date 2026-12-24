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
  * ручная инвалидация — ``invalidate()`` / ``POST /admin/invalidate-cache``
    (например, после изменения реестра или деплоя mcp-server).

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
import time
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

import structlog
from cachetools import TTLCache

from services.aggregator import AggregatedTools, ToolsAggregator
from services.registry import ServiceRegistry

logger = structlog.get_logger("mcp_gateway.tool_cache")

_CACHE_KEY = "snapshot"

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
    ) -> None:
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
            if cached is not None:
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

    async def refresh(self) -> CacheSnapshot:
        """Один полный fan-out ``tools/list`` + перестроение mapping/routes."""
        aggregated: AggregatedTools = await self._aggregator.aggregate()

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
        self._cache.clear()
        return cleared

    def start(self) -> None:
        """Запускает фоновый poller (идемпотентно: повторный вызов — no-op)."""
        if self._task is not None:
            return
        self._task = asyncio.create_task(self._run())

    async def aclose(self) -> None:
        """Останавливает poller и дожидается его завершения (cancel-safe)."""
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    # --------------------------------------------------------------- internals --

    async def _run(self) -> None:
        """Цикл фонового обновления: sleep(interval) → refresh (ошибка не роняет цикл)."""
        while True:
            await self._sleeper(self._refresh_interval_s)
            try:
                await self.refresh()
            except Exception as exc:  # noqa: BLE001 — сбой фона ≠ падение шлюза
                logger.warning("tool_cache.background_refresh_failed", reason=str(exc))
