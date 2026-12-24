"""Factory binding :class:`Settings` to a concrete :class:`StateStore`.

Usage in the app lifespan::

    app.state.state_store = await create_state_store(settings)
    ...
    await state_store.close()  # graceful shutdown
"""

from __future__ import annotations

import structlog

from core.config import Settings
from core.state_store.base import StateStore
from core.state_store.memory import InMemoryStateStore
from core.state_store.redis import RedisStateStore

logger = structlog.get_logger("mcp_gateway.state_store")


async def create_state_store(settings: Settings) -> StateStore:
    """Instantiate the store selected by ``settings.state_store_mode``.

    Raises:
        ValueError: when mode is ``redis`` but ``redis_url`` is not set.
    """
    if settings.state_store_mode == "redis":
        if not settings.redis_url:
            raise ValueError("redis_url is required when state_store_mode='redis'")
        store = await RedisStateStore.create(settings)
        logger.info("state_store.created", mode="redis")
        return store
    logger.info("state_store.created", mode="memory")
    return InMemoryStateStore(settings)
