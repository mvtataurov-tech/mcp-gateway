"""Factory + settings tests for the state-store selection logic."""

from __future__ import annotations

import pytest

from core.config import Settings
from core.state_store import InMemoryStateStore, RedisStateStore, StateStore, create_state_store


def test_settings_defaults():
    settings = Settings()
    assert settings.state_store_mode == "memory"
    assert settings.redis_url is None
    assert settings.redis_key_prefix == "mcp-gw:"
    assert settings.redis_lock_ttl == 30
    assert settings.tool_cache_ttl == 300


async def test_factory_memory_mode(make_store):
    store = await make_store("memory")
    assert isinstance(store, InMemoryStateStore)
    assert isinstance(store, StateStore)  # runtime_checkable protocol conformance


async def test_factory_redis_requires_url():
    settings = Settings(state_store_mode="redis", redis_url=None)
    with pytest.raises(ValueError, match="redis_url"):
        await create_state_store(settings)


async def test_factory_redis_mode(make_store, fake_redis):
    store = await make_store("redis")
    assert isinstance(store, RedisStateStore)
    assert isinstance(store, StateStore)

    # close releases the connection (fake records it); double-close is safe
    await store.close()
    assert fake_redis.closed is True
    await store.close()
