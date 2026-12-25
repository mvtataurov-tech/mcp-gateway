"""Статические проверки Helm-чарта; рендер проверяется, если установлен helm."""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

from core.config import Settings

CHART = Path(__file__).resolve().parent.parent / "helm" / "mcp-gateway"
BASE = [
    "secret.teClientSecret=s3cr3t",
    "networkPolicy.egressIdpCidrs={10.0.0.0/8}",
]
EMBEDDED = ["stateStore.mode=redis", "redis.enabled=true"]
EXTERNAL = ["stateStore.mode=redis", "redis.externalUrl=redis://u:pw@redis:6379/0"]


def test_every_chart_env_var_is_a_setting() -> None:
    """Переименованная переменная молча игнорируется приложением."""
    text = (CHART / "templates" / "deployment.yaml").read_text(encoding="utf-8")
    names = set(re.findall(r"- name: MCP_GW_([A-Z0-9_]+)", text))
    assert {"STATE_STORE_MODE", "POD_ID", "SESSION_SECRET"} <= names
    assert {name.lower() for name in names} <= set(Settings.model_fields)


def render(*values: str) -> subprocess.CompletedProcess[str]:
    helm = shutil.which("helm")
    if helm is None:
        pytest.skip("helm не установлен")
    args = [helm, "template", "mcp-gateway", str(CHART)]
    for value in values:
        args += ["--set", value]
    return subprocess.run(args, capture_output=True, text=True, check=False)


def manifests(*values: str) -> list[dict]:
    result = render(*values)
    assert result.returncode == 0, result.stderr
    return [doc for doc in yaml.safe_load_all(result.stdout) if doc]


@pytest.mark.parametrize(
    ("values", "message"),
    [
        (BASE[1:], "teClientSecret"),
        ([*BASE[1:], "secret.teClientSecret=change-me"], "teClientSecret"),
        (BASE[:1], "egressIdpCidrs"),
        ([*BASE, *EXTERNAL], "redisExternalCidr"),
        ([*BASE, "stateStore.mode=redis"], "redis.externalUrl"),
    ],
)
def test_unsafe_values_are_rejected(values: list[str], message: str) -> None:
    result = render(*values)
    assert result.returncode != 0
    assert message in result.stderr


def test_existing_secret_is_never_overwritten() -> None:
    docs = manifests(BASE[1], "secret.existingSecret=external")
    assert not [d for d in docs if d["kind"] == "Secret"]


def test_gateway_selectors_do_not_match_redis() -> None:
    docs = manifests(*BASE, *EMBEDDED)
    by_key = {(d["kind"], d["metadata"]["name"]): d for d in docs}
    gateway = by_key["Service", "mcp-gateway"]["spec"]["selector"]
    redis = by_key["Deployment", "mcp-gateway-redis-store"]["spec"]["template"]
    assert not gateway.items() <= redis["metadata"]["labels"].items()
    policy = by_key["NetworkPolicy", "mcp-gateway"]["spec"]["podSelector"]["matchLabels"]
    assert not policy.items() <= redis["metadata"]["labels"].items()
    assert ("NetworkPolicy", "mcp-gateway-redis") in by_key
    assert ("ConfigMap", "mcp-gateway") not in by_key


def test_rendered_env_is_accepted_by_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    """Значения по умолчанию должны парситься приложением (Helm любит 1.048576e+06)."""
    deployment = next(d for d in manifests(*BASE) if d["kind"] == "Deployment")
    for env in deployment["spec"]["template"]["spec"]["containers"][0]["env"]:
        if "value" in env:
            monkeypatch.setenv(env["name"], env["value"])
    settings = Settings(_env_file=None)
    assert settings.max_payload_bytes == 1_048_576
    assert settings.mcp_servers[0].scopes_read == ["fs.read"]
