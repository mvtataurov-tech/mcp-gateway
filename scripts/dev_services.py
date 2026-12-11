#!/usr/bin/env python3
"""Мок downstream-микросервиса для локальной проверки mcp-gateway.

Один скрипт — два сервиса (--name orders|customers). Эндпоинты с тегом agent
становятся прямыми инструментами (route maps), а в ответе возвращают эхо
decoded claims обменного токена из заголовка Authorization — так smoke
проверяет, что вниз ушёл токен С ПРАВИЛЬНОЙ audience/scopes от имени пользователя.

Запуск:
  uv run python scripts/dev_services.py --name orders    --port 8081
  uv run python scripts/dev_services.py --name customers --port 8082
"""

import argparse
from typing import Any

import jwt as pyjwt
import uvicorn
from fastapi import FastAPI, Request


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

    else:
        raise SystemExit(f"Неизвестный сервис: {name} (orders|customers)")

    return app


def main() -> None:
    parser = argparse.ArgumentParser(description="Dev mock микросервиса")
    parser.add_argument("--name", required=True, choices=["orders", "customers"])
    parser.add_argument("--port", type=int, default=8081)
    args = parser.parse_args()

    app = create_app(args.name, args.port)
    print(f"[dev-{args.name}] http://localhost:{args.port} (openapi: /openapi.json)", flush=True)
    uvicorn.run(app, host="0.0.0.0", port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
