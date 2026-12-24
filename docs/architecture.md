# Архитектура

## Схема взаимодействия компонентов

```
                        ┌──────────────────────────── IdP (OAuth 2.1) ─────────┐
                        │   /.well-known/jwks.json      /oauth2/token          │
                        └───────────▲───────────────────────────▲──────────────┘
                          JWKS cache│            RFC 8693       │ exchange
                          (TTL 300s)│         subject_token     │ (audience+scopes)
                                    │                           │
┌────────────┐  Bearer JWT   ┌──────┴───────────────────────────┴──────┐
│  ИИ-агент  │ ────────────▶ │              mcp-gateway :8080          │
│ (LLM/agent)│ ◀──────────── │  POST /mcp · JSON-RPC 2.0               │
└────────────┘  tools+result │  middleware: metrics → trace → auth     │
                             │              → payload guard            │
                             └───┬──────────────────┬──────────────────┘
                     tools/list  │ fan-out          │ tools/call route
                   (агрегация)   ▼                  ▼ (Bearer = обменный токен)
                        ┌────────────────┐  ┌────────────────┐
                        │ mcp-server (A) │  │ mcp-server (B) │   OpenAPI → MCP tools
                        │  /mcp :8080    │  │  /mcp :8080    │   + meta-tools
                        └───────┬────────┘  └───────┬────────┘
                                ▼                   ▼
                          internal REST A      internal REST B
```

## Компоненты

### mcp-gateway (этот репозиторий)

FastAPI-приложение, единственная точка входа агентов:

- **`api/mcp_router.py`** — `POST /mcp`: разбор JSON-RPC 2.0, ветка `tools/list`
  (агрегация), ветка `tools/call` (маршрутизация + token exchange + форвард).
- **`services/aggregator.py`** — fan-out `tools/list` по реестру; строит namespace-карту
  «имя инструмента → сервер» для маршрутизации вызовов.
- **`services/registry.py`** — реестр серверов из `MCP_GW_MCP_SERVERS` (name, url,
  audience, scopes_read/scopes_write, enabled).
- **`services/downstream_client.py`** — httpx-пул, bulkhead per-server, retry
  (idempotent-only), circuit breaker.
- **`services/token_exchange.py`** — RFC 8693: pre-check scope'ов агента до похода к IdP,
  обмен, in-process кэш обменных токенов (TTL ≤ expires_in − skew).
- **`core/auth.py`** — JWKS-кэш + auth-middleware (iss/aud/exp, RS256).
- **`main.py`** — фабрика приложения, middleware-стек, `/healthz`, `/readyz`, `/metrics`.

### mcp-server (mvtataurov-tech/mcp-server)

MCP-сервер: динамические инструменты из OpenAPI-спеков внутренних сервисов
(FastMCP `from_openapi`). Два режима: per-service политики (`services.yaml`) и legacy
single-spec. Всегда отдаёт meta-tools `search_operations` / `describe_operation` /
`invoke_operation`, через которые агент видит «длинный хвост» эндпоинтов, не раздувая
список прямых инструментов.

### IdP

OAuth 2.1 authorization server: выдаёт JWT агентам (client credentials / agent flow),
отдаёт JWKS для валидации и endpoint token exchange для шлюза.

## Жизненный цикл запроса

### `tools/list`

1. Middleware-стек (снаружи внутрь): metrics → trace/span → JWT auth → payload guard.
2. Роутер отдаёт запрос `ToolsAggregator.aggregate()` — параллельный `tools/list` во все
   включённые серверы.
3. Успешные серверы contribute инструментами; упавшие попадают в `_gateway_meta.degraded_servers`
   (graceful degradation, а не 500).

### `tools/call`

1. Маршрутизация: namespace-карта агрегации → иначе `X-MCP-Server` header → иначе
   `params.server` → иначе единственный включённый сервер.
2. **Token exchange** (если у сервера задан `audience`):
   - pre-check: scope'ы агента (`scope`/`scp` claim) ⊇ требуемые — иначе `-32001` до IdP;
   - policy scopes: GET/HEAD-эквивалент → `scopes_read`, остальное → `scopes_write`;
   - обмен у IdP, кэш результата; ошибка обмена → строгий `-32001 Unauthorized`
     (детали — только в логах).
3. Форвард JSON-RPC на целевой сервер с `Authorization: Bearer <обменный токен>`
   (retry только для идемпотентных методов; routing-hint `params.server` не утекает наружу).
4. Ответ нормализуется в JSON-RPC envelope; upstream-ошибки маппятся в `-32000`
   с санитизированным сообщением.

## Устойчивость и наблюдаемость

| Механизм | Настройка | Назначение |
|----------|-----------|------------|
| Retry (jitter) | `MCP_GW_RETRY_*` | Идемпотентные методы при транзиентных сбоях |
| Bulkhead | `..._MAX_CONCURRENCY_PER_SERVER` | Изоляция: один медленный сервер не съедает пул |
| Circuit breaker | `..._CIRCUIT_*` | Per-server размыкание цепи, авто-recovery |
| Payload guard | `MCP_GW_MAX_PAYLOAD_BYTES` | DoS-защита (413 до буферизации тела) |
| Metrics | `/metrics` | Счётчики/гистограммы по path+status, включая 401/413 |
| Tracing | OTel + `X-Trace-ID` | Сквозной trace_id в логах и ответах |
