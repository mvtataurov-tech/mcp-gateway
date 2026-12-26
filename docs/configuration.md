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
| `MCP_GW_DOWNSTREAM_TOOL_TIMEOUT_S` | `35.0` | Таймаут чтения для `tools/call`; должен быть выше таймаута самого MCP-сервера. Общий срок вызова инструмента — не меньше этого значения плюс таймаут соединения. |
| `MCP_GW_DOWNSTREAM_POOL_MAX_CONNECTIONS` | `100` | Максимум соединений в общем пуле. |
| `MCP_GW_DOWNSTREAM_POOL_MAX_KEEPALIVE` | `20` | Соединений в keep-alive. |

### Устойчивость

| Переменная | Default | Описание |
|------------|---------|----------|
| `MCP_GW_DOWNSTREAM_MAX_CONCURRENCY_PER_SERVER` | `32` | Bulkhead: максимум in-flight запросов на сервер; излишек сбрасывается локально. |
| `MCP_GW_DOWNSTREAM_MAX_CONCURRENCY_PER_USER` | `8` | Максимум in-flight запросов одного пользователя (`iss`+`sub`) к серверу, на процесс: при N подах фактический лимит до N раз выше. `0` — без лимита; без авторизации не действует. |
| `MCP_GW_DOWNSTREAM_POOL_MAX_CONNECTIONS` | `100` | Соединений к downstream на под, на все серверы вместе. |
| `MCP_GW_DOWNSTREAM_POOL_MAX_KEEPALIVE` | `20` | Простаивающих keep-alive соединений. |
| `MCP_GW_RETRY_MAX_ATTEMPTS` | `3` | Всего попыток (включая первую); только идемпотентные методы. |
| `MCP_GW_RETRY_BASE_DELAY_S` | `0.25` | Базовая задержка exponential backoff. |
| `MCP_GW_RETRY_MAX_DELAY_S` | `2.0` | Потолок задержки (full jitter). |
| `MCP_GW_CIRCUIT_FAILURE_THRESHOLD` | `5` | Отказов до открытия circuit breaker'а (per server). |
| `MCP_GW_CIRCUIT_RECOVERY_TIMEOUT_S` | `30.0` | Окно до полуоткрытия breaker'а. |
| `MCP_GW_MAX_PAYLOAD_BYTES` | `1048576` | Максимум тела JSON-RPC запроса (DoS guard, 413). |
| `MCP_GW_DOWNSTREAM_TOTAL_TIMEOUT_S` | `30` | Общий срок одного вызова сервера вместе с повторами. |
| `MCP_GW_DOWNSTREAM_MAX_RESPONSE_BYTES` | `10485760` | Максимум ответа сервера (JSON или SSE). |

### Сессии и rate limit

| Переменная | Default | Описание |
|------------|---------|----------|
| `MCP_GW_SESSION_SECRET` | `""` | Ключ подписи `Mcp-Session-Id`, общий для всех подов. Пусто — производный от client secret, иначе случайный. |
| `MCP_GW_RATE_LIMIT_REQUESTS` | `0` | Запросов за окно на (пользователь, сервер); 0 — выключено. |
| `MCP_GW_RATE_LIMIT_WINDOW_S` | `60` | Длина окна. |

### Auth (OAuth 2.1 resource server)

| Переменная | Default | Описание |
|------------|---------|----------|
| `MCP_GW_AUTH_ENABLED` | `true` | Включить JWT-auth middleware. |
| `MCP_GW_JWT_ISSUER` | `""` | Ожидаемый claim `iss`; обязателен при включённом auth. |
| `MCP_GW_JWT_AUDIENCE` | `mcp-gateway` | Ожидаемый claim `aud`. |
| `MCP_GW_JWKS_URL` | `""` | JWKS-эндпоинт IdP. |
| `MCP_GW_JWKS_CACHE_TTL_S` | `300` | TTL кэша JWKS. |
| `MCP_GW_JWT_ALGORITHMS` | `["RS256"]` | Допустимые алгоритмы подписи (только асимметричные). |
| `MCP_GW_JWKS_MIN_REFRESH_INTERVAL_S` | `30` | Пауза между внеочередными загрузками JWKS. |
| `MCP_GW_JWKS_MAX_STALE_S` | `3600` | Сколько старые ключи действуют при недоступном IdP. |

### Token exchange (RFC 8693)

| Переменная | Default | Описание |
|------------|---------|----------|
| `MCP_GW_TOKEN_EXCHANGE_ENABLED` | `true` | Включить обмен токенов. |
| `MCP_GW_IDP_TOKEN_URL` | `""` | Token endpoint IdP (пусто — сервис отключён). |
| `MCP_GW_TE_CLIENT_ID` | `""` | client_id шлюза у IdP. |
| `MCP_GW_TE_CLIENT_SECRET` | — | Client secret: **только env / K8s Secret**, не логируется. |
| `MCP_GW_TE_CACHE_TTL_S` | `60` | TTL кэша обменных токенов (потолок: expires_in − 30s skew). |
| `MCP_GW_TE_TIMEOUT_S` | `5.0` | HTTP-таймаут к token endpoint. |
| `MCP_GW_TE_CACHE_MAX_ENTRIES` | `10000` | Размер LRU-кэша обменных токенов. |

### Readiness и реестр серверов

| Переменная | Default | Описание |
|------------|---------|----------|
| `MCP_GW_READINESS_PROBE_TTL_S` | `5` | TTL кэша downstream-пробы `/readyz`. |
| `MCP_GW_READINESS_WAIT_S` | `0.4` | Сколько `/readyz` ждёт идущую пробу. |
| `MCP_GW_TOOL_CACHE_ENABLED` | `true` | Кэшировать `tools/list`. |
| `MCP_GW_TOOL_CACHE_TTL_S` | `300` | TTL локального кэша. |
| `MCP_GW_TOOL_CACHE_REFRESH_INTERVAL_S` | `60` | Период фонового обновления; пока какой-то сервер не отвечает — каждые 5 с. |
| `MCP_GW_TOOL_CACHE_TTL` | `300` | TTL общего кэша в Redis. |
| `MCP_GW_TOOL_NAMESPACE` | `always` | `always` — `<server>_<tool>` при нескольких серверах; `collision` — только при совпадении имён. |
| `MCP_GW_TOOL_STALE_MAX_AGE_S` | `900` | Сколько остаются в списке инструменты отказавшего сервера. |
| `MCP_GW_ADMIN_TOKEN` | `""` | `X-Admin-Token`; пусто — админ-эндпоинт отключён. |

### State store

| Переменная | Default | Описание |
|------------|---------|----------|
| `MCP_GW_STATE_STORE_MODE` | `memory` | `memory` или `redis`. |
| `MCP_GW_REDIS_URL` | — | Обязателен в redis-режиме. |
| `MCP_GW_REDIS_PASSWORD` | `""` | Пароль Redis. |
| `MCP_GW_REDIS_SOCKET_TIMEOUT_S` / `_CONNECT_TIMEOUT_S` | `2.0` | Таймауты Redis. |
| `MCP_GW_REDIS_HEALTH_CHECK_INTERVAL_S` | `15` | Проверка соединения. |
| `MCP_GW_REDIS_KEY_PREFIX` | `mcp-gw:` | Префикс ключей. |
| `MCP_GW_REDIS_LOCK_TTL` | `30` | TTL блокировок по умолчанию. |
| `MCP_GW_LEADER_ELECTION_ENABLED` | `true` | Только лидер опрашивает серверы. |
| `MCP_GW_POD_ID` | hostname+uuid | Идентификатор пода. |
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
| `trust_read_only_hints` | bool | `true` — инструментам с аннотацией `readOnlyHint` хватает `scopes_read`. По умолчанию `false`: любой `tools/call` требует `scopes_write`. Включайте только для серверов, которым доверяете. |
| `scopes_read` / `scopes_write` | list | Scopes обмена: GET/HEAD-эквивалент → read, остальное → write. Зеркалят `services.yaml` mcp-server. |

## services.yaml

Шлюз этот файл не читает: политики задаются в `MCP_GW_MCP_SERVERS`. `services.yaml`
относится к [mcp-server](https://github.com/mvtataurov-tech/mcp-server); `audience` и scopes
в нём должны совпадать с реестром шлюза.

## Helm values → окружение

| Values | Env |
|--------|-----|
| `config.logLevel` | `MCP_GW_LOG_LEVEL` |
| `config.downstream*` / `retry*` / `circuit*` / `maxPayloadBytes` | соответствующие `MCP_GW_DOWNSTREAM_*`, `MCP_GW_RETRY_*`, `MCP_GW_CIRCUIT_*`, `MCP_GW_MAX_PAYLOAD_BYTES` |
| `config.auth.*` | `MCP_GW_AUTH_ENABLED`, `MCP_GW_JWT_ISSUER`, `MCP_GW_JWT_AUDIENCE`, `MCP_GW_JWKS_URL`, `MCP_GW_JWKS_CACHE_TTL_S` |
| `config.tokenExchange.*` | `MCP_GW_TOKEN_EXCHANGE_ENABLED`, `MCP_GW_IDP_TOKEN_URL`, `MCP_GW_TE_CLIENT_ID`, `MCP_GW_TE_CACHE_TTL_S`, `MCP_GW_TE_TIMEOUT_S` |
| `config.toolNamespace`, `config.rateLimit.*` | `MCP_GW_TOOL_NAMESPACE`, `MCP_GW_RATE_LIMIT_*` |
| `stateStore.mode`, `redis.*`, `leaderElection.enabled` | `MCP_GW_STATE_STORE_MODE`, `MCP_GW_REDIS_URL`, `MCP_GW_LEADER_ELECTION_ENABLED` |
| `secret.*` / `secret.existingSecret` | `MCP_GW_TE_CLIENT_SECRET`, `MCP_GW_ADMIN_TOKEN`, `MCP_GW_SESSION_SECRET`, `MCP_GW_REDIS_PASSWORD` |
| `config.mcpServers` | `MCP_GW_MCP_SERVERS` |

### Secret в продакшене

```bash
# вариант 1: чарт создаёт Secret из values
helm install ... --set secret.teClientSecret="$SECRET"
# вариант 2 (предпочтительно): внешний Secret
kubectl create secret generic mcp-gateway-secrets \
  --from-literal=te-client-secret="$SECRET"
helm install ... --set secret.create=false --set secret.existingSecret=mcp-gateway-secrets
```

## Работа с mcp-server

- **Audience.** `audience` сервера обязан отличаться от `MCP_GW_JWT_AUDIENCE`, иначе токен агента
  подходит и самому серверу в обход шлюза; при включённом auth шлюз с таким значением не стартует.
- **Чтение.** Включите `trust_read_only_hints`, чтобы GET-инструментам хватало `scopes_read`.
  `invoke_operation` всегда требует `scopes_write`: метод операции шлюзу неизвестен.
- **Служебные инструменты** с тегом `gateway-internal` в `tools/list` не попадают.
- **Долгие вызовы.** Таймаут чтения `tools/call` открывает защиту только для этого инструмента
  (для `invoke_operation` — для операции). Ошибки соединения и `5xx` учитываются для сервера.
  Таймаут не отменяет операцию на стороне сервера: перед повтором проверьте результат.
- **Загрузка файлов.** `/upload` сервера шлюз не проксирует.

## Отказы при перегрузке и логи

- При исчерпании лимита шлюз отвечает HTTP 200 с ошибкой JSON-RPC `-32000`, заголовком `Retry-After: 1` и `error.data = {"retryable": true, "retry_after_s": 1}`. Статус 200 сохранён намеренно: MCP-клиенты считают 4xx/5xx обрывом транспорта.
- Отказы считает метрика `mcp_gateway_overload_rejections_total{server, reason}` (`reason`: `server_limit`, `user_limit`); в лог они пишутся только на уровне `DEBUG`.
- В образе access-лог uvicorn выключен (`--no-access-log`): запросы учитываются метриками, а пересланные вызовы — событием `mcp.forwarded`.
