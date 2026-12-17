"""Per-service MCP-серверы из OpenAPI + композиция через mount.

Каждый сервис — отдельный ``FastMCP.from_openapi`` со своим httpx-клиентом
(auth-hook с audience/scopes этого сервиса) и монтируется в корневой сервер:
``root.mount(service_mcp, namespace="<name>")``. Транспорт, регистрация инструментов,
парсинг спеки и route maps — заслуга fastmcp; кастомны только политики токенов
и route maps с учётом ``expose_destructive``.

FIX(async-spec): load_policy_spec/mount_services — корутины (httpx.AsyncClient
вместо блокирующего httpx.get): синхронный GET по spec_url замораживал бы весь
event loop gateway'а на время загрузки спеки сервиса.
"""

import functools
import logging
from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path
from typing import Any

import httpx  # тесты патчат services_server.httpx.AsyncClient
from fastmcp import FastMCP

from .downstream import make_service_client
from .preprocess import preprocess_spec
from .resilience import CircuitBreaker, CircuitBreakerRegistry, retry_async
from .route_maps import build_service_route_maps
from .service_policy import ServicePolicy
from .spec_loader import _reject_oversized, fetch_spec_text, parse_spec
from .token_exchange import TokenExchangeClient

logger = logging.getLogger(__name__)

# FIX(B5): повторы загрузки спеки по URL при транспортных ошибках.
_SPEC_FETCH_RETRIES = 2
_SPEC_FETCH_BASE_DELAY = 0.2


async def load_policy_spec(policy: ServicePolicy) -> dict[str, Any] | None:
    """Спека сервиса из spec_path (приоритет) или spec_url; None при сбое.

    Сломанная спека одного сервиса не роняет gateway — только логируется,
    сервис пропускается (тот же принцип, что у legacy-пути в server.py).

    FIX(async-spec): ``async def`` + httpx.AsyncClient вместо синхронного
    httpx.get — загрузка спеки по URL не блокирует event loop.
    """
    try:
        if policy.spec_path:
            # FIX(S8): лимит размера и для спеки сервиса (был только у legacy-спеки).
            _reject_oversized(Path(policy.spec_path).stat().st_size, policy.spec_path)
            raw = Path(policy.spec_path).read_text(encoding="utf-8")
            source = policy.spec_path
        elif policy.spec_url:
            # FIX(async-spec): async-загрузка спеки по URL (AsyncClient вместо httpx.get).
            spec_url = policy.spec_url

            # FIX(B5): кратковременный сбой сети при старте не должен навсегда
            # выбрасывать сервис — повторяем транспортные ошибки с backoff.
            # FIX(audit4-2): стрим с лимитом размера.
            raw = await retry_async(
                functools.partial(fetch_spec_text, spec_url, policy.timeout),
                attempts=_SPEC_FETCH_RETRIES,
                base_delay=_SPEC_FETCH_BASE_DELAY,
            )
            source = policy.spec_url
        else:
            logger.warning("Сервис %r: не задан ни spec_path, ни spec_url", policy.name)
            return None
        spec = parse_spec(raw, name=source)
        logger.info("Спека сервиса %r загружена из %s", policy.name, source)
        return spec
    except Exception as exc:  # noqa: BLE001 — сбой загрузки ≠ падение gateway
        logger.warning("Спека сервиса %r не загружена: %s", policy.name, exc)
        return None


def create_service_server(
    policy: ServicePolicy,
    *,
    spec: dict[str, Any],
    token_exchange: TokenExchangeClient | None = None,
    rate_limiter: Any | None = None,
    required_scopes: Sequence[str] = (),
    cleanup: list[Callable[[], Awaitable[None]]] | None = None,
    breaker_registry: CircuitBreakerRegistry | None = None,
    require_auth: bool = False,
    forbidden_headers: Sequence[str] = (),
    limits: httpx.Limits | None = None,
) -> FastMCP:
    """FastMCP-сервер одного сервиса: from_openapi + per-service auth-hook.

    FIX(N7): ``cleanup`` — стек очистки create_app; per-service клиент из
    make_service_client регистрируется и закрывается при shutdown.

    FIX(S3): ``breaker_registry`` — реестр readiness; созданный breaker
    сервиса регистрируется в нём, и open-состояние видно через /ready (503).
    """
    breaker = CircuitBreaker(
        name=policy.name,
        failure_threshold=policy.cb_failure_threshold,
        recovery_timeout=policy.cb_recovery_seconds,
    )
    if breaker_registry is not None:
        breaker_registry.register(breaker)
    # FIX(audit2-3): отдельный breaker HTTP-вызова сервиса (5xx/таймауты).
    http_breaker = CircuitBreaker(
        name=f"{policy.name}:http",  # FIX(audit3-7): имя отличается от breaker'а обмена
        failure_threshold=policy.cb_failure_threshold,
        recovery_timeout=policy.cb_recovery_seconds,
    )
    if breaker_registry is not None:
        breaker_registry.register(http_breaker)
    client = make_service_client(
        policy,
        token_exchange,
        rate_limiter=rate_limiter,
        breaker=breaker,
        http_breaker=http_breaker,
        required_scopes=required_scopes,
        require_auth=require_auth,
        limits=limits,
    )
    # FIX(N7): per-service httpx-клиент — в cleanup-стек приложения.
    if cleanup is not None:
        cleanup.append(client.aclose)
    return FastMCP.from_openapi(
        openapi_spec=preprocess_spec(spec, forbidden_headers=forbidden_headers),
        client=client,
        name=f"{policy.name}-svc",
        route_maps=build_service_route_maps(policy),
    )


async def mount_services(
    root: FastMCP,
    policies: list[ServicePolicy],
    *,
    token_exchange: TokenExchangeClient | None = None,
    rate_limiter: Any | None = None,
    rate_limiter_factory: Callable[[ServicePolicy], Any] | None = None,
    specs: dict[str, dict[str, Any]] | None = None,
    required_scopes: Sequence[str] = (),
    cleanup: list[Callable[[], Awaitable[None]]] | None = None,
    breaker_registry: CircuitBreakerRegistry | None = None,
    require_auth: bool = False,
    failed: list[ServicePolicy] | None = None,
    forbidden_headers: Sequence[str] = (),
    limits: httpx.Limits | None = None,
) -> list[FastMCP]:
    """Строит per-service серверы и монтирует их в root по ``/<name>``.

    ``specs`` — переопределение спецификаций (тесты); иначе грузятся из политик.
    ``rate_limiter_factory`` — per-service лимитер (лимит из политики,
    namespace = имя сервиса); без фабрики используется общий ``rate_limiter``.
    Возвращает список смонтированных серверов (для отладки/тестов).

    FIX(N7): ``cleanup`` пробрасывается в create_service_server — все
    per-service клиенты закрываются при shutdown приложения.

    FIX(S3): ``breaker_registry`` пробрасывается в create_service_server —
    breaker'ы сервисов агрегируются в readiness /ready.

    FIX(audit2-13): ``failed`` — список, в который складываются политики сервисов,
    чья спека не загрузилась (для фонового повтора монтирования).

    FIX(async-spec): ``async def`` — load_policy_spec теперь корутина
    (httpx.AsyncClient), вызовы грузятся через await.
    """
    mounted: list[FastMCP] = []
    for policy in policies:
        spec = (specs or {}).get(policy.name) or await load_policy_spec(policy)
        if spec is None:
            logger.warning("Сервис %r пропущен: спека недоступна", policy.name)
            if failed is not None:
                failed.append(policy)
            continue
        limiter = rate_limiter_factory(policy) if rate_limiter_factory is not None else rate_limiter
        service_mcp = create_service_server(
            policy,
            spec=spec,
            token_exchange=token_exchange,
            rate_limiter=limiter,
            required_scopes=required_scopes,
            cleanup=cleanup,
            breaker_registry=breaker_registry,
            require_auth=require_auth,
            forbidden_headers=forbidden_headers,
            limits=limits,
        )
        # FIX: fastmcp 2.14+ сменил сигнатуру mount(prefix, server) на
        # mount(server, namespace=...) — старый порядок аргументов передавал
        # строку вместо сервера (AttributeError: 'str' ... '_lifespan').
        root.mount(service_mcp, namespace=policy.name)
        mounted.append(service_mcp)
        logger.info("Сервис %r смонтирован с префиксом %s", policy.name, policy.name)
    return mounted
