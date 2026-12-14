.PHONY: install dev test lint check docker-build docker-run deploy \
	dev-idp dev-service smoke check-auth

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

# --- Локальная E2E-проверка (без реального IdP) ---

dev-idp:         ## stub IdP: JWKS + token exchange + минт токенов (:8090)
	uv run python scripts/dev_idp.py

dev-service:     ## мок микросервиса: make dev-service NAME=orders PORT=8081
	uv run python scripts/dev_services.py --name $(NAME) --port $(PORT)

smoke:           ## E2E: поднимает IdP + моки + gateway, гоняет проверки, чистит
	bash scripts/smoke.sh

check-auth:      ## шаг 9: auth flow end-to-end в одном процессе (mock IdP + mock billing)
	uv run python scripts/check_auth_flow.py