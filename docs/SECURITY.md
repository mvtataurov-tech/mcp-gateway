# SECURITY.md — Аутентификация и авторизация (Неделя 6)

> Как mcp-gateway валидирует JWT ИИ-агента, обменивает его по **RFC 8693** на
> service-scoped токен и вызывает downstream mcp-server — с совместимой
> scope-политикой из `services.yaml` репозитория [mcp-server](https://github.com/mvtataurov-tech/mcp-server).

---

## 1. Обзор потока

```
Agent ──JWT──▶ Gateway ──JWKS validate──▶ IdP (keys)
                 │
                 ├── scope pre-check (claims vs. policy)
                 ├── RFC 8693 token exchange ──▶ IdP (token endpoint)
                 └── forwarded call + exchanged Bearer ──▶ mcp-server
```

Компоненты:

| Компонент | Модуль | Ответственность |
|---|---|---|
| JWT middleware | `core/auth.py` | Валидация подписи/`iss`/`aud`/`exp` по JWKS; строгий 401 `-32001`; stash bearer как `subject_token` |
| JWKS cache | `core/auth.py` (`JwksCache`) | TTL-кэш ключей, force-refresh при неизвестном `kid` (ротация), single-flight lock |
| Token Exchange | `services/token_exchange.py` | RFC 8693 grant к IdP; hash-keyed кэш обменных токенов |
| Scope policy | `services/token_exchange.py` | GET/HEAD → `scopes_read`, остальные → `scopes_write`; pre-check scope агента |
| Router step 5 | `api/mcp_router.py` | Оркестрация: pre-check → exchange → `extra_headers` в downstream-вызов |

---

## 2. Диаграмма последовательности

```mermaid
sequenceDiagram
    autonumber
    participant Agent as AI Agent
    participant GW as mcp-gateway
    participant JWKS as IdP JWKS endpoint
    participant IdP as IdP token endpoint
    participant MCP as mcp-server (billing)

    Agent->>GW: POST /mcp — tools/call<br/>Authorization: Bearer &lt;agent JWT&gt;

    rect rgb(235, 245, 255)
        note over GW,JWKS: Валидация JWT (кэш JWKS, TTL 300s)
        GW->>JWKS: GET /.well-known/jwks.json<br/>(cache miss / unknown kid → refresh)
        JWKS-->>GW: signing keys (JWKS)
        GW->>GW: verify signature + iss / aud / exp
    end

    alt JWT невалиден (просрочен / подпись / claims)
        GW-->>Agent: HTTP 401 + WWW-Authenticate: Bearer<br/>JSON-RPC error -32001 "Unauthorized"
    end

    rect rgb(240, 255, 240)
        note over GW,IdP: Token Exchange (RFC 8693)
        GW->>GW: scope pre-check: claims.scope/scp ⊇ policy scopes?
        alt агенту не хватает scope
            GW-->>Agent: JSON-RPC error -32001 "Unauthorized"<br/>(IdP не дёргается)
        end
        GW->>IdP: POST /oauth2/token<br/>grant_type=urn:ietf:params:oauth:grant-type:token-exchange<br/>subject_token=&lt;agent JWT&gt;<br/>audience=api://billing&amp;scope=billing.write
        alt IdP отказал (invalid_grant и т.п.)
            GW-->>Agent: JSON-RPC error -32001 "Unauthorized"<br/>(детали отказа — только в логах)
        end
        IdP-->>GW: access_token (exchanged, TTL-кэш по sha256(subject))
    end

    rect rgb(255, 250, 235)
        note over GW,MCP: Вызов инструмента
        GW->>MCP: POST /mcp — tools/call<br/>Authorization: Bearer &lt;exchanged token&gt;
        MCP-->>GW: JSON-RPC result
    end

    GW-->>Agent: JSON-RPC result
```

---

## 3. Scope-политика (совместимость с mcp-server `services.yaml`)

Политика на сервис задаётся в конфиге реестра (зеркалит `services.example.yaml`
mcp-server): `audience`, `scopes_read`, `scopes_write`.

| Операция downstream | HTTP-эквивалент | Запрашиваемые scopes |
|---|---|---|
| `tools/list`, `resources/list`, `prompts/list`, `ping`, `initialize` | GET | `scopes_read` |
| `tools/call`, `resources/read`, прочие методы | POST (по умолчанию) | `scopes_write` |

Правило в коде (`services/token_exchange.py`) — буквально как в политиках
mcp-server: **GET/HEAD → `scopes_read`, остальные → `scopes_write`**.
`tools/call` без аннотации read-only считается записью (safe default).

При включённом auth scopes проверяются **всегда**, даже если у сервера нет `audience`;
`tools/list` скрывает инструменты серверов, на чтение которых нет прав.

Pre-check: если в claims агента (`scope` строкой или `scp` списком) нет хотя бы
одного из требуемых scopes — отказ **-32001 до обращения к IdP**.

---

## 4. Контракт ошибок

| Сценарий | HTTP | JSON-RPC code | Message (клиенту) | Причина (логам) |
|---|---|---|---|---|
| Нет/пустой Bearer | 401 | `-32001` | `Unauthorized` | `auth.missing_token` |
| Просроченный JWT | 401 | `-32001` | `Unauthorized` | `auth.rejected reason=token expired` |
| Невалидная подпись / iss / aud | 401 | `-32001` | `Unauthorized` | `auth.rejected reason=invalid token (...)` |
| Агенту не хватает scope | 200 | `-32001` | `Unauthorized` | `authz.scope_missing required=N` |
| IdP отказал в обмене (4xx/5xx) | 200 | `-32001` | `Unauthorized` | `authz.exchange_failed reason=idp rejected exchange (http=...)` |
| IdP недоступен / кривой ответ | 200 | `-32001` | `Unauthorized` | `reason=idp unreachable (...)` / `malformed idp response` |
| Exchange включён, нет subject token | 200 | `-32600` | `Subject token required for token exchange` | `authz.subject_token_missing` |

> Код `-32001` — gateway-расширение: исторически `UNKNOWN_SERVER`, теперь
> объявлен алиасом `UNAUTHORIZED` (то же значение). Числовой контракт
> обратно совместим.

---

## 5. Негативные сценарии и матрица тестов (`tests/test_token_exchange.py`)

| # | Сценарий | Ожидаемый результат |
|---|---|---|
| N1 | Просроченный JWT (`exp` в прошлом) | 401, строгий envelope `-32001`, `WWW-Authenticate: Bearer` |
| N2 | Подпись чужим ключом при `kid=key-1` | 401, `-32001` |
| N3 | Отсутствие Authorization | 401, `-32001` |
| N4 | Агент без write-scope → `tools/call` | `-32001`; **IdP и mcp-server не вызываются** |
| N5 | IdP отвечает `400 invalid_grant` | `-32001 "Unauthorized"`; тело ответа не содержит `invalid_grant` / `error_description` |
| N6 | IdP 5xx / network failure / не-JSON / нет `access_token` | `TokenExchangeError` (юнит), reason в логах |
| N7 | Exchange включён, bearer отсутствует | `-32600 Invalid Request` |

Гигиена логов/ответов (проверяется тестом с `structlog.testing.CaptureLogs`):
* сырой agent JWT никогда не логируется и не используется как ключ кэша —
  только `sha256(subject_token)`;
* `error_description` от IdP не читается и не эхоится клиенту;
* `client_secret` живёт только в env/K8s Secret.

---

## 6. Кэш обменных токенов

* Ключ: `(sha256(subject_token), audience, scopes)` — изоляция по агенту/сервису/scopes;
* TTL: `min(MCP_GW_TE_CACHE_TTL_S, expires_in − 30s skew)`; токен, живущий меньше skew, не кэшируется;
* размер ограничен `MCP_GW_TE_CACHE_MAX_ENTRIES` (LRU);
* параллельные одинаковые обмены дают один запрос к IdP.

---

## 7. Конфигурация

```bash
MCP_GW_TOKEN_EXCHANGE_ENABLED=true
MCP_GW_IDP_TOKEN_URL=https://auth.example.com/oauth2/token
MCP_GW_TE_CLIENT_ID=mcp-gateway
MCP_GW_TE_CLIENT_SECRET=***        # env / K8s Secret
MCP_GW_TE_CACHE_TTL_S=60
MCP_GW_TE_TIMEOUT_S=5.0
```

Per-service политика (в `MCP_GW_MCP_SERVERS`):

```json
{"name": "billing", "url": "http://billing-mcp.internal/mcp",
 "audience": "api://billing",
 "scopes_read": ["billing.read"],
 "scopes_write": ["billing.write"]}
```

Пустой `audience` отключает обмен для сервиса (обратная совместимость с
реестром недель 1–5).

---

## 8. Защита по умолчанию (0.8.0)

- **Строгий старт.** При включённом auth обязательны `jwt_issuer`, `jwt_audience`, `jwks_url`
  и только асимметричные алгоритмы; сервер с `audience` требует настроенного обмена. Иначе
  шлюз не запускается.
- **Сессии.** `Mcp-Session-Id` подписан HMAC и привязан к пользователю. Ключ —
  `MCP_GW_SESSION_SECRET` (если пуст — производный от client secret, иначе случайный на под).
- **Админ-эндпоинт** отключён без `MCP_GW_ADMIN_TOKEN`; при включённом auth нужен и Bearer JWT.
- **JWKS.** Внеочередные загрузки ограничены по частоте; при недоступности IdP известные ключи
  действуют ограниченное время (`MCP_GW_JWKS_MAX_STALE_S`).
- **Ответы серверов** ограничены по размеру и общему времени вызова.
- **Rate limit** (по умолчанию выключен): `MCP_GW_RATE_LIMIT_REQUESTS` на (пользователь, сервер).
- **`/metrics`** открыт без токена: ограничивайте доступ сетью (NetworkPolicy чарта).
