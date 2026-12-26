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
│   ├── observability.py        # OTel tracing setup + Prometheus registry & /metrics
│   ├── sse.py                  # incremental SSE frame parser (Streamable HTTP responses)
│   ├── sessions.py             # signed Mcp-Session-Id bound to the caller
│   ├── readiness.py            # background downstream probes for /readyz
│   ├── leader.py               # leader election
│   └── state_store/            # memory | redis shared state
├── api/mcp_router.py           # POST /mcp — JSON-RPC 2.0 entrypoint
├── models/jsonrpc.py           # JSON-RPC envelope models + error codes
├── services/
│   ├── downstream_client.py    # httpx client: CB/retry/bulkhead, SSE parsing, session ids
│   ├── registry.py             # ServiceRegistry built from MCP_GW_MCP_SERVERS
│   └── aggregator.py           # fan-out tools/list aggregation, namespacing, route map
├── tests/
│   └── mock_mcp_server.py      # FastMCP-compatible mcp-server emulation (contract mock)
├── docs/COMPATIBILITY.md       # MCP method matrix + Streamable HTTP contract details
├── Dockerfile                  # multi-stage build, non-root (uid 10001)
└── helm/mcp-gateway/           # chart: deployment + HPA + service, probes & resources
```

## Contract compatibility with mcp-server (week 5)

The gateway speaks the exact Streamable HTTP dialect of
[mvtataurov-tech/mcp-server](https://github.com/mvtataurov-tech/mcp-server):

- responses parsed from **both** `application/json` and `text/event-stream`
  (incremental SSE parser; mid-stream disconnect keeps complete frames);
- per-caller downstream sessions; the agent only sees a signed `Mcp-Session-Id`;
- `tools/list` fan-out aggregation; with several servers every tool is named
  `<server>_<tool>` and `tools/call` restores the original name.

Full matrix, error mapping and known limitations: **[docs/COMPATIBILITY.md](docs/COMPATIBILITY.md)**.

## Resilience & security recap (weeks 2–4)

Per-server circuit breaker (5 failures / 30s), idempotent-only retry with full
jitter, per-server bulkhead, fan-out aggregation with graceful degradation,
JWT/JWKS auth middleware, OTel traceparent propagation, Prometheus `/metrics`,
liveness/readiness probes, Docker + helm chart.

## Run & verify locally

```bash
pip install -e ".[dev]"
cp .env.example .env   # adjust MCP_GW_MCP_SERVERS / JWKS settings
uvicorn main:app --port 8080

curl -s localhost:8080/healthz                 # {"status":"ok"}
curl -si localhost:8080/readyz | head -1       # 200 ready / 503 not_ready + reasons
curl -s localhost:8080/metrics | grep mcp_gateway_requests_total

curl -s localhost:8080/mcp \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}'
```

## Tests & coverage

```bash
pytest                                          # full suite
make test-e2e                                   # two real pods + Redis (Docker)
ruff check . && black --check .
mypy --strict core api models services main.py
pytest tests/test_contract_mcp.py -v            # contract tests vs the mock mcp-server

# 100% branch coverage gate
pytest --cov --cov-fail-under=100
```

## Docker & Kubernetes

Расчёт числа подов и настройка под нагрузку — [docs/SIZING.md](docs/SIZING.md).

```bash
docker build -t mcp-gateway:0.10.0 .
docker run --rm -p 8080:8080 --env-file .env mcp-gateway:0.10.0

helm install mcp-gateway ./helm/mcp-gateway \
  --set config.auth.issuer=https://auth.internal \
  --set config.auth.jwksUrl=https://auth.internal/.well-known/jwks.json \
  --set config.tokenExchange.idpTokenUrl=https://auth.internal/oauth2/token \
  --set secret.existingSecret=mcp-gateway-secrets \
  --set 'networkPolicy.egressIdpCidrs={10.20.0.0/16}'
kubectl -n mcp-system port-forward svc/mcp-gateway 8080:8080
curl -s localhost:8080/readyz
```

Upgrading from 0.7.0: read the breaking changes in [CHANGELOG.md](CHANGELOG.md).
