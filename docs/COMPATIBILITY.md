# COMPATIBILITY — mcp-gateway ↔ mcp-server

Contract compatibility matrix for the Streamable HTTP transport of
[`mvtataurov-tech/mcp-server`](https://github.com/mvtataurov-tech/mcp-server)
(FastMCP `create_streamable_http_app`, path `/mcp`, stateless mode).
Verified by `tests/test_contract_mcp.py` + `tests/mock_mcp_server.py`
(mock mirrors the real wire format; ASGI-level dialogue, no sockets).

## Supported MCP methods

| Method | Gateway behaviour | Retry | Notes |
|---|---|---|---|
| `initialize` | Passthrough to target server | no | Single enabled server is auto-targeted; multi-server requires `X-MCP-Server` / `params.server` |
| `notifications/*` (inbound) | Rejected with `-32600` | — | No GET stream → notifications arrive only inside responses today |
| `ping` | Passthrough | yes | Idempotent |
| `tools/list` | **Fan-out aggregation** across all enabled servers | yes | Merged tool list; collisions namespaced `<server>_<tool>`; degraded servers under `_gateway_meta.degraded_servers` |
| `tools/call` | Routed via namespace map → original name restored in `params.name` | no (single-shot) | Unknown name falls back to header/`params.server` routing |
| `resources/list`, `prompts/list` | Passthrough | yes | Idempotent allowlist; no aggregation yet |
| any other method | Passthrough with the same routing rules | no | Server-side JSON-RPC errors pass through verbatim |

## Streamable HTTP specifics

- **Accept negotiation**: every downstream request declares
  `Accept: application/json, text/event-stream`; both response media types are
  parsed. SSE frames (`event: message` + `data: {...}` + blank line) are
  consumed by the incremental parser in `core/sse.py`; multi-line `data`,
  comments/keep-alives and non-JSON payloads are handled.
- **SSE disconnect**: an interrupted stream is not fatal — complete frames
  received before the break are used; a stream that never delivered a response
  message fails with `-32000` ("incomplete SSE response"). In fan-out
  aggregation such a server degrades gracefully like any other failure.
- **Session id**: captured per server from `Mcp-Session-Id` *or*
  `X-MCP-Session-Id` response headers and echoed back on subsequent requests
  under **both** names (spec + gateway convention). Sessions are per-server;
  the target runs stateless, so this is best-effort affinity.
- **Protocol version**: `2025-03-26` passes through untouched (`initialize`).
- **Response id matching**: SSE messages are matched by JSON-RPC `id`; if no
  match, the first message carrying `result`/`error` is used; notifications
  are skipped.

## Error mapping (gateway → agent)

| Condition | HTTP | JSON-RPC error |
|---|---|---|
| Upstream timeout / network failure | 200 | `-32000` "timed out" / "unreachable" |
| Circuit breaker OPEN | 200 | `-32000` "temporarily unavailable" (no network I/O) |
| Bulkhead exhausted | 200 | `-32000` "at capacity" |
| Incomplete SSE response / non-JSON body / HTTP ≥400 | 200 | `-32000` sanitized message |
| Unknown target server | 200 | `-32001` |
| Invalid envelope / no target / batch | 200 | `-32600` |
| Malformed JSON body | 200 | `-32700` |
| Oversized payload (> `MCP_GW_MAX_PAYLOAD_BYTES`) | 413 | `-32600` |

## Known limitations

1. **No JSON-RPC batch** — batches are rejected with `-32600` (planned).
2. **No GET stream** — server→client notifications/SSE subscriptions on a
   standalone GET channel are not proxied; only POST responses are parsed.
3. **No session termination** (`DELETE /mcp`) is forwarded.
4. **One response per request** — a downstream SSE stream carrying multiple
   JSON-RPC messages resolves to the first matching response message.
5. **`tools/list` is gateway-aggregated** — agents see merged (possibly
   namespaced) tools, not each server's raw list; `_gateway_meta` is a
   gateway extension inside `result`.
6. **Retry only for idempotent methods** and transient errors
   (timeouts, 502/503/504); `tools/call` is single-shot by design.
7. **Payload cap 1 MiB** on inbound requests (DoS guard).

## Verifying the contract locally

```bash
pytest tests/test_contract_mcp.py tests/test_sse_parser.py -v

# branch coverage of the routing + protocol-parsing modules
pytest --cov=api --cov=models \
       --cov=services.downstream_client --cov=core.sse \
       --cov-report=term-missing
```
