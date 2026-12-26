"""``POST /mcp`` — Streamable HTTP entrypoint accepting JSON-RPC 2.0.

Handled by the gateway itself:
  * notifications (no ``id``) — always ``202``; forwarded best-effort when a
    target server is known;
  * ``initialize`` / ``ping`` without an explicit target when the gateway does
    not have exactly one server;
  * ``tools/list`` — aggregation (served from
    :class:`~services.tool_cache.ToolRegistryCache` when present), filtered by
    the caller's scopes.

Everything else is forwarded: ``tools/call`` through the route map built by the
aggregation, other methods by ``X-MCP-Server`` / ``params.server`` / the single
enabled server.

Authorization and protection, applied before a request leaves the gateway:
  * with auth enabled, the server's ``scopes_read`` / ``scopes_write`` must be
    granted to the caller (independently of token exchange);
  * an optional rate limit per (subject, server) → HTTP 429;
  * RFC 8693 token exchange for servers with an ``audience``;
  * ``Mcp-Session-Id`` is wrapped and bound to (caller, server), see
    :mod:`core.sessions`.

The request body is buffered (size-capped) by the payload-guard middleware in
``main.py`` and read from ``request.state.raw_body``.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

import structlog
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response
from pydantic import ValidationError

from core.config import Settings
from core.sessions import GATEWAY, SessionCodec, principal_of
from core.sessions import PREFIX as SESSION_PREFIX
from models.jsonrpc import (
    ErrorCode,
    JSONRPCRequest,
    exceeds_depth,
    jsonrpc_error_response,
    jsonrpc_success_response,
)
from services.aggregator import ToolsAggregator
from services.downstream_client import (
    SESSION_HEADER_MCP,
    SESSION_HEADER_X,
    SUPPORTED_PROTOCOL_VERSIONS,
    DownstreamClient,
    SessionExpiredError,
    UpstreamError,
)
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


def _error(
    request_id: int | str | None,
    code: int,
    message: str,
    *,
    status: int = 200,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    return JSONResponse(
        status_code=status,
        headers=headers,
        content=jsonrpc_error_response(request_id, code, message),
    )


def _explicit_server_name(request: Request, rpc_request: JSONRPCRequest) -> str | None:
    header_value = request.headers.get(SERVER_HEADER)
    if header_value:
        return header_value
    params = rpc_request.params
    if isinstance(params, dict):
        value = params.get("server")
        if isinstance(value, str) and value:
            return value
    return None


def _resolve_server_name(
    request: Request, rpc_request: JSONRPCRequest, registry: ServiceRegistry
) -> str | None:
    """Resolution order: ``X-MCP-Server`` header > ``params.server`` > single enabled server."""
    explicit = _explicit_server_name(request, rpc_request)
    if explicit:
        return explicit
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


def _claims(request: Request) -> dict[str, Any]:
    return getattr(request.state, "claims", None) or {}


def _required_scopes(server: ServerRecord, rpc_method: str, *, read_only: bool) -> list[str]:
    method = "GET" if read_only else effective_http_method(rpc_method)
    return scopes_for_method(method, server.scopes_read, server.scopes_write)


def _is_read_only_call(
    request: Request, server: ServerRecord, method: str, params: dict[str, Any] | None
) -> bool:
    """``tools/call`` of a tool a trusted server annotated as read-only."""
    if method != "tools/call" or not server.trust_read_only_hints or params is None:
        return False
    aggregator: ToolsAggregator = request.app.state.aggregator
    return aggregator.is_read_only(server.name, str(params.get("name")))


async def _rate_limited(request: Request, target: str) -> JSONResponse | None:
    """429 when the caller exhausted its window for ``target``."""
    settings: Settings = request.app.state.settings
    if settings.rate_limit_requests <= 0:
        return None
    caller = principal_of(_claims(request), _subject_token(request))
    if caller is None:
        caller = request.client.host if request.client else "unknown"
    allowed = await request.app.state.state_store.check_rate_limit(
        f"{caller}:{target}", settings.rate_limit_requests, settings.rate_limit_window_s
    )
    if allowed:
        return None
    logger.warning("ratelimit.exceeded", target_server=target)
    return _error(
        getattr(request.state, "jsonrpc_id", None),
        ErrorCode.RATE_LIMITED,
        "Rate limit exceeded",
        status=429,
        headers={"Retry-After": str(settings.rate_limit_window_s)},
    )


def _visible_tools(
    request: Request,
    tools: list[dict[str, Any]],
    routes: dict[str, tuple[str, str]],
    failed: dict[str, str],
) -> tuple[list[dict[str, Any]], set[str]]:
    """Tools the caller may see, plus the names of servers hidden from them."""
    settings: Settings = request.app.state.settings
    registry: ServiceRegistry = request.app.state.registry
    if not settings.auth_enabled:
        return tools, set()
    hidden = {
        server.name
        for server in registry.enabled_servers()
        if missing_required_scopes(_claims(request), server.scopes_read)
    }
    if not hidden:
        return tools, hidden
    visible = [t for t in tools if routes.get(str(t.get("name")), ("", ""))[0] not in hidden]
    return visible, hidden


async def _tools_list(request: Request, rpc_request: JSONRPCRequest) -> JSONResponse:
    limited = await _rate_limited(request, "tools/list")
    if limited is not None:
        return limited
    aggregator: ToolsAggregator = request.app.state.aggregator
    cache = getattr(request.app.state, "tool_cache", None)
    view = await cache.get() if cache is not None else await aggregator.aggregate()

    tools, hidden = _visible_tools(request, view.tools, view.routes, view.servers_failed)
    result: dict[str, Any] = {"tools": tools}
    degraded = {name: why for name, why in view.servers_failed.items() if name not in hidden}
    if degraded:
        # degraded mode: tell the agent which servers did not contribute
        result["_gateway_meta"] = {
            "servers_ok": [name for name in view.servers_ok if name not in hidden],
            "degraded_servers": degraded,
        }
    logger.info(
        "mcp.tools_list",
        tools=len(tools),
        servers_ok=view.servers_ok,
        degraded=list(view.servers_failed),
        cached=cache is not None,
    )
    return JSONResponse(content=jsonrpc_success_response(rpc_request.id, result))


def _local_response(request: Request, rpc_request: JSONRPCRequest) -> JSONResponse:
    """``initialize`` / ``ping`` answered by the gateway itself."""
    result: dict[str, Any] = {}
    headers: dict[str, str] = {}
    if rpc_request.method == "initialize":
        # the agent's own session: keys the downstream sessions opened for it
        codec: SessionCodec = request.app.state.session_codec
        principal = principal_of(_claims(request), _subject_token(request))
        headers[SESSION_HEADER_MCP] = codec.wrap(GATEWAY, uuid.uuid4().hex, principal)
        params = rpc_request.params if isinstance(rpc_request.params, dict) else {}
        requested = params.get("protocolVersion")
        version = (
            requested
            if requested in SUPPORTED_PROTOCOL_VERSIONS
            else SUPPORTED_PROTOCOL_VERSIONS[-1]
        )
        settings: Settings = request.app.state.settings
        result = {
            "protocolVersion": version,
            "capabilities": {"tools": {}},
            "serverInfo": {"name": settings.app_name, "version": request.app.version},
        }
    return JSONResponse(content=jsonrpc_success_response(rpc_request.id, result), headers=headers)


async def _route_tool_call(
    request: Request, rpc_request: JSONRPCRequest
) -> tuple[ServerRecord | None, dict[str, Any] | None, JSONResponse | None]:
    """``(server, params_override, error)`` for ``tools/call``."""
    registry: ServiceRegistry = request.app.state.registry
    aggregator: ToolsAggregator = request.app.state.aggregator
    params = rpc_request.params
    name = params.get("name") if isinstance(params, dict) else None
    if not isinstance(params, dict) or not isinstance(name, str) or not name:
        return (
            None,
            None,
            _error(rpc_request.id, ErrorCode.INVALID_PARAMS, "params.name is required"),
        )

    # Names are only ever rewritten when there are several servers.
    several = len(registry.enabled_servers()) > 1
    explicit = _explicit_server_name(request, rpc_request)
    # Before the first listing, load the map if the name may be a gateway alias
    # or if a read-only hint may lower the required scopes.
    alias = several and (explicit is None or name.startswith(f"{explicit}_"))
    hints = any(server.trust_read_only_hints for server in registry.enabled_servers())
    if not aggregator.routes and (alias or hints):
        cache = getattr(request.app.state, "tool_cache", None)
        if cache is not None:
            await cache.get()
        else:
            await aggregator.aggregate()

    route = aggregator.route(name)
    if route is not None:
        server_name, original = route
        override = {key: value for key, value in params.items() if key != "server"}
        override["name"] = original
        return registry.get(server_name), override, None

    if several and explicit is None:
        logger.warning("tools.unknown", tool=name[:128])
        return None, None, _error(rpc_request.id, ErrorCode.INVALID_PARAMS, "Unknown tool")
    return None, None, None


async def _forward(
    request: Request,
    rpc_request: JSONRPCRequest,
    server: ServerRecord,
    params_override: dict[str, Any] | None,
    *,
    notification: bool,
) -> Response:
    settings: Settings = request.app.state.settings
    client: DownstreamClient = request.app.state.downstream_client
    codec: SessionCodec = request.app.state.session_codec
    request_id = rpc_request.id

    request.state.target_server = server.name
    structlog.contextvars.bind_contextvars(target_server=server.name)

    # --- authorization ----------------------------------------------------------
    exchanger: TokenExchangeService | None = getattr(request.app.state, "token_exchange", None)
    needs_exchange = exchanger is not None and exchanger.configured and bool(server.audience)
    subject_token = _subject_token(request)
    if needs_exchange and not subject_token:
        # exchange required but the request carried no bearer token at all
        logger.warning("authz.subject_token_missing", target_server=server.name)
        return _error(
            request_id, ErrorCode.INVALID_REQUEST, "Subject token required for token exchange"
        )

    call_params = params_override
    if call_params is None and isinstance(rpc_request.params, dict):
        call_params = rpc_request.params
    read_only = _is_read_only_call(request, server, rpc_request.method, call_params)
    scopes = _required_scopes(server, rpc_request.method, read_only=read_only)
    if settings.auth_enabled or needs_exchange:
        # pre-check: reject an under-scoped agent before any IdP round-trip
        missing = missing_required_scopes(_claims(request), scopes)
        if missing:
            logger.warning("authz.scope_missing", target_server=server.name, required=len(missing))
            return _error(request_id, ErrorCode.UNAUTHORIZED, "Unauthorized")

    limited = await _rate_limited(request, server.name)
    if limited is not None:
        return limited

    extra_headers: dict[str, str] | None = None
    if needs_exchange and exchanger is not None and subject_token:
        try:
            downstream_token = await exchanger.exchange(subject_token, server.audience, scopes)
        except TokenExchangeError as exc:
            # reason is log-only; the client sees the strict -32001 envelope
            logger.warning("authz.exchange_failed", target_server=server.name, reason=exc.reason)
            return _error(request_id, ErrorCode.UNAUTHORIZED, "Unauthorized")
        extra_headers = {"authorization": f"Bearer {downstream_token}"}

    # --- session bound to (caller, server) ---------------------------------------
    principal = principal_of(_claims(request), subject_token)
    caller = principal  # the user, before any session suffix
    session: str | None = None
    presented = request.headers.get(SESSION_HEADER_MCP) or request.headers.get(SESSION_HEADER_X)
    if presented and presented.startswith(SESSION_PREFIX):
        unwrapped = codec.unwrap(presented, principal)
        if unwrapped is None:
            logger.warning("session.rejected", target_server=server.name)
            return _error(request_id, ErrorCode.SESSION_NOT_FOUND, "Session not found", status=404)
        if unwrapped[0] == server.name:
            session = unwrapped[1]
        elif unwrapped[0] == GATEWAY:
            principal = f"{principal or 'anonymous'}:{unwrapped[1]}"
    issued: list[str] = []

    # --- forward (other UpstreamErrors propagate to the global handler) ------------
    payload = rpc_request.model_dump(exclude_none=True)
    if not notification:
        payload["id"] = request_id  # keep an explicit null id
    else:
        payload.pop("id", None)
    if params_override is not None:
        payload["params"] = params_override
    else:
        params = payload.get("params")
        if isinstance(params, dict):
            params.pop("server", None)  # routing hint must not leak upstream

    try:
        data = await client.call(
            server,
            payload,
            allow_retry=rpc_request.method in IDEMPOTENT_METHODS,
            extra_headers=extra_headers,
            session=session,
            principal=principal,
            caller=caller,
            on_session=issued.append,
        )
    except SessionExpiredError:
        return _error(request_id, ErrorCode.SESSION_NOT_FOUND, "Session not found", status=404)

    headers: dict[str, str] = {}
    if issued and issued[0] != session and rpc_request.method == "initialize":
        headers[SESSION_HEADER_MCP] = codec.wrap(server.name, issued[0], principal)
        headers[SESSION_HEADER_X] = headers[SESSION_HEADER_MCP]
    if notification:
        return Response(status_code=202)

    logger.info("mcp.forwarded", method=rpc_request.method)
    key = "error" if "error" in data else "result"
    return JSONResponse(
        content={"jsonrpc": "2.0", "id": request_id, key: data[key]}, headers=headers
    )


@router.post("/mcp", summary="Streamable HTTP MCP entrypoint (JSON-RPC 2.0)")
async def mcp_endpoint(request: Request) -> Response:
    registry: ServiceRegistry = request.app.state.registry

    # --- 1. body (buffered & size-capped by the payload-guard middleware) ------
    raw_bytes: bytes = getattr(request.state, "raw_body", b"") or b""

    try:
        raw = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError):
        return _error(None, ErrorCode.PARSE_ERROR, "Body is not valid JSON")

    if isinstance(raw, list):
        # Batch support lands in a later week; reject explicitly.
        return _error(
            None, ErrorCode.INVALID_REQUEST, "JSON-RPC batch requests are not supported yet"
        )

    if exceeds_depth(raw):
        return _error(None, ErrorCode.INVALID_REQUEST, "JSON is nested too deeply")

    request.state.jsonrpc_id = raw.get("id") if isinstance(raw, dict) else None

    try:
        rpc_request = JSONRPCRequest.model_validate(raw)
    except ValidationError:
        raw_id = request.state.jsonrpc_id
        safe_id = raw_id if isinstance(raw_id, (int, str)) else None
        return _error(safe_id, ErrorCode.INVALID_REQUEST, "Invalid JSON-RPC request envelope")

    # --- 2. notifications: no response body, never an error ----------------------
    if "id" not in raw:
        name = _resolve_server_name(request, rpc_request, registry)
        target = registry.get(name) if name else None
        if target is not None:
            try:
                response = await _forward(request, rpc_request, target, None, notification=True)
            except UpstreamError as exc:
                logger.warning(
                    "mcp.notification_dropped", target_server=target.name, reason=exc.message
                )
            else:
                if response.status_code in (404, 429):
                    return response
        return Response(status_code=202)

    # --- 3. methods the gateway answers itself -----------------------------------
    if rpc_request.method == "tools/list":
        return await _tools_list(request, rpc_request)
    if (
        rpc_request.method in ("initialize", "ping")
        and _explicit_server_name(request, rpc_request) is None
        and len(registry.enabled_servers()) != 1
    ):
        return _local_response(request, rpc_request)

    # --- 4. routing ----------------------------------------------------------------
    server: ServerRecord | None = None
    params_override: dict[str, Any] | None = None
    if rpc_request.method == "tools/call":
        server, params_override, failure = await _route_tool_call(request, rpc_request)
        if failure is not None:
            return failure

    if server is None:
        server_name = _resolve_server_name(request, rpc_request, registry)
        if server_name is None:
            return _error(
                rpc_request.id,
                ErrorCode.INVALID_REQUEST,
                f"No target MCP server specified (set the {SERVER_HEADER} header or params.server)",
            )
        server = registry.get(server_name)
        if server is None:
            logger.warning("server.unknown", requested_server=server_name)
            return _error(rpc_request.id, ErrorCode.UNKNOWN_SERVER, "Unknown target MCP server")

    return await _forward(request, rpc_request, server, params_override, notification=False)
