# Руководство администратора mcp-gateway

Руководство описывает установку, настройку и сопровождение шлюза. Назначение и устройство — в [`architecture.md`](architecture.md), требования — в [`requirements.md`](requirements.md), проверки и диагностика — в [`runbook.md`](runbook.md).

## Содержание

1. [Подготовка](#подготовка)
2. [Деплой в Kubernetes](#деплой-в-kubernetes)
3. [Импорт спецификации API](#импорт-спецификации-api)
4. [Мониторинг](#мониторинг)
5. [Расшифровка кодов ошибок](#расшифровка-кодов-ошибок)
6. [Обновление и откат](#обновление-и-откат)

## Подготовка

### Что нужно до деплоя

| Что | Требование |
| --- | --- |
| Кластер | Kubernetes с `kubectl` и доступом к namespace шлюза. Для Helm — Helm 3 |
| Образ | Собранный образ в реестре (`bash scripts/build.sh --push`) или готовый из `ghcr.io/mvtataurov-tech/mcp-gateway` |
| IdP | JWKS-адрес, issuer, token endpoint с grant `token-exchange` (RFC 8693) |
| Клиент IdP для шлюза | Confidential-клиент с правом token exchange, `client_id` и `client_secret` |
| Ресурсы IdP | Для каждого сервиса зарегистрирована audience (например, `api://billing`), клиенту шлюза разрешён обмен на неё |
| Сервисы | Каждый сервис проверяет токен своей audience и доступен из namespace шлюза |
| Спеки | OpenAPI 3.x по одному файлу на сервис |

### Настройка IdP

1. Опубликуйте JWKS и укажите issuer, который попадает в `iss` токенов.
2. Токены агентов выпускайте с `aud=mcp-gateway` (значение `MCP_RESOURCE_AUDIENCE`) и хотя бы одним scope из `MCP_REQUIRED_SCOPES`, например `mcp.invoke`.
3. Создайте клиента шлюза, включите для него grant `token-exchange` и аутентификацию `client_secret_basic` (или `client_secret_post`).
4. Для каждого сервиса разрешите клиенту шлюза обмен на audience сервиса и выдачу scopes из `scopes_read` и `scopes_write`.
5. Обменный токен должен сохранять `sub` или `client_id` пользователя: по ним сервис видит, чей это вызов.

Схема токенов и проверок — в [`auth.md`](auth.md).

### Секреты

Секреты хранятся только в Kubernetes Secret или в переменных окружения CI. В ConfigMap, образе и git их быть не должно.

```bash
kubectl -n mcp-gateway create secret generic mcp-gateway-secrets \
  --from-literal=MCP_TOKEN_EXCHANGE_URL='https://idp.internal/realms/main/protocol/openid-connect/token' \
  --from-literal=MCP_TOKEN_EXCHANGE_CLIENT_ID='mcp-gateway' \
  --from-literal=MCP_TOKEN_EXCHANGE_CLIENT_SECRET='<секрет клиента>'
```

Все три значения нужны для работы token exchange. Если задана лишь часть, вызовы сервисов отклоняются при включённом auth. Для backend'а Redis с паролем добавьте `MCP_REDIS_URL` с учётными данными в процентной записи (`p%40ss` для `p@ss`).

## Деплой в Kubernetes

Доступны два способа: манифесты `deploy/k8s/` со скриптом `scripts/deploy.sh` и Helm-чарт `deploy/helm/mcp-gateway`. Оба дают одинаковую конфигурацию: 2 реплики, непривилегированный пользователь, `readOnlyRootFilesystem`, probes `/health` и `/ready`, rolling update без недоступности.

### Шаг 1. Настройте конфигурацию

Основные параметры задаются в `deploy/k8s/01-configmap.yaml` (или в `values.yaml` для Helm):

| Параметр | Что указать |
| --- | --- |
| `MCP_OIDC_ISSUER_URL` | issuer IdP, без завершающего `/`, если IdP его не добавляет в `iss` |
| `MCP_OIDC_JWKS_URL` | адрес JWKS |
| `MCP_RESOURCE_AUDIENCE` | audience входящих токенов (по умолчанию `mcp-gateway`) |
| `MCP_REQUIRED_SCOPES` | scopes, один из которых обязателен для вызова tools |
| `MCP_SERVICES_CONFIG_PATH` | путь к `services.yaml` внутри pod'а (`/etc/mcp-gateway/services.yaml`) |
| `MCP_TRUST_PROXY_HEADERS`, `MCP_TRUSTED_PROXIES` | при работе за ingress: доверенные адреса прокси (IP или CIDR) |
| `MCP_READY_REQUIRED_SERVICES` | критичные сервисы для `/ready`; при нескольких сервисах задайте явно |
| `MCP_METRICS_TOKEN` | токен для `/metrics` (лучше в Secret) |

Полный список настроек — в [README](../README.md#настройки). Образец значений — [`.env.example`](../.env.example).

Политики сервисов описываются в `services.yaml` (ConfigMap `mcp-gateway-services`). Формат и добавление сервиса — в разделе [«Импорт спецификации API»](#импорт-спецификации-api).

### Шаг 2а. Деплой манифестами

```bash
# образ собирается и публикуется отдельно
bash scripts/build.sh --push

# применить манифесты, создать Secret из env, обновить образ, дождаться rollout
MCP_TOKEN_EXCHANGE_CLIENT_SECRET='<секрет>' \
MCP_TOKEN_EXCHANGE_CLIENT_ID='mcp-gateway' \
IMAGE=ghcr.io/mvtataurov-tech/mcp-gateway:<тег> \
  bash scripts/deploy.sh
```

Скрипт выполняет шаги: создаёт namespace при отсутствии, применяет `deploy/k8s/0*.yaml`, создаёт Secret из переменных окружения, подставляет образ, ждёт `rollout status` (180 с) и проверяет `/health` и `/ready` внутри pod'а. Скрипт создаёт в Secret только `MCP_TOKEN_EXCHANGE_CLIENT_ID` и `MCP_TOKEN_EXCHANGE_CLIENT_SECRET`; `MCP_TOKEN_EXCHANGE_URL` добавьте в ConfigMap `01-configmap.yaml` или в Secret.

Переменные скрипта: `K8S_NAMESPACE` (по умолчанию `mcp-gateway`), `DEPLOYMENT`, `CONTAINER`, `ROLLOUT_TIMEOUT`, `SMOKE_URL` (проверка по внешнему адресу).

| Манифест | Роль |
| --- | --- |
| `01-configmap.yaml` | Настройки шлюза без секретов |
| `02-services-configmap.yaml` | `services.yaml` с политиками сервисов |
| `03-deployment.yaml` | Deployment: 2 реплики, probes, ограничения безопасности |
| `04-service.yaml` | ClusterIP, порт 80 → 8080 |
| `05-networkpolicy.yaml` | Ограничение входящего и исходящего трафика; подправьте namespace'ы и CIDR |
| `secret.example.yaml` | Образец Secret; сам скрипт его не применяет |

### Шаг 2б. Деплой Helm

```bash
kubectl create namespace mcp-gateway
# Secret с token exchange создаётся заранее (см. «Секреты»)

helm upgrade --install mcp-gateway deploy/helm/mcp-gateway \
  --namespace mcp-gateway \
  --set image.tag=<тег> \
  --set oidc.issuerUrl=https://idp.internal/realms/main \
  --set oidc.jwksUrl=https://idp.internal/realms/main/protocol/openid-connect/certs \
  --set-file servicesConfig=services.yaml
```

По умолчанию чарт разворачивает baseline без Redis: `backends.tokenCache=memory`, `backends.rateLimit=local`, включены HPA (2–8 реплик, 70% CPU) и PodDisruptionBudget. Service слушает порт 80 и направляет трафик на 8080. Если `image.tag` пуст, берётся версия приложения из чарта; в production задавайте тег или digest явно.

### Шаг 3. Подключите спеки сервисов

Спека должна быть доступна шлюзу по пути из `spec_path` или по адресу из `spec_url`. Варианты:

- `spec_url`: шлюз скачивает спеку при старте (https и хост из `MCP_ALLOWED_HOSTS`). Самый простой путь для Helm.
- `spec_path` и ConfigMap: каждая спека — файл в ConfigMap `mcp-gateway-specs`, смонтированном в `/etc/mcp-gateway/specs/`. Размер ConfigMap не больше 1 МиБ.
- `spec_path` и свой образ: спеки копируются в образ на этапе сборки.

Пример для манифестов (добавьте в `03-deployment.yaml`):

```bash
kubectl -n mcp-gateway create configmap mcp-gateway-specs \
  --from-file=orders.yaml=specs/orders.openapi.yaml \
  --from-file=customers.yaml=specs/customers.openapi.yaml
```

```yaml
# volumeMounts контейнера
- name: specs
  mountPath: /etc/mcp-gateway/specs
  readOnly: true
# volumes pod'а
- name: specs
  configMap:
    name: mcp-gateway-specs
```

В чарте Helm такого тома нет: используйте `spec_url` или добавьте том в шаблон `deployment.yaml`. Не монтируйте том поверх `/etc/mcp-gateway`: там лежит `services.yaml`.

### Шаг 4. Проверьте деплой

```bash
kubectl -n mcp-gateway get pods,deploy,svc
kubectl -n mcp-gateway port-forward svc/mcp-gateway 8080:80 &

curl -s localhost:8080/health          # {"status":"ok"}
curl -s localhost:8080/ready           # {"status":"ready"}

# без токена шлюз должен ответить 401
curl -s -o /dev/null -w '%{http_code}\n' localhost:8080/mcp \
  -H 'Content-Type: application/json' -H 'Accept: application/json, text/event-stream' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{}}'

# с токеном IdP (aud=mcp-gateway): должны вернуться whoami, list_services и инструменты сервисов
curl -s localhost:8080/mcp -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' -H 'Accept: application/json, text/event-stream' \
  -d '{"jsonrpc":"2.0","id":2,"method":"tools/list","params":{}}'
```

Если `/ready` отвечает 503, смотрите [расшифровку](#ответы-ready) и логи (`kubectl -n mcp-gateway logs deploy/mcp-gateway`).

### Включение Redis (по необязательному выбору)

Redis нужен, когда требуется общий кэш токенов или точный распределённый лимит.

1. Поднимите Redis с TLS (`rediss://`), ACL-пользователем, у которого доступны команды `GET`, `SET`, `DEL`, `INCR`, `EXPIRE`, `TTL`, `PING`, `EVAL` на ключи `mcp-gw:*`, и сетевой изоляцией только для pod'ов шлюза.
2. Задайте `MCP_REDIS_URL` в Secret.
3. Переключите нужные backend'ы: `MCP_TOKEN_CACHE_BACKEND=redis`, `MCP_RATE_LIMIT_BACKEND=redis`. Для Helm: `--set redis.enabled=true --set redis.url=… --set backends.tokenCache=redis --set backends.rateLimit=redis`.
4. Выполните rolling restart. `/ready` начнёт проверять Redis.

Подмены `redis → memory` при сбое нет: при недоступном Redis `/ready` отвечает 503, а лимитер действует по `MCP_RATE_LIMIT_ON_ERROR`. Подробности — в [`state-backends.md`](state-backends.md).

## Импорт спецификации API

### Что должна содержать спека

- Формат: OpenAPI 3.x, YAML или JSON (расширение `.json` читается как JSON, остальное как YAML).
- Размер до 10 МБ, до 1 000 000 узлов после раскрытия YAML-алиасов, глубина до 64. Циклические алиасы отклоняются.
- У каждой операции должен быть уникальный `operationId`: по нему работают `describe_operation` и `invoke_operation`. Повторы пишутся в лог.
- Операции, которые нужно открыть агентам напрямую, помечаются тегом `agent`. Описание и `summary` пишите так, чтобы агент понял назначение операции.
- Расширения `x-*` из спеки удаляются, описания и перечисления сокращаются.
- Header-параметры с запрещёнными именами (`Authorization`, `X-Forwarded-*`, `X-User-*`, `X-Tenant-ID` и др.) удаляются из спеки сервиса; в meta-tools запрос с таким параметром отклоняется ошибкой `invalid_header_param`. Свои имена добавляются в `MCP_FORBIDDEN_HEADERS` (через запятую).
- Адрес вызова берётся из `base_url` политики. Для legacy-спеки адрес задаёт `MCP_LEGACY_BASE_URL`, иначе используется `servers[0]` спеки.

### Какие операции станут инструментами

Правила применяются сверху вниз, первое совпадение побеждает:

| № | Условие | Результат |
| --- | --- | --- |
| 1 | Путь содержит сегмент `internal`, `admin` или `health` на любой глубине (без учёта регистра) | Исключается, даже с тегом `agent` |
| 2 | Метод `TRACE` или `OPTIONS`; `DELETE` при `expose_destructive: false` | Исключается |
| 3 | Тег `agent` | Прямой MCP-инструмент |
| 4 | Всё остальное | Не инструмент; доступно через `invoke_operation` (только legacy-спека) |

Имена инструментов сервиса имеют вид `<имя сервиса>_<operationId>`.

### Добавить сервис

1. Подготовьте спеку и положите её в место из шага 3 деплоя либо опубликуйте по https.
2. Добавьте запись в `services.yaml`:

   ```yaml
   services:
     - name: crm                           # уникальное имя, становится префиксом инструментов
       base_url: https://crm.internal.example
       audience: api://crm                 # audience обменного токена
       spec_path: /etc/mcp-gateway/specs/crm.yaml   # или spec_url: https://…
       scopes_read: [crm.read]             # для GET/HEAD
       scopes_write: [crm.write]           # для остальных методов
       api_version: "2024-11-01"           # необязательно: заголовок X-API-Version
       timeout: 15.0                       # секунд
       max_retries: 2
       rate_limit_per_minute: 200          # необязательно: иначе MCP_RATE_LIMIT_RPM
       cb_failure_threshold: 5
       cb_recovery_seconds: 60.0
       expose_destructive: false           # true открывает DELETE с тегом agent
   ```

   Если заданы и `spec_path`, и `spec_url`, используется `spec_path`. Полный образец — [`services.example.yaml`](../services.example.yaml).
3. В IdP зарегистрируйте audience `api://crm`, разрешите клиенту шлюза обмен на неё и заведите scopes `crm.read` и `crm.write`.
4. Если `MCP_ALLOWED_HOSTS` не пуст, добавьте хосты `base_url` и `spec_url`.
5. Если в кластере больше одного сервиса, добавьте имя в `MCP_READY_REQUIRED_SERVICES`, когда его отказ должен выводить pod из балансировки.
6. Обновите ConfigMap и перезапустите шлюз:

   ```bash
   kubectl -n mcp-gateway apply -f deploy/k8s/02-services-configmap.yaml
   kubectl -n mcp-gateway rollout restart deployment/mcp-gateway
   ```

   Для Helm повторите `helm upgrade` с обновлённым `--set-file servicesConfig=services.yaml`.

### Обновить спеку

Спека читается при старте. После замены файла или появления новой версии по `spec_url` перезапустите шлюз (`rollout restart`). Если сервис не смонтировался (спека недоступна, битая или слишком большая), шлюз стартует без него, пишет предупреждение «Спека сервиса … не загружена» и повторяет попытку через 15 с, увеличивая паузу до 300 с. Когда не смонтирован ни один сервис и нет legacy-спеки, `/ready` отвечает 503.

### Legacy-спека (один сервис без `services.yaml`)

Задайте `MCP_OPENAPI_SPEC_PATH` или `MCP_OPENAPI_SPEC_URL`, а при включённом token exchange добавьте `MCP_LEGACY_AUDIENCE`, а при необходимости `MCP_LEGACY_SCOPES_READ` и `MCP_LEGACY_SCOPES_WRITE`. Без audience `invoke_operation` отвечает `legacy_audience_missing`, а запросов вниз без токена не будет. Legacy-спека нужна и для `search_operations`: индекс строится по ней.

### Проверить импорт

1. В логе при старте: «Спека сервиса … загружена из …» и отсутствие предупреждений о пропуске.
2. `tools/list` с токеном: присутствуют инструменты `<сервис>_…`.
3. `list_services` возвращает имя, audience и scopes сервиса.
4. Пробный вызов инструмента: в логе downstream-сервиса виден токен с нужной audience и scope.
5. `make check-auth` (локально) воспроизводит весь поток с мок-IdP и мок-сервисом.

### Типичные ошибки спеки

| Сообщение в логе | Причина и действие |
| --- | --- |
| `Спека … слишком большая` | Файл или ответ больше 10 МБ. Уменьшите спеку или отдайте только нужные операции |
| `глубина вложенности больше 64`, `развёрнутый размер больше 1000000 узлов`, `циклическая ссылка` | Раздутые или зацикленные YAML-алиасы. Раскройте алиасы или упростите спеку |
| `вложена слишком глубоко`, `разобрана не в mapping` | Документ не является OpenAPI-объектом. Проверьте формат |
| `спека недоступна`, `Спека сервиса … не загружена` | Путь, сеть, DNS или TLS. Проверьте `spec_path`, том ConfigMap, `spec_url` и NetworkPolicy |
| `требуется https://` | `spec_url` по http. Используйте https или `MCP_ALLOW_INSECURE_URLS=true` для dev |
| `не входит в MCP_ALLOWED_HOSTS` | Хост `spec_url`, `base_url`, IdP или JWKS не в списке разрешённых |
| Ни одного инструмента у сервиса | В спеке нет тега `agent`, либо пути попали под исключения (`internal`/`admin`/`health`, `DELETE`) |

## Мониторинг

| Эндпоинт | Назначение |
| --- | --- |
| `GET /health` | Liveness, всегда 200 при живом процессе |
| `GET /ready` | Readiness: 200 `ready` или 503 `not_ready` |
| `GET /metrics` | JSON-метрики; при заданном `MCP_METRICS_TOKEN` нужен `Authorization: Bearer <токен>` |

Метрики:

| Метрика | Смысл |
| --- | --- |
| `requests_total`, `errors_total`, `latency_seconds` | Вызовы вниз, ошибки и задержки по сервисам |
| `token_exchange_total`, `token_exchange_errors_total` | Число обменов и ошибок обмена; рост без кэша — признак нагрузки на IdP |
| `token_cache_errors_total` | Сбои кэша токенов (обмен продолжается напрямую) |
| `rate_limit_backend_errors_total` | Сбои backend'а лимитера |
| `circuit_breaker` | Состояние breaker'ов: `closed`, `half_open`, `open` |

На что настроить оповещения: не готовые реплики (`/ready` 503), открытые breaker'ы, всплеск `errors_total`, ненулевые `token_cache_errors_total` и `rate_limit_backend_errors_total`, рост 401 и 429 на `/mcp`.

## Расшифровка кодов ошибок

Ошибки приходят на четырёх уровнях: HTTP-ответ на `/mcp`, ответ `/ready`, код в результате инструмента, ошибка IdP внутри `token_exchange_failed`.

### HTTP-ответы на `/mcp`

| Код | Поле `error` | Причина | Что делать |
| --- | --- | --- | --- |
| 401 | `invalid_token` | Нет токена, токен просрочен, неверная подпись, `iss`, `aud` или алгоритм | Проверьте `aud` и `iss` токена, срок жизни, синхронизацию часов, `MCP_OIDC_ISSUER_URL`. В логе: «JWT не подтверждён ни одним ключом» |
| 403 | `invalid_token` (в описании есть `scope`) | Недостаточно scopes | Выдайте токену scope из `MCP_REQUIRED_SCOPES` |
| 413 | `request_too_large` | Тело запроса больше `MCP_MAX_REQUEST_BYTES` | Уменьшите запрос или увеличьте лимит |
| 429 | `too_many_requests` | Слишком много неудачных проверок токена с одного IP; `Retry-After` в секундах | Исправьте токен клиента; подождите. Проверьте `MCP_TRUSTED_PROXIES`, иначе IP общий для всех |
| 503 | `temporarily_unavailable` | IdP или JWKS недоступны, годных ключей нет; `Retry-After: 10` | Токен менять не нужно; проверьте IdP и сеть до JWKS |

Для `/metrics`: 401 `unauthorized` при неверном `MCP_METRICS_TOKEN`.

### Ответы `/ready`

| Код | Тело | Причина |
| --- | --- | --- |
| 200 | `{"status":"ready"}` | Всё в порядке |
| 200 | `{"status":"ready","degraded":[…]}` или `"degraded": <число>` | Открыт breaker некритичного сервиса (при `MCP_READY_REQUIRED_SERVICES`). Имена показываются при `MCP_READY_VERBOSE_ERRORS=true`, иначе число |
| 503 | `"error":"OpenAPI-спека не загружена"` | Нет ни legacy-спеки, ни смонтированных сервисов |
| 503 | `"error":"circuit_breaker_open"` | Открыт breaker критичного сервиса (подробный текст с именами — при verbose). Состояние в `/metrics`, `circuit_breaker` |
| 503 | `"error":"redis_unavailable"` | Redis не отвечает при `backend=redis` |
| 503 | `"error":"jwks_unavailable"` | Кэш JWKS пуст: IdP недоступен при холодном старте |

### Коды ошибок инструментов

Meta-tools и billing-tools возвращают словарь `{"error": "<код>", "message": "…", "hint": "…"}`. Инструменты, сгенерированные из спеки, возвращают ошибку MCP с текстом из той же таблицы.

#### Доступ и лимиты

| Код | Причина | Что делать |
| --- | --- | --- |
| `unauthenticated` | Auth включён, а токена вызывающего нет | Передайте Bearer-токен |
| `unidentified_caller` | Нет `client_id`, `sub` и IP: нечем идентифицировать вызывающего | Проверьте claims токена и `MCP_TRUSTED_PROXIES` |
| `invalid_tenant` | Claim `tenant_id` — не строка и не целое число (список, объект, bool), содержит управляющие символы или длиннее 128 символов | Исправьте claim на стороне IdP; вызов без tenant не выполняется, чтобы токены разных tenant не делили кэш |
| `insufficient_scopes` | У вызывающего нет ни одного scope из `MCP_REQUIRED_SCOPES` | Выдайте нужный scope в IdP |
| `rate_limited` | Превышен лимит запросов; поле `retry_after_seconds` | Повторите после паузы или увеличьте `MCP_RATE_LIMIT_RPM` / `rate_limit_per_minute` |
| `rate_limit_backend_unavailable` | Redis лимитера недоступен при `fail_closed` | Восстановите Redis; `fail_open` — осознанное послабление |
| `circuit_open` | Breaker сервиса открыт; поле `retry_after_seconds` | Подождите; проверьте сервис или IdP |
| `no_auth_context` | `whoami` вызван без auth-контекста (dev-режим) | Включите auth или проверяйте с токеном |

#### Token exchange

| Код | Причина | Что делать |
| --- | --- | --- |
| `token_exchange_not_configured` | Не заданы `MCP_TOKEN_EXCHANGE_URL`, `_CLIENT_ID`, `_CLIENT_SECRET` | Задайте все три значения |
| `token_exchange_failed` | IdP отклонил обмен; в `message` код IdP | См. ниже |
| `legacy_audience_missing` | Обмен настроен, а для legacy-сервиса нет `MCP_LEGACY_AUDIENCE` | Задайте audience |

Коды IdP внутри `token_exchange_failed`:

| Код IdP | Значение | Что делать |
| --- | --- | --- |
| `invalid_grant` | Входящий токен истёк или не подходит для обмена | Обновить токен пользователя |
| `invalid_scope` | Запрошены scopes, не разрешённые клиенту или сервису | Сверьте `scopes_read`/`scopes_write` и права клиента шлюза в IdP |
| `unauthorized_client` | Клиент шлюза не вправе делать token exchange | Проверьте `MCP_TOKEN_EXCHANGE_CLIENT_ID` и секрет, включите grant на IdP |
| `invalid_target` | IdP не знает audience | Сверьте `audience` политики с ресурсом в IdP |
| `unsupported_grant_type` | Grant `token-exchange` выключен | Включите для клиента шлюза |

Ответы IdP 5xx и 429 повторяются автоматически; прикладные 4xx не повторяются и breaker не открывают.

#### Вызов через `invoke_operation`

| Код | Причина |
| --- | --- |
| `invalid_argument` | Некорректный аргумент инструмента (например, слишком длинный `query` или неверное значение у billing-tool) |
| `not_found` | Неизвестный `operation_id`; найдите его через `search_operations` |
| `ambiguous_parameter` | Имя параметра встречается в нескольких местах (path/query/header); используйте полное имя `in.name` |
| `missing_path_params` | Не переданы обязательные path-параметры |
| `invalid_path_param` | Значение path-параметра пустое, `.`, `..` или содержит управляющие символы |
| `unresolved_path_params` | В пути остались незаменённые `{…}` |
| `missing_required_params` | Не переданы обязательные query- или header-параметры, либо тело |
| `unknown_arguments` | Переданы аргументы, которых нет в спеке |
| `invalid_header_param` | Недопустимое имя или значение header-параметра, либо запрещённый заголовок |
| `unsupported_parameter_location` | Расположение параметра (например, cookie) не поддерживается |
| `request_failed` | Сетевой сбой при вызове сервиса |

#### Ответ сервиса

Ошибки HTTP сервиса приводятся к единому виду с полями `status_code`, `message`, `server_detail` (обрезан).

| Код | HTTP | Значение |
| --- | --- | --- |
| `validation_failed` | 422 | Сервис отклонил параметры; в `server_detail` описание полей |
| `unauthorized` | 401 | Сервис не принял токен: проверьте audience и `scopes` политики |
| `forbidden` | 403 | У токена нет прав на операцию в сервисе |
| `not_found` | 404 | Ресурс не найден |
| `upstream_error` | 5xx | Ошибка сервиса; поле `retry_after_seconds` из `Retry-After` |
| `http_error` | прочие 4xx | Прочая ошибка HTTP; для 429 есть `retry_after_seconds` |
| `response_too_large` | 413 | Ответ сервиса больше 1 МБ; уточните запрос |

### Ошибки старта

Сообщение в логе и причина остановки:

| Сообщение | Что сделать |
| --- | --- |
| `MCP_AUTH_ENABLED=true, но MCP_OIDC_JWKS_URL не задан` | Задайте JWKS или подтвердите dev-режим `MCP_DEV_MODE=true` (не для production) |
| `MCP_OIDC_JWKS_URL задан, но MCP_OIDC_ISSUER_URL пуст` | Задайте issuer |
| `MCP_JWT_ALGORITHM … недопустим` | Используйте RS256/RS384/RS512 или ES-алгоритм |
| `…=redis требует REDIS_URL` | Задайте `MCP_REDIS_URL` или переключите backend на `memory`/`local` |
| `MCP_RATE_LIMIT_WINDOW … слишком мало` | Окно не меньше 1 секунды |
| `Политика сервиса …` | Исправьте поле в `services.yaml` (тип, диапазон, дубликат имени) |
| `требуется https://` | Используйте https или `MCP_ALLOW_INSECURE_URLS=true` для dev |
| `не входит в MCP_ALLOWED_HOSTS` | Добавьте хост или исправьте URL |

Предупреждения при старте, на которые стоит реагировать: `MCP_TRUSTED_PROXIES` пуст при `MCP_TRUST_PROXY_HEADERS=true`, `/metrics` без токена, Redis без TLS, `base_url` по http, неизвестное имя в `MCP_READY_REQUIRED_SERVICES`, `MCP_READY_REQUIRED_SERVICES` не задан при нескольких сервисах.

## Обновление и откат

```bash
# обновление образа
kubectl -n mcp-gateway set image deployment/mcp-gateway mcp-gateway=ghcr.io/mvtataurov-tech/mcp-gateway:<новый тег>
kubectl -n mcp-gateway rollout status deployment/mcp-gateway --timeout=180s

# откат
kubectl -n mcp-gateway rollout undo deployment/mcp-gateway
```

Для Helm: `helm upgrade` с новым `image.tag` и `helm rollback mcp-gateway`. Rolling update идёт с `maxUnavailable: 0`: новые pod'ы принимают трафик после успешного `/ready`. Релизный процесс: тег `v*` запускает workflow `release.yml` (тесты, публикация образа в ghcr, деплой при `K8S_DEPLOY_ENABLED=true` и наличии secrets `KUBE_CONFIG` и `MCP_TOKEN_EXCHANGE_CLIENT_SECRET`).
