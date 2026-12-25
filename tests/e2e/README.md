# E2E: многоподовой режим

Сценарий `test_multi_pod.py` эмулирует production-топологию на одной машине:

```
Redis (testcontainers) ◀── кэш, лимиты, лидер, Pub/Sub ──▶ pod-1, pod-2, pod-3
        mock MCP server alpha ◀── pod-*
        mock MCP server beta  ◀── pod-*
```

Каждый «под» — это настоящий `uvicorn main:app`, настроенный только переменными
окружения (`MCP_GW_STATE_STORE_MODE=redis`, `MCP_GW_MCP_SERVERS=…`). Проверяется:
одинаковый список инструментов на подах и один лидер, общий бюджет rate limit,
инвалидация кэша с фолловера, переход лидерства после SIGTERM, запуск нового пода.

## Запуск

```bash
pip install -e ".[dev,e2e]"   # testcontainers + redis-py
make test-e2e                 # pytest tests/e2e --run-e2e
```

Требования: Docker (или podman с docker-совместимым API), Python ≥ 3.11.
Бюджет сценария — < 60 секунд (assert внутри теста).

В обычном прогоне `pytest` тест помечен маркером `e2e` и пропускается
(гейт в `tests/conftest.py`).
