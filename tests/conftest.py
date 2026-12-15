"""Общие фикстуры: OpenAPI-спека и эфемерная RSA-пара для JWT-тестов.

Ключи генерируются в рантайме (cryptography) — зафиксированных приватных
ключей в репозитории нет, detect-secrets их не палит. JWK строится из
открытой степени по RFC 7517 (n/e — base64url без padding).
"""

import base64
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import jwt as pyjwt
import pytest
import yaml
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey

FIXTURES_DIR = Path(__file__).parent / "fixtures"
SPEC_PATH = FIXTURES_DIR / "gateway_spec.yaml"

TEST_KID = "test-key-1"
TEST_ISSUER = "https://idp.test"
TEST_AUDIENCE = "mcp-gateway"


def _b64url(value: int) -> str:
    length = (value.bit_length() + 7) // 8
    return base64.urlsafe_b64encode(value.to_bytes(length, "big")).decode().rstrip("=")


@pytest.fixture(scope="session")
def rsa_keypair() -> RSAPrivateKey:
    """Эфемерная RSA-пара «IdP» (2048 бит — компромисс скорость/тест)."""
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture(scope="session")
def other_rsa_keypair() -> RSAPrivateKey:
    """Вторая пара — для проверки чужой подписи."""
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture
def jwk(rsa_keypair: RSAPrivateKey) -> dict[str, Any]:
    numbers = rsa_keypair.public_key().public_numbers()
    return {
        "kty": "RSA",
        "kid": TEST_KID,
        "use": "sig",
        "alg": "RS256",
        "n": _b64url(numbers.n),
        "e": _b64url(numbers.e),
    }


@pytest.fixture
def jwks(jwk: dict[str, Any]) -> dict[str, Any]:
    return {"keys": [jwk]}


@pytest.fixture
def make_token(rsa_keypair: RSAPrivateKey) -> Callable[..., str]:
    """Фабрика JWT: валидный токен по умолчанию + переопределение claims."""

    def _make(claims: dict[str, Any] | None = None) -> str:
        payload: dict[str, Any] = {
            "iss": TEST_ISSUER,
            "aud": TEST_AUDIENCE,
            "sub": "user-42",
            "client_id": "agent-x",
            "scopes": ["orders.read"],
            "iat": int(time.time()),
            "exp": int(time.time()) + 300,
        }
        payload.update(claims or {})
        return pyjwt.encode(payload, rsa_keypair, algorithm="RS256", headers={"kid": TEST_KID})

    return _make


@pytest.fixture
def fixture_spec() -> dict[str, Any]:
    """Тестовая спека внутренних сервисов (yaml)."""
    raw = SPEC_PATH.read_text(encoding="utf-8")
    spec: dict[str, Any] = yaml.safe_load(raw)
    return spec
