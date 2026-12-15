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
- **Redis — опциональный backend, не зависимость**: token cache
  (`none|memory|redis`), rate limit (`off|local|redis`), circuit breaker local
  per-pod. Redis-free baseline (memory/local) работает полностью без него;
  `/ready` проверяет Redis только при явном `backend=redis`.
  Подробности и trade-off'ы — [`docs/state-backends.md`](docs/state-backends.md).
- Работает в Kubernetes как stateless-приложение (несколько реплик,
  Streamable HTTP `stateless_http=True`, без sticky sessions).
- Транспорт — **Streamable HTTP** (`/mcp`), не stdio.

Отчёт недели 2 (аудит FastMCP API, архитектура auth, tech debt):
[`docs/week2-report.md`](docs/week2-report.md); схема авторизации:
[`docs/auth.md`](docs/auth.md); state backends и Redis-free baseline:
[`docs/state-backends.md`](docs/state-backends.md).

## Требования

- Python 3.11+, `uv`, Docker; для деплоя — `kubectl` + доступ к кластеру.

## Установка и запуск

```bash
make install   # uv sync (проект + dev-группа)
make dev       # локальный запуск (нужен источник спеки)
```

### Эндпоинты

| Путь | Назначение |
| --- | --- |
| `/mcp` | Streamable HTTP транспорт MCP (stateless, Bearer-защита) |
| `GET /health` | Liveness probe (процесс; Redis никогда не проверяет) |
| `GET /ready` | Readiness probe (спека загружена/сервисы смонтированы + JWKS; Redis — только при backend=redis). **HTTP 503 при `not_ready`**, 200 при `ready` — K8s httpGet-проба видит статус-код |

## Скрипты: тесты, сборка, деплой

Все скрипты в `scripts/`, вызываются через `bash` (файлы без exec-бита).
Makefile делегирует на них — CI и локальный запуск идут одним путём.

### Тесты — `scripts/test.sh`

```bash
bash scripts/test.sh              # lint (ruff check/format + mypy) + pytest, junit → reports/junit.xml
bash scripts/test.sh --lint-only  # только линтеры
bash scripts/test.sh --no-lint    # только pytest
bash scripts/test.sh -k auth      # аргументы прокидываются в pytest
```

### Сборка — `scripts/build.sh`

```bash
bash scripts/build.sh             # тег = version+git sha (0.3.0+g1a2b3c4), --load в daemon
bash scripts/build.sh --push      # + push в реестр (BuildKit cache-from)
bash scripts/build.sh --latest    # + тег :latest
TAG=v1.2.3 REGISTRY=ghcr.io IMAGE_REPO=mvtataurov-tech/mcp-gateway bash scripts/build.sh --push
```

### Деплой — `scripts/deploy.sh` (+ манифесты `deploy/k8s/`, чарт `deploy/helm/`)

```bash
bash scripts/deploy.sh                              # image = version+git sha текущего checkout'а
IMAGE=ghcr.io/mvtataurov-tech/mcp-gateway:v0.3.0 bash scripts/deploy.sh
SMOKE_URL=https://mcp.internal bash scripts/deploy.sh   # smoke по внешнему URL
```

Порядок шагов: namespace (idempotent) → `kubectl apply` манифестов `0*.yaml`
→ Secret из env (если задан `MCP_TOKEN_EXCHANGE_CLIENT_SECRET`) →
`set image` → `rollout status` → smoke-check `/health` и `/ready`.

| Манифест | Роль |
| --- | --- |
| `01-configmap.yaml` | Не-секретные env (auth, state backends, лимиты) — плейсхолдеры под окружение |
| `02-services-configmap.yaml` | `services.yaml` per-service политик → `/etc/mcp-gateway/services.yaml` |
| `03-deployment.yaml` | 2 реплики, probes, non-root, readOnlyRootFilesystem, rolling update без недоступности |
| `04-service.yaml` | ClusterIP :80 → :8080 |
| `secret.example.yaml` | Образец; **не** применяется — создаёт deploy.sh из env |

Helm-чарт `deploy/helm/mcp-gateway` — тот же деплой чартом: Redis-free baseline
по умолчанию (`redis.enabled=false`, backends memory/local), HPA/PDB,
`MCP_REDIS_URL` рендерится только при явном включении Redis.

### CI/CD

- `ci.yml` — push в main + PR: lint, тесты (junit-артефакт), docker build.
- `release.yml` — тег `v*`: тесты → buildx push в ghcr (`TAG=${GITHUB_REF_NAME#v}`)
  → деплой, если включён repo variable `K8S_DEPLOY_ENABLED=true`
  (нужны secrets `KUBE_CONFIG`, `MCP_TOKEN_EXCHANGE_CLIENT_SECRET`).

### Авторизация (неделя 2)

```text
Агент ──Bearer(aud=mcp-gateway)──▶ /mcp
        fastmcp: GatewayAuthProvider.verify_token (JWKS IdP, iss/aud/exp)
        tool call → get_access_token() в contextvar
downstream hook / DownstreamExecutor:
        RateLimiter(client_id) [off|local|redis] → scopes(read|write по методу)
        → TokenExchangeClient(subject=входящий токен, audience=<сервиса>)
        → TokenCache none/memory/redis (ключ = hash(sub/client_id)|audience|scopes|tenant)
        → Authorization: Bearer <service-token> на запрос к сервису
```

Без `MCP_OIDC_JWKS_URL` сервер стартует в dev-mode без Bearer-защиты
(предупреждение в лог). Без `MCP_TOKEN_EXCHANGE_*` вызовы сервисам идут
без Bearer (passthrough).

Полная схема auth flow, таблица токенов, настройка IdP и чеклист добавления
микросервиса — [`docs/auth.md`](docs/auth.md); backends и гарантии без Redis —
[`docs/state-backends.md`](docs/state-backends.md).

### Локальная проверка auth flow — `scripts/check_auth_flow.py`

Один процесс, без внешних сервисов и секретов: mock IdP (JWKS + token exchange,
RSA-пара в памяти) + mock billing с эхом decoded claims обменного токена +
gateway с временными политиками. Минтит входящий JWT, вызывает курированные
billing-tools и печатает redacted-отчёт: scopes, audience обменного токена
вниз, число записей, проверка «нет token passthrough».

```bash
make check-auth   # или uv run python scripts/check_auth_flow.py [--keep-alive]
```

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

Полный пример — [`.env.example`](.env.example). Поля state backends принимают
также имена без префикса (`TOKEN_CACHE_BACKEND`, `REDIS_URL`).

| Переменная | По умолчанию | Описание |
| --- | --- | --- |
| `MCP_HOST` / `MCP_PORT` | `0.0.0.0` / `8080` | uvicorn |
| `MCP_OPENAPI_SPEC_PATH` / `_URL` | — | Legacy single-spec путь |
| `MCP_REDIS_URL` | `None` | Redis — **опциональный**; нужен только при backend=redis (fail fast без него) |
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
| `MCP_TOKEN_CACHE_BACKEND` | `memory` | Кэш обменных токенов: none \| memory \| redis |
| `MCP_TOKEN_CACHE_MAX_ENTRIES` | `5000` | Граница memory-кэша (LRU) |
| `MCP_TOKEN_CACHE_SAFETY_MARGIN_SECONDS` | `30` | TTL кэша = expires_in − margin |
| `MCP_TOKEN_CACHE_MAX_TTL_SECONDS` | `300` | Потолок TTL кэша обменных токенов |
| `MCP_RATE_LIMIT_BACKEND` | `local` | off \| local (per-pod) \| redis (distributed) |
| `MCP_CIRCUIT_BREAKER_BACKEND` | `local` | Circuit breaker per-pod |
| `MCP_SERVICES_CONFIG_PATH` | — | YAML per-service политик |
| `MCP_RATE_LIMIT_RPM` | `120` | Запросов вниз в минуту на client_id |
| `MCP_RATE_LIMIT_WINDOW` | `60` | Окно rate limit, сек |
| `MCP_RATE_LIMIT_ON_ERROR` | `fail_closed` | Сбой backend'а лимитера: `fail_closed` (ошибка вызывающему) \| `fail_open` (пропустить + warning + counter) |
| `MCP_LEGACY_AUDIENCE` | — | Audience обменного токена legacy-сервиса; без неё при настроенном exchange `invoke_operation` fail closed |
| `MCP_LEGACY_SCOPES_READ` | `read` | Scopes legacy для GET/HEAD (comma-separated) |
| `MCP_LEGACY_SCOPES_WRITE` | `write` | Scopes legacy для остальных методов (comma-separated) |

Если спека не загрузилась/сломана — сервер стартует только с meta-tools,
а `/ready` отдаёт `not_ready` с **HTTP 503**. Сломанная спека одного сервиса
пропускает только этот сервис; если все спеки сервисов битые и legacy-спеки
нет — `/ready` тоже 503 (готовность считается по факту монтирования).

### Команды Makefile

```bash
make install       # uv sync
make dev           # локальный запуск сервера
make test          # pytest + junit (scripts/test.sh --no-lint)
make lint          # ruff + mypy (scripts/test.sh --lint-only)
make check         # полный прогон: lint + test (как в CI)
make docker-build  # scripts/build.sh (TAG/REGISTRY/IMAGE_REPO — env)
make deploy        # scripts/deploy.sh
make docker-run    # контейнер на порту 8080
make dev-idp       # stub IdP: JWKS + token exchange (:8090)
make dev-service   # мок downstream-сервиса (NAME=orders PORT=8081)
make smoke         # E2E всего стека (IdP + моки + gateway)
make check-auth    # auth flow end-to-end в одном процессе (шаг 9)
```

## Структура проекта

```text
.
├── src/
│   └── mcp_gateway/
│       ├── server.py          # корень: auth + meta/curated tools + mount, /mcp
│       ├── config.py          # настройки через pydantic-settings (factory)
│       ├── backends.py        # TokenCache/RateLimiter: none/memory/local/redis [н.2+]
│       ├── spec_loader.py     # загрузка спеки из файла/URL (yaml/json)
│       ├── preprocess.py      # гигиена контекста: description/enum/x-*
│       ├── index.py           # плоский индекс эндпоинтов + поиск
│       ├── route_maps.py      # BASE_ROUTE_MAPS (общие для всех from_openapi)
│       ├── meta_tools.py      # search/describe/invoke_operation
│       ├── curated_tools.py   # whoami / list_services          [неделя 2]
│       ├── billing_tools.py   # курированные tools billing'а    [неделя 2]
│       ├── executor.py        # DownstreamExecutor: per-request auth [н.2]
│       ├── shaping.py         # шейпер ответов + форматтер ошибок
│       ├── health.py          # /health и /ready роутеры
│       ├── metrics.py         # in-process counters/latency/gauges [н.2]
│       ├── auth.py            # GatewayAuthProvider (JWKS, iss/aud/exp) [н.2]
│       ├── token_exchange.py  # RFC 8693 exchange + TokenCache    [н.2]
│       ├── ratelimit.py       # RateLimiter-адаптер (local/redis) [н.2]
│       ├── resilience.py      # circuit breaker + retry backoff   [н.2]
│       ├── service_policy.py  # per-service audience/scopes policy [н.2]
│       ├── downstream.py      # httpx-клиент: Bearer от имени пользователя [н.2]
│       └── services_server.py # per-service from_openapi + mount  [н.2]
├── scripts/
│   ├── common.sh              # хелперы: лог/die, версия, image ref
│   ├── test.sh                # lint + pytest + junit
│   ├── build.sh               # docker buildx (теги, --push/--latest)
│   ├── deploy.sh              # kubectl apply + secret + rollout + smoke
│   ├── dev_idp.py             # stub IdP: JWKS + token exchange + минт токенов
│   ├── dev_services.py        # мок downstream-сервиса (orders/customers/billing)
│   ├── check_auth_flow.py     # шаг 9: auth flow end-to-end в одном процессе
│   └── smoke.sh / smoke.py    # E2E-проверки поднятого стека
├── deploy/
│   ├── k8s/                   # configmap'ы, deployment, service, secret.example
│   └── helm/mcp-gateway/      # Helm-чарт (redis.enabled=false по умолчанию)
├── examples/
│   └── services.local.yaml    # политики для локального smoke
├── tests/                     # unit-тесты (неделя 1 + неделя 2 + backends)
├── docs/
│   ├── week2-report.md        # аудит FastMCP API + архитектура + tech debt
│   ├── auth.md                # auth flow: токены, exchange, настройка IdP
│   ├── state-backends.md      # Redis-free baseline и опциональный Redis
│   └── runbook.md             # эксплуатация
├── .github/workflows/
│   ├── ci.yml                 # lint + tests + docker build (push/PR)
│   └── release.yml            # тег v* → push в ghcr → деплой
├── services.example.yaml      # обезличенные per-service политики
├── .env.example               # плейсхолдеры конфигурации (без секретов)
├── Dockerfile                 # multi-stage, non-root, HEALTHCHECK
├── pyproject.toml             # зависимости + конфиги ruff/black/mypy
└── Makefile                   # делегирует на scripts/
```