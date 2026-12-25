# COMPATIBILITY — mcp-gateway ↔ mcp-server

Contract compatibility matrix for the Streamable HTTP transport of
[`mvtataurov-tech/mcp-server`](https://github.com/mvtataurov-tech/mcp-server)
(FastMCP `create_streamable_http_app`, path `/mcp`, stateless mode).
Verified by `tests/test_contract_mcp.py` + `tests/mock_mcp_server.py`
(mock mirrors the real wire format; ASGI-level dialogue, no sockets).

Also verified end to end with the official MCP Python SDK 2.4.1
(`tests/test_mcp_sdk_handshake.py`, one and two downstream servers).

## Supported MCP methods

| Method | Gateway behaviour | Retry | Notes |
|---|---|---|---|
| `initialize` | Passthrough to the only or explicitly selected server; otherwise answered by the gateway | no | A gateway answer issues its own `Mcp-Session-Id` |
| `ping` | Passthrough, or answered by the gateway when there is no single target | yes | |
| `notifications/*` (no `id`) | Always `202`; forwarded best-effort when a target is known | no | |
| `tools/list` | Aggregation across enabled servers, filtered by the caller's `scopes_read` | yes | Failed servers under `_gateway_meta.degraded_servers`; their last tools stay listed up to `MCP_GW_TOOL_STALE_MAX_AGE_S` |
| `tools/call` | Routed by tool name, original name restored | no | Unknown name with several servers and no hint → `-32602` |
| `resources/*`, `prompts/*` | Passthrough | list methods | No aggregation: several servers need `X-MCP-Server` / `params.server` |
| any other method | Passthrough with the same routing rules | no | Server JSON-RPC errors pass through |

### Tool names

With more than one enabled server every tool is exposed as `<server>_<tool>`, so a name does
not change when another server fails. Characters outside `[A-Za-z0-9_-]` become `_`, names are
at most 64 characters. `MCP_GW_TOOL_NAMESPACE=collision` prefixes only clashing names.

## Streamable HTTP specifics

- Requests declare `Accept: application/json, text/event-stream`; both are parsed. An SSE
  response is read until the message with the matching `id`; server notifications are skipped.
- The gateway performs `initialize` / `notifications/initialized` with a downstream server that
  requires a session and keeps sessions per (server, caller). Stateless servers get no handshake.
- `Mcp-Session-Id` given to the agent is signed and bound to the caller (and, for a passthrough
  session, to the server). A forged or foreign value, or an expired downstream session, gives
  HTTP `404` / `-32002`: the client should initialize again.
- Protocol versions `2025-03-26`, `2025-06-18`, `2025-11-25` are accepted as requested; the
  gateway answers with the latest of them otherwise.

## Error mapping (gateway → agent)

| Condition | HTTP | JSON-RPC error |
|---|---|---|
| Upstream timeout, network failure, bad response, too large response | 200 | `-32000` sanitized message |
| Circuit breaker open / bulkhead exhausted | 200 | `-32000` |
| Missing or invalid JWT | 401 | `-32001` |
| Missing scopes, failed token exchange, unknown server | 200 | `-32001` |
| Session not found or expired | 404 | `-32002` |
| Rate limit exceeded | 429 + `Retry-After` | `-32029` |
| Unknown tool / missing `params.name` | 200 | `-32602` |
| Invalid envelope, no target, batch, too deeply nested JSON | 200 | `-32600` |
| Malformed JSON | 200 | `-32700` |
| Payload over `MCP_GW_MAX_PAYLOAD_BYTES` | 413 | `-32600` |

## Known limitations

1. No JSON-RPC batch.
2. No GET stream: server→client requests and notifications are not proxied.
3. `DELETE /mcp` (session termination) is not forwarded.
4. No aggregation of `resources/*` and `prompts/*`.
5. `tools/call` is never retried.

## Verifying the contract locally

```bash
pytest tests/test_contract_mcp.py tests/test_sse_parser.py -v

# branch coverage of the routing + protocol-parsing modules
pytest --cov=api --cov=models \
       --cov=services.downstream_client --cov=core.sse \
       --cov-report=term-missing
```
