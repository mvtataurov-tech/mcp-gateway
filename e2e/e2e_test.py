#!/usr/bin/env python3
"""E2E-проверка mcp-gateway в среде, имитирующей K8s (docker compose стенд).

Эмулирует ИИ-агента end-to-end:
  1. Health-gates: JWKS mock-idp, /health mcp-server, /readyz gateway.
  2. Получает JWT агента у Mock IdP (client_credentials, scope demo.read/write).
  3. tools/list через шлюз — агрегация инструментов; meta-tools на месте.
  4. tools/call search_operations — поиск operation_id в тестовой спеке.
  5. tools/call invoke_operation(getPet) — сквозной вызов до demo-backend.
  6. Token exchange состоялся: журнал mock-idp содержит обмен с audience
     api://demo и subject_sha256 == SHA-256 JWT агента (RFC 8693).
  7. Негатив: tools/list без Bearer → HTTP 401.

Запуск: python3 e2e_test.py  (адреса: GATEWAY_URL / IDP_URL, см. run_e2e.sh).
Только stdlib — запускается на любом хосте с python3 ≥ 3.9.
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

GATEWAY_URL = os.environ.get("GATEWAY_URL", "http://localhost:8080")
IDP_URL = os.environ.get("IDP_URL", "http://localhost:8081")
MCP_SERVER_URL = os.environ.get("MCP_SERVER_URL", "http://localhost:8082")

READY_TIMEOUT_S = int(os.environ.get("E2E_READY_TIMEOUT_S", "180"))
POLL_INTERVAL_S = 2.0

_step_no = 0


class E2EFailure(AssertionError):
    pass


def step(title: str) -> None:
    global _step_no
    _step_no += 1
    print(f"\n[{_step_no}] {title}", flush=True)


def ok(detail: str = "") -> None:
    suffix = f" — {detail}" if detail else ""
    print(f"    PASS{suffix}", flush=True)


def expect(condition: bool, message: str) -> None:
    if not condition:
        raise E2EFailure(message)


def http(
    url: str,
    method: str = "GET",
    data: bytes | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = 15.0,
):
    req = urllib.request.Request(url, data=data, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status, body = resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        status, body = exc.code, exc.read().decode("utf-8", "replace")
    try:
        parsed = json.loads(body)
    except json.JSONDecodeError:
        parsed = body
    return status, parsed


def wait_for(name: str, url: str) -> None:
    deadline = time.monotonic() + READY_TIMEOUT_S
    last = ""
    while time.monotonic() < deadline:
        try:
            status, _ = http(url, timeout=3)
            if status == 200:
                ok(f"{name} готов ({url})")
                return
            last = f"HTTP {status}"
        except urllib.error.URLError as exc:
            last = str(exc.reason)
        time.sleep(POLL_INTERVAL_S)
    raise E2EFailure(f"{name} не стал готов за {READY_TIMEOUT_S}s ({url}): {last}")


def rpc(
    method: str, params: dict | None = None, token: str | None = None, rid: str = "e2e"
) -> tuple[int, dict]:
    payload: dict = {"jsonrpc": "2.0", "id": rid, "method": method}
    if params is not None:
        payload["params"] = params
    headers = {"content-type": "application/json"}
    if token:
        headers["authorization"] = f"Bearer {token}"
    status, body = http(f"{GATEWAY_URL}/mcp", "POST", json.dumps(payload).encode("utf-8"), headers)
    expect(isinstance(body, dict), f"/mcp вернул не JSON: {body!r:.200}")
    return status, body


def tool_result(rpc_body: dict):
    """Достаёт payload инструмента из ответа fastmcp (structuredContent | content[].text)."""
    result = rpc_body.get("result") or {}
    if not isinstance(result, dict):
        return result
    if "structuredContent" in result:
        return result["structuredContent"]
    for item in result.get("content") or []:
        if isinstance(item, dict) and item.get("type") == "text":
            try:
                return json.loads(item.get("text", ""))
            except json.JSONDecodeError:
                return {"raw_text": item.get("text")}
    return result


def main() -> int:
    print("=" * 72)
    print("mcp-gateway E2E: эмуляция ИИ-агента (gateway → mcp-server → demo-backend)")
    print(f"  gateway : {GATEWAY_URL}")
    print(f"  mock-idp: {IDP_URL}")
    print("=" * 72)

    try:
        # --- 1. health-gates ---------------------------------------------------
        step("Health-gates всех компонентов")
        wait_for("mock-idp (JWKS)", f"{IDP_URL}/.well-known/jwks.json")
        wait_for("mcp-server (/health)", f"{MCP_SERVER_URL}/health")
        status, ready = http(f"{GATEWAY_URL}/readyz", timeout=5)
        expect(
            status == 200,
            f"gateway /readyz != 200 (status={status}, body={json.dumps(ready)[:300]})",
        )
        ok(f"gateway ready: healthy_servers={ready.get('healthy_servers')}")

        # --- 2. токен агента -----------------------------------------------------
        step("JWT агента у Mock IdP (client_credentials)")
        form = urllib.parse.urlencode(
            {
                "grant_type": "client_credentials",
                "client_id": "e2e-client",
                "client_secret": "e2e-secret",
                "scope": "demo.read demo.write",
                "audience": "mcp-gateway",
            }
        ).encode("utf-8")
        status, tok = http(f"{IDP_URL}/oauth2/token", "POST", form)
        expect(
            status == 200 and isinstance(tok, dict) and tok.get("access_token"),
            f"IdP не выдал токен агента: HTTP {status}, body={str(tok)[:300]}",
        )
        agent_token: str = tok["access_token"]
        ok(f"access_token получен ({len(agent_token)} chars)")

        # --- 3. tools/list --------------------------------------------------------
        step("tools/list через шлюз (агрегация инструментов)")
        status, body = rpc("tools/list", token=agent_token)
        expect(
            status == 200 and "error" not in body,
            f"tools/list ошибка: HTTP {status}, body={json.dumps(body)[:400]}",
        )
        tools = (body.get("result") or {}).get("tools") or []
        names = sorted(t.get("name", "?") for t in tools)
        expect(len(tools) > 0, "tools/list вернул пустой список инструментов")
        meta = (body.get("result") or {}).get("_gateway_meta")
        if meta:
            ok(f"режим деградации: {meta}")
        for required in ("invoke_operation", "search_operations", "describe_operation"):
            expect(
                required in names,
                f"meta-tool {required!r} не найден в агрегате. Инструменты: {names}",
            )
        ok(f"{len(tools)} инструментов, meta-tools на месте: {names[:8]}...")

        # --- 4. search_operations ---------------------------------------------------
        step("tools/call search_operations (поиск getPet по слову pet)")
        status, body = rpc(
            "tools/call",
            {"name": "search_operations", "arguments": {"query": "pet"}},
            token=agent_token,
        )
        expect(
            status == 200 and "error" not in body,
            f"search_operations ошибка: HTTP {status}, body={json.dumps(body)[:400]}",
        )
        found = tool_result(body)
        if isinstance(found, dict):  # fastmcp оборачивает списки в {"result": [...]}
            found = found.get("result")
        op_ids = [item.get("tool_name") for item in found] if isinstance(found, list) else []
        expect("getPet" in op_ids, f"getPet не найден через search_operations: {op_ids}")
        ok(f"найдены операции: {op_ids}")

        # --- 5. invoke_operation -------------------------------------------------------
        step("tools/call invoke_operation(getPet, pet_id=1) — сквозной вызов")
        status, body = rpc(
            "tools/call",
            {
                "name": "invoke_operation",
                "arguments": {"operation_id": "getPet", "params": {"pet_id": 1}},
            },
            token=agent_token,
        )
        expect(
            status == 200 and "error" not in body,
            f"invoke_operation transport-ошибка: HTTP {status}, body={json.dumps(body)[:400]}",
        )
        result = tool_result(body)
        expect(
            isinstance(result, dict) and result.get("operation_id") == "getPet",
            f"неожиданный результат invoke_operation: {str(result)[:400]}",
        )
        expect(
            result.get("status_code") == 200,
            f"demo-backend вернул не 200: {json.dumps(result, ensure_ascii=False)[:400]}",
        )
        ok(f"status_code=200, результат: {str(result.get('result'))[:160]}")

        # --- 6. token exchange состоялся -------------------------------------------------
        step("Проверка RFC 8693: токен агента был обменен на api://demo")
        status, log = http(f"{IDP_URL}/test/exchanges")
        expect(status == 200 and isinstance(log, dict), "журнал обменов недоступен")
        exchanges = log.get("exchanges") or []
        expect(
            len(exchanges) > 0,
            "Mock IdP не записал ни одного обмена — token exchange не выполнялся",
        )
        agent_sha = hashlib.sha256(agent_token.encode()).hexdigest()
        demo_exchanges = [e for e in exchanges if e.get("audience") == "api://demo"]
        expect(
            len(demo_exchanges) > 0,
            f"обменов с audience=api://demo нет: {[e.get('audience') for e in exchanges]}",
        )
        subject_ok = any(e.get("subject_sha256") == agent_sha for e in demo_exchanges)
        expect(
            subject_ok,
            "subject_token обмена не совпадает с JWT агента (SHA-256) — обмен чужим токеном?",
        )
        scopes = sorted({s for e in demo_exchanges for s in (e.get("scopes") or [])})
        ok(f"обменов: {len(demo_exchanges)}, subject = токен агента, scopes={scopes}")

        # --- 7. негативная проверка ----------------------------------------------------------
        step("Негатив: tools/list без Bearer-токена → 401")
        status, body = rpc("tools/list", token=None)
        expect(status == 401, f"ожидался 401, получен HTTP {status}: {json.dumps(body)[:300]}")
        ok("неаутентифицированный запрос отклонён middleware'ом auth")

        print("\n" + "=" * 72)
        print("E2E RESULT: ALL CHECKS PASSED ✅")
        print("=" * 72)
        return 0

    except E2EFailure as exc:
        print(f"\n{'=' * 72}", file=sys.stderr)
        print(f"E2E RESULT: FAILED ❌\n  шаг [{_step_no}]: {exc}", file=sys.stderr)
        print(
            "Подсказка: docker compose -f docker-compose.e2e.yml logs --tail=200", file=sys.stderr
        )
        print("=" * 72, file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
