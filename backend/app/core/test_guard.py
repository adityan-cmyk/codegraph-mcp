"""Guard against tests wiping real backends.

pytest sets PYTEST_CURRENT_TEST during each test. If that variable is set,
reset() methods on REAL backend implementations (Postgres, Neo4j, Weaviate)
must refuse to run — a test setUp() calling reset() against live infrastructure
deletes production index data.

Tests should run against in-memory fakes (see tests/unit/conftest.py, which
strips backend env vars). If you genuinely need to reset a real backend, do it
via the admin API or psql/cypher-shell directly — never from a test.

The ONE exception is the CI integration suite (tests/integration), which runs
against throwaway service containers: it sets BOTH
CODEGRAPH_TESTS_ALLOW_REAL_BACKENDS=1 and CODEGRAPH_INTEGRATION_EPHEMERAL=1
(and its conftest verifies the hosts/freshness before importing the app).
Either flag alone is not enough — the historical ALLOW flag on its own is
exactly the 2026-09-29 outage configuration.
"""

import os


def _ephemeral_opt_in() -> bool:
    return (
        os.environ.get("CODEGRAPH_TESTS_ALLOW_REAL_BACKENDS") == "1"
        and os.environ.get("CODEGRAPH_INTEGRATION_EPHEMERAL") == "1"
    )


def refuse_reset_under_pytest(backend: str) -> None:
    if os.environ.get("PYTEST_CURRENT_TEST") and not _ephemeral_opt_in():
        raise RuntimeError(
            f"Refusing to reset real {backend} while running under pytest — "
            "this would wipe live index data. Run tests via scripts/run-tests.sh "
            "(network-isolated container). If you intentionally set "
            "CODEGRAPH_TESTS_ALLOW_REAL_BACKENDS=1, unset it (only the CI integration "
            "suite, with CODEGRAPH_INTEGRATION_EPHEMERAL=1 as well, may reset real backends)."
        )
