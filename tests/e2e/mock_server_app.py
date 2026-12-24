"""Uvicorn-entrypoint для MockMCPServer в E2E-тестах.

Каждый инстанс поднимается на своём порту и эмулирует отдельный
downstream MCP-сервер (tools/list отдаёт meta-tools мока).

Запуск::

    python tests/e2e/mock_server_app.py --port 9001
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
for _p in (str(REPO_ROOT), str(REPO_ROOT / "tests")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import uvicorn  # noqa: E402
from mock_mcp_server import MockMCPServer  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser(description="mock MCP server (E2E)")
    parser.add_argument("--port", type=int, required=True)
    args = parser.parse_args()
    server = MockMCPServer(session_id=f"e2e-{args.port}")
    uvicorn.run(server.app, host="127.0.0.1", port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
