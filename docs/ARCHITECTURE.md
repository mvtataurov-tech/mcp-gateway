# mcp-gateway — Архитектура

> Версия документа: 1.1 · Статус: утверждено для релиза v0.7.0 (multi-pod режим)
>
> Смежные документы: [REQUIREMENTS.md](REQUIREMENTS.md) (требования),
> [configuration.md](configuration.md) (справочник конфигурации),
> [ADMIN_GUIDE.md §8](ADMIN_GUIDE.md) (операции многоподового режима).

---

## 1. Обзор

mcp-gateway — stateless-прокси между ИИ-агентами и downstream MCP-серверами
([mvtataurov-tech/mcp-server](https://github.com/mvtataurov-tech/mcp-server)).
Отвечает за четыре сквозные задачи:

1. **Авторизация** — JWT агента валидируется по JWKS IdP (OAuth 2.1 resource server);
2. **Агрегация** — `tools/list` собирается fan-out'ом со всех серверов с graceful degradation;
3. **Маршрутизация** — `tools/call` доставляется владельцу инструмента по namespace-карте;
4. **Token exchange** — токен агента обменивается (RFC 8693) на service-scoped токен
   каждого бэкенда перед форвардом.

Поперечные слои: resilience (retry / bulkhead / circuit breaker), observability
(metrics / OTel / structlog) и payload guard. С v0.7.0 шлюз дополнительно работает
в **многоподовом режиме** с общим стораджем состояния на Redis (§5).

---

## 2. Схема работы: путь запроса `tools/call`

Диаграмма последовательности для основного сценария — вызов инструмента агентом:

```mermaid
sequenceDiagram
    autonumber
    participant Agent as ИИ-агент
    participant GW as mcp-gateway<br/>POST /mcp
    participant JWKS as Кэш JWKS<br/>(core/auth.py)
    participant REG as ServiceRegistry<br/>(services/registry.py)
    participant TE as TokenExchangeService<br/>(services/token_exchange.py)
    participant IdP as IdP<br/>/oauth2/token
    participant MS as mcp-server<br/>POST /mcp

    Agent->>GW: POST /mcp — JSON-RPC 2.0 tools/call<br/>Authorization: Bearer <JWT агента>
    Note over GW: middleware-стек:<br/>metrics → trace/span → auth → payload guard
    GW->>JWKS: валидация JWT (RS256, iss/aud/exp)
    JWKS-->>GW: публичный ключ (кэш TTL 300s)
    Note over GW: claims → request.state<br/>(bearer_token, scope/scp)
    GW->>REG: поиск целевого сервера:<br/>namespace-карта → X-MCP-Server → params.server
    REG-->>GW: ServerRecord {url, audience,<br/>scopes_read, scopes_write}
    Note over GW: pre-check scope'ов агента<br/>(scope claim ⊇ требуемые) — до IdP
    alt scope'ов не хватает
        GW-->>Agent: JSON-RPC error -32001 Unauthorized<br/>(лог: authz.scope_missing)
    end
    GW->>TE: exchange(subject_token, audience,<br/>scopes по типу операции)
    Note over TE: cache hit? → иначе round-trip к IdP
    TE->>IdP: POST grant_type=urn:ietf:params:oauth:grant-type:token-exchange<br/>(subject_token + client auth)
    IdP-->>TE: service-scoped access_token (aud=api://<service>)
    TE-->>GW: обменный токен<br/>(кэш TTL ≤ expires_in − 30s)
    GW->>MS: forward tools/call<br/>Authorization: Bearer <обменный токен><br/>(params.name → исходное имя инструмента)
    MS-->>GW: JSON-RPC result
    GW-->>Agent: нормализованный JSON-RPC 2.0 ответ<br/>+ заголовок X-Trace-ID
```

Ветвления отказов на этом же пути (детали — в REQUIREMENTS.md, NFR-R1…R4):

- **Pre-check scope'ов** провален → `-32001` без обращения к IdP;
- **Обмен упал** (неверный secret, отказ IdP) → строгий `-32001`, reason — только в логах
  (`authz.exchange_failed`);
- **Downstream**: timeout / сеть / breaker open / bulkhead exhausted → `-32000`
  с санитизированным сообщением (URL и тип исключения — в логах).

### Сценарий `tools/list` (агрегация)

```mermaid
sequenceDiagram
    autonumber
    participant Agent as ИИ-агент
    participant GW as mcp-gateway
    participant AGG as ToolsAggregator
    participant A as mcp-server A
    participant B as mcp-server B (деградировал)

    Agent->>GW: POST /mcp — tools/list (Bearer JWT)
    GW->>AGG: aggregate()
    par fan-out параллельно
        AGG->>A: JSON-RPC tools/list
        A-->>AGG: tools [...]
    and
        AGG->>B: JSON-RPC tools/list
        B--xAGG: ошибка / timeout
    end
    Note over AGG: namespace-карта:<br/>tool → (server, original_name)
    AGG-->>GW: {tools, servers_ok, degraded}
    GW-->>Agent: result.tools + _gateway_meta.degraded_servers=["B"]
```

---

## 3. Компонентная схема

```mermaid
flowchart TB
    Agent((ИИ-агент)) --> MW

    subgraph GATEWAY ["mcp-gateway (FastAPI)"]
        direction TB
        MW["Middleware stack<br/>metrics → trace/span → JWT auth → payload guard"]
        ROUTER["api/mcp_router.py<br/>POST /mcp — JSON-RPC 2.0"]
        AUTH["core/auth.py<br/>JwksCache + JWTAuthenticator"]
        AGG["services/aggregator.py<br/>ToolsAggregator: fan-out + namespace-карта"]

        subgraph REGISTRY ["Registry"]
            direction TB
            REG["services/registry.py<br/>ServiceRegistry (MCP_GW_MCP_SERVERS)<br/>name · url · audience · scopes_read/write · enabled"]
        end

        TE["services/token_exchange.py<br/>TokenExchangeService: RFC 8693 + in-process кэш"]

        subgraph RESILIENCE ["Resilience Layer"]
            direction LR
            RETRY["Retry<br/>jitter, idempotent-only"]
            BULK["Bulkhead<br/>per-server concurrency"]
            CB["Circuit Breaker<br/>per-server + метрики"]
        end

        DC["services/downstream_client.py<br/>DownstreamClient: httpx pool,<br/>timeouts, keep-alive"]
    end

    JWKS[(JWKS IdP)] -.-> AUTH
    IDPTOK[(IdP /oauth2/token)] -.-> TE

    ROUTER --> MW
    MW --> ROUTER
    ROUTER --> AGG
    ROUTER --> REG
    ROUTER --> TE
    AGG --> REG
    AGG --> DC
    ROUTER --> DC
    DC --> RESILIENCE

    RESILIENCE --> MS1["mcp-server A<br/>/mcp"]
    RESILIENCE --> MS2["mcp-server B<br/>/mcp"]
    MS1 --> API1[(внутренний REST A)]
    MS2 --> API2[(внутренний REST B)]
```

### Назначение компонентов

| Компонент | Ответственность |
|-----------|-----------------|
| **Middleware stack** | Порядок обёрток важен: metrics считает 401/413; span покрывает auth+роутинг; payload guard режет тело до буферизации; auth отклоняет до чтения body. |
| **API Router** (`api/mcp_router.py`) | Разбор JSON-RPC, ветки `tools/list` / `tools/call`, resolution цели, запуск обмена, форвард, нормализация ответа. |
| **Registry** (`services/registry.py`) | Реестр серверов из `MCP_GW_MCP_SERVERS`; snapshot/enabled/get; источник per-service политик обмена. Async `upsert`/`remove`/`replace_all` — примитивы hot-регистрации, на них опирается Pub/Sub-синхронизация (§5). |
| **Aggregator** (`services/aggregator.py`) | Параллельный fan-out `tools/list`, построение namespace-карты, изоляция отказов серверов. |
| **Resilience Layer** | Retry (backoff+jitter, идемпотентные методы), bulkhead per-server, circuit breaker с экспортом состояний в `/metrics`. |
| **Downstream Client** (`services/downstream_client.py`) | httpx-пул с keep-alive, hard timeouts, применение resilience-слоя, типизированные ошибки upstream. |
| **Token Exchange** (`services/token_exchange.py`) | RFC 8693: pre-check scope'ов, обмен у IdP, кэш (TTL ≤ expires_in − skew), client-secret auth. |
| **Auth** (`core/auth.py`) | JWKS-кэш с TTL и прогревом; JWTAuthenticator (RS256, iss/aud/exp); middleware. |

---

## 4. Интеграция с mcp-server

### 4.1 Транспорт и протокол

Шлюз общается с каждым mcp-server по **стандартному MCP-транспорту Streamable HTTP**:
`POST <url из реестра>` (обычно `http://<host>:8080/mcp`) с телом JSON-RPC 2.0. Никаких
проприетарных контрактов нет — шлюз использует **стандартный метод MCP `tools/list`**
для получения списка инструментов и стандартный `tools/call` для вызова:

```json
{
  "jsonrpc": "2.0",
  "id": "req-42",
  "method": "tools/list"
}
```

Ответ mcp-server — стандартный MCP result `{"tools": [{"name", "description", "inputSchema"}, …]}`.
Шлюз не парсит семантику инструментов: для него каждый элемент — запись namespace-карты.
Форвард `tools/call` несёт `params.name`, восстановленный в **исходное имя инструмента**
целевого сервера (если агрегация добавляла префиксы/нормализацию), и Bearer-токен
обмена в заголовке `Authorization`.

### 4.2 Прямые инструменты (тег `agent`) и meta-tools

mcp-server генерирует инструменты из OpenAPI-спеки двумя категориями, и шлюз
однородно обрабатывает обе — но для агента это разные сценарии использования:

**Прямые инструменты — операции с тегом `agent`.** Route maps mcp-server публикуют
прямыми MCP tools только те операции спеки, которые помечены тегом **`agent`**
(белый список). Это осознанный контракт: длинный хвост REST-эндпоинтов (десятки
операций) не должен раздувать контекст агента. Операции без тега `agent` прямыми
инструментами **не становятся** — самая частая причина симптома «шлюз видит сервер,
но не видит его инструментов» (см. troubleshooting, п.1). Дополнительно на публикацию
влияет `expose_destructive: false` — DELETE-операции скрываются по умолчанию.

**Meta-tools — доступ к длинному хвосту.** mcp-server всегда регистрирует три
meta-tools поверх индекса всех эндпоинтов спеки:

| Meta-tool | Назначение |
|-----------|------------|
| `search_operations(query, service?)` | Полнотекстовый поиск по эндпоинтам; до 10 кандидатов (`operation_id`, method, path, summary, tags). Точка входа агента, когда неизвестен `operation_id`. |
| `describe_operation(operation_id)` | Полная схема операции: параметры (path/query/header), тело запроса, коды ответов, `example_request`. |
| `invoke_operation(operation_id, params, fields?, page_limit?)` | Универсальный вызов эндпоинта через httpx: подстановка path-параметров (с quote и защитой от dot-segments), query/header-параметры, остаток аргументов → JSON-тело; проекция полей и пагинация ответа. |

Типовой паттерн работы агента: `search_operations` → `describe_operation` →
`invoke_operation`. Для шлюза meta-tools — обычные инструменты в агрегированном списке:
маршрутизация идёт по имени, а «умный» сценарий разворачивается уже на стороне
mcp-server (он же выполняет HTTP-вызов во внутренний REST-сервис с обменным токеном).

### 4.3 Сквозной путь вызова meta-tool

```
Агент                mcp-gateway                     mcp-server              REST API
  │ tools/call           │                              │                        │
  │ invoke_operation     │                              │                        │
  ├─────────────────────▶│ валидация JWT                │                        │
  │                     │ registry: сервер "billing"    │                        │
  │                     │ exchange → api://billing      │                        │
  │                      ├─────────────────────────────▶│ tools/call             │
  │                     │   Bearer <token billing>     │ invoke_operation       │
  │                     │                              ├── GET /pets/1 ────────▶│
  │                     │                              │◀──── 200 {…} ──────────┤
  │◀─────────────────────┤◀──────── JSON-RPC result ────┤                        │
```

### 4.4 Политики token exchange на стыке шлюз ↔ mcp-server

Аудитория и scope'ы — **публичные метаданные**, они дублируются в двух местах (и должны
совпадать): в реестре шлюза (`MCP_GW_MCP_SERVERS[].audience/scopes_*`) и в политиках
mcp-server (`services.yaml`). Секрет клиента обмена живёт только на стороне шлюза
(K8s Secret → `MCP_GW_TE_CLIENT_SECRET`):

```json
{
  "name": "billing",
  "url": "http://billing-mcp.mcp-system.svc.cluster.local:8080/mcp",
  "audience": "api://billing",
  "scopes_read": ["billing.read"],
  "scopes_write": ["billing.write"]
}
```

```yaml
# services.yaml (mcp-server) — зеркало политик, без секретов
services:
  - name: billing
    base_url: https://billing.internal.example
    audience: api://billing
    scopes_read: ["billing.read"]
    scopes_write: ["billing.write"]
```

Пустой `audience` в реестре шлюза отключает обмен для сервера (passthrough токена агента)
— режим, например, для dev-стенда или доверенного сервера без собственной auth-политики.

### 4.5 Деградация на стыке

- mcp-server недоступен при `tools/list` → сервер попадает в `_gateway_meta.degraded_servers`,
  остальные инструменты возвращаются (FR-2).
- mcp-server недоступен при `tools/call` → `-32000` с санитизированным сообщением;
  имя сервера и причина — в логах шлюза (`target_server=…`).
- Спека сервиса не загрузилась на стороне mcp-server → сервис пропускается при монтировании
  (graceful), шлюз об этом узнаёт по пустому/усечённому `tools/list` этого сервера.

---

## 5. Многоподовой режим

> Операционная часть (переключение режима, проверка синхронизации, troubleshooting)
> — [ADMIN_GUIDE.md §8](ADMIN_GUIDE.md#8-многоподовой-режим-memory-vs-redis).

### 5.1 Топология

```mermaid
graph TB
    Agent[ИИ-агент] --> LB[Load Balancer]
    LB --> P1[Pod 1 Leader]
    LB --> P2[Pod 2]
    LB --> P3[Pod 3]
    P1 --> Redis[(Redis)]
    P2 --> Redis
    P3 --> Redis
    P1 -.Pub/Sub.-> P2
    P1 -.Pub/Sub.-> P3
    P1 --> S1[MCP Server 1]
    P2 --> S2[MCP Server 2]
```

Все поды равноправно обслуживают `POST /mcp` (Load Balancer → Service → Endpoints);
лидер нужен только для serial-ных admin-операций. Отказоустойчивость на уровне K8s:
PodDisruptionBudget (`minAvailable: 2`), podAntiAffinity по `kubernetes.io/hostname`,
preStop `sleep 10` + `terminationGracePeriodSeconds: 60` (время на обновление
Endpoints до остановки), readiness-гейт с проверкой Redis в redis-режиме.

### 5.2 Протокол состояния (контракт Redis)

| Ключ / канал | Тип | Назначение |
|--------------|-----|------------|
| `mcp-gateway:servers` | Hash (`name → JSON ServerConfig`) | Durable-снапшот реестра. Новый под при старте восстанавливает из него состояние **до** приёма трафика (readiness). |
| `mcp-gateway:registry` | Pub/Sub канал | События `{op: upsert\|remove, source: <pod>, server/name}`. Каждый под применяет события к локальному `ServiceRegistry` через async `upsert`/`remove`. Fire-and-forget: пропущенное событие догоняется только стартовой синхронизацией из hash. |
| `mcp-gateway:leader` | String (имя пода), TTL 3s | Leader election: `SET NX PX 3000` + продление раз в секунду. Потеря лидера = истечение TTL → следующий под захватывает ключ. При graceful shutdown лидер освобождает ключ сам (быстрый failover). |

Эталонная реализация контракта — `tests/e2e/pod_entrypoint.py`; сценарий
синхронизации + SIGTERM-лидера + старт нового пода покрыт E2E-тестом
`tests/e2e/test_multi_pod.py` (`make test-e2e`, бюджет < 60s).

### 5.3 Поведение при отказах

| Отказ | Поведение |
|-------|-----------|
| Умер лидер | Ключ `mcp-gateway:leader` истекает за ≤ 3s, следующий под захватывает лидерство; маршрутизация `tools/call` не зависит от лидера. |
| Недоступен Redis | Поды продолжают обслуживать из последнего снапшота; readiness exec-проба (redis-режим) выводит pod из Endpoints, пока TCP к Redis не восстановится. |
| Новый под / HPA scale-up | Стартовая синхронизация из hash → подписка на канал → readiness. Гонки нет: hash — источник истины, Pub/Sub — только дельта. |
| Поды в memory-режиме с replicaCount > 1 | Независимые реестры → рассинхрон после рестартов/HPA. Чарт печатает warning при `helm lint` (`_helpers.tpl: mcp-gateway.multiPodWarning`). |
