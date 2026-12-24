# mcp-gateway

Reliable **Streamable HTTP gateway** in front of downstream MCP servers.
Stack: Python 3.11+ · FastAPI · asyncio · httpx · Pydantic Settings · structlog.

## Project layout

```
mcp-gateway/
├── main.py                     # app factory, trace + payload-guard middleware, global exception handlers
├── core/
│   ├── config.py               # Pydantic Settings (.env + MCP_GW_* env vars)
│   ├── logging.py              # structlog JSON logging (trace_id / event / level / target_server)
│   └── resilience.py           # CircuitBreaker, RetryPolicy (full jitter), Bulkhead
├── api/
│   └── mcp_router.py           # POST /mcp — JSON-RPC 2.0 entrypoint
├── models/
│   └── jsonrpc.py              # JSON-RPC envelope models + error codes
├── services/
│   ├── downstream_client.py    # httpx client + CB/retry/bulkhead integration, typed errors
│   ├── registry.py             # dynamic ServiceRegistry (hot reload from ConfigMap)
│   └── aggregator.py           # fan-out tools/list aggregation, namespacing, route map
└── tests/
```

## Configuration

All settings use the `MCP_GW_` prefix and a `.env` file (see `.env.example`).

| Variable | Default | Purpose |
|---|---|---|
| `MCP_GW_DOWNSTREAM_CONNECT_TIMEOUT_S` | `2.0` | Hard connect timeout |
| `MCP_GW_DOWNSTREAM_READ_TIMEOUT_S` | `10.0` | Read/write/pool timeout |
| `MCP_GW_DOWNSTREAM_MAX_CONCURRENCY_PER_SERVER` | `32` | Bulkhead: in-flight cap per server |
| `MCP_GW_RETRY_MAX_ATTEMPTS` / `_BASE_DELAY_S` / `_MAX_DELAY_S` | `3` / `0.25` / `2.0` | Retry policy (idempotent only) |
| `MCP_GW_CIRCUIT_FAILURE_THRESHOLD` | `5` | CB trips after N consecutive failures |
| `MCP_GW_CIRCUIT_RECOVERY_TIMEOUT_S` | `30.0` | OPEN → HALF_OPEN probe window |
| `MCP_GW_MAX_PAYLOAD_BYTES` | `1048576` (1 MiB) | DoS guard, enforced in middleware |
| `MCP_GW_MCP_SERVERS` | `[]` | Initial MCP servers registry |

## Resilience model (week 3)

Per downstream server the gateway maintains:

- **Circuit Breaker** (`core/resilience.py`) — after 5 consecutive failures the
  circuit opens; requests are rejected *before any network I/O* with JSON-RPC
  error `-32000` ("temporarily unavailable"). After 30s a single HALF_OPEN
  probe is allowed; success closes, failure re-opens.
- **Retry** — exponential backoff with **full jitter** (`U(0, min(cap, base·2ⁿ))`),
  opt-in per call. Enabled only for idempotent methods (`tools/list`,
  `resources/list`, `prompts/list`, `ping`) and only on transient errors
  (timeouts, HTTP 502/503/504). `tools/call` is single-shot by default to
  avoid duplicated side effects.
- **Bulkhead** — bounded per-server semaphore; when full, requests are shed
  locally (`-32000` "at capacity") so one slow server cannot exhaust the
  shared connection pool or file descriptors used by the others.
- **Payload guard middleware** — hard cap on the request body (fast path on
  `Content-Length`, then a streaming cap for lying clients) → HTTP 413.

## Request routing (`POST /mcp`)

- **`tools/list`** — fan-out aggregation with graceful degradation;
  degraded servers reported under `_gateway_meta.degraded_servers`.
- **`tools/call`** — routed through the namespace map built during the last
  aggregation; falls back to `X-MCP-Server` header → `params.server` → single
  configured server. Namespaced tool names are rewritten before forwarding.

Errors: standard JSON-RPC codes plus `-32000` (upstream timeout/network/
circuit-open/bulkhead) and `-32001` (unknown target server).

## Service Registry & hot reload (week 2)

`await registry.reload_from_file("/etc/mcp-gateway/servers.yaml")` reads a
JSON/YAML file (K8s ConfigMap mount) and atomically swaps the generation;
cached tool metadata survives for unchanged servers.

## Logging

structlog emits one JSON object per line on stdout with at least:
`trace_id`, `event`, `level`, and `target_server` when known.
Incoming `X-Trace-ID` is honored; otherwise a UUID4 hex is generated and echoed back.

## Run & test

```bash
pip install -e ".[dev]"
uvicorn main:app --port 8080
pytest
```
