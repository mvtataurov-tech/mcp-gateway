# Конфигурация

Все настройки шлюза — переменные окружения с префиксом **`MCP_GW_`** (pydantic-settings,
`.env` поддерживается). Источник истины по умолчанию — [`.env.example`](https://github.com/mvtataurov-tech/mcp-gateway/blob/main/.env.example).

## Переменные окружения

### Приложение

| Переменная | Поле Settings | Default | Описание |
|------------|---------------|---------|----------|
| `MCP_GW_APP_NAME` | `app_name` | `mcp-gateway` | Имя приложения (OTel service.name). |
| `MCP_GW_DEBUG` | `debug` | `false` | Debug-режим. |
| `MCP_GW_LOG_LEVEL` | `log_level` | `INFO` | `DEBUG \| INFO \| WARNING \| ERROR`. |

### Downstream HTTP

| Переменная | Default | Описание |
|------------|---------|----------|
| `MCP_GW_DOWNSTREAM_CONNECT_TIMEOUT_S` | `2.0` | Hard timeout соединения с MCP-сервером. |
| `MCP_GW_DOWNSTREAM_READ_TIMEOUT_S` | `10.0` | Hard timeout чтения ответа. |
| `MCP_GW_DOWNSTREAM_POOL_MAX_CONNECTIONS` | `100` | Максимум соединений в общем пуле. |
| `MCP_GW_DOWNSTREAM_POOL_MAX_KEEPALIVE` | `20` | Соединений в keep-alive. |

### Устойчивость

| Переменная | Default | Описание |
|------------|---------|----------|
| `MCP_GW_DOWNSTREAM_MAX_CONCURRENCY_PER_SERVER` | `32` | Bulkhead: максимум in-flight запросов на сервер; излишек сбрасывается локально. |
| `MCP_GW_RETRY_MAX_ATTEMPTS` | `3` | Всего попыток (включая первую); только идемпотентные методы. |
| `MCP_GW_RETRY_BASE_DELAY_S` | `0.25` | Базовая задержка exponential backoff. |
| `MCP_GW_RETRY_MAX_DELAY_S` | `2.0` | Потолок задержки (full jitter). |
| `MCP_GW_CIRCUIT_FAILURE_THRESHOLD` | `5` | Отказов до открытия circuit breaker'а (per server). |
| `MCP_GW_CIRCUIT_RECOVERY_TIMEOUT_S` | `30.0` | Окно до полуоткрытия breaker'а. |
| `MCP_GW_MAX_PAYLOAD_BYTES` | `1048576` | Максимум тела JSON-RPC запроса (DoS guard, 413). |

### Auth (OAuth 2.1 resource server)

| Переменная | Default | Описание |
|------------|---------|----------|
| `MCP_GW_AUTH_ENABLED` | `true` | Включить JWT-auth middleware. |
| `MCP_GW_JWT_ISSUER` | `""` | Ожидаемый claim `iss` (пусто — проверка отключена). |
| `MCP_GW_JWT_AUDIENCE` | `mcp-gateway` | Ожидаемый claim `aud`. |
| `MCP_GW_JWKS_URL` | `""` | JWKS-эндпоинт IdP. |
| `MCP_GW_JWKS_CACHE_TTL_S` | `300` | TTL кэша JWKS. |
| `MCP_GW_JWT_ALGORITHMS` | `["RS256"]` | Допустимые алгоритмы подписи (JSON-список). |

### Token exchange (RFC 8693)

| Переменная | Default | Описание |
|------------|---------|----------|
| `MCP_GW_TOKEN_EXCHANGE_ENABLED` | `true` | Включить обмен токенов. |
| `MCP_GW_IDP_TOKEN_URL` | `""` | Token endpoint IdP (пусто — сервис отключён). |
| `MCP_GW_TE_CLIENT_ID` | `""` | client_id шлюза у IdP. |
| `MCP_GW_TE_CLIENT_SECRET` | — | Client secret: **только env / K8s Secret**, не логируется. |
| `MCP_GW_TE_CACHE_TTL_S` | `60` | TTL кэша обменных токенов (потолок: expires_in − 30s skew). |
| `MCP_GW_TE_TIMEOUT_S` | `5.0` | HTTP-таймаут к token endpoint. |

### Readiness и реестр серверов

| Переменная | Default | Описание |
|------------|---------|----------|
| `MCP_GW_READINESS_PROBE_TTL_S` | `5` | TTL кэша downstream-пробы `/readyz`. |
| `MCP_GW_MCP_SERVERS` | `[]` | JSON-список серверов (см. ниже). |

#### Поля элемента `MCP_GW_MCP_SERVERS`

```json
[{"name": "billing", "url": "http://billing-mcp:8080/mcp",
  "audience": "api://billing",
  "scopes_read": ["billing.read"], "scopes_write": ["billing.write"]}]
```

| Поле | Тип | Описание |
|------|-----|----------|
| `name` | str | Логическое имя: маршрутизация, логи, метрики. |
| `url` | URL | Streamable HTTP эндпоинт MCP-сервера (обычно `/mcp`). |
| `headers` | map | Статические заголовки, форвардимые апстриму. |
| `enabled` | bool | Флаг включения (default `true`). |
| `audience` | str | Audience обменного токена; **пусто — exchange для сервера отключён**. |
| `scopes_read` / `scopes_write` | list | Scopes обмена: GET/HEAD-эквивалент → read, остальное → write. Зеркалят `services.yaml` mcp-server. |

## services.yaml (per-service политики)

Человекочитаемое представление политик (ConfigMap шлюза / `MCP_SERVICES_CONFIG_PATH`
mcp-server). Секретов не содержит по определению:

| Поле | Описание |
|------|----------|
| `name` | Имя сервиса. |
| `base_url` / `url` | Базовый URL внутреннего сервиса / MCP-сервера. |
| `audience` | Audience обменного токена (`api://<service>`). |
| `spec_path` / `spec_url` | Пinned OpenAPI-спека (файл в образе) или URL. |
| `scopes_read` / `scopes_write` | Scopes по типу операции. |
| `api_version` | Скрытый заголовок `X-API-Version`. |
| `timeout`, `max_retries` | Таймаут и ретраи вызова сервиса (mcp-server). |
| `rate_limit_per_minute` | Override rate limiter'а mcp-server. |
| `cb_failure_threshold`, `cb_recovery_seconds` | Circuit breaker mcp-server'а. |
| `expose_destructive` | Публиковать ли DELETE как tool (default `false`). |

## Helm values → окружение

| Values | Env |
|--------|-----|
| `config.logLevel` | `MCP_GW_LOG_LEVEL` |
| `config.downstream*` / `retry*` / `circuit*` / `maxPayloadBytes` | соответствующие `MCP_GW_DOWNSTREAM_*`, `MCP_GW_RETRY_*`, `MCP_GW_CIRCUIT_*`, `MCP_GW_MAX_PAYLOAD_BYTES` |
| `config.auth.*` | `MCP_GW_AUTH_ENABLED`, `MCP_GW_JWT_ISSUER`, `MCP_GW_JWT_AUDIENCE`, `MCP_GW_JWKS_URL`, `MCP_GW_JWKS_CACHE_TTL_S` |
| `config.tokenExchange.*` | `MCP_GW_TOKEN_EXCHANGE_ENABLED`, `MCP_GW_IDP_TOKEN_URL`, `MCP_GW_TE_CLIENT_ID`, `MCP_GW_TE_CACHE_TTL_S`, `MCP_GW_TE_TIMEOUT_S` |
| `secret.teClientSecret` / `secret.existingSecret` | `MCP_GW_TE_CLIENT_SECRET` (secretKeyRef) |
| `config.mcpServers` | `MCP_GW_MCP_SERVERS` + ConfigMap `services.yaml` |

### Secret в продакшене

```bash
# вариант 1: чарт создаёт Secret из values
helm install ... --set secret.teClientSecret="$SECRET"
# вариант 2 (предпочтительно): внешний Secret
kubectl create secret generic mcp-gateway-secrets \
  --from-literal=te-client-secret="$SECRET"
helm install ... --set secret.create=false --set secret.existingSecret=mcp-gateway-secrets
```
