"""Prometheus metrics for the codegraph-mcp backend.

All latency metrics are recorded in MILLISECONDS and exported in Prometheus
exposition format at GET /api/metrics (bearer-token protected like all /api
routes; Prometheus sends the token from its scrape config).

Covers: API request latency, MCP tool calls + latency, semantic search,
build progress/duration, feedback gate (decision model) latency + verdicts
(incl. deferred_unavailable), feedback submissions + rejections, emails, index freshness, and graph size.
"""

from prometheus_client import (
    CONTENT_TYPE_LATEST,
    Counter,
    Gauge,
    Histogram,
    generate_latest,
)

# Buckets tuned for the observed ranges: MCP tools 5ms-30s, gate 5-40s,
# API endpoints 1-500ms.
_MS_BUCKETS = (1, 5, 10, 25, 50, 100, 250, 500, 1000, 2500, 5000, 10000, 30000)
_SLOW_MS_BUCKETS = (10, 50, 100, 250, 500, 1000, 2500, 5000, 10000, 30000, 60000)

API_REQUEST_LATENCY_MS = Histogram(
    "api_request_latency_ms",
    "REST API request latency",
    ["method", "path"],
    buckets=_MS_BUCKETS,
)

MCP_TOOL_CALLS = Counter(
    "mcp_tool_calls_total",
    "MCP tool invocations",
    ["tool", "status"],
)

MCP_TOOL_LATENCY_MS = Histogram(
    "mcp_tool_latency_ms",
    "MCP tool end-to-end latency",
    ["tool"],
    buckets=_SLOW_MS_BUCKETS,
)

SEMANTIC_SEARCH_LATENCY_MS = Histogram(
    "semantic_search_latency_ms",
    "semantic_search internal latency (hybrid + rerank)",
    buckets=_SLOW_MS_BUCKETS,
)

BUILD_BATCHES = Counter(
    "build_batches_total",
    "Embedding batches inserted (64 chunks each)",
)

BUILD_DURATION_MS = Histogram(
    "build_duration_ms",
    "Full build duration",
    ["build_type"],
    buckets=(60_000, 300_000, 600_000, 1_800_000, 3_600_000, 7_200_000, 10_800_000),
)

GATE_LATENCY_MS = Histogram(
    "gate_latency_ms",
    "Decision-model (systemone) feedback gate latency",
    buckets=(1_000, 5_000, 10_000, 20_000, 30_000, 45_000, 60_000, 90_000),
)

GATE_VERDICTS = Counter(
    "gate_verdicts_total",
    "Feedback gate verdicts",
    ["verdict"],
)

FEEDBACK_SUBMISSIONS = Counter(
    "feedback_submissions_total",
    "AI feedback submissions received",
)

# Feedback dropped before it can move a weight. kind=vote (search feedback
# votes): duplicate | rate_limited | unknown_symbol | pseudo_symbol.
# kind=ai_feedback (submit_ai_feedback): rate_limited | fabricated_symbols.
FEEDBACK_REJECTED = Counter(
    "feedback_rejected_total",
    "Feedback submissions/votes rejected before storage",
    ["kind", "reason"],
)

FEEDBACK_CLASSIFICATIONS = Counter(
    "feedback_classifications_total",
    "Feedback routing classification (what the feedback is about)",
    ["type"],
)

EMAILS = Counter(
    "emails_total",
    "Emails sent via SMTP",
    ["status"],
)

INDEX_STALE_HOURS = Gauge(
    "index_stale_hours",
    "Hours the index is behind repo HEAD (0 = fresh)",
)

GRAPH_NODES = Gauge("graph_nodes_total", "Symbols in the active graph generation")
GRAPH_EDGES = Gauge("graph_edges_total", "Edges in the active graph generation")

QUERY_CACHE_HITS = Counter("query_cache_hits_total", "Redis query cache hits")
QUERY_CACHE_MISSES = Counter("query_cache_misses_total", "Redis query cache misses")
QUERY_CACHE_ERRORS = Counter("query_cache_errors_total", "Redis query cache failures (degraded to compute)")

EMBEDDING_CACHE_HITS = Counter("embedding_cache_hits_total", "Chunk embeddings served from the embedding cache")
EMBEDDING_CACHE_MISSES = Counter("embedding_cache_misses_total", "Chunk embeddings computed by the model (cache miss)")

INDEX_REBUILD_IN_PROGRESS = Gauge(
    "index_rebuild_in_progress",
    "1 while a graph or semantic index build is running (maintenance — tool latency alerts are gated on this)",
)

# ---- ops gauges (alerting) — refreshed at scrape time by app.core.ops_gauges
# from shared state (Postgres build_registry, /backups/status, the keyring),
# so they are correct whichever process (API or external indexer) did the work.
INDEX_COMMITS_BEHIND = Gauge(
    "index_commits_behind",
    "Commits repo HEAD is ahead of the active snapshot's indexed commit",
)
INDEX_LAST_BUILD_SUCCESS_TS = Gauge(
    "index_last_build_success_timestamp_seconds",
    "Completion time of the newest build that went active (build_registry)",
)
INDEX_BUILD_FAILURES_1H = Gauge(
    "index_build_failures_1h",
    "Builds marked failed in the last hour (build_registry; includes eval-gate refusals)",
)
INDEX_EVAL_GATE_REFUSALS_24H = Gauge(
    "index_eval_gate_refusals_24h",
    "Full builds the golden-eval gate refused to promote in the last 24h",
)
BACKUP_LAST_SUCCESS_TS = Gauge(
    "backup_last_success_timestamp_seconds",
    "Last successful backup (local = dump + restore test passed; offsite = upload verified)",
    ["kind"],
)
BACKUP_LAST_ATTEMPT_OK = Gauge(
    "backup_last_attempt_ok",
    "1 if the most recent backup attempt of this kind succeeded, else 0",
    ["kind"],
)
ENCRYPTION_ACTIVE_KEY_INFO = Gauge(
    "encryption_active_key_info",
    "1 per active key id (kind=data|blind); absent when encryption is passthrough",
    ["kind", "key_id"],
)
ENCRYPTION_ACTIVE_KEY_CREATED_TS = Gauge(
    "encryption_active_key_created_timestamp_seconds",
    "\"created\" date of the active data-encryption key (absent if unknown)",
)
ENCRYPTION_KEY_MAX_AGE_DAYS = Gauge(
    "encryption_key_max_age_days",
    "ENCRYPTION_KEY_MAX_AGE_DAYS (0 = no limit)",
)
CLIENT_KEYS_EXPIRING_7D = Gauge(
    "client_keys_expiring_7d",
    "Active per-user client keys whose expires_at falls within the next 7 days (client_tokens)",
)


def exposition() -> tuple[bytes, str]:
    """Return (body, content_type) for the /api/metrics endpoint."""
    return generate_latest(), CONTENT_TYPE_LATEST
