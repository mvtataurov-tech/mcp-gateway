"""E2E: two real ``main:app`` pods sharing one Redis.

Infrastructure: Redis (testcontainers), two mock MCP servers and the gateway
pods as subprocesses. Scenario (budget < 60 s):
  1. both pods list the same namespaced tools and exactly one is the leader;
  2. rate-limit counters are shared between the pods;
  3. invalidation on the follower is followed by a fresh shared list;
  4. SIGTERM to the leader → the other pod takes over and keeps serving;
  5. a freshly started pod serves the same tools.

Run: ``make test-e2e``. Skipped in an ordinary pytest run (see tests/conftest.py).
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path

import httpx
import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
MOCK_ENTRYPOINT = REPO_ROOT / "tests" / "e2e" / "mock_server_app.py"

SNAPSHOT_KEY = "mcp-gw:tools:__snapshot__"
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
    command: list[str],
    port: int,
    log_dir: Path,
    env: dict[str, str] | None = None,
) -> ProcessHandle:
    full_env = {**os.environ, "PYTHONPATH": str(REPO_ROOT), **(env or {})}
    log = (log_dir / f"{name}.log").open("w")
    proc = subprocess.Popen(
        [sys.executable, *command, "--port", str(port)],
        cwd=str(REPO_ROOT),
        env=full_env,
        stdout=log,
        stderr=subprocess.STDOUT,
    )
    return ProcessHandle(name, proc, port)


def _gateway_env(redis_url: str, pod_id: str, servers: str) -> dict[str, str]:
    return {
        "MCP_GW_STATE_STORE_MODE": "redis",
        "MCP_GW_REDIS_URL": redis_url,
        "MCP_GW_POD_ID": pod_id,
        "MCP_GW_MCP_SERVERS": servers,
        "MCP_GW_AUTH_ENABLED": "false",
        "MCP_GW_TOKEN_EXCHANGE_ENABLED": "false",
        "MCP_GW_ADMIN_TOKEN": "e2e-admin",
        "MCP_GW_RATE_LIMIT_REQUESTS": "200",
        "MCP_GW_TOOL_CACHE_REFRESH_INTERVAL_S": "1",
        "MCP_GW_LOG_LEVEL": "WARNING",
    }


def _rpc(base_url: str, method: str, **headers: str) -> httpx.Response:
    return httpx.post(
        base_url + "/mcp",
        json={"jsonrpc": "2.0", "id": "e2e", "method": method},
        headers=headers,
        timeout=10.0,
    )


def _tools(base_url: str) -> set[str]:
    result = _rpc(base_url, "tools/list").json().get("result") or {}
    return {tool["name"] for tool in result.get("tools", [])}


def _is_leader(pod: ProcessHandle) -> bool:
    metrics = httpx.get(pod.base_url + "/metrics", timeout=5.0).text
    return f'mcp_gateway_is_leader{{pod="{pod.name}"}} 1.0' in metrics


EXPECTED = {
    f"{server}_{tool}"
    for server in ("alpha", "beta")
    for tool in ("search_operations", "describe_operation", "invoke_operation")
}


def test_two_pods_share_state_through_redis(tmp_path: Path) -> None:
    pytest.importorskip("redis")
    try:
        from testcontainers.redis import RedisContainer
    except ImportError:  # pragma: no cover - depends on installed extras
        pytest.skip("testcontainers not installed (pip install -e '.[e2e]')")
    import redis as redis_lib

    started: list[ProcessHandle] = []
    t0 = time.monotonic()

    with RedisContainer("redis:7-alpine") as container:
        host = container.get_container_host_ip()
        port = int(container.get_exposed_port(6379))
        redis_url = f"redis://{host}:{port}/0"
        rdb = redis_lib.Redis(host=host, port=port, decode_responses=True)

        try:
            servers = []
            for name in ("alpha", "beta"):
                mock_port = _free_port()
                started.append(_start(f"mock-{name}", [str(MOCK_ENTRYPOINT)], mock_port, tmp_path))
                assert _wait_until(
                    lambda p=mock_port: _status(f"http://127.0.0.1:{p}/healthz") is not None, 20.0
                )
                servers.append({"name": name, "url": f"http://127.0.0.1:{mock_port}/mcp"})
            servers_json = json.dumps(servers)

            def start_pod(pod_id: str) -> ProcessHandle:
                pod = _start(
                    pod_id,
                    ["-m", "uvicorn", "main:app", "--host", "127.0.0.1"],
                    _free_port(),
                    tmp_path,
                    env=_gateway_env(redis_url, pod_id, servers_json),
                )
                started.append(pod)
                pod.wait_healthy()
                return pod

            pods = [start_pod("pod-1"), start_pod("pod-2")]

            # 1. same tools everywhere, one leader, a shared snapshot in Redis
            for pod in pods:
                assert _wait_until(lambda p=pod: _tools(p.base_url) == EXPECTED, 20.0)
            assert _wait_until(lambda: sum(map(_is_leader, pods)) == 1, 15.0)
            assert _wait_until(lambda: rdb.exists(SNAPSHOT_KEY) == 1, 10.0)
            leader, follower = sorted(pods, key=_is_leader, reverse=True)

            # 2. one rate-limit budget for both pods
            codes = [
                _rpc(pod.base_url, "resources/list", **{"x-mcp-server": "alpha"}).status_code
                for _ in range(110)
                for pod in pods
            ]
            assert codes.count(429) == 20

            # 3. invalidation on the follower
            response = httpx.post(
                follower.base_url + "/admin/invalidate-cache",
                headers={"x-admin-token": "e2e-admin"},
                timeout=5.0,
            )
            assert response.status_code == 200
            assert _wait_until(lambda: rdb.exists(SNAPSHOT_KEY) == 1, 10.0)
            assert _tools(follower.base_url) == EXPECTED

            # 4. the leader goes away
            leader.stop()
            assert _wait_until(lambda: _is_leader(follower), 15.0)
            assert _tools(follower.base_url) == EXPECTED

            # 5. a new pod joins
            newcomer = start_pod("pod-3")
            assert _wait_until(lambda: _tools(newcomer.base_url) == EXPECTED, 15.0)

            assert time.monotonic() - t0 < E2E_BUDGET_S
        finally:
            for handle in reversed(started):
                handle.stop()
            rdb.close()
