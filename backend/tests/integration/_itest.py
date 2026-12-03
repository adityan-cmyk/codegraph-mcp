"""Helpers for the integration suite: backend wipes, singleton resets,
fixture repos, direct backend probes. Imported only after conftest.py's
guards passed (the module is never collected otherwise)."""

import hashlib
import logging
import math
import os
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from urllib.parse import urlparse

import pytest

logger = logging.getLogger(__name__)

# --- embedder ----------------------------------------------------------------

_MODEL_DIR = "models--BAAI--bge-base-en-v1.5"
# same width as bge-base: the embedding cache (app/rag/embedding_cache.py)
# stores vectors with the model's declared dims
FAKE_DIM = 768


def _baked_model_present() -> bool:
    if os.environ.get("CODEGRAPH_INTEGRATION_FAKE_EMBEDDER") == "1":
        return False
    hf_home = os.environ.get("HF_HOME") or os.path.expanduser("~/.cache/huggingface")
    revision = os.environ.get("EMBED_MODEL_REVISION", "")
    snapshots = Path(hf_home) / "hub" / _MODEL_DIR / "snapshots"
    if revision:
        return (snapshots / revision).is_dir()
    return snapshots.is_dir() and any(snapshots.iterdir())


def fake_embed_texts(texts: list[str]) -> list[list[float]]:
    """Deterministic unit vectors from sha256 — same text, same vector."""
    out = []
    for text in texts:
        values: list[float] = []
        counter = 0
        while len(values) < FAKE_DIM:
            digest = hashlib.sha256(f"{counter}:{text}".encode()).digest()
            values.extend((b / 127.5) - 1.0 for b in digest)
            counter += 1
        values = values[:FAKE_DIM]
        norm = math.sqrt(sum(v * v for v in values)) or 1.0
        out.append([v / norm for v in values])
    return out


def install_embedder(mp: pytest.MonkeyPatch) -> str:
    """Use the image's baked model when present (no hub access needed);
    otherwise a deterministic fake keeps the run short and offline."""
    import app.rag.retrieval.weaviate_semantic as ws

    if _baked_model_present():
        try:
            ws._get_embed_model()
            logger.warning("integration: using the baked embedding model")
            return "baked"
        except Exception:
            logger.warning("integration: baked model failed to load — using the fake embedder", exc_info=True)
    mp.setattr(ws, "embed_texts", fake_embed_texts)
    logger.warning("integration: using the deterministic fake embedder")
    return "fake"


# --- direct backend clients ----------------------------------------------------


def neo4j_driver():
    from neo4j import GraphDatabase

    return GraphDatabase.driver(
        os.environ["NEO4J_URI"],
        auth=(os.environ.get("NEO4J_USERNAME", "neo4j"), os.environ.get("NEO4J_PASSWORD", "")),
    )


def neo4j_rows(query: str, **params) -> list[dict]:
    driver = neo4j_driver()
    try:
        with driver.session() as session:
            return [record.data() for record in session.run(query, **params)]
    finally:
        driver.close()


def graph_gens() -> list[int]:
    rows = neo4j_rows("MATCH (n:Symbol) WHERE n.gen IS NOT NULL RETURN DISTINCT n.gen AS gen")
    return sorted(r["gen"] for r in rows)


def graph_symbols(gen: int) -> dict[str, dict]:
    rows = neo4j_rows(
        "MATCH (n:Symbol {gen: $gen}) WHERE n.kind IS NOT NULL "
        "RETURN n.id AS id, n.kind AS kind, n.file_path AS file_path",
        gen=gen,
    )
    return {r["id"]: r for r in rows}


def graph_edges(gen: int) -> set[tuple[str, str, str, tuple[str, ...]]]:
    """{(source, relation, target, sorted usage_modes)} in one gen."""
    rows = neo4j_rows(
        "MATCH (s:Symbol {gen: $gen})-[r:CALLS|USES]->(t:Symbol {gen: $gen}) "
        "RETURN s.id AS s, type(r) AS rel, t.id AS t, r.usage_modes AS modes",
        gen=gen,
    )
    return {(r["s"], r["rel"].lower(), r["t"], tuple(sorted(r["modes"] or ()))) for r in rows}


def graph_marker_gen() -> int | None:
    rows = neo4j_rows("MATCH (m:IndexMeta {key: 'graph'}) RETURN m.active_gen AS gen")
    return rows[0]["gen"] if rows else None


def weaviate_client():
    import weaviate

    parsed = urlparse(os.environ["WEAVIATE_URL"])
    return weaviate.connect_to_local(host=parsed.hostname or "localhost", port=parsed.port or 8080)


def weaviate_collections() -> set[str]:
    client = weaviate_client()
    try:
        return set(client.collections.list_all())
    finally:
        client.close()


def weaviate_objects(collection: str) -> list[dict]:
    client = weaviate_client()
    try:
        coll = client.collections.get(collection)
        return [dict(obj.properties) for obj in coll.iterator()]
    finally:
        client.close()


def pg_rows(sql: str, params: tuple = ()) -> list[dict]:
    import psycopg
    from psycopg.rows import dict_row

    with psycopg.connect(os.environ["POSTGRES_DSN"], row_factory=dict_row) as conn, conn.cursor() as cur:
        cur.execute(sql, params)
        return list(cur.fetchall()) if cur.description else []


def build_row(build_id: str) -> dict:
    rows = pg_rows("SELECT * FROM build_registry WHERE build_id = %s", (build_id,))
    return rows[0] if rows else {}


def redis_client():
    import redis

    return redis.Redis.from_url(os.environ["REDIS_URL"], socket_timeout=5)


# --- wipes / singleton resets ---------------------------------------------------


def wait_until(predicate, timeout: float = 60.0, interval: float = 0.5, what: str = "condition"):
    deadline = time.monotonic() + timeout
    while True:
        value = predicate()
        if value:
            return value
        if time.monotonic() >= deadline:
            raise AssertionError(f"timed out after {timeout:.0f}s waiting for {what}")
        time.sleep(interval)


def _quiesce_background_work() -> None:
    """Let a previous test's semantic rebuild / gen cleanup threads finish —
    a late cleanup thread would delete the NEXT test's gens."""
    from app.rag import indexing_service

    wait_until(lambda: not indexing_service.semantic_rebuild_is_in_progress(), timeout=300,
               what="semantic rebuild to finish")
    for thread in threading.enumerate():
        if thread is not threading.current_thread() and thread.name.startswith(
            ("graph-cleanup-", "semantic-rebuild")
        ):
            thread.join(timeout=120)


def _wipe_backends() -> None:
    driver = neo4j_driver()
    try:
        with driver.session() as session:
            session.run("MATCH (n) DETACH DELETE n").consume()
    finally:
        driver.close()

    client = weaviate_client()
    try:
        client.collections.delete_all()
    finally:
        client.close()

    tables = [r["tablename"] for r in pg_rows("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")]
    if tables:
        quoted = ", ".join(f'"{t}"' for t in tables)
        pg_rows(f"TRUNCATE {quoted} RESTART IDENTITY CASCADE")  # noqa: S608 — names from pg_tables

    redis_client().flushdb()


def _reset_singletons() -> None:
    import app.core.query_cache as query_cache
    import app.indexer.role as role
    from app.rag.retrieval.graph import graph_index
    from app.rag.retrieval.semantic import semantic_index

    with graph_index._lock:
        backends = [graph_index._backend, *graph_index._history]
        graph_index._backend = None
        graph_index._history = []
    for backend in backends:
        if backend is not None and hasattr(backend, "close"):
            try:
                backend.close()
            except Exception:
                logger.debug("closing a graph backend failed", exc_info=True)

    # WeaviateSemanticIndex: drop the client so the next call re-detects the
    # (now empty) active collection from scratch
    with semantic_index._lock:
        client = semantic_index._client
        semantic_index._client = None
        semantic_index._active_collection = "CodeChunk"
        semantic_index._shadow_collection = None
        semantic_index._collection_history = []
        semantic_index._rolled_back_from = None
        semantic_index._collection_cache = {}
    if client is not None:
        try:
            client.close()
        except Exception:
            logger.debug("closing the weaviate client failed", exc_info=True)

    with query_cache._CLIENT_LOCK:
        query_cache._CLIENT = None
        query_cache._NEXT_CONNECT_AT = 0.0
    role._ROLE = "api"


class IntegrationTestCase(unittest.TestCase):
    """Every test starts from empty backends and fresh in-process state."""

    def setUp(self) -> None:
        _quiesce_background_work()
        _wipe_backends()
        _reset_singletons()
        self.mp = pytest.MonkeyPatch()
        self.addCleanup(self.mp.undo)

    def tearDown(self) -> None:
        _quiesce_background_work()


# --- fixture repositories ------------------------------------------------------

RUST_V1 = {
    "src/billing.rs": (
        "pub struct Invoice {\n"
        "    pub amount: u64,\n"
        "}\n"
        "\n"
        "impl Invoice {\n"
        "    pub fn new(amount: u64) -> Self {\n"
        "        Invoice { amount }\n"
        "    }\n"
        "}\n"
        "\n"
        "pub fn save_invoice(invoice: &Invoice) -> bool {\n"
        "    invoice.amount > 0\n"
        "}\n"
        "\n"
        "pub fn create_invoice(amount: u64) -> bool {\n"
        "    let invoice = Invoice::new(amount);\n"
        "    save_invoice(&invoice)\n"
        "}\n"
        "\n"
        "pub fn legacy_total(a: u64, b: u64) -> u64 {\n"
        "    a + b\n"
        "}\n"
    ),
    "src/ledger.rs": (
        "use crate::billing::create_invoice;\n"
        "\n"
        "pub fn post_ledger(amount: u64) -> bool {\n"
        "    create_invoice(amount)\n"
        "}\n"
    ),
}

# v2: legacy_total deleted, refund_invoice added
RUST_V2 = {
    **RUST_V1,
    "src/billing.rs": RUST_V1["src/billing.rs"].replace(
        "pub fn legacy_total(a: u64, b: u64) -> u64 {\n    a + b\n}\n",
        "pub fn refund_invoice(amount: u64) -> bool {\n    create_invoice(amount)\n}\n",
    ),
}

# v3: adds a third module
RUST_V3 = {
    **RUST_V2,
    "src/audit.rs": "pub fn audit_ledger(amount: u64) -> bool {\n    amount > 0\n}\n",
}

PYTHON_FILES = {
    "pkg/__init__.py": "",
    "pkg/service.py": (
        "class Ledger:\n"
        "    def post(self, amount):\n"
        "        return validate(amount)\n"
        "\n"
        "\n"
        "def validate(amount):\n"
        "    return amount > 0\n"
    ),
}


def _git(repo: Path, *args: str) -> None:
    subprocess.run(  # noqa: S603 — fixed git argv, shell=False
        ["git", "-c", "user.name=itest", "-c", "user.email=itest@example.invalid",  # noqa: S607
         "-c", "commit.gpgsign=false", *args],
        cwd=repo, check=True, capture_output=True, timeout=30,
    )


class FixtureRepo:
    """A tiny git repo under CODEGRAPH_ITEST_ROOT (an allowed indexing root)."""

    def __init__(self, files: dict[str, str]) -> None:
        root = os.environ["CODEGRAPH_ITEST_ROOT"]
        self.path = Path(tempfile.mkdtemp(prefix="repo-", dir=root))
        _git(self.path, "init", "-q")
        self.commit(files, "v1")

    def commit(self, files: dict[str, str], message: str) -> None:
        for existing in self.path.rglob("*"):
            if existing.is_file() and ".git" not in existing.relative_to(self.path).parts:
                rel = existing.relative_to(self.path).as_posix()
                if rel not in files:
                    existing.unlink()
        for rel, text in files.items():
            target = self.path / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8")
        _git(self.path, "add", "-A")
        _git(self.path, "commit", "-q", "--allow-empty", "-m", message)


def python_parsing_available() -> bool:
    try:
        from app.rag.languages._treesitter import get_parser

        get_parser("python", "python")
        return True
    except Exception:
        return False


def full_build(repo: FixtureRepo):
    """index_rust_repository + the registry/pointer state it produced."""
    from app.core.index_store import index_control_store
    from app.rag.indexing_service import index_rust_repository
    from app.rag.reinforcement import build_registry

    result = index_rust_repository(str(repo.path))
    active = build_registry.get_active_build()
    pointer = index_control_store.read_pointer()
    return result, active, pointer
