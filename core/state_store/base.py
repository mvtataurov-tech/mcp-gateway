"""``StateStore`` — the shared-state contract of the gateway (week 12).

The server registry is **not** shared state: the configuration
(``MCP_GW_MCP_SERVERS``) is identical on every pod. What pods do share through
this protocol:

  * the tool list fetched by the leader (and its invalidation);
  * rate-limit counters;
  * the leader lock;
  * the cross-pod notification channel.

Two implementations ship with the gateway:

  * :class:`~core.state_store.memory.InMemoryStateStore` — single-pod, zero
    infrastructure (pub/sub degrades to a local queue for interface parity);
  * :class:`~core.state_store.redis.RedisStateStore` — multi-pod shared state.

``ToolList`` is the wire-format ``tools/list`` payload stored under one key.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, Protocol, runtime_checkable

#: Wire-format ``tools/list`` payload of a single downstream server.
ToolList = list[dict[str, Any]]


@runtime_checkable
class StateStore(Protocol):
    """Shared gateway state: tool cache, rate limits, locks, pub/sub."""

    # ------------------------------------------------------------ tool cache --
    async def get_tool_cache(self, server_name: str) -> ToolList | None:
        """Cached ``tools/list`` for a server, or None on miss/expiry."""
        ...

    async def set_tool_cache(self, server_name: str, tools: ToolList, ttl: int) -> None:
        """Cache the tool list with an explicit TTL (seconds)."""
        ...

    async def invalidate_tool_cache(self, server_name: str) -> None:
        """Drop the cached tool list of a server."""
        ...

    # ------------------------------------------------------------ rate limit --
    async def check_rate_limit(self, key: str, limit: int, window: int) -> bool:
        """Sliding-window limiter; True when allowed. Rejected hits are not counted."""
        ...

    # ----------------------------------------------------------------- locks --
    async def acquire_lock(self, name: str, ttl: int) -> bool:
        """Non-blocking mutual exclusion across pods; True when acquired."""
        ...

    async def renew_lock(self, name: str, ttl: int) -> bool:
        """Extend a held lock (leader heartbeat); False when ownership is lost.

        Ownership is verified against the token stored at acquire time, so a
        lock that expired and was re-acquired by another pod does not renew.
        """
        ...

    async def release_lock(self, name: str) -> None:
        """Release a held lock; releasing an unheld/unknown lock is a no-op."""
        ...

    # --------------------------------------------------------------- pub/sub --
    def events_channel(self) -> str:
        """Canonical cross-pod notification channel (cache/leader)."""
        ...

    async def publish(self, channel: str, message: str) -> None:
        """Broadcast a message to all subscribers of the channel."""
        ...

    async def subscribe(self, channel: str, callback: Callable[[str], object]) -> None:
        """Register a callback invoked with every message on the channel.

        The callback may be sync or async; both are supported by every store.
        """
        ...

    # -------------------------------------------------------------- lifecycle --
    async def close(self) -> None:
        """Release resources (pump tasks, connections). Idempotent."""
        ...
