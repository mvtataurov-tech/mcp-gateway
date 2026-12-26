# Troubleshooting

Чек-лист частых проблем. Начните с `curl -s localhost:8080/readyz | jq .` — поле
`reasons` сразу локализует большинство инцидентов.

## 1. Шлюз видит сервер, но не видит инструменты

**Симптом:** `tools/list` возвращает пустой `tools` или только meta-tools одного сервера;
в `_gateway_meta.degraded_servers` — целевой сервер.

- [ ] **Тег `agent` в OpenAPI-спеке.** Route maps mcp-server публикуют прямыми
      инструментами только операции с тегом `agent`; остальные живут за meta-tools
      (`search_operations` → `describe_operation` → `invoke_operation`). Добавьте тег —
      это самая частая причина.
- [ ] **Спека загрузилась.** Логи mcp-server при старте: «Спека сервиса … загружена» /
      «… не загружена». Сломанная спека = пропущенный сервис (graceful, не падение).
- [ ] **`expose_destructive`.** DELETE-операции не публикуются как tools по умолчанию.
- [ ] **Прямой вызов к серверу:** `curl mcp-server:8080/mcp` с `tools/list` — если там
      инструменты есть, а через шлюз нет, смотрите агрегатор и `_gateway_meta`.

## 2. `/readyz` → 503

| reason | Диагноз |
|--------|---------|
| `jwks_not_loaded` | IdP недоступен или неверный `MCP_GW_JWKS_URL`; проверьте `curl $JWKS_URL`. |
| `no_servers_registered` | Пустой/битый JSON в `MCP_GW_MCP_SERVERS` (частая ошибка — кавычки в shell/Helm). |
| `no_reachable_server` | Сеть/DNS до mcp-server'ов, не выдаётся токен для пробы, либо все breaker'ы открыты. |
| `redis_unavailable` | Redis недоступен или неверный пароль. |

## 3. `-32001 Unauthorized` на tools/call

Ошибка возвращается **без деталей** (детали — только в логах шлюза). Ищите в логах:

- `authz.scope_missing` — у агента не хватает scope'ов: сравните claim `scope`/`scp`
  JWT с `scopes_read`/`scopes_write` сервера в реестре. Pre-check срабатывает до IdP.
- `authz.exchange_failed` — отказ IdP: неверный `MCP_GW_TE_CLIENT_SECRET`,
  `MCP_GW_IDP_TOKEN_URL`, или IdP не разрешает exchange для этого client_id/audience.

## 4. `-32600 Subject token required for token exchange`

Exchange включён и у сервера задан `audience`, но запрос пришёл **без Bearer-токена**
(например, `MCP_GW_AUTH_ENABLED=false` в dev). Либо передавайте токен, либо отключите
exchange для сервера (пустой `audience`).

## 5. `401` на всех запросах агента

- [ ] `iss` JWT == `MCP_GW_JWT_ISSUER`; `aud` == `MCP_GW_JWT_AUDIENCE`.
- [ ] JWKS содержит ключ с нужным `kid`; не истёк ли кэш после ротации ключей
      (`MCP_GW_JWKS_CACHE_TTL_S`).
- [ ] Часы: большой clock skew ломает `exp`/`nbf`.
- [ ] Алгоритм: по умолчанию только RS256 — HS256-токены отклоняются.

## 6. Ошибки `-32000` (upstream)

Сообщение клиенту санитизировано; тип и URL — в логах:

| Лог | Причина |
|-----|---------|
| `gateway.upstream_timeout` | mcp-server медленнее `MCP_GW_DOWNSTREAM_READ_TIMEOUT_S`. |
| `gateway.upstream_network_error` | DNS/сеть/pod не готов. |
| `gateway.circuit_open` | Сработал breaker: `threshold` отказов за окно; авто-recovery через `CIRCUIT_RECOVERY_TIMEOUT_S`. |
| метрика `mcp_gateway_overload_rejections_total` | > `MAX_CONCURRENCY_PER_SERVER` in-flight на сервер — увеличьте лимит или разберите медленный downstream. `reason=user_limit` — один пользователь упёрся в `MAX_CONCURRENCY_PER_USER`. |

## 6a. Шлюз не стартует: `invalid configuration`

Сообщение перечисляет, чего не хватает: `jwt_issuer`, `jwt_audience`, `jwks_url`,
асимметричный алгоритм или настройки обмена токенов для серверов с `audience`.

## 6b. `404` / `-32002 Session not found`

Сессия истекла на сервере, подписана другим ключом или принадлежит другому пользователю.
Клиент должен повторить `initialize`. Если это происходит при переключении между подами,
задайте общий `MCP_GW_SESSION_SECRET`.

## 7. `413 Request payload too large`

Тело JSON-RPC больше `MCP_GW_MAX_PAYLOAD_BYTES` (1 MiB). Уменьшите аргументы инструмента
(пагинация, `fields`-проекция) либо поднимите лимит осознанно.

## 8. `invoke_operation` возвращает error-dict

| error | Решение |
|-------|---------|
| `legacy_audience_missing` | Задайте `MCP_LEGACY_AUDIENCE` (+ `MCP_LEGACY_SCOPES_READ/_WRITE`) на mcp-server — fail-closed политика вместо анонимного вызова. |
| `ambiguous_parameter` | Одинаковые имена в path и query: адресуйте как `path.id` / `query.id`. |
| `missing_path_params` | Не переданы path-параметры; пример — в поле `example_request`. |
| `not_found` | Неверный `operation_id`; найдите через `search_operations`. |

## 9. HPA не масштабирует

- [ ] Установлен metrics-server (`kubectl top pods`).
- [ ] Заданы `resources.requests` (HPA считает utilization от requests).
- [ ] `autoscaling.enabled=true`; проверьте `kubectl get hpa mcp-gateway`.
- [ ] Scale-down «тормозит» — это behavior-политика (`stabilizationWindowSeconds: 300`).

## 10. Быстрая диагностика стенда E2E

```bash
cd e2e && KEEP_RUNNING=1 ./run_e2e.sh
docker compose -f docker-compose.e2e.yml logs --tail=200 mcp-gateway mcp-server mock-idp
curl -s localhost:8081/test/exchanges | jq .   # журнал token exchange
docker compose -f docker-compose.e2e.yml down
```
