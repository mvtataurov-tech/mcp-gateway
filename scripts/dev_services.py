#!/usr/bin/env python3
"""Мок downstream-микросервиса для локальной проверки mcp-gateway.

Один скрипт — три сервиса (--name orders|customers|billing). Эндпоинты с тегом agent
становятся прямыми инструментами (route maps), а в ответе возвращают эхо
decoded claims обменного токена из заголовка Authorization — так smoke
проверяет, что вниз ушёл токен С ПРАВИЛЬНОЙ audience/scopes от имени пользователя.

billing — мок первого реального сервиса для курированных tools (шаг 5):
клиенты/платежи/заказы/счета + намеренно «внутренние» поля в ответах, чтобы
проекция полей шейпера была видна. Неизвестный id → 404.

Запуск:
  uv run python scripts/dev_services.py --name orders    --port 8081
  uv run python scripts/dev_services.py --name customers --port 8082
  uv run python scripts/dev_services.py --name billing   --port 8083
"""

import argparse
from typing import Any

import jwt as pyjwt
import uvicorn
from fastapi import FastAPI, HTTPException, Request


def _auth_info(request: Request) -> dict[str, Any]:
    """Что реально получил сервис по Authorization (без проверки подписи)."""
    header = request.headers.get("authorization", "")
    if not header.startswith("Bearer "):
        return {"present": False}
    token = header.removeprefix("Bearer ").strip()
    try:
        claims: dict[str, Any] = pyjwt.decode(token, options={"verify_signature": False})
    except Exception:  # noqa: BLE001
        claims = {}
    return {
        "present": True,
        "token_prefix": token[:12],
        "aud": claims.get("aud"),
        "scope": claims.get("scope"),
        "sub": claims.get("sub"),
    }


_BILLING_CUSTOMERS = [
    {
        "customer_id": "c-1",
        "name": "Demo Customer",
        "email": "demo@example.com",
        "inn": "7700000001",
        "external_id": "ext-1",
        "internal_note": "служебное поле — должно отсеиваться проекцией полей",
    },
    {
        "customer_id": "c-2",
        "name": "Second Customer",
        "email": "second@example.com",
        "inn": "7700000002",
        "external_id": "ext-2",
        "internal_note": "ещё одно служебное поле",
    },
]

_BILLING_PAYMENTS = [
    {
        "payment_id": f"pay-{i}",
        "amount": 100.0 + i,
        "currency": "RUB",
        "status": "succeeded",
        "paid_at": f"2026-12-{10 + i:02d}T10:00:00Z",
        "internal_flag": True,  # отсеивается проекцией
    }
    for i in range(1, 6)
]


def create_app(name: str, port: int) -> FastAPI:
    app = FastAPI(title=f"{name}-svc (dev mock)", version="1.0.0")

    @app.get("/health", include_in_schema=False)
    async def health() -> dict[str, str]:
        return {"status": "ok", "service": name}

    if name == "orders":

        @app.get("/orders/{order_id}", tags=["agent"], summary="Заказ по id")
        async def get_order(order_id: str, request: Request) -> dict[str, Any]:
            return {
                "order_id": order_id,
                "status": "new",
                "total": 1999.0,
                "downstream_auth": _auth_info(request),
            }

        @app.post("/orders", tags=["agent"], summary="Создать заказ")
        async def create_order(request: Request) -> dict[str, Any]:
            return {
                "order_id": "ord-new",
                "status": "created",
                "downstream_auth": _auth_info(request),
            }

    elif name == "customers":

        @app.get("/customers/{customer_id}", tags=["agent"], summary="Клиент по id")
        async def get_customer(customer_id: str, request: Request) -> dict[str, Any]:
            return {
                "customer_id": customer_id,
                "name": "Demo Customer",
                "downstream_auth": _auth_info(request),
            }

    elif name == "billing":

        @app.get("/customers", tags=["agent"], summary="Поиск клиентов")
        async def search_customers(
            email: str | None = None,
            inn: str | None = None,
            external_id: str | None = None,
        ) -> list[dict[str, Any]]:
            found = _BILLING_CUSTOMERS
            if email:
                found = [c for c in found if c["email"] == email]
            if inn:
                found = [c for c in found if c["inn"] == inn]
            if external_id:
                found = [c for c in found if c["external_id"] == external_id]
            return found

        @app.get("/customers/{customer_id}", tags=["agent"], summary="Клиент по id")
        async def get_customer(customer_id: str) -> dict[str, Any]:
            for customer in _BILLING_CUSTOMERS:
                if customer["customer_id"] == customer_id:
                    return customer
            raise HTTPException(status_code=404, detail=f"customer {customer_id} not found")

        @app.get("/customers/{customer_id}/payments", tags=["agent"], summary="Платежи клиента")
        async def get_payments(customer_id: str, limit: int = 10) -> list[dict[str, Any]]:
            for customer in _BILLING_CUSTOMERS:
                if customer["customer_id"] == customer_id:
                    return _BILLING_PAYMENTS[:limit]
            raise HTTPException(status_code=404, detail=f"customer {customer_id} not found")

        @app.get("/orders/{order_id}", tags=["agent"], summary="Заказ по id")
        async def get_order(order_id: str) -> dict[str, Any]:
            if order_id == "ord-missing":
                raise HTTPException(status_code=404, detail=f"order {order_id} not found")
            return {
                "order_id": order_id,
                "status": "paid",
                "total": 1999.0,
                "currency": "RUB",
            }

        @app.get("/orders/{order_id}/events", tags=["agent"], summary="События заказа")
        async def get_order_events(order_id: str, limit: int = 5) -> list[dict[str, Any]]:
            if order_id == "ord-missing":
                raise HTTPException(status_code=404, detail=f"order {order_id} not found")
            return [
                {"event_id": f"ev-{i}", "type": t, "at": f"2026-12-{10 + i:02d}T09:00:00Z"}
                for i, t in enumerate(["created", "paid", "invoiced"], start=1)
            ][:limit]

        @app.get("/invoices/search", tags=["agent"], summary="Поиск счетов")
        async def search_invoices(
            q: str = "",
            status: str | None = None,
            limit: int = 20,
        ) -> list[dict[str, Any]]:
            invoices = [
                {
                    "invoice_id": f"inv-{i}",
                    "number": f"INV-2026-{100 + i}",
                    "customer_id": f"c-{(i % 2) + 1}",
                    "amount": 500.0 * i,
                    "currency": "RUB",
                    "status": status or ("paid" if i % 2 == 0 else "issued"),
                    "issued_at": f"2026-12-{08 + i:02d}T08:00:00Z",
                    "internal_note": "служебное поле для проекции",
                }
                for i in range(1, 9)
            ]
            if q:
                invoices = [inv for inv in invoices if q.lower() in inv["number"].lower()]
            return invoices[:limit]

    else:
        raise SystemExit(f"Неизвестный сервис: {name} (orders|customers|billing)")

    return app


def main() -> None:
    parser = argparse.ArgumentParser(description="Dev mock микросервиса")
    parser.add_argument("--name", required=True, choices=["orders", "customers", "billing"])
    parser.add_argument("--port", type=int, default=8081)
    args = parser.parse_args()

    app = create_app(args.name, args.port)
    print(f"[dev-{args.name}] http://localhost:{args.port} (openapi: /openapi.json)", flush=True)
    uvicorn.run(app, host="0.0.0.0", port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
