"""Per-service httpx-клиент: Bearer от имени пользователя + resilience.

Event hook на запрос добавляет ``Authorization`` из контекста текущего
MCP-вызова (``get_access_token()`` — contextvar, который заполняет fastmcp):

1. REQUIRED_SCOPES: у вызывающего должен быть хотя бы один из обязательных
   scopes gateway'а (иначе InsufficientScopesError до похода к IdP).
2. Rate limit по ключу вызывающего (+ namespace сервиса) — backend off|local|redis.
   FIX(S2): ключ строится как client_id → sub claim → IP запроса (contextvar,
   ставит middleware в server.py); общего "anonymous"-бакета больше нет —
   исчерпать лимит всех через него нельзя. Валидный JWT без identity и без
   IP отклоняется (UnidentifiableCallerError).
3. Scopes по методу: GET/HEAD → scopes_read, остальные → scopes_write.
4. Token exchange (subject = входящий токен пользователя) через breaker+retry;
   ретраятся только транспортные ошибки и 5xx IdP (RetryableTokenExchangeError);
   tenant из claims уходит в ключ кэша обменного токена.

Без auth-контекста (dev-mode, фоновые задачи) запрос идёт без Bearer —
passthrough; при наличии limiter'а и известном IP он лимитируется по ip:<addr>.
Токены в логах не фигурируют: hook логирует только на уровне
TokenExchangeClient (префикс cache-key).
"""

import logging
from collections.abc import Sequence
from contextvars import ContextVar, Token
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

# FIX(S2): IP клиента текущего HTTP-запроса — ставит middleware в server.py из
# Starlette Request. Fallback-ключ rate-limiter'а, когда у токена нет ни
# client_id, ни sub (вместо общего "anonymous"-бакета на всех).
_client_ip_var: ContextVar[str | None] = ContextVar("mcp_gateway_client_ip", default=None)

# Значения client_id, которые считаем отсутствующей identity: auth.py ставит
# "unknown" последним fallback'ом AccessToken.client_id — общий бакет "unknown"
# так же allows исчерпание лимита всем, как и "anonymous".
_PLACEHOLDER_CLIENT_IDS = frozenset({"", "unknown"})


def set_current_client_ip(ip: str | None) -> Token[str | None]:
    """Ставит IP клиента текущего запроса в contextvar.

    Args:
        ip: Адрес клиента (``Request.client.host``) или None, если неизвестен.

    Returns:
        Токен ContextVar для ``reset_current_client_ip``.
    """
    return _client_ip_var.set(ip)


def reset_current_client_ip(token: Token[str | None]) -> None:
    """Возвращает IP клиента к предыдущему значению (finally в middleware)."""
    _client_ip_var.reset(token)


def get_current_client_ip() -> str | None:
    """IP клиента из contextvar; None — вне request-контекста."""
    return _client_ip_var.get()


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

    def __init__(self, service: str, required: Sequence[str], granted: Sequence[str]) -> None:
        super().__init__(
            f"Недостаточно scopes для вызова сервиса '{service}': нужен один из "
            f"[{', '.join(required)}]; у вызывающего токена есть "
            f"[{', '.join(granted) or 'ничего из требуемых'}]. "
            "Запросите недостающий scope на IdP (token с audience gateway'а)."
        )
        self.service = service
        self.required = tuple(required)


class UnidentifiableCallerError(RuntimeError):
    """Валидный JWT, но нет identity для ключа rate-limiter'а (client_id/sub/IP).

    FIX(S2): без ключа вызывающий попал бы в общий бакет — злоумышленник мог
    бы исчерпать квоту всех через него. Отклоняем, а не делим бакет.
    """

    def __init__(self, service: str) -> None:
        super().__init__(
            f"Не удалось идентифицировать вызывающего для сервиса '{service}': "
            "в токене нет client_id/sub, и IP запроса неизвестен — ключ "
            "rate-limiter'а не строится; вызов отклонён (защита от общего "
            "anonymous-бакета)."
        )
        self.service = service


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


def resolve_caller_key(access: Any) -> str | None:
    """Ключ rate-limiter'а вызывающего: client_id → sub claim → IP запроса.

    FIX(S2): вместо глобального fallback "anonymous" — общий бакет позволял
    одному атакующему исчерпать квоту всех. Префиксы (``sub:``/``ip:``)
    неймспейсят источник identity, чтобы разные субъекты не коллидировали.

    Args:
        access: AccessToken fastmcp (или дакл-тип с client_id/claims).

    Returns:
        Строка-ключ либо None, если identity неразрешима — вызывающая сторона
        решает (отклонить или fallback).
    """
    claims = getattr(access, "claims", None) or {}
    client_id = str(getattr(access, "client_id", None) or "")
    if client_id and client_id not in _PLACEHOLDER_CLIENT_IDS:
        return client_id
    sub = claims.get("sub") if hasattr(claims, "get") else None
    if sub:
        return f"sub:{sub}"
    ip = get_current_client_ip()
    if ip:
        return f"ip:{ip}"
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
            # dev-mode / нет auth-контекста — passthrough. FIX(S2): если есть
            # limiter и известен IP вызывающего (middleware), лимитируем по
            # ip:<addr> — анонимный трафик не падает в общий бакет со всеми.
            # Фоновые задачи без request-контекста не идентифицируемы — пропуск.
            if rate_limiter is not None:
                anon_ip = get_current_client_ip()
                if anon_ip is not None:
                    subject = f"ip:{anon_ip}"
                    result = await rate_limiter.check(subject)
                    if not result.allowed:
                        raise RateLimitedError(subject, result.retry_after)
            return

        # FIX(S2): ключ client_id → sub → IP; общего "anonymous"-бакета нет.
        caller_key = resolve_caller_key(access)

        # Scopes gateway'а: хотя бы один из required_scopes (шаг 1 ТЗ).
        if required_scopes:
            granted = {str(scope) for scope in (getattr(access, "scopes", None) or [])}
            if not granted & set(required_scopes):
                raise InsufficientScopesError(policy.name, list(required_scopes), sorted(granted))

        if rate_limiter is not None:
            if caller_key is None:
                # Валидный JWT без identity и без IP — отклоняем, а не сажаем
                # в общий бакет (иначе лимит всех исчерпывается одним).
                raise UnidentifiableCallerError(policy.name)
            result = await rate_limiter.check(caller_key)
            if not result.allowed:
                raise RateLimitedError(caller_key, result.retry_after)

        scopes = policy.scopes_for_method(request.method)
        claims = getattr(access, "claims", None) or {}
        raw_tenant = claims.get("tenant_id") if hasattr(claims, "get") else None
        tenant = str(raw_tenant) if raw_tenant else None

        async def _exchange() -> ServiceToken:
            assert token_exchange is not None  # гарантировано вызывающим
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
