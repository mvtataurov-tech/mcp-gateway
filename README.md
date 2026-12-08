# mcp-gateway

MCP-сервер для интеграции внутренних микросервисов компании с LLM-агентами.

- Читает OpenAPI-спеки внутренних сервисов и динамически создаёт MCP-инструменты из эндпоинтов (логика в разработке, сейчас — скелет).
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

# 2. Локальный запуск (требуется переменная MCP_OPENAPI_SPEC_URL)
export MCP_OPENAPI_SPEC_URL=http://spec.internal/openapi.json
make dev
```

### Эндпоинты

| Путь | Назначение |
| --- | --- |
| `GET /mcp` | Streamable HTTP транспорт MCP |
| `GET /health` | Liveness probe |
| `GET /ready` | Readiness probe (пингует Redis, если настроен) |

### Настройки (переменные окружения, префикс `MCP_`)

| Переменная | По умолчанию | Описание |
| --- | --- | --- |
| `MCP_HOST` | `0.0.0.0` | Хост для uvicorn |
| `MCP_PORT` | `8080` | Порт |
| `MCP_OPENAPI_SPEC_URL` | — (обязательная) | URL OpenAPI-спеки |
| `MCP_REDIS_URL` | `None` | URL Redis (для readiness) |
| `MCP_LOG_LEVEL` | `INFO` | Уровень логирования |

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
│       ├── server.py          # основной MCP-сервер (FastMCP + uvicorn)
│       ├── config.py          # настройки через pydantic-settings (factory)
│       └── health.py          # /health и /ready роутеры
├── tests/                     # pytest + pytest-asyncio
├── Dockerfile                 # multi-stage, non-root, HEALTHCHECK
├── pyproject.toml             # зависимости + конфиги ruff/black/mypy
├── .pre-commit-config.yaml    # ruff, mypy, detect-secrets
└── Makefile                   # dev / test / lint / docker-*
```
