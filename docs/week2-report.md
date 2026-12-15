# mcp-gateway — Отчёт недели 2: OAuth 2.1 + реальные микросервисы

## Шаг 0. Версия и API FastMCP

### Определённая версия

- `pyproject.toml`: пин `fastmcp>=2.12,<3` (+ `mcp>=1.0,<2` — в mcp 2.x
  `FastMCP` переименован в `MCPServer`, миграция отложена).
- В lock-файле разрешена **fastmcp 2.14.x**.

### Подтверждённые сигнатуры (используются в коде)

| API | Где подтверждено | Использование |
| --- | --- | --- |
| `FastMCP.from_openapi(openapi_spec=, client=, name=, route_maps=)` | server.py недели 1 (работает в CI) | корневой сервер + per-service серверы |
| `RouteMap(pattern=/methods=/tags=, mcp_type=MCPType.EXCLUDE/TOOL)` | server.py недели 1 | `route_maps.BASE_ROUTE_MAPS` + `build_service_route_maps(policy)` |
| `create_streamable_http_app(server=, streamable_http_path=, stateless_http=True)` | server.py недели 1 | транспорт /mcp |
| `FastMCP(name, auth=AuthProvider)` | публичный API fastmcp 2.x | защита resource server'а |
| `fastmcp.server.auth.AuthProvider` (`verify_token -> VerifiedToken \| None`, `handle_auth_error`) + `VerifiedToken(token=, claims=, client_id=, scopes=)` | публичный API 2.x | база для `GatewayAuthProvider`; 401/403 через handle_auth_error |
| `fastmcp.server.dependencies.get_access_token()` → contextvar | публичный API 2.x | auth-hook в downstream.py, executor.py, whoami |
| `FastMCP.mount(prefix, server)` | публичный API 2.x | композиция per-service серверов |
| `mcp.tool(name=, description=)(fn)` | meta_tools/curated_tools (CI) | регистрация tools со строгими pydantic-схемами из сигнатур |

## Что переиспользовано из FastMCP (не писали с нуля)

- MCP-транспорт (streamable HTTP, stateless), регистрация инструментов;
- OpenAPI-парсер, резолв `$ref`, pydantic-схемы (`from_openapi`);
- route maps (`RouteMap`/`MCPType`);
- JWT/Bearer-валидация на транспортном уровне: `FastMCP(auth=...)` отдаёт
  401 и кладёт claims в contextvar — свой ASGI middleware не писали;
- композиция серверов: `mount(prefix, sub_server)`.

## Архитектура

```text
Агент (Bearer: aud=mcp-gateway)
        │  POST /mcp (streamable http, stateless)
        ▼
┌─ FastAPI ────────────────────────────────────────────────┐
│  /health  /ready (spec+redis+jwks, кэш TTL)  /metrics    │
│  mount("/", create_streamable_http_app(root))            │
│                                                          │
│  root = FastMCP("mcp-gateway", auth=GatewayAuthProvider) │
│    ├─ meta-tools: search/describe/invoke_operation       │
│    ├─ curated: whoami, list_services                     │
│    ├─ curated billing: find_customer_by_identifier,      │
│    │   get_customer_recent_payments, get_order_status,   │
│    │   search_invoices  (→ DownstreamExecutor)           │
│    ├─ mount("/billing", billing-svc)                     │
│    └─ mount("/crm",     crm-svc)                         │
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
  новый分支 404); устойчивость — `rate_limited`/`insufficient_scopes`/
  `circuit_open`/`request_failed` dict'ами с retry_after.

### Шаг 6 — метрики и устойчивость

- **`metrics.MetricsRegistry`**: counters (`requests_total`, `errors_total`,
  `token_exchange_total`, `token_exchange_errors_total`), latency
  (count/sum/max), gauges (`circuit_breaker` per service). Ключи prometheus-
  style; `GET /metrics` → JSON-снимок.
- Retry только для идемпотентных методов: GET/HEAD — один транспортный retry,
  POST и остальные не повторяются никогда (атем в executor'ах обоих путей).
- Timeout на каждый вызов — из политики сервиса; circuit breaker per-service
  (не глобальный); открытый breaker → dict с `retry_after_seconds`.

### Шаг 7 — /ready

- Проверки: спека + Redis (если настроен) + **JWKS-probe** (если задан
  `MCP_OIDC_JWKS_URL`); результаты кэшируются на `checks_cache_ttl=10s`,
  чтобы K8s-пробы не долбили IdP/Redis.
- Downstream живым вызовом НЕ пингуется: состояние сервисов видно через
  gauge `circuit_breaker` в /metrics (кэшированный статус вместо探针).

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

1. **`from_openapi(..., auth=...)`** — kwarg форвардится в конструктор FastMCP;
   фикс при несовместимости: root `FastMCP(auth=...)` + mount legacy-сервера.
2. **Circuit breaker per-replica** — состояние не шарится через Redis
   (порог эффективнно ×N). Вариант: счётчик неудач в Redis.
3. **Rate limit fixed-window** — всплеск до 2×limit на стыке окон.
4. **Ошибки устойчивости** в hook-пути (`from_openapi` tools) всплывают как
   ошибки инструмента fastmcp; в executor-пути уже dict'и. Кандидат на
   неделю 3: единый middleware/обёртка для обоих путей.
5. **Имена смонтированных инструментов** зависят от версии fastmcp —
   фиксируется тестом композиции.
6. **Redis-кэш обменных токенов хранит значения открытыми** (internal Redis +
   ACL assumed). Вариант: envelope-шифрование ключом из KMS.
7. **`JWTVerifier` fastmcp не используется намеренно** — замена одним
   конструктором при желании команды.
8. **Миграция mcp 1.x → 2.x** — отложена, пин в pyproject.
9. **private_key_jwt/mTLS — заглушки**: интерфейс готов, реализация ждёт стенда.
10. **REQUIRED_SCOPES проверяется на сервисных вызовах и executor'ах**;
    meta-tools его не требуют — кандидат: единый tool-call middleware.
11. **Метрики in-process**: /metrics отдаёт JSON-снимок одной реплики;
    для агрегации нужен Prometheus scrape (ключи уже prom-style) или Redis.
12. **Курированные tools только для billing** — регистрация по имени политики
    (`BILLING_SERVICE_NAME`); обобщение на произвольный сервис — неделя 3.

## Открытые вопросы и проблемы (итерация 5: сценарий B — свой RESP-клиент, PR #3)

Пакет `redis>=5.2` убран из runtime-зависимостей: gateway ходит в Redis своим
минимальным async RESP2-клиентом (`src/mcp_gateway/resp_client.py`, детали —
docs/state-backends.md). Пункты 1–12 техдолга выше сценарием B **не изменились**;
ниже — что добавилось/осталось открытым после PR #3.

### Прогоны и артефакты (закрыть первыми)

1. **`uv.lock` не пересобран.** Ветка собиралась через GitHub API (без shell),
   поэтому в lock-файле осталась старая запись `requires-dist: redis>=5.2.0`
   у пакета mcp-gateway. Действие: `uv lock` (+ `uv sync`) и коммит lock'а —
   иначе `uv sync --frozen` в CI продолжит тянуть пакет redis (работать будет,
   но критерий «redis нет в зависимостях» в lock-артефакте не виден).
2. **`make test` / `make lint` ещё не прогнаны локально** по той же причине
   (нет shell в инструментарии сборки ветки). Ожидание: зелёный CI/локальный
   прогон — формальное условие приёмки сценария B и триггер для E2 (ниже).
3. **Integration-прогон против реального Redis опционален**: тест под маркером
   `redis_integration` скипается без `REDIS_TEST_URL`, а в CI по умолчанию
   Redis нет. Открытый вопрос: добавить ли job с redis-service контейнером в
   CI (покрывает парсер против настоящего сервера, включая RESP3-нюансы
   версии сервера), или оставить opt-in.

### Свой клиент vs redis-py (осознанные ограничения — следить)

4. **Повтор команды после обрыва посреди ответа.** Reconnect — одна попытка с
   повторной отправкой; если команда уже исполнилась сервером, ответ потерян,
   а эффект применён. Worst case для `INCR` — счётчик окна +1 (лимит на одно
   окно строже на единицу). При **таймауте** повтора нет вовсе (команда могла
   исполниться) — открытая развилка: логировать/метриковать такие случаи
   (сейчас только debug-лог `RESP <cmd>`), чтобы видеть деградацию соединения.
5. **`INCR` + `EXPIRE` неатомарны** (как и у redis-py без pipeline): если pod
   умрёт между командами на первом INCR окна, ключ счётчика останется без TTL —
   окно не сбросится, лимит «прилипнет». Варианты: Lua-скрипт/`SET NX EX` +
   `INCR`, либо принять (ключ перестанет расти после конца окна, а новый ключ
   окна создаётся другим window_id — фактический вред ограничен одним ключом).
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

### Конфигурация и объём (отложено осознанно)

9. **E2: pydantic-settings → stdlib dataclass Settings — отложен.** Условие
   ТЗ «делать только если A–D зелёные» проверяется прогоном из п.2; кроме
   того, ~10 тестов конструируют `Settings(_env_file=None, …)` /
   `model_construct` и ловят pydantic `ValidationError` — миграция задевает
   их все и по объёму равна шагам A–D вместе. Кандидат на отдельный PR после
   зелёного прогона; публичные атрибуты Settings при этом не меняются.
10. **Redis-free baseline остаётся дефолтом**: свой клиент ничего не меняет в
    матрице backend'ов (none/memory/redis, off/local/redis) и в запрете
    silent fallback — это зафиксировано в docs/state-backends.md; открытым
    остаётся только операционный вопрос «когда включать redis-backend» из
    недели 2 (общий кэш exchange / точный глобальный лимит).

### Чеклист закрытия

- [ ] `uv lock` + коммит lock'а (п.1);
- [ ] зелёный `make test && make lint` в CI/локально (п.2);
- [ ] решение по CI-job с реальным Redis (п.3);
- [ ] метрика/лог для reconnect и timeout своего клиента (п.4) — кандидат
      недели 3 вместе с observability breaker'а;
- [ ] E2 отдельным PR после зелёного прогона (п.9).