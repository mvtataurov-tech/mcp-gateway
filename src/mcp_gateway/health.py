"""Health check эндпоинты.

- ``GET /health`` — liveness процесса: отдаёт 200 всегда; Redis НЕ проверяет
  никогда (иначе рестарт Redis ронял бы pod'ы по liveness).
- ``GET /ready``  — readiness: только обязательные зависимости текущего режима:
    * OpenAPI-спека загружена (или смонтированы сервисы);
    * Circuit Breakers (FIX(S3)) — если передан breaker_registry и любой
      breaker в состоянии open (downstream не восстанавливается) → 503, pod
      выводится из балансировки K8s; half_open probe отказом не считается;
    * JWKS/IdP — если передан jwks_probe;
    * Redis — ТОЛЬКО если какой-то backend=redis (TOKEN_CACHE_BACKEND или
      RATE_LIMIT_BACKEND). В Redis-free baseline (memory/local/off) Redis
      не проверяется и не требуется.

Downstream-сервисы живым вызовом НЕ пингуются: их состояние видно через
gauge circuit_breaker в /metrics и агрегируется в /ready по реестру
CircuitBreakerRegistry (in-memory, без сетевых проб) — иначе readiness-пробы
роняли бы боевой API. Результаты проверок кэшируются на ``checks_cache_ttl``
секунд.

Redis-проба (FIX(3.3)): при переданном ``redis_client_provider`` пингуется
УЖЕ ОТКРЫТОЕ соединение state-бэкенда (RedisTokenCache/RedisRateLimiter —
по одному RespClient на процесс; ping безопасен конкурентно с командами
бэкенда, т.к. идёт под тем же локом клиента) и НЕ закрывается — соединение
принадлежит бэкенду. Без провайдера (внешний ``server=``, тесты) — legacy-
путь: отдельное RespClient-соединение на проверку, ping, aclose() в finally.
Пакет ``redis`` не нужен ни там, ни там (resp_client.py).
"""

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Collection
from typing import Any, Protocol

from fastapi import APIRouter
from fastapi.responses import JSONResponse

from .backends import redis_required_by_backends
from .config import get_settings
from .resilience import CircuitBreakerRegistry
from .resp_client import RespClient

logger = logging.getLogger(__name__)


class _RedisPinger(Protocol):
    """Минимальный контракт readiness-пробы Redis (RespClient или заглушка)."""

    async def ping(self) -> bool: ...


class _CheckCache:
    """Кэш результата проверок: повторный прогон не чаще раза в TTL.

    FIX(N1): кэшируем и результат, и HTTP-статус (ready→200, not_ready→503).
    FIX(N17): asyncio.Lock + double-check — параллельные /ready не запускают
    пробы одновременно (первый прогон, остальные ждут и берут кэш).
    """

    def __init__(self, ttl_seconds: float) -> None:
        self._ttl = max(0.0, ttl_seconds)
        self._checked_at: float | None = None
        self._result: dict[str, Any] | None = None
        self._status_code: int = 200
        self._lock = asyncio.Lock()

    def fresh(self) -> bool:
        return (
            self._result is not None
            and self._checked_at is not None
            and (time.monotonic() - self._checked_at) < self._ttl
        )

    def store(self, result: dict[str, Any], status_code: int) -> None:
        self._result = result
        self._status_code = status_code
        self._checked_at = time.monotonic()

    @property
    def result(self) -> dict[str, Any] | None:
        return self._result

    @property
    def status_code(self) -> int:
        return self._status_code

    @property
    def lock(self) -> asyncio.Lock:
        return self._lock


def _base(name: str) -> str:
    """Имя сервиса без суффикса breaker'а (``billing:http`` → ``billing``; FIX(audit3-7))."""
    return name.split(":", 1)[0]


def get_health_router(
    spec_ready: Callable[[], bool] | None = None,
    *,
    jwks_probe: Callable[[], Awaitable[None]] | None = None,
    breaker_registry: CircuitBreakerRegistry | None = None,
    checks_cache_ttl: float = 10.0,
    redis_client_provider: Callable[[], _RedisPinger | None] | None = None,
    required_services: Collection[str] | None = None,
    verbose_errors: bool = True,
) -> APIRouter:
    """Роутер /health + /ready без глобального состояния.

    Проверку спеки передают колбэком из ``create_app()``; JWKS-пробу —
    фабрикой там же (только если MCP_OIDC_JWKS_URL настроен).

    FIX(S3): ``breaker_registry`` — реестр circuit breaker'ов процесса;
    при любом breaker'е в состоянии open /ready отдаёт 503, и Kubernetes
    выводит pod из балансировки, пока downstream-сервис не восстановится.

    FIX(3.3): ``redis_client_provider`` — фабрика уже открытого Redis-клиента
    state-бэкендов (RedisTokenCache/RedisRateLimiter.redis_client). Если она
    передана и вернула клиент, проба пингует его соединение без aclose()
    (один RespClient на процесс вместо нового соединения на каждый /ready).
    None из провайдера или отсутствие провайдера — legacy-путь с отдельным
    RespClient, закрываемым в finally.
    """
    # FIX(audit2-5): required_services — имена breaker'ов, чей open делает под
    # not ready (None — все, как раньше). Остальные open-breaker'ы дают 200 со
    # status="ready" и списком degraded: падение одного некритичного сервиса не
    # выводит из балансировки все реплики сразу. verbose_errors=False — в теле
    # ответа только код проверки, текст исключения остаётся в логах.
    required = None if required_services is None else frozenset(required_services)
    router = APIRouter()
    cache = _CheckCache(checks_cache_ttl)

    async def _check_redis() -> None:
        settings = get_settings()
        if not redis_required_by_backends(settings):
            # Redis-free baseline: memory/local/off — проверять нечего.
            return
        if not settings.redis_url:
            # Guard: в нормальном потоке сюда не попадаем (fail fast на старте),
            # но /ready не должен падать из-за кривого мока настроек.
            return
        # FIX(3.3): переиспользуем соединение state-бэкенда — ping идёт под
        # локом самого RespClient, конкурентно с командами кэша/лимитера;
        # aclose() не вызываем (соединение принадлежит бэкенду и закрывается
        # его cleanup-стеком).
        if redis_client_provider is not None:
            client = redis_client_provider()
            if client is not None:
                pong = await client.ping()
                if not pong:
                    raise ConnectionError("Redis PING вернул falsy")
                return
        # Legacy-путь: отдельное соединение на пробу, закрываем в finally.
        client = RespClient.from_url(settings.redis_url)
        try:
            await client.ping()
        finally:
            await client.aclose()

    def degraded_names(registry: CircuitBreakerRegistry) -> list[str]:
        if required is None:
            return []
        return [n for n in registry.open_breakers() if _base(n) not in required]

    async def _run_checks() -> dict[str, Any]:
        if spec_ready is not None and not spec_ready():
            return {"status": "not_ready", "error": "OpenAPI-спека не загружена"}
        # FIX(S3): агрегация circuit breaker'ов — in-memory проверка идёт
        # первой (дешевле сетевых проб Redis/JWKS). Любой open-breaker,
        # который не восстанавливается, выводит pod из балансировки K8s до
        # успешного half_open probe'а. Свежесть — общий кэш checks_cache_ttl.
        if breaker_registry is not None:
            all_open = breaker_registry.open_breakers()
            open_names = (
                all_open if required is None else [n for n in all_open if _base(n) in required]
            )
            degraded = [n for n in all_open if n not in open_names]
            if degraded:
                logger.warning("Readiness: degraded (необязательные сервисы): %s", degraded)
            if open_names:
                logger.warning(
                    "Readiness: circuit breaker(ы) в состоянии open: %s", ", ".join(open_names)
                )
                # FIX(audit7-4): имена сервисов — только в verbose-режиме.
                return {
                    "status": "not_ready",
                    "error": (
                        f"circuit_breaker: открыт(ы) — {', '.join(open_names)}"
                        if verbose_errors
                        else "circuit_breaker_open"
                    ),
                }
        checks: list[tuple[str, Callable[[], Awaitable[None]]]] = [("redis", _check_redis)]
        if jwks_probe is not None:
            checks.append(("jwks", jwks_probe))
        for name, check in checks:
            try:
                await check()
            except Exception as exc:  # noqa: BLE001 — любая ошибка = not ready
                logger.error("Readiness check '%s' failed: %s", name, exc)
                detail = f"{name}: {exc}" if verbose_errors else f"{name}_unavailable"
                return {"status": "not_ready", "error": detail}
        if breaker_registry is not None and degraded_names(breaker_registry):
            degraded_list = degraded_names(breaker_registry)
            return {
                "status": "ready",
                "degraded": degraded_list if verbose_errors else len(degraded_list),
            }
        return {"status": "ready"}

    @router.get("/health")
    async def health_check() -> dict[str, str]:
        """Liveness probe: процесс жив. Redis никогда не проверяется."""
        return {"status": "ok"}

    def _response(result: dict[str, Any]) -> JSONResponse:
        # FIX(N1): K8s httpGet-проба смотрит только на статус-код, поэтому
        # not_ready обязан отдавать HTTP 503 (200 — только при ready).
        status_code = 200 if result.get("status") == "ready" else 503
        return JSONResponse(result, status_code=status_code)

    @router.get("/ready")
    async def readiness_check() -> JSONResponse:
        if cache.fresh():
            cached = cache.result
            if cached is None:  # fresh ⇒ result задан
                raise RuntimeError("readiness cache пуст")
            return JSONResponse(cached, status_code=cache.status_code)
        # FIX(N17): lock + double-check после захвата — параллельные /ready не
        # запускают пробы одновременно; дождавшиеся берут свежий кэш.
        async with cache.lock:
            if cache.fresh():
                cached = cache.result
                if cached is None:
                    raise RuntimeError("readiness cache пуст")
                return JSONResponse(cached, status_code=cache.status_code)
            result = await _run_checks()
            response = _response(result)
            cache.store(result, response.status_code)
            return response

    return router
