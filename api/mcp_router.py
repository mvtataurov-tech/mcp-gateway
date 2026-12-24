"""``POST /mcp`` — Streamable HTTP entrypoint accepting JSON-RPC 2.0.

Special methods handled by the gateway itself:
  * ``tools/list``  — fan-out aggregation across all enabled servers with
    graceful degradation (see :mod:`services.aggregator`); week 11: served from
    the in-process :class:`~services.tool_cache.ToolRegistryCache` when present
    (TTL snapshot + background refresh), falling back to a live aggregation;
  * ``tools/call``  — routed through the namespace map built during the last
    aggregation; falls back to header/params-based routing when no route is
    known yet.

Week 6 — token exchange (RFC 8693): before a forwarded request hits the target
mcp-server, the gateway exchanges the agent's JWT for a service-scoped token:
  * scope policy mirrors mcp-server ``services.yaml``: GET/HEAD-equivalent
    methods use ``scopes_read``, everything else uses ``scopes_write``;
  * the agent's granted scopes (``scope``/``scp`` claim) are pre-checked so an
    under-scoped agent is rejected with -32001 **before** any IdP round-trip;
  * every exchange failure maps to a strict JSON-RPC error -32001 (Unauthorized)
    with no IdP details echoed back; a request that carries no subject token at
    all (e.g. auth disabled) is rejected with -32600 (Invalid Request).

The request body is buffered (size-capped) by the payload-guard middleware in
``main.py`` and read from ``request.state.raw_body``.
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
from services.token_exchange import (
    TokenExchangeError,
    TokenExchangeService,
    effective_http_method,
    missing_required_scopes,
    scopes_for_method,
)

router = APIRouter()
logger = structlog.get_logger("mcp_gateway.api")

SERVER_HEADER = "x-mcp-server"
TRACE_HEADER = "x-trace-id"

# Methods safe to retry on transient failures (no side effects → no duplicates).
IDEMPOTENT_METHODS = frozenset({"tools/list", "resources/list", "prompts/list", "ping"})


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


def _subject_token(request: Request) -> str | None:
    """The agent's bearer token used as the RFC 8693 ``subject_token``.

    Normally stashed by the auth middleware; falls back to parsing the header
    directly so deployments with ``auth_enabled=false`` (IdP validates the
    subject token during exchange anyway) still work.
    """
    token = getattr(request.state, "bearer_token", None)
    if isinstance(token, str) and token:
        return token
    scheme, _, raw = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() == "bearer" and raw.strip():
        return raw.strip()
    return None


@router.post("/mcp", summary="Streamable HTTP MCP entrypoint (JSON-RPC 2.0)")
async def mcp_endpoint(request: Request) -> JSONResponse:
    settings: Settings = request.app.state.settings
    client: DownstreamClient = request.app.state.downstream_client
    registry: ServiceRegistry = request.app.state.registry
    aggregator: ToolsAggregator = request.app.state.aggregator

    # --- 1. body (buffered & size-capped by the payload-guard middleware) ------
    raw_bytes: bytes = getattr(request.state, "raw_body", b"") or b""

    try:
        raw = json.loads(raw_bytes.decode("utf-8"))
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

    # --- 2. tools/list: cache-first (week 11), fan-out fallback -----------------
    if rpc_request.method == "tools/list":
        cache = getattr(request.app.state, "tool_cache", None)
        if cache is not None:
            snapshot = await cache.get()
            result: dict[str, Any] = {"tools": snapshot.tools}
            if snapshot.servers_failed:
                # degraded mode: tell the agent which servers did not contribute
                result["_gateway_meta"] = {
                    "servers_ok": snapshot.servers_ok,
                    "degraded_servers": snapshot.servers_failed,
                }
            logger.info(
                "mcp.tools_list",
                tools=len(snapshot.tools),
                servers_ok=snapshot.servers_ok,
                degraded=list(snapshot.servers_failed),
                cached=True,
            )
        else:
            aggregated = await aggregator.aggregate()
            result = {"tools": aggregated.tools}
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
                cached=False,
            )
        return JSONResponse(content=jsonrpc_success_response(rpc_request.id, result))

    # --- 3. tools/call: route via the namespace map -----------------------------
    routed_server: ServerRecord | None = None
    params_override: dict[str, Any] | None = None
    if rpc_request.method == "tools/call" and isinstance(rpc_request.params, dict):
        tool_name = rpc_request.params.get("name")
        route = aggregator.route(tool_name) if isinstance(tool_name, str) else None
        if route is not None:
            server_name, original_tool = route
            routed_server = registry.get(server_name)
            params_override = {**rpc_request.params, "name": original_tool}

    # --- 4. resolve target server ----------------------------------------------
    if routed_server is not None:
        server: ServerRecord | None = routed_server
    else:
        server_name = _resolve_server_name(request, rpc_request, registry)
        if server_name is None:
            return JSONResponse(
                content=jsonrpc_error_response(
                    rpc_request.id, ErrorCode.INVALID_REQUEST, f"No target MCP server specified (set the {SERVER_HEADER} header or params.server)"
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

    # --- 5. token exchange (RFC 8693): per-service audience + scopes --------------
    extra_headers: dict[str, str] | None = None
    exchanger: TokenExchangeService | None = getattr(request.app.state, "token_exchange", None)
    if exchanger is not None and exchanger.configured and server.audience:
        subject_token = _subject_token(request)
        if not subject_token:
            # exchange required but the request carried no bearer token at all
            logger.warning("authz.subject_token_missing", target_server=server.name)
            return JSONResponse(
                content=jsonrpc_error_response(rpc_request.id, ErrorCode.INVALID_REQUEST, "Subject token required for token exchange")
            )

        http_method = effective_http_method(rpc_request.method)
        scopes = scopes_for_method(http_method, server.scopes_read, server.scopes_write)

        # pre-check: reject an under-scoped agent before any IdP round-trip
        claims: dict[str, Any] = getattr(request.state, "claims", None) or {}
        missing = missing_required_scopes(claims, scopes)
        if missing:
            logger.warning("authz.scope_missing", target_server=server.name, required=len(missing))
            return JSONResponse(
                content=jsonrpc_error_response(rpc_request.id, ErrorCode.UNAUTHORIZED, "Unauthorized")
            )

        try:
            downstream_token = await exchanger.exchange(subject_token, server.audience, scopes)
        except TokenExchangeError as exc:
            # reason is log-only; the client sees the strict -32001 envelope
            logger.warning("authz.exchange_failed", target_server=server.name, reason=exc.reason)
            return JSONResponse(
                content=jsonrpc_error_response(rpc_request.id, ErrorCode.UNAUTHORIZED, "Unauthorized")
            )
        extra_headers = {"authorization": f"Bearer {downstream_token}"}

    # --- 6. forward downstream (UpstreamError propagates to the global handler) -
    payload = rpc_request.model_dump(exclude_none=True)
    if params_override is not None:
        payload["params"] = params_override
    else:
        params = payload.get("params")
        if isinstance(params, dict):
            params.pop("server", None)  # routing hint must not leak upstream

    data = await client.call(
        server,
        payload,
        allow_retry=rpc_request.method in IDEMPOTENT_METHODS,
        extra_headers=extra_headers,
    )

    # --- 7. shape the response ---------------------------------------------------
    if isinstance(data, dict) and "error" in data and "result" not in data:
        return JSONResponse(content={"jsonrpc": "2.0", "id": rpc_request.id, "error": data["error"]})

    result = data.get("result") if isinstance(data, dict) else None
    logger.info("mcp.forwarded", method=rpc_request.method)
    return JSONResponse(content=jsonrpc_success_response(rpc_request.id, result))
