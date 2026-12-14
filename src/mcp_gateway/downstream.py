"""Per-service httpx-клиент: Bearer от имени пользователя + resilience.

Event hook на запрос добавляет ``Authorization`` из контекста текущего
MCP-вызова (``get_access_token()`` — contextvar, который заполняет fastmcp):

1. REQUIRED_SCOPES: у вызывающего должен быть хотя бы один из обязательных
   scopes gateway'а (иначе InsufficientScopesError до похода к IdP).
2. Rate limit по client_id (+ namespace сервиса) — backend off|local|redis.
3. Scopes по методу: GET/HEAD → scopes_read, остальные → scopes_write.
4. Token exchange (subject = входящий токен пользователя) через breaker+retry;
   ретраятся только транспортные ошибки и 5xx IdP (RetryableTokenExchangeError);
   tenant из claims уходит в ключ кэша обменного токена.

Без auth-контекста (dev-mode, фоновые задачи) запрос идёт без Bearer —
passthrough. Токены в логах не фигурируют: hook логирует только на уровне
TokenExchangeClient (префикс cache-key).
"""

import logging
from collections.abc import Sequence
from typing import Any

import httpx

from .resilience import CircuitBreaker, retry_async
from .service_policy import ServicePolicy
from .token_exchange import (
    RetryableTokenExchangeError,
    ServiceToken,
    TokenExchangeClient,
)

logger = logging.getLogger(__name__)


class RateLimitedError(RuntimeError):
    """Rate limit вызывающего исчерпан — до похода в downstream-сервис."""

    def __init__(self, client_id: str, retry_after: float) -> None:
        super().__init__(
            f"Rate limit для {client_id} исчерпан; повторите через ~{retry_after:.0f}s"
        )
        self.client_id = client_id
        self.retry_after = retry_after


class InsufficientScopesError(RuntimeError):
    """У вызывающего нет ни одного из обязательных scopes gateway'а.

    Текст — actionable-подсказка для LLM: какие scopes нужны и что есть.
    """

    def __init__(
        self, service: str, required: Sequence[str], granted: Sequence[str]
    ) -> None:
        super().__init__(
            f"Недостаточно scopes для вызова сервиса '{service}': нужен один из "
            f"[{', '.join(required)}]; у вызывающего токена есть "
            f"[{', '.join(granted) or 'ничего из требуемых'}]. "
            "Запросите недостающий scope на IdP (token с audience gateway'а)."
        )
        self.service = service
        self.required = tuple(required)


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
    required_scopes: Sequence[str] = (),
) -> httpx.AsyncClient:
    """AsyncClient для сервиса с auth-hook'ом (base_url из политики)."""

    async def _attach_auth(request: httpx.Request) -> None:
        access = _current_access_token()
        token_value = getattr(access, "token", None)
        if access is None or not token_value:
            return  # dev-mode / нет auth-контекста — passthrough

        client_id = str(getattr(access, "client_id", None) or "anonymous")

        # Scopes gateway'а: хотя бы один из required_scopes (шаг 1 ТЗ).
        if required_scopes:
            granted = {str(scope) for scope in (getattr(access, "scopes", None) or [])}
            if not granted & set(required_scopes):
                raise InsufficientScopesError(
                    policy.name, list(required_scopes), sorted(granted)
                )

        if rate_limiter is not None:
            result = await rate_limiter.check(client_id)
            if not result.allowed:
                raise RateLimitedError(client_id, result.retry_after)

        scopes = policy.scopes_for_method(request.method)
        claims = getattr(access, "claims", None) or {}
        raw_tenant = claims.get("tenant_id") if hasattr(claims, "get") else None
        tenant = str(raw_tenant) if raw_tenant else None

        async def _exchange() -> ServiceToken:
            assert token_exchange is not None  # noqa: S101 — гарантировано вызывающим
            return await retry_async(
                lambda: token_exchange.get_service_token(
                    subject_token=str(token_value),
                    audience=policy.audience,
                    scopes=scopes,
                    tenant=tenant,
                ),
                attempts=policy.max_retries,
                # Повторяем только безопасное: транспорт и 5xx IdP.
                retry_on=(httpx.TransportError, RetryableTokenExchangeError),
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
