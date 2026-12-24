# mcp-gateway

Reliable **Streamable HTTP gateway** in front of downstream MCP servers.
Stack: Python 3.11+ · FastAPI · asyncio · httpx · Pydantic Settings · structlog.

## Project layout

```
mcp-gateway/
├── main.py                     # app factory, trace middleware, global exception handlers
├── core/
│   ├── config.py               # Pydantic Settings (.env + MCP_GW_* env vars)
│   └── logging.py              # structlog JSON logging (trace_id / event / level / target_server)
├── api/
│   └── mcp_router.py           # POST /mcp — JSON-RPC 2.0 entrypoint
├── models/
│   └── jsonrpc.py              # JSON-RPC envelope models + error codes
├── services/
│   ├── downstream_client.py    # httpx.AsyncClient with hard timeouts + typed errors
│   ├── registry.py             # dynamic ServiceRegistry (hot reload from ConfigMap)
│   └── aggregator.py           # fan-out tools/list aggregation, namespacing, route map
└── tests/
```

## Configuration

All settings use the `MCP_GW_` prefix and a `.env` file (see `.env.example`).

| Variable | Default | Purpose |
|---|---|---|
| `MCP_GW_DOWNSTREAM_CONNECT_TIMEOUT_S` | `2.0` | Hard connect timeout to upstream MCP servers |
| `MCP_GW_DOWNSTREAM_READ_TIMEOUT_S` | `10.0` | Read/write/pool timeout |
| `MCP_GW_MAX_PAYLOAD_BYTES` | `4194304` (4 MiB) | Max request body, enforced while streaming |
| `MCP_GW_MCP_SERVERS` | `[]` | Initial MCP servers: `[{"name": "fs", "url": "http://..."}]` |

## Request routing (`POST /mcp`)

- **`tools/list`** — fan-out aggregation (see below), served by the gateway itself.
- **`tools/call`** — routed through the namespace map built during the last
  aggregation; falls back to `X-MCP-Server` header → `params.server` → single
  configured server when no route is known yet. The routing hint (`server`)
  and namespaced tool name are rewritten before forwarding.

Errors: standard JSON-RPC codes plus gateway extensions `-32000` (upstream
timeout/network failure) and `-32001` (unknown target server). Oversized
payloads → HTTP 413.

## Service Registry & fan-out aggregation (week 2)

- `ServiceRegistry` — asyncio-safe store of active servers (`ServerRecord`:
  config + cached tool names, `last_success_at`, `consecutive_failures`).
  Hot reload: `await registry.reload_from_file("/etc/mcp-gateway/servers.yaml")`
  reads a JSON/YAML file (K8s ConfigMap mount) and atomically swaps the
  generation; cached tool metadata survives for unchanged servers.
- `ToolsAggregator.aggregate()` — polls every enabled server in parallel via
  `asyncio.gather(..., return_exceptions=True)`:
  - **Graceful degradation**: a dead/slow server is logged (`target_server`)
    and reported under `_gateway_meta.degraded_servers`; healthy servers still
    contribute their tools. All-down → empty list, not a crash.
  - **Collision namespacing**: duplicate tool names are exposed as
    `<server>_<tool>`; the route map (exposed → server + original) is kept for
    `tools/call` routing and swapped atomically after each aggregation.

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
