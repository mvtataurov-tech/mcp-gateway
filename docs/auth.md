# mcp-gateway — авторизация и token exchange

Документ описывает, как устроен auth в неделе 2: входящая защита MCP-сервера
как OAuth 2.1 resource server, обмен токенами вниз (RFC 8693), per-service
политики, настройка IdP и добавление нового микросервиса.

Связанные документы: [`week2-report.md`](week2-report.md) (архитектура и
tech debt), [`runbook.md`](runbook.md) (эксплуатация), `.env.example`
(полный список переменных).

---

## 1. Схема auth flow

```text
Агент / LLM-клиент
   │  Bearer: aud=mcp-gateway, scopes=[mcp.invoke, …]
   ▼
POST /mcp (streamable http, stateless)
   │
   ▼
┌─ FastMCP resource server ────────────────────────────────────────┐
│ GatewayAuthProvider.verify_token (fastmcp.server.auth):          │
│   • JWKS IdP (TTL-кэш), kid + fallback на ротацию                │
│   • RS256 pinning (HS* из JWKS игнорируются)                     │
│   • iss / aud=MCP_RESOURCE_AUDIENCE / exp+nbf с leeway           │
│   • scopes из claims (scopes[] или scope "a b")                  │
│   • не прошёл → 401/403 (handle_auth_error, без деталей токена)  │
│   • прошёл → VerifiedToken в contextvar (get_access_token)       │
└───────────────────────────────────────────────────────────────────┘
   │ tool call (meta / curated / from_openapi-сгенерированный)
   ▼
DownstreamExecutor / httpx event-hook (per-request, не глобально):
   1. MCP_REQUIRED_SCOPES: у вызывающего ≥1 из обязательных? → иначе 403-dict
   2. RateLimiter.check(client_id) — Redis/memory, namespace = сервис
   3. scopes = policy.scopes_read (GET/HEAD) | scopes_write (остальные)
   4. TokenExchangeClient.get_service_token(
        subject_token = входящий Bearer пользователя,
        audience      = policy.audience,          # напр. api://billing
        scope         = scopes политики)
      ├─ Redis-кэш: key = sha256(subject)|audience|sorted(scopes),
      │  TTL = min(expires_in − leeway, MCP_TOKEN_CACHE_MAX_TTL)
      └─ circuit breaker + retry (transport / 5xx IdP) на обмен
   5. Authorization: Bearer <service-token>
      + скрытые X-Tenant-ID (из claims) / X-API-Version / X-Request-ID
   ▼
Downstream-микросервис (billing и т.д.) — валидирует токен СВОЕЙ audience
```

## 2. Какие токены где используются

| Токен | Кем выдаётся | `aud` | Кто валидирует | Хранение/кэш |
| --- | --- | --- | --- | --- |
| **Входящий Bearer** | IdP (агент по client_credentials / authorization code) | `MCP_RESOURCE_AUDIENCE` (`mcp-gateway`) | gateway: `GatewayAuthProvider` (JWKS, iss/aud/exp/nbf) | не кэшируется; живёт в contextvar на время вызова |
| **Обменный токен сервиса** | IdP token endpoint, grant `token-exchange`, subject = входящий Bearer | `policy.audience` (`api://billing`) | downstream-сервис (своя JWKS/интроспекция) | Redis (или memory-fallback): ключ из sha256(subject), TTL ≤ exp − leeway |
| **Client credentials gateway→IdP** | IdP (реестр клиентов) | — | IdP на token endpoint | только env / K8s Secret; в кэшах и логах не бывает |

Ключевые свойства обменного токена:

- `sub`/`client_id` пользователя **сохраняются** (on-behalf-of) — сервис видит,
  чей это вызов;
- scopes — только те, что разрешены политикой сервиса для метода
  (`scopes_read`/`scopes_write`), а не всё, что есть у пользователя;
- кэш ключуется по `(hash(subject), audience, sorted(scopes))` — два разных
  пользователя никогда не получат токены друг друга.

## 3. Почему нет token passthrough

Входящий токен выпущен для `aud=mcp-gateway`. Если пробросить его как есть:

1. **Downstream отклонит по audience** (RFC 8707): billing ожидает
   `api://billing`, а не `mcp-gateway` — либо 401, либо (если сервис лоялен)
   у него нет своих scopes/ресурсов для проверки прав.
2. **Scopes не сужаются**: пользователь мог получить у IdP широкий набор
   scopes; политика сервиса обязана запрашивать только нужные для операции.
3. **Изоляция пользователей ломается при любом общем httpx-клиенте**:
   статический токен, «прикрученный» к клиенту, становится общим секретом
   всех вызовов всех пользователей. Поэтому Authorization передаётся
   per-request (event-hook читает contextvar / executor кладёт заголовок
   на каждый вызов), а не через глобальную переменную или дефолтные headers.

**Единственный легитимный passthrough — явный dev-mode**: не заданы
`MCP_TOKEN_EXCHANGE_*` → вызовы идут без Bearer (не чужим токеном). Сервер
логирует предупреждение при старте; в проде это конфигурационная ошибка.

## 4. Валидация входящего JWT (детали)

- **JWKS**: `MCP_OIDC_JWKS_URL`, кэш `MCP_JWKS_CACHE_TTL` секунд. Если kid из
  заголовка не найден — пробуем все ключи кэша (защита от ротации).
- **Algorithm pinning**: только `MCP_JWT_ALGORITHM` (дефолт RS256); симметричные
  ключи из JWKS игнорируются — защита от alg-confusion.
- **iss/aud/exp/nbf**: сверяются с `MCP_OIDC_ISSUER_URL`,
  `MCP_RESOURCE_AUDIENCE`, допуск clock skew — `MCP_JWT_LEEWAY`.
- **Scopes**: claim `scopes` (list) или `scope` (строка через пробел).
- **Ошибки**: `verify_token → None` → fastmcp отдаёт 401 с `WWW-Authenticate`;
  прикладные ошибки (недостаточно scopes на вызове сервиса) — dict'ы с
  actionable-текстом, без токенов и stacktrace.

## 5. Настройка IdP

Требования к IdP (проверено на stub-стенде `scripts/dev_idp.py`, целевой —
любой OAuth2/OIDC-провайдер с RFC 8693):

1. **JWKS endpoint** — публичные ключи (`MCP_OIDC_JWKS_URL`).
2. **Token endpoint с grant `token-exchange`** (RFC 8693) — принимает
   `subject_token`, `audience`, `scope`; выдаёт токен с запрошенной audience,
   сохраняя `sub`.
3. **Клиент gateway'а**: confidential; включён grant token-exchange;
   аутентификация `client_secret_basic` (дефолт) или `client_secret_post`
   (`MCP_TOKEN_EXCHANGE_CLIENT_AUTH`). `private_key_jwt`/mTLS — интерфейс
   готов, реализация на неделе 3+.
4. **Ресурсы (audiences)**: для каждого микросервиса зарегистрирован resource
   `api://<service>` и клиенту gateway'а разрешён обмен на его токены.
5. **Scopes**: агентский токен получает хотя бы один из `MCP_REQUIRED_SCOPES`
   (например, `mcp.invoke`); scopes сервисов (`billing.read`, …) выдаются
   при обмене по политике gateway'а.

Пример env для gateway'а — см. `.env.example`; локальная проверка без реального
IdP: `make check-auth` (mock IdP + mock billing в одном процессе).

## 6. Как добавить новый микросервис

1. **Спека**: pinned OpenAPI-спека в образе (`specs/<name>.yaml`) или
   `spec_url`; операции для агентов помечены тегом `agent`.
2. **Политика** в `services.yaml` (`MCP_SERVICES_CONFIG_PATH`):

   ```yaml
   services:
     - name: crm
       base_url: https://crm.internal.example
       audience: api://crm            # aud обменного токена
       spec_path: specs/crm.openapi.yaml
       scopes_read: [crm.read]        # GET/HEAD
       scopes_write: [crm.write]      # остальные методы
       timeout: 15.0
       max_retries: 2
       rate_limit_per_minute: 200     # override MCP_RATE_LIMIT_RPM
       cb_failure_threshold: 5
       cb_recovery_seconds: 60.0
       expose_destructive: false      # DELETE не публикуется как tool
   ```

   Секретов в политике нет — только audience/scopes/URL и параметры устойчивости.
3. **IdP**: зарегистрировать resource `api://crm`, разрешить gateway-клиенту
   обмен на его токены, завести scopes `crm.read`/`crm.write`.
4. **Downstream**: сервис валидирует токен своей audience (или интроспекция).
5. **Проверка**: `make check-auth` / smoke — сервис появится в `list_services`,
   его `agent`-операции — в tools/list смонтированного sub-сервера `/crm`.
6. Опционально: курированные tools по образцу `billing_tools.py` (регистрация
   через `DownstreamExecutor`; обобщение на произвольный сервис — неделя 3).

Route maps применяются автоматически (`build_service_route_maps(policy)`):
`/internal|admin|health` → exclude; DELETE/TRACE/OPTIONS → exclude (DELETE
возвращается флагом `expose_destructive`); теги `agent` → tool; длинный хвост →
exclude (доступен через `invoke_operation`).

## 7. Гигиена секретов и логов

- `MCP_TOKEN_EXCHANGE_CLIENT_SECRET` — только env / K8s Secret; в git,
  `.env.example`, фикстурах тестов — пустые плейсхолдеры.
- Ключ Redis-кэша строится из **sha256** subject-токена — сам subject в Redis
  не светится; в логах только префикс cache-key (12 символов хэша).
- Не логируются: `Authorization` header, access/refresh token, client secret.
  Допустимы: `sub`/`client_id`, scopes, request_id, service, operation_id,
  audience, префиксы хэш-ключей.
- Ошибки IdP маппятся в LLM-friendly текст (invalid_grant / invalid_scope /
  unauthorized_client / invalid_target / unsupported_grant_type) — тело ответа
  обрезается, токенов в error-ответах OAuth не бывает.

## 8. Ограничения текущей версии

1. **Circuit breaker per-replica** — состояние не шарится через Redis; порог
   фактически ×N реплик. Кандидат: счётчик неудач в Redis (неделя 3).
2. **Rate limit fixed-window** — на стыке окон возможен всплеск до 2×limit.
3. **`private_key_jwt` / mTLS — заглушки**: интерфейс `ClientAuthenticator`
   готов, реализация ждёт тестового стенда с клиентским ключом.
4. **`MCP_REQUIRED_SCOPES` проверяется на сервисных вызовах и executor'ах**;
   meta-tools его не требуют — нужен единый tool-call middleware.
5. **Redis-кэш обменных токенов хранит значения открытыми** (internal Redis +
   ACL assumed); вариант — envelope-шифрование ключом из KMS.
6. **Курированные tools только для billing** — регистрация по имени политики;
   обобщение на произвольный сервис — неделя 3.
7. **Ошибки устойчивости в hook-пути** (`from_openapi`-tools) всплывают как
   ошибки инструмента fastmcp; в executor-пути уже dict'и с retry_after.
8. **Пин `mcp>=1.0,<2`** — миграция на mcp 2.x (FastMCP → MCPServer) отложена.
## 9. Уточнения по результатам аудита

- Токен с `nbf` в будущем (за пределами `MCP_JWT_LEEWAY`) отклоняется.
- Недоступность IdP/JWKS при проверке токена даёт 503 (клиенту не нужно
  перелогиниваться), неверный токен — 401, нехватка scope — 403.
- При включённом auth исходящий хук без токена вызывающего отказывает
  (`UnauthenticatedError`), passthrough без Bearer невозможен.
- Кэш обменных токенов ограничен остатком жизни subject-токена (`exp`);
  одновременные обмены одной пары subject/audience/scopes объединяются.
- Клиентские 4xx от IdP (`invalid_grant` и т.п.) не открывают circuit breaker.
- Проверка готовности JWKS (`/ready`) опирается на кэш ключей провайдера.

## Дополнительные меры (аудит-2)

- Неудачные проверки токена лимитируются по IP (`MCP_AUTH_FAIL_LIMIT`/`MCP_AUTH_FAIL_WINDOW`) → 429.
- Недоступный JWKS при пустом кэше → 503 с `Retry-After` (не 401).
- Неизвестный `kid` отклоняется без перебора ключей; без `kid` пробуется не более 5 ключей.
- `MCP_JWT_REQUIRED_TYP` и `MCP_JWT_REQUIRE_SUB` ужесточают проверку claims/заголовка.
- URL IdP, JWKS, issuer и token exchange должны быть https (кроме localhost) без `MCP_ALLOW_INSECURE_URLS`.

## Дополнения (аудит-3)

- Лимит неудачных попыток не блокирует валидные токены: после исчерпания лимита 429 получают только невалидные. Без известного IP лимит не применяется (за ingress без `MCP_TRUSTED_PROXIES` IP общий для всех клиентов).
- Устаревшие JWKS-ключи используются при сбое IdP не дольше `MCP_JWKS_MAX_STALE` (по умолчанию 3600 с), затем 503.
- Токен с неизвестным `kid` при сбое IdP получает 503 (не 401); принудительный refresh JWKS не чаще раза в 2 с (условный запрос, ETag).
