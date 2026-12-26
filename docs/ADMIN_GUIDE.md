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
- [ ] **Helm ≥ 3.12**;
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
  --from-literal=te-client-secret="$TE_CLIENT_SECRET" \
  --from-literal=session-secret="$(openssl rand -hex 32)" \
  --from-literal=admin-token="$(openssl rand -hex 32)"
```

| Ключ Secret | Обязателен | Назначение |
|-------------|------------|------------|
| `te-client-secret` | при включённом обмене токенов | Client secret шлюза. |
| `session-secret` | если нет `te-client-secret` и подов несколько | Общий ключ подписи `Mcp-Session-Id`. |
| `admin-token` | нет | Без него `POST /admin/invalidate-cache` отключён (403). |
| `redis-password` | нет | Пароль Redis (`MCP_GW_REDIS_PASSWORD`). |

Внешний Secret (`secret.existingSecret`) чарт не создаёт и не перезаписывает.

> **Обновление с 0.7.0.** Раньше при `secret.create=true` и заданном `existingSecret` чарт
> перезаписывал внешний Secret значением из values. Проверьте, что в `te-client-secret`
> не осталось `change-me`.

Чарт не рендерится, пока не заданы: `networkPolicy.egressIdpCidrs` (или `extraEgress`),
`secret.teClientSecret` (или `existingSecret`), а для внешнего Redis —
`networkPolicy.redisExternalCidr`.

---

## 2. Установка через Helm

### Базовая установка (внешний Secret — предпочтительный вариант)

```bash
helm install mcp-gateway ./helm/mcp-gateway \
  --namespace mcp-system \
  --set image.tag=0.10.0 \
  --set 'networkPolicy.egressIdpCidrs={10.20.0.0/16}' \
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
  --set 'networkPolicy.egressIdpCidrs={10.20.0.0/16}' \
  --set secret.teClientSecret="$TE_CLIENT_SECRET"
```

### Регистрация downstream-серверов при установке

Список серверов передаётся через `config.mcpServers` (рендерится в `MCP_GW_MCP_SERVERS`). Для complex-списков удобнее values-файл:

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
  tag: "0.10.0"                # пусто → Chart.appVersion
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
  egressIdpCidrs: ["10.20.0.0/16"]          # CIDR подсетей IdP (обязательно)
  metricsFromNamespaces: ["monitoring"]     # откуда читают /metrics
  extraEgress: []                           # OTLP, IdP внутри кластера и т.п.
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
                             # (в redis-режиме /readyz проверяет и Redis)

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
  existingSecret: mcp-gateway-secrets   # ключи — см. §1

config:
  logLevel: INFO
  toolNamespace: always       # <server>_<tool> при нескольких серверах; collision — только при совпадении
  rateLimit:
    requests: 0               # на (пользователь, сервер) за окно; 0 — выключен
    windowS: 60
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

Число реплик, лимиты и кэш токенов под вашу нагрузку — в [руководстве по расчёту](SIZING.md).

## 4. Per-service политики

Политики обмена задаются только в `config.mcpServers` (env `MCP_GW_MCP_SERVERS`): шлюз не
читает `services.yaml`, и чарт больше не создаёт ConfigMap. Если за шлюзом стоит
[mcp-server](https://github.com/mvtataurov-tech/mcp-server), `audience` и scopes в его
`services.yaml` **должны совпадать** с реестром шлюза. Пример файла mcp-server:

```yaml
services:
  - name: billing                        # то же имя, что в реестре шлюза
    base_url: https://billing.internal.example
    audience: api://billing
    spec_path: specs/billing.openapi.yaml
    scopes_read: ["billing.read"]
    scopes_write: ["billing.write"]
```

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
| `GatewayNotReady` | `/readyz` 503 дольше 2 мин | Reasons в теле ответа: `jwks_not_loaded` / `no_servers_registered` / `no_reachable_server` / `redis_unavailable`. |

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
  --set image.tag=0.10.0 \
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
   300s), а неизвестный `kid` вызывает внеочередную загрузку не чаще раза в 30s. Если IdP
   недоступен, известные ключи действуют ещё до часа (`MCP_GW_JWKS_MAX_STALE_S`);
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

> Топология и поведение при отказах — [ARCHITECTURE.md §5](ARCHITECTURE.md#5-многоподовой-режим).

### 8.1 Когда что использовать

| | `stateStore.mode: memory` | `stateStore.mode: redis` |
|-|---------------------------|--------------------------|
| Реплики | 1 (dev, стенд) | 2 и больше |
| Опрос `tools/list` | каждый под сам | только лидер, остальные берут общий результат |
| Инвалидация кэша | только тот под, который получил запрос | все поды |
| Rate limit | отдельный на каждом поде | общий |

Реестр серверов в обоих режимах берётся из `MCP_GW_MCP_SERVERS` и меняется через
`helm upgrade`.

### 8.2 Включение Redis

```bash
helm upgrade mcp-gateway ./helm/mcp-gateway \
  --namespace mcp-system --reuse-values \
  --set stateStore.mode=redis \
  --set redis.externalUrl="redis://redis-cache.mcp-system.svc.cluster.local:6379/0" \
  --set networkPolicy.redisExternalCidr="10.30.0.0/16" \
  --wait --timeout 300s
```

Пароль задавайте ключом `redis-password` в Secret, а не в URL. Для dev/test есть встроенный
Redis (`redis.enabled=true`, `deploy/mcp-gateway-redis-store`); его порт открыт только подам
шлюза.

### 8.3 Проверка

```bash
for pod in $(kubectl -n mcp-system get pods \
    -l app.kubernetes.io/name=mcp-gateway,app.kubernetes.io/component=gateway \
    -o jsonpath='{.items[*].metadata.name}'); do
  echo -n "$pod: "
  kubectl -n mcp-system exec "$pod" -- python -c "import urllib.request;\
print(urllib.request.urlopen('http://127.0.0.1:8080/readyz').read().decode())"
done
```

- `redis_unavailable` в `/readyz` — проверьте NetworkPolicy, DNS и пароль.
- Разные списки инструментов на подах дольше `MCP_GW_TOOL_CACHE_REFRESH_INTERVAL_S` —
  вызовите `POST /admin/invalidate-cache` с `X-Admin-Token` (и Bearer-токеном, если включён auth).
- Метрика `redis_errors_total` растёт — смотрите логи `state_store.redis.*`.
