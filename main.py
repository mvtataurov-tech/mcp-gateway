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
the store lock). In redis mode only the leader fans out ``tools/list`` and
shares the result through the store; the other pods read it, and invalidation
reaches every pod over pub/sub (see :mod:`services.tool_cache`).
SIGTERM path: uvicorn drains in-flight requests (graceful timeout) while the
lifespan shutdown releases leadership immediately (:meth:`LeaderElector.stop`),
so a standby campaigns within one heartbeat instead of waiting for the TTL.

``/readyz`` never waits for slow downstreams (:mod:`core.readiness`).
"""

from __future__ import annotations

import hmac
import re
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import structlog
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response
from opentelemetry.sdk.trace import SpanProcessor
from starlette.middleware.base import RequestResponseEndpoint
from starlette.requests import ClientDisconnect

from api.mcp_router import TRACE_HEADER
from api.mcp_router import router as mcp_router
from core.auth import JwksCache, JWKSFetcher, JWTAuthenticator, install_auth_middleware
from core.config import Settings, get_settings
from core.leader import LeaderElector
from core.logging import configure_logging, trace_id_ctx_var
from core.observability import (
    JWKS_AGE,
    OVERLOAD_REJECTIONS,
    REQUEST_COUNT,
    REQUEST_DURATION,
    current_traceparent,
    get_tracer,
    metrics_response,
    register_circuit_breaker_source,
    setup_telemetry,
)
from core.readiness import ReadinessMonitor
from core.sessions import SessionCodec
from core.state_store import StateStore, create_state_store
from models.jsonrpc import ErrorCode, jsonrpc_error_response
from services.aggregator import ToolsAggregator
from services.downstream_client import (
    BulkheadExhaustedError,
    CircuitOpenError,
    DownstreamClient,
    HeaderProvider,
    UpstreamBadResponseError,
    UpstreamError,
    UpstreamNetworkError,
    UpstreamTimeoutError,
    UserConcurrencyError,
)
from services.registry import ServerRecord, ServiceRegistry
from services.token_exchange import TokenExchangeError, TokenExchangeService
from services.tool_cache import ToolRegistryCache

logger = structlog.get_logger("mcp_gateway")

_BODY_METHODS = frozenset({"POST", "PUT", "PATCH"})
_TRACE_ID_RE = re.compile(r"[A-Za-z0-9._-]{1,128}")
_ASYMMETRIC_ALGORITHMS = frozenset(
    {
        "RS256",
        "RS384",
        "RS512",
        "PS256",
        "PS384",
        "PS512",
        "ES256",
        "ES256K",
        "ES384",
        "ES512",
        "EdDSA",
    }
)
APP_VERSION = "0.10.0"
# Only these become metric labels: arbitrary URLs must not create new series.
_METRIC_PATHS = frozenset({"/mcp", "/healthz", "/readyz", "/metrics", "/admin/invalidate-cache"})


def validate_security_settings(app: FastAPI) -> None:
    """Refuse to start with a configuration that silently weakens security."""
    settings: Settings = app.state.settings
    problems: list[str] = []
    if settings.auth_enabled:
        if not settings.jwt_issuer:
            problems.append("jwt_issuer is required when auth is enabled")
        if not settings.jwt_audience:
            problems.append("jwt_audience is required when auth is enabled")
        if not app.state.jwks_cache.configured:
            problems.append("jwks_url is required when auth is enabled")
        weak = sorted(set(settings.jwt_algorithms) - _ASYMMETRIC_ALGORITHMS)
        if weak or not settings.jwt_algorithms:
            problems.append(f"jwt_algorithms must be asymmetric, got {weak or 'none'}")
        # a shared audience would let agents call the downstream server directly
        shared = sorted(
            s.name
            for s in app.state.registry.enabled_servers()
            if s.audience and s.audience == settings.jwt_audience
        )
        if shared:
            problems.append(f"server audience must differ from jwt_audience: {shared}")
    protected = sorted(s.name for s in app.state.registry.enabled_servers() if s.audience)
    if protected and not app.state.token_exchange.configured:
        problems.append(
            f"token exchange is not configured, but these servers set an audience: {protected}"
        )
    if problems:
        raise RuntimeError("invalid configuration: " + "; ".join(problems))


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings: Settings = app.state.settings

    validate_security_settings(app)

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
    aggregator = ToolsAggregator(
        app.state.registry,
        client,
        token_service=app.state.token_exchange,
        namespace=settings.tool_namespace,
        stale_max_age_s=settings.tool_stale_max_age_s,
    )
    app.state.aggregator = aggregator
    register_circuit_breaker_source(lambda: app.state.downstream_client.breaker_states())

    async def probe(server: ServerRecord) -> bool:
        try:
            headers = await app.state.aggregator.service_headers(server)
        except TokenExchangeError:
            return False
        return bool(await app.state.downstream_client.probe(server, headers))

    readiness = ReadinessMonitor(
        probe, ttl_s=settings.readiness_probe_ttl_s, wait_s=settings.readiness_wait_s
    )
    app.state.readiness = readiness

    # --- week 14: leader election -------------------------------------------------
    if app.state.elector is None and settings.leader_election_enabled:
        app.state.elector = LeaderElector(state_store, pod_id=settings.pod_id or None)
    elector: LeaderElector | None = app.state.elector
    if elector is not None:
        elector.start()

    # --- week 11: tool registry cache ------------------------------------------
    # An injected cache (tests / alternative deployments) is owned by the caller;
    # otherwise the lifespan owns it when the feature flag is on.
    cache_owned = False
    if app.state.tool_cache is None and settings.tool_cache_enabled:
        shared = settings.state_store_mode == "redis"
        app.state.tool_cache = ToolRegistryCache(
            app.state.registry,
            aggregator,
            ttl_s=settings.tool_cache_ttl_s,
            refresh_interval_s=settings.tool_cache_refresh_interval_s,
            store=state_store if shared else None,
            elector=elector if shared else None,
            shared_ttl=settings.tool_cache_ttl,
        )
        cache_owned = True
    cache: ToolRegistryCache | None = app.state.tool_cache
    if cache is not None:
        await cache.subscribe()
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
        pod_id=elector.pod_id if elector is not None else None,
        leader_election_enabled=elector is not None,
        rate_limit_requests=settings.rate_limit_requests,
    )
    try:
        yield
    finally:
        # Shutdown order: hand off leadership → release caches/connections.
        # Uvicorn already drained in-flight HTTP requests.
        await readiness.aclose()
        if elector is not None:
            await elector.stop()  # SIGTERM path: immediate leadership handoff
        if cache_owned and cache is not None:
            await cache.aclose()
        await state_store.close()  # graceful shutdown: pump tasks + connections
        await client.aclose()
        await app.state.token_exchange.aclose()
        logger.info("gateway.shutdown")


_OVERLOAD_RETRY_AFTER_S = 1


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
        # counted, not logged at warning: a line per rejection floods an overload
        reason = "user_limit" if isinstance(exc, UserConcurrencyError) else "server_limit"
        OVERLOAD_REJECTIONS.labels(server=exc.target_server, reason=reason).inc()
        log.debug("gateway.overload_rejected", reason=reason)
    else:
        log.error("gateway.upstream_bad_response", url=exc.url)

    headers = {TRACE_HEADER: trace_id}
    data = None
    if isinstance(exc, BulkheadExhaustedError):
        # HTTP stays 200: MCP clients treat 4xx/5xx as a broken transport
        headers["Retry-After"] = str(_OVERLOAD_RETRY_AFTER_S)
        data = {"retryable": True, "retry_after_s": _OVERLOAD_RETRY_AFTER_S}
    return JSONResponse(
        status_code=200,
        headers=headers,
        content=jsonrpc_error_response(
            getattr(request.state, "jsonrpc_id", None), ErrorCode.SERVER_ERROR, exc.message, data
        ),
    )


def create_app(
    settings: Settings | None = None,
    *,
    jwks_fetcher: JWKSFetcher | None = None,
    header_provider: HeaderProvider | None = None,
    span_processor: SpanProcessor | None = None,
    token_exchanger: TokenExchangeService | None = None,
    tool_cache: ToolRegistryCache | None = None,
    state_store: StateStore | None = None,
    elector: LeaderElector | None = None,
) -> FastAPI:
    """App factory. ``jwks_fetcher`` / ``header_provider`` / ``span_processor`` /
    ``token_exchanger`` / ``tool_cache`` / ``state_store`` / ``elector`` are
    injection points used by tests and alternative deployments (injected
    components are not created by the lifespan; they are still started/closed
    on shutdown)."""
    settings = settings or get_settings()
    configure_logging(level=settings.log_level)
    setup_telemetry(settings.app_name, service_version=APP_VERSION, span_processor=span_processor)

    app = FastAPI(title=settings.app_name, version=APP_VERSION, lifespan=lifespan)
    app.state.settings = settings
    app.state.registry = ServiceRegistry.from_settings(settings)
    app.state.jwks_cache = JwksCache(
        settings.jwks_url or None,
        ttl_s=settings.jwks_cache_ttl_s,
        fetcher=jwks_fetcher,
        min_refresh_interval_s=settings.jwks_min_refresh_interval_s,
        max_stale_s=settings.jwks_max_stale_s,
    )
    JWKS_AGE.set_function(app.state.jwks_cache.age_s)
    app.state.session_codec = SessionCodec.from_settings(settings)
    # W3C traceparent reaches downstream servers unless a caller overrides it
    app.state.header_provider = header_provider or current_traceparent
    # RFC 8693 token exchange (week 6); injectable for tests via ``token_exchanger``.
    app.state.token_exchange = token_exchanger or TokenExchangeService(settings)
    # Tool registry cache (week 11); None → lifespan создаёт при tool_cache_enabled.
    app.state.tool_cache = tool_cache
    # Shared state store (week 12); None → lifespan создаёт по state_store_mode.
    app.state.state_store = state_store
    # Distributed runtime (week 14); None → lifespan создаёт и запускает.
    app.state.elector = elector

    # --- middleware registration order (outermost registered last) -------------

    # 1. payload guard (innermost of the four): hard body cap, DoS protection.
    @app.middleware("http")
    async def payload_guard(request: Request, call_next: RequestResponseEndpoint) -> Response:
        if request.method not in _BODY_METHODS:
            return await call_next(request)

        max_bytes = settings.max_payload_bytes

        # fast path: reject on declared Content-Length before reading anything
        content_length = request.headers.get("content-length")
        if (
            content_length is not None
            and content_length.isdigit()
            and int(content_length) > max_bytes
        ):
            logger.warning("payload.too_large", limit=max_bytes, declared=int(content_length))
            return JSONResponse(
                status_code=413,
                content=jsonrpc_error_response(
                    None, ErrorCode.INVALID_REQUEST, "Request payload too large"
                ),
            )

        # hard cap while streaming (protects against lying/missing Content-Length)
        buf = bytearray()
        try:
            async for chunk in request.stream():
                buf.extend(chunk)
                if len(buf) > max_bytes:
                    logger.warning("payload.too_large", limit=max_bytes, observed=len(buf))
                    return JSONResponse(
                        status_code=413,
                        content=jsonrpc_error_response(
                            None, ErrorCode.INVALID_REQUEST, "Request payload too large"
                        ),
                    )
        except ClientDisconnect:
            logger.debug("payload.client_disconnected", received=len(buf))
            return Response(status_code=400)  # nobody is left to read it
        request.state.raw_body = bytes(buf)
        return await call_next(request)

    # 2. JWT auth (OAuth 2.1 resource server): rejects before body buffering.
    install_auth_middleware(app, JWTAuthenticator(settings, app.state.jwks_cache))

    # 3. trace context + OTel span around the whole request.
    tracer = get_tracer()

    @app.middleware("http")
    async def trace_context(request: Request, call_next: RequestResponseEndpoint) -> Response:
        supplied = request.headers.get(TRACE_HEADER, "")
        trace_id = supplied if _TRACE_ID_RE.fullmatch(supplied) else uuid.uuid4().hex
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
    async def metrics_middleware(request: Request, call_next: RequestResponseEndpoint) -> Response:
        started = time.perf_counter()
        response = await call_next(request)
        duration_s = time.perf_counter() - started
        path = request.url.path if request.url.path in _METRIC_PATHS else "unmatched"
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
    @app.get("/healthz", include_in_schema=False)
    async def healthz() -> dict[str, str]:
        """Liveness: the process is up."""
        return {"status": "ok"}

    @app.get("/readyz", include_in_schema=False)
    async def readyz() -> Response:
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
        readiness: ReadinessMonitor | None = getattr(app.state, "readiness", None)
        if not enabled:
            reasons.append("no_servers_registered")
        elif readiness is None:
            reasons.append("client_not_ready")
        else:
            healthy = await readiness.healthy(enabled)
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
    async def metrics() -> Response:
        return metrics_response()

    # --- admin (week 11) ----------------------------------------------------------
    @app.post("/admin/invalidate-cache", include_in_schema=False)
    async def invalidate_cache(request: Request) -> Response:
        """Manual invalidation of the tools/list cache (all pods in redis mode).

        Guard: closed unless ``MCP_GW_ADMIN_TOKEN`` is set; the request must then
        carry a matching ``X-Admin-Token`` header (constant-time compare). With
        auth enabled a valid bearer token is required as well.
        """
        if not settings.admin_token:
            return JSONResponse(status_code=403, content={"status": "admin_disabled"})
        supplied = request.headers.get("x-admin-token", "")
        # header values are latin-1 on the wire: compare bytes, never non-ASCII str
        if not hmac.compare_digest(
            supplied.encode("latin-1", "replace"), settings.admin_token.encode("utf-8")
        ):
            return JSONResponse(status_code=401, content={"status": "unauthorized"})

        cache: ToolRegistryCache | None = getattr(app.state, "tool_cache", None)
        cleared = await cache.invalidate_everywhere() if cache is not None else 0
        logger.info("admin.cache_invalidated", entries_cleared=cleared)
        return JSONResponse(content={"status": "invalidated", "entries_cleared": cleared})

    app.include_router(mcp_router)
    return app


app = create_app()
