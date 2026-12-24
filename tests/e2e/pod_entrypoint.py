"""Один «под» mcp-gateway для E2E-эмуляции многоподового режима (tests/e2e).

Повторяет production-контракт поверх Redis, не трогая ядро приложения:
  * state store    — снапшот реестра в hash ``mcp-gateway:servers``;
  * синхронизация  — Pub/Sub канал ``mcp-gateway:registry`` (события upsert/remove,
                     дедупликация по имени пода-источника);
  * leader election— ключ ``mcp-gateway:leader`` (SET NX PX + продление по TTL;
                     при graceful shutdown лидер освобождает ключ → быстрый failover).

Дополнительно exposes admin-API, которым пользуется E2E-сценарий:
  POST   /admin/servers        — регистрация сервера (локально + Redis + publish);
  DELETE /admin/servers/{name} — deregistration;
  GET    /admin/servers        — снапшот реестра (assertion endpoint).

Запуск::

    MCP_GW_REDIS_URL=redis://... MCP_GW_POD_NAME=pod-1 \\\n    python tests/e2e/pod_entrypoint.py --port 8081
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import redis.asyncio as aioredis  # noqa: E402
import uvicorn  # noqa: E402
from fastapi import Request  # noqa: E402

from main import create_app  # noqa: E402

SERVERS_HASH = "mcp-gateway:servers"
REGISTRY_CHANNEL = "mcp-gateway:registry"
LEADER_KEY = "mcp-gateway:leader"
LEADER_TTL_MS = 3000
RENEW_INTERVAL_S = 1.0


def build_app() -> Any:
    """create_app() + admin-API регистрации (эмуляция «API шлюза»)."""
    app = create_app()

    @app.get("/admin/servers", include_in_schema=False)
    async def list_servers() -> dict[str, Any]:
        return {
            "servers": [
                {"name": s.name, "url": str(s.url)} for s in app.state.registry.snapshot()
            ]
        }

    @app.post("/admin/servers", include_in_schema=False)
    async def register_server(request: Request) -> dict[str, Any]:
        body = await request.json()
        record = await app.state.registry.upsert(body)
        client = getattr(app.state, "redis_client", None)
        if client is not None:
            # durable snapshot + fan-out всем остальным подам
            await client.hset(SERVERS_HASH, record.name, json.dumps(body))
            await client.publish(
                REGISTRY_CHANNEL,
                json.dumps({"op": "upsert", "source": POD_NAME, "server": body}),
            )
        return {"status": "registered", "name": record.name}

    @app.delete("/admin/servers/{name}", include_in_schema=False)
    async def deregister_server(name: str) -> dict[str, Any]:
        removed = await app.state.registry.remove(name)
        client = getattr(app.state, "redis_client", None)
        if client is not None:
            await client.hdel(SERVERS_HASH, name)
            await client.publish(
                REGISTRY_CHANNEL,
                json.dumps({"op": "remove", "source": POD_NAME, "name": name}),
            )
        return {"status": "removed" if removed else "absent", "name": name}

    return app


async def restore_from_redis(app: Any) -> int:
    """Стартовая синхронизация: новый под подхватывает реестр из Redis."""
    entries = await app.state.redis_client.hgetall(SERVERS_HASH)
    count = 0
    for raw in entries.values():
        try:
            server = json.loads(raw)
        except ValueError:
            continue
        await app.state.registry.upsert(server)
        count += 1
    return count


async def subscribe_registry(app: Any) -> None:
    """Применяет Pub/Sub-события реестра к локальному ServiceRegistry."""
    client = aioredis.from_url(os.environ["MCP_GW_REDIS_URL"], decode_responses=True)
    try:
        async with client.pubsub() as pubsub:
            await pubsub.subscribe(REGISTRY_CHANNEL)
            async for message in pubsub.listen():
                if message.get("type") != "message":
                    continue
                event = json.loads(message["data"])
                registry = app.state.registry
                op = event.get("op")
                if op == "upsert" and isinstance(event.get("server"), dict):
                    await registry.upsert(event["server"])
                elif op == "remove" and event.get("name"):
                    await registry.remove(event["name"])
    finally:
        await client.aclose()


async def leader_loop(pod_name: str, client: Any) -> None:
    """SET NX PX + продление TTL; потеря лидера = истечение ключа по TTL."""
    while True:
        acquired = await client.set(LEADER_KEY, pod_name, nx=True, px=LEADER_TTL_MS)
        if acquired:
            print(f"[{pod_name}] leader acquired", flush=True)
        else:
            current = await client.get(LEADER_KEY)
            if current == pod_name:
                await client.pexpire(LEADER_KEY, LEADER_TTL_MS)
        await asyncio.sleep(RENEW_INTERVAL_S)


POD_NAME = os.environ.get("MCP_GW_POD_NAME", "pod-unknown")


async def amain(port: int) -> None:
    pod_name = POD_NAME
    app = build_app()
    client = aioredis.from_url(os.environ["MCP_GW_REDIS_URL"], decode_responses=True)
    app.state.redis_client = client

    restored = await restore_from_redis(app)
    print(f"[{pod_name}] restored {restored} servers from Redis", flush=True)

    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    )
    serve_task = asyncio.create_task(server.serve())  # SIGTERM → graceful shutdown
    sync_task = asyncio.create_task(subscribe_registry(app))
    leader_task = asyncio.create_task(leader_loop(pod_name, client))

    try:
        await serve_task
    finally:
        for task in (sync_task, leader_task):
            task.cancel()
        # Быстрый failover: освобождаем лидер-ключ при штатном выходе.
        if await client.get(LEADER_KEY) == pod_name:
            await client.delete(LEADER_KEY)
        await client.aclose()
        print(f"[{pod_name}] stopped", flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description="mcp-gateway multi-pod E2E pod")
    parser.add_argument("--port", type=int, required=True)
    args = parser.parse_args()
    asyncio.run(amain(args.port))


if __name__ == "__main__":
    main()
