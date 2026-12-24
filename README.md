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
│   └── downstream_client.py    # httpx.AsyncClient with hard timeouts + typed errors
└── tests/                      # unit tests (timeouts, network failures, routing)
```

## Configuration

All settings use the `MCP_GW_` prefix and a `.env` file (see `.env.example`).
Required in production:

| Variable | Default | Purpose |
|---|---|---|
| `MCP_GW_DOWNSTREAM_CONNECT_TIMEOUT_S` | `2.0` | Hard connect timeout to upstream MCP servers |
| `MCP_GW_DOWNSTREAM_READ_TIMEOUT_S` | `10.0` | Read/write/pool timeout |
| `MCP_GW_MAX_PAYLOAD_BYTES` | `4194304` (4 MiB) | Max request body, enforced while streaming |
| `MCP_GW_MCP_SERVERS` | `[]` | JSON list of initial MCP servers: `[{"name": "fs", "url": "http://..."}]` |

## Request routing (`POST /mcp`)

Target server resolution order:
1. `X-MCP-Server` header;
2. `params.server` field (stripped before forwarding);
3. the only configured server, if exactly one is registered.

Errors: standard JSON-RPC codes plus gateway extensions `-32000` (upstream
timeout/network failure) and `-32001` (unknown target server). Upstream failures
are answered with **HTTP 200 + JSON-RPC error** — the sanitized `message` never
leaks internal URLs; details go to logs only. Oversized payloads → HTTP 413.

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
