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
    # --- week 6: per-service token-exchange policy (mirrors mcp-server services.yaml) --
    audience: str = Field(
        default="",
        description="Token-exchange 'audience' for this server; empty disables exchange for it",
    )
    scopes_read: list[str] = Field(
        default_factory=list,
        description="Scopes requested for GET/HEAD-equivalent operations (services.yaml: scopes_read)",
    )
    scopes_write: list[str] = Field(
        default_factory=list,
        description="Scopes requested for all other operations (services.yaml: scopes_write)",
    )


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

    # --- token exchange (RFC 8693) ----------------------------------------------
    token_exchange_enabled: bool = True
    idp_token_url: str = Field(
        default="",
        description="IdP token endpoint used for RFC 8693 exchanges (empty disables the service)",
    )
    te_client_id: str = Field(default="", description="Gateway client_id at the IdP (client-secret auth)")
    te_client_secret: str = Field(
        default="",
        description="Gateway client secret — env/K8s Secret only, never logged",
    )
    te_cache_ttl_s: float = Field(
        default=60.0,
        gt=0,
        description="Max in-process cache TTL for exchanged tokens (capped by expires_in - skew)",
    )
    te_timeout_s: float = Field(default=5.0, gt=0, description="HTTP timeout for the IdP token endpoint")

    # --- readiness ---------------------------------------------------------------
    readiness_probe_ttl_s: float = Field(
        default=5.0,
        ge=0,
        description="Cache TTL for the /readyz downstream probe",
    )

    # --- tool registry cache (week 11) --------------------------------------------
    tool_cache_enabled: bool = Field(
        default=True,
        description="Serve tools/list from an in-process TTL snapshot instead of per-request fan-out",
    )
    tool_cache_ttl_s: float = Field(default=300.0, gt=0, description="TTL of the cached tools/list snapshot")
    tool_cache_refresh_interval_s: float = Field(
        default=60.0, gt=0, description="Background refresh period of the tool registry cache"
    )
    admin_token: str = Field(
        default="",
        description="Optional X-Admin-Token guard for POST /admin/invalidate-cache (empty → open)",
    )

    # --- state store (week 12: multi-pod shared state) -----------------------------
    state_store_mode: Literal["memory", "redis"] = Field(
        default="memory",
        description="'memory' for single-pod deployments, 'redis' for multi-pod shared state",
    )
    redis_url: str | None = Field(
        default=None,
        description="Redis connection URL; required when state_store_mode='redis'",
    )
    redis_key_prefix: str = Field(
        default="mcp-gw:",
        description="Namespace prefix for every Redis key owned by the gateway",
    )
    redis_lock_ttl: int = Field(
        default=30,
        gt=0,
        description="Default TTL (seconds) of distributed locks — crash-safety net",
    )
    tool_cache_ttl: int = Field(
        default=300,
        gt=0,
        description="TTL (seconds) of per-server tool lists stored in the state store",
    )

    # --- distributed runtime (week 14: leader election + background jobs) ----------
    pod_id: str = Field(
        default="",
        description="Pod identity for leader election and metrics; empty → hostname+uuid",
    )
    background_jobs_enabled: bool = Field(
        default=True,
        description="Run the leader-only background jobs (tools refresh, JWKS refresh, registry cleanup)",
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
