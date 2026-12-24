# mcp-gateway

Reliable **Streamable HTTP gateway** in front of downstream MCP servers.
Stack: Python 3.11+ · FastAPI · asyncio · httpx · Pydantic Settings · structlog ·
PyJWT (JWKS) · OpenTelemetry · Prometheus.

## Project layout

```
mcp-gateway/
├── main.py                     # app factory, middleware stack, health/readiness/metrics
├── core/
│   ├── config.py               # Pydantic Settings (.env + MCP_GW_* env vars)
│   ├── logging.py              # structlog JSON logging (trace_id / event / level / target_server)
│   ├── resilience.py           # CircuitBreaker, RetryPolicy (full jitter), Bulkhead
│   ├── auth.py                 # JWT validation middleware + cached JWKS (OAuth 2.1 RS)
│   └── observability.py        # OTel tracing setup + Prometheus registry & /metrics
├── api/mcp_router.py           # POST /mcp — JSON-RPC 2.0 entrypoint
├── models/jsonrpc.py           # JSON-RPC envelope models + error codes
├── services/
│   ├── downstream_client.py    # httpx client + CB/retry/bulkhead, traceparent injection
│   ├── registry.py             # dynamic ServiceRegistry (hot reload from ConfigMap)
│   └── aggregator.py           # fan-out tools/list aggregation, namespacing, route map
├── tests/
├── Dockerfile                  # multi-stage build, non-root (uid 10001)
└── helm/mcp-gateway/           # chart: deployment + HPA + service, probes & resources
```

## Middleware stack (outermost → innermost)

`metrics → trace/span → JWT auth → payload guard`. Consequences: every status
(incl. 401/413) is counted by Prometheus; the OTel request span covers auth and
routing; unauthenticated requests are rejected before their body is buffered.

## Security (OAuth 2.1 Resource Server)

- Bearer JWT validated on `/mcp`: signature + `iss` / `aud` / `exp` (`exp` required).
- JWKS cached with TTL (`MCP_GW_JWKS_CACHE_TTL_S`, default 300s) and force-refreshed
  on unknown `kid` (key rotation). Warmed at startup.
- Public paths: `/healthz`, `/readyz`, `/metrics`. Failures → generic **401** +
  `WWW-Authenticate: Bearer` (reason goes to logs only).

## Observability

- **Tracing**: OTel span `mcp.request` per request; W3C `traceparent` is injected
  into every downstream MCP call. Set `OTEL_EXPORTER_OTLP_ENDPOINT` + install
  `opentelemetry-exporter-otlp-proto-http` to export.
- **Metrics** (`GET /metrics`, Prometheus text format):
  - `mcp_gateway_requests_total{path,status_code}`
  - `mcp_gateway_request_duration_seconds{path}` — p95/p99 via
    `histogram_quantile(0.95, sum(rate(mcp_gateway_request_duration_seconds_bucket[5m])) by (le))`
  - `mcp_gateway_circuit_breaker_state{server,state}`
- **Logs**: structlog JSON on stdout (`trace_id`, `event`, `level`, `target_server`).

## Health checks

| Endpoint | Type | Condition |
|---|---|---|
| `/healthz` | Liveness | process is up → always 200 |
| `/readyz` | Readiness | JWKS loaded (when auth on) **and** ≥1 MCP server answers `tools/list` (probe cached for `MCP_GW_READINESS_PROBE_TTL_S`) → else 503 with `reasons` |

## Resilience recap (weeks 2–3)

Per-server circuit breaker (5 failures / 30s recovery, local rejection),
idempotent-only retry with full jitter (timeouts + 502/503/504), per-server
bulkhead (32 in-flight), fan-out `tools/list` aggregation with graceful
degradation and `<server>_<tool>` namespacing.

## Run & verify locally

```bash
pip install -e ".[dev]"
cp .env.example .env   # adjust MCP_GW_MCP_SERVERS / JWKS settings
uvicorn main:app --port 8080

# smoke checks
curl -s localhost:8080/healthz                 # {"status":"ok"}
curl -si localhost:8080/readyz | head -1       # 200 ready / 503 not_ready + reasons
curl -s localhost:8080/metrics | grep mcp_gateway_requests_total

# authenticated request (mint a dev token with your auth server, or disable auth)
curl -s localhost:8080/mcp \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}'
```

## Docker

```bash
docker build -t mcp-gateway:0.4.0 .
docker run --rm -p 8080:8080 --env-file .env mcp-gateway:0.4.0
curl -s localhost:8080/healthz
```

## Kubernetes (helm)

```bash
helm lint helm/mcp-gateway
helm install mcp-gateway ./helm/mcp-gateway \
  --set config.auth.jwksUrl=https://auth.internal/.well-known/jwks.json \
  --set 'config.mcpServers[0].url=http://fs-mcp.mcp-system.svc.cluster.local:8080/mcp'

kubectl -n mcp-system rollout status deploy/mcp-gateway
kubectl -n mcp-system port-forward svc/mcp-gateway 8080:8080
curl -s localhost:8080/readyz    # expect {"status":"ready", ...}
kubectl -n mcp-system get hpa    # HPA on CPU 70% / memory 80%
```

Chart highlights: multi-stage image running as uid 10001, `readOnlyRootFilesystem`,
dropped capabilities, liveness `/healthz` + readiness `/readyz` probes,
resources requests/limits, HPA (2–10 replicas) by CPU and memory.

## Test

```bash
pytest        # ~70 tests: routing, registry, aggregation, resilience, auth, observability
```
