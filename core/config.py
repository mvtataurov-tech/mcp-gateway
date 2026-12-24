"""Application configuration.

All settings are loaded via Pydantic Settings:
  * ``.env`` file (if present)
  * environment variables with the ``MCP_GW_`` prefix

Example::

    MCP_GW_DOWNSTREAM_READ_TIMEOUT_S=10 \
    MCP_GW_MCP_SERVERS='[{"name": "fs", "url": "http://localhost:8001/mcp"}]'
"""

from __future__ import annotations

from functools import lru_cache
from typing import Literal

from pydantic import BaseModel, Field, HttpUrl
from pydantic_settings import BaseSettings, SettingsConfigDict


class MCPServerConfig(BaseModel):
    """A single downstream MCP server registered in the gateway."""

    name: str = Field(min_length=1, description="Logical server name used for routing and logs")
    url: HttpUrl = Field(description="Streamable HTTP endpoint of the downstream MCP server")
    headers: dict[str, str] = Field(default_factory=dict, description="Static headers forwarded to the upstream")
    enabled: bool = True


class Settings(BaseSettings):
    """Gateway settings. Env prefix: ``MCP_GW_``."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        env_prefix="MCP_GW_",
        extra="ignore",
    )

    # --- app -----------------------------------------------------------------
    app_name: str = "mcp-gateway"
    debug: bool = False
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"

    # --- downstream HTTP hard limits ------------------------------------------
    downstream_connect_timeout_s: float = Field(default=2.0, gt=0)
    downstream_read_timeout_s: float = Field(default=10.0, gt=0)
    downstream_pool_max_connections: int = Field(default=100, gt=0)
    downstream_pool_max_keepalive: int = Field(default=20, ge=0)

    # --- bulkhead (per-server concurrency isolation) ---------------------------
    downstream_max_concurrency_per_server: int = Field(
        default=32,
        ge=1,
        description="Max in-flight requests per MCP server; excess is shed locally",
    )

    # --- retry (idempotent operations only) -------------------------------------
    retry_max_attempts: int = Field(default=3, ge=1, description="Total attempts incl. the first one")
    retry_base_delay_s: float = Field(default=0.25, gt=0)
    retry_max_delay_s: float = Field(default=2.0, gt=0)

    # --- circuit breaker (per downstream server) --------------------------------
    circuit_failure_threshold: int = Field(default=5, ge=1)
    circuit_recovery_timeout_s: float = Field(default=30.0, gt=0)

    # --- payload limits --------------------------------------------------------
    max_payload_bytes: int = Field(
        default=1 * 1024 * 1024,
        gt=0,
        description="Max accepted JSON-RPC request body size (DoS guard, enforced in middleware)",
    )

    # --- auth (OAuth 2.1 resource server) ---------------------------------------
    auth_enabled: bool = True
    jwt_issuer: str = Field(default="", description="Expected JWT 'iss' claim (empty disables the check)")
    jwt_audience: str = Field(default="mcp-gateway", description="Expected JWT 'aud' claim")
    jwks_url: str = Field(default="", description="JWKS endpoint of the authorization server")
    jwks_cache_ttl_s: float = Field(default=300.0, gt=0)
    jwt_algorithms: list[str] = Field(default_factory=lambda: ["RS256"])

    # --- readiness ---------------------------------------------------------------
    readiness_probe_ttl_s: float = Field(
        default=5.0,
        ge=0,
        description="Cache TTL for the /readyz downstream probe",
    )

    # --- initial MCP servers registry ------------------------------------------
    mcp_servers: list[MCPServerConfig] = Field(
        default_factory=list,
        description="Initial downstream MCP servers (JSON list in env)",
    )


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Cached settings accessor (used by ``create_app`` and tests)."""
    return Settings()
