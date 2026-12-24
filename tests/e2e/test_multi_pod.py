"""E2E: многоподовой режим mcp-gateway (Redis state store + Pub/Sub-синхронизация).

Инфраструктура сценария:
  * Redis                — testcontainers (redis:7-alpine);
  * 2 mock MCP-сервера   — subprocess (tests/e2e/mock_server_app.py, свои порты);
  * 2 пода mcp-gateway   — subprocess (tests/e2e/pod_entrypoint.py, свои порты,
                           stateStore=redis, leader election включена).

Сценарий (бюджет < 60 секунд):
  1. регистрация обоих MCP-серверов через API первого пода;
  2. оба пода видят одинаковый реестр (Pub/Sub-синхронизация);
  3. tools/list через первый под → инструменты от обоих серверов;
  4. SIGTERM первому поду → второй становится лидером и продолжает обслуживать;
  5. новый третий под стартует и синхронизирует состояние из Redis.

Запуск: ``make test-e2e`` (pytest tests/e2e --run-e2e). В обычном прогоне
помечен маркером ``e2e`` и пропускается (см. tests/conftest.py).
"""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable

import httpx
import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
POD_ENTRYPOINT = REPO_ROOT / "tests" / "e2e" / "pod_entrypoint.py"
MOCK_ENTRYPOINT = REPO_ROOT / "tests" / "e2e" / "mock_server_app.py"

SERVERS_HASH = "mcp-gateway:servers"
LEADER_KEY = "mcp-gateway:leader"
E2E_BUDGET_S = 60.0

pytestmark = pytest.mark.e2e

# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _wait_until(predicate: Callable[[], bool], timeout_s: float, interval_s: float = 0.25) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval_s)
    return predicate()


class ProcessHandle:
    """Subprocess «под» с логом в tmp-каталог и graceful stop."""

    def __init__(self, name: str, proc: subprocess.Popen, port: int) -> None:
        self.name = name
        self.proc = proc
        self.port = port

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def wait_healthy(self, timeout_s: float = 30.0) -> None:
        ok = _wait_until(
            lambda: _status(self.base_url + "/healthz") == 200,
            timeout_s,
        )
        assert ok, f"{self.name} не поднялся за {timeout_s}s (порт {self.port})"

    def stop(self) -> None:
        if self.proc.poll() is not None:
            return
        self.proc.terminate()  # SIGTERM — как у Kubernetes pod'а
        try:
            self.proc.wait(timeout=20)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait(timeout=10)


def _status(url: str) -> int | None:
    try:
        return httpx.get(url, timeout=2.0).status_code
    except httpx.HTTPError:
        return None


def _start(
    name: str,
    script: Path,
    port: int,
    log_dir: Path,
    env: dict[str, str] | None = None,
) -> ProcessHandle:
    full_env = {**os.environ, "PYTHONPATH": str(REPO_ROOT), **(env or {})}
    log = (log_dir / f"{name}.log").open("w")
    proc = subprocess.Popen(
        [sys.executable, str(script), "--port", str(port)],
        cwd=str(REPO_ROOT),
        env=full_env,
        stdout=log,
        stderr=subprocess.STDOUT,
    )
    return ProcessHandle(name, proc, port)


def _gateway_env(redis_url: str, pod_name: str) -> dict[str, str]:
    return {
        "MCP_GW_STATE_STORE": "redis",
        "MCP_GW_REDIS_URL": redis_url,
        "MCP_GW_POD_NAME": pod_name,
        # E2E-профиль: без IdP, кэш инструментов с быстрым refresh
        "MCP_GW_AUTH_ENABLED": "false",
        "MCP_GW_TOKEN_EXCHANGE_ENABLED": "false",
        "MCP_GW_TOOL_CACHE_REFRESH_INTERVAL_S": "1",
        "MCP_GW_LOG_LEVEL": "WARNING",
    }


def _registry_names(base_url: str) -> set[str]:
    resp = httpx.get(base_url + "/admin/servers", timeout=5.0)
    return {s["name"] for s in resp.json()["servers"]}


def _tools_list_names(base_url: str) -> list[str]:
    resp = httpx.post(
        base_url + "/mcp",
        json={"jsonrpc": "2.0", "id": "e2e", "method": "tools/list"},
        timeout=10.0,
    )
    result = resp.json().get("result") or {}
    return [t["name"] for t in result.get("tools", [])]


# --------------------------------------------------------------------------- #
# scenario
# --------------------------------------------------------------------------- #


def test_multi_pod_registry_sync_and_leader_failover(tmp_path: Path) -> None:
    pytest.importorskip("redis")
    try:
        from testcontainers.redis import RedisContainer
    except ImportError:  # pragma: no cover - depends on installed extras
        pytest.skip("testcontainers not installed (pip install -e '.[e2e]')")
    import redis as redis_lib

    started: list[ProcessHandle] = []
    t0 = time.monotonic()

    def track(handle: ProcessHandle) -> ProcessHandle:
        started.append(handle)
        return handle

    with RedisContainer("redis:7-alpine") as container:
        host = container.get_container_host_ip()
        port = int(container.get_exposed_port(6379))
        redis_url = f"redis://{host}:{port}/0"
        rdb = redis_lib.Redis(host=host, port=port, decode_responses=True)

        try:
            # --- инфраструктура: 2 mock MCP-сервера ------------------------------
            port_a, port_b = _free_port(), _free_port()
            track(_start("mock-a", MOCK_ENTRYPOINT, port_a, tmp_path))
            track(_start("mock-b", MOCK_ENTRYPOINT, port_b, tmp_path))
            for p in (port_a, port_b):
                assert _wait_until(
                    lambda: _status(f"http://127.0.0.1:{p}/healthz") is not None,
                    20.0,
                ), f"mock MCP-сервер на порту {p} не поднялся"

            # --- 2 пода шлюза ------------------------------------------------------
            pod1 = track(
                _start(
                    "pod-1",
                    POD_ENTRYPOINT,
                    _free_port(),
                    tmp_path,
                    env=_gateway_env(redis_url, "pod-1"),
                )
            )
            pod2 = track(
                _start(
                    "pod-2",
                    POD_ENTRYPOINT,
                    _free_port(),
                    tmp_path,
                    env=_gateway_env(redis_url, "pod-2"),
                )
            )
            pod1.wait_healthy()
            pod2.wait_healthy()

            # --- 1. регистрация MCP-серверов через API первого пода ---------------
            for name, mock_port in (("alpha", port_a), ("beta", port_b)):
                resp = httpx.post(
                    pod1.base_url + "/admin/servers",
                    json={"name": name, "url": f"http://127.0.0.1:{mock_port}/mcp"},
                    timeout=5.0,
                )
                assert resp.status_code == 200, resp.text
            assert rdb.hkeys(SERVERS_HASH) == {"alpha", "beta"}

            # --- 2. оба пода видят одинаковый реестр (Pub/Sub-синхронизация) ------
            expected = {"alpha", "beta"}
            for pod in (pod1, pod2):
                assert _wait_until(
                    lambda p=pod: _registry_names(p.base_url) == expected,
                    10.0,
                ), f"{pod.name}: реестр не синхронизировался через Pub/Sub"

            # --- 3. tools/list через pod-1 → инструменты обоих серверов -----------
            # meta-tools мока одинаковы у обоих серверов → агрегатор неймспейсит
            # коллизии как <server>_<tool>: ожидаем 6 инструментов.
            expected_tools = {
                f"{prefix}_{tool}"
                for prefix in ("alpha", "beta")
                for tool in (
                    "search_operations",
                    "describe_operation",
                    "invoke_operation",
                )
            }

            def pod1_has_all_tools() -> bool:
                try:
                    return set(_tools_list_names(pod1.base_url)) >= expected_tools
                except (httpx.HTTPError, KeyError):
                    return False

            assert _wait_until(pod1_has_all_tools, 20.0), (
                "pod-1 не отдал агрегированные инструменты: "
                f"{_tools_list_names(pod1.base_url)}"
            )

            # --- 4. убиваем pod-1 (SIGTERM) → pod-2 становится лидером ------------
            pod1.proc.terminate()
            assert pod1.proc.wait(timeout=30) is not None

            def pod2_is_leader() -> bool:
                return rdb.get(LEADER_KEY) == "pod-2"

            assert _wait_until(pod2_is_leader, 15.0), (
                f"лидер не переключился: {rdb.get(LEADER_KEY)!r}"
            )
            # ...и продолжает обслуживать запросы
            assert _wait_until(
                lambda: set(_tools_list_names(pod2.base_url)) >= expected_tools,
                15.0,
            ), "pod-2 не обслуживает tools/list после принятия лидерства"

            # --- 5. новый под синхронизирует состояние из Redis --------------------
            pod3 = track(
                _start(
                    "pod-3",
                    POD_ENTRYPOINT,
                    _free_port(),
                    tmp_path,
                    env=_gateway_env(redis_url, "pod-3"),
                )
            )
            pod3.wait_healthy()
            assert _wait_until(
                lambda: _registry_names(pod3.base_url) == expected,
                10.0,
            ), "pod-3 не восстановил реестр из Redis при старте"

            # --- бюджет сценария ----------------------------------------------------
            elapsed = time.monotonic() - t0
            assert elapsed < E2E_BUDGET_S, f"сценарий занял {elapsed:.1f}s (> {E2E_BUDGET_S}s)"
        finally:
            for handle in reversed(started):
                handle.stop()
            rdb.close()
