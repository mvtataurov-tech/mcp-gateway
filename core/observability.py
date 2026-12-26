"""Observability: OpenTelemetry tracing + Prometheus metrics.

Tracing:
  * ``setup_telemetry`` installs a TracerProvider (OTLP HTTP exporter is wired
    automatically when ``OTEL_EXPORTER_OTLP_ENDPOINT`` is set; otherwise spans
    are recorded in-process only);
  * the request middleware opens an ``mcp.request`` span, and
    ``current_traceparent()`` injects the W3C ``traceparent`` header into
downstream MCP calls via :func:`opentelemetry.propagate.inject`.

Metrics (Prometheus text format on ``/metrics``):
  * ``mcp_gateway_requests_total{path,status_code}`` — request counter;
  * ``mcp_gateway_request_duration_seconds{path}`` — latency histogram
    (p95/p99 via ``histogram_quantile`` in PromQL);
  * ``mcp_gateway_circuit_breaker_state{server,state}`` — per-server CB state,
    fed by a callback collector reading :meth:`DownstreamClient.breaker_states`;
  * ``redis_errors_total{operation}`` — Redis failures of the state store
    (week 13): alert on any sustained non-zero rate — every operation degrades
    gracefully, so silent errors would otherwise go unnoticed.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Iterator
from typing import Any

import structlog
from fastapi.responses import Response
from opentelemetry import trace
from opentelemetry.propagate import inject
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from prometheus_client import (
    CONTENT_TYPE_LATEST,
    CollectorRegistry,
    Counter,
    Gauge,
    Histogram,
    generate_latest,
)
from prometheus_client.metrics_core import GaugeMetricFamily

logger = structlog.get_logger("mcp_gateway.observability")

REGISTRY = CollectorRegistry()

REQUEST_COUNT = Counter(
    "mcp_gateway_requests_total",
    "Total HTTP requests by path and status code",
    ["path", "status_code"],
    registry=REGISTRY,
)
REQUEST_DURATION = Histogram(
    "mcp_gateway_request_duration_seconds",
    "Request latency in seconds (compute p95/p99 with histogram_quantile)",
    ["path"],
    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0),
    registry=REGISTRY,
)
REDIS_ERRORS_TOTAL = Counter(
    "redis_errors_total",
    "Redis failures by operation (state-store degradation alerts)",
    ["operation"],
    registry=REGISTRY,
)

JWKS_AGE = Gauge(
    "mcp_gateway_jwks_age_seconds",
    "Seconds since the JWKS document was last loaded successfully",
    registry=REGISTRY,
)

_tracer: trace.Tracer | None = None
_cb_source: Callable[[], dict[str, str]] | None = None
_cb_collector_registered = False


def setup_telemetry(
    service_name: str = "mcp-gateway",
    service_version: str = "0.4.0",
    span_processor: Any = None,
) -> trace.Tracer:
    """Install the global TracerProvider and return the gateway tracer.

    ``span_processor`` is injectable for tests (InMemorySpanExporter); in
    production the OTLP HTTP exporter is used when its endpoint env var exists.
    """
    global _tracer

    resource = Resource.create({"service.name": service_name, "service.version": service_version})
    provider = TracerProvider(resource=resource)

    if span_processor is not None:
        provider.add_span_processor(span_processor)
    elif os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT"):
        try:
            from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
            from opentelemetry.sdk.trace.export import BatchSpanProcessor

            provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
            logger.info("observability.otlp_exporter_enabled")
        except ImportError:
            logger.warning(
                "observability.otlp_exporter_missing",
                hint="pip install opentelemetry-exporter-otlp-proto-http",
            )

    trace.set_tracer_provider(provider)
    _tracer = trace.get_tracer(service_name, service_version)
    return _tracer


def get_tracer() -> trace.Tracer:
    global _tracer
    if _tracer is None:
        _tracer = trace.get_tracer("mcp-gateway")
    return _tracer


def current_traceparent() -> dict[str, str]:
    """W3C ``traceparent`` carrier for the active span (empty when none)."""
    carrier: dict[str, str] = {}
    inject(carrier)
    return carrier


# --------------------------------------------------------------------------- #
# Circuit breaker gauge (callback collector)
# --------------------------------------------------------------------------- #
class _CircuitBreakerCollector:
    def collect(self) -> Iterator[GaugeMetricFamily]:
        if _cb_source is None:
            return
        family = GaugeMetricFamily(
            "mcp_gateway_circuit_breaker_state",
            "Per-server circuit breaker state (1 for the current state label)",
            labels=["server", "state"],
        )
        for server, state in _cb_source().items():
            family.add_metric([server, state], 1.0)
        yield family


def register_circuit_breaker_source(source: Callable[[], dict[str, str]]) -> None:
    """Feed the CB gauge from ``client.breaker_states()`` (idempotent registration)."""
    global _cb_source, _cb_collector_registered
    _cb_source = source
    if not _cb_collector_registered:
        REGISTRY.register(_CircuitBreakerCollector())
        _cb_collector_registered = True


def metrics_response() -> Response:
    """Render the Prometheus text exposition."""
    return Response(content=generate_latest(REGISTRY), media_type=CONTENT_TYPE_LATEST)


OVERLOAD_REJECTIONS = Counter(
    "mcp_gateway_overload_rejections_total",
    "Requests rejected locally by a concurrency limit",
    ["server", "reason"],
)
