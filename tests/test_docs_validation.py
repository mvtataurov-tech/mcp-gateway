"""Unit-тесты утилиты docs_validation + CI-gate на реальные guide-документы.

Две части:
  1. Юнит-тесты всех веток tests/docs_validation.py (извлечение, классификация,
     синтаксис, несоответствие схемам) — вклад в 100% покрытие утилит;
  2. Интеграционные тесты: все yaml/json блоки ADMIN_GUIDE.md и
     REGISTRATION_GUIDE.md валидируются против Pydantic-схем (реестр — прямо
     core.config.MCPServerConfig), т.е. документация не разъезжается с кодом.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from docs_validation import (
    CodeBlock,
    DocsValidationError,
    HelmValues,
    IdPClientRegistration,
    OpenAPISpec,
    ServicePolicyList,
    ValidatedBlock,
    extract_code_blocks,
    has_agent_tagged_operation,
    validate_block,
    validate_document,
)

from core.config import MCPServerConfig

DOCS_DIR = Path(__file__).resolve().parents[1] / "docs"
ADMIN_GUIDE = DOCS_DIR / "ADMIN_GUIDE.md"
REGISTRATION_GUIDE = DOCS_DIR / "REGISTRATION_GUIDE.md"

# --- фикстуры-блоки ----------------------------------------------------------

MCP_SERVERS_JSON = """[
  {
    "name": "notifications",
    "url": "http://notifications-mcp.mcp-system.svc.cluster.local:8080/mcp",
    "audience": "api://notifications",
    "scopes_read": ["notifications.read"],
    "scopes_write": ["notifications.write"]
  }
]"""

SERVICES_YAML = """
services:
  - name: notifications
    base_url: https://notifications.internal.example
    audience: api://notifications
    scopes_read: ["notifications.read"]
    expose_destructive: false
"""

HELM_VALUES_YAML = """
replicaCount: 2
image:
  repository: ghcr.io/mvtataurov-tech/mcp-gateway
config:
  mcpServers:
    - name: notifications
      url: http://notifications-mcp:8080/mcp
"""

IDP_CLIENT_JSON = """
{
  "client_id": "mcp-gateway",
  "audiences": ["api://notifications"],
  "scopes": ["notifications.read", "notifications.write"]
}
"""

OPENAPI_YAML_AGENT = """
openapi: "3.1.0"
info:
  title: Notifications API
  version: "1.0.0"
servers:
  - url: https://notifications.internal.example
paths:
  /notifications:
    get:
      operationId: listNotifications
      tags: [agent]
      responses:
        "200":
          description: ok
"""

OPENAPI_YAML_NO_AGENT = OPENAPI_YAML_AGENT.replace("      tags: [agent]\n", "")


# --- 1. извлечение блоков ------------------------------------------------------


def test_extract_code_blocks_filters_languages_and_keeps_order() -> None:
    md = (
        "# Doc\n\n```bash\necho hi\n```\n\n"
        "```yaml\nservices: []\n```\n\n"
        "```promql\nrate(x[5m])\n```\n\n"
        "```json\n[]\n```\n\n````\nplain\n```\n"
    )
    blocks = extract_code_blocks(md)
    assert [b.lang for b in blocks] == ["yaml", "json"]
    assert blocks[0].content.strip() == "services: []"


def test_extract_code_blocks_empty_document() -> None:
    assert extract_code_blocks("# Doc\n\n```bash\necho\n```\n") == []


def test_code_block_preview_truncates_and_marks() -> None:
    short = CodeBlock(lang="yaml", content="a: 1")
    long = CodeBlock(lang="yaml", content="x" * 200)
    assert short.preview == "a: 1"
    assert long.preview.endswith("…") and len(long.preview) == 81


# --- 2. классификация + валидация поkind ---------------------------------------


def test_validate_block_mcp_servers_uses_core_schema() -> None:
    result = validate_block(CodeBlock(lang="json", content=MCP_SERVERS_JSON))
    assert result.kind == "mcp_servers"
    assert isinstance(result.model, list)
    assert all(isinstance(item, MCPServerConfig) for item in result.model)
    assert result.model[0].audience == "api://notifications"


def test_validate_block_services_policy() -> None:
    result = validate_block(CodeBlock(lang="yaml", content=SERVICES_YAML))
    assert result.kind == "services_policy"
    assert isinstance(result.model, ServicePolicyList)
    policy = result.model.services[0]
    assert policy.name == "notifications"
    assert policy.expose_destructive is False  # default
    assert policy.timeout == 30.0  # default


def test_validate_block_helm_values() -> None:
    result = validate_block(CodeBlock(lang="yaml", content=HELM_VALUES_YAML))
    assert result.kind == "helm_values"
    assert isinstance(result.model, HelmValues)
    assert result.model.replicaCount == 2
    assert result.model.config.mcpServers[0].name == "notifications"


def test_validate_block_idp_client() -> None:
    result = validate_block(CodeBlock(lang="json", content=IDP_CLIENT_JSON))
    assert result.kind == "idp_client"
    assert isinstance(result.model, IdPClientRegistration)
    assert result.model.audiences == ["api://notifications"]


def test_validate_block_openapi_spec_and_agent_tag() -> None:
    with_agent = validate_block(CodeBlock(lang="yaml", content=OPENAPI_YAML_AGENT))
    without_agent = validate_block(CodeBlock(lang="yaml", content=OPENAPI_YAML_NO_AGENT))
    assert with_agent.kind == "openapi_spec"
    spec = with_agent.model
    assert isinstance(spec, OpenAPISpec)
    assert has_agent_tagged_operation(spec) is True
    assert has_agent_tagged_operation(without_agent.model) is False  # type: ignore[arg-type]


def test_has_agent_tagged_operation_skips_non_dict_entries() -> None:
    spec = OpenAPISpec.model_validate(
        {
            "openapi": "3.1.0",
            "info": {"title": "t", "version": "1"},
            "paths": {
                "/summary": "описание пути (не dict)",
                "/x-internal": {"description": "расширение"},
                "/ping": {"get": {"tags": ["ops"]}},
            },
        }
    )
    assert has_agent_tagged_operation(spec) is False


# --- 3. ветки ошибок -------------------------------------------------------------


def test_syntax_error_json_raises() -> None:
    with pytest.raises(DocsValidationError, match="синтаксическая ошибка"):
        validate_block(CodeBlock(lang="json", content='{"broken": '))


def test_syntax_error_yaml_raises() -> None:
    with pytest.raises(DocsValidationError, match="синтаксическая ошибка"):
        validate_block(CodeBlock(lang="yaml", content="key: [unclosed\nother: :\n"))


def test_scalar_block_raises() -> None:
    with pytest.raises(DocsValidationError, match="ни словарём, ни списком"):
        validate_block(CodeBlock(lang="yaml", content="просто строка\n"))


def test_unclassifiable_block_raises() -> None:
    with pytest.raises(DocsValidationError, match="не удалось классифицировать"):
        validate_block(CodeBlock(lang="yaml", content="foo: bar\n"))


def test_json_list_without_name_url_raises_classification_error() -> None:
    with pytest.raises(DocsValidationError, match="реестр серверов"):
        validate_block(CodeBlock(lang="json", content='[{"title": "x"}]'))


def test_empty_dict_raises() -> None:
    with pytest.raises(DocsValidationError):
        validate_block(CodeBlock(lang="yaml", content="{}\n"))


def test_schema_mismatch_services_policy_raises_with_kind() -> None:
    bad = "services:\n  - name: notifications\n    timeout: 0\n"
    with pytest.raises(DocsValidationError) as excinfo:
        validate_block(CodeBlock(lang="yaml", content=bad))
    assert excinfo.value.kind == "services_policy"
    assert "timeout" in str(excinfo.value)


def test_schema_mismatch_mcp_servers_raises() -> None:
    bad = '[{"name": "x", "url": "не-url"}]'
    with pytest.raises(DocsValidationError, match="несоответствие схеме"):
        validate_block(CodeBlock(lang="json", content=bad))


def test_unknown_top_level_key_in_helm_values_raises() -> None:
    bad = "replicaCount: 1\nimag: опечатка\n"
    with pytest.raises(DocsValidationError, match="не удалось классифицировать"):
        validate_block(CodeBlock(lang="yaml", content=bad))


# --- 4. интеграционные тесты на реальные документы ---------------------------------


def _kinds(results: list[ValidatedBlock]) -> set[str]:
    return {item.kind for item in results}


def test_admin_guide_examples_are_valid() -> None:
    assert ADMIN_GUIDE.exists(), f"нет файла {ADMIN_GUIDE}"
    results = validate_document(ADMIN_GUIDE.read_text(encoding="utf-8"))
    kinds = _kinds(results)
    # guide обязан содержать все три класса примеров — иначе тест ничего не ловит
    assert {"helm_values", "services_policy", "mcp_servers"} <= kinds
    for item in results:
        assert isinstance(item, ValidatedBlock)


def test_registration_guide_examples_are_valid() -> None:
    assert REGISTRATION_GUIDE.exists(), f"нет файла {REGISTRATION_GUIDE}"
    results = validate_document(REGISTRATION_GUIDE.read_text(encoding="utf-8"))
    kinds = _kinds(results)
    assert {"openapi_spec", "services_policy", "mcp_servers", "idp_client"} <= kinds
    # как минимум одна OpenAPI-спека из guide публикует операции с тегом agent
    specs = [item.model for item in results if item.kind == "openapi_spec"]
    assert any(has_agent_tagged_operation(spec) for spec in specs)  # type: ignore[arg-type]


def test_validate_document_returns_validated_blocks() -> None:
    results = validate_document(ADMIN_GUIDE.read_text(encoding="utf-8"))
    assert len(results) == len(extract_code_blocks(ADMIN_GUIDE.read_text(encoding="utf-8")))
    assert all(item.model is not None for item in results)
