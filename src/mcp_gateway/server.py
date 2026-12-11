"""Основной MCP-сервер mcp-gateway.

Собирает FastMCP из OpenAPI-спеки внутренного сервиса через
``FastMCP.from_openapi`` (парсинг спеки, резолв $ref и генерацию схем
делает fastmcp — своего парсера здесь нет), регистрирует meta-tools
поверх индекса эндпоинтов и монтирует Streamable HTTP транспорт
в ASGI-приложение (FastAPI). Путь MCP — ``/mcp``, режим stateless.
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
from fastmcp.server.http import StarletteWithLifespan, create_streamable_http_app
from fastmcp.server.openapi import MCPType, RouteMap

from .config import Settings, get_settings
from .health import get_health_router
from .index import build_index
from .meta_tools import register_meta_tools
from .preprocess import preprocess_spec
from .spec_loader import load_spec

logger = logging.getLogger(__name__)

# Route maps: первое совпадение побеждает — порядок важен.
ROUTE_MAPS: list[RouteMap] = [
    # 1. Служебные пути — никогда не инструменты (даже с тегом agent).
    RouteMap(pattern=r"^/(internal|admin|health)/.*", mcp_type=MCPType.EXCLUDE),
    # 2. Деструктивные/служебные методы. TRACE нет в Literal HttpMethod
    #    fastmcp, но dataclass его не валидирует — runtime ок.
    RouteMap(
        methods=["DELETE", "TRACE", "OPTIONS"],
        mcp_type=MCPType.EXCLUDE,
    ),
    # 3. Белый список: прямыми инструментами становятся только теги agent.
    RouteMap(tags={"agent"}, mcp_type=MCPType.TOOL),
    # 4. Длинный хвост — не инструменты, а цель для invoke_operation.
    #    (В fastmcp 2.x IGNORE переименован в EXCLUDE.)
    RouteMap(pattern=r".*", mcp_type=MCPType.EXCLUDE),
]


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


def create_server(
    spec: dict[str, Any] | None = None,
    *,
    client: httpx.AsyncClient | None = None,
    settings: Settings | None = None,
) -> FastMCP:
    """Создаёт FastMCP-сервер: инструменты из спеки (from_openapi) + meta-tools.

    Если ``spec`` не передана (или упала на загрузке) — сервер стартует
    только с meta-tools; проблема специфицируется вызывающей стороной и
    попадает в лог/отчёт, а не чинится самописным резолвером.
    """
    settings = settings or get_settings()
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
        )
    else:
        logger.warning("OpenAPI-спека отсутствует — стартуем только с meta-tools")
        mcp = FastMCP("mcp-gateway")

    register_meta_tools(
        mcp,
        operations=operations,
        client=http_client,
        limit=settings.default_list_limit,
        max_chars=settings.max_response_chars,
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

    if server is None:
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
        server = create_server(spec=spec, client=client, settings=settings)

    # Streamable HTTP транспорт MCP (не stdio). Stateless — несколько реплик
    # в K8s без sticky-сессий. Внутри mcp_app роут уже "/mcp"
    # (streamable_http_path), поэтому mount("/mcp", ...) дал бы рабочий URL
    # /mcp/mcp: Starlette срезает префикс mount'а, и клиент на /mcp получал 404
    # → McpError("Session terminated"). Монтируем в корень, а /health и /ready
    # регистрируем ДО mount'а (Starlette матчит роуты по порядку вставки).
    mcp_app = create_streamable_http_app(
        server=server,
        streamable_http_path="/mcp",
        stateless_http=True,
    )

    app = FastAPI(
        title="mcp-gateway",
        description="MCP Streamable HTTP Gateway",
        lifespan=_build_lifespan(mcp_app, cleanup),
    )
    app.include_router(get_health_router(spec_ready=lambda: spec is not None))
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
