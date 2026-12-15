"""Основной MCP-сервер mcp-gateway.

Собирает корневой FastMCP как OAuth 2.1 resource server (``auth=...``),
регистрирует meta-tools, курированные tools (whoami/list_services + billing)
и монтирует per-service sub-серверы (``FastMCP.from_openapi`` + ``mount``);
транспорт — Streamable HTTP в ASGI-приложении (FastAPI), путь ``/mcp``,
режим stateless. Плюс /health, /ready и /metrics.

Конфигурация недели 2 (всё опционально, дефолты = поведение недели 1):
  * MCP_OIDC_JWKS_URL / MCP_RESOURCE_AUDIENCE — защита входящих Bearer;
  * MCP_REQUIRED_SCOPES — scopes, обязательные для вызова tools;
  * MCP_TOKEN_EXCHANGE_* + MCP_SERVICES_CONFIG_PATH — вызовы сервисам
    от имени пользователя с правильной audience/scopes.

State backends (Redis опционален, docs/state-backends.md):
  * MCP_TOKEN_CACHE_BACKEND=none|memory|redis (дефолт memory);
  * MCP_RATE_LIMIT_BACKEND=off|local|redis   (дефолт local, per-pod);
  * MCP_CIRCUIT_BREAKER_BACKEND=local        (per-pod, всегда);
  * MCP_REDIS_URL — только если какой-то backend=redis (fail fast на старте).

Redis-клиенты бэкендов — свой RESP-клиент (resp_client.py); при остановке
приложения закрываются вместе с httpx-клиентом в cleanup-стеке lifespan.
"""

import logging
import signal
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import AbstractAsyncContextManager, AsyncExitStack, asynccontextmanager
from typing import Any

import httpx
import uvicorn
from fastapi import FastAPI
from fastmcp import FastMCP
from fastmcp.server.auth import AuthProvider
from fastmcp.server.http import StarletteWithLifespan, create_streamable_http_app
from fastmcp.server.openapi import RouteMap

from .auth import build_auth_provider
from .backends import build_rate_limiter_backend, build_token_cache, describe_backends
from .billing_tools import register_billing_tools
from .config import Settings, get_settings
from .curated_tools import register_curated_tools
from .health import get_health_router
from .index import build_index
from .meta_tools import register_meta_tools
from .metrics import MetricsRegistry
from .preprocess import preprocess_spec
from .ratelimit import RateLimiter
from .route_maps import BASE_ROUTE_MAPS
from .service_policy import ServicePolicy, load_service_policies
from .services_server import mount_services
from .spec_loader import load_spec
from .token_exchange import (
    TokenExchangeClient,
    make_client_authenticator,
)

logger = logging.getLogger(__name__)

# Алиас для существующих тестов/отладки; источник истины — route_maps.py.
ROUTE_MAPS: list[RouteMap] = BASE_ROUTE_MAPS


def _base_url(spec: dict[str, Any]) -> str | None:
    """Базовый URL из servers[0] спеки (None, если серверы не объявлены)."""
    servers = spec.get("servers") or []
    if not isinstance(servers, list) or not servers:
        return None
    first = servers[0]
    url = str(first.get("url", "")) if isinstance(first, dict) else ""
    if "{" in url:
        # Шаблонизированный сервер (https://{env}.api...): подстановку переменных
        # не делаем — фиксируем как есть и просим объявить конкретный URL.
        logger.warning("servers[0].url содержит шаблонные переменные: %s", url)
    return url or None


def _make_http_client(base_url: str | None, timeout: float) -> httpx.AsyncClient:
    """Фабрика клиента: в свежем httpx base_url=None больше не принимается,
    поэтому передаём ключ только когда URL реально есть."""
    kwargs: dict[str, Any] = {}
    if base_url:
        kwargs["base_url"] = base_url
    return httpx.AsyncClient(timeout=timeout, **kwargs)


def _make_jwks_probe(jwks_url: str) -> Callable[[], Awaitable[None]]:
    """Probe JWKS для /ready (шаг 7): один GET, бросает при не-2xx."""

    async def probe() -> None:
        async with httpx.AsyncClient(timeout=5.0) as client:
            response = await client.get(jwks_url)
            response.raise_for_status()

    return probe


def _register_backend_cleanup(cleanup: list[Callable[[], Awaitable[None]]], *backends: Any) -> None:
    """Redis-клиенты state-бэкендов — в cleanup-стек приложения.

    RedisTokenCache/RedisRateLimiter держат по соединению своего RespClient
    на процесс; при остановке закрываем их вместе с httpx-клиентом. Объекты
    без ``aclose()`` (memory/local/off/noop) молча пропускаются.
    """
    for backend in backends:
        if backend is None:
            continue
        aclose = getattr(backend, "aclose", None)
        if callable(aclose):
            cleanup.append(aclose)


def _build_token_exchange(settings: Settings) -> TokenExchangeClient | None:
    """TokenExchangeClient из настроек; None — dev-mode без обмена.

    Секрет берётся только из env (MCP_TOKEN_EXCHANGE_CLIENT_SECRET);
    стратегия аутентификации клиента — MCP_TOKEN_EXCHANGE_CLIENT_AUTH;
    кэш — build_token_cache(settings): none|memory|redis (Redis опционален,
    backend=redis без URL падает ещё на валидации Settings).
    """
    if not (
        settings.token_exchange_url
        and settings.token_exchange_client_id
        and settings.token_exchange_client_secret
    ):
        logger.info(
            "Token exchange не настроен (MCP_TOKEN_EXCHANGE_*) — "
            "вызовы сервисам пойдут без Bearer (dev-mode)"
        )
        return None
    return TokenExchangeClient(
        token_url=settings.token_exchange_url,
        client_id=settings.token_exchange_client_id,
        client_secret=settings.token_exchange_client_secret,
        cache=build_token_cache(settings),
        leeway=settings.token_cache_safety_margin_seconds,
        client_auth=make_client_authenticator(
            settings.token_exchange_client_auth,
            client_id=settings.token_exchange_client_id,
            client_secret=settings.token_exchange_client_secret,
        ),
        max_cache_ttl=settings.token_cache_max_ttl_seconds,
    )


def create_server(
    spec: dict[str, Any] | None = None,
    *,
    client: httpx.AsyncClient | None = None,
    settings: Settings | None = None,
    services: Sequence[ServicePolicy] = (),
    service_specs: dict[str, dict[str, Any]] | None = None,
    token_exchange: TokenExchangeClient | None = None,
    rate_limiter: RateLimiter | None = None,
    rate_limiter_factory: Callable[[ServicePolicy], Any] | None = None,
    auth_provider: AuthProvider | None = None,
    metrics: MetricsRegistry | None = None,
) -> FastMCP:
    """Создаёт корневой FastMCP: meta-tools + curated tools + mount сервисов.

    Если ``spec`` не передана (или упала на загрузке) — сервер стартует
    только с meta-tools; проблема специфицируется вызывающей стороной и
    попадает в лог/отчёт, а не чинится самописным резолвером.

    ``auth_provider`` передаётся в конструктор/from_openapi: transport-level
    защиту (401 на /mcp) и проброс claims делает fastmcp.
    """
    settings = settings or get_settings()
    registry = metrics if metrics is not None else MetricsRegistry()
    operations = build_index(spec) if spec is not None else []

    http_client = client
    if http_client is None:
        base_url = _base_url(spec) if spec is not None else None
        http_client = _make_http_client(base_url, settings.request_timeout)

    if spec is not None:
        # Весь OpenAPI-конвейер (парсер, $ref, pydantic-схемы) — заслуга fastmcp.
        mcp: FastMCP = FastMCP.from_openapi(
            openapi_spec=preprocess_spec(spec),
            client=http_client,
            name="mcp-gateway",
            route_maps=ROUTE_MAPS,
            auth=auth_provider,
        )
    else:
        logger.warning("OpenAPI-спека отсутствует — стартуем только с meta-tools")
        mcp = FastMCP("mcp-gateway", auth=auth_provider)

    register_meta_tools(
        mcp,
        operations=operations,
        client=http_client,
        limit=settings.default_list_limit,
        max_chars=settings.max_response_chars,
    )
    register_curated_tools(mcp, policies=tuple(services))
    # Курированные tools первого реального сервиса (шаг 5): None и лог,
    # если в политиках нет billing — тогда просто не регистрируются.
    register_billing_tools(
        mcp,
        policies=services,
        token_exchange=token_exchange,
        rate_limiter_factory=rate_limiter_factory,
        metrics=registry,
        required_scopes=settings.required_scopes,
        limit=settings.default_list_limit,
        max_chars=settings.max_response_chars,
    )

    if services:
        mount_services(
            mcp,
            list(services),
            token_exchange=token_exchange,
            rate_limiter=rate_limiter,
            rate_limiter_factory=rate_limiter_factory,
            specs=service_specs,
            required_scopes=settings.required_scopes,
        )
    return mcp


def _build_lifespan(
    mcp_app: StarletteWithLifespan,
    cleanup: Sequence[Callable[[], Awaitable[None]]] = (),
) -> Callable[[FastAPI], AbstractAsyncContextManager[dict[str, Any]]]:
    """Lifespan родителя: пробрасывает lifespan смонтированного Starlette
    (session manager) и выполняет очистку ресурсов при остановке.

    Возвращаемый тип — фабрика контекст-менеджеров (@asynccontextmanager),
    а не AsyncIterator: именно такой сигнатуры ждёт FastAPI(lifespan=...).
    """

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[dict[str, Any]]:
        async with AsyncExitStack() as stack:
            await stack.enter_async_context(mcp_app.lifespan(mcp_app))
            logger.info("mcp-gateway: MCP доступен на /mcp (streamable http, stateless)")
            try:
                yield {}
            finally:
                for close in cleanup:
                    try:
                        await close()
                    except Exception as exc:  # noqa: BLE001
                        logger.warning("Ошибка при очистке ресурсов: %s", exc)

    return lifespan


def create_app(
    *,
    spec: dict[str, Any] | None = None,
    server: FastMCP | None = None,
) -> FastAPI:
    """Создаёт основное ASGI-приложение (FastAPI) для запуска через uvicorn."""
    settings = get_settings()
    cleanup: list[Callable[[], Awaitable[None]]] = []

    # Readiness: достаточно legacy-спеки ИЛИ смонтированных сервисов.
    policies: list[ServicePolicy] = []
    registry = MetricsRegistry()
    jwks_probe: Callable[[], Awaitable[None]] | None = None
    if server is None:
        policies = load_service_policies(settings.services_config_path)
        token_exchange = _build_token_exchange(settings)
        logger.info("State backends: %s", describe_backends(settings))

        # Rate limit: off → лимитера нет вовсе; local/redis → общий backend
        # (одно соединение Redis на процесс при backend=redis).
        rate_limiter: RateLimiter | None = None
        rl_backend: Any = None
        limiter_factory: Callable[[ServicePolicy], Any] | None = None
        if settings.rate_limit_backend != "off":
            rl_backend = build_rate_limiter_backend(settings)
            rate_limiter = RateLimiter(
                limit=settings.rate_limit_rpm,
                window_seconds=float(settings.rate_limit_window),
                backend=rl_backend,
            )

            def limiter_factory(policy: ServicePolicy) -> RateLimiter | None:
                """Per-service лимитер: override из политики или глобальный дефолт.

                Namespace = имя сервиса: счётчики разных сервисов не пересекаются.
                Backend общий (одно соединение на процесс, не на сервис).
                """
                return RateLimiter(
                    limit=policy.rate_limit_per_minute or settings.rate_limit_rpm,
                    window_seconds=float(settings.rate_limit_window),
                    namespace=policy.name,
                    backend=rl_backend,
                )

        # Свой RESP-клиент redis-бэкендов + httpx-клиент token exchange —
        # закрываем при остановке (без aclose() объекты пропускаются).
        _register_backend_cleanup(
            cleanup,
            rl_backend,
            token_exchange.cache if token_exchange is not None else None,
            token_exchange,
        )

        auth_provider = build_auth_provider(settings)
        if settings.oidc_jwks_url:
            # Шаг 7: readiness проверяет доступность JWKS IdP; результат
            # кэшируется на checks_cache_ttl секунд внутри роутера.
            jwks_probe = _make_jwks_probe(settings.oidc_jwks_url)

        if spec is None:
            try:
                spec = load_spec(settings)
            except Exception as exc:  # noqa: BLE001 — спека сломана ≠ сервер не стартует
                logger.warning("Спека не загружена (%s) — только meta-tools", exc)
                spec = None
        client: httpx.AsyncClient | None = None
        if spec is not None:
            client = _make_http_client(_base_url(spec), settings.request_timeout)
            cleanup.append(client.aclose)
        server = create_server(
            spec=spec,
            client=client,
            settings=settings,
            services=policies,
            token_exchange=token_exchange,
            rate_limiter=rate_limiter,
            rate_limiter_factory=limiter_factory,
            auth_provider=auth_provider,
            metrics=registry,
        )

    # Streamable HTTP транспорт MCP (не stdio). Stateless — несколько реплик
    # в K8s без sticky-сессий. Внутри mcp_app роут уже "/mcp"
    # (streamable_http_path), поэтому mount("/mcp", ...) дал бы рабочий URL
    # /mcp/mcp: Starlette срезает префикс mount'а, и клиент на /mcp получал 404
    # → McpError("Session terminated"). Монтируем в корень, а /health, /ready
    # и /metrics регистрируем ДО mount'а (Starlette матчит роуты по порядку).
    mcp_app = create_streamable_http_app(
        server=server,
        streamable_http_path="/mcp",
        stateless_http=True,
        # FIX: fastmcp 2.14+ включает auth-middleware (401 без Bearer,
        # RequireAuthMiddleware, проброс AccessToken в contextvar) только
        # при явном auth=; без него /mcp оставался открытым, а executor
        # работал в passthrough без обменного токена.
        auth=server.auth,
    )

    app = FastAPI(
        title="mcp-gateway",
        description="MCP Streamable HTTP Gateway",
        lifespan=_build_lifespan(mcp_app, cleanup),
    )
    services_ready = bool(policies) or spec is not None
    app.include_router(get_health_router(spec_ready=lambda: services_ready, jwks_probe=jwks_probe))

    @app.get("/metrics")
    async def metrics_snapshot() -> dict[str, Any]:
        """JSON-снимок метрик (шаг 6): counters/latency/gauges per process."""
        return registry.snapshot()

    app.mount("/", mcp_app)
    return app


class _GracefulUvicornServer(uvicorn.Server):
    """Не даёт uvicorn переустанавливать signal-обработчики при serve(),
    чтобы наши (с логом и drain) оставались активными."""

    def install_signal_handlers(self) -> None:
        return None


def main() -> None:
    """Точка входа: запуск сервера через uvicorn + graceful shutdown по SIGTERM."""
    settings = get_settings()
    logging.basicConfig(
        level=settings.log_level,
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    )
    logger.info("Starting mcp-gateway on %s:%s", settings.host, settings.port)

    app = create_app()
    config = uvicorn.Config(
        app,
        host=settings.host,
        port=settings.port,
        log_level=settings.log_level.lower(),
    )
    server = _GracefulUvicornServer(config)

    def _handle_signal(signum: int, _frame: Any) -> None:
        name = signal.Signals(signum).name
        logger.info("Получен %s — graceful shutdown (drain + закрытие клиентов)", name)
        server.should_exit = True

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)
    server.run()


if __name__ == "__main__":
    main()
