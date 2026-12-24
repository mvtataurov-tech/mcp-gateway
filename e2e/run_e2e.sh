#!/usr/bin/env bash
# ---------------------------------------------------------------------------
# E2E-прогон mcp-gateway: поднять compose-стенд, дождаться готовности,
# выполнить e2e_test.py, на провале — дампы логов, по умолчанию — teardown.
#
# Переменные:
#   MCP_GATEWAY_CONTEXT / MCP_SERVER_CONTEXT — пути к репозиториям (default ../.. и ../../mcp-server)
#   MCP_GATEWAY_IMAGE / MCP_SERVER_IMAGE     — готовые образы вместо сборки
#   KEEP_RUNNING=1                           — не гасить стенд после прогона
#   E2E_READY_TIMEOUT_S                      — таймаут ожидания /readyz (default 180)
# ---------------------------------------------------------------------------
set -euo pipefail

cd "$(dirname "$0")"

COMPOSE_FILE="docker-compose.e2e.yml"
if docker compose version >/dev/null 2>&1; then
  COMPOSE=(docker compose -f "$COMPOSE_FILE")
elib_placeholder=1
else
  COMPOSE=(docker-compose -f "$COMPOSE_FILE")
fi

GATEWAY_URL="${GATEWAY_URL:-http://localhost:8080}"
export GATEWAY_URL
export IDP_URL="${IDP_URL:-http://localhost:8081}"
export MCP_SERVER_URL="${MCP_SERVER_URL:-http://localhost:8082}"

echo "==> Поднимаю E2E-стенд (build + up)"
"${COMPOSE[@]}" up -d --build

trap_on_exit() {
  local rc=$?
  if [[ $rc -ne 0 ]]; then
    echo "\n==> Провал (rc=$rc). Логи стенда:"
    "${COMPOSE[@]}" logs --tail=200 || true
  fi
  if [[ "${KEEP_RUNNING:-0}" != "1" ]]; then
    echo "\n==> Teardown стенда"
    "${COMPOSE[@]}" down --remove-orphans || true
  else
    echo "\n==> KEEP_RUNNING=1 — стенд оставлен. Логи: ${COMPOSE[*]} logs -f; стоп: ${COMPOSE[*]} down"
  fi
  exit $rc
}
trap trap_on_exit EXIT

echo "==> Жду готовности gateway /readyz (до ${E2E_READY_TIMEOUT_S:-180}s)"
deadline=$(( $(date +%s) + ${E2E_READY_TIMEOUT_S:-180} ))
until python3 - "$GATEWAY_URL/readyz" <<'PY'
import sys, urllib.request
try:
    r = urllib.request.urlopen(sys.argv[1], timeout=3)
    sys.exit(0 if r.status == 200 else 1)
except Exception:
    sys.exit(1)
PY
do
  if (( $(date +%s) >= deadline )); then
    echo "!!! gateway не готов за отведённое время" >&2
    exit 2
  fi
  sleep 2
done
echo "==> Gateway ready"

echo "==> Запускаю E2E-тест (эмуляция ИИ-агента)"
python3 e2e_test.py
