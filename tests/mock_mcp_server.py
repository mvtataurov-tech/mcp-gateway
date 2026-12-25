"""Lightweight emulation of mvtataurov-tech/mcp-server for contract tests.

Wire-format facts mirrored from the real server (FastMCP streamable-http):
  * endpoint ``POST /mcp``, JSON-RPC 2.0 envelopes, protocol version 2025-03-26;
  * meta-tools: search_operations / describe_operation / invoke_operation
    (schemas mirror src/mcp_gateway/meta_tools.py);
  * responses come either as application/json or text/event-stream (SSE frames
    ``event: message`` + ``data: {...}``) — selected via the ``sse_default`` knob;
  * session id is issued through a response header (``Mcp-Session-Id`` by
    default, configurable to ``X-MCP-Session-Id``);
  * failure/latency knobs: injected HTTP status and artificial delay.

The mock records every request (method/params/headers) so contract tests can
assert on what the gateway actually sent downstream.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

PROTOCOL_VERSION = "2025-03-26"

_MISSING = object()  # sentinel: unknown method → JSON-RPC -32601


def tool_definitions() -> list[dict[str, Any]]:
    """Tool schemas mirroring the real server's meta-tools."""
    return [
        {
            "name": "search_operations",
            "description": "Поиск по эндпоинтам внутренних сервисов (до 10 кандидатов).",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "service": {"type": ["string", "null"]},
                },
                "required": ["query"],
            },
        },
        {
            "name": "describe_operation",
            "description": "Полное описание эндпоинта по operation_id.",
            "inputSchema": {
                "type": "object",
                "properties": {"operation_id": {"type": "string"}},
                "required": ["operation_id"],
            },
        },
        {
            "name": "invoke_operation",
            "description": "Вызывает эндпоинт внутреннего сервиса по operation_id.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "operation_id": {"type": "string"},
                    "params": {"type": ["object", "null"]},
                    "fields": {"type": ["string", "null"]},
                    "page_limit": {"type": ["integer", "null"]},
                },
                "required": ["operation_id"],
            },
        },
    ]


class MockMCPServer:
    """FastMCP-compatible Streamable HTTP mock with failure/latency knobs."""

    def __init__(
        self,
        *,
        session_id: str = "mock-session-1",
        session_header: str = "mcp-session-id",
        sse_default: bool = False,
        delay_s: float = 0.0,
        fail_status: int | None = None,
    ) -> None:
        self.session_id = session_id
        self.session_header = session_header
        self.sse_default = sse_default
        self.delay_s = delay_s
        self.fail_status = fail_status
        # toggle for the SSE-disconnect scenario (truncated frame, no terminator)
        self.disconnect_mid_stream = False
        self.calls: list[dict[str, Any]] = []  # every POST /mcp: method/params/headers
        self.tool_calls: list[dict[str, Any]] = []  # tools/call invocations only
        self.app = self._build_app()

    # ------------------------------------------------------------- dispatch --
    def _dispatch(self, method: str | None, params: Any) -> Any:
        if method == "initialize":
            return {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {"listChanged": True}},
                "serverInfo": {"name": "mock-mcp-server", "version": "1.0.0"},
            }
        if method == "ping":
            return {}
        if method == "tools/list":
            return {"tools": tool_definitions()}
        if method == "tools/call":
            arguments = (params or {}).get("arguments") or {}
            name = (params or {}).get("name")
            self.tool_calls.append({"name": name, "arguments": arguments})
            if name == "invoke_operation":
                operation_id = arguments.get("operation_id", "")
                payload = {
                    "operation_id": operation_id,
                    "status_code": 200,
                    "result": {"items": [{"id": f"{operation_id}-1"}]},
                }
                return {
                    "content": [{"type": "text", "text": json.dumps(payload)}],
                    "isError": False,
                }
            if name == "search_operations":
                candidates = [
                    {
                        "operation_id": "get_invoice",
                        "method": "GET",
                        "path": "/invoices/{id}",
                        "summary": "Счёт по id",
                    }
                ]
                return {
                    "content": [{"type": "text", "text": json.dumps(candidates)}],
                    "isError": False,
                }
            return {"content": [{"type": "text", "text": "ok"}], "isError": False}
        return _MISSING

    # ------------------------------------------------------------------ app --
    def _build_app(self) -> FastAPI:
        server = self
        app = FastAPI(title="mock-mcp-server")

        @app.post("/mcp")
        async def mcp(request: Request) -> Any:
            raw = await request.body()
            try:
                body = json.loads(raw)
            except ValueError:
                return JSONResponse(
                    {
                        "jsonrpc": "2.0",
                        "id": None,
                        "error": {"code": -32700, "message": "Parse error"},
                    }
                )

            is_dict = isinstance(body, dict)
            method = body.get("method") if is_dict else None
            params = body.get("params") if is_dict else None
            server.calls.append(
                {
                    "method": method,
                    "params": params,
                    "headers": {k.lower(): v for k, v in request.headers.items()},
                }
            )

            headers = {server.session_header: server.session_id}

            if server.fail_status is not None:
                return JSONResponse(
                    status_code=server.fail_status,
                    json={"error": "injected failure"},
                    headers=headers,
                )
            if server.delay_s:
                await asyncio.sleep(server.delay_s)

            result = server._dispatch(method, params)
            if result is _MISSING:
                envelope: dict[str, Any] = {
                    "jsonrpc": "2.0",
                    "id": body.get("id") if is_dict else None,
                    "error": {"code": -32601, "message": f"Method not found: {method}"},
                }
            else:
                envelope = {
                    "jsonrpc": "2.0",
                    "id": body.get("id") if is_dict else None,
                    "result": result,
                }

            if server.disconnect_mid_stream:

                async def truncated() -> AsyncIterator[str]:
                    # frame cut mid-way: no blank-line terminator → parser sees nothing
                    yield 'event: message\ndata: {"jsonrpc": "2.0", "id"'

                return StreamingResponse(
                    truncated(), media_type="text/event-stream", headers=headers
                )

            if server.sse_default:

                async def stream() -> AsyncIterator[str]:
                    yield f"event: message\ndata: {json.dumps(envelope)}\n\n"

                return StreamingResponse(stream(), media_type="text/event-stream", headers=headers)

            return JSONResponse(envelope, headers=headers)

        return app
