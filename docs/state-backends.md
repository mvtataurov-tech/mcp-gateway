# State backends: Redis-free baseline и опциональный Redis

Добавление к неделе 2. Главное правило:

> **mcp-gateway стартует, проходит `/ready` и выполняет tools без `REDIS_URL`.**
> Redis — опциональный backend (явный выбор в конфиге), а не зависимость.
> В Dockerfile, Helm-чарте, compose и CI его нет; readiness проверяет его
> только когда какой-то backend явно переключён на `redis`.

## Таблица backend'ов

| Backend | Значения | Реализация (`src/mcp_gateway/backends.py`) | Где живёт состояние |
| --- | --- | --- | --- |
| `TOKEN_CACHE_BACKEND=none` | не кэшировать | `NoopTokenCache` | — (каждый вызов = token exchange) |
| `TOKEN_CACHE_BACKEND=memory` (дефолт) | per-pod кэш | `MemoryTTLCache` (bounded TTL/LRU, asyncio-safe) | процесс; чистится при рестарте |
| `TOKEN_CACHE_BACKEND=redis` | общий кэш | `RedisTokenCache` | Redis; требует `REDIS_URL` |
| `RATE_LIMIT_BACKEND=off` | без лимита | `DisabledRateLimiter` | — (IdP/ingress/downstream) |
| `RATE_LIMIT_BACKEND=local` (дефолт) | per-pod лимит | `LocalTokenBucketRateLimiter` (token bucket) | процесс |
| `RATE_LIMIT_BACKEND=redis` | точный distributed limit | `RedisRateLimiter` (fixed window) | Redis; требует `REDIS_URL` |
| `CIRCUIT_BREAKER_BACKEND=local` (единственный) | per-pod breaker | `resilience.CircuitBreaker` | процесс |

Имена переменных принимаются и с префиксом `MCP_`, и без него
(`AliasChoices` в `Settings`): `TOKEN_CACHE_BACKEND` == `MCP_TOKEN_CACHE_BACKEND`.

## Что работает без Redis (baseline memory/local/off)

- Старт процесса, `/health`, `/ready`, `/metrics`, `/mcp` — всё;
- OAuth 2.1 resource server: JWKS-валидация входящих Bearer — per-request,
  кэша сессий нет в принципе;
- Token exchange (RFC 8693) + кэш обменных токенов в памяти pod'а
  (bounded, TTL ≤ срока жизни токена);
- Tools: meta-tools, курированные billing-tools и смонтированные per-service
  серверы — auth и вызовы не зависят от in-memory session между репликами;
- Rate limit per-pod (защита процесса) и circuit breaker per-pod.

## Какие гарантии деградируют без Redis / внешнего gateway

| Гарантия | Baseline (memory/local) | С Redis / внешним boundary |
| --- | --- | --- |
| Кэш обменных токенов | per-pod: до `replicas` exchange на одного пользователя/audience/scopes | один exchange на всех реплик |
| Rate limit | **effective global ≈ local_limit × replicas** — не точный глобальный лимит, не security boundary | точный distributed limit на client_id+сервис |
| Circuit breaker | во время инцидента downstream может получить до `fail_max × replicas` ошибок, пока все реплики не откроют breaker | общий счётчик (кандидат недели 3+) |
| Состояние кэша/счётчиков | теряется при рестарте pod'а | переживает рестарт |

### Token exchange без общего кэша (trade-off)

Без Redis количество token exchange может вырасти примерно **до числа активных
реплик** для одного и того же пользователя/audience/scopes. Следите за
`token_exchange_total{service=...}` и latency/throttling IdP. Если IdP начнёт
ограничивать — варианты по возрастанию стоимости:

1. `memory` cache (дефолт) вместо `none`;
2. увеличение TTL в пределах срока жизни токена (`TOKEN_CACHE_SAFETY_MARGIN_SECONDS`,
   `TOKEN_CACHE_MAX_TTL_SECONDS`);
3. уменьшение числа audience/scopes (плотнее ключ кэша → выше hit rate);
4. Redis/существующий corporate cache позже — без изменения бизнес-логики.

Ключ кэша: `hash(sub/client_id | target_audience | sorted_scopes | tenant)`;
TTL = `min(expires_in − safety_margin, token_cache_max_ttl_seconds)` — токен
никогда не кэшируется дольше срока жизни. Разные пользователи/audience/scopes
не попадают в один ключ; токены и Authorization-заголовки в логах не светятся
(только префикс cache-key).

### Rate limit без Redis (per-pod)

- Ключ: `sub/client_id` + namespace сервиса;
- **effective global limit ≈ local_limit × replicas** — это защита процесса,
  а НЕ точный глобальный лимит и не единственный security boundary для
  destructive ops (их отсекают route maps, scopes политики и downstream);
- Если нужен строгий глобальный лимит — вынесите его в существующий
  ingress/API-gateway/IdP/downstream **или** включите `redis` backend позже;
- Sticky sessions ради rate limit **не используются** (транспорт stateless).

### Circuit breaker без Redis (per-pod)

- Breaker всегда local: каждая реплика independently открывает свой breaker;
- Во время инцидента downstream может получить до `fail_max × replicas`
  ошибок, пока все реплики не откроют breaker'ы;
- Подбор консервативный: `cb_failure_threshold=5`, `cb_recovery_seconds=30`
  (на сервис); состояние — gauge `circuit_breaker` в `/metrics` per service.

## Fail fast и отсутствие silent fallback

- Если выбран `backend=redis`, а `REDIS_URL` не задан — **падени на старте**
  с понятной ошибкой конфигурации (валидатор `Settings` + guard в фабриках
  `backends.py`).
- Если `backend=redis` и Redis недоступен — `/ready=false` (`redis: ...`).
- Fallback `redis → memory/local` **не делается намеренно**: он молча меняет
  семантику (переставает точный глобальный лимит в per-pod, общий кэш —
  в per-pod). Деградация должна быть видимым решением оператора, а не
  поведением библиотеки при сетевом сбое.
- Если backend'ы `memory/local/off` — Redis не проверяется и не требуется
  вообще (ни на старте, ни в `/ready`).

## /health vs /ready

| Эндпоинт | Что проверяет |
| --- | --- |
| `GET /health` | только liveness процесса; **Redis никогда** |
| `GET /ready` | спека загружена (или сервисы смонтированы); JWKS/IdP (если настроен probe); **Redis — только если какой-то backend=redis** |

Downstream-сервисы на readiness живым вызовом не пингуются — их состояние
видно через gauge `circuit_breaker` в `/metrics`.

## Как включить Redis позже (без изменения бизнес-логики)

1. Поднять Redis (свой релиз/внешний инстанс) — subchart в чарт не зашит;
2. Helm: `--set redis.enabled=true --set redis.url=redis://…`
   (или env `REDIS_URL` / `MCP_REDIS_URL` + Secret);
3. Переключить backend'ы по потребности:
   - `TOKEN_CACHE_BACKEND=redis` — общий кэш обменных токенов;
   - `RATE_LIMIT_BACKEND=redis` — точный distributed rate limit;
4. Rolling restart: `/ready` начнёт проверять Redis ping; без URL приложение
   упало бы fail fast на старте (это и есть защита от опечатки в конфиге).

Бизнес-логика (tools, exchange, policies) не меняется — только реализация
`TokenCache`/`RateLimiterBackend` за теми же интерфейсами.

## MCP session / stateless HA (шаг F)

Проверено по документации установленной версии **fastmcp ≥ 2.12**:

- `create_streamable_http_app(..., stateless_http=True)` — поддерживаемый
  stateless-режим Streamable HTTP: каждый POST обрабатывается независимо,
  сервер не требует, чтобы следующий запрос того же клиента попал на ту же
  реплику (нет session affinity requirement);
- Server-side session state / event store / resumability (`Last-Event-ID`,
  догон пропущенных событий) — фичи **stateful**-режима; в stateless-режиме
  они не используются и по умолчанию выключены. FastMCP даёт Redis-backed
  event store отдельным провайдером — мы его **не включаем** (это был бы
  скрытый Redis); resumability не нужна: MCP-вызовы gateway'а — request/response
  tool calls, а не стримы событий с догоном;
- Auth и tool calls не зависят от in-memory session между репликами:
  каждый запрос несёт Bearer JWT (валидируется по JWKS per-request), а
  контекст вызова (`get_access_token()`) заполняется из заголовка каждого
  запроса.

**Вывод:** baseline stateless без Redis и без sticky sessions. Если когда-нибудь
включится stateful-режим/resumability — либо affinity на ingress как fallback
(trade-off: неровная балансировка, потеря реплики рвёт сессии на ней),
либо Redis event store; зафиксировано здесь как ограничение.

## Helm / env (шаг H)

- `deploy/helm/mcp-gateway`: `redis.enabled=false` по умолчанию, subchart'а нет,
  `MCP_REDIS_URL` рендерится только при `redis.enabled=true` или явном url;
  дефолты: `TOKEN_CACHE_BACKEND=memory`, `RATE_LIMIT_BACKEND=local`,
  `CIRCUIT_BREAKER_BACKEND=local`; HPA/PDB/replicas — как раньше, отсутствие
  Redis деплой не ломает;
- `.env.example` — Redis-free baseline с закомментированным `REDIS_URL`.
