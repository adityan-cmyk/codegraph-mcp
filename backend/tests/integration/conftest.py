"""Integration suite guard — runs ONLY against throwaway CI service containers.

These tests wipe Neo4j, Weaviate, Postgres and Redis between cases. Pointed
at a real deployment that is a total index outage (2026-09-29). So nothing
here runs unless EVERY layer agrees the backends are ephemeral:

  1. CODEGRAPH_TESTS_ALLOW_REAL_BACKENDS=1   (the historical opt-in)
  2. CODEGRAPH_INTEGRATION_EPHEMERAL=1       (this suite's own opt-in)
  3. CI=true AND every backend host is its CI service hostname
     (postgres / redis / neo4j / weaviate) or localhost
  4. ENVIRONMENT=local
  5. at session start the backends must look fresh (a near-empty graph, no
     long build history) — a real deployment never does

Missing 1/2: the directory is not collected at all (test modules are never
imported, so no app singleton ever binds to a backend). 1/2 set but 3-5
fail: conftest raises — the run aborts before any test touches anything.

The CI job (.github/workflows/ci.yml `integration`) sets all of this and runs
pytest in the backend image on an --internal docker network that reaches
only the job's service containers. This suite cannot run locally by design.

Everything below that reads env runs BEFORE app modules are imported: the
app binds its backends from env at import time.
"""

import json
import os
import tempfile
from pathlib import Path
from urllib.parse import urlparse

import pytest

_SERVICE_HOSTS = {
    "POSTGRES_DSN": "postgres",
    "REDIS_URL": "redis",
    "NEO4J_URI": "neo4j",
    "WEAVIATE_URL": "weaviate",
}
_LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}

# Session-start freshness limits (guard 5). CI services start empty.
_MAX_FRESH_NEO4J_NODES = 2000
_MAX_FRESH_BUILDS = 20


def _flags_set() -> bool:
    return (
        os.environ.get("CODEGRAPH_TESTS_ALLOW_REAL_BACKENDS") == "1"
        and os.environ.get("CODEGRAPH_INTEGRATION_EPHEMERAL") == "1"
    )


def _host_problems() -> list[str]:
    problems: list[str] = []
    if os.environ.get("CI") != "true":
        problems.append("CI is not 'true' — integration tests run only in CI against service containers")
    if os.environ.get("ENVIRONMENT", "local") != "local":
        problems.append(f"ENVIRONMENT={os.environ.get('ENVIRONMENT')!r} (must be 'local')")
    for var, service in _SERVICE_HOSTS.items():
        value = os.environ.get(var)
        if not value:
            problems.append(f"{var} is unset (must point at the CI '{service}' service)")
            continue
        host = (urlparse(value).hostname or "").lower()
        if host != service and host not in _LOCAL_HOSTS:
            problems.append(f"{var} host {host!r} is not the CI service '{service}' or localhost")
    return problems


if not _flags_set():
    # Guard 1/2 not satisfied: never import (let alone run) any test module.
    collect_ignore_glob = ["test_*.py", "_itest.py"]
    INTEGRATION_ENABLED = False
else:
    _problems = _host_problems()
    if _problems:
        raise RuntimeError(
            "REFUSING to run integration tests (they wipe every backend):\n  - "
            + "\n  - ".join(_problems)
        )
    INTEGRATION_ENABLED = True

    # This suite is meaningless on in-memory fakes: force the real selectors.
    os.environ["SEMANTIC_INDEX_BACKEND"] = "weaviate"
    os.environ["GRAPH_INDEX_BACKEND"] = "neo4j"
    os.environ["INDEX_METADATA_BACKEND"] = "postgres"
    os.environ.setdefault("CLIENT_TOKENS_BACKEND", "memory")
    os.environ["INDEXER_MODE"] = "embedded"
    os.environ["INDEX_ON_STARTUP"] = "false"
    os.environ["SCIP_REFINE_ENABLED"] = "false"
    # a stuck retention wait must not eat the job's time budget
    os.environ.setdefault("INDEX_RETIRE_WAIT_SECONDS", "10")
    # no outbound mail, no hub downloads (the test container has no egress)
    for var in ("SMTP_HOST", "SMTP_USER", "SMTP_PASSWORD", "SMTP_FROM"):
        os.environ[var] = ""
    os.environ["SMTP_TO"] = "[]"
    os.environ.setdefault("HF_HUB_OFFLINE", "1")
    os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")

    ITEST_ROOT = os.environ.get("CODEGRAPH_ITEST_ROOT") or os.path.join(tempfile.gettempdir(), "codegraph-itest")
    Path(ITEST_ROOT).mkdir(parents=True, exist_ok=True)
    os.environ["CODEGRAPH_ITEST_ROOT"] = ITEST_ROOT
    os.environ["INDEXING_ALLOWED_ROOTS"] = json.dumps([ITEST_ROOT])


def pytest_configure(config) -> None:
    config.addinivalue_line(
        "markers",
        "integration: needs real ephemeral Postgres/Redis/Neo4j/Weaviate (CI `integration` job only)",
    )


def _assert_backends_look_fresh() -> None:
    """Guard 5: a real deployment has a large graph and a long build
    history; a CI service container starts empty."""
    import psycopg
    from neo4j import GraphDatabase

    driver = GraphDatabase.driver(
        os.environ["NEO4J_URI"],
        auth=(os.environ.get("NEO4J_USERNAME", "neo4j"), os.environ.get("NEO4J_PASSWORD", "")),
    )
    try:
        with driver.session() as session:
            nodes = session.run("MATCH (n) RETURN count(n) AS n").single()["n"]
    finally:
        driver.close()
    if nodes > _MAX_FRESH_NEO4J_NODES:
        pytest.exit(
            f"REFUSING: Neo4j already holds {nodes} nodes — not a fresh CI service container", returncode=4
        )
    with psycopg.connect(os.environ["POSTGRES_DSN"]) as conn, conn.cursor() as cur:
        cur.execute("SELECT to_regclass('public.build_registry') IS NOT NULL")
        if cur.fetchone()[0]:
            cur.execute("SELECT count(*) FROM build_registry")
            builds = cur.fetchone()[0]
            if builds > _MAX_FRESH_BUILDS:
                pytest.exit(
                    f"REFUSING: build_registry has {builds} rows — not a fresh CI service container",
                    returncode=4,
                )


@pytest.fixture(scope="session", autouse=True)
def _integration_session():
    """Session setup: freshness check, lift the reset() guard (only here,
    only after every guard above passed), pick the embedder."""
    if not INTEGRATION_ENABLED:  # pragma: no cover — directory is not collected then
        pytest.skip("integration guards not satisfied")
    _assert_backends_look_fresh()

    mp = pytest.MonkeyPatch()
    # Real-backend reset() refuses under pytest (app/core/test_guard.py) —
    # correct everywhere else, but a full build resets its own NEW gen, so
    # the code under test cannot run with it. Lifted for this session only.
    import app.core.test_guard as test_guard

    mp.setattr(test_guard, "refuse_reset_under_pytest", lambda backend: None)

    from _itest import install_embedder

    install_embedder(mp)
    yield
    mp.undo()
