"""Per-request downstream executor — вариант Б из ТЗ шага 4.

Сгенерированные ``from_openapi``-tools получают per-user Authorization через
event hook httpx (downstream.py): hook читает contextvar на каждый запрос, и
токены пользователей не смешиваются. Для курированных tools используется
явный executor: каждый вызов сам собирает заголовки — Authorization из token
exchange для ТЕКУЩЕГО вызывающего плюс скрытые X-Tenant-ID (из claims),
X-API-Version (из политики) и X-Request-ID (генерится на вызов). httpx-клиент
может быть общим: Authorization передаётся per-request, а не через hook.

Пайплайн ``call()``:
  1. REQUIRED_SCOPES gate (scopes вызывающего);
  2. Rate limit по ключу вызывающего — FIX(S2): тот же резолв, что и в
     downstream-hook'е (client_id → sub claim → IP запроса; общий
     "anonymous"-бакет неallows исчерпать квоту всех); backend off|local|redis,
     namespace = сервис;
  3. Token exchange через breaker + retry (transport / 5xx IdP); tenant из
     claims уходит в ключ кэша обменного токена;
  4. HTTP-вызов с timeout; идемпотентные методы (GET/HEAD) получают один
     транспортный retry — неидемпотентные не повторяются никогда;
  5. Метрики: requests_total / errors_total / latency_seconds /
     token_exchange_total / token_exchange_errors_total + gauge состояния
     circuit breaker'а.

Без auth-контекста (dev-mode) вызов идёт без Bearer — тот же passthrough,
что и у hook-пути.
"""

import functools
import logging
import time
import uuid
from collections.abc import Mapping, Sequence
from typing import Any

import httpx

from .downstream import (
    InsufficientScopesError,
    RateLimitedError,
    TokenExchangeNotConfiguredError,
    UnauthenticatedError,
    UnidentifiableCallerError,
    resolve_caller_key,
)
from .metrics import MetricsRegistry
from .resilience import CircuitBreaker, CircuitBreakerRegistry, guarded_response, retry_async
from .service_policy import ServicePolicy
from .shaping import request_limited
from .token_exchange import RetryableTokenExchangeError, ServiceToken, TokenExchangeClient

logger = logging.getLogger(__name__)

_IDEMPOTENT_METHODS = frozenset({"GET", "HEAD"})


class ExecutorContext:
    """Снимок auth-контекста текущего MCP-вызова (из fastmcp contextvar)."""

    def __init__(
        self,
        *,
        token: str,
        client_id: str = "anonymous",
        scopes: Sequence[str] = (),
        claims: Mapping[str, Any] | None = None,
    ) -> None:
        self.token = token
        self.client_id = client_id
        self.scopes = tuple(scopes)
        self.claims: Mapping[str, Any] = claims or {}


def current_executor_context() -> ExecutorContext | None:
    """AccessToken из контекста fastmcp → ExecutorContext либо None.

    Ленивый импорт + guard — модуль должен импортироваться и в юнитах,
    где fastmcp-контекст не поднят (тот же приём, что в downstream.py).
    """
    try:
        from fastmcp.server.dependencies import get_access_token
    except ImportError:  # pragma: no cover
        return None
    try:
        access = get_access_token()
    except Exception:  # noqa: BLE001 — нет контекста ≠ падение запроса
        return None
    if access is None or not getattr(access, "token", None):
        return None
    return ExecutorContext(
        token=str(access.token),
        client_id=str(getattr(access, "client_id", None) or "anonymous"),
        scopes=tuple(str(scope) for scope in (getattr(access, "scopes", None) or [])),
        claims=getattr(access, "claims", None) or {},
    )


class DownstreamExecutor:
    """Явный executor одного сервиса: exchange + resilience + метрики."""

    def __init__(
        self,
        policy: ServicePolicy,
        token_exchange: TokenExchangeClient | None = None,
        *,
        rate_limiter: Any | None = None,
        breaker: CircuitBreaker | None = None,
        breaker_registry: CircuitBreakerRegistry | None = None,
        required_scopes: Sequence[str] = (),
        metrics: MetricsRegistry | None = None,
        client: httpx.AsyncClient | None = None,
        require_auth: bool = False,
        http_breaker: CircuitBreaker | None = None,
    ) -> None:
        self._require_auth = require_auth  # FIX(S5): fail closed без токена
        self._policy = policy
        self._exchange = token_exchange
        self._rate_limiter = rate_limiter
        self._breaker = breaker or CircuitBreaker(
            name=policy.name,
            failure_threshold=policy.cb_failure_threshold,
            recovery_timeout=policy.cb_recovery_seconds,
        )
        # FIX(S3): breaker executor'а — под наблюдением /ready (реестр
        # создаёт create_app; None — юниты/внешнее использование).
        if breaker_registry is not None:
            breaker_registry.register(self._breaker)
        # FIX(audit2-3): отдельный breaker HTTP-вызова сервиса (5xx/таймауты);
        # self._breaker защищает только обмен токена у IdP.
        self._http_breaker = http_breaker or CircuitBreaker(
            name=f"{policy.name}:http",  # FIX(audit3-7)
            failure_threshold=policy.cb_failure_threshold,
            recovery_timeout=policy.cb_recovery_seconds,
        )
        if breaker_registry is not None:
            breaker_registry.register(self._http_breaker)
        self._required_scopes = tuple(required_scopes)
        self._metrics = metrics
        if metrics is not None:
            # Gauge состояния breaker'а виден в /metrics: readiness не дёргает
            # downstream живым вызовом, состояние видно здесь.
            metrics.register_gauge("circuit_breaker", lambda: {policy.name: self._breaker.state})
            # FIX(audit3-7): HTTP-breaker в отдельной секции (секция circuit_breaker
            # сохраняет прежний формат).
            metrics.register_gauge(
                "circuit_breaker_http",
                lambda: {self._http_breaker.name: self._http_breaker.state},
            )
        if client is None:
            kwargs: dict[str, Any] = {"timeout": policy.timeout}
            if policy.base_url:
                kwargs["base_url"] = policy.base_url
            self._client = httpx.AsyncClient(**kwargs)
        else:
            self._client = client

    @property
    def breaker(self) -> CircuitBreaker:
        return self._breaker

    async def _do_exchange(
        self, subject_token: str, scopes: Sequence[str], *, tenant: str | None = None
    ) -> ServiceToken:
        """Одна попытка обмена токена (именованная корутина вместо lambda — FIX 4.3).

        Раньше ``retry_async`` получала ``lambda: exchange.get_service_token(...)``:
        в stacktrace при сбое кадр назывался ``<lambda>``, а сужение/assert
        ``self._exchange is not None`` приходил дублировать в замыкании. Теперь
        это отдельный метод со своей сигнатурой; retry_async получает
        ``functools.partial`` на него (обратная совместимость контракта не
        меняется — тот же exchange с audience политики сервиса).
        """
        exchange = self._exchange
        if exchange is None:  # FIX(audit2-2): управляемая ошибка вместо assert
            raise TokenExchangeNotConfiguredError(self._policy.name)
        return await exchange.get_service_token(
            subject_token=subject_token,
            audience=self._policy.audience,
            scopes=scopes,
            tenant=tenant,
        )

    async def _service_token(
        self, subject_token: str, scopes: Sequence[str], *, tenant: str | None = None
    ) -> ServiceToken:
        """Exchange с метриками и retry (transport + 5xx IdP).

        token_exchange_total инкрементится на КАЖДЫЙ вызов — при
        TOKEN_CACHE_BACKEND=none это число и есть число реальных обменом.

        FIX(4.3): lambda внутри retry_async заменена именованным методом
        ``_do_exchange`` (через functools.partial) — читаемый stacktrace и
        единственная точка сужения ``self._exchange``.
        """
        if self._metrics is not None:
            self._metrics.incr("token_exchange_total", service=self._policy.name)
        try:
            return await retry_async(
                functools.partial(self._do_exchange, subject_token, scopes, tenant=tenant),
                attempts=self._policy.max_retries,
                retry_on=(httpx.TransportError, RetryableTokenExchangeError),
            )
        except Exception:
            if self._metrics is not None:
                self._metrics.incr("token_exchange_errors_total", service=self._policy.name)
            raise

    async def call(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        json_body: Mapping[str, Any] | None = None,
        scopes: Sequence[str] | None = None,
        extra_headers: Mapping[str, str] | None = None,
    ) -> httpx.Response:
        """Один downstream-вызов от имени текущего вызывающего."""
        policy = self._policy
        started = time.monotonic()
        if self._metrics is not None:
            self._metrics.incr("requests_total", service=policy.name)

        headers: dict[str, str] = {
            "X-Request-ID": uuid.uuid4().hex,
            "Accept": "application/json",
        }
        if policy.api_version:
            headers["X-API-Version"] = policy.api_version
        if extra_headers:
            headers.update(extra_headers)

        context = current_executor_context()
        if context is None and self._require_auth:
            self._observe(started, error=True)
            raise UnauthenticatedError(policy.name)
        tenant: str | None = None
        if context is not None:
            # 1. Scopes gateway'а: хотя бы один из required_scopes.
            if self._required_scopes and not set(context.scopes) & set(self._required_scopes):
                raise InsufficientScopesError(
                    policy.name, list(self._required_scopes), sorted(context.scopes)
                )
            # 2. Rate limit по вызывающему (backend off|local|redis).
            # FIX(S2): ключ резолвится тем же resolve_caller_key, что и в
            # downstream-hook'е: client_id → sub claim → IP запроса. Дефолтный
            # "anonymous" ExecutorContext.client_id больше не общий бакет —
            # плейсхолдер уходит на sub/ip; при отсутствии всех источников
            # вызов отклоняется, а не делит квоту со всеми.
            if self._rate_limiter is not None:
                caller_key = resolve_caller_key(context)
                if caller_key is None:
                    raise UnidentifiableCallerError(policy.name)
                result = await self._rate_limiter.check(caller_key)
                if not result.allowed:
                    raise RateLimitedError(caller_key, result.retry_after)
            # Скрытые параметры: tenant из claims, не из схемы tool'а.
            raw_tenant = context.claims.get("tenant_id")
            if raw_tenant:
                tenant = str(raw_tenant)
                headers["X-Tenant-ID"] = tenant
            # 3. Exchange под целевой сервис (через breaker).
            try:
                token = await self._breaker.call(
                    lambda: self._service_token(
                        context.token,
                        tuple(scopes or policy.scopes_for_method(method)),
                        tenant=tenant,
                    )
                )
            except Exception:
                # FIX: сбой exchange (до HTTP-вызова) не учитывался в
                # errors_total/latency_seconds — учёт срабатывал только на
                # HTTP-ошибках; test_executor_counts_exchange_error ожидает
                # учёт всех неудачных вызовов.
                self._observe(started, error=True)
                raise
            headers["Authorization"] = f"Bearer {token.access_token}"

        # 4. HTTP-вызов; retry только для идемпотентных методов.
        idempotent = method.upper() in _IDEMPOTENT_METHODS

        async def _send() -> httpx.Response:
            return await request_limited(
                self._client,
                method,
                path,
                params=params or None,
                json=json_body,
                headers=headers,
            )

        try:
            response = await retry_async(
                functools.partial(guarded_response, self._http_breaker, _send),
                attempts=1 if idempotent else 0,
                base_delay=0.25,
                retry_on=(httpx.TransportError,),
            )
        except Exception:
            self._observe(started, error=True)
            raise
        self._observe(started, error=response.status_code >= 400)
        return response

    def _observe(self, started: float, *, error: bool) -> None:
        if self._metrics is None:
            return
        self._metrics.observe_latency(
            "latency_seconds", time.monotonic() - started, service=self._policy.name
        )
        if error:
            self._metrics.incr("errors_total", service=self._policy.name)

    async def aclose(self) -> None:
        await self._client.aclose()
