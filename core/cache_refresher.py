""":class:`LocalCacheRefresher` — per-pod local caches kept fresh by pub/sub.

Every pod serves reads (registry lookups, tool lists) from process-local
dicts for latency; the elected leader (and any writer) publishes events on
the store's channel and each pod applies them here:

  * ``registry_changed``      → full re-read of the registry from the store;
  * ``cache_invalidated``     → re-read that server's tool list from the store;
  * anything else (e.g. ``leader_changed``, ``jwks_refreshed``) → counted and
    ignored — future handlers can register against these types.

The refresher is a pure *consumer*: it subscribes to ``store.events_channel()``
and never writes, so all pods converge on the same view regardless of which
pod produced the change. Observability:
  * ``mcp_gateway_pubsub_events_total{type}`` — every received event;
  * ``mcp_gateway_local_cache_size{type=registry|tools}`` — current sizes.
"""

from __future__ import annotations

import json
from typing import Any

import structlog
from prometheus_client import Counter, Gauge

from core.observability import REGISTRY
from core.state_store.base import Service, StateStore, ToolList

logger = structlog.get_logger("mcp_gateway.cache_refresher")

PUBSUB_EVENTS_TOTAL = Counter(
    "mcp_gateway_pubsub_events_total",
    "Cross-pod pub/sub events received by this pod, by event type",
    ["type"],
    registry=REGISTRY,
)
LOCAL_CACHE_SIZE = Gauge(
    "mcp_gateway_local_cache_size",
    "Entries currently held in the pod-local caches",
    ["type"],
    registry=REGISTRY,
)


class LocalCacheRefresher:
    """Каждый под держит локальный кэш для быстрого чтения.

    Обновляется через Pub/Sub нотификации от лидера (и любых других писателей).
    """

    def __init__(self, state_store: StateStore) -> None:
        self._store = state_store
        self.local_registry: dict[str, Service] = {}
        self.local_tools_cache: dict[str, ToolList | None] = {}

    # -------------------------------------------------------------- lifecycle --
    async def start(self) -> None:
        """Subscribe to the store's events channel (call once per pod)."""
        await self._store.subscribe(self._store.events_channel(), self._on_message)
        logger.info("cache_refresher.started", channel=self._store.events_channel())

    # ------------------------------------------------------------ event intake --
    async def _on_message(self, data: str) -> None:
        try:
            event = json.loads(data)
        except (json.JSONDecodeError, TypeError):
            logger.warning("cache_refresher.malformed_event", raw=str(data)[:120])
            return
        if not isinstance(event, dict):
            logger.warning("cache_refresher.event_not_object")
            return
        PUBSUB_EVENTS_TOTAL.labels(type=str(event.get("type"))).inc()
        await self.on_event(event)

    async def on_event(self, event: dict[str, Any]) -> None:
        """Apply one parsed event to the local caches."""
        kind = event.get("type")
        if kind == "registry_changed":
            # Перечитываем из StateStore (Redis или memory)
            self.local_registry = await self._store.get_registry()
            LOCAL_CACHE_SIZE.labels(type="registry").set(len(self.local_registry))
        elif kind == "cache_invalidated":
            server = event.get("server")
            if server is None:
                logger.warning("cache_refresher.invalidation_without_server")
                return
            tools = await self._store.get_tool_cache(server)
            self.local_tools_cache[server] = tools
            LOCAL_CACHE_SIZE.labels(type="tools").set(len(self.local_tools_cache))
        else:
            logger.debug("cache_refresher.event_ignored", type=kind)

    # ------------------------------------------------------------------- reads --
    def get_registry_snapshot(self) -> dict[str, Service]:
        """Fast local read of the registry (no store round-trip)."""
        return dict(self.local_registry)

    def get_tools(self, server_name: str) -> ToolList | None:
        """Fast local read of one server's cached tool list."""
        return self.local_tools_cache.get(server_name)
