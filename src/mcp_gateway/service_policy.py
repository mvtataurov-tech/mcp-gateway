"""Per-service auth policy: кому какой токен и с какими scopes.

Политики описываются YAML-конфигурацией (MCP_SERVICES_CONFIG_PATH):

.. code-block:: yaml

    services:
      - name: billing
        base_url: https://billing.internal.example
        audience: api://billing       # aud обменного токена для сервиса
        spec_path: specs/billing.openapi.yaml
        scopes_read: [billing.read]   # GET/HEAD → эти scopes
        scopes_write: [billing.write] # остальные методы → эти scopes
        api_version: "2024-11-01"     # скрытый заголовок X-API-Version
        timeout: 20.0
        max_retries: 2
        rate_limit_per_minute: 120    # override глобального MCP_RATE_LIMIT_RPM
        cb_failure_threshold: 5
        cb_recovery_seconds: 60.0
        expose_destructive: false     # DELETE не публикуется как tool

Секретов в политике нет — только audience/scopes/URL и параметры устойчивости.
"""

import logging
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

logger = logging.getLogger(__name__)

_READ_METHODS = frozenset({"GET", "HEAD"})

# FIX(N12): имя сервиса — без /, пробелов и .. (используется как prefix mount
# и namespace rate limit); допустимы буквы/цифры/_/-, первый символ — буква/цифра.
_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")


@dataclass(frozen=True)
class ServicePolicy:
    """Политика одного downstream-сервиса."""

    name: str
    base_url: str
    audience: str
    spec_path: str | None = None
    spec_url: str | None = None
    scopes_read: tuple[str, ...] = ("read",)
    scopes_write: tuple[str, ...] = ("write",)
    timeout: float = 30.0
    max_retries: int = 2
    cb_failure_threshold: int = 5
    cb_recovery_seconds: float = 30.0
    # Destructive-операции (DELETE с тегом agent) не публикуются как tools,
    # пока флаг не включён явно в политике сервиса.
    expose_destructive: bool = False
    # Per-service override глобального rate limit; None → MCP_RATE_LIMIT_RPM.
    rate_limit_per_minute: int | None = None
    # Значение скрытого заголовка X-API-Version (None → заголовок не ставим).
    api_version: str | None = None

    def scopes_for_method(self, method: str) -> tuple[str, ...]:
        """Read- scopes для GET/HEAD, write — для остальных."""
        if method.upper() in _READ_METHODS:
            return self.scopes_read
        return self.scopes_write


def _as_tuple(value: Any, default: tuple[str, ...]) -> tuple[str, ...]:
    if isinstance(value, list) and value:
        return tuple(str(item) for item in value)
    return default


def _validate_policy(policy: ServicePolicy) -> None:
    """FIX(N12): fail-fast валидация политики при загрузке.

    Понятный ValueError с именем сервиса для каждого невалидного значения —
    битая политика не должна молча доживать до runtime-сбоя.
    """
    name = policy.name
    if not _NAME_RE.match(name):
        raise ValueError(
            f"Политика сервиса {name!r}: недопустимое имя — разрешены буквы/цифры/"
            "_/- (без /, пробелов и ..), первый символ буква/цифра."
        )
    if urlparse(policy.base_url).scheme not in ("http", "https"):
        raise ValueError(
            f"Политика сервиса {name!r}: base_url должен иметь схему http/https "
            f"(получено {policy.base_url!r})."
        )
    if policy.timeout <= 0:
        raise ValueError(f"Политика сервиса {name!r}: timeout должен быть > 0.")
    if policy.max_retries < 0:
        raise ValueError(f"Политика сервиса {name!r}: max_retries должен быть >= 0.")
    if policy.cb_failure_threshold < 1:
        raise ValueError(f"Политика сервиса {name!r}: cb_failure_threshold должен быть >= 1.")
    if policy.cb_recovery_seconds <= 0:
        raise ValueError(f"Политика сервиса {name!r}: cb_recovery_seconds должен быть > 0.")
    if policy.rate_limit_per_minute is not None and policy.rate_limit_per_minute < 1:
        raise ValueError(
            f"Политика сервиса {name!r}: rate_limit_per_minute должен быть >= 1 "
            "(или None — глобальный лимит)."
        )


def load_service_policies(path: str | None) -> list[ServicePolicy]:
    """Загружает политики из YAML; пустой список, если путь не задан."""
    if not path:
        return []

    import yaml  # ленивый импорт: нужен только при загрузке политик

    raw_text = Path(path).read_text(encoding="utf-8")
    data: Any = yaml.safe_load(raw_text)
    entries = data.get("services") if isinstance(data, dict) else None
    if not isinstance(entries, list):
        # ValueError — единый тип ошибок конфигурации в модуле (тесты ловят
        # именно его), поэтому рекомендацию TRY004 о TypeError не применяем.
        raise ValueError(f"В {path} нет списка 'services'")  # noqa: TRY004

    policies: list[ServicePolicy] = []
    seen: set[str] = set()
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        name = str(entry.get("name") or "").strip()
        base_url_raw = str(entry.get("base_url") or "").strip()
        audience = str(entry.get("audience") or "").strip()
        if not (name and base_url_raw and audience):
            raise ValueError(
                f"Политика сервиса {name or '<без имени>'}: обязательны name, base_url, audience"
            )
        if name in seen:
            raise ValueError(f"Дублирующееся имя сервиса в политиках: {name!r}")
        seen.add(name)

        timeout_raw = entry.get("timeout")
        retries_raw = entry.get("max_retries")
        cb_threshold_raw = entry.get("cb_failure_threshold")
        cb_recovery_raw = entry.get("cb_recovery_seconds")
        rate_limit_raw = entry.get("rate_limit_per_minute")
        expose_raw = entry.get("expose_destructive")
        api_version_raw = entry.get("api_version")
        policy = ServicePolicy(
            name=name,
            base_url=base_url_raw.rstrip("/"),
            audience=audience,
            spec_path=(str(entry["spec_path"]) if entry.get("spec_path") else None),
            spec_url=(str(entry["spec_url"]) if entry.get("spec_url") else None),
            scopes_read=_as_tuple(entry.get("scopes_read"), ("read",)),
            scopes_write=_as_tuple(entry.get("scopes_write"), ("write",)),
            timeout=float(timeout_raw) if timeout_raw is not None else 30.0,
            max_retries=int(retries_raw) if retries_raw is not None else 2,
            cb_failure_threshold=(int(cb_threshold_raw) if cb_threshold_raw is not None else 5),
            cb_recovery_seconds=(float(cb_recovery_raw) if cb_recovery_raw is not None else 30.0),
            expose_destructive=bool(expose_raw) if expose_raw is not None else False,
            rate_limit_per_minute=(int(rate_limit_raw) if rate_limit_raw is not None else None),
            api_version=(str(api_version_raw) if api_version_raw is not None else None),
        )
        # FIX(N12): fail-fast валидация до того, как политика попадёт в runtime.
        _validate_policy(policy)
        policies.append(policy)

    logger.info("Загружено политик сервисов: %d", len(policies))
    return policies
