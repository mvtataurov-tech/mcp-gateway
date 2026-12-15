"""Per-service MCP-серверы из OpenAPI + композиция через mount.

Каждый сервис — отдельный ``FastMCP.from_openapi`` со своим httpx-клиентом
(auth-hook с audience/scopes этого сервиса) и монтируется в корневой сервер:
``root.mount(service_mcp, prefix="<name>")``. Транспорт, регистрация инструментов,
парсинг спеки и route maps — заслуга fastmcp; кастомны только политики токенов
и route maps с учётом ``expose_destructive``.
"""

import logging
from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path
from typing import Any

import httpx
from fastmcp import FastMCP

from .downstream import make_service_client
from .preprocess import preprocess_spec
from .resilience import CircuitBreaker, CircuitBreakerRegistry
from .route_maps import build_service_route_maps
from .service_policy import ServicePolicy
from .spec_loader import parse_spec
from .token_exchange import TokenExchangeClient

logger = logging.getLogger(__name__)


def load_policy_spec(policy: ServicePolicy) -> dict[str, Any] | None:
    """Спека сервиса из spec_path (приоритет) или spec_url; None при сбое.

    Сломанная спека одного сервиса не роняет gateway — только логируется,
    сервис пропускается (тот же принцип, что у legacy-пути в server.py).
    """
    try:
        if policy.spec_path:
            raw = Path(policy.spec_path).read_text(encoding="utf-8")
            source = policy.spec_path
        elif policy.spec_url:
            response = httpx.get(policy.spec_url, timeout=policy.timeout)
            response.raise_for_status()
            raw = response.text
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
) -> FastMCP:
    """FastMCP-сервер одного сервиса: from_openapi + per-service auth-hook.

    FIX(N7): ``cleanup`` — стек очистки create_app; per-service клиент из
    make_service_client регистрируется и закрывается при shutdown.

    FIX(S3): ``breaker_registry`` — реестр для агрегации состояний breaker'ов
    в /ready (open downstream-сервис → 503, pod уходит из балансировки).
    """
    breaker = CircuitBreaker(
        name=policy.name,
        failure_threshold=policy.cb_failure_threshold,
        recovery_timeout=policy.cb_recovery_seconds,
    )
    if breaker_registry is not None:
        breaker_registry.register(breaker)
    client = make_service_client(
        policy,
        token_exchange,
        rate_limiter=rate_limiter,
        breaker=breaker,
        required_scopes=required_scopes,
    )
    # FIX(N7): per-service httpx-клиент — в cleanup-стек приложения.
    if cleanup is not None:
        cleanup.append(client.aclose)
    return FastMCP.from_openapi(
        openapi_spec=preprocess_spec(spec),
        client=client,
        name=f"{policy.name}-svc",
        route_maps=build_service_route_maps(policy),
    )


def mount_services(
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
) -> list[FastMCP]:
    """Строит per-service серверы и монтирует их в root по ``/<name>``.

    ``specs`` — переопределение спецификаций (тесты); иначе грузятся из политик.
    ``rate_limiter_factory`` — per-service лимитер (лимит из политики,
    namespace = имя сервиса); без фабрики используется общий ``rate_limiter``.
    Возвращает список смонтированных серверов (для отладки/тестов).

    FIX(N7): ``cleanup`` пробрасывается в create_service_server — все
    per-service клиенты закрываются при shutdown приложения.

    FIX(S3): ``breaker_registry`` пробрасывается в create_service_server —
    breaker'ы сервисов агрегируются в readiness (/ready).
    """
    mounted: list[FastMCP] = []
    for policy in policies:
        spec = (specs or {}).get(policy.name) or load_policy_spec(policy)
        if spec is None:
            logger.warning("Сервис %r пропущен: спека недоступна", policy.name)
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
        )
        # FIX: fastmcp 2.14+ сменил сигнатуру mount(prefix, server) на
        # mount(server, prefix=...) — старый порядок аргументов передавал
        # строку вместо сервера (AttributeError: 'str' ... '_lifespan').
        root.mount(service_mcp, prefix=policy.name)
        mounted.append(service_mcp)
        logger.info("Сервис %r смонтирован с префиксом %s", policy.name, policy.name)
    return mounted
