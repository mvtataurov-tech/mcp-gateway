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
from fastmcp.server.openapi import MCPType, RouteMap

from .billing_tools import register_billing_tools
from .config import Settings, get_settings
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
    make_token_cache,
)

logger = logging.getLogger(__name__)

# Алиас для существующих тестов/отладки; источник истины — route_maps.py.
ROUTE_MAPS: list[metrics] = ...  # type: ignore[assignment]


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


def _make_redis(settings: Settings) -> Any | None:
    """Redis-клиент для RateLimiter (None → in-process fallback)."""
    if not settings.redis_url:
        return None
    import redis.asyncio as aioredis  # ленивый импорт: нужен только с Redis

    return aioredis.from_url(settings.redis_url)


def _build_token_exchange(settings: Settings) -> TokenExchangeClient | None:
    """TokenExchangeClient из настроек; None — dev-mode без обмена.

    Секрет берётся только из env (MCP_TOKEN_EXCHANGE_CLIENT_SECRET);
    стратегия аутентификации клиента — MCP_TOKEN_EXCHANGE_CLIENT_AUTH;
    кэш — Redis при настроенном redis_url, иначе in-process.
    """
    if not (settings.token_exchange_url and settings.token_exchange_client_id and settings.token_exchange_client_secret):
        logger.info(
            "Token exchange не настроен (MCP_TOKEN_EXCHANGE_*) — "
            "вызовы сервисам пойдут без Bearer (dev-mode)"
        )  
        return None
    return TokenExchangeClient(
        token_url=settings.token_exchange_url,
        client_id=settings.token_exchange_client_id,
        client_secret=settings.token_exchange_client_secret,
        cache=make_token_cache(settings.redis_url),",