# mcp-gateway

MCP-сервер для интеграции внутренних микросервисов компании с LLM-агентами:
шлюз, который превращает OpenAPI-спеки сервисов в MCP-инструменты и пропускает
вызовы агентов **от имени пользователя** (on-behalf-of), не выдавая вниз общий
статический токен.

- Читает OpenAPI-спеки внутренних сервисов и динамически создаёт MCP-инструменты
  через **`FastMCP.from_openapi`** (парсинг спеки, резолв `$ref` и генерацию схем
  делает fastmcp — своего парсера нет).
- Прямыми инструментами становятся только эндпоинты с тегом `agent`; длинный хвост
  доступен через meta-tools (`search_operations` / `describe_operation` /
  `invoke_operation`) и курированные tools (`whoami` / `list_services`, billing).
- **OAuth 2.1 resource server**: входящий Bearer валидируется по JWKS IdP
  (iss/aud/exp), защиту на транспортном уровне делает fastmcp (`FastMCP(auth=...)`).
- **On-behalf-of вызовы вниз**: каждый сервис получает обменный токен
  (RFC 8693) с правильной audience и read/write scopes — не общий статический.
- Per-service sub-серверы монтируются в корень через `FastMCP.mount`.
- **Redis — опциональный backend, не зависимость**: token cache
  (`none|memory|redis`), rate limit (`off|local|redis`), circuit breaker local
  per-pod. Redis-free baseline (memory/local) работает полностью без него;
  `/ready` проверяет Redis только при явном `backend=redis`. Свой минимальный
  async RESP2-клиент (`resp_client.py`) — пакета `redis` в зависимостях нет.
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
- `fastmcp` 3.x (`>=3.2,<4`) и `mcp` 1.x. Ветка 2.x имела открытые CVE (в т.ч. `diskcache`); при апгрейде используйте `fastmcp.server.providers.openapi` и `mount(..., namespace=...)`, `list_tools()` вместо `get_tools()`.

## Установка и запуск

```bash
make install   # uv sync (проект + dev-группа)
make dev       # локальный запуск (нужен источник спеки)
```

### Эндпоинты

| Путь | Назначение |
| --- | --- |
| `/mcp` | Streamable HTTP транспорт MCP (stateless, Bearer-защита) |
| `GET /health` | Liveness probe (процесс; Redis никогда не проверяет — иначе рестарт Redis ронял бы pod'ы по liveness) |
| `GET /ready` | Readiness probe: спека загружена/сервисы смонтированы + circuit breaker'ы (503 при любом open) + JWKS; Redis — только при backend=redis. **HTTP 503 при `not_ready`**, 200 при `ready` — K8s httpGet-проба видит статус-код |
| `GET /metrics` | JSON-снимок in-process метрик: counters / latency / gauges (включая состояние circuit breaker'ов) |

## Как это работает

```text
Агент ──Bearer(aud=mcp-gateway)──▶ /mcp
        fastmcp auth-middleware: 401 без Bearer; GatewayAuthProvider.verify_token
        (JWKS IdP: kty=RSA-фильтр, RS256-pin, iss/aud/exp + leeway) → claims в contextvar

tool call (per-service hook / DownstreamExecutor):
        1. REQUIRED_SCOPES gate — хотя бы один обязательный scope gateway'а
        2. Rate limit по ключу вызывающего: client_id → sub:<sub> → ip:<addr>
           [off|local|redis; redis = атомарный Lua EVAL INCR+EXPIRE]
        3. Scopes по методу: GET/HEAD → scopes_read, остальные → scopes_write
        4. TokenExchangeClient(subject=входящий токен, audience=<сервиса>)
           через circuit breaker + retry; tenant из claims — в ключ кэша
        5. TokenCache none/memory/redis (ключ = hash(sub/client_id|audience|scopes|tenant))
        → Authorization: Bearer <service-token> на запрос к сервису
```

Без `MCP_OIDC_JWKS_URL` сервер стартует в dev-mode без Bearer-защиты
(требует явного `MCP_DEV_MODE=true`, иначе fail fast). Без
`MCP_TOKEN_EXCHANGE_*` вызовы сервисам идут без Bearer (passthrough).

Полная схема auth flow, таблица токенов, настройка IdP и чеклист добавления
микросервиса — [`docs/auth.md`](docs/auth.md); backends и гарантии без Redis —
[`docs/state-backends.md`](docs/state-backends.md).

## Безопасность и проверки

Сводная карта защит — где каждая реализована:

| Уровень | Защита | Реализация |
| --- | --- | --- |
| Транспорт `/mcp` | 401 без Bearer, `WWW-Authenticate` | fastmcp auth-middleware (`FastMCP(auth=...)`) |
| Валидация JWT | RS256-pin, iss/aud/exp, обязательный `exp`, leeway | `auth.py: GatewayAuthProvider.verify_token` |
| Algorithm confusion | whitelist RS*/ES* в настройках + `kty == "RSA"` до парсинга JWK | `config.py` (валидатор) + `auth.py:_parse_jwk` |
| Identity вызывающего | client_id → `sub:` → `ip:`, без общего «anonymous»-бакета | `downstream.py: resolve_caller_key` + IP-middleware в `server.py` |
| Rate limit | fixed-window, атомарный Lua EVAL (INCR+EXPIRE) | `backends.py: RedisRateLimiter` + `resp_client.eval` |
| Scopes gateway'а | хотя бы один из `MCP_REQUIRED_SCOPES` до похода к IdP/downstream | hook в `downstream.py`, gate в `executor.py` |
| Вызовы вниз | обменный токен с audience/scopes конкретного сервиса (RFC 8693) | `token_exchange.py` |
| Устойчивость | circuit breaker per-service + probe-safe half_open, retry только transport/5xx | `resilience.py` |
| Readiness | любой open-breaker → `/ready` 503 (K8s выводит pod из балансировки) | `CircuitBreakerRegistry` + `health.py` |
| Input hygiene | route maps (internal/admin/health, DELETE), quote path-параметров, кап спеки | `route_maps.py`, `meta_tools.py`, `spec_loader.py` |
| Output hygiene | кап ответа, лимиты списков, redaction ошибок IdP/downstream | `shaping.py`, `token_exchange.py` |

### Входящая защита (`/mcp`) — OAuth 2.1 resource server

- **Bearer-токен** валидируется по JWKS вашего IdP: `iss` + `aud`
  (`MCP_RESOURCE_AUDIENCE`) + `exp` (обязателен, `options={"require": ["exp"]}`)
  с допуском clock skew (`MCP_JWT_LEEWAY`).
- **Algorithm confusion закрыт с трёх сторон**:
  1. whitelist асимметричных алгоритмов в `Settings` — `none` и симметричные HS*
     запрещены на этапе конфигурации (иначе HMAC-подпись «публичным ключом»);
  2. явная фильтрация `kty == "RSA"` **до** `RSAAlgorithm.from_jwk` — EC/oct/JW*
     ключи из JWKS отсекаются явно, а не по исключению pyjwt;
  3. принимается только `RSAPublicKey` (JWKS с приватными компонентами d/p/q —
     аномалия) + algorithm pinning при декодировании (`algorithms=[RS256]`).
- **JWKS-кэш**: TTL (`MCP_JWKS_CACHE_TTL`), ключи конвертируются один раз на
  fetch/ротацию (не на каждый запрос); backoff 10s при сбое fetch'а (защита от
  JWKS storm при недоступном IdP); неизвестный `kid` → ровно один принудительный
  refresh, rate-limited от шторма случайных kid.
- **Fail-fast конфигурации** (вместо тихой деградации):
  - `auth_enabled=true` без JWKS-URL → требует явного `MCP_DEV_MODE=true`;
  - JWKS задан, но issuer пуст → fail fast (иначе проверка `iss` молча отключается);
  - backend=redis без URL → fail fast (silent fallback запрещён — меняется
    семантика лимита/кэша).

### Идентификация вызывающего и rate limiting

- **IP за прокси** (`MCP_TRUST_PROXY_HEADERS`, `MCP_TRUSTED_PROXIES`): при
  непустом `trusted_proxies` (IP или CIDR, например `10.0.0.0/8`) цепочка
  `X-Forwarded-For` разбирается справа налево, клиентом считается первый
  недоверенный адрес — подделанные слева записи игнорируются; заголовки от
  peer вне списка не читаются. Пустой `trusted_proxies` сохраняет прежнее
  поведение (левый XFF, доверие любому peer) и пишет предупреждение при старте.
- **client_id в ключе лимитера**: идентификаторы с зарезервированными
  префиксами `sub:`/`ip:`/`cid:` хешируются в `cid:<sha256[:32]>` — клиент не
  может занять чужой бакет, подставив `sub:alice`; остальные значения (в т.ч.
  со спецсимволами) используются как есть (ключ бинарно-безопасен).
- **Fail-closed авторизация**: если на сервере включён auth, отсутствие токена
  вызывающего в исходящем хуке — отказ (`UnauthenticatedError`), а не запрос
  без Bearer. Без auth (dev-mode) поведение прежнее.

- **Ключ rate-limiter'а**: `client_id` → `sub:<sub>` → `ip:<addr>`. IP клиента
  ставит http-middleware из Starlette Request в contextvar. Значения-плейсхолдеры
  (`""`, `unknown`, `anonymous`) identity **не считаются** — общий бакет не
  позволяет одному атакующему исчерпать квоту всех. Валидный JWT без identity и
  без IP отклоняется (`UnidentifiableCallerError` → error-dict для LLM).
- **Backend'ы**: `off` (не лимитим) | `local` (per-pod token bucket; effective
  global ≈ limit × replicas — не точный security boundary) | `redis` (точный
  distributed fixed-window).
- **Атомарность в Redis**: INCR + условный EXPIRE одним Lua-скриптом через EVAL —
  между командами нет точки обрыва соединения, «вечные» ключи без TTL исключены;
  EVAL не ретраится после отправки в сокет (INCR не идемпотентен). Дробные окна:
  `math.floor` для номера окна, `math.ceil(window)+1` для TTL.
- **Политика при сбое backend'а** (`MCP_RATE_LIMIT_ON_ERROR`): `fail_closed`
  (дефолт — лимитер это граница безопасности, вызов не пропускаем) | `fail_open`
  (пропустить + warning + counter `rate_limit_backend_errors_total`).

### Исходящие вызовы (on-behalf-of) — RFC 8693 token exchange

- **Обменный токен на каждый сервис**: `subject_token` = входящий Bearer
  пользователя, `audience` = из политики сервиса, scopes по методу
  (GET/HEAD → `scopes_read`, остальные → `scopes_write`). Downstream никогда не
  видит входящий токен пользователя и не получает общий статический.
- **REQUIRED_SCOPES gate** до похода к IdP: у вызывающего должен быть хотя бы один
  из `MCP_REQUIRED_SCOPES` (иначе `InsufficientScopesError` с actionable-подсказкой).
- **Кэш обменных токенов** (`none|memory|redis`): ключ = hash(`sub/client_id` |
  audience | scopes | tenant) — сам subject-токен в ключ не входит; TTL =
  `min(expires_in − safety_margin, max_ttl)` (почти истёкший токен не отдаётся);
  протухшая запись удаляется из кэша **до** похода в IdP (stale eviction);
  токен без sub/client_id кэшируется в обход (cache bypass — анти-thrashing при
  ротации JWT). Сбой кэша не валит gateway: warning + метрика, прямой exchange.
- **Аутентификация клиента перед IdP** (`MCP_TOKEN_EXCHANGE_CLIENT_AUTH`):
  `client_secret_basic` (дефолт) | `client_secret_post` (dev);
  `private_key_jwt`/mTLS — интерфейс готов, реализация на неделе 3+.
- **Гигиена ошибок IdP**: в текст ошибки попадают только поля `error` /
  `error_description` из JSON (не сырое тело — защита от утечки stack trace и
  токенов); 5xx и 429 помечаются retryable (грант идемпотентен), прикладные 4xx
  не ретраятся.

### Устойчивость: circuit breaker, retry, readiness

- **Circuit breaker** per-service (+ legacy + billing-executor): closed → open
  после `cb_failure_threshold` ошибок подряд → half_open probe через
  `cb_recovery_seconds`. Переход и захват probe атомарны под `asyncio.Lock`:
  ровно один probe-запрос, остальные получают `CircuitOpenError` (нет thundering
  herd на упавший downstream); отмена probe (shutdown/timeout) не считается
  отказом и не «залипает» флагом.
- **Что считается отказом downstream**: транспортные ошибки, 408 и 429 (IdP); для HTTP-вызовов сервисов — таймауты, транспортные ошибки и ответы 502/503/504 (HTTP 500 — только при `MCP_CB_COUNT_500=true`, иначе один пользователь мог бы открыть breaker для всех).
  Клиентские 4xx (например `invalid_grant` от IdP для просроченного токена
  одного пользователя) breaker не открывают — иначе несколько плохих токенов
  отключали бы сервис для всех. Предикат переопределяется параметром
  `CircuitBreaker(is_failure=...)`.
- **Retry**: экспоненциальный backoff, повторяются только транспортные ошибки и
  5xx/429 IdP; HTTP-вызовы вниз — retry только для идемпотентных GET/HEAD.
- **Breaker-aware readiness**: `CircuitBreakerRegistry` агрегирует состояния всех
  breaker'ов процесса; любой breaker в состоянии `open` → `/ready` отдаёт
  **503 Service Unavailable**, и Kubernetes выводит pod из балансировки, направляя
  трафик на здоровые реплики (`half_open` — штатный probe, отказом не считается).
  Downstream живым вызовом не пингуется (иначе readiness-пробы роняли бы API);
  состояние видно в gauge `circuit_breaker` метрик `/metrics`.

### Input/output hygiene

- **Route maps**: `/(internal|admin|health)/*`, методы DELETE/TRACE/OPTIONS и
  нетегированный хвост — вне прямых tools (хвост доступен через
  `invoke_operation`); `expose_destructive: false` в политике сервиса не
  публикует destructive-эндпоинты как tools.
- **Инъекция через path-параметры**: значения кодируются (`quote(safe="")`) —
  `../admin`, `?x=1`, `#fragment` не меняют путь/query downstream'а;
  неразрешённые placeholder'ы → ошибка, а не запрос с `{...}` в URL.
- **Капы ответов**: `MCP_MAX_RESPONSE_CHARS` (truncation + hint), лимиты списков
  клампятся (`page_limit`, дефолт/границы из настроек), ошибки форматируются
  redacted-структурой с капом detail.
- **Лимит размера спеки** (`MAX_SPEC_BYTES`) — защита от раздутого файла/URL.
- **Гигиена логов**: токены и bulk-значения не логируются (только имена команд,
  ключи, префиксы cache-key); per-key диагностика JWKS — один раз на fetch;
  финальный результат верификации JWT — одна запись на запрос.

### Надёжность и производительность (по результатам аудита)

- **Token exchange**: single-flight (параллельные запросы одной пары
  subject/audience/scopes делают один обмен; отмена одного ожидающего не ломает
  остальных); TTL кэша не превышает остаток жизни subject-токена (`exp`);
  `expires_in` допускает float-строки, отклоняет bool/NaN/inf/≤0; запас 2 с при
  чтении кэша.
- **JWKS**: single-flight и stale-while-revalidate (при протухшем кэше
  отдаются прежние ключи, пока один запрос обновляет), общий долгоживущий
  httpx-клиент, закрываемый при остановке. Проба `/ready` смотрит на состояние
  кэша JWKS, а не делает отдельный запрос к IdP. Сбой IdP/JWKS при проверке
  токена → 503, а не 401.
- **Поиск и вызов операций**: многословный запрос (все слова должны
  совпасть, camelCase разбирается), точный фильтр `service`; path-level
  параметры и `$ref` в параметрах/requestBody учитываются; дубликаты
  `operation_id` логируются; `invoke_operation` возвращает
  `unknown_arguments`, `missing_required_params`, отправляет `{}` для
  обязательного пустого тела, принимает массив через ключ `body`.
- **Path-параметры**: `""`, `.`, `..` и управляющие символы отклоняются
  (`invalid_path_param`) — httpx схлопывает dot-segments, и `..` менял
  эндпоинт. Route maps исключают `internal|admin|health` на любой глубине без
  учёта регистра.
- **Ответы downstream**: тело читается потоково и обрывается на лимите
  (`MAX_BODY_BYTES`) — нет memory DoS; 429 отдаёт `retry_after_seconds`;
  `fields` поддерживает точечные пути и обёртки `items`/`data`/`results`.
- **services.yaml**: строгая валидация типов (`"false"` → `False`, мусор в
  bool/числах и пустые/нестроковые scopes — ошибка с именем сервиса и поля).
  Размер спеки сервиса ограничен так же, как legacy-спеки; загрузка спеки по
  URL повторяется при транспортных ошибках (2 повтора, backoff).
- **Эксплуатация**: `/metrics` можно закрыть токеном (`MCP_METRICS_TOKEN`);
  чистый ASGI-middleware вместо BaseHTTPMiddleware; graceful shutdown
  (`MCP_SHUTDOWN_TIMEOUT`, `terminationGracePeriodSeconds: 40` в манифестах);
  Dockerfile ставит зависимости по `uv.lock` с хешами; в CI добавлены
  pip-audit и gitleaks; `deploy/k8s/05-networkpolicy.yaml` ограничивает
  ingress/egress.

- **Два breaker'а на сервис** (имена `<service>` и `<service>:http`; HTTP-breaker виден в секции `circuit_breaker_http` метрик, а `MCP_READY_REQUIRED_SERVICES` сопоставляется по имени сервиса): отдельно для IdP-обмена токена и для HTTP-вызова
  downstream. Ответ 5xx downstream считается отказом (ответ при этом возвращается
  вызывающему). Отмена задачи (`CancelledError`) отказом не считается.
- **`/ready` и degraded**: `MCP_READY_REQUIRED_SERVICES` — список критичных
  сервисов; открытый breaker критичного сервиса даёт 503, остальных — 200 с полем
  `"degraded": [...]`. Тексты исключений в ответе скрываются при
  `MCP_READY_VERBOSE_ERRORS=false` (в манифестах так и задано).
- **Фоновый повтор монтирования**: сервисы, чья спека недоступна на старте,
  перемонтируются в фоне с backoff; `/ready` отражает состояние динамически.

### Аудит-2: дополнительные меры

- **Auth**: лимит неудачных попыток по IP (`MCP_AUTH_FAIL_LIMIT=30`,
  `MCP_AUTH_FAIL_WINDOW=60`) режет только невалидные токены (429); валидный токен
  проходит всегда, а без известного IP лимит не применяется; недоступный JWKS при пустом кэше → 503
  `Retry-After` вместо 401 (в том числе для неизвестного `kid` при сбое IdP; устаревшие ключи живут не дольше `MCP_JWKS_MAX_STALE`); `kid` вне `[A-Za-z0-9._:-]{1,128}` отклоняется сразу; неизвестный `kid` отклоняется без перебора ключей;
  проверка `typ` (`MCP_JWT_REQUIRED_TYP`) и `sub` (`MCP_JWT_REQUIRE_SUB`).
- **URL**: `MCP_TOKEN_EXCHANGE_URL`, JWKS, issuer и `MCP_LEGACY_BASE_URL` должны
  быть https (или localhost); исключение — `MCP_ALLOW_INSECURE_URLS=true`.
  `MCP_ALLOWED_HOSTS` ограничивает хосты `servers` из спеки; `MCP_LEGACY_BASE_URL`
  переопределяет `servers[0]`.
- **Документация API** (`/docs`, `/redoc`, `/openapi.json`) выключена; включается
  `MCP_ENABLE_DOCS=true`. На старте предупреждение, если `/metrics` открыт.
- **Размер ответа**: ответ сгенерированных tools больше лимита → 413
  `response_too_large`. RESP-клиент ограничивает размер bulk/массивов/вложенность
  и ждёт лок не дольше `3*timeout`.
- **Кэш токенов в Redis**: запись — envelope `{"k","v"}` с проверкой ключа при
  чтении; записи старого формата считаются промахом (кэш прогреется заново).
- **Meta-tools**: параметры различаются по месту (`path.id`, `query.id`;
  неоднозначное имя → `ambiguous_parameter`); header-параметры отправляются
  (опасные — `Authorization`, `Host`, `Cookie`, `X-Tenant-ID` — запрещены, CR/LF
  отклоняются); cookie → `unsupported_parameter_location`.
  `search_operations`/`describe_operation` ограничены rate limit'ом.
- **Деплой**: `deploy/k8s/05-networkpolicy.yaml` (egress 443 и приватные сети);
  образ закреплён (`0.4.0`), в Helm пустой `image.tag` → `Chart.AppVersion`.
- Отсутствие настроенного token exchange даёт ошибку
  `token_exchange_not_configured` (и предупреждение на старте).

- **Спеки (аудит-4)**: размер спеки по URL проверяется по мере стрим-загрузки;
  YAML-бомбы (алиасы, раздувающие документ при обходе), циклы и глубина > 64
  отклоняются при разборе (лимит развёрнутого размера — 1 000 000 узлов). URL спек
  (`MCP_OPENAPI_SPEC_URL`, `spec_url` сервисов) должны быть https и входить в
  `MCP_ALLOWED_HOSTS`, если он задан.
- **Auth под блокировкой**: для заблокированного IP невалидные по форме, сроку,
  `iss`/`aud` или `kid` токены отклоняются дёшево (429) без проверки подписи и без
  обращения к JWKS.
- **Статусы-отказы breaker'а** хранятся на реестре breaker'ов (без глобального
  состояния): `CircuitBreakerRegistry(count_500=...)`.

### Известные ограничения

- Rate limit в Redis — fixed window: на границе окна возможен burst до 2x.
- Обменные токены в Redis хранятся в открытом виде — нужны TLS (`rediss://`),
  ACL и сетевая изоляция.
- RESP-клиент использует одно соединение и `EVAL` (без пула и `EVALSHA`); ожидание лока и размер ответов ограничены.
- Meta-tools индексируют только legacy-спеку; операции смонтированных
  сервисов в `search_operations` не попадают (дубликаты `operation_id`
  только логируются).
- `invoke_operation` пробрасывает исключения auth-хука (FastMCP превращает их
  в ошибку инструмента); в curated billing-tools они переводятся в error-dict.
- Локальный лимитер (`local`) per-pod и вытесняется при флуде уникальными
  ключами; корректный `trusted_proxies` смягчает проблему.
- Образ в манифестах закреплён на версии; в production лучше закреплять digest.

### Секреты и Redis

- `MCP_TOKEN_EXCHANGE_CLIENT_SECRET` — **только env / K8s Secret** (в коде и
  `.env.example` пустой плейсхолдер); в логах не фигурирует.
- **TLS**: warning при старте, если backend=redis и URL без `rediss://`
  (обменные токены лежат plaintext — нужны ACL/TLS и сетевая изоляция).
- **Redis ACL**: двухаргументный `AUTH username password`; credentials не логируются.
- **Нет silent fallback** между backend'ами: смена backend'а меняет семантику
  (глобальный vs per-pod) — это явный выбор в конфигурации, а не деградация.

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

Покрытие включает конкурентные тесты race conditions (`tests/test_race_conditions.py`:
thundering herd breaker'а, sharded locks кэша, атомарность EVAL-лимитера — через
`asyncio.gather`) и точечные фиксы аудита N1–N20 (`tests/test_audit_fixes.py`).

### Сборка — `scripts/build.sh`

```bash
bash scripts/build.sh             # тег = version+git sha (0.3.0-1a2b3c4), --load в daemon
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

- `ci.yml` — push в main + PR: lint (ruff + black + mypy strict), тесты
  (junit-артефакт), docker build.
- `release.yml` — тег `v*`: тесты → buildx push в ghcr (`TAG=${GITHUB_REF_NAME#v}`)
  → деплой, если включён repo variable `K8S_DEPLOY_ENABLED=true`
  (нужны secrets `KUBE_CONFIG`, `MCP_TOKEN_EXCHANGE_CLIENT_SECRET`).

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
  - name: billing
    base_url: https://billing.internal.example
    audience: api://billing                # aud обменного токена для сервиса
    spec_path: specs/billing.openapi.yaml  # pinned-спека (файл в образе)
    scopes_read: [billing.read]            # GET/HEAD → эти scopes обмена
    scopes_write: [billing.write]          # остальные методы → эти scopes
    api_version: "2024-11-01"              # скрытый заголовок X-API-Version
    timeout: 20.0
    max_retries: 2
    rate_limit_per_minute: 120             # override MCP_RATE_LIMIT_RPM
    cb_failure_threshold: 5                # circuit breaker
    cb_recovery_seconds: 60.0
    expose_destructive: false              # DELETE не публикуется как tool
```

Каждый сервис — отдельный `FastMCP.from_openapi` со своим httpx-клиентом
(auth-hook с audience/scopes этого сервиса), смонтированный в корень через
`mount(server, prefix="<name>")`. Сломанная спека одного сервиса пропускает
только его (warning в лог). Валидация политик fail fast: имя/URL/числовые поля.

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
также имена без префикса (`TOKEN_CACHE_BACKEND`, `RATE_LIMIT_BACKEND`,
`REDIS_URL`, …) — `AliasChoices` в `config.py`.

| Переменная | По умолчанию | Описание |
| --- | --- | --- |
| `MCP_HOST` / `MCP_PORT` | `0.0.0.0` / `8080` | uvicorn |
| `MCP_LOG_LEVEL` | `INFO` | Уровень логирования |
| `MCP_METRICS_TOKEN` | — | Если задан, `/metrics` требует `Authorization: Bearer <token>` |
| `MCP_SHUTDOWN_TIMEOUT` | `20` | Graceful shutdown uvicorn, сек (меньше `terminationGracePeriodSeconds`) |
| `MCP_OPENAPI_SPEC_PATH` / `_URL` | — | Legacy single-spec путь |
| `MCP_MAX_RESPONSE_CHARS` | `16000` | Кап ответа шейпера |
| `MCP_DEFAULT_LIST_LIMIT` | `20` | Лимит элементов списка |
| `MCP_REQUEST_TIMEOUT` | `30.0` | Таймаут запросов к бэкендам, сек |
| **Входящий Bearer (OAuth 2.1)** | | |
| `MCP_AUTH_ENABLED` | `true` | Bearer-защита /mcp |
| `MCP_OIDC_ISSUER_URL` | — | iss для проверки (обязателен при заданном JWKS) |
| `MCP_OIDC_JWKS_URL` | — | JWKS IdP (без неё — только dev-mode) |
| `MCP_RESOURCE_AUDIENCE` | `mcp-gateway` | aud входящего токена |
| `MCP_JWT_ALGORITHM` | `RS256` | Алгоритм подписи; whitelist RS*/ES* (запрет `none`/HS*) |
| `MCP_JWKS_CACHE_TTL` | `300` | TTL кэша JWKS, сек |
| `MCP_JWT_LEEWAY` | `30` | Clock skew допуск, сек |
| `MCP_JWKS_MAX_STALE` | `3600` | Сколько секунд после последнего успешного fetch'а можно использовать устаревшие JWKS при недоступном IdP (0 — без предела); затем 503 |
| `MCP_FORBIDDEN_HEADERS` | — | Дополнительные запрещённые header-параметры meta-tools и сгенерированных инструментов (comma-separated); встроенный список включает `X-Forwarded-*`, `X-Real-IP`, `Proxy-*`, `Connection`, `X-User-*`, `X-Auth-*` и др. |
| `MCP_MAX_REQUEST_BYTES` | `1048576` | Максимальный размер тела входящего запроса; больше — HTTP 413 (0 — без лимита). Параметр `query` в `search_operations` ограничен 256 символами и 10 уникальными словами. |
| `MCP_CB_COUNT_500` | `false` | Считать отказом breaker'а и HTTP 500 (по умолчанию только 502/503/504) |
| `MCP_JWT_REQUIRED_TYP` | — | Если задан, заголовок `typ` токена должен совпасть (например `at+jwt`) |
| `MCP_JWT_REQUIRE_SUB` | `false` | Требовать claim `sub` |
| `MCP_AUTH_FAIL_LIMIT` | `30` | Неудачных проверок токена с IP за окно до 429 |
| `MCP_AUTH_FAIL_WINDOW` | `60` | Окно лимита неудачных проверок, сек |
| `MCP_ENABLE_DOCS` | `false` | Включить `/docs`, `/redoc`, `/openapi.json` |
| `MCP_ALLOW_INSECURE_URLS` | `false` | Разрешить http для IdP/exchange/legacy URL (не localhost) |
| `MCP_LEGACY_BASE_URL` | — | Переопределяет `servers[0]` спеки |
| `MCP_ALLOWED_HOSTS` | — | Разрешённые хосты `servers` (comma-separated) |
| `MCP_READY_REQUIRED_SERVICES` | — | Критичные для `/ready` сервисы (остальные — degraded) |
| `MCP_READY_VERBOSE_ERRORS` | `true` | Показывать тексты ошибок в `/ready` (в манифестах `false`) |
| `MCP_DEV_MODE` | `false` | Явное подтверждение dev-mode: auth без JWKS-URL |
| `MCP_REQUIRED_SCOPES` | — | Scopes, обязательные для вызова tools (comma-separated; пусто = не проверять) |
| **Token exchange (RFC 8693)** | | |
| `MCP_TOKEN_EXCHANGE_URL` | — | Token endpoint IdP |
| `MCP_TOKEN_EXCHANGE_CLIENT_ID` | — | Client id гейтвея у IdP |
| `MCP_TOKEN_EXCHANGE_CLIENT_SECRET` | — | **Секрет: только env/K8s Secret** |
| `MCP_TOKEN_EXCHANGE_CLIENT_AUTH` | `basic` | `basic` \| `post`; private_key_jwt/mtls — заглушки (неделя 3+) |
| **Кэш обменных токенов** | | |
| `MCP_TOKEN_CACHE_BACKEND` | `memory` | none \| memory \| redis |
| `MCP_TOKEN_CACHE_MAX_ENTRIES` | `5000` | Граница memory-кэша (LRU) |
| `MCP_TOKEN_CACHE_SAFETY_MARGIN_SECONDS` | `30` | TTL кэша = expires_in − margin |
| `MCP_TOKEN_CACHE_MAX_TTL_SECONDS` | `300` | Потолок TTL кэша обменных токенов |
| **Rate limit** | | |
| `MCP_RATE_LIMIT_BACKEND` | `local` | off \| local (per-pod) \| redis (distributed, атомарный Lua EVAL) |
| `MCP_RATE_LIMIT_RPM` | `120` | Запросов вниз в минуту на вызывающего |
| `MCP_RATE_LIMIT_WINDOW` | `60` | Окно rate limit, сек (дробные поддерживаются) |
| `MCP_RATE_LIMIT_ON_ERROR` | `fail_closed` | Сбой backend'а: `fail_closed` \| `fail_open` (+ метрика) |
| **Circuit breaker / Redis** | | |
| `MCP_CIRCUIT_BREAKER_BACKEND` | `local` | Circuit breaker per-pod (всегда local) |
| `MCP_REDIS_URL` | `None` | Redis — **опциональный**; нужен только при backend=redis (fail fast без него); `rediss://` — TLS |
| **Per-service политики** | | |
| `MCP_SERVICES_CONFIG_PATH` | — | YAML per-service политик |
| **Legacy single-spec auth-пайплайн** | | |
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
├── src/
│   └── mcp_gateway/
│       ├── server.py          # корень: auth + meta/curated tools + mount, /mcp,
│       │                      #   IP-middleware и CircuitBreakerRegistry в create_app
│       ├── config.py          # настройки через pydantic-settings (factory, fail-fast)
│       ├── backends.py        # TokenCache/RateLimiter: none/memory/local/redis + Lua EVAL
│       ├── resp_client.py     # свой минимальный async RESP2-клиент (GET/SET/DEL/INCR/EVAL…)
│       ├── errors.py          # gateway_error_to_dict: исключения → error-dict
│       ├── spec_loader.py     # загрузка спеки из файла/URL (yaml/json, лимит размера)
│       ├── preprocess.py      # гигиена контекста: description/enum/x-*
│       ├── index.py           # плоский индекс эндпоинтов + поиск
│       ├── route_maps.py      # BASE_ROUTE_MAPS (общие для всех from_openapi)
│       ├── meta_tools.py      # search/describe/invoke_operation
│       ├── curated_tools.py   # whoami / list_services
│       ├── billing_tools.py   # курированные tools billing'а
│       ├── executor.py        # DownstreamExecutor: per-request auth + breaker registry
│       ├── shaping.py         # шейпер ответов + форматтер ошибок (капы, redaction)
│       ├── health.py          # /health и /ready роутеры (+ breaker-aware 503)
│       ├── metrics.py         # in-process counters/latency/gauges
│       ├── auth.py            # GatewayAuthProvider: JWKS-кэш, kty-фильтр, RS256-pin
│       ├── token_exchange.py  # RFC 8693 exchange + TokenCache (stale eviction)
│       ├── ratelimit.py       # RateLimiter-адаптер (local/redis, fail_closed/open)
│       ├── resilience.py      # circuit breaker (probe-safe) + retry + Registry
│       ├── service_policy.py  # per-service audience/scopes policy (+ валидация)
│       ├── downstream.py      # httpx-клиент: Bearer от имени пользователя, resolve_caller_key
│       └── services_server.py # per-service from_openapi + mount
├── scripts/
│   ├── common.sh              # хелперы: лог/die, версия, image ref
│   ├── test.sh                # lint + pytest + junit
│   ├── build.sh               # docker buildx (теги, --push/--latest)
│   ├── deploy.sh              # kubectl apply + secret + rollout + smoke
│   ├── dev_idp.py             # stub IdP: JWKS + token exchange + минт токенов
│   ├── dev_services.py        # мок downstream-сервиса (orders/customers/billing)
│   ├── check_auth_flow.py     # auth flow end-to-end в одном процессе
│   └── smoke.sh / smoke.py    # E2E-проверки поднятого стека
├── deploy/
│   ├── k8s/                   # configmap'ы, deployment, service, networkpolicy, secret.example
│   └── helm/mcp-gateway/      # Helm-чарт (redis.enabled=false по умолчанию)
├── examples/
│   └── services.local.yaml    # политики для локального smoke
├── tests/                     # unit-тесты: backends/auth/resilience/token exchange,
│                              #   test_audit_fixes.py (N1–N20),
│                              #   test_audit_remediation*.py (аудит: S/B/P, respx, гонки),
│                              #   test_race_conditions.py (gather: probe/shards/EVAL)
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
├── pyproject.toml             # зависимости + конфиги ruff/black/mypy(strict)
└── Makefile                   # делегирует на scripts/
```