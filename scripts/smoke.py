#!/usr/bin/env python3
"""E2E smoke mcp-gateway: gateway + dev IdP + мок-сервисы должны быть подняты.

Проверяет (по одному пункту на требование недели 2):
  1. /health и /ready отвечают;
  2. POST /mcp БЕЗ токена → 401 (OAuth 2.1 resource server);
  3. tools/list с Bearer → видны whoami/list_services и инструменты сервисов;
  4. whoami → client_id пользователя из входящего токена;
  5. вызов orders-инструмента → мок получил обменный токен
     с aud=orders-api и scope orders.read (on-behalf-of, правильная audience).

Запуск: uv run python scripts/smoke.py [--gateway URL] [--idp URL]
Код возврата: 0 — все проверки, 1 — есть упавшие.
"""

import argparse
import json
import sys
from typing import Any

import httpx

MCP_HEADERS = {
    "Accept": "application/json, text/event-stream",
    "Content-Type": "application/json",
}

RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    RESULTS.append((name, ok, detail))
    mark = "\033[32mPASS\033[0m" if ok else "\033[31mFAIL\033[0m"
    print(f"  [{mark}] {name}" + (f" — {detail}" if detail else ""), flush=True)


def parse_mcp(resp: httpx.Response) -> dict[str, Any] | None:
    """Достаёт JSON-RPC ответ из streamable HTTP (plain json или SSE data:)."""
    text = resp.text.strip()
    if not text:
        return None
    try:
        parsed: Any = json.loads(text)
        return parsed if isinstance(parsed, dict) else None
    except ValueError:
        pass
    for line in text.splitlines():
        if line.startswith("data:"):
            payload = line[len("data:") :].strip()
            try:
                data: Any = json.loads(payload)
            except ValueError:
                continue
            if isinstance(data, dict) and ("result" in data or "error" in data):
                return data
    return None


def rpc(
    gateway: str,
    method: str,
    params: dict[str, Any] | None = None,
    token: str | None = None,
) -> httpx.Response:
    headers = dict(MCP_HEADERS)
    if token:
        headers["Authorization"] = f"Bearer {token}"
    body: dict[str, Any] = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": method,
        "params": params or {},
    }
    return httpx.post(f"{gateway}/mcp", headers=headers, json=body, timeout=30.0)


def result_text(rpc_response: dict[str, Any] | None) -> str:
    """Склеивает content[].text из результата tools/call."""
    if not rpc_response or "result" not in rpc_response:
        return json.dumps(rpc_response or {})
    result = rpc_response["result"]
    chunks: list[str] = []
    for item in result.get("content", []) if isinstance(result, dict) else []:
        if isinstance(item, dict) and item.get("type") == "text":
            chunks.append(str(item.get("text", "")))
    return "\n".join(chunks) or json.dumps(result)


def main() -> None:
    parser = argparse.ArgumentParser(description="E2E smoke mcp-gateway")
    parser.add_argument("--gateway", default="http://localhost:8080")
    parser.add_argument("--idp", default="http://localhost:8090")
    args = parser.parse_args()

    print("== 1. Health ==")
    health = httpx.get(f"{args.gateway}/health", timeout=10.0)
    check("GET /health → 200", health.status_code == 200, health.text[:80])
    ready = httpx.get(f"{args.gateway}/ready", timeout=10.0)
    ready_ok = ready.status_code == 200 and '"ready"' in ready.text
    check("GET /ready → ready", ready_ok, ready.text[:120])

    print("== 2. Resource server: 401 без токена ==")
    anon = rpc(args.gateway, "initialize", {
        "protocolVersion": "2025-03-26",
        "capabilities": {},
        "clientInfo": {"name": "smoke", "version": "0"},
    })
    check("POST /mcp без Bearer → 401", anon.status_code == 401, f"status={anon.status_code}")

    print("== 3. Минт входящего токена (dev IdP) ==")
    minted = httpx.get(
        f"{args.idp}/dev/token",
        params={"sub": "user-42", "client_id": "agent-x", "scopes": "mcp.invoke"},
        timeout=10.0,
    )
    user_token = str(minted.json().get("access_token", "")) if minted.status_code == 200 else ""
    check("GET /dev/token → access_token", bool(user_token), f"status={minted.status_code}")

    print("== 4. tools/list с Bearer ==")
    listed = parse_mcp(rpc(args.gateway, "tools/list", token=user_token))
    tool_names: list[str] = []
    if isinstance(listed, dict) and isinstance(listed.get("result"), dict):
        tool_names = [t.get("name", "") for t in listed["result"].get("tools", [])]
    check("whoami в списке инструментов", any("whoami" == n for n in tool_names))
    check("list_services в списке", any("list_services" == n for n in tool_names))
    order_tool = next(
        (n for n in tool_names if "order" in n.lower() and "get" in n.lower()), ""
    )
    check("orders-инструмент смонтирован", bool(order_tool), f"name={order_tool or '—'}")

    print("== 5. whoami: on-behalf-of контекст ==")
    who = parse_mcp(rpc(args.gateway, "tools/call", {"name": "whoami"}, token=user_token))
    who_text = result_text(who)
    check("whoami → client_id=agent-x", "agent-x" in who_text, who_text[:120])

    print("== 6. Сервисный вызов: audience/scopes обмена ==")
    if order_tool:
        called = parse_mcp(
            rpc(args.gateway, "tools/call", {"name": order_tool, "arguments": {"order_id": "42"}}, token=user_token)
        )
        call_text = result_text(called)
        check("downstream получил Bearer", '"present": true' in call_text or '"present":true' in call_text, call_text[:160])
        check("aud=orders-api (правильная audience)", "orders-api" in call_text)
        check("scope содержит orders.read", "orders.read" in call_text)
    else:
        check("downstream получил Bearer", False, "orders-инструмент не найден")

    failed = [name for name, ok, _ in RESULTS if not ok]
    print()
    if failed:
        print(f"\033[31mИТОГ: {len(RESULTS) - len(failed)}/{len(RESULTS)} pass, упало: {', '.join(failed)}\033[0m")
        sys.exit(1)
    print(f"\033[32mИТОГ: все {len(RESULTS)} проверок пройдены\033[0m")


if __name__ == "__main__":
    main()
