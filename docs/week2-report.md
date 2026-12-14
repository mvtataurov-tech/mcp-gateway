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
| `RouteMap(pattern=/methods=/tags=, mcp_type=MCPType.EXCLUDE/TOOL)` | server.py недели 1 | вынесены в `route_maps.BASE_ROUTE_MAPS` + `build_service_route_maps(policy)` |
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
| `ratelimit.RateLimiter` | Distributed fixed-window по client_id (+namespace сервиса) (Redis) — кастом |
| `resilience.CircuitBreaker/retry_async` | В fastmcp нет breaker'а; retry только транспортный |
| `service_policy.ServicePolicy` | Per-service audience/scopes/timeout/expose_destructive/rate limit — наша доменная сущность |
| `downstream.make_service_client` | Event hook: required scopes + Bearer от имени пользователя + scopes по методу |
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
│    ├─ mount("/billing", billing-svc)                     │
│    └─ mount("/crm",     crm-svc)                         │
└──────────────────────────────────────────────────────────┘
         │ tool call → contextvar (get_access_token)
         ▼
  per-service httpx client (event hook):
    1. REQUIRED_SCOPES: caller имеет ≥1 из обязательных?
    2. RateLimiter.check(client_id)          [Redis/memory, ns=сервис]
    3. scopes = read|write по методу
    4. TokenExchangeClient.get_service_token(
         subject=входящий токен, audience=<сервиса>, scopes)
       └─ Redis-кэш (ключ = sha256(subject)|audience|scopes,
          TTL = min(expires_in−leeway, MCP_TOKEN_CACHE_MAX_TTL))
       └─ breaker + retry (transport + 5xx IdP) на обмен
    5. Authorization: Bearer <service-token>
```

### Ключевые свойства

1. **Resource server**: входящий токен проверяется по JWKS IdP (iss/aud/exp/nbf,
   RS256 pinning против alg-confusion), 401 отдаёт сам fastmcp; scopes для
   вызова tools дополнительно проверяются в auth-hook'е (`MCP_REQUIRED_SCOPES`).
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
   `.env.example` и `services.example.yaml` — без секретов.

## Итерация 2 (шаги 1–4): закрытые пробелы

После сверки ветки с ТЗ найдены и закрыты следующие пробелы:

### Шаг 1 (защита MCP-сервера)
- **`MCP_REQUIRED_SCOPES`** — scopes, обязательные для вызова tools. Проверяются
  в auth-hook'е per-service клиента ДО token exchange; при нехватке —
  `InsufficientScopesError` с actionable-текстом (какие scopes нужны / что есть,
  без утечки токена). Парсинг comma-separated env — `field_validator`.

### Шаг 2 (token exchange)
- В форму обмена добавлен **`requested_token_type=urn:...:access_token`**
  (полное соответствие RFC 8693).
- **Стратегии аутентификации клиента к IdP**: `ClientAuthenticator` protocol +
  `BasicClientAuth` (дефолт), `PostClientAuth` (dev), заглушки
  `PrivateKeyJwtClientAuth`/`MtlsClientAuth` с понятными NotImplementedError;
  конфиг `MCP_TOKEN_EXCHANGE_CLIENT_AUTH`, фабрика `make_client_authenticator`.
- **Маппинг ошибок IdP** (`invalid_grant` / `invalid_scope` /
  `unauthorized_client` / `invalid_target` / `unsupported_grant_type`) в
  LLM-friendly текст с подсказкой, без токенов и stacktrace.
- **Retry на 5xx IdP**: `RetryableTokenExchangeError` (подкласс) — retry_async
  повторяет только его и транспортные ошибки, attempts ограничен политикой
  сервиса (не бесконечно), backoff экспоненциальный.
- **Потолок TTL кэша**: `min(expires_in − leeway, MCP_TOKEN_CACHE_MAX_TTL)`;
  in-memory fallback теперь явно логирует предупреждение «not production-ready».

### Шаг 3 (per-service auth policy)
- `ServicePolicy`: **`expose_destructive`** и **`rate_limit_per_minute`**
  (+ парсинг YAML, дефолты False/None).
- `RateLimiter(namespace=...)`: ключ счётчика = namespace(сервис) + client_id —
  лимиты разных сервисов не засчитываются друг другу.
- **`services.example.yaml`** в корне: обезличенные billing/crm, секретов нет
  (client secret — только env/K8s Secret).

### Шаг 4 (from_openapi + mount)
- **`build_service_route_maps(policy)`**: пока `expose_destructive=false`,
  DELETE исключается наряду с TRACE/OPTIONS; `/internal|/admin|/health` и
  длинный хвост — всегда exclude. Sub-серверы строят route maps из политики,
  а не из глобального списка.
- **Per-service rate limiter** через `rate_limiter_factory` в
  `mount_services`/`create_server`/`create_app`: лимит из политики или
  глобальный дефолт, namespace = имя сервиса, один общий Redis-клиент.

### Тесты итерации 2

| Файл | Покрытие |
| --- | --- |
| `test_token_exchange.py` (расширен) | requested_token_type; client_secret_post в теле без Basic-заголовка; маппинг invalid_scope; retryable-флаг 5xx vs 4xx; потолок max_cache_ttl; фабрика стратегий |
| `tests/test_authz_hardening.py` (новый) | route maps expose_destructive true/false; новые поля политик + дефолты; namespace изолирует счётчики rate limit; required scopes: deny до exchange и happy path |

## Тесты недели 2

| Файл | Покрытие |
| --- | --- |
| `test_auth.py` | valid/expired/aud/iss/bad-sig/garbage/no-kid, scopes list vs string, фабрика из Settings |
| `test_token_exchange.py` | поля RFC 8693, Basic/post-auth, cache hit, TTL=expires_in−leeway и потолок, ошибки IdP без утечки subject, ключ кэша |
| `test_ratelimit.py` | memory + FakeRedis ветки, независимость subject'ов |
| `test_resilience.py` | breaker open/half-open/reopen/close, retry backoff и non-transport skip |
| `test_service_policy.py` | YAML, дефолты, валидация name/base_url/audience, дубликаты |
| `test_authz_hardening.py` | expose_destructive route maps, required scopes, namespace rate limit |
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
4. **`RateLimitedError`/`InsufficientScopesError`** всплывают как ошибка
   инструмента fastmcp, а не через шейпер `format_http_error` (hook живёт в
   httpx-слое). Кандидат на неделю 3: перехват и форматирование в
   LLM-friendly вид.
5. **Имена смонтированных инструментов** (`billing_get_invoice` vs префикс с
   `__`) зависят от версии fastmcp — фиксируется тестом композиции.
6. **Redis-кэш обменных токенов хранит значения открытыми** (internal Redis,
   network policy + ACL assumed). Вариант: envelope-шифрование ключом из KMS.
7. **`JWTVerifier` fastmcp не используется намеренно** — если команда решит
   вернуться к нему, `GatewayAuthProvider` заменяется одним конструктором
   (интерфейс `verify_token` тот же).
8. **Mиграция mcp 1.x → 2.x** (FastMCP→MCPServer) — по-прежнему отложена,
   пин в pyproject.
9. **private_key_jwt/mTLS — заглушки**: интерфейс `ClientAuthenticator` готов,
   реализация ждёт тестового стенда с JWKS клиента и mTLS-терминацией.
10. **REQUIRED_SCOPES проверяется только на сервисных вызовах** (auth-hook
    per-service клиента); meta-tools/curated tools его не требуют — кандидат
    на неделю 3: единый middleware/обёртка tool-вызова.
