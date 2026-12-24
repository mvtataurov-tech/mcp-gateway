"""Mock IdP для E2E-стенда mcp-gateway.

Эндпоинты:
  * GET  /healthz                — liveness;
  * GET  /.well-known/jwks.json  — JWKS (RSA-ключ генерируется на старте);
  * POST /oauth2/token           — два grant'а:
        - client_credentials → JWT агента (aud = audience | mcp-gateway);
        - urn:ietf:params:oauth:grant-type:token-exchange → обменный токен
          (RFC 8693): валидирует client auth, пишет запись в журнал обменов;
  * GET  /test/exchanges         — журнал обменов (для проверок e2e_test.py).

Журнал хранит subject_sha256 (не сам subject_token), чтобы тест мог доказать,
что обмен выполнен именно с токеном агента, не раскрывая токен в отчётах.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa

PORT = int(os.environ.get("MOCK_IDP_PORT", "8080"))
ISSUER = os.environ.get("MOCK_IDP_ISSUER", "https://idp.e2e.local")
CLIENT_ID = os.environ.get("MOCK_IDP_CLIENT_ID", "e2e-client")
CLIENT_SECRET = os.environ.get("MOCK_IDP_CLIENT_SECRET", "e2e-secret")
TOKEN_TTL_S = int(os.environ.get("MOCK_IDP_TOKEN_TTL_S", "300"))

TOKEN_EXCHANGE_GRANT = "urn:ietf:params:oauth:grant-type:token-exchange"
ACCESS_TOKEN_TYPE = "urn:ietf:params:oauth:token-type:access_token"
KID = "e2e-key-1"

# --- RSA-ключ (генерируется на старте; JWKS отдаётся по URL) -------------------
_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


_nums = _KEY.public_key().public_numbers()
_n_bytes = (_nums.n.bit_length() + 7) // 8
JWKS = {
    "keys": [
        {
            "kty": "RSA",
            "use": "sig",
            "alg": "RS256",
            "kid": KID,
            "n": _b64url(_nums.n.to_bytes(_n_bytes, "big")),
            "e": _b64url(_nums.e.to_bytes(3, "big")),
        }
    ]
}

# --- журнал обменов ------------------------------------------------------------
_EXCHANGES: list[dict] = []
_LOCK = threading.Lock()


def mint_token(audience: str, scopes: list[str]) -> str:
    now = int(time.time())
    claims = {
        "iss": ISSUER,
        "aud": audience,
        "sub": "ai-agent",
        "iat": now,
        "nbf": now,
        "exp": now + TOKEN_TTL_S,
        "jti": uuid.uuid4().hex,
        "scope": " ".join(scopes),
        "client_id": CLIENT_ID,
    }
    return jwt.encode(claims, _KEY, algorithm="RS256", headers={"kid": KID, "typ": "at+jwt"})


class IdpHandler(BaseHTTPRequestHandler):
    # --- helpers ---------------------------------------------------------------

    def _send(self, status: int, payload: dict | list) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _form_params(self) -> dict[str, list[str]]:
        length = int(self.headers.get("content-length") or 0)
        raw = self.rfile.read(length) if length else b""
        ctype = (self.headers.get("content-type") or "").lower()
        if "application/json" in ctype:
            try:
                data = json.loads(raw.decode("utf-8"))
                return {k: [str(v)] for k, v in data.items()}
            except (json.JSONDecodeError, UnicodeDecodeError):
                return {}
        return parse_qs(raw.decode("utf-8"), keep_blank_values=True)

    def _client_authenticated(self, params: dict[str, list[str]]) -> bool:
        """Client secret: HTTP Basic или client_secret_post."""
        auth = self.headers.get("authorization", "")
        if auth.lower().startswith("basic "):
            try:
                decoded = base64.b64decode(auth[6:]).decode("utf-8")
                cid, _, secret = decoded.partition(":")
                return cid == CLIENT_ID and secret == CLIENT_SECRET
            except (ValueError, UnicodeDecodeError):
                return False
        got_id = (params.get("client_id") or [""])[0]
        got_secret = (params.get("client_secret") or [""])[0]
        return got_id == CLIENT_ID and got_secret == CLIENT_SECRET

    # --- routes ------------------------------------------------------------------

    def do_GET(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        if path == "/healthz":
            self._send(200, {"status": "ok"})
        elif path == "/.well-known/jwks.json":
            self._send(200, JWKS)
        elif path == "/test/exchanges":
            with _LOCK:
                snapshot = list(_EXCHANGES)
            self._send(200, {"exchanges": snapshot})
        else:
            self._send(404, {"error": "not_found", "path": path})

    def do_POST(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        if path != "/oauth2/token":
            self._send(404, {"error": "not_found", "path": path})
            return

        params = self._form_params()
        grant = (params.get("grant_type") or [""])[0]

        if grant == "client_credentials":
            audience = (params.get("audience") or ["mcp-gateway"])[0]
            scope_raw = (params.get("scope") or [""])[0]
            scopes = scope_raw.split() if scope_raw else []
            self._send(
                200,
                {
                    "access_token": mint_token(audience, scopes),
                    "token_type": "Bearer",
                    "expires_in": TOKEN_TTL_S,
                    "scope": scope_raw,
                },
            )
            return

        if grant == TOKEN_EXCHANGE_GRANT:
            if not self._client_authenticated(params):
                self._send(401, {"error": "invalid_client"})
                return
            subject_token = (params.get("subject_token") or [""])[0]
            audience = (params.get("audience") or [""])[0]
            scope_raw = (params.get("scope") or [""])[0]
            scopes = scope_raw.split() if scope_raw else []
            with _LOCK:
                _EXCHANGES.append(
                    {
                        "ts": time.time(),
                        "client_id": CLIENT_ID,
                        "audience": audience,
                        "scopes": scopes,
                        "subject_sha256": hashlib.sha256(subject_token.encode()).hexdigest(),
                    }
                )
            self._send(
                200,
                {
                    "access_token": mint_token(audience or "api://demo", scopes),
                    "issued_token_type": ACCESS_TOKEN_TYPE,
                    "token_type": "Bearer",
                    "expires_in": TOKEN_TTL_S,
                    "scope": scope_raw,
                },
            )
            return

        self._send(400, {"error": "unsupported_grant_type", "grant_type": grant})

    def log_message(self, fmt: str, *args) -> None:  # тихий доступ-лог
        pass


if __name__ == "__main__":
    server = ThreadingHTTPServer(("0.0.0.0", PORT), IdpHandler)
    print(f"mock-idp listening on :{PORT} (issuer={ISSUER})", flush=True)
    server.serve_forever()
