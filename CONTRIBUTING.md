# CONTRIBUTING.md — mcp-gateway

Гайд по разработке и, главное, по поддержанию метрики **100% test coverage**
и устойчивости к некорректным данным (гейты недели 7).

---

## 1. Локальный запуск

```bash
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"

uvicorn main:app --host 0.0.0.0 --port 8080   # dev-сервер
pytest                                         # весь прогон
ruff check . && black --check .                # линтер и формат
mypy --strict core api models services main.py # типы
```

Структура: `core/` (auth, config, logging, observability, resilience, sse) ·
`api/` (роутер `/mcp`) · `models/` (JSON-RPC envelope) · `services/`
(registry, aggregator, downstream_client, token_exchange) · `tests/`.

---

## 2. Правила написания тестов для новых функций

1. **Одна функция — один инвариант.** Тест называет инвариант, а не механизм:
   `test_expired_jwt_returns_strict_jsonrpc_error`, а не `test_auth_middleware_if_branch`.
2. **Детерминизм через инъекцию, не через sleep.** Все «часы» и джиттер
   инжектируются: `time_func=FakeClock`, `sleep=noop`, `rng=top_rng`,
   `transport=httpx.MockTransport(...)`, `jwks_fetcher=Scripted...`.
   Реальный `asyncio.sleep` в тестах — антипаттерн.
3. **Три уровня, от дешёвого к дорогому:** unit (чистые функции/классы) →
   клиентский (`DownstreamClient` + MockTransport) → gateway-интеграционный
   (`create_app` + TestClient). Новую фичу закрывай на минимально достаточном
   уровне + один интеграционный сценарий.
4. **Негативные сценарии обязательны.** Для каждой ошибки — тест, что клиент
   видит *sanitized* сообщение, а детали (URL, reason, тело ответа IdP) — только
   в логах. Проверяй `resp.text` на отсутствие внутренних деталей.
5. **White-box допустим, но с пометкой.** Приватные атрибуты/статические хелперы
   (`aggregator._registry`, `cb._state`) — только с `# noqa: SLF001` и комментарием,
   зачем это нужно.
6. **Фикстуры — в `tests/conftest.py`** (`make_settings`, серверы, `make_client`).
   Дефолт `auth_enabled=False`; auth-наборы включают его явно.

---

## 3. Как достичь 100% покрытия (playbook недели 7)

### Шаг 1 — увидеть пробелы

```bash
pytest --cov=core --cov=api --cov=models --cov=services \
       --cov-report=term-missing --cov-fail-under=100
```

(`--cov` без аргументов берёт `source` из `[tool.coverage.run]` в pyproject.toml.)
Колонка `Missing` — точные номера строк/веток.

### Шаг 2 — для каждой missing-строки выбрать рецепт

| Тип пробела | Рецепт |
|---|---|
| Валидатор конструктора (`raise ValueError`) | `pytest.raises(ValueError, match=...)` с невалидным аргументом |
| Ветка `except <ConcreteError>` | MockTransport-handler, который **поднимает именно этот** httpx-exception на нужной фазе (`send` vs `aread` vs `aiter_lines`) |
| OTLP/env-ветки | `monkeypatch.setenv` + стабы модулей в `sys.modules` (см. `TestObservabilityGaps._stub_otlp_modules`; `None` в sys.modules → ImportError) |
| Глокулярный lazy-init (`if _tracer is None`) | `monkeypatch.setattr(module, "_tracer", None)` |
| Кэш/TTL-ветки | инжектируемый `time_func=FakeClock` + `clock.advance(ttl + ε)` |
| Fallback-ветки парсинга (`expires_in` garbage) | `@pytest.mark.parametrize` по всем «мусорным» типам |
| Middleware-skip ветки (OPTIONS/public paths) | реальный запрос через TestClient на соответствующий метод/путь |
| Приватный helper (`_sanitize_reason`) | прямой вызов статического метода со всеми видами исключений |
| Ветка «防御 defensive» (состояние без данных) | white-box установка поля + `# noqa: SLF001` |

### Шаг 3 — правила добивания

* **Не отключай строки через `pragma: no cover`**, пока не исчерпал рецепты выше.
  Разрешено только для Truly unreachable (`raise AssertionError("unreachable")`).
* **Branch coverage, не line**: `if/else`, тернарники и comprehensions дают
  по две ветки — закрывай обе (существует ли условие И его отрицание).
* Чини пробелы **тестами, а не правками кода** — если uncovered-строка это
  баг (как `aread()` ReadError в неделе 7), чини код И покрывай фикс тестом.

---

## 4. Property-based testing (Hypothesis)

Правила (`tests/test_property_jsonrpc.py` как эталон):

1. **Инвариант формулируется один раз** и проверяется на сотнях сгенерированных
   входов: «gateway никогда не отдаёт 500; тело — строгий JSON-RPC envelope;
   код ошибки ∈ {-32700…-32603, -32000, -32001}».
2. **Стратегии слоёные:** примитивы → `st.recursive` для вложенного JSON →
   composite-стратегия конверта (валидное ядро + пропущенные ключи + junk-поля)
   → сырые байты (invalid UTF-8/JSON).
3. **Surrogates blacklist** (`blacklist_categories=("Cs",)`) — иначе артефакт
   генератора (UnicodeEncodeError в httpx), а не баг шлюза.
4. **App строится один раз** (module-scoped fixture), `deadline=None`,
   `max_examples` 25–150 по стоимости сценария.
5. Новый публичный вход (endpoint/парсер) получает property-тест «не падает на
   мусоре» в том же PR, что и фича.

---

## 5. Chaos-lite тесты (обрыв соединения)

Эталон — `tests/test_chaos_disconnect.py`. Правила:

* Обрыв моделируется **на нужной фазе**: `TruncatingStream` поднимает
  `httpx.ReadError`/`ReadTimeout` после N чанков — отдельно для JSON-тела
  (`aread`) и SSE-потока (`aiter_lines`).
* Проверяются три вещи: (1) агент получает строгий `-32000` без утечки URL;
  (2) уже доставленные SSE-фреймы не теряются; (3) **аудит утечек** — bulkhead
  permits освобождены, breaker проходит цикл OPEN → HALF_OPEN → CLOSED,
  сессии не зависают.
* Clock инжектируется (`FakeClock`), recovery-окно проверяется без sleep.

---

## 6. CI-гейты (`.github/workflows/ci.yml`)

| Job | Гейт | Локальный эквивалент |
|---|---|---|
| `lint` | `ruff check .` + `black --check .` + `mypy --strict core api models services main.py` | те же команды |
| `test` | `pytest --cov-fail-under=100` — **падение сборки при < 100%** | `pytest --cov --cov-fail-under=100` |

Правила ветвления: PR без зелёных обоих jobs не мержится; coverage-отчёт
прикладывается артефактом (`coverage.xml`) даже при падении гейта.
