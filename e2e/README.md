# E2E-тест mcp-gateway (среда, имитирующая K8s)

Docker Compose-стенд, поднимающий полный production-топологию в миниатюре:

```
┌────────────┐  Bearer JWT   ┌─────────────┐  JSON-RPC /mcp  ┌─────────────┐
│  ИИ-агент  │ ────────────▶ │ mcp-gateway │ ──────────────▶ │ mcp-server  │
│(e2e_test.py)│              │    :8080    │                 │    :8080    │
└─────┬──────┘               └──────┬──────┘                 └──────┬──────┘
      │ client_credentials          │ RFC 8693 exchange             │ invoke_operation
      ▼                             ▼                               ▼
┌──────────────┐            ┌──────────────┐               ┌──────────────┐
│   mock-idp   │◀───────────│   mock-idp   │               │ demo-backend │
│ JWKS + token │            │ /oauth2/token│               │  (test OpenAPI
│  endpoint    │            │ + журнал     │               │   spec)      │
│    :8080     │            │  exchanges   │               │    :8080     │
└──────────────┘            └──────────────┘               └──────────────┘
```

## Компоненты

| Сервис        | Роль                                                                 |
|---------------|----------------------------------------------------------------------|
| `mock-idp`    | Mock IdP: генерирует RSA-ключ, отдаёт JWKS, выдаёт JWT агента (client_credentials) и обменные токены (RFC 8693), ведёт журнал обменов для проверок. |
| `demo-backend`| Внутренний REST-сервис (`GET /pets`, `GET /pets/{id}`) — цель вызовов из OpenAPI-спеки. |
| `mcp-server`  | Инстанс `mvtataurov-tech/mcp-server` в legacy single-spec режиме: спека `e2e/specs/demo.openapi.yaml`, meta-tools `search_operations` / `describe_operation` / `invoke_operation`. Auth выключен (проверяем шлюз, не сервер). |
| `mcp-gateway` | Собирается из корня репозитория. Auth включён (JWKS → mock-idp), token exchange включён (`api://demo`, scopes `demo.read`/`demo.write`). |

## Запуск

```bash
# из каталога e2e/ (нужны docker + docker compose + python3 на хосте)
./run_e2e.sh
```

Если репозиторий `mcp-server` лежит не соседней директорией:

```bash
MCP_SERVER_CONTEXT=/path/to/mcp-server ./run_e2e.sh
# или использовать готовые образы вместо сборки:
MCP_GATEWAY_IMAGE=ghcr.io/mvtataurov-tech/mcp-gateway:v0.1.0 \
MCP_SERVER_IMAGE=ghcr.io/mvtataurov-tech/mcp-server:v0.1.0 ./run_e2e.sh
```

Отладка после прогона (стенд не гасится): `KEEP_RUNNING=1 ./run_e2e.sh`, затем
`docker compose -f docker-compose.e2e.yml logs -f` и `docker compose ... down`.

## Что проверяет e2e_test.py

1. **Health-gates**: JWKS mock-idp, `/health` mcp-server, `/readyz` gateway = 200.
2. **Токен агента**: `client_credentials` у mock-idp (scope `demo.read demo.write`).
3. **tools/list** через шлюз: агрегация вернула инструменты, среди них meta-tools
   (`invoke_operation`, `search_operations`, `describe_operation`).
4. **search_operations**: находит `getPet` в тестовой спеке.
5. **invoke_operation** (`getPet`, `pet_id=1`): `status_code == 200` — сквозной вызов
   gateway → mcp-server → demo-backend.
6. **Token exchange состоялся**: журнал mock-idp содержит обмен с `audience=api://demo`
   и `subject_sha256` = SHA-256 JWT агента (доказательство, что subject_token —
   именно токен агента, а не что-то другое).
7. **Негатив**: `tools/list` без Bearer-токена → HTTP 401.

## Ручные проверки стенда

```bash
curl -s localhost:8081/.well-known/jwks.json | jq .   # JWKS mock-idp
curl -s localhost:8081/test/exchanges | jq .          # журнал обменов токенов
curl -s localhost:8082/health                         # mcp-server
curl -s localhost:8080/readyz | jq .                  # gateway readiness
TOKEN=$(curl -s -X POST localhost:8081/oauth2/token \
  -d grant_type=client_credentials -d client_id=e2e-client \
  -d client_secret=e2e-secret -d 'scope=demo.read demo.write' | jq -r .access_token)
curl -s localhost:8080/mcp -H "Authorization: Bearer $TOKEN" \
  -H 'content-type: application/json' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}' | jq .
```
