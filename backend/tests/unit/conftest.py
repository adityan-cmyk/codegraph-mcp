"""Test isolation guard — MUST run before app modules are imported.

If tests run inside a container (or shell) that has real backend env vars set
(e.g. `docker compose run` leaks the compose env: SEMANTIC_INDEX_BACKEND,
GRAPH_INDEX_BACKEND, INDEX_METADATA_BACKEND, POSTGRES_*, NEO4J_*, WEAVIATE_*),
the app singletons bind to the LIVE backends. reset() calls in setUp() then
wipe the production graph, semantic index, and build registry — a total index
outage (this happened once; recovery required a full re-index).

Three layers of protection:
  1. This conftest forces all backend selectors to in-memory fakes.
  2. Real-backend reset() methods refuse to run under pytest (app/core/test_guard.py).
  3. scripts/run-tests.sh runs pytest in a --network none container — no
     network path to any real backend even if layers 1-2 both fail.

To run tests against real backends (not recommended), set
CODEGRAPH_TESTS_ALLOW_REAL_BACKENDS=1 explicitly.
"""

import os

if not os.environ.get("CODEGRAPH_TESTS_ALLOW_REAL_BACKENDS"):
    # Force in-memory backend selectors (the .env / compose values select real backends)
    os.environ["SEMANTIC_INDEX_BACKEND"] = "memory"
    os.environ["GRAPH_INDEX_BACKEND"] = "memory"
    os.environ["INDEX_METADATA_BACKEND"] = "memory"
    os.environ["CLIENT_TOKENS_BACKEND"] = "memory"
    os.environ["AUDIT_LOG_BACKEND"] = "memory"

    # Strip any real backend connection vars
    for var in (
        "POSTGRES_HOST", "POSTGRES_PORT", "POSTGRES_USER", "POSTGRES_PASSWORD", "POSTGRES_DB",
        "POSTGRES_DSN",
        "NEO4J_URI", "NEO4J_USER", "NEO4J_USERNAME", "NEO4J_PASSWORD",
        "WEAVIATE_URL", "WEAVIATE_API_KEY", "WEAVIATE_GRPC_ENABLED",
        "REDIS_URL",
        "T2V_INFERENCE_URL",
        # encryption at rest: tests run in passthrough unless a test installs
        # its own keyring (app.security.crypto.set_keyring)
        "ENCRYPTION_KEYS", "ENCRYPTION_KEYS_FILE", "ENCRYPTION_ACTIVE_KEY",
        "BLIND_INDEX_KEYS", "BLIND_INDEX_KEYS_FILE", "BLIND_INDEX_ACTIVE_KEY",
        *[k for k in os.environ if k.startswith("SMTP_")],
    ):
        os.environ.pop(var, None)

    # Popping is NOT enough: Settings also reads ROOT_DIR/.env, and a value
    # there wins over an absent env var. Env vars beat env_file in
    # pydantic-settings, so pin every connection setting to an unroutable
    # host (.invalid never resolves) — the Settings defaults (localhost:6379,
    # localhost/oncall, ...) could otherwise reach a real local backend.
    os.environ["POSTGRES_DSN"] = "postgresql://invalid.invalid/none"
    os.environ["REDIS_URL"] = "redis://invalid.invalid:6379/0"
    os.environ["NEO4J_URI"] = "bolt://invalid.invalid:7687"
    os.environ["NEO4J_USERNAME"] = "none"
    os.environ["NEO4J_PASSWORD"] = ""
    os.environ["WEAVIATE_URL"] = "http://invalid.invalid:8080"
    # no outbound mail from tests (notify_* paths key off a truthy SMTP_HOST)
    os.environ["SMTP_HOST"] = ""
    os.environ["SMTP_USER"] = ""
    os.environ["SMTP_PASSWORD"] = ""
    os.environ["SMTP_FROM"] = ""
    os.environ["SMTP_TO"] = "[]"
    # .env could carry real keys — pin them empty (passthrough keyring)
    for var in ("ENCRYPTION_KEYS", "ENCRYPTION_KEYS_FILE", "BLIND_INDEX_KEYS", "BLIND_INDEX_KEYS_FILE",
                "ENCRYPTION_ACTIVE_KEY", "BLIND_INDEX_ACTIVE_KEY", "WEAVIATE_API_KEY"):
        os.environ[var] = ""
    # fail-closed auth paths key off ENVIRONMENT; compose sets production
    os.environ["ENVIRONMENT"] = "local"
