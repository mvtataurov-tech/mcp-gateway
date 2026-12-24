"""mcp-gateway application entrypoint.

Run locally::

    uvicorn main:app --host 0.0.0.0 --port 8080
"""

from __future__ import annotations

import uuid
from contextlib import asynccontextmanager
from typing import AsyncIterator

import structlog
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from api.mcp_router import TRACE_HEADER, router as mcp_router
from core.config import Settings, get_settings
from core.logging import configure_logging, trace_id_ctx_var
from models.jsonrpc import ErrorCode, jsonrpc_error_response
from services.aggregator import ToolsAggregator
from services.downstream_client import (
    DownstreamClient,
    UpstreamBadResponseError,
    UpstreamError,
    UpstreamNetworkError,
    UpstreamTimeoutError,
)
from services.registry import ServiceRegistry

logger = structlog.get_logger("mcp_gateway")


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings: Settings = app.state.settings
    client = DownstreamClient(settings)
    app.state.downstream_client = client
    app.state.aggregator = ToolsAggregator(app.state.registry, client)
    logger.info(
        "gateway.startup",
        servers=[s.name for s in app.state.registry.snapshot()],
        connect_timeout_s=settings.downstream_connect_timeout_s,
        read_timeout_s=settings.downstream_read_timeout_s,
        max_payload_bytes=settings.max_payload_bytes,
    )
    try:
        yield
    finally:
        await client.aclose()
        logger.info("gateway.shutdown")


def _upstream_error_response(request: Request, exc: UpstreamError) -> JSONResponse:
    """Map a typed upstream failure to a sanitized JSON-RPC error (-32000).

    The client sees only ``exc.message``; the URL and exception type go to logs.
    """
    trace_id = getattr(request.state, "trace_id", None) or uuid.uuid4().hex
    structlog.contextvars.bind_contextvars(trace_id=trace_id, target_server=exc.target_server)

    log = logger.bind(target_server=exc.target_server)
    if isinstance(exc, UpstreamTimeoutError):
        log.error("gateway.upstream_timeout", url=exc.url)
    elif isinstance(exc, UpstreamNetworkError):
        log.error("gateway.upstream_network_error", url=exc.url)
    else:
        log.error("gateway.upstream_bad_response", url=exc.url)

    return JSONResponse(
        status_code=200,
        headers={TRACE_HEADER: trace_id},
        content=jsonrpc_error_response(getattr(request.state, "jsonrpc_id", None), ErrorCode.SERVER_ERROR, exc.message),
    )


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    configure_logging(level=settings.log_level)

    app = FastAPI(title=settings.app_name, version="0.2.0", lifespan=lifespan)
    app.state.settings = settings
    app.state.registry = ServiceRegistry.from_settings(settings)

    @app.middleware("http")
    async def trace_context(request: Request, call_next):
        trace_id = request.headers.get(TRACE_HEADER) or uuid.uuid4().hex
        token = trace_id_ctx_var.set(trace_id)
        structlog.contextvars.bind_contextvars(trace_id=trace_id)
        request.state.trace_id = trace_id
        try:
            response = await call_next(request)
        finally:
            trace_id_ctx_var.reset(token)
            structlog.contextvars.clear_contextvars()
        response.headers[TRACE_HEADER] = trace_id
        return response

    # Global handler: any UpstreamError raised inside a route becomes a
    # JSON-RPC error -32000 with a sanitized message (no internal topology).
    app.add_exception_handler(UpstreamTimeoutError, _upstream_error_response)  # type: ignore[arg-type]
    app.add_exception_handler(UpstreamNetworkError, _upstream_error_response)  # type: ignore[arg-type]
    app.add_exception_handler(UpstreamBadResponseError, _upstream_error_response)  # type: ignore[arg-type]

    @app.get("/healthz", include_in_schema=False)
    async def healthz() -> dict:
        registry: ServiceRegistry = app.state.registry
        return {
            "status": "ok",
            "servers": [
                {"name": s.name, "enabled": s.enabled, "consecutive_failures": s.consecutive_failures}
                for s in registry.snapshot()
            ],
        }

    app.include_router(mcp_router)
    return app


app = create_app()
