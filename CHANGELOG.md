# Changelog

Все значимые изменения проекта документируются в этом файле.
Формат основан на [Keep a Changelog](https://keepachangelog.com/ru/1.1.0/),
версионирование — [SemVer](https://semver.org/lang/ru/).

## [Unreleased]

### Added

- Руководство `docs/SIZING.md`: расчёт числа подов, настройки под нагрузку и число
  активных пользователей, правила для клиентов; в `configuration.md` добавлены
  настройки пула соединений.

### Fixed

- `mkdocs.yml`: значение `site_description` взято в кавычки, сайт документации снова
  читается.

### Planned

- (заготовки следующих итераций: JSON-RPC batch, resources/prompts проксирование,
  private_key_jwt / mTLS client auth для token exchange)

## [0.10.0] - 2026-12-26

Исправления по результатам нагрузочного тестирования.

### Added

- Лимит одновременных запросов на пользователя и сервер
  (`MCP_GW_DOWNSTREAM_MAX_CONCURRENCY_PER_USER`, по умолчанию 8).
- `Retry-After` и `error.data.retryable` в отказах по перегрузке, метрика
  `mcp_gateway_overload_rejections_total`.

### Changed

- Отказы по перегрузке логируются на уровне `DEBUG` (вместо `gateway.bulkhead_exhausted`).
- В образе выключен access-лог uvicorn.

### Fixed

- Обрыв соединения при передаче тела больше не даёт traceback.
- Добавлена зависимость `sniffio`: без неё `httpcore` искал модуль на диске при каждой операции.

## [0.9.0] - 2026-12-25

Совместимость с mcp-server.

### Изменено (проверьте перед обновлением)

- При включённом auth шлюз не стартует, если `audience` сервера совпадает с `MCP_GW_JWT_AUDIENCE`.
- `tools/call` ждёт ответа `MCP_GW_DOWNSTREAM_TOOL_TIMEOUT_S` (35 c вместо 10 c).
- Таймаут ответа на `tools/call` открывает circuit breaker инструмента, а не всего сервера.
- Инструменты с тегом `gateway-internal` не попадают в `tools/list`.
- Чарт 0.7.0: egress разрешён и в namespace `mcp-server`.

### Добавлено

- Настройка сервера `trust_read_only_hints`: для инструментов с `readOnlyHint` хватает `scopes_read`.

## [0.8.0] - 2026-12-25

Исправления по результатам аудита. Есть изменения, ломающие совместимость.

### Изменено (проверьте перед обновлением)

- При нескольких серверах инструменты называются `<server>_<tool>`; прежнее поведение —
  `MCP_GW_TOOL_NAMESPACE=collision`.
- `POST /admin/invalidate-cache` без `MCP_GW_ADMIN_TOKEN` отключён (403).
- Строгий старт: при auth обязательны issuer, audience, JWKS URL и асимметричные алгоритмы;
  сервер с `audience` требует настроенного обмена токенов.
- Scopes проверяются при включённом auth и без обмена токенов.
- `Mcp-Session-Id` подписан и привязан к пользователю; чужой или поддельный — `404`/`-32002`.
- Notifications получают `202`; неизвестный инструмент — `-32602`; новые коды `-32002`, `-32029`.
- Чарт: требует CIDR IdP и client secret, не перезаписывает `existingSecret`, не создаёт
  ConfigMap `services.yaml`, встроенный Redis — `deploy/<chart>-redis-store`.

### Добавлено

- Rate limit, `MCP_GW_SESSION_SECRET`, пароль и таймауты Redis, лимиты размера и времени
  ответа сервера, лимит кэша токенов.
- MCP-handshake и сессии с downstream-серверами; проверка с официальным MCP Python SDK 2.4.1.

### Исправлено

- Пустой список инструментов больше не кэшируется на весь TTL, если downstream-серверы
  не ответили (например, шлюз стартовал раньше них): повторный опрос через 5 секунд.
- Настоящие MCP-клиенты: `initialize`, уведомления, вызовы stateful-серверов.
- Circuit breaker: одна пробная попытка в half-open.
- JWKS: работа на старых ключах при сбое IdP, ограничение внеочередных загрузок.
- Чарт: неверные имена переменных state store и pod id, лимит запроса в виде `1.048576e+06`
  (приложение не стартовало), шаблоны с несуществующей функцией `warn`, NetworkPolicy,
  блокировавшая встроенный Redis.
- CI: ошибка синтаксиса, из-за которой workflow не запускался.

### Удалено

- API изменения реестра в state store и фоновые задачи `background_tasks` /
  `cache_refresher`: приложение их не использовало.

## [0.1.0] - YYYY-MM-DD

Первый публичный релиз **mcp-gateway** — MCP-шлюза для ИИ-агентов: единая точка входа
`POST /mcp`, агрегация инструментов, маршрутизация вызовов и token exchange до
per-service бэкендов.

### Added

#### Ядро шлюза (недели 1–2)

- `POST /mcp` — Streamable HTTP entrypoint, JSON-RPC 2.0 (parse/invalidate errors,
  явный отказ batch-запросов).
- Реестр downstream MCP-серверов (`MCP_GW_MCP_SERVERS`): name/url/headers/enabled.
- Агрегация `tools/list` с fan-out и graceful degradation
  (`_gateway_meta.degraded_servers`).
- Маршрутизация `tools/call`: namespace-карта агрегации → `X-MCP-Server` header →
  `params.server`; routing-hint не утекает апстриму.

#### Устойчивость (недели 3–4)

- DownstreamClient: httpx-пул, hard connect/read timeouts.
- Retry с exponential backoff + full jitter — только идемпотентные методы.
- Bulkhead: лимит in-flight запросов per-server (`BulkheadExhaustedError`).
- Circuit breaker per-server с авто-recovery и экспортом состояний в метрики.

#### Наблюдаемость (неделя 4)

- Prometheus `/metrics`: счётчики/гистограммы по path+status (включая 401/413).
- OpenTelemetry tracing; сквозной `X-Trace-ID` (заголовок запроса/ответа, логи).
- structlog: JSON-логи с trace_id/target_server-контекстом.

#### Безопасность и auth (недели 5–6)

- OAuth 2.1 resource server: JWT-auth middleware (JWKS-кэш с TTL, iss/aud/exp,
  RS256), `/healthz` + `/readyz` (gate по JWKS и достижимости серверов).
- Payload guard middleware: hard cap тела запроса (413, в т.ч. при lying
  Content-Length) — DoS-защита.
- Token exchange (RFC 8693): per-service audience + scopes read/write по типу
  операции; pre-check scope'ов агента до IdP; кэш обменных токенов; строгий `-32001`
  без утечки деталей IdP клиенту.

#### Deployment (недели 7–8)

- Multi-stage Dockerfile: non-root (uid/gid 10001), минимальный runtime-слой.
- Helm-чарт `helm/mcp-gateway`: Deployment (probes liveness/readiness,
  resources requests/limits, securityContext, readOnlyRootFilesystem), Service,
  HPA v2 (CPU+memory + behavior-политики scale-up/down), ConfigMap `services.yaml`,
  Secret для client secret token exchange (`create` / `existingSecret`), NOTES.txt.
- **E2E-стенд** `e2e/`: Docker Compose (Mock IdP с JWKS/token endpoint и журналом
  обменов + demo-backend + mcp-server с тестовой OpenAPI-спекой + gateway) и скрипт
  `run_e2e.sh` / `e2e_test.py` — эмуляция ИИ-агента: tools/list → search_operations →
  invoke_operation, проверка состоявшегося token exchange и негативная проверка 401.

#### Документация (неделя 8)

- MkDocs-сайт: index (Quick Start), architecture, configuration (все `MCP_GW_*`,
  поля `services.yaml`, маппинг Helm values), troubleshooting (чек-лист).
- `.env.example` с полным описанием переменных; docs/SECURITY.md, docs/COMPATIBILITY.md.

### Security

- Client secret token exchange — только env/K8s Secret; никогда не логируется и не
  эхоится клиенту.
- Санитизация upstream-ошибок: клиент видит сообщение, URL/тип — в логах.
- Non-root контейнер, drop ALL capabilities, seccomp RuntimeDefault.

---

<!-- Шаблон релиза:
     1. Заменить YYYY-MM-DD на дату публикации.
     2. Перенести выдержки из Unreleased при наличии.
     3. git tag -a v0.1.0 -m "v0.1.0" && git push origin v0.1.0
     4. GitHub Release: теги, артефакты (image digest, helm package), текст секции.
-->
