# mcp-gateway

MCP-сервер для интеграции внутренних микросервисов компании с LLM-агентами.

- Читает OpenAPI-спеки внутренних сервисов и динамически создаёт MCP-инструменты
  через **`FastMCP.from_openapi`** (парсинг спеки, резолв `$ref` и генерацию схем
  делает fastmcp — своего парсера нет).
- Прямыми инструментами становятся только эндпоинты с тегом `agent`; длинный хвост
  доступен через meta-tools (`search_operations` / `describe_operation` /
  `invoke_operation`) и курированные tools (`whoami` / `list_services`).
- **OAuth 2.1 resource server**: входящий Bearer валидируется по JWKS IdP
  (iss/aud/exp), защиту на транспортном уровне делает fastmcp (`FastMCP(auth=...)`).
- **On-behalf-of вызовы вниз**: каждый сервис получает обменный токен
  (RFC 8693) с правильной audience и read/write scopes — не общий статический.
- Per-service sub-серверы монтируются в корень через `FastMCP.mount`.
- Redis: кэш обменных токенов + distributed rate limit; memory fallback.
- Работает в Kubernetes как stateless-приложение (несколько реплик).
- Транспорт — **Streamable HTTP** (`/mcp`), не stdio.

Отчёт недели 2 (аудит FastMCP API, архитектура auth, tech debt):
[`docs/week2-report.md`](docs/week2-report.md).

## Требования

- Python 3.11+
- `uv` для управления зависимостями
- Docker (для контейнерной сборки)

## Установка и запуск

```bash
# 1. Установка зависимостей (создаст .venv, поставит проект + dev-группу)
make install

# 2. Локальный запуск (нужен источник спеки: файл или URL)
export MCP_OPENAPI_SPEC_PATH=./openapi.yaml   # или MCP_OPENAPI_SPEC_URL=...
make dev
```

### Эндпоинты

| Путь | Назначение |
| --- | --- |
| `/mcp` | Streamable HTTP транспорт MCP (stateless, Bearer-защита) |
| `GET /health` | Liveness probe |
| `GET /ready` | Readiness probe (спека загружена + Redis, если настроен) |

### Авторизация (неделя 2)

```text
Агент ──Bearer(aud=mcp-gateway)──▶ /mcp
        fastmcp: GatewayAuthProvider.verify_token (JWKS IdP, iss/aud/exp)
        tool call → get_access_token() в contextvar
downstream hook:
        RateLimiter(client_id) → scopes(read|write по методу)
        → TokenExchangeClient(subject=входящий токен, audience=<сервиса>)
        → Redis-кэш (ключ = sha256(subject)|audience|scopes)
        → Authorization: Bearer <service-token> на запрос к сервису
```

Без `MCP_OIDC_JWKS_URL` сервер стартует в dev-mode без Bearer-защиты
(предупреждение в лог). Без `MCP_TOKEN_EXCHANGE_*` вызовы сервисам идут
без Bearer (passthrough).

### Per-service политики (`services.yaml`, `MCP_SERVICES_CONFIG_PATH`)

```yaml
services:
  - name: orders
    base_url: http://orders.internal
    audience: orders-api        # aud обменного токена для сервиса
    spec_path: ./specs/orders.yaml
    scopes_read: [orders.read]
    scopes_write: [orders.write, orders.refund]
    timeout: 15.0
    max_retries: 2
    cb_failure_threshold: 5     # circuit breaker
    cb_recovery_seconds: 30.0
```

Каждый сервис — отдельный `FastMCP.from_openapi`, смонтированный в корень
через `mount("/<name>", ...)`.

### Route maps: какие эндпоинты становятся инструментами

Порядок важен — первое совпадение побеждает (семантика fastmcp):

| # | Правило | Тип |
| --- | --- | --- |
| 1 | `^/(internal\|admin\|health)/.*` | EXCLUDE |
| 2 | методы `DELETE` / `TRACE` / `OPTIONS` | EXCLUDE |
| 3 | теги `agent` | TOOL |
| 4 | `.*` (длинный хвост) | EXCLUDE → доступен через `invoke_operation` |

### Настройки (переменные окружения, префикс `MCP_`)

Полный пример — [`.env.example`](.env.example).

| Переменная | По умолчанию | Описание |
| --- | --- | --- |
| `MCP_HOST` / `MCP_PORT` | `0.0.0.0` / `8080` | uvicorn |
| `MCP_OPENAPI_SPEC_PATH` / `_URL` | — | Legacy single-spec путь |
| `MCP_REDIS_URL` | `None` | Redis: кэш токенов + rate limit |
| `MCP_LOG_LEVEL` | `INFO` | Уровень логирования |
| `MCP_MAX_RESPONSE_CHARS` | `16000` | Кап ответа шейпера |
| `MCP_DEFAULT_LIST_LIMIT` | `20` | Лимит элементов списка |
| `MCP_REQUEST_TIMEOUT` | `30.0` | Таймаут запросов к бэкендам, сек |
| `MCP_AUTH_ENABLED` | `true` | Bearer-защита /mcp |
| `MCP_OIDC_ISSUER_URL` | — | iss для проверки |
| `MCP_OIDC_JWKS_URL` | — | JWKS IdP (без неё — dev-mode) |
| `MCP_RESOURCE_AUDIENCE` | `mcp-gateway` | aud входящего токена |
| `MCP_JWT_ALGORITHM` | `RS256` | Алгоритм подписи |
| `MCP_JWKS_CACHE_TTL` | `300` | TTL кэша JWKS, сек |
| `MCP_JWT_LEEWAY` | `30` | Clock skew допуск, сек |
| `MCP_TOKEN_EXCHANGE_URL` | — | Token endpoint IdP (RFC 8693) |
| `MCP_TOKEN_EXCHANGE_CLIENT_ID` | — | Client id гейтвея у IdP |
| `MCP_TOKEN_EXCHANGE_CLIENT_SECRET` | — | **Секрет: только env/K8s Secret** |
| `MCP_TOKEN_EXCHANGE_LEEWAY` | `30` | TTL кэша = expires_in − leeway |
| `MCP_SERVICES_CONFIG_PATH` | — | YAML per-service политик |
| `MCP_RATE_LIMIT_RPM` | `120` | Запросов вниз в минуту на client_id |
| `MCP_RATE_LIMIT_WINDOW` | `60` | Окно rate limit, сек |

Если спека не загрузилась/сломана — сервер стартует только с meta-tools,
а `/ready` отдаёт `not_ready`. Сломанная спека одного сервиса пропускает
только этот сервис.

### Команды Makefile

```bash
make install       # установка зависимостей (uv sync)
make dev           # локальный запуск сервера
make test          # запуск pytest
make lint          # ruff check + ruff format --check + mypy strict
make docker-build  # сборка Docker-образа
make docker-run    # запуск контейнера на порту 8080
```

### Docker

```bash
make docker-build
docker run --rm -p 8080:8080 \
  -e MCP_OPENAPI_SPEC_URL=http://spec.internal/openapi.json \
  mcp-gateway:latest

curl http://localhost:8080/health  # {"status":"ok"}
```

## Структура проекта

```text
.
├── src/
│   └── mcp_gateway/
│       ├── __init__.py
│       ├── server.py          # корень: auth + meta/curated tools + mount, /mcp,
│       │                      # graceful shutdown (SIGTERM)
│       ├── config.py          # настройки через pydantic-settings (factory)
│       ├── spec_loader.py     # загрузка спеки из файла/URL (yaml/json)
│       ├── preprocess.py      # гигиена контекста: description/enum/x-*
│       ├── index.py           # плоский индекс эндпоинтов + поиск
│       ├── route_maps.py      # BASE_ROUTE_MAPS (общие для всех from_openapi)
│       ├── meta_tools.py      # search/describe/invoke_operation
│       ├── curated_tools.py   # whoami / list_services          [неделя 2]
│       ├── shaping.py         # шейпер ответов + форматтер ошибок
│       ├── health.py          # /health и /ready роутеры
│       ├── auth.py            # GatewayAuthProvider (JWKS, iss/aud/exp) [н.2]
│       ├── token_exchange.py  # RFC 8693 exchange + Redis/memory кэш [н.2]
│       ├── ratelimit.py       # distributed fixed-window rate limit  [н.2]
│       ├── resilience.py      # circuit breaker + retry backoff      [н.2]
│       ├── service_policy.py  # per-service audience/scopes policy   [н.2]
│       ├── downstream.py      # httpx-клиент сервиса: Bearer от имени
│       │                      # пользователя, scopes по методу        [н.2]
│       └── services_server.py # per-service from_openapi + mount     [н.2]
├── tests/
│   ├── fixtures/gateway_spec.yaml
│   ├── conftest.py            # спека + эфемерная RSA-пара для JWT-тестов
│   ├── test_route_maps.py / test_meta_tools.py / test_shaping.py
│   ├── test_preprocess.py / test_health.py / test_server.py
│   ├── test_mcp_endpoint.py
│   ├── test_auth.py               # [н.2] JWKS-валидация
│   ├── test_token_exchange.py     # [н.2] RFC 8693 + кэш
│   ├── test_ratelimit.py          # [н.2]
│   ├── test_resilience.py         # [н.2]
│   ├── test_service_policy.py     # [н.2]
│   ├── test_downstream.py         # [н.2] Bearer от имени пользователя
│   └── test_gateway_composition.py# [н.2] mount-композиция
├── docs/
│   └── week2-report.md        # аудит FastMCP API + архитектура + tech debt
├── .env.example               # плейсхолдеры конфигурации (без секретов)
├── Dockerfile                 # multi-stage, non-root, HEALTHCHECK
├── pyproject.toml             # зависимости + конфиги ruff/black/mypy
├── .pre-commit-config.yaml    # ruff, mypy, detect-secrets
└── Makefile                   # dev / test / lint / docker-*
```
