"""Валидация конфигурационных примеров в Markdown-доках (неделя 10).

Утилита парсит fenced-блоки ```yaml / ```json из guide-документов, классифицирует
их по содержимому и валидирует против Pydantic-схем:

  * ``mcp_servers``     — JSON-список серверов реестра → :class:`core.config.MCPServerConfig`
                          (схема импортируется из кода, а не дублируется);
  * ``services_policy`` — YAML с ключом ``services:`` → :class:`ServicePolicyList`;
  * ``helm_values``     — YAML-фрагмент values.yaml чарта → :class:`HelmValues`;
  * ``idp_client``      — JSON/YAML регистрации клиента в IdP → :class:`IdPClientRegistration`;
  * ``openapi_spec``    — OpenAPI-спека сервиса → :class:`OpenAPISpec`
                          (+ проверка наличия операции с тегом ``agent``).

Используется ``tests/test_docs_validation.py``: CI-гарантия, что примеры в
ADMIN_GUIDE.md / REGISTRATION_GUIDE.md синтаксически валидны и соответствуют
схемам конфигурации кода (документация не разъезжается с реализацией).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, HttpUrl, ValidationError

from core.config import MCPServerConfig

BlockKind = Literal["mcp_servers", "services_policy", "helm_values", "idp_client", "openapi_spec"]

_SUPPORTED_LANGS = frozenset({"yaml", "json"})

# Открывающий fence + тело (неленивое, до первого закрывающего fence на строке).
_FENCE_RE = re.compile(
    r"^```(?P<lang>[A-Za-z0-9_+-]*)[^\n]*\n(?P<body>.*?)^```[ \t]*$",
    re.MULTILINE | re.DOTALL,
)


class DocsValidationError(ValueError):
    """Синтаксическая ошибка блока или несоответствие схеме.

    Attributes:
        kind: классификация блока (None, если падение до/во время классификации);
        preview: первые 80 символов тела блока — для читаемого сообщения в CI.
    """

    def __init__(self, message: str, *, kind: BlockKind | None = None, preview: str = "") -> None:
        self.kind = kind
        self.preview = preview
        super().__init__(message)


@dataclass(frozen=True)
class CodeBlock:
    """Один fenced-блок с поддержанным языком (yaml/json)."""

    lang: str
    content: str

    @property
    def preview(self) -> str:
        head = " ".join(self.content.split())
        return head[:80] + ("…" if len(head) > 80 else "")


@dataclass(frozen=True)
class ValidatedBlock:
    """Результат валидации: исходный блок + его класс + смодель object."""

    block: CodeBlock
    kind: BlockKind
    model: BaseModel | list[MCPServerConfig]


def extract_code_blocks(markdown_text: str) -> list[CodeBlock]:
    """Извлекает yaml/json fenced-блоки; bash/promql/text/etc. отбрасываются."""
    blocks: list[CodeBlock] = []
    for match in _FENCE_RE.finditer(markdown_text):
        lang = (match.group("lang") or "").lower()
        if lang in _SUPPORTED_LANGS:
            blocks.append(CodeBlock(lang=lang, content=match.group("body")))
    return blocks


# --------------------------------------------------------------------------- #
# Pydantic-схемы конфигурации (зеркала полей — services.yaml / values.yaml)
# --------------------------------------------------------------------------- #


class _Strict(BaseModel):
    """Базовая модель с запретом неизвестных ключей: опечатка в доке = ошибка CI."""

    model_config = ConfigDict(extra="forbid")


class ServicePolicy(_Strict):
    """Запись services.yaml (per-service политики mcp-server/шлюза)."""

    name: str = Field(min_length=1)
    base_url: HttpUrl | None = None
    url: HttpUrl | None = None
    audience: str = ""
    spec_path: str | None = None
    spec_url: str | None = None
    scopes_read: list[str] = Field(default_factory=list)
    scopes_write: list[str] = Field(default_factory=list)
    api_version: str | None = None
    timeout: float = Field(30.0, gt=0)
    max_retries: int = Field(2, ge=0)
    rate_limit_per_minute: int | None = Field(None, gt=0)
    cb_failure_threshold: int = Field(5, ge=1)
    cb_recovery_seconds: float = Field(60.0, gt=0)
    expose_destructive: bool = False


class ServicePolicyList(_Strict):
    services: list[ServicePolicy] = Field(min_length=1)


class HelmImage(_Strict):
    repository: str = ""
    tag: str = ""
    pullPolicy: str = "IfNotPresent"


class HelmService(_Strict):
    type: str = "ClusterIP"
    port: int = Field(8080, gt=0)


class HelmAutoscaling(_Strict):
    enabled: bool = True
    minReplicas: int = Field(1, ge=1)
    maxReplicas: int = Field(2, ge=1)
    targetCPUUtilizationPercentage: int | None = Field(None, gt=0, le=100)
    targetMemoryUtilizationPercentage: int | None = Field(None, gt=0, le=100)


class HelmAuth(_Strict):
    enabled: bool = True
    issuer: str = ""
    audience: str = "mcp-gateway"
    jwksUrl: str = ""
    cacheTtlS: str = "300"


class HelmTokenExchange(_Strict):
    enabled: bool = True
    idpTokenUrl: str = ""
    clientId: str = ""
    cacheTtlS: str = "60"
    timeoutS: str = "5.0"


class HelmServerEntry(_Strict):
    """Элемент config.mcpServers (camelCase — как в values.yaml чарта)."""

    name: str = Field(min_length=1)
    url: HttpUrl
    audience: str = ""
    scopesRead: list[str] = Field(default_factory=list)
    scopesWrite: list[str] = Field(default_factory=list)


class HelmRateLimit(_Strict):
    requests: int = Field(0, ge=0)
    windowS: int = Field(60, gt=0)


class HelmConfig(_Strict):
    logLevel: str = "INFO"
    toolNamespace: Literal["always", "collision"] = "always"
    rateLimit: HelmRateLimit = Field(default_factory=HelmRateLimit)
    auth: HelmAuth = Field(default_factory=HelmAuth)
    tokenExchange: HelmTokenExchange = Field(default_factory=HelmTokenExchange)
    mcpServers: list[HelmServerEntry] = Field(default_factory=list)


class HelmSecret(_Strict):
    create: bool = True
    teClientSecret: str = ""
    existingSecret: str = ""


class HelmStateStore(_Strict):
    mode: str = "memory"


class HelmRedis(_Strict):
    enabled: bool = False
    externalUrl: str = ""


class HelmLeaderElection(_Strict):
    enabled: bool = True


class HelmPdb(_Strict):
    enabled: bool = True
    minAvailable: int = Field(1, ge=1)


class HelmNetworkPolicy(_Strict):
    enabled: bool = True
    ingressFromNamespaces: list[str] = Field(default_factory=list)
    egressMcpServerNamespaces: list[str] = Field(default_factory=list)
    egressIdpCidrs: list[str] = Field(default_factory=list)
    redisExternalCidr: str = ""
    redisExternalPort: int = Field(6379, gt=0)
    metricsFromNamespaces: list[str] = Field(default_factory=list)
    extraEgress: list[dict[str, Any]] = Field(default_factory=list)


class HelmValues(_Strict):
    """Подмножество values.yaml чарта, используемое в примерах документации."""

    replicaCount: int = Field(1, ge=1)
    image: HelmImage = Field(default_factory=HelmImage)
    service: HelmService = Field(default_factory=HelmService)
    stateStore: HelmStateStore = Field(default_factory=HelmStateStore)
    redis: HelmRedis = Field(default_factory=HelmRedis)
    leaderElection: HelmLeaderElection = Field(default_factory=HelmLeaderElection)
    terminationGracePeriodSeconds: int = Field(60, ge=0)
    preStopSleepSeconds: int = Field(10, ge=0)
    pdb: HelmPdb = Field(default_factory=HelmPdb)
    networkPolicy: HelmNetworkPolicy = Field(default_factory=HelmNetworkPolicy)
    resources: dict[str, dict[str, str]] = Field(default_factory=dict)
    probes: dict[str, Any] = Field(default_factory=dict)
    autoscaling: HelmAutoscaling = Field(default_factory=HelmAutoscaling)
    podSecurityContext: dict[str, int] = Field(default_factory=dict)
    secret: HelmSecret = Field(default_factory=HelmSecret)
    config: HelmConfig = Field(default_factory=HelmConfig)


class IdPClientRegistration(_Strict):
    """Регистрация/доверенности клиента обмена в IdP (пример из guide)."""

    client_id: str = Field(min_length=1)
    audiences: list[str] = Field(min_length=1)
    scopes: list[str] = Field(min_length=1)


class OpenAPIInfo(_Strict):
    title: str = Field(min_length=1)
    version: str = Field(min_length=1)
    description: str | None = None  # в реальных спеках почти всегда присутствует


class OpenAPISpec(_Strict):
    """Минимальная схема OpenAPI-спеки сервиса из примеров документации."""

    openapi: str = Field(pattern=r"^3[\.\d]*")
    info: OpenAPIInfo
    servers: list[dict[str, Any]] = Field(default_factory=list)
    paths: dict[str, Any] = Field(min_length=1)


_HELM_TOP_LEVEL_KEYS = frozenset(HelmValues.model_fields)

_MODELS: dict[BlockKind, type[BaseModel]] = {
    "services_policy": ServicePolicyList,
    "helm_values": HelmValues,
    "idp_client": IdPClientRegistration,
    "openapi_spec": OpenAPISpec,
}


# --------------------------------------------------------------------------- #
# Парсинг / классификация / валидация
# --------------------------------------------------------------------------- #


def _load(block: CodeBlock) -> Any:
    """Парсит тело блока (json/yaml); кидает DocsValidationError на синтаксисе."""
    try:
        data = json.loads(block.content) if block.lang == "json" else yaml.safe_load(block.content)
    except (json.JSONDecodeError, yaml.YAMLError) as exc:
        raise DocsValidationError(
            f"синтаксическая ошибка ({block.lang}): {exc}", preview=block.preview
        ) from exc
    if not isinstance(data, (dict, list)):
        raise DocsValidationError(
            "блок не является ни словарём, ни списком (ожидался конфиг)",
            preview=block.preview,
        )
    return data


def _classify(data: Any, block: CodeBlock) -> BlockKind:
    if isinstance(data, list):
        if data and all(
            isinstance(item, dict) and "name" in item and "url" in item for item in data
        ):
            return "mcp_servers"
        raise DocsValidationError(
            "JSON-список не похож на реестр серверов (нужны поля name+url у каждого элемента)",
            preview=block.preview,
        )
    if "services" in data:
        return "services_policy"
    if "client_id" in data:
        return "idp_client"
    if "openapi" in data or "paths" in data:
        return "openapi_spec"
    if data and data.keys() <= _HELM_TOP_LEVEL_KEYS:
        return "helm_values"
    raise DocsValidationError(
        f"не удалось классифицировать блок (верхний уровень: {sorted(data)[:6]})",
        preview=block.preview,
    )


def _format_validation_errors(exc: ValidationError) -> str:
    return "; ".join(
        f"{'.'.join(str(part) for part in err['loc'])}: {err['msg']}" for err in exc.errors()
    )


def validate_block(block: CodeBlock) -> ValidatedBlock:
    """Классифицирует и валидирует один блок; кидает DocsValidationError."""
    data = _load(block)
    kind = _classify(data, block)
    try:
        if kind == "mcp_servers":
            model: BaseModel | list[MCPServerConfig] = [
                MCPServerConfig.model_validate(item) for item in data
            ]
        else:
            model = _MODELS[kind].model_validate(data)
    except ValidationError as exc:
        raise DocsValidationError(
            f"несоответствие схеме ({kind}): {_format_validation_errors(exc)}",
            kind=kind,
            preview=block.preview,
        ) from exc
    return ValidatedBlock(block=block, kind=kind, model=model)


def validate_document(markdown_text: str) -> list[ValidatedBlock]:
    """Валидирует все yaml/json блоки документа; кидает на первом проблемном."""
    return [validate_block(block) for block in extract_code_blocks(markdown_text)]


def has_agent_tagged_operation(spec: OpenAPISpec) -> bool:
    """Есть ли в спеке хотя бы одна операция с тегом ``agent`` (контракт route maps)."""
    for path_item in spec.paths.values():
        if not isinstance(path_item, dict):
            continue
        for method, operation in path_item.items():
            if method.startswith("x-") or not isinstance(operation, dict):
                continue
            tags = operation.get("tags") or []
            if "agent" in tags:
                return True
    return False
