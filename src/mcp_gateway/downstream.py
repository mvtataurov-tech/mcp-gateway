"""Per-service httpx-клиент: Bearer от имени пользователя + resilience.

Event hook на запрос добавляет ``Authorization`` из контекста текущего
MCP-вызова (``get_access_token()`` — contextvar, который заполняет fastmcp):

1. Rate limit по client_id вызывающего (Redis/memory).
2. Scopes по методу: GET/HEAD → scopes_read, остальные → scopes_write.
3. Token exchange (subject = входящий токен пользователя) через breaker+retry.

Без auth-контекста (dev-mode, фоновые задачи) запрос идёт без Bearer —
passthrough. Токены в логах не фигурируют: hook логирует только на уровне
TokenExchangeClient (префикс cache-key).
"""

import logging
from typing import Any

import httpx

from .resilience import CircuitBreaker, retry_async
from .service_policy import ServicePolicy
from .token_exchange import ServiceToken, TokenExchangeClient

logger = logging.getLogger(__name__)


class RateLimitedError(RuntimeError):
    """Rate limit вызывающего исчерпан — до похода в downstream-сервис."""

    def __init__(self, client_id: str, retry_after: float) -> None:
        super().__init__(
            f"Rate limit для {client_id} исчерпан; повторите через ~{retry_after:.0f}s"
        )
        self.client_id = client_id
        self.retry_after = retry_after


def _current_access_token() -> Any | None:
    """AccessToken из контекста fastmcp либо None (вне MCP-вызова).

    Ленивый импорт + guard: модуль должен импортироваться и в юнитах,
    где fastmcp-контекст не поднят.
    """
    try:
        from fastmcp.server.dependencies import get_access_token
    except ImportError:  # pragma: no cover — сборка fastmcp без dependencies
        return None
    try:
        return get_access_token()
    except Exception:  # noqa: BLE001 — нет контекста ≠ падение запроса
        return None


def make_service_client(
    policy: ServicePolicy,
    token_exchange: TokenExchangeClient | None = None,
    *,
    rate_limiter: Any | None = None,
    breaker: CircuitBreaker | None = None,
) -> httpx.AsyncClient:
    """AsyncClient для сервиса с auth-hook'ом (base_url из политики)."""

    async def _attach_auth(request: httpx.Request) -> None:
        access = _current_access_token()
        token_value = getattr(access, "token", None)
        if access is None or not token_value:
            return  # dev-mode / нет auth-контекста — passthrough

        client_id = str(getattr(access, "client_id", None) or "anonymous")

        if rate_limiter is not None:
            result = await rate_limiter.check(client_id)
            if not result.allowed:
                raise RateLimitedError(client_id, result.retry_after)

        scopes = policy.scopes_for_method(request.method)

        async def _exchange() -> ServiceToken:
            assert token_exchange is not None  # noqa: S101 — гарантировано вызывающим
            return await retry_async(
                lambda: token_exchange.get_service_token(
                    subject_token=str(token_value),
                    audience=policy.audience,
                    scopes=scopes,
                ),
                attempts=policy.max_retries,
            )

        service_token = await (breaker.call(_exchange) if breaker is not None else _exchange())
        request.headers["Authorization"] = f"Bearer {service_token.access_token}"

    kwargs: dict[str, Any] = {
        "timeout": policy.timeout,
        "event_hooks": {"request": [_attach_auth]},
    }
    if policy.base_url:
        kwargs["base_url"] = policy.base_url
    return httpx.AsyncClient(**kwargs)
