"""Курированные tools первого реального сервиса — billing (шаг 5).

Четыре tools под реальные сценарии поверх ``DownstreamExecutor`` (вариант Б):

  * find_customer_by_identifier — клиент по email/ИНН/external_id;
  * get_customer_recent_payments — карточка клиента + последние платежи
    (2 downstream-эндпоинта);
  * get_order_status — заказ + последние события (2 эндпоинта);
  * search_invoices — поиск счетов с фильтрами.

Скрытые параметры в схему tool'а не торчат: tenant_id берётся из claims
токена, X-API-Version — из политики сервиса, X-Request-ID генерит executor.
Каждый tool шейпит ответ (limit/fields/max_chars → truncated/hint) и
превращает ошибки 400/401/403/404/422/5xx в actionable-dict; ошибки
устойчивости (rate_limited / insufficient_scopes / circuit_open /
request_failed) — тоже dict'и с retry_after, а не stacktrace.
"""

import logging
from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import Any
from urllib.parse import quote

import httpx
from fastmcp import FastMCP

from .downstream import (
    InsufficientScopesError,
    RateLimitedError,
    UnidentifiableCallerError,
)
from .executor import DownstreamExecutor
from .metrics import MetricsRegistry
from .ratelimit import RateLimitBackendError
from .resilience import CircuitBreakerRegistry, CircuitOpenError
from .service_policy import ServicePolicy
from .shaping import DEFAULT_LIST_LIMIT, DEFAULT_MAX_CHARS, shape_response
from .token_exchange import TokenExchangeClient
from .utils import clamp

logger = logging.getLogger(__name__)

BILLING_SERVICE_NAME = "billing"
_IDENTIFIER_TYPES = ("email", "inn", "external_id")

# Ключевые поля для проекции — «длинный хвост» полей не тащим в контекст LLM.
_PAYMENT_FIELDS = ["payment_id", "amount", "currency", "paid_at"]
_INVOICE_FIELDS = [
    "invoice_id",
    "number",
    "customer_id",
    "amount",
    "currency",
    "issued_at",
]


def register_billing_tools(
    mcp: FastMCP,
    *,
    policies: Sequence[ServicePolicy],
    token_exchange: TokenExchangeClient | None = None,
    rate_limiter_factory: Callable[[ServicePolicy], Any] | None = None,
    metrics: MetricsRegistry | None = None,
    required_scopes: Sequence[str] = (),
    limit: int = DEFAULT_LIST_LIMIT,
    max_chars: int = DEFAULT_MAX_CHARS,
    client: httpx.AsyncClient | None = None,
    cleanup: list[Callable[[], Awaitable[None]]] | None = None,
    breaker_registry: CircuitBreakerRegistry | None = None,
) -> dict[str, Callable[..., Awaitable[dict[str, Any]]]] | None:
    """Регистрирует 4 billing-tools; None — если политики billing нет.

    Возвращает исходные функции (как meta_tools.MetaTools) — нужны тестам.

    FIX(N7): ``cleanup`` — стек очистки create_app; клиент DownstreamExecutor
    регистрируется и закрывается при shutdown (утечки httpx-клиентов нет).

    FIX(S3): ``breaker_registry`` — реестр readiness; внутренний breaker
    executor'а регистрируется в нём, open-состояние billing видно через /ready.
    """
    policy = next((p for p in policies if p.name == BILLING_SERVICE_NAME), None)
    if policy is None:
        logger.info("Billing-политика не найдена — курированные tools пропущены")
        return None

    limiter = rate_limiter_factory(policy) if rate_limiter_factory else None
    executor = DownstreamExecutor(
        policy,
        token_exchange,
        rate_limiter=limiter,
        metrics=metrics,
        required_scopes=required_scopes,
        client=client,
        breaker_registry=breaker_registry,
    )
    # FIX(N7): клиент executor'а — в cleanup-стек приложения.
    if cleanup is not None:
        cleanup.append(executor.aclose)

    async def _call_and_shape(
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        page_limit: int | None = None,
        fields: Sequence[str] | None = None,
    ) -> dict[str, Any]:
        """Вызов + шейп; ошибки устойчивости → dict для LLM (не исключение)."""
        try:
            response = await executor.call(method, path, params=params)
        except RateLimitedError as exc:
            return {
                "error": "rate_limited",
                "message": str(exc),
                "retry_after_seconds": round(exc.retry_after, 1),
            }
        except RateLimitBackendError as exc:
            # FIX(N6): backend лимитера недоступен (fail_closed) — actionable-dict.
            return {"error": "rate_limit_backend_unavailable", "message": str(exc)}
        except InsufficientScopesError as exc:
            return {"error": "insufficient_scopes", "message": str(exc)}
        except UnidentifiableCallerError as exc:
            # FIX(S2): валидный JWT без identity (client_id/sub) и без IP —
            # ключ rate-limiter'а не строится; actionable-dict, не stacktrace.
            return {"error": "unidentified_caller", "message": str(exc)}
        except CircuitOpenError as exc:
            return {
                "error": "circuit_open",
                "message": str(exc),
                "retry_after_seconds": round(exc.retry_after, 1),
            }
        except httpx.HTTPError as exc:
            return {
                "error": "request_failed",
                "message": f"Сбой запроса к сервису '{policy.name}': {exc}",
            }
        return shape_response(
            response, limit=page_limit or limit, max_chars=max_chars, fields=fields
        )

    async def find_customer_by_identifier(
        identifier: str, identifier_type: str = "email"
    ) -> dict[str, Any]:
        """Находит клиента billing-сервиса по идентификатору.

        identifier_type: email | inn | external_id. Возвращает список клиентов
        (обычно 0 или 1 элемент) — как и раньше, результат отдаёт шейпер.
        """
        if identifier_type not in _IDENTIFIER_TYPES:
            return {
                "error": "invalid_argument",
                "message": f"Неизвестный identifier_type={identifier_type!r}.",
                "hint": f"Допустимые значения: {', '.join(_IDENTIFIER_TYPES)}.",
            }
        return await _call_and_shape(
            "GET", "/customers", params={identifier_type: identifier}, page_limit=5
        )

    async def get_customer_recent_payments(customer_id: str, limit: int = 10) -> dict[str, Any]:
        """Карточка клиента + последние платежи (до ``limit`` штук).

        Сначала проверяет существование клиента; если карточки нет —
        возвращает ошибку не найденного клиента без второго вызова.
        """
        # FIX(N4): кодируем path-параметр, чтобы спецсимволы не меняли путь.
        cid = quote(str(customer_id), safe="")
        customer = await _call_and_shape("GET", f"/customers/{cid}")
        if isinstance(customer, dict) and "error" in customer:
            return customer
        payments = await _call_and_shape(
            "GET", f"/customers/{cid}/payments", params={"limit": clamp(limit, high=50)},
            fields=_PAYMENT_FIELDS,
        )
        # Ошибки платежей не «съедаются»: возвращаются вместе с карточкой —
        # LLM видит и причину (error-dict от шейпера).
        if isinstance(payments, dict) and "error" in payments:
            return {"customer": customer, "payments_error": payments}
        return {"customer": customer, "recent_payments": payments}

    async def get_order_status(order_id: str) -> dict[str, Any]:
        """Заказ + последние события (таймлайн).

        Если события недоступны — показан только статус.
        """
        # FIX(N4): кодируем path-параметр, чтобы спецсимволы не меняли путь.
        oid = quote(str(order_id), safe="")
        order = await _call_and_shape("GET", f"/orders/{oid}")
        if isinstance(order, dict) and "error" in order:
            return order
        events = await _call_and_shape(
            "GET", f"/orders/{oid}/events", params={"limit": clamp(5, high=20)}
        )
        result: dict[str, Any] = {"order": order}
        if isinstance(events, dict) and "error" in events:
            result["hint"] = "События заказа недоступны — показан только статус."
        else:
            result["recent_events"] = events
        return result

    async def search_invoices(query: str, status: str | None = None, limit: int = 20) -> dict[str, Any]:
        """Поиск счетов (invoices) по тексту с фильтрами."""
        params: dict[str, Any] = {"q": query, "limit": clamp(limit, high=100)}
        if status:
            params["status"] = status
        return await _call_and_shape("GET", "/invoices/search", params=params, fields=_INVOICE_FIELDS)

    tools: dict[str, Callable[..., Awaitable[dict[str, Any]]]] = {
        "find_customer_by_identifier": find_customer_by_identifier,
        "get_customer_recent_payments": get_customer_recent_payments,
        "get_order_status": get_order_status,
        "search_invoices": search_invoices,
    }

    descriptions = {
        "find_customer_by_identifier": (
            "Находит клиента billing-сервиса по email, ИНН или внешнему id. "
            "Используйте первым шагом перед get_customer_recent_payments."
        ),
        "get_customer_recent_payments": (
            "Возвращает карточку клиента (сумма, валюта, дата) и последние "
            "платежи. По умолчанию до 10 платежей."
        ),
        "get_order_status": (
            "Статус заказа billing-сервиса плюс последние события заказа "
            "(таймлайн: создан/оплачен/отправлен и т.п.)."
        ),
        "search_invoices": (
            "Поиск счетов (invoices) по тексту с фильтрами по статусу; при "
            "переполнении — truncated=true и подсказка сузить фильтр."
        ),
    }
    for name, fn in tools.items():
        mcp.tool(name=name, description=descriptions[name])(fn)

    logger.info("Billing-tools зарегистрированы: %s", sorted(tools))
    return tools
