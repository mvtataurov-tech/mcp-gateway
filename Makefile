.PHONY: install dev test lint format docker-build docker-run

IMAGE ?= mcp-gateway:latest
MCP_OPENAPI_SPEC_URL ?= http://localhost/openapi.json

## Установка зависимостей (uv создаст .venv и поставит всё, включая dev-группу)
install:
	uv sync

## Локальный запуск сервера
# MCP endpoint:  http://localhost:8080/mcp
# Health check:  http://localhost:8080/health
dev:
	MCP_OPENAPI_SPEC_URL=$(MCP_OPENAPI_SPEC_URL) uv run mcp-gateway

## Тесты
test:
	uv run pytest -v

## Все линтеры (ruff + black --check + mypy strict)
lint:
	uv run ruff check src tests
	uv run black --check src tests
	uv run mypy src

## Автоформатирование и фиксы
format:
	uv run ruff check --fix src tests
	uv run black src tests

## Сборка Docker-образа
docker-build:
	docker build -t $(IMAGE) .

## Запуск контейнера
docker-run:
	docker run --rm -p 8080:8080 \
		-e MCP_OPENAPI_SPEC_URL=$(MCP_OPENAPI_SPEC_URL) \
		$(IMAGE)
