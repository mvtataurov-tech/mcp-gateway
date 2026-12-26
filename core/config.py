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

from pydantic import AliasChoices, BaseModel, Field, HttpUrl, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class MCPServerConfig(BaseModel):
    """A single downstream MCP server registered in the gateway."""

    name: str = Field(min_length=1, description="Logical server name used for routing and logs")
    url: HttpUrl = Field(description="Streamable HTTP endpoint of the downstream MCP server")
    headers: dict[str, str] = Field(
        default_factory=dict, description="Static headers forwarded to the upstream"
    )
    enabled: bool = True
    # --- week 6: per-service token-exchange policy (mirrors mcp-server services.yaml) --
    audience: str = Field(
        default="",
        description="Token-exchange 'audience' for this server; empty disables exchange for it",
    )
    scopes_read: list[str] = Field(
        default_factory=list,
        validation_alias=AliasChoices("scopes_read", "scopesRead"),
        description="Scopes for GET/HEAD-equivalent operations (services.yaml: scopes_read)",
    )
    scopes_write: list[str] = Field(
        default_factory=list,
        validation_alias=AliasChoices("scopes_write", "scopesWrite"),
        description="Scopes requested for all other operations (services.yaml: scopes_write)",
    )
    trust_read_only_hints: bool = Field(
        default=False,
        validation_alias=AliasChoices("trust_read_only_hints", "trustReadOnlyHints"),
        description="Require only scopes_read for tools this server annotates readOnlyHint=true",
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
    downstream_tool_timeout_s: float = Field(
        default=35.0,
        gt=0,
        description="Read timeout for tools/call; keep it above the upstream's own timeout",
    )
    downstream_pool_max_connections: int = Field(default=100, gt=0)
    downstream_pool_max_keepalive: int = Field(default=20, ge=0)

    # --- bulkhead (per-server concurrency isolation) ---------------------------
    downstream_max_concurrency_per_server: int = Field(
        default=32,
        ge=1,
        description="Max in-flight requests per MCP server; excess is shed locally",
    )

    downstream_max_concurrency_per_user: int = Field(
        default=8,
        ge=0,
        description="Max in-flight requests of one authenticated user per MCP server "
        "(per process); keeps one caller from holding the whole bulkhead. 0 disables",
    )

    # --- retry (idempotent operations only) -------------------------------------
    retry_max_attempts: int = Field(
        default=3, ge=1, description="Total attempts incl. the first one"
    )
    retry_base_delay_s: float = Field(default=0.25, gt=0)
    retry_max_delay_s: float = Field(default=2.0, gt=0)

    # --- circuit breaker (per downstream server) --------------------------------
    circuit_failure_threshold: int = Field(default=5, ge=1)
    circuit_recovery_timeout_s: float = Field(default=30.0, gt=0)

    # --- downstream call budget -----------------------------------------------
    downstream_total_timeout_s: float = Field(
        default=30.0, gt=0, description="Deadline for one downstream call including retries"
    )
    downstream_max_response_bytes: int = Field(
        default=10 * 1024 * 1024,
        gt=0,
        description="Max accepted downstream response body (JSON or SSE)",
    )

    # --- sessions ---------------------------------------------------------------
    session_secret: str = Field(
        default="",
        description="HMAC key binding Mcp-Session-Id to caller and server; "
        "must be equal on all pods. "
        "Empty → derived from te_client_secret, else random per process",
    )

    # --- rate limit -------------------------------------------------------------
    rate_limit_requests: int = Field(
        default=0,
        ge=0,
        description="Requests per window per (subject, server); 0 disables the limiter",
    )
    rate_limit_window_s: int = Field(default=60, gt=0)

    # --- payload limits --------------------------------------------------------
    max_payload_bytes: int = Field(
        default=1 * 1024 * 1024,
        gt=0,
        description="Max accepted JSON-RPC request body size (DoS guard, enforced in middleware)",
    )

    # --- auth (OAuth 2.1 resource server) ---------------------------------------
    auth_enabled: bool = True
    jwt_issuer: str = Field(
        default="", description="Expected JWT 'iss' claim (empty disables the check)"
    )
    jwt_audience: str = Field(default="mcp-gateway", description="Expected JWT 'aud' claim")
    jwks_url: str = Field(default="", description="JWKS endpoint of the authorization server")
    jwks_cache_ttl_s: float = Field(default=300.0, gt=0)
    jwt_algorithms: list[str] = Field(default_factory=lambda: ["RS256"])
    jwks_min_refresh_interval_s: float = Field(
        default=30.0,
        ge=0,
        description="Min interval between JWKS fetches forced by an unknown kid or a failure",
    )
    jwks_max_stale_s: float = Field(
        default=3600.0,
        ge=0,
        description="How long past the TTL known keys stay usable while the IdP is down",
    )

    # --- token exchange (RFC 8693) ----------------------------------------------
    token_exchange_enabled: bool = True
    idp_token_url: str = Field(
        default="",
        description="IdP token endpoint used for RFC 8693 exchanges (empty disables the service)",
    )
    te_client_id: str = Field(
        default="", description="Gateway client_id at the IdP (client-secret auth)"
    )
    te_client_secret: str = Field(
        default="",
        description="Gateway client secret — env/K8s Secret only, never logged",
    )
    te_cache_ttl_s: float = Field(
        default=60.0,
        gt=0,
        description="Max in-process cache TTL for exchanged tokens (capped by expires_in - skew)",
    )
    te_timeout_s: float = Field(
        default=5.0, gt=0, description="HTTP timeout for the IdP token endpoint"
    )
    te_cache_max_entries: int = Field(
        default=10_000, ge=1, description="Max cached exchanged tokens (LRU)"
    )

    # --- readiness ---------------------------------------------------------------
    readiness_probe_ttl_s: float = Field(
        default=5.0,
        ge=0,
        description="Cache TTL for the /readyz downstream probe",
    )
    readiness_wait_s: float = Field(
        default=0.4, ge=0, description="How long /readyz waits for a running probe before answering"
    )

    # --- tool registry cache (week 11) --------------------------------------------
    tool_cache_enabled: bool = Field(
        default=True,
        description="Serve tools/list from a TTL snapshot instead of per-request fan-out",
    )
    tool_cache_ttl_s: float = Field(
        default=300.0, gt=0, description="TTL of the cached tools/list snapshot"
    )
    tool_cache_refresh_interval_s: float = Field(
        default=60.0, gt=0, description="Background refresh period of the tool registry cache"
    )
    admin_token: str = Field(
        default="",
        description="X-Admin-Token for POST /admin/invalidate-cache (empty → endpoint disabled)",
    )
    tool_namespace: Literal["always", "collision"] = Field(
        default="always",
        description="'always': names are <server>_<tool> whenever more than one server is enabled; "
        "'collision': prefix only clashing names (names change when a server goes away)",
    )
    tool_stale_max_age_s: float = Field(
        default=900.0, ge=0, description="How long tools of a failing server stay listed"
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
    redis_password: str = Field(
        default="", description="Redis password (overrides none in redis_url)"
    )
    redis_socket_timeout_s: float = Field(default=2.0, gt=0)
    redis_connect_timeout_s: float = Field(default=2.0, gt=0)
    redis_health_check_interval_s: int = Field(default=15, ge=0)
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
    leader_election_enabled: bool = Field(
        default=True,
        description="Only the leader fans out tools/list and shares the result (redis mode)",
    )

    # --- initial MCP servers registry ------------------------------------------
    mcp_servers: list[MCPServerConfig] = Field(
        default_factory=list,
        description="Initial downstream MCP servers (JSON list in env)",
    )

    @field_validator("mcp_servers")
    @classmethod
    def _unique_server_names(cls, servers: list[MCPServerConfig]) -> list[MCPServerConfig]:
        names = [server.name for server in servers]
        duplicates = sorted({name for name in names if names.count(name) > 1})
        if duplicates:
            raise ValueError(f"duplicate MCP server names: {duplicates}")
        return servers


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Cached settings accessor (used by ``create_app`` and tests)."""
    return Settings()
