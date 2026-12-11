# mcp-gateway — Отчёт недели 2: OAuth 2.1 + реальные микросервисы

## Шаг 0. Версия и API FastMCP

### Определённая версия

- `pyproject.toml`: пин `fastmcp>=2.12,<3` (+ `mcp>=1.0,<2` — в mcp 2.x
  `FastMCP` переименован в `MCPServer`, миграция отложена).
- Коммит `176a973` «fix: совместимость с fastmcp 2.14» → в lock-файле
  разрешена **fastmcp 2.14.x**.

### Подтверждённые сигнатуры (используются в коде)

| API | Где подтверждено | Использование |
| --- | --- | --- |
| `FastMCP.from_openapi(openapi_spec=, client=, name=, route_maps=)` | server.py недели 1 (работает в CI) | корневой сервер + per-service серверы |
| `RouteMap(pattern=/methods=/tags=, mcp_type=MCPType.EXCLUDE/TOOL)` | server.py недели 1 | вынесены в `route_maps.BASE_ROUTE_MAPS` |
| `create_streamable_http_app(server=, streamable_http_path=, stateless_http=True)` | server.py недели 1 | транспорт /mcp |
| `FastMCP(name, auth=AuthProvider)` | публичный API fastmcp 2.x (`fastmcp.server.auth`) | защита resource server'а |
| `fastmcp.server.auth.AuthProvider` (абстр. `verify_token(access_token) -> VerifiedToken \| None`, `handle_auth_error(context, error)`) + `VerifiedToken(token=, claims=, client_id=, scopes=)` | публичный API 2.x | база для `GatewayAuthProvider` |
| `fastmcp.server.dependencies.get_access_token()` → `AccessToken(token, claims, client_id, scopes) \| None` | публичный API 2.x (contextvar заполняет транспорт) | auth-hook в downstream.py, whoami |
| `FastMCP.mount(prefix, server)` | публичный API 2.x | композиция per-service серверов |

⚠️ Пункты auth/dependencies/mount сверены по публичному API fastmcp 2.x
(репозиторий не содержит vendored docs/source установленной версии; проверка
«вживую» — шаг CI: `uv run pytest` поднимает реальный импорт).

### Что переиспользовано из FastMCP (не писали с нуля)

- MCP-транспорт (streamable HTTP, stateless), регистрация инструментов;
- OpenAPI-парсер, резолв `$ref`, pydantic-схемы (`from_openapi`);
- route maps (`RouteMap`/`MCPType`);
- **JWT/Bearer-валидация на транспортном уровне**: `FastMCP(auth=...)` сам
  отдаёт 401 на запросах к `/mcp` и кладёт claims в contextvar — свой ASGI
  middleware НЕ писали (fallback не понадобился, т.к. в 2.14 auth-провайдер есть);
- композиция серверов: `mount(prefix, sub_server)`.

### Кастомный код и почему

| Модуль | Почему кастомный |
| --- | --- |
| `auth.GatewayAuthProvider` | В 2.14 есть готовый `JWTVerifier`, но: (а) нужен доступ к claims для per-service политики; (б) JWKS-кэш с TTL и fallback «kid не найден → все ключи» (rotation); (в) тестируемость без сети (`jwks_fetcher` инъектируется). Наследуемся от `AuthProvider`, т.е. переиспользуем auth-plumbing fastmcp, кастомно только подтверждение JWT под нашу IdP |
| `token_exchange.TokenExchangeClient` | RFC 8693 grant под нашу IdP + Redis/memory-кэш обменных токенов — в fastmcp отсутствует в принципе |
| `ratelimit.RateLimiter` | Distributed fixed-window по client_id (Redis) — кастом |
| `resilience.CircuitBreaker/retry_async` | В fastmcp нет breaker'а; retry только транспортный |
| `service_policy.ServicePolicy` | Per-service audience/scopes/timeout — наша доменная сущность |
| `downstream.make_service_client` | Event hook: Bearer от имени пользователя + scopes по методу |
| `curated_tools.whoami/list_services` | Курированные tools под сценарий |

## Архитектура

```text
Агент (Bearer: aud=mcp-gateway)
        │  POST /mcp (streamable http, stateless)
        ▼
┌─ FastAPI ────────────────────────────────────────────────┐
│  /health /ready                                          │
│  mount("/", create_streamable_http_app(root))            │
│                                                          │
│  root = FastMCP("mcp-gateway", auth=GatewayAuthProvider) │
│    ├─ meta-tools: search/describe/invoke_operation       │
│    ├─ curated: whoami, list_services                     │
│    ├─ mount("/orders",    orders-svc)                    │
│    └─ mount("/customers", customers-svc)                 │
└──────────────────────────────────────────────────────────┘
         │ tool call → contextvar (get_access_token)
         ▼
  per-service httpx client (event hook):
    1. RateLimiter.check(client_id)          [Redis/memory]
    2. scopes = read|write по методу
    3. TokenExchangeClient.get_service_token(
         subject=входящий токен, audience=<сервиса>, scopes)
       └─ Redis-кэш (ключ = sha256(subject)|audience|scopes)
       └─ breaker + retry на обмен
    4. Authorization: Bearer <service-token>
```

### Ключевые свойства

1. **Resource server**: входящий токен проверяется по JWKS IdP (iss/aud/exp,
   RS256 pinning против alg-confusion), 401 отдаёт сам fastmcp.
2. **On-behalf-of**: вниз уходит не общий статический токен, а обменный —
   subject = входящий Bearer пользователя, audience = конкретный сервис.
3. **Per-service токены**: `ServicePolicy.audience` + read/write scopes по
   HTTP-методу; кэш раздельный на (subject, audience, scopes).
4. **Stateless / N реплик**: транспорт stateless; кэш обменных токенов и
   rate limit — в Redis (memory fallback для одной реплики); breaker —
   per-replica (расхождение допустимо, см. tech debt).
5. **Секреты**: `MCP_TOKEN_EXCHANGE_CLIENT_SECRET` только из env/K8s Secret;
   ключ кэша — хэш subject-токена; в логах префикс cache-key + audience/scopes;
   в тестах RSA-пара генерируется в рантайме (detect-secrets не палит);
   `.env.example` — пустой плейсхолдер секрета.

## Тесты недели 2

| Файл | Покрытие |
| --- | --- |
| `test_auth.py` | valid/expired/aud/iss/bad-sig/garbage/no-kid, scopes list vs string, фабрика из Settings |
| `test_token_exchange.py` | поля RFC 8693, Basic-auth, cache hit, TTL=expires_in−leeway, ошибки IdP без утечки subject, ключ кэша |
| `test_ratelimit.py` | memory + FakeRedis ветки, независимость subject'ов |
| `test_resilience.py` | breaker open/half-open/reopen/close, retry backoff и non-transport skip |
| `test_service_policy.py` | YAML, дефолты, валидация name/base_url/audience, дубликаты |
| `test_downstream.py` | Bearer от имени пользователя, read/write scopes по методу, passthrough без контекста, rate limit |
| `test_gateway_composition.py` | from_openapi per service, route maps в sub-сервере, mount в корень, пропуск сервиса без спеки |

## Технический долг / риски

1. **`from_openapi(..., auth=...)`** — kwarg форвардится в конструктор FastMCP;
   если конкретная сборка 2.x не примет — падение на CI, фикс: собрать root
   как `FastMCP(auth=...)` и смонтировать legacy-spec сервер внутрь (1 строка).
2. **Circuit breaker per-replica** — состояние не шарится через Redis.
   Допустимо (каждая реплика независимо щадит IdP), но при N репликах порог
   ошибок эффективнно ×N. Вариант: счётчик неудач в Redis.
3. **Rate limit fixed-window** — граничный всплеск до 2×limit на стыке окон.
   Acceptable для недели 2; вариант — sliding window (ZSET) при необходимости.
4. **`RateLimitedError`** всплывает как ошибка инструмента fastmcp, а не
   через шейпер `format_http_error` (hook живёт в httpx-слое). Кандидат на
   неделю 3: перехват и форматирование в LLM-friendly вид.
5. **Имена смонтированных инструментов** (`orders_get_order` vs префикс с
   `__`) зависят от версии fastmcp — фиксируется тестом композиции.
6. **Redis-кэш обменных токенов хранит значения открытыми** (internal Redis,
   network policy + ACL assumed). Вариант: envelope-шифрование ключом из KMS.
7. **`JWTVerifier` fastmcp не используется намеренно** — если команда решит
   вернуться к нему, `GatewayAuthProvider` заменяется одним конструктором
   (интерфейс `verify_token` тот же).
8. **Миграция mcp 1.x → 2.x** (FastMCP→MCPServer) — по-прежнему отложена,
   пин в pyproject.
