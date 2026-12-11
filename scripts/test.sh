#!/usr/bin/env bash
# Прогон тестов и линтеров mcp-gateway.
#
# Использование:
#   bash scripts/test.sh                # lint + pytest (полный прогон, как в CI)
#   bash scripts/test.sh --lint-only    # только ruff check/format + mypy
#   bash scripts/test.sh --no-lint      # только pytest
#   bash scripts/test.sh -k auth        # остальные аргументы уходят в pytest
#   JUNIT_REPORT=reports/junit.xml bash scripts/test.sh
#
# Выходной артефакт: reports/junit.xml (для CI-отчётов и артефактов workflow).

source "$(dirname "${BASH_SOURCE[0]}")/common.sh"

RUN_LINT=true
RUN_PYTEST=true
PYTEST_ARGS=()

while [ "$#" -gt 0 ]; do
    case "$1" in
        --lint-only) RUN_PYTEST=false ;;
        --no-lint|--pytest-only) RUN_LINT=false ;;
        *) PYTEST_ARGS+=("$1") ;;
    esac
    shift
done

JUNIT_REPORT="${JUNIT_REPORT:-reports/junit.xml}"

require_cmd uv

log "uv sync (зависимости + dev-группа)"
uv sync

if [ "$RUN_LINT" = true ]; then
    log "ruff check"
    uv run ruff check src/ tests/

    log "ruff format --check"
    uv run ruff format --check src/ tests/

    log "mypy (strict)"
    uv run mypy src/ tests/
fi

if [ "$RUN_PYTEST" = true ]; then
    mkdir -p "$(dirname "$JUNIT_REPORT")"
    log "pytest (${#PYTEST_ARGS[@]} доп. аргументов) -> $JUNIT_REPORT"
    uv run pytest tests/ -v \
        --junitxml="$JUNIT_REPORT" \
        ${PYTEST_ARGS+"${PYTEST_ARGS[@]}"}
fi

log "OK"
