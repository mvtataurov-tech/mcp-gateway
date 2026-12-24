"""mcp-gateway application entrypoint.

Run locally::

    uvicorn main:app --host 0.0.0.0 --port 8080

Middleware stack (outermost → innermost): metrics → trace/span → JWT auth →
payload guard. This ordering means 401/413 responses are still counted by
Prometheus, the request span covers auth + routing, and unauthenticated
requests are rejected before their body is buffered.

Week 11: ``tools/list`` is served from an in-process :class:`ToolRegistryCache`
(TTL snapshot + background refresh) instead of a per-request fan-out; manual
invalidation via ``POST /admin/invalidate-cache`` (optional ``X-Admin-Token``).

Week 12/13: shared gateway state behind the :class:`StateStore` abstraction —
in-process for single-pod, Redis-backed for multi-pod with graceful degradation.

Week 14: distributed runtime — :class:`LeaderElector` (lease-based election on
the store lock), :class:`LocalCacheRefresher` (per-pod caches kept fresh by
pub/sub) and leader-only background jobs. Task split:
  * **leader only** — tools/list fan-out, JWKS refresh, stale-registry cleanup;
  * **every pod**   — HTTP request handling, pub/sub subscriptions + local
    cache refresh, health checks and metrics.
SIGTERM path: uvicorn drains in-flight requests (graceful timeout) while the
lifespan shutdown releases leadership immediately (:meth:`LeaderElector.stop`),
so a standby campaigns within one heartbeat instead of waiting for the TTL.
"""

from __future__ import annotations

import asyncio
import hmac
import time
import uuid
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator

import structlog
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from api.mcp_router import TRACE_HEADER, router as mcp_router
from core.auth import JwksCache, JWTAuthenticator, install_auth_middleware
from core.background_tasks import (
    BackgroundTaskRunner,
    JwksRefreshJob,
    RegistryCleanupJob,
    ToolsRefreshJob,
)
from core.cache_refresher import LocalCacheRefresher
from core.config import Settings, get_settings
from core.leader import LeaderElector
from core.logging import configure_logging, trace_id_ctx_var
from core.observability import (
    REQUEST_COUNT,
    REQUEST_DURATION,
    get_tracer,
    metrics_response,
    register_circuit_breaker_source,
    setup_telemetry,
)
from core.state_store import StateStore, create_state_store
from models.jsonrpc import ErrorCode, jsonrpc_error_response
from services.aggregator import ToolsAggregator
from services.downstream_client import (
    BulkheadExhaustedError,
    CircuitOpenError,
    DownstreamClient,
    UpstreamBadResponseError,
    UpstreamError,
    UpstreamNetworkError,
    UpstreamTimeoutError,
)
from services.registry import ServiceRegistry
from services.token_exchange import TokenExchangeService
from services.tool_cache import ToolRegistryCache

logger = structlog.get_logger("mcp_gateway")

_BODY_METHODS = frozenset({"POST", "PUT", "PATCH"})


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings: Settings = app.state.settings

    # Warm the JWKS cache (best effort) so /readyz can gate on it immediately.
    if settings.auth_enabled and app.state.jwks_cache.configured:
        warmed = await app.state.jwks_cache.warm()
        logger.info("gateway.jwks_warmed", loaded=warmed)

    # --- week 12: shared state store (memory | redis) ---------------------------
    # An injected store (tests / alternative deployments) is owned by the caller;
    # otherwise the lifespan owns it and closes it on graceful shutdown.
    if getattr(app.state, "state_store", None) is None:
        app.state.state_store = await create_state_store(settings)
    state_store: StateStore = app.state.state_store

    client = DownstreamClient(settings, header_provider=app.state.header_provider)
    app.state.downstream_client = client
    app.state.aggregator = ToolsAggregator(app.state.registry, client)
    register_circuit_breaker_source(client.breaker_states)

    # --- week 14: leader election + local cache refresher ------------------------
    if getattr(app.state, "elector", None) is None:
        app.state.elector = LeaderElector(state_store, pod_id=settings.pod_id or None)
    elector: LeaderElector = app.state.elector
    elector.start()

    if getattr(app.state, "cache_refresher", None) is None:
        app.state.cache_refresher = LocalCacheRefresher(state_store)
    refresher: LocalCacheRefresher = app.state.cache_refresher
    await refresher.start()

    # --- week 14: leader-only background jobs ------------------------------------
    runner_owned = False
    if getattr(app.state, "task_runner", None) is None and settings.background_jobs_enabled:
        app.state.task_runner = BackgroundTaskRunner(
            elector,
            [
                ToolsRefreshJob(
                    state_store,
                    app.state.registry,
                    app.state.aggregator,
                    interval_s=settings.tool_cache_refresh_interval_s,
                    ttl=settings.tool_cache_ttl,
                ),
                JwksRefreshJob(state_store, app.state.jwks_cache),
                RegistryCleanupJob(state_store),
            ],
        )
        runner_owned = True
    runner: BackgroundTaskRunner | None = app.state.task_runner
    if runner is not None:
        runner.start()

    # --- week 11: tool registry cache ------------------------------------------
    # An injected cache (tests / alternative deployments) is owned by the caller;
    # otherwise the lifespan owns it when the feature flag is on.
    cache_owned = False
    if app.state.tool_cache is None and settings.tool_cache_enabled:
        app.state.tool_cache = ToolRegistryCache(
            app.state.registry,
            app.state.aggregator,
            ttl_s=settings.tool_cache_ttl_s,
            refresh_interval_s=settings.tool_cache_refresh_interval_s,
        )
        cache_owned = True
    cache: ToolRegistryCache | None = app.state.tool_cache
    if cache is not None:
        try:
            await cache.refresh()  # best-effort warm start (не гейтит readiness)
        except Exception as exc:  # noqa: BLE001 — старт без кэша допустим
            logger.warning("gateway.tool_cache_warmup_failed", reason=str(exc))
        if cache_owned:
            cache.start()

    logger.info(
        "gateway.startup",
        servers=[s.name for s in app.state.registry.snapshot()],
        connect_timeout_s=settings.downstream_connect_timeout_s,
        read_timeout_s=settings.downstream_read_timeout_s,
        max_payload_bytes=settings.max_payload_bytes,
        circuit_failure_threshold=settings.circuit_failure_threshold,
        circuit_recovery_timeout_s=settings.circuit_recovery_timeout_s,
        auth_enabled=settings.auth_enabled,
        token_exchange_enabled=app.state.token_exchange.configured,
        tool_cache_enabled=cache is not None,
        state_store_mode=settings.state_store_mode,
        pod_id=elector.pod_id,
        background_jobs_enabled=runner is not None,
    )
    try:
        yield
    finally:
        # Shutdown order: stop producing (jobs) → hand off leadership → release
        # caches/connections. Uvicorn already drained in-flight HTTP requests.
        if runner is not None:
            await runner.aclose()
        await elector.stop()  # SIGTERM path: immediate leadership handoff
        if cache_owned and cache is not None:
            await cache.aclose()
        await state_store.close()  # graceful shutdown: pump tasks + connections
        await client.aclose()
        await app.state.token_exchange.aclose()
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
    elif isinstance(exc, CircuitOpenError):
        log.warning("gateway.circuit_open")
    elif isinstance(exc, BulkheadExhaustedError):
        log.warning("gateway.bulkhead_exhausted")
    else:
        log.error("gateway.upstream_bad_response", url=exc.url)

    return JSONResponse(
        status_code=200,
        headers={TRACE_HEADER: trace_id},
        content=jsonrpc_error_response(getattr(request.state, "jsonrpc_id", None), ErrorCode.SERVER_ERROR, exc.message),
    )


def create_app(
    settings: Settings | None = None,
    *,
    jwks_fetcher=None,
    header_provider=None,
    span_processor=None,
    token_exchanger: TokenExchangeService | None = None,
    tool_cache: ToolRegistryCache | None = None,
    state_store: StateStore | None = None,
    elector: LeaderElector | None = None,
    cache_refresher: LocalCacheRefresher | None = None,
    task_runner: BackgroundTaskRunner | None = None,
) -> FastAPI:
    """App factory. ``jwks_fetcher`` / ``header_provider`` / ``span_processor`` /
    ``token_exchanger`` / ``tool_cache`` / ``state_store`` / ``elector`` /
    ``cache_refresher`` / ``task_runner`` are injection points used by tests and
    alternative deployments (injected components are not created by the lifespan;
    they are still started/closed on shutdown)."""
    settings = settings or get_settings()
    configure_logging(level=settings.log_level)
    setup_telemetry(settings.app_name, service_version="0.7.0", span_processor=span_processor)

    app = FastAPI(title=settings.app_name, version="0.7.0", lifespan=lifespan)
    app.state.settings = settings
    app.state.registry = ServiceRegistry.from_settings(settings)
    app.state.jwks_cache = JwksCache(
        settings.jwks_url or None,
        ttl_s=settings.jwks_cache_ttl_s,
        fetcher=jwks_fetcher,
    )
    app.state.header_provider = header_provider
    # RFC 8693 token exchange (week 6); injectable for tests via ``token_exchanger``.
    app.state.token_exchange = token_exchanger or TokenExchangeService(settings)
    # Tool registry cache (week 11); None → lifespan создаёт при tool_cache_enabled.
    app.state.tool_cache = tool_cache
    # Shared state store (week 12); None → lifespan создаёт по state_store_mode.
    app.state.state_store = state_store
    # Distributed runtime (week 14); None → lifespan создаёт и запускает.
    app.state.elector = elector
    app.state.cache_refresher = cache_refresher
    app.state.task_runner = task_runner

    # --- middleware registration order (outermost registered last) -------------

    # 1. payload guard (innermost of the four): hard body cap, DoS protection.
    @app.middleware("http")
    async def payload_guard(request: Request, call_next):
        if request.method not in _BODY_METHODS:
            return await call_next(request)

        max_bytes = settings.max_payload_bytes

        # fast path: reject on declared Content-Length before reading anything
        content_length = request.headers.get("content-length")
        if content_length is not None and content_length.isdigit() and int(content_length) > max_bytes:
            logger.warning("payload.too_large", limit=max_bytes, declared=int(content_length))
            return JSONResponse(
                status_code=413,
                content=jsonrpc_error_response(None, ErrorCode.INVALID_REQUEST, "Request payload too large"),
            )

        # hard cap while streaming (protects against lying/missing Content-Length)
        buf = bytearray()
        async for chunk in request.stream():
            buf.extend(chunk)
            if len(buf) > max_bytes:
                logger.warning("payload.too_large", limit=max_bytes, observed=len(buf))
                return JSONResponse(
                    status_code=413,
                    content=jsonrpc_error_response(None, ErrorCode.INVALID_REQUEST, "Request payload too large"),
                )
        request.state.raw_body = bytes(buf)
        return await call_next(request)

    # 2. JWT auth (OAuth 2.1 resource server): rejects before body buffering.
    install_auth_middleware(app, JWTAuthenticator(settings, app.state.jwks_cache))

    # 3. trace context + OTel span around the whole request.
    tracer = get_tracer()

    @app.middleware("http")
    async def trace_context(request: Request, call_next):
        trace_id = request.headers.get(TRACE_HEADER) or uuid.uuid4().hex
        token = trace_id_ctx_var.set(trace_id)
        structlog.contextvars.bind_contextvars(trace_id=trace_id)
        request.state.trace_id = trace_id
        with tracer.start_as_current_span(
            "mcp.request",
            attributes={"url.path": request.url.path, "http.request.method": request.method},
        ) as span:
            try:
                response = await call_next(request)
            finally:
                trace_id_ctx_var.reset(token)
                structlog.contextvars.clear_contextvars()
            span.set_attribute("http.response.status_code", response.status_code)
        response.headers[TRACE_HEADER] = trace_id
        return response

    # 4. metrics (outermost): counts every status incl. 401/413 short-circuits.
    @app.middleware("http")
    async def metrics_middleware(request: Request, call_next):
        started = time.perf_counter()
        response = await call_next(request)
        duration_s = time.perf_counter() - started
        path = request.url.path
        REQUEST_COUNT.labels(path=path, status_code=response.status_code).inc()
        REQUEST_DURATION.labels(path=path).observe(duration_s)
        return response

    # --- global exception handlers ----------------------------------------------
    app.add_exception_handler(UpstreamTimeoutError, _upstream_error_response)  # type: ignore[arg-type]
    app.add_exception_handler(UpstreamNetworkError, _upstream_error_response)  # type: ignore[arg-type]
    app.add_exception_handler(UpstreamBadResponseError, _upstream_error_response)  # type: ignore[arg-type]
    app.add_exception_handler(CircuitOpenError, _upstream_error_response)  # type: ignore[arg-type]
    app.add_exception_handler(BulkheadExhaustedError, _upstream_error_response)  # type: ignore[arg-type]

    # --- health / readiness / metrics -------------------------------------------
    readiness_cache: dict[str, Any] = {"checked_at": 0.0, "healthy": []}

    async def _probe_healthy_servers() -> list[str]:
        client: DownstreamClient = app.state.downstream_client
        servers = app.state.registry.enabled_servers()
        results = await asyncio.gather(
            *(client.call(s, {"jsonrpc": "2.0", "id": "readyz", "method": "tools/list"}) for s in servers),
            return_exceptions=True,
        )
        return [s.name for s, r in zip(servers, results) if not isinstance(r, BaseException)]

    @app.get("/healthz", include_in_schema=False)
    async def healthz() -> dict:
        """Liveness: the process is up."""
        return {"status": "ok"}

    @app.get("/readyz", include_in_schema=False)
    async def readyz():
        """Readiness: JWKS loaded (when auth on) + at least one MCP server reachable."""
        reasons: list[str] = []

        if settings.auth_enabled and not app.state.jwks_cache.loaded:
            reasons.append("jwks_not_loaded")

        # week 13: in redis mode the shared state store must answer PING — a pod
        # without Redis cannot serve consistent registry/cache/rate-limit state.
        if settings.state_store_mode == "redis":
            is_healthy = getattr(getattr(app.state, "state_store", None), "is_healthy", None)
            if is_healthy is not None and not await is_healthy():
                reasons.append("redis_unavailable")

        enabled = app.state.registry.enabled_servers()
        healthy: list[str] = []
        client: DownstreamClient | None = getattr(app.state, "downstream_client", None)
        if not enabled:
            reasons.append("no_servers_registered")
        elif client is None:
            reasons.append("client_not_ready")
        else:
            now = time.monotonic()
            if now - readiness_cache["checked_at"] >= settings.readiness_probe_ttl_s:
                readiness_cache["healthy"] = await _probe_healthy_servers()
                readiness_cache["checked_at"] = now
            healthy = readiness_cache["healthy"]
            if not healthy:
                reasons.append("no_reachable_server")

        ready = not reasons
        return JSONResponse(
            status_code=200 if ready else 503,
            content={
                "status": "ready" if ready else "not_ready",
                "reasons": reasons,
                "healthy_servers": healthy,
            },
        )

    @app.get("/metrics", include_in_schema=False)
    async def metrics():
        return metrics_response()

    # --- admin (week 11) ----------------------------------------------------------
    @app.post("/admin/invalidate-cache", include_in_schema=False)
    async def invalidate_cache(request: Request):
        """Manual invalidation of the tools/list cache.

        Guard: when ``MCP_GW_ADMIN_TOKEN`` is set, the request must carry a matching
        ``X-Admin-Token`` header (constant-time compare); empty token → open endpoint
        (cluster-internal only — не публиковать через Ingress).
        """
        if settings.admin_token:
            supplied = request.headers.get("x-admin-token", "")
            if not hmac.compare_digest(supplied, settings.admin_token):
                return JSONResponse(status_code=401, content={"status": "unauthorized"})

        cache: ToolRegistryCache | None = getattr(app.state, "tool_cache", None)
        cleared = cache.invalidate() if cache is not None else 0
        logger.info("admin.cache_invalidated", entries_cleared=cleared)
        return {"status": "invalidated", "entries_cleared": cleared}

    app.include_router(mcp_router)
    return app


app = create_app()
