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

import httpx
from fastmcp import FastMCP

from .downstream import InsufficientScopesError, RateLimitedError
from .executor import DownstreamExecutor
from .metrics import MetricsRegistry
from .resilience import CircuitOpenError
from .service_policy import ServicePolicy
from .shaping import DEFAULT_LIST_LIMIT, DEFAULT_MAX_CHARS, shape_response
from .token_exchange import TokenExchangeClient

logger = logging.getLogger(__name__)

BILLING_SERVICE_NAME = "billing"
_IDENTIFIER_TYPES = ("email", "inn", "external_id")

# Ключевые поля для проекции — «длинный хвост» полей не тащим в контекст LLM.
_PAYMENT_FIELDS = ["payment_id", "amount", "currency", "status", "paid_at"]
_INVOICE_FIELDS = [
    "invoice_id",
    "number",
    "customer_id",
    "amount",
    "currency",
    "status",
    "issued_at",
]


def _clamp(value: int, low: int = 1, high: int = 50) -> int:
    return max(low, min(high, value))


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
) -> dict[str, Callable[..., Awaitable[dict[str, Any]]]] | None:
    """Регистрирует 4 billing-tools; None — если политики billing нет.

    Возвращает исходные функции (как meta_tools.MetaTools) — нужны тестам.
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
    )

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
        except InsufficientScopesError as exc:
            return {"error": "insufficient_scopes", "message": str(exc)}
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
        (обычно 0 или 1 элемент), отформатированный шейпером.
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
        """Карточка клиента и его последние платежи (до ``limit`` штук).

        Сначала проверяет существование клиента; если карточки нет —
        возвращает ошибку не найденного клиента без второго вызова.
        """
        customer = await _call_and_shape("GET", f"/customers/{customer_id}")
        if isinstance(customer, dict) and "error" in customer:
            return customer
        payments = await _call_and_shape(
            "GET",
            f"/customers/{customer_id}/payments",
            params={"limit": _clamp(limit)},
            fields=_PAYMENT_FIELDS,
        )
        # Ошибка платежей не «съедается»: возвращается вместе с карточкой —
        # LLM видит и клиента, и причину (error-dict от шейпера).
        return {"customer": customer, "recent_payments": payments}

    async def get_order_status(order_id: str) -> dict[str, Any]:
        """Статус заказа и его последние события (таймлайн).

        Если события недоступны — возвращает хотя бы статус с подсказкой.
        """
        order = await _call_and_shape("GET", f"/orders/{order_id}")
        if isinstance(order, dict) and "error" in order:
            return order
        events = await _call_and_shape(
            "GET", f"/orders/{order_id}/events", params={"limit": 5}
        )
        result: dict[str, Any] = {"order": order}
        if isinstance(events, dict) and "error" in events:
            result["hint"] = "События заказа недоступны — показан только статус."
        else:
            result["recent_events"] = events
        return result

    async def search_invoices(
        query: str, status: str | None = None, limit: int = 20
    ) -> dict[str, Any]:
        """Поиск счетов (invoices) по тексту с фильтром по статусу.

        Возвращает список счетов с ключевыми полями; при переполнении —
        truncated=true и подсказка сузить фильтр.
        """
        params: dict[str, Any] = {"q": query, "limit": _clamp(limit, high=100)}
        if status:
            params["status"] = status
        return await _call_and_shape(
            "GET", "/invoices/search", params=params, fields=_INVOICE_FIELDS
        )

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
            "Возвращает карточку клиента и его последние платежи (сумма, валюта, "
            "статус, дата). По умолчанию до 10 платежей."
        ),
        "get_order_status": (
            "Статус заказа billing-сервиса плюс последние события заказа "
            "(таймлайн: создан/оплачен/отправлен и т.п.)."
        ),
        "search_invoices": (
            "Поиск счетов по тексту (номер, комментарий) с необязательным "
            "фильтром по статусу; возвращает ключевые поля счетов."
        ),
    }
    for name, fn in tools.items():
        mcp.tool(name=name, description=descriptions[name])(fn)

    logger.info("Billing-tools зарегистрированы: %s", sorted(tools))
    return tools