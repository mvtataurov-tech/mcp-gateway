# E2E: многоподовой режим

Сценарий `test_multi_pod.py` эмулирует production-топологию на одной машине:

```
Redis (testcontainers) ◀── Pub/Sub + hash ──▶ pod-1, pod-2, pod-3 (uvicorn subprocess)
        mock MCP server A (порт A) ◀── pod-*
        mock MCP server B (порт B) ◀── pod-*
```

Каждый «под» — `pod_entrypoint.py`: реальный `create_app()` + Redis-контракт
(hash `mcp-gateway:servers`, канал `mcp-gateway:registry`, лидер-ключ
`mcp-gateway:leader` c TTL 3s) + admin-API регистрации (`POST/GET /admin/servers`).

## Запуск

```bash
pip install -e ".[dev,e2e]"   # testcontainers + redis-py
make test-e2e                 # pytest tests/e2e --run-e2e
```

Требования: Docker (или podman с docker-совместимым API), Python ≥ 3.11.
Бюджет сценария — < 60 секунд (assert внутри теста).

В обычном прогоне `pytest` тест помечен маркером `e2e` и пропускается
(гейт в `tests/conftest.py`).
