# mcp-gateway — Требования

> Версия документа: 1.0 · Статус: утверждено для релиза v0.1.0
>
> Смежные документы: [ARCHITECTURE.md](ARCHITECTURE.md) (как устроено),
> [configuration.md](configuration.md) (справочник переменных),
> [troubleshooting.md](troubleshooting.md) (диагностика).

---

## 1. Назначение системы

**mcp-gateway** — MCP-шлюз, предоставляющий ИИ-агентам **единую точку входа** к совокупности
внутренних корпоративных сервисов, представленных в виде downstream MCP-серверов
([mvtataurov-tech/mcp-server](https://github.com/mvtataurov-tech/mcp-server)).

Без шлюза агент, подключающийся к N MCP-серверам, обязан: держать N соединений,
объединять списки инструментов самостоятельно, аутентифицироваться в каждом бэкенде
отдельно и переживать отказ любого из них. Шлюз снимает эти задачи с агента:

| Задача агента без шлюза | Что делает шлюз |
|--------------------------|-----------------|
| Подключения к каждому MCP-серверу | Один эндпоинт `POST /mcp` |
| Ручная агрегация `tools/list` | Fan-out агрегация с graceful degradation |
| Знание, какой сервер владеет инструментом | Маршрутизация `tools/call` по namespace-карте |
| Отдельная аутентификация в каждом бэкенде | Валидация JWT агента + RFC 8693 token exchange до каждого сервиса |
| Устойчивость к отказу бэкендов | Retry, bulkhead, circuit breaker, таймауты |

### Роли участников

- **ИИ-агент** — OAuth 2.1 client с Bearer JWT (аудитория `mcp-gateway`).
- **mcp-gateway** — resource server и прокси: авторизация, агрегация, маршрутизация,
  обмен токенов, resilience.
- **MCP-сервер (mcp-server)** — источник инструментов: OpenAPI-спеки внутренних REST-сервисов,
  преобразованные в MCP tools (FastMCP).
- **IdP** — authorization server: выдача JWT агентам, JWKS для валидации, endpoint
  token exchange.

---

## 2. Поддерживаемые протоколы

### 2.1 MCP Streamable HTTP

- Единственный транспортный эндпоинт: **`POST /mcp`** (request/response поверх
  Streamable HTTP; SSE-стрим и batch в scope v0.1.0 не входят — batch отклоняется
  явной ошибкой `-32600`).
- Вспомогательные эндпоинты: `GET /healthz` (liveness), `GET /readyz` (readiness),
  `GET /metrics` (Prometheus).
- Заголовок **`X-MCP-Server`** — явное указание целевого сервера (routing hint);
  заголовок **`X-Trace-ID`** — сквозной идентификатор трассировки (эхоится в ответе,
  генерируется при отсутствии).

### 2.2 JSON-RPC 2.0

Конверт запроса/ответа — JSON-RPC 2.0 (`jsonrpc`, `id`, `method`, `params` / `result`,
`error`). Поддерживаемые методы:

| Метод | Обработка |
|-------|-----------|
| `tools/list` | Обрабатывается **самим шлюзом**: параллельный fan-out во все включённые серверы, агрегация результатов. |
| `tools/call` | Маршрутизация на целевой сервер: namespace-карта → `X-MCP-Server` → `params.server` → единственный включённый сервер. Routing hint (`params.server`) вырезается из payload перед форвардом. |
| Прочие (`ping`, `resources/list`, …) | Форвард на целевой сервер; ретраи разрешены для идемпотентных методов (`tools/list`, `resources/list`, `prompts/list`, `ping`). |

### 2.3 Коды ошибок JSON-RPC

| Код | Имя | Когда возвращается |
|-----|-----|--------------------|
| `-32700` | `PARSE_ERROR` | Тело запроса — невалидный JSON. |
| `-32600` | `INVALID_REQUEST` | Битый конверт; batch-запрос; отсутствие цели маршрутизации; отсутствие subject_token при включённом exchange. |
| `-32001` | `UNAUTHORIZED` | Недостаточно scope'ов агента (pre-check) или отказ token exchange. Детали — только в логах шлюза. |
| `-32000` | `SERVER_ERROR` | Санитизированная ошибка downstream: timeout, сеть, breaker open, bulkhead exhausted, плохой ответ. |
| — | `UNKNOWN_SERVER` | Имя сервера из hint'а отсутствует в реестре (кастомный код, `models/jsonrpc.py`). |

HTTP-уровень: `401` — невалидный/отсутствующий JWT агента; `413` — тело больше
`MCP_GW_MAX_PAYLOAD_BYTES`; `503` на `/readyz` — readiness не пройден.

---

## 3. Функциональные требования

### 3.1 Агрегация и маршрутизация

| ID | Требование |
|----|------------|
| FR-1 | `tools/list` выполняется параллельно во все включённые (`enabled=true`) серверы реестра. |
| FR-2 | Отказ одного сервера при агрегации **не** прерывает запрос: остальные инструменты возвращаются, упавшие перечисляются в `_gateway_meta.degraded_servers` (graceful degradation). |
| FR-3 | Шлюз строит namespace-карту «имя инструмента → (сервер, исходное имя)» по результатам последней агрегации и использует её для маршрутизации `tools/call`; при промахе — fallback-цепочка из §2.2. |
| FR-4 | При форварде `params.name` восстанавливается в исходное имя инструмента целевого сервера; ключ маршрутизации `params.server` не передаётся апстриму. |
| FR-5 | Реестр серверов конфигурируется переменной окружения `MCP_GW_MCP_SERVERS` (JSON-список); поддерживаются поля `name`, `url`, `headers`, `enabled`, `audience`, `scopes_read`, `scopes_write`. |

### 3.2 Авторизация и token exchange

| ID | Требование |
|----|------------|
| FR-6 | Каждый запрос к `/mcp` валидируется по Bearer JWT: подпись (JWKS IdP, кэш с TTL), `iss`, `aud`, срок действия. Проверка выполняется **до** буферизации тела запроса. |
| FR-7 | Перед форвардом `tools/call` на сервер с непустым `audience` шлюз обменивает токен агента (RFC 8693) на service-scoped токен: GET/HEAD-эквивалентные операции → `scopes_read`, остальные → `scopes_write`. |
| FR-8 | Scope'ы агента (`scope`/`scp` claim) проверяются **до** обращения к IdP (pre-check); при нехватке — `-32001` без round-trip'а. |
| FR-9 | Обменные токены кэшируются in-process; TTL кэша ≤ `expires_in − 30s` skew и ≤ `MCP_GW_TE_CACHE_TTL_S`. |
| FR-10 | Ошибка обмена возвращает клиенту строгий `-32001 Unauthorized` без деталей IdP (reason — только в логах). |

### 3.3 Эксплуатация и наблюдаемость

| ID | Требование |
|----|------------|
| FR-11 | `/healthz` — liveness (процесс жив); `/readyz` — readiness: JWKS загружен (при включённом auth) + минимум один достижимый сервер; тело 503 содержит `reasons` и `healthy_servers`. |
| FR-12 | `/metrics` — Prometheus: счётчик запросов (path × status, включая 401/413), гистограмма длительностей, состояния circuit breaker'ов. |
| FR-13 | Каждый запрос получает/эхоит `X-Trace-ID`; trace_id присутствует в логах и OTel-спанах. |
| FR-14 | Тело JSON-RPC запроса ограничивается сверху (`MCP_GW_MAX_PAYLOAD_BYTES`, default 1 MiB): отсечение по declared `Content-Length` и по факту стриминга (защита от lying/missing заголовка) → `413`. |

---

## 4. Нефункциональные требования

### 4.1 Отказоустойчивость

| ID | Требование | Механизм / настройка |
|----|------------|----------------------|
| NFR-R1 | Hard timeouts на все downstream-вызовы: соединение и чтение. | `MCP_GW_DOWNSTREAM_CONNECT_TIMEOUT_S` (2.0), `..._READ_TIMEOUT_S` (10.0) |
| NFR-R2 | Повторы транзиентных сбоев — **только идемпотентные методы** (no side effects → нет дублей): exponential backoff + full jitter, потолок задержки. | `MCP_GW_RETRY_MAX_ATTEMPTS` (3), `..._BASE_DELAY_S` (0.25), `..._MAX_DELAY_S` (2.0) |
| NFR-R3 | **Bulkhead**: не более N in-flight запросов на сервер; излишек сбрасывается локально (`BulkheadExhaustedError`), один медленный downstream не исчерпывает общий пул. | `MCP_GW_DOWNSTREAM_MAX_CONCURRENCY_PER_SERVER` (32) |
| NFR-R4 | **Circuit breaker** per-server: открытие после порога отказов, полуоткрытие через окно восстановления; состояние экспортируется в метрики; open-состояние → `-32000` без похода в сеть. | `MCP_GW_CIRCUIT_FAILURE_THRESHOLD` (5), `..._RECOVERY_TIMEOUT_S` (30.0) |
| NFR-R5 | **Graceful degradation агрегации**: недоступность сервера при `tools/list` деградирует список, а не роняет запрос (FR-2). | Aggregator + `_gateway_meta` |
| NFR-R6 | Пул соединений ограничен и переиспользуется (keep-alive); лимиты настраиваемы под число параллельных агентов. | `..._POOL_MAX_CONNECTIONS` (100), `..._POOL_MAX_KEEPALIVE` (20) |
| NFR-R7 | Readiness не «готовит» pod до загрузки JWKS и первого успешного probe downstream'ов; результат пробы кэшируется (`MCP_GW_READINESS_PROBE_TTL_S`, 5s), чтобы probe не штормил бэкенды. | `/readyz` |

### 4.2 Безопасность

| ID | Требование |
|----|------------|
| NFR-S1 | **JWT (OAuth 2.1 resource server)**: RS256 по умолчанию (`MCP_GW_JWT_ALGORITHMS`), проверка `iss`/`aud`/`exp`; JWKS-кэш с TTL (`MCP_GW_JWKS_CACHE_TTL_S`, 300s) и прогревом на старте. |
| NFR-S2 | **RFC 8693 Token Exchange**: токен агента — `subject_token`; обменный токен выдаёт IdP для конкретной аудитории сервиса (`api://<service>`) с минимально необходимыми scope'ами (read/write по типу операции). Токен агента не светится в бэкенд. |
| NFR-S3 | **Pre-check scope'ов** до IdP: under-scoped агент отклоняется на шлюзе (экономия round-trip'а и уменьшение поверхности атаки). |
| NFR-S4 | **Секреты**: client secret обмена — только env / K8s Secret (`MCP_GW_TE_CLIENT_SECRET`); не логируется, не эхоится клиенту; в `services.yaml`/ConfigMap секретов нет по определению. |
| NFR-S5 | **Санитизация ошибок**: клиент видит сообщение из `-32000`/`-32001`; URL, тип исключения и reason обмена — только в логах (защита от information disclosure). |
| NFR-S6 | **DoS-стойкость**: hard cap тела запроса (FR-14), bulkhead, лимиты пула; auth-проверка до буферизации тела. |
| NFR-S7 | **Hardening контейнера/pod'а**: non-root (uid/gid 10001), `readOnlyRootFilesystem`, `drop: ALL` capabilities, seccomp `RuntimeDefault`, `runAsNonRoot`. |

### 4.3 Наблюдаемость

| ID | Требование |
|----|------------|
| NFR-O1 | Метрики Prometheus на `/metrics`; счётчик запросов учитывает и короткозамкнутые ответы (401/413) — middleware-стек: metrics → trace → auth → payload guard. |
| NFR-O2 | OTel tracing: span `mcp.request` покрывает auth + маршрутизацию; атрибуты path/method/status. |
| NFR-O3 | Структурированные логи (structlog, JSON): `trace_id`, `target_server`, события жизненного цикла и отказов с фиксированными именами (`gateway.circuit_open`, `authz.exchange_failed`, …). |

### 4.4 Масштабируемость и эксплуатация

| ID | Требование |
|----|------------|
| NFR-P1 | Шлюз stateless (кроме in-process кэшей JWKS/обменных токенов — допустимая деградация при N репликах) → горизонтальное масштабирование от 2 до 10 pod'ов (HPA, CPU 70% / memory 80%). |
| NFR-P2 | Конфигурация — только переменные окружения (`MCP_GW_*`, pydantic-settings); паритет environments: compose ↔ K8s. |
| NFR-P3 | Rolling update без потери готовности: readiness-gate (NFR-R7) + K8s-механизмы rolling update. |

---

## 5. Примеры конфигурации

### 5.1 Реестр серверов (`MCP_GW_MCP_SERVERS`, JSON)

```json
[
  {
    "name": "billing",
    "url": "http://billing-mcp.mcp-system.svc.cluster.local:8080/mcp",
    "audience": "api://billing",
    "scopes_read": ["billing.read"],
    "scopes_write": ["billing.write"]
  },
  {
    "name": "git",
    "url": "http://git-mcp.mcp-system.svc.cluster.local:8080/mcp"
  }
]
```

> Сервер `git` без `audience` — token exchange для него отключён (passthrough токена агента).

### 5.2 Per-service политики (`services.yaml`, YAML)

Человекочитаемое зеркало политик обмена (ConfigMap шлюза / `MCP_SERVICES_CONFIG_PATH`
mcp-server). Секретов не содержит:

```yaml
services:
  - name: billing
    base_url: https://billing.internal.example
    audience: api://billing
    spec_path: specs/billing.openapi.yaml   # pinned OpenAPI-спека (файл в образе)
    scopes_read: ["billing.read"]           # GET/HEAD → эти scopes обмена
    scopes_write: ["billing.write"]         # остальные методы → эти scopes
    api_version: "2024-11-01"               # скрытый заголовок X-API-Version
    timeout: 20.0
    max_retries: 2
    rate_limit_per_minute: 120
    cb_failure_threshold: 5                 # мин. объём вызовов в окне breaker'а
    cb_recovery_seconds: 60.0
    expose_destructive: false               # DELETE не публикуется как tool
```

---

## 6. Критерии приёмки (E2E)

Требования верифицируются сквозным E2E-прогоном (`e2e/run_e2e.sh`, стенд Docker Compose:
Mock IdP + mcp-server + gateway):

| # | Проверка | Покрывает |
|---|----------|-----------|
| 1 | Health-gates: JWKS, `/health` mcp-server, `/readyz` = 200 | FR-11, NFR-R7 |
| 2 | JWT агента получен у IdP (client_credentials) | FR-6 |
| 3 | `tools/list` через шлюз: агрегация + meta-tools на месте | FR-1…FR-3 |
| 4 | `search_operations` находит операцию тестовой спеки | интеграция с mcp-server |
| 5 | `invoke_operation(getPet)` → `status_code == 200` (сквозной вызов) | FR-4, §2.2 |
| 6 | Журнал Mock IdP: обмен с `audience=api://demo`, subject = SHA-256 JWT агента | FR-7…FR-10, NFR-S2 |
| 7 | `tools/list` без Bearer → HTTP 401 | FR-6, NFR-S1 |

Полный перечень переменных окружения — [configuration.md](configuration.md);
внутреннее устройство — [ARCHITECTURE.md](ARCHITECTURE.md).
