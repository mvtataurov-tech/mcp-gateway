"""Demo backend для E2E-стенда: минимальный внутренний REST-сервис.

Цель вызовов invoke_operation из тестовой OpenAPI-спеки:
  * GET /healthz      — liveness;
  * GET /pets         — список питомцев (operationId: listPets);
  * GET /pets/<id>    — один питомец или 404 (operationId: getPet).

Только stdlib — ни одной зависимости в образе.
"""

from __future__ import annotations

import json
import re
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

PETS: dict[int, dict] = {
    1: {"id": 1, "name": "Rex", "species": "dog", "age": 3},
    2: {"id": 2, "name": "Mury", "species": "cat", "age": 5},
}

_PET_RE = re.compile(r"^/pets/(\d+)$")


class BackendHandler(BaseHTTPRequestHandler):
    def _send(self, status: int, payload: dict | list) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        path = urlparse(self.path).path.rstrip("/") or "/"
        if path == "/healthz":
            self._send(200, {"status": "ok"})
            return
        if path == "/pets":
            self._send(200, {"pets": list(PETS.values())})
            return
        match = _PET_RE.match(path)
        if match:
            pet = PETS.get(int(match.group(1)))
            if pet is not None:
                self._send(200, pet)
            else:
                self._send(404, {"error": "not_found", "pet_id": int(match.group(1))})
            return
        self._send(404, {"error": "not_found", "path": path})

    def log_message(self, fmt: str, *args) -> None:
        pass


if __name__ == "__main__":
    server = ThreadingHTTPServer(("0.0.0.0", 8080), BackendHandler)
    print("demo-backend listening on :8080", flush=True)
    server.serve_forever()
