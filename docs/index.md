# mcp-gateway

**MCP-шлюз для ИИ-агентов**: единая точка входа `POST /mcp` (JSON-RPC 2.0, Streamable HTTP),
которая агрегирует инструменты со всех downstream MCP-серверов, маршрутизирует вызовы,
валидирует JWT агента (OAuth 2.1 resource server) и обменивает токен агента на
service-scoped токен каждого бэкенда (RFC 8693 token exchange).

## Возможности

- **Агрегация `tools/list`** — fan-out по всем включённым серверам с graceful degradation:
  упавший сервер не ломает список, а помечается в `_gateway_meta.degraded_servers`.
- **Маршрутизация `tools/call`** — по namespace-карте агрегации; fallback: заголовок
  `X-MCP-Server` или `params.server`.
- **Защита** — scopes на каждый сервер, подписанные `Mcp-Session-Id`, опциональный rate limit.
- **Auth (OAuth 2.1)** — JWKS-валидация JWT агента (iss/aud/exp, RS256), кэш JWKS с TTL.
- **Token exchange (RFC 8693)** — до каждого вызова шлюз обменивает токен агента на токен
  целевого сервиса (`audience` + scopes по типу операции: read/write).
- **Устойчивость** — retry с jitter (только идемпотентные методы), bulkhead per-server,
  circuit breaker, hard timeouts.
- **Наблюдаемость** — Prometheus `/metrics`, OTel-треacing, structlog со `trace_id`
  (заголовок `X-Trace-ID` эхоится в ответ).

## Быстрый старт

### Локально (uvicorn)

```bash
cp .env.example .env   # заполните JWKS_URL / MCP_SERVERS
docker build -t mcp-gateway:local .
docker run --rm -p 8080:8080 --env-file .env mcp-gateway:local
# или без Docker:
uvicorn main:app --host 0.0.0.0 --port 8080
```

### Kubernetes (Helm)

```bash
helm install mcp-gateway ./helm/mcp-gateway \
  --namespace mcp-system --create-namespace \
  --set config.auth.issuer=https://idp.internal \
  --set config.auth.jwksUrl=https://idp.internal/.well-known/jwks.json \
  --set 'networkPolicy.egressIdpCidrs={10.20.0.0/16}' \
  --set config.tokenExchange.idpTokenUrl=https://idp.internal/oauth2/token \
  --set secret.existingSecret=mcp-gateway-secrets
```

Чарт рендерит Deployment с probes и resources, NetworkPolicy, PDB и HPA (CPU+memory, с behavior-политиками).

### Проверка работоспособности

```bash
curl -s localhost:8080/readyz | jq .          # readiness: JWKS + достижимость серверов
curl -s localhost:8080/mcp \
  -H "Authorization: Bearer $AGENT_JWT" \
  -H 'content-type: application/json' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}' | jq '.result.tools[].name'
```

## E2E-тест (среда, имитирующая K8s)

Полный стенд в Docker Compose — Mock IdP + mcp-server + gateway:

```bash
cd e2e && ./run_e2e.sh
```

Скрипт поднимает стенд и эмулирует ИИ-агента: получает токен у Mock IdP, запрашивает
`tools/list`, вызывает `invoke_operation`, проверяет по журналу Mock IdP, что токен
был обменен (RFC 8693), и получает успешный ответ. Подробности — [e2e/README.md](https://github.com/mvtataurov-tech/mcp-gateway/blob/main/e2e/README.md).

## Документация

| Страница | О чём |
|----------|-------|
| [Архитектура](architecture.md) | Компоненты, схема взаимодействия, жизненный цикл запроса |
| [Конфигурация](configuration.md) | Все переменные `MCP_GW_*`, поля `services.yaml`, Helm values |
| [Расчёт под нагрузку](SIZING.md) | Число подов, лимиты, кэш токенов, нагрузка на IdP |
| [Troubleshooting](troubleshooting.md) | Чек-лист частых проблем |
| [Security](SECURITY.md) / [Compatibility](COMPATIBILITY.md) | Модель безопасности и совместимость |
