from pathlib import Path
from typing import Literal
import json

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


ROOT_DIR = Path(__file__).resolve().parents[3]


def _split_csv(value: str | list[str] | None) -> list[str]:
    if value is None:
        return []
    if isinstance(value, list):
        return value
    stripped = value.strip()
    if stripped.startswith("["):
        try:
            parsed = json.loads(stripped)
            if isinstance(parsed, list):
                return parsed
        except (json.JSONDecodeError, ValueError):
            pass
    return [item.strip() for item in value.split(",") if item.strip()]


class Settings(BaseSettings):
    app_name: str = "Codegraph MCP"
    environment: str = "local"
    index_metadata_backend: str = "memory"
    semantic_index_backend: str = "memory"
    graph_index_backend: str = "memory"
    index_replay_on_startup: bool = True
    index_on_startup: bool = False
    # Who writes the indexes (docs/operations.md "Indexer process").
    # embedded: the API process builds/ingests/replays/rolls back in-process
    #           (historical behavior; local dev, tests, single-container deploys).
    # external: a separate `python -m app.indexer` process is the only writer;
    #           the API enqueues index_jobs and follows the active_build pointer.
    indexer_mode: Literal["embedded", "external"] = "embedded"
    # API process: how often to re-read the active_build pointer (external
    # mode rebinds graph gen / Weaviate collection when it changes) and
    # heartbeat its serving gen/collection.
    index_pointer_poll_seconds: float = 5.0
    # A serving-process heartbeat older than this is ignored by retention.
    index_heartbeat_ttl_seconds: int = 60
    # Retention: how long the writer waits for live servers to move off a
    # gen/collection before giving up on deleting it (it is then kept and
    # retried by the next build — never deleted while reported as served).
    index_retire_wait_seconds: int = 300
    # Indexer process: idle poll interval of the job loop.
    indexer_job_poll_seconds: float = 2.0
    # Golden-eval gate before promoting a full graph+semantic build.
    eval_gate_enabled: bool = True
    eval_gate_max_drop: float = 0.03
    eval_gate_min_cases: int = 20
    # Embedding cache (app/rag/embedding_cache.py): Postgres table when
    # INDEX_METADATA_BACKEND=postgres, else in-process dict. Entries unused
    # for EMBED_CACHE_TTL_DAYS are pruned daily. Query embeddings use an
    # in-process LRU of EMBED_QUERY_LRU_SIZE entries (0 disables).
    embed_cache_enabled: bool = True
    embed_cache_ttl_days: int = 30
    embed_query_lru_size: int = 512
    codebase_root_path: str | None = None
    # Multi-repo indexing (app/core/repos.py, docs/operations.md "Multiple
    # repositories"). CODEGRAPH_REPOS: JSON list of {"name", "path",
    # "branch", "languages", "scip_dir"}; plain str so pydantic-settings
    # never JSON-decodes it itself. Unset = one implicit repo named
    # CODEGRAPH_REPO_NAME at CODEBASE_ROOT_PATH (historical behavior, ids
    # unprefixed). With >1 repo symbol ids become "<repo>//<id>".
    codegraph_repos: str = ""
    codegraph_repo_name: str = "default"
    codebase_git_branch: str = "master"
    indexing_allowed_roots: list[str] = Field(default_factory=lambda: [str(ROOT_DIR)])
    redis_url: str = "redis://localhost:6379/0"
    weaviate_url: str = "http://localhost:8080"
    neo4j_uri: str = "bolt://localhost:7687"
    neo4j_username: str = "neo4j"
    neo4j_password: str = ""
    postgres_dsn: str = "postgresql://localhost/oncall"
    readonly_mcp_transport: Literal["stdio", "http", "streamable-http", "sse"] = "streamable-http"
    readonly_mcp_host: str = "0.0.0.0"
    readonly_mcp_port: int = 8002
    readonly_mcp_path: str = "/mcp"
    cors_allowed_origins: list[str] = Field(
        default_factory=lambda: [
            "http://localhost:5173",
            "http://127.0.0.1:5173",
            "http://localhost:4173",
            "http://127.0.0.1:4173",
        ]
    )
    # Origins the browser-side Grafana form may call from: localhost, any
    # RFC1918 / Tailscale-CGNAT IP, single-label LAN hosts (e.g. myhost), and
    # MagicDNS names (*.ts.net). Anything public (evil.com) is rejected —
    # bearer-token auth means a hostile page could never authenticate anyway,
    # but we keep the surface scoped rather than '*'.
    cors_allowed_origin_regex: str = (
        r"(?i)^https?://("
        r"localhost|127\.0\.0\.1|"
        r"[a-z0-9-]+|"
        r"[a-z0-9-]+(\.[a-z0-9-]+)*\.ts\.net|"
        r"10\.\d{1,3}\.\d{1,3}\.\d{1,3}|"
        r"100\.(6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d{1,3}\.\d{1,3}|"
        r"172\.(1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3}|"
        r"192\.168\.\d{1,3}\.\d{1,3}"
        r")(:\d+)?$"
    )
    trusted_hosts: list[str] = Field(default_factory=lambda: ["localhost", "127.0.0.1", "testserver"])
    # Only these socket peers may assert X-Forwarded-For (Tailscale Funnel
    # arrives via the Docker bridge gateway). Direct LAN clients are outside
    # these CIDRs — their XFF headers are ignored, so a LAN user cannot spoof
    # past the brute-force lockout or per-IP token buckets.
    # Default trusts loopback + the default docker0 gateway only — NOT the
    # whole 172.16/12 range (any container on any bridge could then spoof).
    # A compose-managed network has its own gateway (e.g. 172.18.0.1); find
    # it with `docker network inspect <net> -f '{{(index .IPAM.Config 0).Gateway}}'`
    # and set TRUSTED_PROXY_CIDRS='["127.0.0.0/8","::1/128","172.18.0.1/32"]'
    # (JSON list — pydantic-settings JSON-decodes list fields from env).
    trusted_proxy_cidrs: list[str] = Field(
        default_factory=lambda: ["127.0.0.0/8", "::1/128", "172.17.0.1/32"]
    )
    # Include tracebacks (paths, query text) in MCP tool-error payloads.
    # Off by default: they leak filesystem paths and query text to clients.
    tool_error_tracebacks: bool = False

    # Encryption at rest (app/security/crypto.py, docs/encryption.md). JSON
    # {key_id: base64 32-byte key} (or {key_id: {"key": ..., "created":
    # "YYYY-MM-DD"}}) inline or in a file (docker secret); *_ACTIVE_KEY picks
    # the key for new writes. Unset outside ENVIRONMENT=local = refuse to start.
    encryption_keys: str | None = None
    encryption_keys_file: str | None = None
    encryption_active_key: str | None = None
    blind_index_keys: str | None = None
    blind_index_keys_file: str | None = None
    blind_index_active_key: str | None = None
    # Warn (log + email, from rotation --report / the reinforcement tick)
    # when the active key is older than this. 0 = never.
    encryption_key_max_age_days: int = 0
    # Weaviate API-key auth (AUTHENTICATION_APIKEY_* on the server). Empty =
    # anonymous (local dev only).
    weaviate_api_key: str | None = None

    # Tracing
    langfuse_enabled: bool = False
    langfuse_public_key: str | None = None
    langfuse_secret_key: str | None = None
    langfuse_host: str = "https://cloud.langfuse.com"

    # Auth
    api_auth_token: str | None = None
    mcp_auth_token: str | None = None
    # Zero-downtime rotation: comma lists accepted alongside the singular
    # vars (plain str so pydantic-settings does not JSON-decode them).
    api_auth_tokens: str | None = None
    mcp_auth_tokens: str | None = None
    admin_panel_token: str | None = None
    # Per-user key store: "memory" (tests/local) or "postgres" (real deploys).
    client_tokens_backend: str = "memory"
    # Default lifetime of a new per-user key (admin may override; 0 = never).
    key_default_ttl_days: int = 90
    # Tamper-evident audit log: "postgres" | "memory"; empty = postgres when
    # INDEX_METADATA_BACKEND=postgres, else memory.
    audit_log_backend: str = ""
    reranker_enabled: bool = False
    reranker_url: str = "http://reranker:8001"
    # SCIP refinement: replace regex edges with rust-analyzer-resolved ones
    # for files the index covers (see scripts/generate-scip.sh)
    scip_refine_enabled: bool = False
    scip_index_path: str = ""

    # Multi-language indexing (docs/languages.md). CODEGRAPH_LANGUAGES: comma
    # list of rust,python,java,typescript (typescript covers .js/.jsx/.tsx) or
    # "auto" to detect from the files present. Default "rust" = historical
    # behavior, byte-for-byte. Plain str (not list) so "rust,python" isn't
    # JSON-decoded by pydantic-settings.
    codegraph_languages: str = "rust"
    # Languages whose edges get SCIP refinement. Empty = "rust" when
    # SCIP_REFINE_ENABLED, else none. "none" disables explicitly.
    codegraph_scip_languages: str = ""
    # Directory holding index-<lang>.scip files (index-rust.scip,
    # index-python.scip, index-java.scip, index-typescript.scip).
    # SCIP_INDEX_PATH still wins for rust (legacy single-index setups).
    scip_index_dir: str = ""
    # Cross-language HTTP links (client call site -> route handler CALLS
    # edges, usage mode http_route). auto | true | false; see docs/languages.md.
    codegraph_http_links: str = "auto"
    # Comma list of path prefixes a proxy strips before the backend (/api).
    codegraph_http_base_prefixes: str = ""
    # analyze_pr_diff PR overlay bounds (app/rag/overlay.py). Non-positive
    # values fall back to these defaults.
    codegraph_pr_overlay_max_files: int = 50
    codegraph_pr_overlay_max_file_bytes: int = 1_000_000
    codegraph_pr_overlay_max_total_bytes: int = 8_000_000

    # SMTP notifications
    smtp_host: str | None = None
    smtp_port: int = 587
    smtp_user: str | None = None
    smtp_password: str | None = None
    smtp_from: str | None = None

    # Local decision model (Ollama /v1/systemone) for feedback quality gating.
    # Empty = disabled, heuristic gate is used.
    systemone_url: str | None = None
    systemone_model: str = "nimble"
    systemone_timeout: int = 90
    smtp_to: list[str] = Field(default_factory=list)
    smtp_use_tls: bool = True

    # Outbound integration timeouts
    model_connect_timeout: int = 10
    model_read_timeout: int = 120
    model_max_retries: int = 2
    weaviate_query_timeout: int = 10
    neo4j_query_timeout: int = 10
    postgres_query_timeout: int = 30

    model_config = SettingsConfigDict(env_file=ROOT_DIR / ".env", env_file_encoding="utf-8", extra="ignore")

    @field_validator("cors_allowed_origins", "trusted_hosts", "trusted_proxy_cidrs", mode="before")
    @classmethod
    def parse_list_env(cls, value: str | list[str] | None) -> list[str]:
        return _split_csv(value)


settings = Settings()