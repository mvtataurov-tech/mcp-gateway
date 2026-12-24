"""``StateStore`` — the shared-state contract of the gateway (week 12).

Multi-pod motivation: in single-pod mode every pod keeps its own registry,
tool cache, rate-limit counters and locks *in process*. As soon as the
gateway runs behind a Service with ``replicas > 1``, that state diverges:

  * an admin hot-add on pod A is invisible to pod B;
  * per-pod rate limits multiply the effective limit by the replica count;
  * two pods may run the same background job (no mutual exclusion);
  * cache invalidation must be broadcast to every replica.

The :class:`StateStore` protocol hides where that state lives. Two
implementations ship with the gateway:

  * :class:`~core.state_store.memory.InMemoryStateStore` — single-pod, zero
    infrastructure (pub/sub degrades to a local queue for interface parity);
  * :class:`~core.state_store.redis.RedisStateStore` — multi-pod shared state.

Week 14 additions: :meth:`renew_lock` (leader-election heartbeat) and
:meth:`events_channel` (the canonical cross-pod notification channel).

Type aliases:
  * ``Service``  — a registry entry (:class:`services.registry.ServerRecord`);
  * ``ToolList`` — the wire-format ``tools/list`` payload for one server.
"""

from __future__ import annotations

from typing import Any, Callable, Optional, Protocol, runtime_checkable

from services.registry import ServerRecord

#: A registry entry (static config + cached runtime metadata).
Service = ServerRecord

#: Wire-format ``tools/list`` payload of a single downstream server.
ToolList = list[dict[str, Any]]


@runtime_checkable
class StateStore(Protocol):
    """Shared gateway state: registry, tool cache, rate limits, locks, pub/sub."""

    # ------------------------------------------------------------- registry --
    async def get_registry(self) -> dict[str, Service]:
        """All registered services keyed by name."""
        ...

    async def set_service(self, service: Service) -> None:
        """Add or replace a single service in the registry."""
        ...

    async def remove_service(self, name: str) -> None:
        """Remove a service; missing names are a no-op."""
        ...

    # ------------------------------------------------------------ tool cache --
    async def get_tool_cache(self, server_name: str) -> Optional[ToolList]:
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
        """Sliding-window limiter; True when the request is allowed."""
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
        """Canonical cross-pod notification channel (registry/cache/leader)."""
        ...

    async def publish(self, channel: str, message: str) -> None:
        """Broadcast a message to all subscribers of the channel."""
        ...

    async def subscribe(self, channel: str, callback: Callable) -> None:
        """Register a callback invoked with every message on the channel.

        The callback may be sync or async; both are supported by every store.
        """
        ...

    # -------------------------------------------------------------- lifecycle --
    async def close(self) -> None:
        """Release resources (pump tasks, connections). Idempotent."""
        ...
