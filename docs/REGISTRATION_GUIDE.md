# Регистрация MCP-сервера в шлюзе

> Руководство для разработчиков микросервисов, которые хотят подключить свой
> MCP-сервер (или новый OpenAPI-сервис за mcp-server) к **mcp-gateway**.
>
> Пример сквозного сценария: сервис **notifications**.
> Смежные документы: [ADMIN_GUIDE.md](ADMIN_GUIDE.md), [configuration.md](configuration.md).

---

## 0. Требования к вашему mcp-server

Прежде чем регистрировать сервер в шлюзе, убедитесь:

- [ ] **Транспорт**: Streamable HTTP — `POST /mcp`, JSON-RPC 2.0; поддерживаются
      стандартные методы `tools/list` и `tools/call` (шлюз использует только их +
      форвард прочих);
- [ ] **OpenAPI-спека с тегом `agent`**: route maps mcp-server публикуют прямыми
      MCP-инструментами только операции, помеченные тегом **`agent`**. Без тега
      эндпоинты доступны лишь через meta-tools (`search_operations` →
      `describe_operation` → `invoke_operation`) — и шлюз «не увидит» ваших
      инструментов в агрегированном списке;
- [ ] **Таймауты**: шлюз ждёт ответ не дольше `MCP_GW_DOWNSTREAM_READ_TIMEOUT_S`
      (default 10s). Медленные операции должны отвечать быстрее либо требовать
      асинхронного паттерна; per-service `timeout` в `services.yaml` настраивает
      вызовы mcp-server → ваш REST-сервис;
- [ ] **Идемпотентность**: ретраи шлюза разрешены для идемпотентных методов —
      write-операции не дублируются только на стороне вашего сервера, если он сам
      идемпотентен (key/pagination);
- [ ] **Здоровье**: эндпоинт `/health` (используется kube-probe'ами mcp-server и
      readiness-пробами шлюза через `tools/list`);
- [ ] **Destructive-операции**: DELETE не публикуется инструментом по умолчанию —
      если он нужен агентам, потребуется `expose_destructive: true` (осознанное решение).

---

## Шаг 1. Подготовка OpenAPI-спецификации

Спека описывает ваш внутренний REST-сервис. Ключевые правила:

1. У каждой операции, которую агент должен видеть **прямым инструментом**, — тег `agent`;
2. Понятные `operationId`, `summary` и описания параметров — они попадают в
   `description`/`inputSchema` инструмента и в контекст агента;
3. Спека pinned: файл в образе mcp-server (`spec_path`) предпочтительнее URL.

Пример — спека сервиса notifications:

```yaml
openapi: "3.1.0"
info:
  title: Notifications API
  version: "1.0.0"
  description: Внутренний сервис уведомлений (email/push/webhook).
servers:
  - url: https://notifications.internal.example
paths:
  /notifications:
    get:
      operationId: listNotifications
      summary: Список уведомлений пользователя
      tags: [agent]                      # ← прямой MCP tool после регистрации
      parameters:
        - name: user_id
          in: query
          required: true
          schema:
            type: string
        - name: limit
          in: query
          schema:
            type: integer
            maximum: 100
      responses:
        "200":
          description: Страница уведомлений
  /notifications/{notification_id}/read:
    post:
      operationId: markNotificationRead
      summary: Отметить уведомление прочитанным
      tags: [agent]                      # write-операция → scopes_write при обмене
      parameters:
        - name: notification_id
          in: path
          required: true
          schema:
            type: string
      responses:
        "204":
          description: Отмечено
  /notifications/{notification_id}:
    delete:
      operationId: deleteNotification
      summary: Удалить уведомление
      tags: [admin]                      # без тега agent → не прямой tool;
      responses:                         # доступен через invoke_operation, если
        "204":                           # expose_destructive не включён — не попадёт
          description: Удалено
```

> Операция `deleteNotification` с тегом `admin` — демонстрация контракта: без тега
> `agent` она не публикуется инструментом. Валидация примеров доков (включая наличие
> хотя бы одной `agent`-операции) выполняется в CI — `tests/test_docs_validation.py`.

---

## Шаг 2. Запись в services.yaml / реестре шлюза

### 2.1 Helm values (продакшен)

Добавьте сервер в `config.mcpServers` — это единый источник: рендерится и в env
`MCP_GW_MCP_SERVERS`, и в ConfigMap `services.yaml`:

```yaml
config:
  mcpServers:
    - name: notifications
      url: http://notifications-mcp.mcp-system.svc.cluster.local:8080/mcp
      audience: api://notifications     # aud обменного токена для сервиса
      scopesRead: ["notifications.read"]
      scopesWrite: ["notifications.write"]
```

### 2.2 Per-service политики (services.yaml)

Политики mcp-server/шлюза — зеркало реестра (audience и scopes **обязаны совпадать**):

```yaml
services:
  - name: notifications
    base_url: https://notifications.internal.example   # ваш REST-сервис за mcp-server
    audience: api://notifications                      # тот же, что в реестре шлюза
    spec_path: specs/notifications.openapi.yaml        # спека из Шага 1 (файл в образе)
    scopes_read: ["notifications.read"]                # GET listNotifications → эти scopes
    scopes_write: ["notifications.write"]              # POST markNotificationRead → эти
    api_version: "2025-06-01"
    timeout: 15.0                                      # быстрее read-timeout шлюза (10s)
    max_retries: 2
    rate_limit_per_minute: 200
    cb_failure_threshold: 5
    cb_recovery_seconds: 60.0
    expose_destructive: false                          # deleteNotification скрыт от tools
```

### 2.3 Dev-вариант (compose / локальный запуск)

Без Helm реестр задаётся JSON-переменной `MCP_GW_MCP_SERVERS`:

```json
[
  {
    "name": "notifications",
    "url": "http://localhost:8090/mcp",
    "audience": "api://notifications",
    "scopes_read": ["notifications.read"],
    "scopes_write": ["notifications.write"]
  }
]
```

Применение на проде: `helm upgrade` → rolling restart (реестр живёт в env):

```bash
helm upgrade mcp-gateway ./helm/mcp-gateway -f gateway-values.yaml \
  --namespace mcp-system --wait --timeout 300s
```

---

## Шаг 3. Настройка доверия в IdP

Три сущности, которые настраивает администратор IdP (заявка/PR в репозиторий
конфигурации IdP):

1. **Аудитория (resource)** `api://notifications` — регистрируется как защищаемый API;
2. **Scopes** `notifications.read` / `notifications.write` — объявляются в IdP и
   назначаются клиентам/агентам;
3. **Право обмена для клиента шлюза** `mcp-gateway`: grant token-exchange должен
   разрешать выдачу токенов с новой аудиторией этому client_id:

```json
{
  "client_id": "mcp-gateway",
  "audiences": ["api://notifications"],
  "scopes": ["notifications.read", "notifications.write"]
}
```

Дополнительно проверьте, что **агентским токенам** выдаются scopes `notifications.read`
и/или `notifications.write` — иначе сработает pre-check шлюза и агент получит
`-32001 Unauthorized` ещё до похода к IdP (лог: `authz.scope_missing`).

---

## Шаг 4. Проверка регистрации

### 4.1 Гейты здоровья

```bash
kubectl -n mcp-system rollout status deploy/mcp-gateway --timeout=300s
kubectl -n mcp-system port-forward svc/mcp-gateway 8080:8080 &
curl -s localhost:8080/readyz | jq .
# ожидаем: "healthy_servers": [..., "notifications", ...]
```

Если `notifications` в `degraded_servers` — сервер не отвечает на прямой `tools/list`:
см. раздел «Деградация» в troubleshooting.

### 4.2 Новый инструмент виден через шлюз

```bash
TOKEN=$(<путь к агентскому JWT с scopes notifications.read/write>)

curl -s localhost:8080/mcp \
  -H "Authorization: Bearer $TOKEN" \
  -H 'content-type: application/json' \
  -d '{"jsonrpc": "2.0", "id": 1, "method": "tools/list"}' \
  | jq '.result.tools[].name'
# ожидаем в списке: listNotifications, markNotificationRead
# (deleteNotification — только при expose_destructive: true)
```

### 4.3 Сквозной вызов с проверкой token exchange

```bash
curl -s localhost:8080/mcp \
  -H "Authorization: Bearer $TOKEN" \
  -H 'content-type: application/json' \
  -d '{
        "jsonrpc": "2.0",
        "id": 2,
        "method": "tools/call",
        "params": {"name": "listNotifications", "arguments": {"user_id": "u-42", "limit": 10}}
      }' | jq .
```

Успех = `result` без `error`. На стороне IdP в журнале/аудите должен появиться обмен:
`subject_token` = JWT агента, `audience=api://notifications`, scopes из политики.

### 4.4 Чек-лист «не работает»

| Симптом | Проверка |
|---------|----------|
| Сервера нет в `healthy_servers` | URL/порт/DNS до mcp-server; прямой `tools/list` на сервер. |
| Сервер есть, инструментов нет | Тег `agent` в спеке (Шаг 1); загрузилась ли спека (логи mcp-server). |
| `-32001` при вызове | Scopes агентского JWT; совпадение audience/scopes реестр ↔ services.yaml ↔ IdP. |
| `-32000` при вызове | Таймауты/сеть до REST-сервиса; `circuit_breaker_state{server="notifications"}`. |

---

## Сводный чек-лист разработчика

1. [ ] Спека: теги `agent` на публичных операциях, понятные operationId (Шаг 1);
2. [ ] mcp-server отвечает на `tools/list`/`tools/call` быстрее 10s;
3. [ ] Запись в `config.mcpServers` + политики `services.yaml`, audience/scopes совпадают (Шаг 2);
4. [ ] Заявка в IdP: аудитория, scopes, право обмена для `mcp-gateway` (Шаг 3);
5. [ ] `helm upgrade` → `readyz` → `tools/list` видит инструменты → сквозной вызов (Шаг 4);
6. [ ] Все YAML/JSON-примеры в PR проходят CI-валидацию (`tests/test_docs_validation.py`).
