# Runbook: как запустить и проверить mcp-gateway

Четыре уровня проверки — от «поднялось» до полного E2E с авторизацией.
Везде вызовы скриптов через `bash` (файлы без exec-бита).

---

## Уровень 0. Зависимости и тесты (30 секунд)

```bash
make install          # uv sync: проект + dev-группа
make check            # ruff check + format --check + mypy strict + pytest
# или точечно:
make test             # только pytest (junit → reports/junit.xml)
bash scripts/test.sh -k auth        # один модуль/кейс
```

Ожидаемо: все тесты зелёные, `reports/junit.xml` создан.

---

## Уровень 1. Локальный запуск (dev-mode без auth)

```bash
make dev              # uvicorn на :8080; legacy-спеки нет → meta-tools + curated
```

В другом терминале:

```bash
curl -s localhost:8080/health   # {"status":"ok"}
curl -s localhost:8080/ready    # {"status":"not_ready", ...} — ок без спеки/сервисов

# MCP initialize вручную (streamable http, stateless):
curl -si localhost:8080/mcp \
  -H 'Content-Type: application/json' \
  -H 'Accept: application/json, text/event-stream' \
  -d '{"jsonrpc":"2.0","id":1,"method":"initialize",
       "params":{"protocolVersion":"2025-03-26","capabilities":{},
                 "clientInfo":{"name":"curl","version":"0"}}}'
```

Ожидаемо: `initialize` → 200 с JSON-RPC ответом (plain json или SSE `data:`).
В логах gateway — предупреждения dev-mode:
«JWKS не задан — стартует без Bearer-защиты», «Token exchange не настроен».

---

## Уровень 2. Полный E2E локально (auth + token exchange + сервисы)

Одной командой поднимается весь стек: **dev IdP** (JWKS + stub RFC 8693),
**два мок-сервиса** (orders :8081, customers :8082) и **gateway** с auth:

```bash
make smoke            # = bash scripts/smoke.sh
```

Что проверяет `scripts/smoke.py` (по пункту на требование недели 2):

| # | Проверка | Требование |
| --- | --- | --- |
| 1 | `/health`, `/ready → ready` | readiness учитывает смонтированные сервисы |
| 2 | `POST /mcp` **без** токена → **401** | OAuth 2.1 resource server |
| 3 | `tools/list` с Bearer: видны `whoami`, `list_services`, orders-инструмент | композиция mount |
| 4 | `whoami` → `client_id=agent-x` из входящего токена | on-behalf-of контекст |
| 5 | вызов orders-инструмента → мок получил Bearer с `aud=orders-api`, `scope=orders.read` | правильная audience/scopes обмена |

Ожидаемо в конце: `ИТОГ: все N проверок пройдены`, exit code 0.
Логи каждого процесса — `reports/smoke-{idp,orders,customers,gateway}.log`;
в логе gateway видны строки `token exchange ok: audience=orders-api …`.

### Ручной вариант уровня 2 (4 терминала)

```bash
# Терминал 1 — IdP:
make dev-idp                                   # :8090, JWKS + /token + /dev/token

# Терминал 2-3 — моки:
make dev-service NAME=orders    PORT=8081
make dev-service NAME=customers PORT=8082

# Терминал 4 — gateway с auth на dev IdP:
MCP_AUTH_ENABLED=true \
MCP_OIDC_ISSUER_URL=http://localhost:8090 \
MCP_OIDC_JWKS_URL=http://localhost:8090/jwks.json \
MCP_RESOURCE_AUDIENCE=mcp-gateway \
MCP_TOKEN_EXCHANGE_URL=http://localhost:8090/token \
MCP_TOKEN_EXCHANGE_CLIENT_ID=dev-gateway \
MCP_TOKEN_EXCHANGE_CLIENT_SECRET=dev-only-secret \
MCP_SERVICES_CONFIG_PATH=examples/services.local.yaml \
uv run python -m mcp_gateway.server
```

Ручная проверка через curl:

```bash
# 1. Минт входящего токена пользователя:
TOKEN=$(curl -s 'localhost:8090/dev/token?sub=user-42&client_id=agent-x&scopes=mcp.invoke' \
        | python3 -c 'import sys,json; print(json.load(sys.stdin)["access_token"])')

# 2. Без токена — ждём 401:
curl -s -o /dev/null -w '%{http_code}\n' localhost:8080/mcp \
  -H 'Content-Type: application/json' -H 'Accept: application/json, text/event-stream' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{}}'

# 3. С токеном — tools/list и вызов:
curl -s localhost:8080/mcp \
  -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' -H 'Accept: application/json, text/event-stream' \
  -d '{"jsonrpc":"2.0","id":2,"method":"tools/call",
       "params":{"name":"whoami","arguments":{}}}'
# → client_id=agent-x, scopes=[mcp.invoke]

# 4. Вызов сервисного инструмента (имя — из tools/list, префиксует fastmcp):
#    в ответе downstream_auth: {"aud": "orders-api", "scope": "orders.read", ...}
```

---

## Уровень 3. Docker-образ

```bash
make docker-build                       # тег = version+git sha (0.3.0-<sha>)
docker images | grep mcp-gateway

# Быстрая проверка образа без auth:
docker run --rm -p 8080:8080 mcp-gateway:<tag> &
curl -s localhost:8080/health           # {"status":"ok"}
```

Полный E2E на образе: моки и IdP остаются локальными, gateway — в контейнере
с `--add-host=host.docker.internal:host-gateway` (Linux: `--network host`),
URL'ы в env — через `host.docker.internal`.

---

## Уровень 4. Kubernetes

```bash
# Предусловия: kubectl + контекст; опционально repo/CI secrets.

# Сборка и push (локально нужен docker login в реестр):
bash scripts/build.sh --push --latest

# Деплой (secret из env — в git не попадает):
MCP_TOKEN_EXCHANGE_CLIENT_SECRET='<из Vault/K8s>' \
  bash scripts/deploy.sh
```

Что делает deploy.sh: namespace → apply `deploy/k8s/0*.yaml` → Secret из env
→ `set image` → `rollout status --timeout=180s` → smoke `/health` + `/ready`
внутри пода.

Ручная проверка после деплоя:

```bash
kubectl -n mcp-gateway get pods,deploy,svc
curl -s https://<ingress>/health                      # или port-forward:
kubectl -n mcp-gateway port-forward svc/mcp-gateway 8080:80 &
curl -s localhost:8080/ready                          # {"status":"ready"}

# 401 без токена (auth включён в ConfigMap):
curl -s -o /dev/null -w '%{http_code}\n' localhost:8080/mcp \
  -H 'Content-Type: application/json' -H 'Accept: application/json, text/event-stream' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{}}'

# С реальным токеном IdP (aud=mcp-gateway) — tools/call whoami.
```

Перед деплоем подкрутить `deploy/k8s/01-configmap.yaml` (issuer/JWKS/Redis)
и `02-services-configmap.yaml` (реальные base_url/scopes сервисов).

---

## CI-проверка

- **PR/push в main** → `ci.yml`: lint, тесты (junit-артефакт), docker build.
- **Тег `v*`** → `release.yml`: тесты → push в ghcr (`TAG=${GITHUB_REF_NAME#v}`)
  → деплой при repo variable `K8S_DEPLOY_ENABLED=true`
  (secrets: `KUBE_CONFIG`, `MCP_TOKEN_EXCHANGE_CLIENT_SECRET`).

---

## Эксплуатационные заметки (аудит)

- Остановка пода: preStop 3 с + `MCP_SHUTDOWN_TIMEOUT` (20 с) укладываются в
  `terminationGracePeriodSeconds: 40`; при увеличении таймаута поднимайте оба.
- `/metrics`: задайте `MCP_METRICS_TOKEN` или закройте порт NetworkPolicy
  (`deploy/k8s/05-networkpolicy.yaml`, подправьте namespace'ы и egress).
- За балансировщиком обязательно задайте `MCP_TRUSTED_PROXIES` (IP/CIDR), иначе
  при `MCP_TRUST_PROXY_HEADERS=true` в логе будет предупреждение, а ключ rate
  limit подделывается заголовком.
- `/ready` отдаёт 503 при открытом breaker и при пустом кэше JWKS.
- Проверки перед релизом: `ruff check`, `black --check`, `mypy --strict
  src/mcp_gateway/`, `pytest`; в CI дополнительно pip-audit и gitleaks.

## Troubleshooting

| Симптом | Причина / что смотреть |
| --- | --- |
| `/mcp` → 401 с валидным токеном | не совпал `aud` (`MCP_RESOURCE_AUDIENCE`) или `iss` (`MCP_OIDC_ISSUER_URL`, без trailing slash); лог gateway: «JWT не подтверждён ни одним ключом» |
| `/mcp` → 401, JWKS задан, но токен свежий | рассинхрон часов (>leeway) или IdP отдаёт другой `kid` — rotation fallback пробует все ключи кэша, TTL кэша `MCP_JWKS_CACHE_TTL` |
| Сервисный вызов без `Authorization` внизу | в логах «Token exchange не настроен» → не заданы все три `MCP_TOKEN_EXCHANGE_*`; или dev-mode passthrough (нет auth-контекста) |
| `/ready → not_ready` (HTTP **503**) | нет ни legacy-спеки, ни смонтированных сервисов (все спеки битые); либо JWKS/Redis недоступен. K8s httpGet-проба видит 503 и не пускает трафик |
| Warning на старте «Redis … без TLS» | `backend=redis` и `MCP_REDIS_URL` не `rediss://`: токены в Redis plaintext. Включите TLS + ACL + сетевую изоляцию (docs/state-backends.md, N14) |
| `invoke_operation → legacy_audience_missing` | token exchange настроен, но `MCP_LEGACY_AUDIENCE` не задан — fail closed. Задайте audience legacy-сервиса (N2) |
| `rate_limit_backend_unavailable` | Redis лимитера лёг при `MCP_RATE_LIMIT_ON_ERROR=fail_closed`. Проверьте Redis; `fail_open` — осознанное послабление (N6) |
| Сервис пропущен при старте | «Сервис … пропущен: спека недоступна» — spec_path/spec_url; см. `reports/smoke-gateway.log` |
| Smoke падает на проверке 5 | мок получил токен, но не тот aud/scope → политики в `examples/services.local.yaml`; смотреть `downstream_auth` в ответе и лог dev-idp (`POST /token grant=… aud=…`) |
| Порт занят | `GATEWAY_PORT/ORDERS_PORT/CUSTOMERS_PORT/IDP_PORT` — env для smoke.sh |

## /ready: degraded и открытые breaker'ы

- Открытый breaker сервиса из `MCP_READY_REQUIRED_SERVICES` → 503; для прочих сервисов
  ответ 200 с `"degraded": [...]`. Если список пуст, любой открытый breaker даёт 503.
- Два breaker'а на сервис: IdP-обмен и HTTP-вызов (метрика `circuit_breaker`).
- Сервисы с недоступной спекой перемонтируются в фоне; смотрите логи `retry_mount`.
- Ошибка 503 `Retry-After` на /mcp означает недоступный JWKS; 429 — сработал лимит неудачных попыток auth.
- `token_exchange_not_configured`: задайте `MCP_TOKEN_EXCHANGE_URL` и клиентские данные.
- NetworkPolicy `05-networkpolicy.yaml` разрешает egress 443 и приватные сети; при нестандартных портах правьте.

## Аудит-3: эксплуатация

- Имена breaker'ов: `<service>` (обмен токена) и `<service>:http` (HTTP-вызов); в `MCP_READY_REQUIRED_SERVICES` указывайте имя сервиса.
- HTTP 500 не открывает breaker (только 502/503/504); `MCP_CB_COUNT_500=true` возвращает прежнее поведение.
- При нескольких сервисах задайте `MCP_READY_REQUIRED_SERVICES`, иначе открытый breaker любого сервиса даёт `/ready` 503 на всех подах (на старте предупреждение).
- `MCP_ALLOWED_HOSTS` проверяет также `MCP_TOKEN_EXCHANGE_URL` и `MCP_OIDC_JWKS_URL`.
- В production задавайте `MCP_READY_VERBOSE_ERRORS=false` (в манифестах так и есть; при true на старте предупреждение).

## Аудит-4: эксплуатация

- Спека с YAML-алиасами, раздувающимися свыше 1 000 000 узлов, циклом или глубиной > 64 отклоняется при загрузке (в логе «YAML-бомба»); сервис пропускается и перемонтируется фоном.
- `MCP_OPENAPI_SPEC_URL` и `spec_url` сервисов: только https (кроме `MCP_ALLOW_INSECURE_URLS=true`), хост должен входить в `MCP_ALLOWED_HOSTS`.
- Header-параметры спеки вроде `X-Forwarded-For` или `X-User-Id` шлюз не передаёт (ошибка `invalid_header_param`); свой список — `MCP_FORBIDDEN_HEADERS`. Те же заголовки убираются из спеки для сгенерированных инструментов: такие параметры в их схему не попадают.
- Тело входящего запроса больше `MCP_MAX_REQUEST_BYTES` (по умолчанию 1 МиБ) отклоняется с 413; тело без Content-Length (chunked) буферизуется до лимита и при превышении не передаётся приложению; при необходимости больших тел увеличьте значение или задайте 0 и ограничьте размер на ingress.
- Пароль и имя пользователя в `MCP_REDIS_URL` задаются в процентной записи (`p%40ss` для `p@ss`) и декодируются при подключении.
- Ответ IdP с JWKS без ключей не заменяет непустой кэш ключей; при `MCP_READY_VERBOSE_ERRORS=false` `/ready` не раскрывает имена сервисов.
- Кэш обменных токенов учитывает `azp`/`client_id` и `scope` исходного токена: токены одного `sub` с разными клиентом или правами не делят обменный токен.
