"""Тесты четвёртой волны аудита — блок 4 (низкоприоритетные улучшения).

  * 4.1 auth.py: условный запрос JWKS (ETag / If-None-Match) — дефолтный
      fetcher шлёт If-None-Match из последнего полного ответа; 304 Not Modified
      не перепарсивает документ, а только продлевает TTL; force_refresh на 304
      возвращает False (ключи те же — повторный поиск kid бессмысленен);
      legacy-контракт Callable[[], Awaitable[dict]] работает как прежде;
  * 4.2 backends.py: MemoryTTLCache хранит (key_hash, value, expires_at) —
      хэш в записи совпадает с hash(key) и детерминированно выбирает shard;
  * 4.3 executor.py: lambda в retry_async заменена именованным методом
      _do_exchange() — делегирование и retry-повторы сохранены.

Интеграционная проверка (критерии приёмки):
  * RATE_LIMIT_BACKEND=redis собирается без AttributeError (.redis_client для
    readiness-пробы, check() end-to-end через stub RespClient);
  * загрузка спеки по URL не блокирует event loop — /health отвечает, пока
    load_spec ждёт сеть;
  * /ready → 503 при открытом CircuitBreaker (реестр FIX(S3)).

Security-покрытия приёмки (поддельные X-Forwarded-For, токен с будущим nbf,
client_id со спецсимволами) закрыты волнами 2–3: test_wave2_acceptance.py и
test_wave3_fixes.py; гоночные тесты CircuitBreaker — test_race_conditions.py
и test_wave3_fixes.py.

Примечание про respx: моки httpx — httpx.MockTransport/ASGITransport (конвенция
репозитория, см. test_wave2_acceptance.py): respx в dev-зависимостях нет, а
ограничение волны запрещает новые внешние зависимости.

asyncio_mode=auto (pyproject.toml) — декораторы не нужны.
"""

import asyncio
import time
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from mcp_gateway.auth import JwksCache, JwksFetchResult, _default_jwks_fetcher
from mcp_gateway.backends import MemoryTTLCache, RedisRateLimiter, build_rate_limiter_backend
from mcp_gateway.config import Settings
from mcp_gateway.executor import DownstreamExecutor
from mcp_gateway.health import get_health_router
from mcp_gateway.ratelimit import RateLimiter
from mcp_gateway.resilience import CircuitBreaker, CircuitBreakerRegistry
from mcp_gateway.service_policy import ServicePolicy
from mcp_gateway.spec_loader import load_spec
from mcp_gateway.token_exchange import ServiceToken
from tests.conftest import _b64url


def _settings(**overrides: Any) -> Settings:
    return Settings(_env_file=None, auth_enabled=False, **overrides)  # type: ignore[call-arg]


# --- 4.1 JwksCache: ETag / If-None-Match -------------------------------------------


async def test_default_jwks_fetcher_sends_if_none_match() -> None:
    """Дефолтный fetcher: первый GET полный, второй — If-None-Match → 304."""
    seen: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("if-none-match"))
        if request.headers.get("if-none-match") == '"v1"':
            return httpx.Response(304)
        return httpx.Response(
            200,
            json={"keys": [{"kty": "RSA", "kid": "k1"}]},
            headers={"ETag": '"v1"'},
        )

    fetcher = _default_jwks_fetcher(
        "https://idp.test/.well-known/jwks.json", transport=httpx.MockTransport(handler)
    )
    first = await fetcher()
    assert isinstance(first, JwksFetchResult)
    assert first.data is not None and first.etag == '"v1"'

    second = await fetcher('"v1"')
    assert second.data is None  # 304 — ключи не изменились
    assert seen == [None, '"v1"']  # заголовок уходит только при известном etag


async def test_default_jwks_fetcher_zero_arg_call_compatible() -> None:
    """Legacy-совместимость: fetcher'ы можно вызывать и без аргументов."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"keys": []}, headers={"ETag": '"v9"'})

    fetcher = _default_jwks_fetcher("https://idp.test/jwks", transport=httpx.MockTransport(handler))
    result = await fetcher()  # type: ignore[call-arg] — legacy-вызов без etag
    assert result.data == {"keys": []}
    assert result.etag == '"v9"'


class _EtagStubFetcher:
    """ETag-aware заглушка: полный ответ с ETag '"v1"', далее 304 до ротации."""

    supports_etag = True

    def __init__(self, jwks: dict[str, Any]) -> None:
        self._jwks = jwks
        self.seen_etags: list[str | None] = []
        self.rotate_to: dict[str, Any] | None = None

    async def __call__(self, etag: str | None = None) -> JwksFetchResult:
        self.seen_etags.append(etag)
        if etag == '"v1"' and self.rotate_to is None:
            return JwksFetchResult(data=None, etag=etag)  # 304 Not Modified
        data = self.rotate_to if self.rotate_to is not None else self._jwks
        etag_value = '"v2"' if self.rotate_to is not None else '"v1"'
        return JwksFetchResult(data=data, etag=etag_value)


async def test_force_refresh_304_keeps_keys_and_returns_false(
    jwks: dict[str, Any],
) -> None:
    """FIX(4.1): force_refresh на 304 — ключи те же, возвращает False."""
    fetcher = _EtagStubFetcher(jwks)
    cache = JwksCache(fetcher, ttl_seconds=300.0)
    assert len(await cache.keys()) == 1
    # FIX: после keys() в кэше уже лежит ETag '"v1"', поэтому первый
    # force_refresh отправит If-None-Match и получит 304 → ключи не изменились
    # → возвращает False (докстринг 4.1), а не True.
    assert await cache.force_refresh() is False  # 304: ключи те же, ETag '"v1"'

    cache._last_force_at = 0.0  # noqa: SLF001 — обход min-interval'а (N9)
    assert await cache.force_refresh() is False  # 304: ключи не изменились
    assert fetcher.seen_etags[-1] == '"v1"'  # If-None-Match отправлен
    assert len(await cache.keys()) == 1  # ключи остались в кэше


async def test_force_refresh_rotation_picks_new_keys(
    jwks: dict[str, Any], other_rsa_keypair: Any
) -> None:
    """FIX(4.1): ETag сменился → полный ответ, новый kid подхвачен."""
    numbers = other_rsa_keypair.public_key().public_numbers()
    rotated_jwk = {
        "kty": "RSA",
        "kid": "rotated-key",
        "use": "sig",
        "alg": "RS256",
        "n": _b64url(numbers.n),
        "e": _b64url(numbers.e),
    }
    fetcher = _EtagStubFetcher(jwks)
    cache = JwksCache(fetcher, ttl_seconds=300.0)
    await cache.keys()

    cache._last_force_at = 0.0  # noqa: SLF001 — обход min-interval'а (N9)
    fetcher.rotate_to = {"keys": [*jwks["keys"], rotated_jwk]}
    assert await cache.force_refresh() is True  # полный ответ с новым ETag
    kids = {entry.kid for entry in await cache.entries()}
    assert "rotated-key" in kids


async def test_ensure_fresh_uses_conditional_request(jwks: dict[str, Any]) -> None:
    """FIX(4.1): истечение TTL → _ensure_fresh тоже шлёт If-None-Match (304)."""
    fetcher = _EtagStubFetcher(jwks)
    cache = JwksCache(fetcher, ttl_seconds=300.0)
    await cache.keys()

    cache._expires_at = 0.0  # noqa: SLF001 — принудительное истечение TTL
    entries = await cache.entries()
    assert len(entries) == 1  # ключи те же (304 не перепарсил документ)
    assert fetcher.seen_etags[-1] == '"v1"'


async def test_legacy_dict_fetcher_backward_compatible(jwks: dict[str, Any]) -> None:
    """Legacy-контракт Callable[[], Awaitable[dict]] — без ETag, True при refresh."""
    calls = {"n": 0}

    async def fetch() -> dict[str, Any]:
        calls["n"] += 1
        return jwks

    cache = JwksCache(fetch, ttl_seconds=300.0)
    assert len(await cache.keys()) == 1
    assert await cache.force_refresh() is True
    assert cache._etag is None  # noqa: SLF001 — legacy-fetcher не даёт ETag
    assert calls["n"] == 2


# --- 4.2 MemoryTTLCache: кэширование хэша ключа -------------------------------------


async def test_memory_cache_entry_stores_key_hash() -> None:
    """FIX(4.2): запись — тройка (key_hash, value, expires_at); хэш === hash(key)."""
    cache = MemoryTTLCache()
    await cache.set("agent-1", "v", ttl_seconds=60)
    entry = cache._data["agent-1"]  # noqa: SLF001 — структура записи
    key_hash, value, expires_at = entry
    assert key_hash == hash("agent-1")
    assert value == "v"
    assert expires_at > time.monotonic()


async def test_memory_cache_stored_hash_matches_shard() -> None:
    """FIX(4.2): хэш в записи детерминированно выбирает тот же shard после шторма."""
    cache = MemoryTTLCache(max_entries=32)

    async def op(i: int) -> None:
        key = f"k{i}"
        if i % 4 == 0:
            await cache.delete(key)
        else:
            await cache.set(key, f"v{i}", ttl_seconds=60)
            assert await cache.get(key) == f"v{i}"

    await asyncio.gather(*(op(i) for i in range(96)))

    for key, entry in cache._data.items():  # noqa: SLF001 — структура записи
        key_hash, _value, _expires_at = entry
        assert key_hash == hash(key)
        # Shard из сохранённого хэша === shard из свежего вычисления.
        assert cache._locks[cache._shard_index(key_hash)] is cache._lock_for(key)  # noqa: SLF001


# --- 4.3 executor: именованный метод _do_exchange() ---------------------------------


class _StubExchange:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, tuple[str, ...], str | None]] = []

    async def get_service_token(
        self,
        subject_token: str,
        audience: str,
        scopes: Any,
        *,
        tenant: str | None = None,
    ) -> ServiceToken:
        self.calls.append((subject_token, audience, tuple(scopes), tenant))
        return ServiceToken(access_token="svc-token", expires_at=time.time() + 300)


class _FlakyExchange:
    """Первая попытка — транспортная ошибка, вторая — успех."""

    def __init__(self) -> None:
        self.calls = 0

    async def get_service_token(
        self,
        subject_token: str,
        audience: str,
        scopes: Any,
        *,
        tenant: str | None = None,
    ) -> ServiceToken:
        self.calls += 1
        if self.calls == 1:
            raise httpx.ConnectError("idp down")
        return ServiceToken(access_token="svc-token", expires_at=time.time() + 300)


def _policy(**overrides: Any) -> ServicePolicy:
    defaults: dict[str, Any] = {
        "name": "orders",
        "base_url": "https://orders.test",
        "audience": "orders-api",
    }
    defaults.update(overrides)
    return ServicePolicy(**defaults)


async def test_do_exchange_named_method_delegates() -> None:
    """FIX(4.3): _do_exchange — именованный метод; делегирует exchange'у."""
    exchange = _StubExchange()
    executor = DownstreamExecutor(_policy(), exchange)  # type: ignore[arg-type]
    token = await executor._do_exchange("subj", ("orders.read",), tenant="t1")  # noqa: SLF001
    assert token.access_token == "svc-token"
    subject, audience, scopes, tenant = exchange.calls[0]
    assert (subject, audience, scopes, tenant) == ("subj", "orders-api", ("orders.read",), "t1")
    await executor.aclose()


async def test_service_token_retries_via_named_exchange() -> None:
    """FIX(4.3): retry через functools.partial(_do_exchange) сохранён."""
    exchange = _FlakyExchange()
    executor = DownstreamExecutor(_policy(max_retries=1), exchange)  # type: ignore[arg-type]
    token = await executor._service_token("subj", ("orders.read",))  # noqa: SLF001
    assert token.access_token == "svc-token"
    assert exchange.calls == 2  # транспортная ошибка повторена именованным методом
    await executor.aclose()


# --- Интеграция: RATE_LIMIT_BACKEND=redis без AttributeError ------------------------


class _FakeEvalClient:
    """Заглушка RespClient для redis-бэкенда: eval + ping (readiness-проба)."""

    def __init__(self) -> None:
        self.counters: dict[str, int] = {}

    async def eval(self, script: str, numkeys: int, *args: object) -> int:
        assert numkeys == 1
        key = str(args[0])
        self.counters[key] = self.counters.get(key, 0) + 1
        return self.counters[key]

    async def ping(self) -> bool:
        return True


def test_rate_limit_redis_backend_wiring() -> None:
    """build → RedisRateLimiter с .redis_client (без AttributeError в /ready)."""
    settings = _settings(
        rate_limit_backend="redis", redis_url="redis://cache.internal:6379/0"
    )
    backend = build_rate_limiter_backend(settings)
    assert isinstance(backend, RedisRateLimiter)
    # health._provide_redis_client делает ровно этот getattr — регрессия на
    # AttributeError при миграции redis-py → RespClient.
    client = getattr(backend, "redis_client")
    assert client is not None


async def test_rate_limit_redis_check_end_to_end() -> None:
    """RateLimiter(redis=fake).check — путь RESP-клиента без AttributeError."""
    limiter = RateLimiter(limit=2, window_seconds=60.0, redis=_FakeEvalClient())
    assert (await limiter.check("agent-1")).allowed is True
    assert (await limiter.check("agent-1")).allowed is True
    assert (await limiter.check("agent-1")).allowed is False


# --- Интеграция: спека по URL не блокирует event loop -------------------------------


async def test_spec_url_load_does_not_block_event_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """FIX(async-spec): медленная загрузка спеки по URL не замораживает loop —
    /health отвечает, пока load_spec ждёт сеть (ранее блокировал весь gateway)."""
    spec_doc = {
        "openapi": "3.0.3",
        "info": {"title": "t", "version": "1"},
        "paths": {},
    }

    async def slow_handler(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(0.3)  # медленный spec-сервер
        return httpx.Response(200, json=spec_doc)

    transport = httpx.MockTransport(slow_handler)

    # FIX(recursion): оригинальный класс сохраняем ДО monkeypatch — иначе
    # fake_client_factory, обращаясь к httpx.AsyncClient (уже заменённому на
    # саму фабрику), вызывал бы себя рекурсивно → RecursionError.
    original_async_client = httpx.AsyncClient

    def fake_client_factory(**kwargs: Any) -> httpx.AsyncClient:
        kwargs.pop("timeout", None)
        kwargs.setdefault("transport", transport)
        return original_async_client(timeout=5.0, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", fake_client_factory)

    settings = _settings(openapi_spec_url="https://spec.test/openapi.json")
    app = FastAPI()
    app.include_router(get_health_router(spec_ready=lambda: True, checks_cache_ttl=0.0))

    load_task = asyncio.create_task(load_spec(settings))
    await asyncio.sleep(0.05)  # даём load_spec дойти до сетевого ожидания

    t0 = time.monotonic()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as health:
        response = await health.get("/health")
    elapsed = time.monotonic() - t0

    assert response.status_code == 200
    # Loop не заблокирован на все 0.3s ожидания спеки — /health ответил сразу.
    assert elapsed < 0.25, f"event loop блокировался: /health занял {elapsed:.3f}s"
    parsed = await load_task
    assert parsed["openapi"] == "3.0.3"


# --- Интеграция: /ready → 503 при открытом CircuitBreaker ---------------------------


async def test_ready_503_when_breaker_open() -> None:
    """Критерий приёмки: open-breaker в реестре → /ready 503 (K8s drain)."""
    registry = CircuitBreakerRegistry()
    breaker = CircuitBreaker(name="orders", failure_threshold=1, recovery_timeout=30.0)
    registry.register(breaker)

    async def failing() -> str:
        raise httpx.ConnectError("boom")

    with pytest.raises(httpx.ConnectError):
        await breaker.call(failing)
    assert breaker.state == "open"

    app = FastAPI()
    app.include_router(get_health_router(spec_ready=lambda: True, breaker_registry=registry))
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get("/ready")

    assert response.status_code == 503
    body = response.json()
    assert body["status"] == "not_ready"
    assert "orders" in body["error"]  # имя открытого breaker'а в диагностике
