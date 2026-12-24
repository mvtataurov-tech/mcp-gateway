"""``POST /mcp`` — Streamable HTTP entrypoint accepting JSON-RPC 2.0.

Special methods handled by the gateway itself:
  * ``tools/list``  — fan-out aggregation across all enabled servers with
    graceful degradation (see :mod:`services.aggregator`);
  * ``tools/call``  — routed through the namespace map built during the last
    aggregation; falls back to header/params-based routing when no route is
    known yet.
"""

from __future__ import annotations

import json
from typing import Any

import structlog
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import ValidationError

from core.config import Settings
from models.jsonrpc import (
    ErrorCode,
    JSONRPCRequest,
    jsonrpc_error_response,
    jsonrpc_success_response,
)
from services.aggregator import ToolsAggregator
from services.downstream_client import DownstreamClient
from services.registry import ServerRecord, ServiceRegistry

router = APIRouter()
logger = structlog.get_logger("mcp_gateway.api")

SERVER_HEADER = "x-mcp-server"
TRACE_HEADER = "x-trace-id"


def _resolve_server_name(request: Request, rpc_request: JSONRPCRequest, registry: ServiceRegistry) -> str | None:
    """Resolution order: ``X-MCP-Server`` header > ``params.server`` > single enabled server."""
    header_value = request.headers.get(SERVER_HEADER)
    if header_value:
        return header_value

    params = rpc_request.params
    if isinstance(params, dict):
        value = params.get("server")
        if isinstance(value, str) and value:
            return value

    enabled = registry.enabled_servers()
    if len(enabled) == 1:
        return enabled[0].name
    return None


@router.post("/mcp", summary="Streamable HTTP MCP entrypoint (JSON-RPC 2.0)")
async def mcp_endpoint(request: Request) -> JSONResponse:
    settings: Settings = request.app.state.settings
    client: DownstreamClient = request.app.state.downstream_client
    registry: ServiceRegistry = request.app.state.registry
    aggregator: ToolsAggregator = request.app.state.aggregator

    # --- 1. payload size limit (enforced while streaming the body) ------------
    max_bytes = settings.max_payload_bytes
    buf = bytearray()
    async for chunk in request.stream():
        buf.extend(chunk)
        if len(buf) > max_bytes:
            logger.warning("payload.too_large", limit=max_bytes, observed=len(buf))
            return JSONResponse(
                status_code=413,
                content=jsonrpc_error_response(None, ErrorCode.INVALID_REQUEST, "Request payload too large"),
            )

    # --- 2. parse --------------------------------------------------------------
    try:
        raw = json.loads(buf.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return JSONResponse(
            content=jsonrpc_error_response(None, ErrorCode.PARSE_ERROR, "Body is not valid JSON")
        )

    if isinstance(raw, list):
        # Batch support lands in a later week; reject explicitly.
        return JSONResponse(
            content=jsonrpc_error_response(None, ErrorCode.INVALID_REQUEST, "JSON-RPC batch requests are not supported yet")
        )

    request.state.jsonrpc_id = raw.get("id") if isinstance(raw, dict) else None

    try:
        rpc_request = JSONRPCRequest.model_validate(raw)
    except ValidationError:
        return JSONResponse(
            content=jsonrpc_error_response(request.state.jsonrpc_id, ErrorCode.INVALID_REQUEST, "Invalid JSON-RPC request envelope")
        )

    # --- 3. tools/list: fan-out aggregation with graceful degradation ----------
    if rpc_request.method == "tools/list":
        aggregated = await aggregator.aggregate()
        result: dict[str, Any] = {"tools": aggregated.tools}
        if aggregated.servers_failed:
            # degraded mode: tell the agent which servers did not contribute
            result["_gateway_meta"] = {
                "servers_ok": aggregated.servers_ok,
                "degraded_servers": aggregated.servers_failed,
            }
        logger.info(
            "mcp.tools_list",
            tools=len(aggregated.tools),
            servers_ok=aggregated.servers_ok,
            degraded=list(aggregated.servers_failed),
        )
        return JSONResponse(content=jsonrpc_success_response(rpc_request.id, result))

    # --- 4. tools/call: route via the namespace map -----------------------------
    routed_server: ServerRecord | None = None
    params_override: dict[str, Any] | None = None
    if rpc_request.method == "tools/call" and isinstance(rpc_request.params, dict):
        tool_name = rpc_request.params.get("name")
        route = aggregator.route(tool_name) if isinstance(tool_name, str) else None
        if route is not None:
            server_name, original_tool = route
            routed_server = registry.get(server_name)
            params_override = {**rpc_request.params, "name": original_tool}

    # --- 5. resolve target server ----------------------------------------------
    if routed_server is not None:
        server: ServerRecord | None = routed_server
    else:
        server_name = _resolve_server_name(request, rpc_request, registry)
        if server_name is None:
            return JSONResponse(
                content=jsonrpc_error_response(
                    rpc_request.id,
                    ErrorCode.INVALID_REQUEST,
                    f"No target MCP server specified (set the {SERVER_HEADER} header or params.server)",
                )
            )
        server = registry.get(server_name)
        if server is None:
            logger.warning("server.unknown", requested_server=server_name)
            return JSONResponse(
                content=jsonrpc_error_response(rpc_request.id, ErrorCode.UNKNOWN_SERVER, "Unknown target MCP server")
            )

    request.state.target_server = server.name
    structlog.contextvars.bind_contextvars(target_server=server.name)

    # --- 6. forward downstream (UpstreamError propagates to the global handler) -
    payload = rpc_request.model_dump(exclude_none=True)
    if params_override is not None:
        payload["params"] = params_override
    else:
        params = payload.get("params")
        if isinstance(params, dict):
            params.pop("server", None)  # routing hint must not leak upstream

    data = await client.call(server, payload)

    # --- 7. shape the response ---------------------------------------------------
    if isinstance(data, dict) and "error" in data and "result" not in data:
        return JSONResponse(content={"jsonrpc": "2.0", "id": rpc_request.id, "error": data["error"]})

    result = data.get("result") if isinstance(data, dict) else None
    logger.info("mcp.forwarded", method=rpc_request.method)
    return JSONResponse(content=jsonrpc_success_response(rpc_request.id, result))
