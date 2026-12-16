# mcp-gateway — Отчёт недели 2: OAuth 2.1 + реальные микросервисы

> **Примечание:** отчёт исторический (fastmcp 2.14.7). Проект переведён на fastmcp 3.x (`>=3.2,<4`): `RouteMap`/`MCPType` импортируются из `fastmcp.server.providers.openapi`, `mount(..., namespace=...)`.

> **Актуализировано по текущему состоянию кода (итерация 6).** Отчёт сохраняет
> историю итераций 1–5 и дополнен разделом про hardening-проход, миграцию
> fastmcp 2.14+/pyjwt 2.15 и аудит N1–N20. Текущее состояние: fastmcp 2.14.7,
> `bash scripts/test.sh` зелёный (**226 passed, 3 skipped**), пакет `redis`
> убран из прямых runtime-зависимостей (свой RESP2-клиент). Закрытые пункты
> техдолга и открытых вопросов помечены ✅.

## Шаг 0. Версия и API FastMCP

### Определённая версия

- `pyproject.toml`: пин `fastmcp>=2.12,<3` (+ `mcp>=1.0,<2` — в mcp 2.x
  `FastMCP` переименован в `MCPServer`, миграция отложена).
- В lock-файле разрешена **fastmcp 2.14.x**; фактически используется
  **fastmcp 2.14.7 + pyjwt 2.15.1** (миграция выполнена, см. итерацию 6).

### Подтверждённые сигнатуры (используются в коде)

| API | Где подтверждено | Использование |
| --- | --- | --- |
| `FastMCP.from_openapi(openapi_spec=, client=, name=, route_maps=)` | server.py недели 1 (работает в CI) | корневой сервер + per-service серверы |
| `RouteMap(pattern=/methods=/tags=, mcp_type=MCPType.EXCLUDE/TOOL)` | server.py недели 1 | `route_maps.BASE_ROUTE_MAPS` + `build_service_route_maps(policy)` |
| `create_streamable_http_app(server=, streamable_http_path=, stateless_http=True)` | server.py недели 1 | транспорт /mcp |
| `FastMCP(name, auth=AuthProvider)` | публичный API fastmcp 2.x | защита resource server'а |
| `fastmcp.server.auth.AuthProvider` (`verify_token -> AccessToken \| None`, `handle_auth_error`) + `AccessToken(token=, claims=, client_id=, scopes=)` | публичный API 2.14+ | база для `GatewayAuthProvider`; 401/403 через handle_auth_error. **В 2.14+ `VerifiedToken` переименован в `AccessToken`** |
| `fastmcp.server.dependencies.get_access_token()` → contextvar | публичный API 2.x | auth-hook в downstream.py, executor.py, whoami |
| `FastMCP.mount(server, prefix=...)` | публичный API 2.14+ | композиция per-service серверов. **В 2.14+ порядок аргументов сменился с `mount(prefix, server)`** |
| `mcp.tool(name=, description=)(fn)` | meta_tools/curated_tools (CI) | регистрация tools со строгими pydantic-схемами из сигнатур |

## Что переиспользовано из FastMCP (не писали с нуля)

- MCP-транспорт (streamable HTTP, stateless), регистрация инструментов;
- OpenAPI-парсер, резолв `$ref`, pydantic-схемы (`from_openapi`);
- route maps (`RouteMap`/`MCPType`);
- JWT/Bearer-валидация на транспортном уровне: `FastMCP(auth=...)` отдаёт
  401 и кладёт claims в contextvar — свой ASGI middleware не писали;
- композиция серверов: `mount(sub_server, prefix=...)` (сигнатура 2.14+).

## Архитектура

```text
Агент (Bearer: aud=mcp-gateway)
        │  POST /mcp (streamable http, stateless)
        ▼
┌─ FastAPI ────────────────────────────────────────────────┐
│  /health  /ready (503 при not_ready)  /metrics           │
│  mount("/", create_streamable_http_app(root))            │
│                                                          │
│  root = FastMCP("mcp-gateway", auth=GatewayAuthProvider) │
│    ├─ meta-tools: search/describe/invoke_operation       │
│    ├─ curated: whoami, list_services                     │
│    ├─ curated billing: find_customer_by_identifier,      │
│    │   get_customer_recent_payments, get_order_status,   │
│    │   search_invoices  (→ DownstreamExecutor)           │
│    ├─ mount: billing-svc @ /billing                      │
│    └─ mount: crm-svc     @ /crm                          │
└──────────────────────────────────────────────────────────┘
         │ tool call → contextvar (get_access_token)
         ▼
  DownstreamExecutor / per-service httpx hook:
    1. REQUIRED_SCOPES: caller имеет ≥1 из обязательных?
    2. RateLimiter.check(client_id)      [Redis/memory, ns=сервис]
    3. scopes = read|write по методу
    4. TokenExchangeClient.get_service_token(
         subject=входящий токен, audience=<сервиса>, scopes)
       └─ Redis-кэш (sha256(subject)|audience|scopes,
          TTL=min(expires_in−leeway, MCP_TOKEN_CACHE_MAX_TTL))
       └─ breaker + retry (transport/5xx IdP) на обмен
    5. Authorization: Bearer <service-token> + скрытые
       X-Tenant-ID / X-API-Version / X-Request-ID
```

> **Актуально (N2):** `invoke_operation` больше не получает «голый» httpx-клиент —
> при настроенном token exchange legacy-спека оборачивается в `ServicePolicy`
> (`name="legacy"`, `base_url` из `servers[0]`) и клиент строится через
> `make_service_client`, т.е. meta-tools идут через тот же пайплайн
> scopes → rate limit → exchange → breaker. Без `MCP_LEGACY_AUDIENCE` при
> настроенном exchange — fail closed (actionable error-dict), не анонимный вызов.

## Итерация 2 (шаги 1–4): закрытые пробелы

### Шаг 1 — `MCP_REQUIRED_SCOPES` + проверка в auth-hook'е до exchange
(`InsufficientScopesError` с actionable-текстом без утечки токена).

### Шаг 2 — token exchange
- `requested_token_type` в форме обмена (полный RFC 8693);
- стратегии client auth: `BasicClientAuth`/`PostClientAuth` + заглушки
  `PrivateKeyJwtClientAuth`/`MtlsClientAuth`, конфиг
  `MCP_TOKEN_EXCHANGE_CLIENT_AUTH`;
- маппинг ошибок IdP (invalid_grant/invalid_scope/unauthorized_client/
  invalid_target/unsupported_grant_type) в LLM-friendly текст;
- `RetryableTokenExchangeError` для 5xx — retry по типу, attempts из политики;
- TTL кэша `min(expires_in − leeway, MCP_TOKEN_CACHE_MAX_TTL)`.

### Шаг 3 — per-service policy
- `expose_destructive`, `rate_limit_per_minute`, `api_version` в политике;
- `RateLimiter(namespace=...)`; `services.example.yaml` (обезличенный).

### Шаг 4 — from_openapi + mount
- `build_service_route_maps(policy)` (DELETE под флагом expose_destructive);
- per-service rate limiter через фабрику в `mount_services/create_app`.

## Итерация 3 (шаги 5–8): курированные tools, метрики, ready, тесты

### Шаг 5 — курированные tools первого реального сервиса (billing)

- **`executor.DownstreamExecutor`** — вариант Б из ТЗ: явные per-request
  вызовы. Auth-контекст берётся из fastmcp contextvar на каждый вызов;
  Authorization передаётся per-request (не через hook и не глобальной
  переменной) → общий httpx-клиент безопасен, токены пользователей не
  смешиваются. Пайплайн: required scopes → rate limit → exchange через
  breaker+retry → HTTP с timeout.
- **`billing_tools.register_billing_tools`** — 4 tools:
  `find_customer_by_identifier`, `get_customer_recent_payments` (2 эндпоинта),
  `get_order_status` (2 эндпоинта + graceful degradation), `search_invoices`.
- Скрытые параметры не в схеме: `X-Tenant-ID` из claims токена,
  `X-API-Version` из политики, `X-Request-ID` генерит executor.
- Шейпинг: `shape_response` (limit/fields/max_chars → truncated/hint);
  проекция полей отсекает «внутренние» поля billing'а.
- Ошибки: 400/401/403/**404**/422/5xx → actionable-dict (`format_http_error`,
  новая ветка 404); устойчивость — `rate_limited`/`insufficient_scopes`/
  `circuit_open`/`request_failed` dict'ами с retry_after.

### Шаг 6 — метрики и устойчивость

- **`metrics.MetricsRegistry`**: counters (`requests_total`, `errors_total`,
  `token_exchange_total`, `token_exchange_errors_total`), latency
  (count/sum/max), gauges (`circuit_breaker` per service). Ключи prometheus-
  style; `GET /metrics` → JSON-снимок.
- Retry только для идемпотентных методов: GET/HEAD — один транспортный retry,
  POST и остальные не повторяются никогда (в executor'ах обоих путей).
- Timeout на каждый вызов — из политики сервиса; circuit breaker per-service
  (не глобальный); открытый breaker → dict с `retry_after_seconds`.

### Шаг 7 — /ready

- Проверки: спека загружена **или сервисы реально смонтированы** + Redis
  (если настроен) + **JWKS-probe** (если задан `MCP_OIDC_JWKS_URL`);
  результаты кэшируются на `checks_cache_ttl=10s`, чтобы K8s-пробы не
  долбили IdP/Redis.
- **HTTP-статус (N1):** `ready` → 200, `not_ready` → **503** — K8s httpGet-проба
  смотрит только на статус-код. Кэшируются и результат, и статус. `/health`
  всегда 200 (liveness).
- **Готовность по факту монтирования (N8):** `services_ready` считается по
  числу смонтированных сервисов (`gateway_mounted_count`), а не по наличию
  YAML-политик: все спеки битые и legacy-спеки нет → 503.
- **Параллельные пробы (N17):** `asyncio.Lock` + double-check — одновременные
  `/ready` не запускают проверки повторно.
- Downstream живым вызовом НЕ пингуется: состояние сервисов видно через
  gauge `circuit_breaker` в /metrics (кэшированный статус вместо живой пробы).

### Шаг 8 — тесты (матрица сценариев ТЗ)

| # | Сценарий | Где покрыт |
| --- | --- | --- |
| 1 | Валидный JWT → доступ | test_auth.py |
| 2 | Невалидный iss/aud/exp → 401 | test_auth.py |
| 3 | Недостаточно scopes → 403 | test_auth.py (handle_auth_error) + test_authz_hardening.py (InsufficientScopesError) |
| 4 | Exchange с правильной audience/scopes | test_token_exchange.py, test_downstream.py |
| 5 | Нет passthrough входящего токена | test_curated_tools.py (`Bearer svc::user-token-A`), test_log_redaction.py |
| 6 | Два пользователя — свои токены | test_curated_tools.py (subjects/auth-заголовки раздельные) |
| 7 | Ключ кэша по sub/audience/scopes | test_token_exchange.py |
| 8 | TTL ≤ exp токена | test_token_exchange.py (leeway + max_cache_ttl) |
| 9 | Rate limit срабатывает | test_ratelimit.py, test_downstream.py, namespace в test_authz_hardening.py |
| 10 | Breaker open после fail_max / close после reset | test_resilience.py |
| 11 | Логи без Authorization/токенов/секрета | **test_log_redaction.py** (caplog DEBUG, маркеры-секреты) |
| 12 | Route maps исключают /internal и destructive | test_route_maps.py, test_authz_hardening.py |
| 13 | Курированный tool: truncated/hint | test_curated_tools.py (30 элементов → 5 + hint) |
| 14 | 422 → понятная ошибка для LLM | test_curated_tools.py (validation_failed + server_detail) |

Дополнительно: метрики executor'а (test_metrics.py), ready-кэш и JWKS-probe
(test_health.py), регистрация tools на FastMCP и скрытые параметры в схемах
(test_curated_tools.py).

### Dev-стенд

`scripts/dev_services.py --name billing` — мок первого реального сервиса:
поиск клиентов, карточка+платежи, заказ+события, поиск счетов; 404 на
неизвестные id; «внутренние» поля в ответах — чтобы проекция шейпера была
видна в smoke.

## Итерация 4 (шаг 9): локальная проверка и документация

### `scripts/check_auth_flow.py` (`make check-auth`)

End-to-end проверка auth flow **в одном процессе**, без внешних сервисов,
Docker и реальных секретов:

- mock IdP — `dev_idp.DevIdP` (JWKS + token exchange; RSA-пара генерируется
  в памяти процесса);
- mock billing — FastAPI внутри скрипта с эхом decoded claims обменного
  токена (`aud/scope/sub/token_prefix`) — видно, что вниз ушёл обменный
  токен, а не входящий;
- gateway — `create_app()` c env-конфигом и временным `services.yaml`
  (billing → mock, audience `api://billing`).

Проверки: `/ready`; **401 без Bearer**; billing-tools в tools/list;
`find_customer_by_identifier` (1 запись, truncated=false);
`get_customer_recent_payments` (5 платежей через 2 downstream-эндпоинта);
downstream получил токен с `aud=api://billing`, `scope=billing.read`,
`sub=user-42` и **другим token_prefix** (нет passthrough). Вывод —
redacted-отчёт (scopes, audience, число записей; токены только префиксами).

### `docs/auth.md`

Схема auth flow, таблица «какой токен где используется», обоснование
отсутствия token passthrough (audience RFC 8707 + сужение scopes +
изоляция пользователей), детали валидации JWT, требования к IdP и клиенту
gateway'а, чеклист добавления нового микросервиса, гигиена секретов/логов
и ограничения текущей версии.

### Прочее

- `Makefile`: target `check-auth`;
- `billing_tools.get_customer_recent_payments`: убрана мёртвая ветка if/else
  (обе возвращали одинаковый dict);
- README: секции про check_auth_flow и docs/auth.md, обновлённое дерево
  проекта.

## Технический долг / риски

> Статусы актуализированы после hardening-прохода и аудита N1–N20 (итерация 6).
> Закрытые пункты помечены ✅ и оставлены для истории.

1. ✅ **`from_openapi(..., auth=...)`** — kwarg форвардится в конструктор FastMCP;
   на fastmcp 2.14.7 работает (миграция выполнена, тесты зелёные). Запасной
   вариант при несовместимости: root `FastMCP(auth=...)` + mount legacy-сервера.
2. **Circuit breaker per-replica** — состояние не шарится через Redis
   (порог эффективно ×N). Вариант: счётчик неудач в Redis.
3. **Rate limit fixed-window** — всплеск до 2×limit на стыке окон.
4. **Ошибки устойчивости** в hook-пути (`from_openapi` tools) всплывают как
   ошибки инструмента fastmcp; в executor-пути уже dict'и (включая
   `rate_limit_backend_unavailable` при fail_closed, N6). Кандидат на
   неделю 3: единый middleware/обёртка для обоих путей.
5. **Имена смонтированных инструментов** зависят от версии fastmcp —
   фиксируется тестом композиции.
6. **Redis-кэш обменных токенов хранит значения открытыми.** Частично закрыто
   (N14): warning на старте при `backend=redis` без TLS + docs/state-backends.md
   требует ACL/TLS (`rediss://`)/сетевую изоляцию. Plaintext остаётся;
   envelope-шифрование ключом из KMS — по-прежнему кандидат.
7. **`JWTVerifier` fastmcp не используется намеренно** — замена одним
   конструктором при желании команды.
8. **Миграция mcp 1.x → 2.x** — отложена, пин в pyproject.
9. **private_key_jwt/mTLS — заглушки**: интерфейс готов, реализация ждёт стенда.
10. ✅ **REQUIRED_SCOPES на meta-tools** — закрыто (N2): `invoke_operation`
    при настроенном exchange идёт через `make_service_client` и проверяет
    required_scopes/rate limit/exchange/breaker. Dev-mode (без exchange)
    сохраняет задокументированный passthrough.
11. **Метрики in-process**: /metrics отдаёт JSON-снимок одной реплики;
    для агрегации нужен Prometheus scrape (ключи уже prom-style) или Redis.
12. **Курированные tools только для billing** — регистрация по имени политики
    (`BILLING_SERVICE_NAME`); обобщение на произвольный сервис — неделя 3.

## Открытые вопросы и проблемы (итерация 5: сценарий B — свой RESP-клиент, PR #3)

Пакет `redis>=5.2` убран из runtime-зависимостей: gateway ходит в Redis своим
минимальным async RESP2-клиентом (`src/mcp_gateway/resp_client.py`, детали —
docs/state-backends.md). Сам сценарий B пункты 1–12 техдолга выше **не менял**
(часть из них позже закрыта итерацией 6: ✅ #1, #6 частично, #10); ниже — что
добавилось/осталось открытым после PR #3, с актуальными статусами.

### Прогоны и артефакты

1. ✅ **`uv.lock` пересобран.** В `requires-dist` пакета `mcp-gateway` записи
   `redis>=5.2.0` больше нет — пакет `redis` убран из прямых runtime-зависимостей.
   В lock он остаётся только **транзитивно через fastmcp** (fakeredis/
   burner-redis/py-key-value-aio), не как наша зависимость.
2. ✅ **`make test` / `make lint` прогнаны локально, зелёные.** `bash
   scripts/test.sh` (ruff check + ruff format + mypy strict + pytest):
   **226 passed, 3 skipped** после аудита N1–N20 (итерация 6). Условие приёмки
   сценария B выполнено; триггер для E2 (п.9) снят.
3. **Integration-прогон против реального Redis опционален**: тест под маркером
   `redis_integration` скипается без `REDIS_TEST_URL`, а в CI по умолчанию
   Redis нет. Открытый вопрос: добавить ли job с redis-service контейнером в
   CI (покрывает парсер против настоящего сервера, включая RESP3-нюансы
   версии сервера), или оставить opt-in.

### Свой клиент vs redis-py (осознанные ограничения — следить)

4. ✅ **Повтор команды после обрыва посреди ответа — закрыт (N5).** Повтор
   допустим только для идемпотентных чтений (`GET/TTL/PING`) либо если ошибка
   произошла **до** отправки (сбой connect/write/drain). Записи
   (`INCR/SET/DEL/EXPIRE`), ушедшие в сокет, не повторяются → `INCR` не
   удваивает счётчик окна. При таймауте повтора нет. Осталось открытым:
   метрика reconnect/timeout для наблюдаемости деградации соединения
   (сейчас debug-лог `RESP <cmd>`) — кандидат недели 3.
5. ✅ **`INCR` + `EXPIRE` неатомарны — закрыт (N5).** Лимитер создаёт ключ через
   `SET key 0 EX <window+1> NX`, затем `INCR`: TTL гарантирован атомарно с
   момента создания, «вечных» ключей без TTL не бывает даже при обрыве между
   созданием и INCR. Раунд-трип `TTL` убран — `retry_after` считается локально
   от границы окна (`window - time.time() % window`).
6. **TLS только `ssl.create_default_context()`**: self-signed CA и mTLS до
   Redis не настраиваются. Триггер для доработки: появление `rediss://` с
   внутренним CA в бою → `ssl.SSLContext(ca_certs=/client_cert)` из env.
7. **Нет cluster/MOVED-редиректов, пайплайнов, pub/sub.** Приемлемо, пока
   Redis — один инстанс/sentinel за прокси. Если профиль вырастет (несколько
   команд на вызов, cluster) — замена на redis-py снова одна фабрика
   (`RespClient.from_url` → `redis.asyncio.from_url`), контракты не меняются.
8. **`/ready` создаёт новое соединение на пробу** (ping + aclose, без
   keep-alive). При `checks_cache_ttl=10s` это ≤6 подключений/мин на реплику —
   приемлемо; открытая опция: переиспользовать клиент бэкендов для readiness.
   Добавлено в итерации 6: `/ready` отдаёт 503 при not_ready (N1), готовность
   по факту монтирования (N8), `asyncio.Lock` от параллельных проб (N17).

### Конфигурация и объём (отложено осознанно)

9. **E2: pydantic-settings → stdlib dataclass Settings — по-прежнему отложен.**
   Условие ТЗ «делать только если A–D зелёные» теперь выполнено (п.2 закрыт),
   но миграция не входит в объём аудита N1–N20. После итерации 6 число тестов,
   конструирующих `Settings(_env_file=None, …)` / `model_construct` и ловящих
   pydantic `ValidationError`, выросло (добавлены N12/N19) — миграция задевает
   их все и по объёму равна шагам A–D вместе. Кандидат на отдельный PR;
   публичные атрибуты Settings при этом не меняются.
10. **Redis-free baseline остаётся дефолтом**: свой клиент ничего не меняет в
    матрице backend'ов (none/memory/redis, off/local/redis) и в запрете
    silent fallback — это зафиксировано в docs/state-backends.md; открытым
    остаётся только операционный вопрос «когда включать redis-backend» из
    недели 2 (общий кэш exchange / точный глобальный лимит).

### Чеклист закрытия

- [x] `uv lock` + коммит lock'а (п.1) — redis убран из прямых зависимостей;
- [x] зелёный `make test && make lint` локально (п.2) — 226 passed, 3 skipped;
- [ ] решение по CI-job с реальным Redis (п.3);
- [x] no-retry записей + атомарный TTL своего клиента (п.4/п.5, N5);
- [ ] метрика reconnect/timeout своего клиента (остаток п.4) — кандидат
      недели 3 вместе с observability breaker'а;
- [ ] E2 отдельным PR (п.9) — триггер «зелёный прогон» снят, объём не изменился.

## Итерация 6: hardening, миграция fastmcp 2.14+ и аудит N1–N20

### Hardening-проход (до аудита)

Точечные фиксы безопасности/устойчивости без смены публичных контрактов:

- **whitelist `jwt_algorithm`** — только асимметричные RS*/ES*; запрет `none`
  и HS* (защита от Algorithm Confusion);
- **JWKS storm backoff** — при сбое fetch'а кэш не дёргает IdP на каждом
  запросе (короткий backoff, в т.ч. на холодном старте с пустым кэшем);
- **TTL/leeway-баг кэша** — почти истёкший токен (`expires_in ≤ leeway`) больше
  не кэшируется на 30s: TTL = `max(1, expires_in − leeway)`;
- **error redaction** — сырое тело ответа IdP не попадает в сообщение ошибки
  (только поля `error`/`error_description`);
- **O(1) LRU-eviction** — `MemoryTTLCache`/`LocalTokenBucketRateLimiter` на
  `OrderedDict` вместо O(N) `min(...)`;
- **race condition circuit breaker** — переходы состояний и учёт ошибок под
  `asyncio.Lock`, в half_open ровно один probe.

### Миграция fastmcp 2.14+ / pyjwt 2.15

- `VerifiedToken` → **`AccessToken`** (`fastmcp.server.auth`);
- `FastMCP.mount(prefix, server)` → **`mount(server, prefix=...)`**;
- auth-middleware fastmcp 2.14+ (401 без Bearer, проброс `AccessToken` в
  contextvar) включается только при явном `auth=` в
  `create_streamable_http_app(...)` — без него `/mcp` оставался открытым;
- `AuthProvider.__init__` требует вызова `super().__init__()`;
- `RouteMap.methods` типизирован как `list[HttpMethod]`;
- `pyjwt.algorithms.RSAAlgorithm.from_jwk` принимает только `RSAPublicKey`.

### Аудит N1–N20 (точечные фиксы, без новых зависимостей)

Принцип сохранён: **никаких silent fallback** — деградация при runtime-сбоях
явная (лог + метрика + конфигурируемая политика). Каждое исправление помечено
в коде `# FIX(N<номер>)`. Новые параметры только опциональные — обратная
совместимость `register_meta_tools`/`create_server`/`mount_services`/
`RespClient` сохранена.

| N | Приоритет | Суть | Где |
| --- | --- | --- | --- |
| N1 | P0 | `/ready` → **503** при `not_ready` (кэш результата+статуса); `/health` всегда 200 | health.py |
| N2 | P0 | `invoke_operation` через auth-пайплайн (legacy `ServicePolicy` + `make_service_client`); fail closed без `MCP_LEGACY_AUDIENCE` | server.py, meta_tools.py, config.py |
| N3 | P0 | исключённые пути/методы не попадают в индекс meta-tools (общие хелперы с route maps) | route_maps.py, index.py |
| N4 | P0 | path-параметры кодируются `quote(..., safe="")`; проверка незаменённых `{placeholder}` | meta_tools.py, billing_tools.py |
| N5 | P1 | атомарный `SET … NX EX` + `INCR` (TTL с момента создания); no-retry записей, ушедших в сокет | backends.py, resp_client.py |
| N6 | P1 | сбой Redis не валит gateway: кэш → warning+метрика+прямой exchange; лимитер `MCP_RATE_LIMIT_ON_ERROR=fail_closed\|fail_open` | token_exchange.py, ratelimit.py, config.py |
| N7 | P1 | cleanup-стек: все per-service/executor/внутренние httpx-клиенты закрываются при shutdown | server.py, services_server.py, billing_tools.py |
| N8 | P1 | `services_ready` по факту монтирования (`gateway_mounted_count`), а не наличия YAML | server.py |
| N9 | P2 | неизвестный `kid` → один `force_refresh` JWKS (rate-limit ≥10s от шторма kid) | auth.py |
| N10 | P2 | кап `max_chars` и на error-пути; тело >1 МБ не парсится целиком | shaping.py, meta_tools.py |
| N11 | P2 | Redis ACL: `username` в URL → двухаргументный `AUTH username password` | resp_client.py |
| N12 | P2 | fail-fast валидация политик (timeout/retries/breaker/rate_limit/base_url/name) | service_policy.py |
| N13 | P2 | `page_limit` клампится 1..100 (общий `clamp`), `None` явно | utils.py, meta_tools.py, billing_tools.py |
| N14 | P3 | docs: токены в Redis plaintext → ACL/TLS/изоляция; warning при `backend=redis` без TLS | backends.py, docs/state-backends.md, runbook.md |
| N15 | P3 | 429 IdP → retryable; `Retry-After` в формате HTTP-date | token_exchange.py, shaping.py |
| N16 | P3 | не-dict payload / нечисловой `expires_in` → понятная ошибка без сырого тела | token_exchange.py |
| N17 | P3 | `_CheckCache`: `asyncio.Lock` + double-check от параллельных проб | health.py |
| N18 | P3 | hint добавляется до проверки капа | shaping.py |
| N19 | P3 | `auth_enabled` + JWKS, но пуст `oidc_issuer_url` → fail-fast | config.py |
| N20 | P3 | лимит размера спеки 10 МБ (файл и URL) до парсинга | spec_loader.py |

### Новые переменные окружения

- `MCP_LEGACY_AUDIENCE` — audience обменного токена legacy-сервиса; без неё при
  настроенном exchange `invoke_operation` fail closed (N2);
- `MCP_LEGACY_SCOPES_READ` / `MCP_LEGACY_SCOPES_WRITE` (дефолт `read`/`write`);
- `MCP_RATE_LIMIT_ON_ERROR` — `fail_closed` (дефолт) | `fail_open` (N6).

Документированы в `.env.example`, `deploy/k8s/01-configmap.yaml`, Helm
`values.yaml` + `templates/configmap.yaml`, таблице README. Пробники Helm
остались `httpGet` (видят 503 от `/ready`).

### Тесты и приёмка

- Новый `tests/test_audit_fixes.py` — по блоку на каждую находку N1–N20;
  обновлены тесты, asserting старое поведение (`/ready` 200→503, issuer,
  заглушки `SET … NX EX`, reconnect на идемпотентном чтении).
- **`bash scripts/test.sh` зелёный: 226 passed, 3 skipped** (ruff check +
  ruff format + mypy strict + pytest).
- `scripts/check_auth_flow.py` — все 7 проверок auth flow end-to-end пройдены.
- Критерии: `/ready` 503 при любом `not_ready`; `invoke_operation` через
  scopes → rate limit → exchange → breaker; исключённые пути/методы закрыты во
  всех meta-tools; обрыв Redis не оставляет вечных ключей и не удваивает INCR;
  все созданные клиенты закрываются при shutdown.