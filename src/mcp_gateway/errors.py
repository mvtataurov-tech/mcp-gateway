"""Единый перевод исключений шлюза в error-dict для LLM (FIX(B4)).

Инструменты (meta-tools, billing-tools) возвращают словарь вместо stacktrace.
Раньше invoke_operation ловил только httpx.HTTPError, а исключения auth-hook'а
(rate limit, scopes, обмен токена, breaker) уходили наружу сырыми.
"""

from typing import Any

import httpx

from .downstream import (
    InsufficientScopesError,
    InvalidTenantError,
    RateLimitedError,
    TokenExchangeNotConfiguredError,
    UnauthenticatedError,
    UnidentifiableCallerError,
)
from .ratelimit import RateLimitBackendError
from .resilience import CircuitOpenError
from .token_exchange import TokenExchangeError


def gateway_error_to_dict(exc: BaseException, *, service: str = "") -> dict[str, Any] | None:
    """Известное исключение шлюза → error-dict; неизвестное → None (пробросить)."""
    if isinstance(exc, RateLimitedError):
        return {
            "error": "rate_limited",
            "message": str(exc),
            "retry_after_seconds": round(exc.retry_after, 1),
        }
    if isinstance(exc, RateLimitBackendError):
        return {"error": "rate_limit_backend_unavailable", "message": str(exc)}
    if isinstance(exc, InsufficientScopesError):
        return {"error": "insufficient_scopes", "message": str(exc)}
    if isinstance(exc, UnidentifiableCallerError):
        return {"error": "unidentified_caller", "message": str(exc)}
    if isinstance(exc, InvalidTenantError):
        return {"error": "invalid_tenant", "message": str(exc)}
    if isinstance(exc, UnauthenticatedError):
        return {"error": "unauthenticated", "message": str(exc)}
    if isinstance(exc, CircuitOpenError):
        return {
            "error": "circuit_open",
            "message": str(exc),
            "retry_after_seconds": round(exc.retry_after, 1),
        }
    if isinstance(exc, TokenExchangeNotConfiguredError):
        return {
            "error": "token_exchange_not_configured",
            "message": str(exc),
            "hint": "Администратору: настройте token exchange или отключите MCP_AUTH_ENABLED.",
        }
    if isinstance(exc, TokenExchangeError):
        return {
            "error": "token_exchange_failed",
            "message": str(exc),
            "hint": "Токен пользователя отклонён IdP; перелогиньтесь или обновите токен.",
        }
    if isinstance(exc, httpx.HTTPError):
        target = f" к сервису '{service}'" if service else ""
        return {"error": "request_failed", "message": f"Сбой запроса{target}: {exc}"}
    return None
