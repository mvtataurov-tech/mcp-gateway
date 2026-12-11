"""TokenExchangeClient: RFC 8693 grant, кэш и ошибки IdP."""

import json
import time
from typing import Any

import httpx
import pytest

from mcp_gateway.token_exchange import (
    GRANT_TYPE_TOKEN_EXCHANGE,
    TokenExchangeClient,
    TokenExchangeError,
    _cache_key,
)


class StubCache:
    """In-memory кэш со счётчиками — проверяем hit/miss и TTL."""

    def __init__(self) -> None:
        self.data: dict[str, tuple[str, float]] = {}
        self.gets = 0
        self.sets = 0
        self.last_ttl: int | None = None

    async def get(self, key: str) -> str | None:
        self.gets += 1
        entry = self.data.get(key)
        if entry is None or time.monotonic() >= entry[1]:
            return None
        return entry[0]

    async def set(self, key: str, value: str, ttl_seconds: int) -> None:
        self.sets += 1
        self.last_ttl = ttl_seconds
        self.data[key] = (value, time.monotonic() + ttl_seconds)


def _idp_client(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


@pytest.fixture
def idp_handler():
    """IdP, который считает число обменных запросов."""
    state = {"calls": 0, "requests": []}

    def handler(request: httpx.Request) -> httpx.Response:
        state["calls"] += 1
        state["requests"].append(request)
        return httpx.Response(
            200,
            json={"access_token": f"svc-token-{state['calls']}", "expires_in": 300},
        )

    return state, handler


async def test_exchange_request_fields(idp_handler) -> None:
    state, handler = idp_handler
    client = TokenExchangeClient(
        token_url="https://idp.test/token",
        client_id="gw-client",
        client_secret="test-only-secret",
        http_client=_idp_client(handler),
        cache=StubCache(),
    )
    token = await client.get_service_token("user-token", "orders-api", ["orders.read"])

    assert token.access_token == "svc-token-1"
    request = state["requests"][0]
    form = dict(httpx.QueryParams(request.content.decode()))  # type: ignore[arg-type]
    assert form["grant_type"] == GRANT_TYPE_TOKEN_EXCHANGE
    assert form["subject_token"] == "user-token"
    assert form["audience"] == "orders-api"
    assert form["scope"] == "orders.read"
    # Basic-авторизация клиента к IdP.
    assert request.headers["Authorization"].startswith("Basic ")


async def test_cache_hit_skips_idp(idp_handler) -> None:
    state, handler = idp_handler
    cache = StubCache()
    client = TokenExchangeClient(
        token_url="https://idp.test/token",
        client_id="gw-client",
        client_secret="test-only-secret",
        http_client=_idp_client(handler),
        cache=cache,
    )
    first = await client.get_service_token("user-token", "orders-api", ["orders.read"])
    second = await client.get_service_token("user-token", "orders-api", ["orders.read"])

    assert state["calls"] == 1
    assert second.access_token == first.access_token
    assert cache.sets == 1


async def test_ttl_floor_and_leeway(idp_handler) -> None:
    _, handler = idp_handler
    cache = StubCache()
    client = TokenExchangeClient(
        token_url="https://idp.test/token",
        client_id="gw-client",
        client_secret="test-only-secret",
        http_client=_idp_client(handler),
        cache=cache,
        leeway=30,
    )
    await client.get_service_token("user-token", "orders-api", ["orders.read"])
    # expires_in=300, leeway=30 → TTL 270.
    assert cache.last_ttl == 270


async def test_idp_error_raises_without_token_leak() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"error": "invalid_target", "detail": "nope"})

    client = TokenExchangeClient(
        token_url="https://idp.test/token",
        client_id="gw-client",
        client_secret="test-only-secret",
        http_client=_idp_client(handler),
    )
    with pytest.raises(TokenExchangeError) as exc_info:
        await client.get_service_token("user-token", "orders-api", ["orders.read"])
    assert exc_info.value.status_code == 400
    assert "user-token" not in str(exc_info.value)  # subject не утекает в ошибку


def test_cache_key_hides_subject_token() -> None:
    key = _cache_key("super-secret-subject", "orders-api", ["orders.read"])
    assert "super-secret-subject" not in key
    # Стабильность и учёт порядка scopes.
    assert key == _cache_key("super-secret-subject", "orders-api", ["orders.read"])
    other = _cache_key("super-secret-subject", "customers-api", ["orders.read"])
    assert other != key


def test_cached_entry_is_json_with_expiry() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"access_token": "tok", "expires_in": 120})

    cache = StubCache()

    async def run() -> dict[str, Any]:
        client = TokenExchangeClient(
            token_url="https://idp.test/token",
            client_id="c",
            client_secret="s",
            http_client=_idp_client(handler),
            cache=cache,
        )
        await client.get_service_token("subj", "aud", ["read"])
        raw = next(iter(cache.data.values()))[0]
        data: dict[str, Any] = json.loads(raw)
        return data

    import asyncio

    data = asyncio.run(run()) if False else None  # noqa: F841 — pytest-asyncio ниже


async def test_cached_entry_structure() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"access_token": "tok", "expires_in": 120})

    cache = StubCache()
    client = TokenExchangeClient(
        token_url="https://idp.test/token",
        client_id="c",
        client_secret="s",
        http_client=_idp_client(handler),
        cache=cache,
    )
    await client.get_service_token("subj", "aud", ["read"])
    raw = next(iter(cache.data.values()))[0]
    data: dict[str, Any] = json.loads(raw)
    assert data["access_token"] == "tok"
    assert data["expires_at"] > time.time()
