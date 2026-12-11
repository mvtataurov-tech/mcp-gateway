.PHONY: install dev test lint check docker-build docker-run deploy

install:
	uv sync

dev:
	MCP_OPENAPI_SPEC_URL=http://spec.internal/openapi.json uv run python -m mcp_gateway.server

# --- Скрипты (bash … — файлы без exec-бита после checkout через API) ---

test:            ## pytest + junit-отчёт (reports/junit.xml)
	bash scripts/test.sh --no-lint

lint:            ## ruff check + ruff format --check + mypy strict
	bash scripts/test.sh --lint-only

check:           ## полный прогон: lint + test (как в CI)
	bash scripts/test.sh

docker-build:    ## образ version+git sha; TAG=… REGISTRY=… IMAGE_REPO=… — env
	bash scripts/build.sh

deploy:          ## K8s: apply манифестов + set image + rollout status + smoke
	bash scripts/deploy.sh

docker-run:
	docker run --rm -p 8080:8080 -e MCP_OPENAPI_SPEC_URL=http://spec.internal/openapi.json mcp-gateway:latest
