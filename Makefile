.PHONY: install dev test lint docker-build docker-run

install:
	uv sync

dev:
	MCP_OPENAPI_SPEC_URL=http://spec.internal/openapi.json uv run python -m mcp_gateway.server

test:
	uv run pytest tests/ -v

lint:
	uv run ruff check src/ tests/
	uv run ruff format --check src/ tests/
	uv run mypy src/ tests/

docker-build:
	docker build -t mcp-gateway:latest .

docker-run:
	docker run --rm -p 8080:8080 -e MCP_OPENAPI_SPEC_URL=http://spec.internal/openapi.json mcp-gateway:latest
