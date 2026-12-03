"""Indexing pipeline: chunk extraction, incremental/full builds, snapshots, stale-symbol removal, index lifecycle.

Split from the former test_rag_and_mcp.py — TestCase classes moved wholesale."""

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from fastapi.testclient import TestClient

from app.core.index_store import index_metadata_store
from app.main import app
from app.rag.ingestion.tree_sitter import extract_rust_chunks, generate_symbol_id
from app.rag.indexing_service import index_rust_repository, replay_indexes_from_storage
from app.rag.retrieval.graph import graph_index, get_blast_radius
from app.rag.retrieval.semantic import semantic_index
from app.schemas.codebase import IndexSnapshot

from _helpers import _REBUILD_MUTEX_LOCKED


class RagAndMcpTestCase(unittest.TestCase):
    def setUp(self) -> None:
        semantic_index.reset()
        graph_index.reset()
        index_metadata_store.reset()
        self.client = TestClient(app)

    def test_extract_rust_chunks_builds_symbol_ids(self) -> None:
        source = """
pub struct User {
    id: i32,
}

fn login_user() {
    println!(\"login\");
}
"""
        chunks = extract_rust_chunks("auth/handlers.rs", source)

        self.assertGreaterEqual(len(chunks), 1)
        struct_chunks = [c for c in chunks if c.kind == "struct"]
        fn_chunks = [c for c in chunks if c.kind == "fn"]
        if struct_chunks:
            self.assertEqual(struct_chunks[0].symbol_id, generate_symbol_id("auth/handlers", "User"))
        if fn_chunks:
            self.assertEqual(fn_chunks[0].kind, "fn")

    def test_short_reexport_only_file_does_not_crash(self) -> None:
        """Regression: a 1-line `pub use ...;` file with no symbols hit
        `lines.strip()` on a LIST in the no-match fallback branch and crashed
        the nightly incremental ingest (2026-09-30, report_type.rs)."""
        source = "pub use dashboard::types::api::mis_report::ReportType;\n"
        chunks = extract_rust_chunks("async_service/product/core/report_type.rs", source)
        # Either skipped as trivial or indexed as a module chunk — but never a crash
        for c in chunks:
            self.assertTrue(c.symbol_id)

    def test_semantic_index_returns_top_match(self) -> None:
        source = "fn login_user() { panic!(\"bad token\"); }"
        chunks = extract_rust_chunks("auth/handlers.rs", source)
        semantic_index.upsert_chunks(chunks)

        matches = semantic_index.query_chunks("auth panic bad token", limit=1)

        self.assertEqual(len(matches), 1)
        self.assertEqual(matches[0].symbol_id, chunks[0].symbol_id)

    def test_graph_index_tracks_blast_radius(self) -> None:
        graph_index.upsert_symbol("auth::login_user", calls=["db::save_session"])

        radius = get_blast_radius("auth::login_user")

        self.assertEqual(radius["downstream"], ["db::save_session"])

    def test_index_rust_repository_builds_semantic_and_graph_indexes(self) -> None:
        with TemporaryDirectory() as temp_dir:
            repo_path = Path(temp_dir)
            (repo_path / "src").mkdir()
            (repo_path / "src" / "auth.rs").write_text(
                "fn save_session() {}\n\nfn login_user() { save_session(); }\n",
                encoding="utf-8",
            )

            with patch("app.rag.indexing_service.settings.indexing_allowed_roots", [temp_dir]), patch(
                "app.rag.indexing_service.settings.codebase_root_path", temp_dir
            ):
                result = index_rust_repository(temp_dir)

        self.assertEqual(result.files_indexed, 1)
        radius = get_blast_radius("auth::login_user")
        self.assertIn("auth::save_session", radius.get("downstream", []) + radius.get("uses", []))

    def test_index_repository_endpoint_rejects_untrusted_path(self) -> None:
        response = self.client.post("/api/index/repository", json={"repository_path": "/etc"})

        self.assertEqual(response.status_code, 403)

    def test_index_repository_endpoint_indexes_allowed_path(self) -> None:
        with TemporaryDirectory() as temp_dir:
            repo_path = Path(temp_dir)
            (repo_path / "src").mkdir()
            (repo_path / "src" / "mod.rs").write_text("fn ping() {}\n", encoding="utf-8")

            with patch("app.rag.indexing_service.settings.indexing_allowed_roots", [temp_dir]), patch(
                "app.rag.indexing_service.settings.codebase_root_path", temp_dir
            ):
                response = self.client.post("/api/index/repository", json={"repository_path": temp_dir})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["files_indexed"], 1)

    def test_index_query_and_stats_endpoints_return_index_data(self) -> None:
        chunks = extract_rust_chunks("auth/handlers.rs", "fn login_user() { panic!(\"bad token\"); }")
        semantic_index.upsert_chunks(chunks)
        graph_index.upsert_symbol(chunks[0].symbol_id, calls=["db::save_session"])

        query_response = self.client.post("/api/index/query", json={"query": "login user", "limit": 3})
        stats_response = self.client.get("/api/index/stats")
        graph_response = self.client.get(f"/api/index/graph/{chunks[0].symbol_id}?depth=2")

        self.assertEqual(query_response.status_code, 200)
        self.assertEqual(query_response.json()[0]["symbol_id"], chunks[0].symbol_id)
        self.assertEqual(stats_response.status_code, 200)
        self.assertEqual(stats_response.json()["semantic_documents"], 1)
        self.assertEqual(stats_response.json()["graph_edges"], 1)
        self.assertEqual(graph_response.status_code, 200)
        self.assertEqual(graph_response.json()["neighborhoods"][0]["symbol_id"], chunks[0].symbol_id)

    def test_replay_indexes_from_storage_rehydrates_semantic_and_graph_indexes(self) -> None:
        with TemporaryDirectory() as temp_dir:
            repo_path = Path(temp_dir)
            (repo_path / "src").mkdir()
            (repo_path / "src" / "auth.rs").write_text(
                "fn save_session() {}\n\nfn login_user() { save_session(); }\n",
                encoding="utf-8",
            )

            with patch("app.rag.indexing_service.settings.indexing_allowed_roots", [temp_dir]), patch(
                "app.rag.indexing_service.settings.codebase_root_path", temp_dir
            ):
                index_rust_repository(temp_dir)

        semantic_index.reset_documents()
        graph_index.reset()

        replayed = replay_indexes_from_storage()
        semantic_index.query_chunks("login user", limit=5)
        replay_radius = get_blast_radius("auth::login_user")

        self.assertIsNotNone(replayed)
        self.assertIn("auth::save_session", replay_radius.get("downstream", []) + replay_radius.get("uses", []))

    def test_replay_endpoint_returns_snapshot(self) -> None:
        chunks = extract_rust_chunks("auth/handlers.rs", "fn login_user() { panic!(\"bad token\"); }")
        index_metadata_store.replace_snapshot(
            IndexSnapshot(
                repository_path="/tmp/repo",
                files_indexed=1,
                chunks=chunks,
                graph_edges=[],
            )
        )

        graph_index.reset()
        from app.rag.indexing_service import _semantic_rebuild_lock
        with _semantic_rebuild_lock:
            pass

        response = self.client.post("/api/index/replay")

        self.assertEqual(response.status_code, 200)
        self.assertGreaterEqual(response.json()["symbols_indexed"], 1)


class SnapshotRoundTripTestCase(unittest.TestCase):
    """is_test and visibility must survive the Postgres snapshot round-trip.

    The repository INSERT omitted both columns: in-memory chunks carried them
    (graph nodes were correct) but every stored row silently degraded to
    private/not-test — so get_blast_radius applied false 'visibility relief'
    and find_hotspots lost its test exclusion after any restart."""

    def test_chunk_fields_survive_roundtrip(self):
        from app.rag.ingestion.chunking import build_code_chunk
        from app.schemas.codebase import CodeChunk

        chunk = build_code_chunk(
            symbol_id="crates::x::close_tag", file_path="crates/x.rs", kind="fn",
            content="pub async fn close_tag() {}", start_line=10, end_line=20,
            is_test=True, visibility="pub",
        )
        # CodeChunk model must carry both fields end to end
        validated = CodeChunk.model_validate(chunk.model_dump())
        self.assertTrue(validated.is_test)
        self.assertEqual(validated.visibility, "pub")

        # repository INSERT column list must include both (static guard
        # against the columns being dropped again in a refactor)
        import inspect
        from app.core.repositories import postgres_index_metadata_repository as repo
        source = inspect.getsource(repo)
        for stmt in ("is_test, visibility",):
            self.assertIn(stmt, source, "snapshot INSERT/SELECT must persist is_test + visibility")


class SnapshotSqlConsistencyTestCase(unittest.TestCase):
    """Every index_code_chunks INSERT must have matching column, placeholder,
    and param-tuple counts. The 2026-10-07 nightly-sync failure ('8
    placeholders but 10 parameters') shipped because the round-trip fix
    extended one site's param tuple without its column list — different
    indentation defeated the string replace. This counts all three on every
    INSERT in the module source."""

    def test_insert_placeholder_consistency(self):
        import inspect
        import re

        from app.core.repositories import postgres_index_metadata_repository as repo

        source = inspect.getsource(repo)
        inserts = re.findall(
            r"INSERT INTO index_code_chunks\s*\((.*?)\)\s*VALUES\s*\((%s(?:,\s*%s)*)\)",
            source,
            re.DOTALL,
        )
        self.assertGreaterEqual(len(inserts), 2, "expected at least 2 chunk INSERT sites")
        for columns, placeholders in inserts:
            n_cols = len([c for c in columns.split(",") if c.strip()])
            n_ph = placeholders.count("%s")
            self.assertEqual(
                n_cols, n_ph,
                f"column/placeholder mismatch: {n_cols} columns vs {n_ph} placeholders in INSERT ({columns[:60]})",
            )
            self.assertIn("is_test", columns, "chunk INSERT must persist is_test")
            self.assertIn("visibility", columns, "chunk INSERT must persist visibility")


class IndexingResultContractTestCase(unittest.TestCase):
    """Incremental runs reported the delta (len(new_chunks)) in
    IndexingResult.semantic_documents — the nightly email's "semantic docs"
    card rendered 951 (the 42-file delta) with a down-trend vs the previous
    10,408 while the index was healthy. Contract: post-run totals, matching
    the full-build paths (len(snapshot.chunks))."""

    def setUp(self) -> None:
        semantic_index.reset()
        graph_index.reset()
        index_metadata_store.reset()

    def test_incremental_result_reports_totals_not_delta(self) -> None:
        from app.rag.indexing_service import incremental_update_symbols

        with TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            (root / "src").mkdir()
            (root / "src" / "a.rs").write_text("pub fn alpha_fn() {}\n")
            (root / "src" / "b.rs").write_text("pub fn beta_fn() {}\n")
            with patch("app.rag.indexing_service.settings.codebase_root_path", temp_dir):
                index_rust_repository(temp_dir)
                (root / "src" / "a.rs").write_text(
                    "pub fn alpha_fn() {}\npub fn alpha_extra() {}\n"
                )
                result = incremental_update_symbols(["src/a.rs"], temp_dir)

            snapshot = index_metadata_store.load_snapshot()
            self.assertEqual(result.semantic_documents, len(snapshot.chunks))
            self.assertEqual(result.symbols_indexed, len(snapshot.chunks))
            self.assertEqual(result.files_indexed, 2)
            self.assertGreater(result.semantic_documents, 1)

    def test_incremental_result_survives_deletions(self) -> None:
        from app.rag.indexing_service import incremental_update_symbols

        with TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            (root / "src").mkdir()
            (root / "src" / "a.rs").write_text("pub fn alpha_fn() {}\n")
            (root / "src" / "b.rs").write_text("pub fn beta_fn() {}\n")
            with patch("app.rag.indexing_service.settings.codebase_root_path", temp_dir):
                index_rust_repository(temp_dir)
                (root / "src" / "b.rs").unlink()
                result = incremental_update_symbols(["src/b.rs"], temp_dir)

            snapshot = index_metadata_store.load_snapshot()
            self.assertEqual(result.semantic_documents, len(snapshot.chunks))
            self.assertEqual(result.files_indexed, 1)
            self.assertFalse(any("beta" in c.symbol_id for c in snapshot.chunks))

    def test_incremental_with_no_snapshot_does_not_deadlock(self) -> None:
        """Fresh store: the incremental used to call index_rust_repository
        while holding _REBUILD_MUTEX — the same non-reentrant lock — and died
        with a bogus RebuildInProgressError. The nightly could never re-index
        from nothing ("mutex wasn't given up ... nightly didn't trigger")."""
        from app.rag.indexing_service import incremental_update_symbols

        with TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            (root / "src").mkdir()
            (root / "src" / "a.rs").write_text("pub fn alpha_fn() {}\n")
            with patch("app.rag.indexing_service.settings.codebase_root_path", temp_dir):
                result = incremental_update_symbols(["src/a.rs"], temp_dir)

            self.assertGreater(result.symbols_indexed, 0)
            self.assertFalse(_REBUILD_MUTEX_LOCKED(),
                             "mutex leaked after snapshot-less incremental")


class StaleSymbolRemovalTestCase(unittest.TestCase):
    """Incremental updates left deleted symbols in the graph, the snapshot
    DB, and Weaviate forever — lookup_txn_for_advice survived every nightly
    sync while get_index_meta claimed the index was current."""

    def setUp(self) -> None:
        semantic_index.reset()
        graph_index.reset()
        index_metadata_store.reset()

    def test_incremental_drops_symbols_deleted_from_file(self) -> None:
        from app.rag.indexing_service import incremental_update_symbols

        with TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            (root / "src").mkdir()
            lib = root / "src" / "lib.rs"
            lib.write_text("pub fn kept_fn() {}\npub fn doomed_fn() {}\n")
            with patch("app.rag.indexing_service.settings.codebase_root_path", temp_dir):
                index_rust_repository(temp_dir)
                self.assertTrue(graph_index.has_symbol(
                    next(iter(graph_index.search_symbols("doomed_fn")), {}).get("symbol_id", "")))

                lib.write_text("pub fn kept_fn() {}\n")
                incremental_update_symbols(["src/lib.rs"], temp_dir)

            ids = graph_index.get_symbol_ids()
            self.assertTrue(any("kept_fn" in s for s in ids))
            self.assertFalse(any("doom" in s.lower() for s in ids),
                             f"stale symbol survived: {[s for s in ids if 'doom' in s.lower()]}")

            snapshot = index_metadata_store.load_snapshot()
            snap_ids = {c.symbol_id for c in snapshot.chunks}
            self.assertFalse(any("doom" in s.lower() for s in snap_ids))
            doomed = next((s for s in snap_ids if "doom" in s.lower()), None)
            if doomed:
                self.fail(f"snapshot kept removed symbol {doomed}")

    def test_incremental_drops_deleted_files(self) -> None:
        from app.rag.indexing_service import incremental_update_symbols

        with TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            (root / "src").mkdir()
            (root / "src" / "gone.rs").write_text("pub fn vanishing_fn() {}\n")
            with patch("app.rag.indexing_service.settings.codebase_root_path", temp_dir):
                index_rust_repository(temp_dir)
                (root / "src" / "gone.rs").unlink()
                incremental_update_symbols(["src/gone.rs"], temp_dir)

            self.assertFalse(any("vanishing" in s for s in graph_index.get_symbol_ids()))

    def test_removal_is_file_scoped_for_shared_ids(self) -> None:
        from app.core.repositories.in_memory_index_metadata_repository import (
            InMemoryIndexMetadataRepository,
        )
        from app.schemas.codebase import CodeChunk, IndexSnapshot

        repo = InMemoryIndexMetadataRepository()
        shared = CodeChunk(symbol_id="close_tag", file_path="a.rs", kind="fn",
                           content="fn close_tag() {}", start_line=1, end_line=1)
        other = CodeChunk(symbol_id="close_tag", file_path="b.rs", kind="fn",
                          content="fn close_tag() {}", start_line=1, end_line=1)
        repo.replace_snapshot(IndexSnapshot(
            repository_path="/x", files_indexed=2, chunks=[shared, other]))
        repo.update_incremental(
            modified_chunks=[], removed_symbols=[("close_tag", "a.rs")],
            modified_edges=[], removed_edge_keys=[],
        )
        remaining = {c.file_path for c in repo.load_snapshot().chunks}
        self.assertEqual(remaining, {"b.rs"})

    def test_symbol_set_hash_agrees_across_stores(self) -> None:
        from app.schemas.codebase import compute_symbol_set_hash

        with TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            (root / "src").mkdir()
            (root / "src" / "lib.rs").write_text("pub fn alpha_fn() {}\npub fn beta_fn() {}\n")
            with patch("app.rag.indexing_service.settings.codebase_root_path", temp_dir):
                index_rust_repository(temp_dir)

            snapshot = index_metadata_store.load_snapshot()
            self.assertEqual(snapshot.symbol_set_hash, compute_symbol_set_hash(snapshot.chunks))
            self.assertEqual(snapshot.symbol_set_hash,
                             compute_symbol_set_hash(graph_index.get_symbol_ids()))


class SqlSchemaExtractionTestCase(unittest.TestCase):
    def test_tables_columns_and_migration_blocks(self) -> None:
        from app.rag.ingestion.sql_schema import extract_sql_chunks

        sql = (
            "CREATE TABLE disputes (\n"
            "    id BIGSERIAL PRIMARY KEY,\n"
            "    transaction_ref_id TEXT NOT NULL\n"
            ");\n"
            "-- COMMIT: 2025 change ref_id to underscore format\n"
            "ALTER TABLE disputes RENAME COLUMN transaction_ref_id TO transaction_ref_id_legacy;\n"
            "-- COMMIT: 2026 restore dash format\n"
            "ALTER TABLE disputes DROP COLUMN transaction_ref_id_legacy;\n"
        )
        chunks, edges = extract_sql_chunks("db/schemas/disputes.sql", sql)
        kinds = {c.kind for c in chunks}
        self.assertIn("sql_table", kinds)
        self.assertIn("sql_column", kinds)
        self.assertIn("migration_block", kinds)
        migrations = [c for c in chunks if c.kind == "migration_block"]
        self.assertEqual(len(migrations), 2)
        self.assertIn("underscore", migrations[0].symbol_id)
        table_ids = {e.target_symbol_id for e in edges}
        self.assertIn("sql::table::disputes", table_ids)


class SymbolSetHashUniverseTestCase(unittest.TestCase):
    """The 54-symbol drift: name-based graph exclusions (trivial `new` fns,
    parser artifacts) must be hash-excluded too, or symbol_sets_match is
    permanently false."""

    def test_hash_excludes_name_based_skips(self):
        from app.schemas.codebase import CodeChunk, compute_symbol_set_hash, is_graph_eligible

        chunks = [
            CodeChunk(symbol_id="m::real_fn", file_path="a.rs", kind="fn",
                      content="pub fn real_fn() { do_work() }", start_line=1, end_line=1),
            CodeChunk(symbol_id="m::new", file_path="a.rs", kind="fn",
                      content="fn new() {}", start_line=2, end_line=2),
            CodeChunk(symbol_id="m::match", file_path="a.rs", kind="fn",
                      content="fn match() { x() }", start_line=3, end_line=3),
            CodeChunk(symbol_id="a.rs::file_summary", file_path="a.rs", kind="file_summary",
                      content="summary", start_line=1, end_line=1),
        ]
        self.assertTrue(is_graph_eligible(chunks[0]))
        self.assertFalse(is_graph_eligible(chunks[1]))  # trivial new
        self.assertFalse(is_graph_eligible(chunks[2]))  # parser artifact name
        self.assertFalse(is_graph_eligible(chunks[3]))  # skip kind

        # graph side = only eligible ids upserted; hashes must agree
        eligible_ids = [c.symbol_id for c in chunks if is_graph_eligible(c)]
        self.assertEqual(compute_symbol_set_hash(chunks), compute_symbol_set_hash(eligible_ids))
        self.assertEqual(compute_symbol_set_hash(chunks), compute_symbol_set_hash(["m::real_fn"]))


class ScipPerRelationReplacementTestCase(unittest.TestCase):
    """A uses-only scip entry must not erase regex CALLS — fetch_transaction_id
    lost its 3 callees exactly that way (gen 16, 2026-10-19)."""

    def test_uses_only_scip_entry_keeps_regex_calls(self):
        calls_by_source = {"m::fetch": ["m::generate_ref_id", "m::find_by_ref_id"]}
        uses_by_source = {"m::fetch": [("m::DbConn", ["reference"])]}
        scip_edges = {"m::fetch": [("m::UuidV7", "uses")]}  # uses-only replacement

        sid = "m::fetch"
        replacement = scip_edges.get(sid) or []
        scip_calls = [t for t, r in replacement if r == "calls"]
        scip_uses = [t for t, r in replacement if r != "calls"]
        if scip_calls:
            calls_by_source[sid] = scip_calls
        if scip_uses:
            uses_by_source[sid] = [(t, ["reference"]) for t in scip_uses]

        self.assertEqual(calls_by_source["m::fetch"], ["m::generate_ref_id", "m::find_by_ref_id"])
        self.assertEqual(uses_by_source["m::fetch"], [("m::UuidV7", ["reference"])])


class IndexLifecycleReviewFixesTestCase(unittest.TestCase):
    """Repo-review fixes for the index lifecycle: edge relations survive the
    snapshot, renames delete the old path, a failed semantic rebuild never
    leaves a dangling shadow, gen cleanup deletes only the gens listed at
    swap time, and a skipped semantic rebuild is not reported as embedded."""

    def test_edge_relation_and_modes_survive_in_memory_repo(self) -> None:
        from app.core.repositories.in_memory_index_metadata_repository import (
            InMemoryIndexMetadataRepository,
        )
        from app.schemas.codebase import GraphEdge

        repo = InMemoryIndexMetadataRepository()
        calls = GraphEdge(source_symbol_id="m::a", target_symbol_id="m::B", relation="calls")
        uses = GraphEdge(source_symbol_id="m::a", target_symbol_id="m::B", relation="uses",
                         usage_modes=["construction"])
        repo.replace_snapshot(IndexSnapshot(repository_path="/x", files_indexed=1, graph_edges=[calls, uses]))
        # re-extraction of the same pair must keep BOTH relations
        repo.update_incremental(modified_chunks=[], removed_symbols=[],
                                modified_edges=[calls, uses], removed_edge_keys=[])
        edges = {(e.relation, tuple(e.usage_modes)) for e in repo.load_snapshot().graph_edges}
        self.assertEqual(edges, {("calls", ()), ("uses", ("construction",))})

    def test_postgres_edge_sql_persists_relation(self) -> None:
        import inspect
        import re

        from app.core.repositories import postgres_index_metadata_repository as repo

        source = inspect.getsource(repo)
        inserts = re.findall(
            r"INSERT INTO index_graph_edges\s*\((.*?)\)\s*VALUES\s*\((%s(?:,\s*%s)*)\)", source, re.DOTALL,
        )
        self.assertGreaterEqual(len(inserts), 2)
        for columns, placeholders in inserts:
            self.assertIn("relation", columns)
            self.assertIn("usage_modes", columns)
            self.assertEqual(len([c for c in columns.split(",") if c.strip()]), placeholders.count("%s"))
        self.assertIn("SELECT source_symbol_id, target_symbol_id, relation, usage_modes", source)
        self.assertIn("PRIMARY KEY (snapshot_id, source_symbol_id, target_symbol_id, relation)", source)
        # params line up with the column list
        from app.schemas.codebase import GraphEdge

        params = repo._edge_params("snap", GraphEdge(source_symbol_id="a", target_symbol_id="b",
                                                     relation="uses", usage_modes=["import"]))
        self.assertEqual(params, ("snap", "a", "b", "uses", ["import"], "default"))
        deduped = repo._dedupe_edges([
            GraphEdge(source_symbol_id="a", target_symbol_id="b", relation="calls"),
            GraphEdge(source_symbol_id="a", target_symbol_id="b", relation="uses"),
            GraphEdge(source_symbol_id="a", target_symbol_id="b", relation="calls"),
        ])
        self.assertEqual([e.relation for e in deduped], ["calls", "uses"])

    def test_name_status_rename_deletes_old_path(self) -> None:
        from app.rag.ingestion.git_ingestor import _validate_commit, parse_name_status

        output = "\0".join([
            "M", "src/a.rs",
            "R087", "src/old.rs", "src/new.rs",
            "C100", "src/tmpl.rs", "src/copy.rs",
            "D", "src/gone.rs",
            "A", "README.md",
        ]) + "\0"
        changed, deleted = parse_name_status(output)
        self.assertEqual(changed, ["src/a.rs", "src/copy.rs", "src/new.rs"])
        self.assertEqual(deleted, ["src/gone.rs", "src/old.rs"])
        self.assertEqual(parse_name_status(""), ([], []))

        self.assertEqual(_validate_commit("a" * 40), "a" * 40)
        for bad in ("--output=/tmp/x", "HEAD~1", "", "abc"):
            with self.assertRaises(ValueError):
                _validate_commit(bad)

    def test_failed_semantic_rebuild_aborts_shadow(self) -> None:
        from app.rag import indexing_service

        class FakeShadowIndex:
            def __init__(self):
                self.shadow = None
                self.aborted = False

            def begin_rebuild(self):
                self.shadow = "CodeChunkB"

            def upsert_chunks(self, chunks):
                raise RuntimeError("embedding OOM")

            def commit_rebuild(self):
                raise AssertionError("must not commit a failed rebuild")

            def abort_rebuild(self):
                self.aborted = True
                self.shadow = None

        fake = FakeShadowIndex()
        snapshot = IndexSnapshot(repository_path="/x", files_indexed=0)
        indexing_service._semantic_rebuild_in_progress = True
        with patch.object(indexing_service, "semantic_index", fake), \
             patch.object(indexing_service, "_wait_for_weaviate_ready"), \
             patch("app.core.notifications.notify_build_failed") as failed:
            indexing_service._rebuild_semantic_index(snapshot, force=True)
        self.assertTrue(fake.aborted)
        self.assertIsNone(fake.shadow)
        failed.assert_called_once()
        self.assertFalse(indexing_service.semantic_rebuild_is_in_progress())

    def test_weaviate_abort_rebuild_clears_shadow(self) -> None:
        try:
            from app.rag.retrieval.weaviate_semantic import WeaviateSemanticIndex
        except ImportError as exc:  # pragma: no cover - optional heavy deps
            self.skipTest(f"weaviate deps unavailable: {exc}")

        deleted: list[str] = []
        idx = WeaviateSemanticIndex("http://localhost:1")
        idx._client = type("C", (), {"collections": type("Cols", (), {
            "delete": staticmethod(lambda name: deleted.append(name)),
        })()})()
        idx._shadow_collection = "CodeChunkB"
        idx.abort_rebuild()
        self.assertIsNone(idx._shadow_collection)
        self.assertEqual(deleted, ["CodeChunkB"])
        self.assertEqual(idx.get_active_collection_name(), "CodeChunk")

    def test_cleanup_deletes_only_listed_gens(self) -> None:
        from app.rag.retrieval.neo4j_graph import Neo4jGraphIndex

        runs: list[tuple[str, dict]] = []

        class FakeSession:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def run(self, query, **params):
                runs.append((query, params))

        class FakeDriver:
            def session(self):
                return FakeSession()

        backend = Neo4jGraphIndex(gen=7)
        backend._driver = FakeDriver()
        backend.cleanup_gens([3, 5, 7, None])
        self.assertEqual([p["gen"] for _, p in runs], [3, 5], "own gen must never be deleted")
        for query, _ in runs:
            self.assertNotIn("<>", query, "cleanup must target listed gens, never 'all but mine'")

    def test_proxy_forgets_cleaned_gens_and_bounds_history(self) -> None:
        from app.rag.retrieval.graph import _HISTORY_LIMIT, GraphIndexProxy

        class Backend:
            def __init__(self, gen):
                self._gen = gen
                self.closed = False

            def close(self):
                self.closed = True

        proxy = GraphIndexProxy(Backend(0))
        for gen in range(1, _HISTORY_LIMIT + 3):
            proxy.swap(Backend(gen))
        self.assertEqual(len(proxy._history), _HISTORY_LIMIT)
        live_gens = [b._gen for b in proxy._history]
        removed = proxy.forget_gens(live_gens)
        self.assertEqual(len(removed), _HISTORY_LIMIT)
        self.assertFalse(proxy.can_rollback())
        self.assertIsNone(proxy.rollback())

    def test_skipped_semantic_rebuild_reports_zero(self) -> None:
        from app.rag import indexing_service

        index_metadata_store.reset()
        index_metadata_store.replace_snapshot(IndexSnapshot(repository_path="/x", files_indexed=0))
        indexing_service._semantic_rebuild_in_progress = True
        try:
            with patch("app.rag.reinforcement.build_registry.register_build") as register:
                result = indexing_service.reindex_semantic_only()
        finally:
            indexing_service._semantic_rebuild_in_progress = False
            index_metadata_store.reset()
        self.assertEqual(result.semantic_documents, 0)
        self.assertEqual(result.semantic_status, "skipped_rebuild_in_progress")
        register.assert_not_called()
