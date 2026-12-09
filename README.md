# mcp-gateway

MCP-сервер для интеграции внутренних микросервисов компании с LLM-агентами.

- Читает OpenAPI-спеки внутренних сервисов и динамически создаёт MCP-инструменты
  через **`FastMCP.from_openapi`** (парсинг спеки, резолв `$ref` и генерацию схем
  делает fastmcp — своего парсера нет).
- Прямыми инструментами становятся только эндпоинты с тегом `agent`; длинный хвост
  доступен через meta-tools (`search_operations` / `describe_operation` /
  `invoke_operation`).
- Работает в Kubernetes как stateless-приложение.
- Транспорт — **Streamable HTTP** (`/mcp`), не stdio.

## Требования

- Python 3.11+
- `uv` для управления зависимостями
- Docker (для контейнерной сборки)

## Установка и запуск

```bash
# 1. Установка зависимостей (создаст .venv, поставит проект + dev-группу)
make install

# 2. Локальный запуск (нужен источник спеки: файл или URL)
export MCP_OPENAPI_SPEC_PATH=./openapi.yaml   # или MCP_OPENAPI_SPEC_URL=...
make dev
```

### Эндпоинты

| Путь | Назначение |
| --- | --- |
| `/mcp` | Streamable HTTP транспорт MCP (stateless) |
| `GET /health` | Liveness probe |
| `GET /ready` | Readiness probe (спека загружена + Redis, если настроен) |

### Route maps: какие эндпоинты становятся инструментами

Порядок важен — первое совпадение побеждает (семантика fastmcp):

| # | Правило | Тип |
| --- | --- | --- |
| 1 | `^/(internal\|admin\|health)/.*` | EXCLUDE |
| 2 | методы `DELETE` / `TRACE` / `OPTIONS` | EXCLUDE |
| 3 | теги `agent` | TOOL |
| 4 | `.*` (длинный хвост) | EXCLUDE → доступен через `invoke_operation` |

### Настройки (переменные окружения, префикс `MCP_`)

| Переменная | По умолчанию | Описание |
| --- | --- | --- |
| `MCP_HOST` | `0.0.0.0` | Хост для uvicorn |
| `MCP_PORT` | `8080` | Порт |
| `MCP_OPENAPI_SPEC_PATH` | — | Путь к файлу спеки (приоритетнее URL) |
| `MCP_OPENAPI_SPEC_URL` | — | URL OpenAPI-спеки |
| `MCP_REDIS_URL` | `None` | URL Redis (для readiness) |
| `MCP_LOG_LEVEL` | `INFO` | Уровень логирования |
| `MCP_MAX_RESPONSE_CHARS` | `16000` | Кап ответа шейпера (~4000 токенов) |
| `MCP_DEFAULT_LIST_LIMIT` | `20` | Лимит элементов списка в ответах |
| `MCP_REQUEST_TIMEOUT` | `30.0` | Таймаут запросов к бэкендам, сек |

Если спека не загрузилась/сломана — сервер стартует только с meta-tools,
а `/ready` отдаёт `not_ready` (проблема попадает в лог, а не чинится
самописным резолвером).

### Команды Makefile

```bash
make install       # установка зависимостей (uv sync)
make dev           # локальный запуск сервера
make test          # запуск pytest
make lint          # ruff check + ruff format --check + mypy strict
make docker-build  # сборка Docker-образа
make docker-run    # запуск контейнера на порту 8080
```

### Docker

```bash
make docker-build
docker run --rm -p 8080:8080 \
  -e MCP_OPENAPI_SPEC_URL=http://spec.internal/openapi.json \
  mcp-gateway:latest

curl http://localhost:8080/health  # {"status":"ok"}
```

## Структура проекта

```text
.
├── src/
│   └── mcp_gateway/
│       ├── __init__.py
│       ├── server.py          # FastMCP.from_openapi + route maps, mount /mcp,
│       │                      # graceful shutdown (SIGTERM)
│       ├── config.py          # настройки через pydantic-settings (factory)
│       ├── spec_loader.py     # загрузка спеки из файла/URL (yaml/json)
│       ├── preprocess.py      # гигиена контекста: description/enum/x-*
│       ├── index.py           # плоский индекс эндпоинтов + поиск
│       ├── meta_tools.py      # search/describe/invoke_operation
│       ├── shaping.py         # шейпер ответов + форматтер ошибок
│       └── health.py          # /health и /ready роутеры
├── tests/
│   ├── fixtures/gateway_spec.yaml  # тестовая спека (покрывает все route maps)
│   ├── test_route_maps.py    # набор инструментов из from_openapi
│   ├── test_meta_tools.py    # meta-tools на MockTransport
│   ├── test_shaping.py       # шейпер и ошибки
│   ├── test_preprocess.py    # препроцессор спеки
│   ├── test_health.py        # /health, /ready
│   └── test_server.py        # создание сервера
├── Dockerfile                 # multi-stage, non-root, HEALTHCHECK
├── pyproject.toml             # зависимости + конфиги ruff/black/mypy
├── .pre-commit-config.yaml    # ruff, mypy, detect-secrets
└── Makefile                   # dev / test / lint / docker-*
```
