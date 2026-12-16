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

## Безопасность Redis: ACL / TLS / сетевая изоляция (N14)

> **Обменные токены лежат в Redis plaintext.** `RedisTokenCache` кладёт в ключ
> `mcp-gw:tx:<hash>` JSON с `access_token`; `RedisRateLimiter` — счётчики окон.
> Значения не шифруются на уровне приложения, поэтому защита — на стороне
> инфраструктуры Redis.

Требования при `backend=redis`:

- **TLS:** используйте `rediss://` (RESP-клиент поднимает TLS через
  `ssl.create_default_context()`). При `backend=redis` и `MCP_REDIS_URL` без TLS
  gateway логирует **warning на старте** (`warn_if_redis_insecure`) — это
  предупреждение, а не fail fast: TLS может терминироваться вне URL
  (sidecar/stunnel), решение остаётся за оператором.
- **ACL:** задайте отдельного пользователя Redis с минимальными правами
  (команды `GET/SET/DEL/INCR/EXPIRE/TTL/PING` на префиксы `mcp-gw:*`), а не
  `default`/администратора. URL-форма `redis://user:pass@host` шлёт
  двухаргументный `AUTH username password` (N11); `redis://:pass@host` —
  одноаргументный `AUTH password`.
- **Сетевая изоляция:** Redis должен быть доступен только pod'ам gateway
  (NetworkPolicy / отдельная подсеть / security group), не из публичной сети.
- **Гигиена логов:** значения bulk-стрингов (в кэше — обменные токены) и
  аргументы `AUTH` не логируются никогда; только имя команды и ключ.

Секреты (`MCP_TOKEN_EXCHANGE_CLIENT_SECRET`, пароль Redis) приходят только из
env / K8s Secret — в коде, `.env.example` и ConfigMap их нет.

## /health vs /ready

| Эндпоинт | Что проверяет | HTTP-статус |
| --- | --- | --- |
| `GET /health` | только liveness процесса; **Redis никогда** | всегда 200 |
| `GET /ready` | спека загружена (или сервисы смонтированы); JWKS/IdP (если настроен probe); **Redis — только если какой-то backend=redis** | 200 при `ready`, **503 при `not_ready`** (N1) |

Downstream-сервисы на readiness живым вызовом не пингуются — их состояние
видно через gauge `circuit_breaker` в `/metrics`.

Готовность считается по **факту монтирования** сервисов, а не по наличию
YAML-политик (N8): если все спеки сервисов битые и legacy-спеки нет —
`/ready` отдаёт 503. Результат и статус кэшируются на `checks_cache_ttl`;
параллельные `/ready` не запускают пробы одновременно (asyncio.Lock, N17).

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

## Свой RESP-клиент вместо пакета `redis` (`src/mcp_gateway/resp_client.py`)

Пакет `redis>=5.2` убран из runtime-зависимостей: gateway использует ровно
семь команд — `GET`, `SET … EX`, `DEL`, `INCR`, `EXPIRE`, `TTL`, `PING` — и
ходит в Redis минимальным async RESP2-клиентом поверх `asyncio.open_connection`.
Публичные контракты (`TokenCache`, `RateLimiterBackend`, Settings, `/ready`,
`/health`) и формат ключей не изменились — меняется только то, чем создается
клиент: `RedisTokenCache`/`RedisRateLimiter` и `_check_redis` в health.py
вызывают `RespClient.from_url(url)`; инъекция `client=` для тестов сохранена.

### Протокол: что поддержано, что осознанно отброшено

| Тип ответа | Обработка |
| --- | --- |
| `+simple string` | → `str` (`PONG`, `OK`) |
| `-error` | → типизированная `RespError` (текст Redis без токенов) |
| `:integer` | → `int` (`INCR`, `DEL`, `TTL`, `EXPIRE`) |
| `$bulk string` | → `bytes \| None` (`$-1` = miss; значения — JSON кэша/счётчики) |
| `*array` | → `list`, рекурсивно; null-массив → `None` |
| `_` / `,` / `~` / `>` (RESP3-lite) | → `None` / `float` / `list` — минимально, как страховка от апгрейда сервера |
| прочее | явный `NotImplementedError` с именем типа |

Отброшено осознанно: **пайплайны** (все семь команд — request/response под
локом), **pub/sub**, **skiplist/geo-типы RESP3**, cluster-роутинг (MOVED/ASK
не нужны — один инстанс/sentinel за LB), unix-socket URL (отклоняются понятной
ошибкой). TLS: `rediss://` → `ssl.create_default_context()`.

### Модель соединения

- **Одно соединение на клиент + `asyncio.Lock` на команду.** Без пула: команды
  gateway'а исполняются последовательно под локом (кэш токенов и fixed-window
  лимитер — по одной команде на tool-call), профиль нагрузки I/O-bound на
  IdP/downstream, а не на Redis; пул добавил бы сложность без выигрыша.
  Соединение одно на процесс и общее для кэша и per-service лимитеров.
- **Reconnect при обрыве — одна попытка**, но повтор отправки допустим только
  для идемпотентных чтений (`GET/TTL/PING`) либо если ошибка произошла **до**
  отправки команды (сбой connect/write/drain). Записи (`INCR/SET/DEL/EXPIRE`),
  ушедшие в сокет, не повторяются — команда могла уже исполниться (N5).
  Инициализация после reconnect повторяет AUTH/SELECT.
- **Timeout на connect и I/O** (конфигурируемый, дефолт 5 с): при таймауте
  соединение сбрасывается и `TimeoutError` пробрасывается **без** повтора —
  команда могла уже исполниться сервером (`INCR` не идемпотентен, слепой повтор
  исказил бы счётчик окна).
- Соединение ленивое: `from_url` не открывает сокет до первой команды.
- **Гигиена логов:** имя команды и ключ (ключи — sha256-хэши/номера окон);
  значения bulk-стрингов (в кэше бывают обменные токены) и аргументы AUTH не
  логируются никогда.
- Закрытие: `RedisTokenCache.aclose()` / `RedisRateLimiter.aclose()` добавлены
  в cleanup-стек `create_app()` рядом с httpx-клиентом; `/ready` создаёт
  отдельный клиент на пробу и закрывает его в `finally`.

### Риски относительно redis-py (и почему приемлемо)

| Риск | Почему ок для нашего профиля |
| --- | --- |
| Нет пайплайнов/MULTI | `RedisRateLimiter.allow` — `SET key 0 EX <window+1> NX` + `INCR` (N5): TTL гарантирован атомарно с момента создания, «вечных» ключей без TTL не бывает; раунд-трип `TTL` убран, `retry_after` считается локально от границы окна |
| Повтор команды после обрыва посреди ответа | записи, ушедшие в сокет, **не повторяются** (N5) — `INCR` не удваивает счётчик окна; повторяются только идемпотентные чтения или ошибки до отправки |
| TLS-нюансы (self-signed, mTLS до Redis) | `create_default_context()` покрывает CA-проверенные сертификаты; self-signed/mTLS — кандидат на `ssl.SSLContext` из файла при появлении `rediss://` в бою |
| Нет cluster/MOVED-редиректов | один инстанс или sentinel за прокси; при переходе на cluster — либо прокси (predixy/twemproxy), либо возврат к redis-py за тем же интерфейсом backend'а |
| Нет client-side caching/invalidation, pub/sub | не используем никогда |

Ключевой аргумент: свой клиент спрятан **за теми же протоколами** `TokenCache`
и `RateLimiterBackend` — если профиль вырастет (пайплайны, cluster), замена на
redis-py это снова одна фабрика, без изменения бизнес-логики.

### Интеграционный прогон против реального Redis

```bash
REDIS_TEST_URL=redis://localhost:6379/0 uv run pytest -m redis_integration
```

Тест помечен `@pytest.mark.redis_integration` и скипается без `REDIS_TEST_URL`;
пакет `redis` для него не требуется (клиент свой).
## Формат кэша токенов в Redis

Значения хранятся как envelope `{"k": <ключ>, "v": <значение>}`; при чтении ключ
сверяется. Записи старого формата считаются промахом и перезаписываются. RESP-клиент
ограничивает размер bulk (8 МБ), число элементов (10000), вложенность (8) и ожидание лока.
