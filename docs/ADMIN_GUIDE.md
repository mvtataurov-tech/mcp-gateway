# Инструкция администратора mcp-gateway

> Пошаговое руководство по развертыванию и поддержке шлюза в Kubernetes.
>
> Смежные документы: [REQUIREMENTS.md](REQUIREMENTS.md), [ARCHITECTURE.md](ARCHITECTURE.md),
> [configuration.md](configuration.md) (полный справочник `MCP_GW_*`),
> [REGISTRATION_GUIDE.md](REGISTRATION_GUIDE.md) (подключение нового MCP-сервера).

---

## 1. Предварительные требования

### Инфраструктура

- [ ] **Kubernetes ≥ 1.27** с работающим `metrics-server` (требование HPA);
- [ ] **Helm ≥ 3.12** (`warn` в `_helpers.tpl` требует Helm ≥ 3.9);
- [ ] Namespace для шлюза (далее — `mcp-system`) и права на него;
- [ ] Pull-доступ к `ghcr.io/mvtataurov-tech/mcp-gateway` (imagePullSecret при приватном registry);
- [ ] **Egress из кластера к IdP**: JWKS-эндпоинт (`/.well-known/jwks.json`) и token
      endpoint (`/oauth2/token`) должны быть доступны из pod'ов шлюза — readiness
      падает с причиной `jwks_not_loaded`, если JWKS не загрузился.

### Доступ к IdP (выдаётся администратором IdP)

- [ ] Клиент обмена **`mcp-gateway`** (client_credentials + permission на grant
      `urn:ietf:params:oauth:grant-type:token-exchange`) с client secret;
- [ ] Разрешённые аудитории обмена: как минимум `api://<service>` для каждого
      downstream MCP-сервера из реестра;
- [ ] Scopes, которые шлюз запрашивает при обмене (`scopes_read`/`scopes_write`
      реестра), зарегистрированы в IdP.

### Secret в кластере

```bash
kubectl -n mcp-system create secret generic mcp-gateway-secrets \
  --from-literal=te-client-secret="$TE_CLIENT_SECRET"
```

> Ключ `te-client-secret` — контракт чарта: deployment ссылается на него через
> `secretKeyRef`. Секрет не рендерится в ConfigMap и не логируется.

---

## 2. Установка через Helm

### Базовая установка (внешний Secret — предпочтительный вариант)

```bash
helm install mcp-gateway ./helm/mcp-gateway \
  --namespace mcp-system \
  --set image.tag=0.7.0 \
  --set config.auth.issuer=https://auth.example.com \
  --set config.auth.jwksUrl=https://auth.example.com/.well-known/jwks.json \
  --set config.tokenExchange.idpTokenUrl=https://auth.example.com/oauth2/token \
  --set config.tokenExchange.clientId=mcp-gateway \
  --set secret.create=false \
  --set secret.existingSecret=mcp-gateway-secrets
```

### Вариант с Secret из values (dev/стенд)

```bash
helm install mcp-gateway ./helm/mcp-gateway \
  --namespace mcp-system \
  --set secret.create=true \
  --set secret.teClientSecret="$TE_CLIENT_SECRET"
```

### Регистрация downstream-серверов при установке

Список серверов передаётся через `config.mcpServers` (рендерится и в `MCP_GW_MCP_SERVERS`,
и в ConfigMap `services.yaml`). Для complex-списков удобнее values-файл:

```bash
helm install mcp-gateway ./helm/mcp-gateway -f gateway-values.yaml \
  --namespace mcp-system
```

Тот же реестр в JSON-виде — env `MCP_GW_MCP_SERVERS` (плоский список name+url;
per-service политики обмена добавляются полями `audience`/`scopes_read`/`scopes_write`):

```json
[
  {"name": "fs", "url": "http://fs-mcp.mcp-system.svc.cluster.local:8080/mcp"},
  {"name": "git", "url": "http://git-mcp.mcp-system.svc.cluster.local:8080/mcp"}
]
```

### Проверка установки

```bash
kubectl -n mcp-system rollout status deploy/mcp-gateway --timeout=300s
kubectl -n mcp-system port-forward svc/mcp-gateway 8080:8080
curl -s localhost:8080/readyz | jq .        # status=ready, healthy_servers=[...]
curl -s localhost:8080/metrics | grep mcp_gateway_
kubectl -n mcp-system get hpa mcp-gateway
```

---

## 3. Структура values.yaml

Ключевые поля чарта (полный список — `helm/mcp-gateway/values.yaml`):

```yaml
replicaCount: 3

image:
  repository: ghcr.io/mvtataurov-tech/mcp-gateway
  tag: "0.7.0"                # пусто → Chart.appVersion
  pullPolicy: IfNotPresent

service:
  type: ClusterIP
  port: 8080

# --- state store (multi-pod mode) — подробнее §8 ---
stateStore:
  mode: memory                # "memory" | "redis"
redis:
  enabled: false              # true → встроенный Redis чарта (dev/test)
  externalUrl: ""             # prod: redis://<host>:<port>/0
leaderElection:
  enabled: true               # имеет смысл только при replicaCount > 1

pdb:
  enabled: true
  minAvailable: 2

terminationGracePeriodSeconds: 60
preStopSleepSeconds: 10

networkPolicy:
  enabled: true
  ingressFromNamespaces: ["mcp-agents"]     # namespace'ы с ИИ-агентами
  egressMcpServerNamespaces: ["mcp-system"]
  egressIdpCidrs: []                        # CIDR infra-подсетей IdP
  redisExternalCidr: ""                     # CIDR внешнего Redis (prod)

resources:
  requests:
    cpu: 250m                 # HPA считает utilization от requests — обязательны
    memory: 256Mi
  limits:
    cpu: "1"
    memory: 512Mi

probes:
  liveness:
    path: /healthz            # процесс жив
  readiness:
    path: /readyz             # JWKS загружен + ≥1 достижимый сервер
                             # (redis-режим: exec-проба /readyz + TCP к Redis)

autoscaling:
  enabled: true
  minReplicas: 3
  maxReplicas: 20
  targetCPUUtilizationPercentage: 70
  targetMemoryUtilizationPercentage: 80

podSecurityContext:
  runAsUser: 10001            # паритет с non-root uid образа
  runAsGroup: 10001

secret:
  create: false               # true → чарт создаёт Secret из teClientSecret
  teClientSecret: ""
  existingSecret: mcp-gateway-secrets   # ключ te-client-secret внутри

config:
  logLevel: INFO
  auth:
    enabled: true
    issuer: https://auth.example.com     # ожидаемый claim iss
    audience: mcp-gateway                # ожидаемый claim aud
    jwksUrl: https://auth.example.com/.well-known/jwks.json
    cacheTtlS: "300"
  tokenExchange:
    enabled: true
    idpTokenUrl: https://auth.example.com/oauth2/token
    clientId: mcp-gateway
    cacheTtlS: "60"            # потолок кэша обменных токенов
    timeoutS: "5.0"
  mcpServers:
    - name: billing
      url: http://billing-mcp.mcp-system.svc.cluster.local:8080/mcp
      audience: api://billing           # пусто → exchange для сервера отключён
      scopesRead: ["billing.read"]      # GET/HEAD-эквивалентные операции
      scopesWrite: ["billing.write"]    # остальные операции
```

> **Важно:** реестр и auth-конфигурация живут в env (`MCP_GW_*`) — любое их изменение
> через `helm upgrade` вызывает rolling restart pod'ов (in-place reload нет).

---

## 4. Структура services.yaml (per-service политики)

ConfigMap шлюза монтируется в `/etc/mcp-gateway/services.yaml`. Это человекочитаемое
зеркало политик обмена: **секретов здесь нет по определению** — client secret живёт
в Secret, audience/scopes публичны. Поля каждой записи:

```yaml
services:
  - name: billing                        # логическое имя сервиса (ключ в реестре)
    base_url: https://billing.internal.example   # базовый URL внутреннего REST-сервиса
    audience: api://billing              # aud обменного токена; '' → exchange off
    spec_path: specs/billing.openapi.yaml  # pinned OpenAPI-спека (файл в образе)
    scopes_read: ["billing.read"]        # scopes для GET/HEAD-эквивалентных операций
    scopes_write: ["billing.write"]      # scopes для всех остальных операций
    api_version: "2024-11-01"            # скрытый заголовок X-API-Version апстриму
    timeout: 20.0                        # таймаут вызова сервиса, сек
    max_retries: 2                       # ретраи mcp-server (идемпотентные)
    rate_limit_per_minute: 120           # override MCP_RATE_LIMIT_RPM mcp-server
    cb_failure_threshold: 5              # мин. объём вызовов в окне breaker'а
    cb_recovery_seconds: 60.0            # окно до полуоткрытия breaker'а
    expose_destructive: false            # DELETE не публикуется как MCP tool
```

| Поле | Обязательно | Комментарий |
|------|-------------|-------------|
| `name` | да | Должно совпадать с `name` в `config.mcpServers` реестра. |
| `base_url` | да* | Базовый URL внутреннего сервиса за mcp-server. |
| `audience` | нет | Пустое значение отключает token exchange для сервиса (passthrough). |
| `spec_path` / `spec_url` | да* | Pinned-спека приоритетнее URL; сломанная спека = сервис пропущен (graceful). |
| `scopes_read` / `scopes_write` | нет | Зеркалят `scopesRead`/`scopesWrite` реестра — **должны совпадать**. |
| `expose_destructive` | нет | `false` (default) — DELETE-операции спеки не становятся инструментами. |

---

## 5. Мониторинг

### Метрики на `/metrics`

| Метрика | Типы | Интерпретация |
|---------|------|---------------|
| `mcp_gateway_requests_total{path,status_code}` | Counter | Все запросы, включая короткозамкнутые 401/413. |
| `mcp_gateway_request_duration_seconds{path}` | Histogram (buckets до 10s) | p95/p99 через `histogram_quantile`. |
| `mcp_gateway_circuit_breaker_state{server,state}` | Gauge (callback collector) | Состояние CB каждого сервера: единица у активной метки `state` (`closed`/`open`/`half_open`). |

### Полезные PromQL-запросы

```promql
# p95 латентность по всем эндпоинтам
histogram_quantile(0.95, sum(rate(mcp_gateway_request_duration_seconds_bucket[5m])) by (le))

# RPS и доля 4xx/5xx
sum(rate(mcp_gateway_requests_total[5m])) by (path)
sum(rate(mcp_gateway_requests_total{status_code=~"4..|5.."}[5m])) by (status_code)

# открытые circuit breaker'ы прямо сейчас
mcp_gateway_circuit_breaker_state{state="open"} == 1
```

### Алерты и их интерпретация

| Алерт | Условие | Что означает / первые шаги |
|-------|---------|---------------------------|
| `CircuitBreakerOpen` | `mcp_gateway_circuit_breaker_state{state="open"} == 1` дольше 2 мин | Downstream-сервер отдал ≥ `MCP_GW_CIRCUIT_FAILURE_THRESHOLD` (5) отказов. Вызовы этого сервера отсекаются локально (`-32000`, лог `gateway.circuit_open`). Смотрим логи: `gateway.upstream_timeout` / `gateway.upstream_network_error`; авто-recovery — полуоткрытие через 30s, если бэкенд починился. |
| `HighLatencyP95` | p95 > 2s дольше 10 мин | Приближение к read-timeout (10s). Кандидаты: медленный mcp-server, деградация IdP (обмен перед каждым вызовом), bulkhead-очередь. |
| `AuthFailuresSpike` | всплеск `status_code="401"` | Ротация JWKS без обновления кэша, истёкшие токены агентов или рассинхрон `iss`/`aud`. Проверяем `/readyz` (reason `jwks_not_loaded`) и kid в заголовке JWT. |
| `PayloadTooLarge` | рост `status_code="413"` | Аргументы инструментов больше 1 MiB (`MCP_GW_MAX_PAYLOAD_BYTES`). Пагинация/проекция полей на стороне агента либо осознанное поднятие лимита. |
| `GatewayNotReady` | `/readyz` 503 дольше 2 мин | Reasons в теле ответа: `jwks_not_loaded` / `no_servers_registered` (битый JSON реестра) / `no_reachable_server`. В redis-режиме exec-проба дополнительно падает при недоступном Redis. |

> **Нюанс алертинга:** upstream-ошибки (`-32000`) возвращаются с HTTP 200 —
> алертить только по HTTP-кодам недостаточно. Дублируйте ключевые сигналы по логам
> (`gateway.circuit_open`, `authz.exchange_failed`, `gateway.bulkhead_exhausted`)
> и по gauge состояний breaker'ов.

---

## 6. Процедуры сопровождения

### 6.1 Безопасное обновление версии (rolling update)

```bash
# 1. Обновление образа (+ при необходимости values)
helm upgrade mcp-gateway ./helm/mcp-gateway \
  --namespace mcp-system \
  --set image.tag=0.8.0 \
  --wait --timeout 300s

# 2. Контроль rollout'а (в отдельном терминале)
kubectl -n mcp-system rollout status deploy/mcp-gateway
kubectl -n mcp-system get pods -l app.kubernetes.io/name=mcp-gateway -w
```

Порядок гарантий при обновлении:

1. Новый pod стартует, прогревает JWKS-кэш (лог `gateway.jwks_warmed`);
2. **readiness gate** (`/readyz`) не пускает трафик, пока JWKS не загружен и хотя бы
   один downstream не достижим — old pods продолжают обслуживать;
3. HPA + PodDisruptionBudget (при наличии) сглаживают переключения;
4. Во время rollout'а мониторим: `circuit_breaker_state`, p95, `requests_total{status_code}`.

**Откат:**

```bash
helm history mcp-gateway -n mcp-system
helm rollback mcp-gateway <REV> -n mcp-system --wait
```

### 6.2 Ротация JWKS-ключей (IdP)

Сценарий: IdP ротирует ключ подписи агентских JWT.

1. **На стороне IdP** (порядок важен): новый ключ публикуется в JWKS под новым `kid`
   и начинает подписывать токены; **старый ключ остаётся в JWKS**, пока не истекут
   все токены со старым `exp` (не удалять раньше!);
2. **На стороне шлюза**: кэш JWKS обновляется по TTL (`MCP_GW_JWKS_CACHE_TTL_S`,
   300s) — при штатной ротации ничего не нужно делать;
3. **Проверка**:

```bash
# kid'ы в JWKS и kid, которым подписан свежий токен агента, должны совпадать
kubectl -n mcp-system exec deploy/mcp-gateway -- \
  python -c "import os,urllib.request,json; print(json.load(urllib.request.urlopen(os.environ['MCP_GW_JWKS_URL']))['keys'][0]['kid'])"
curl -s localhost:8080/readyz | jq .    # status=ready
```

4. **Форсированный refresh** (при жёсткой ротации, когда старый ключ снят сразу):

```bash
kubectl -n mcp-system rollout restart deploy/mcp-gateway
# новый pod стартует с чистым кэшем; readiness не пропустит трафик,
# если JWKS недоступен (reason jwks_not_loaded)
```

> **Антипаттерн:** удалить старый ключ из JWKS до истечения токенов со старым `exp` —
> все агенты с такими токенами получат 401 до перевыпуска. Это самая частая причина
> алерта `AuthFailuresSpike` при ротациях.

---

## 7. Чек-лист инцидента (быстро)

1. `curl -s localhost:8080/readyz | jq .` → reasons локализуют проблему;
2. `mcp_gateway_circuit_breaker_state{state="open"}` → какой сервер отвалился;
3. Логи pod'а: `kubectl logs deploy/mcp-gateway --tail=200 | grep -E 'circuit|exchange|bulkhead'`;
4. Детальные сценарии — [troubleshooting.md](troubleshooting.md).

---

## 8. Многоподовой режим (memory vs redis)

> Диаграмма топологии и протокол синхронизации — [ARCHITECTURE.md §5](ARCHITECTURE.md#5-многоподовой-режим).
> E2E-сценарий (Redis + 2 пода + failover) — `tests/e2e/test_multi_pod.py`, запуск `make test-e2e`.

### 8.1 Когда использовать memory, а когда redis

| Критерий | `stateStore.mode: memory` | `stateStore.mode: redis` |
|----------|---------------------------------------------------|
| Реплики | effectively 1 (dev, CI, стенд) | ≥ 2 (prod с HPA) |
| Реестр MCP-серверов | in-process у каждого пода (`MCP_GW_MCP_SERVERS` + ConfigMap) | общий снапшот в Redis hash `mcp-gateway:servers` + Pub/Sub-синхронизация канала `mcp-gateway:registry` |
| Hot-регистрация / удаление сервера | только через rolling restart (env/ConfigMap) | через API любого пода → мгновенно во всех подах |
| Leader election | не нужна | ключ `mcp-gateway:leader` (SET NX PX, TTL 3s): лидер выполняет admin-операции (invalidate-cache и т.п.) |
| Зависимости | нет | Redis + egress к нему (NetworkPolicy port 6379) |
| Отказ Redis | — | поды продолжают обслуживать из последнего синхронизированного снапшота (readiness exec-проба начнёт падать → трафик уйдёт живым репликам) |

**Правило:** `replicaCount > 1` (или включённый HPA с `minReplicas > 1`) при memory-режиме —
почти всегда ошибка: поды агрегируют независимо, а после рестарта/HPA-scale каждый
пересобирает реестр только из своего ConfigMap. Чарт печатает **warning при `helm lint`**
и `helm install` (sprig `warn` в `_helpers.tpl`):

```
[WARNING] [mcp-gateway] stateStore.mode=memory при replicaCount=3: каждый под держит
собственный реестр — поды разъедутся после регистрации/рестарта...
```

### 8.2 Переключение режима в production

```bash
# 1. Redis (предпочтительно — managed/Sentinel вне чарта)
helm upgrade mcp-gateway ./helm/mcp-gateway \
  --namespace mcp-system \
  --set stateStore.mode=redis \
  --set redis.externalUrl="redis://redis-cache.mcp-system.svc.cluster.local:6379/0" \
  --set leaderElection.enabled=true \
  --set networkPolicy.redisExternalCidr="10.30.0.0/16" \
  --wait --timeout 300s

# dev/test-вариант: встроенный single-node Redis (redis.enabled=true) —
# чарт деплоит deploy/mcp-gateway-redis и подставляет его ClusterIP в MCP_GW_REDIS_URL.
```

Порядок переключения:

1. **Сначала сеть**: убедитесь, что NetworkPolicy разрешает egress к Redis:6379
   (`networkPolicy.redisExternalCidr` или podSelector встроенного Redis) и DNS —
   иначе readiness exec-проба будет падать в цикле;
2. `helm upgrade` с `stateStore.mode=redis` → rolling restart (env меняется);
3. Новые поды стартуют, восстанавливают реестр из Redis hash (при пустом hash —
   из `MCP_GW_MCP_SERVERS`) и подключаются к Pub/Sub;
4. Проверка синхронизации (§8.3) и лидер-ключа:

```bash
kubectl -n mcp-system exec deploy/mcp-gateway-redis -- redis-cli GET mcp-gateway:leader
# → имя pod'а-лидера; TTL ключа ≤ 3s (продление раз в секунду)
```

**Откат** на memory: тот же `helm upgrade` с `--set stateStore.mode=memory` —
реестр снова строится из ConfigMap, Redis-ключи можно удалить (`DEL mcp-gateway:servers`,
подписки на канал чистятся сами при остановке подов).

### 8.3 Как проверить, что поды синхронизированы

```bash
# 1. Одинаковый набор healthy-серверов на всех подах (единый источник — /readyz)
for pod in $(kubectl -n mcp-system get pods -l app.kubernetes.io/name=mcp-gateway \
    -o jsonpath='{.items[*].metadata.name}'); do
  echo -n "$pod: "
  kubectl -n mcp-system exec "$pod" -- python -c "import urllib.request,json;\
print(json.load(urllib.request.urlopen('http://127.0.0.1:8080/readyz'))['healthy_servers'])"
done
# все строки должны совпадать

# 2. Одинаковый fingerprint агрегированного реестра (tools/list на каждом поде):
#    POST /mcp {"method":"tools/list"} → sha256sum result.tools на каждом поде.
#    Хэши должны совпадать (допускается расхождение ≤ toolCacheRefreshIntervalS).

# 3. Состояние Redis-стораджа
redis-cli HKEYS mcp-gateway:servers           # ожидаем полный список серверов
redis-cli PUBSUB NUMSUB mcp-gateway:registry  # ≥ числа подов (каждый подписан)
```

По метрикам/логам:

```promql
# все поды получают трафик и не сыпят 5xx (рассинхрон часто виден как
# расхождение mcp_gateway_requests_total по pod'ам при равном LB-весе)
sum(rate(mcp_gateway_requests_total[5m])) by (pod)
```

```bash
# журнал синхронизации: каждый под должен логировать применённые события
kubectl -n mcp-system logs deploy/mcp-gateway | grep -E 'registry.upsert|registry.remove'
```

### 8.4 Troubleshooting: «поды видят разные реестры»

Симптом: `tools/list` на одном поде отдаёт инструменты сервера A, на другом — B.

1. **Pub/Sub жив?**

   ```bash
   redis-cli PUBSUB CHANNELS 'mcp-gateway:*'      # канал mcp-gateway:registry существует
   redis-cli PUBSUB NUMSUB mcp-gateway:registry   # ≥ N подов; меньше → часть подписчиков отвалилась
   ```

   `NUMSUB = 0` при живых подах → подписчик упал: смотрим логи пода на предмет
   reconnect-ошибок Redis.
2. **NetworkPolicy**: egress к Redis:6379 разрешён? (`redisExternalCidr` / podSelector
   встроенного Redis), DNS (53) разрешён? Проверка из пода:

   ```bash
   kubectl -n mcp-system exec deploy/mcp-gateway -- python -c "import socket,os;from urllib.parse import urlparse;u=urlparse(os.environ['MCP_GW_REDIS_URL']);print(socket.create_connection((u.hostname,u.port),timeout=2))"
   ```
3. **События вообще публикуются?** Регистрация на одном поде должна давать
   `registry.upsert` в логах **всех** подов. Нет → проверьте, что регистратор пишет
   и в hash, и в канал (эталон контракта — `tests/e2e/pod_entrypoint.py`).
   Pub/Sub — fire-and-forget: событие, опубликованное до подписки нового пода,
   его не догонит — нового пода спасает только стартовая синхронизация из hash.
4. **Рассинхрон кэша, а не реестра**: расхождение в пределах
   `MCP_GW_TOOL_CACHE_REFRESH_INTERVAL_S` (60s по умолчанию) — норма. Форсировать:
   `POST /admin/invalidate-cache` на лидере (или на всех подах, если токен не задан).
5. **Лидер «залип»**: `redis-cli GET mcp-gateway:leader` возвращает имя мёртвого
  пода дольше ~3s → у умершего пода не сработал cleanup/истёк TTL-продление;
   ключ истечёт сам (TTL 3s), либо `DEL mcp-gateway:leader` вручную.
