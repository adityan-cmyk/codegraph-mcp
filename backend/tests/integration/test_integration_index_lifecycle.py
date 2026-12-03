"""Index lifecycle against real Neo4j + Weaviate + Postgres: full index, gen
swap and retention, rollback, failed-build isolation, snapshot round-trip.
CI `integration` job only (see conftest.py guards)."""

import pytest

from _itest import (
    PYTHON_FILES,
    RUST_V1,
    RUST_V2,
    RUST_V3,
    FixtureRepo,
    IntegrationTestCase,
    build_row,
    full_build,
    graph_edges,
    graph_gens,
    graph_marker_gen,
    graph_symbols,
    pg_rows,
    python_parsing_available,
    wait_until,
    weaviate_collections,
    weaviate_objects,
)
from app.core.index_store import index_control_store, index_metadata_store
from app.rag import indexing_service
from app.rag.retrieval.graph import graph_index
from app.rag.retrieval.semantic import semantic_index
from app.schemas.codebase import CodeChunk, GraphEdge, IndexSnapshot, compute_symbol_set_hash

pytestmark = pytest.mark.integration


class InjectedGraphFailure(RuntimeError):
    pass


class FullIndexTest(IntegrationTestCase):
    def _assert_indexed(self) -> tuple[int, dict]:
        pointer = index_control_store.read_pointer()
        self.assertIsNotNone(pointer, "a full build must publish the active-build pointer")
        gen = pointer.neo4j_gen
        self.assertEqual(graph_index.serving_gen(), gen)
        self.assertEqual(graph_marker_gen(), gen, "IndexMeta marker must name the serving gen")

        snapshot = index_metadata_store.load_snapshot()
        self.assertIsNotNone(snapshot)
        snapshot_ids = {c.symbol_id for c in snapshot.chunks}

        symbols = graph_symbols(gen)
        self.assertIn("billing::create_invoice", symbols)
        self.assertIn("billing::save_invoice", symbols)
        self.assertIn("ledger::post_ledger", symbols)
        self.assertLessEqual(set(symbols), snapshot_ids, "graph nodes with metadata must come from the snapshot")

        edges = graph_edges(gen)
        self.assertIn(("billing::create_invoice", "calls", "billing::save_invoice", ()), edges)
        # every graph edge is a snapshot edge; USES and CALLS edges keep their usage modes
        snap_edges = {(e.source_symbol_id, e.relation, e.target_symbol_id): e for e in snapshot.graph_edges}
        for source, relation, target, modes in edges:
            self.assertIn((source, relation, target), snap_edges)
            if relation == "uses":
                expected = tuple(sorted(snap_edges[(source, relation, target)].usage_modes or ["reference"]))
                self.assertEqual(modes, expected, f"usage modes of {source} -> {target}")
            else:
                expected = tuple(sorted(snap_edges[(source, relation, target)].usage_modes or ()))
                self.assertEqual(modes, expected, f"call usage modes of {source} -> {target}")

        # the pointer names the promoted snapshot, which is the active one
        self.assertIsNotNone(pointer.snapshot_id)
        self.assertEqual(index_metadata_store.get_active_snapshot_id(), pointer.snapshot_id)

        # Weaviate: every chunk embedded into the serving collection
        collection = pointer.weaviate_collection
        self.assertEqual(semantic_index.get_active_collection_name(), collection)
        objects = weaviate_objects(collection)
        self.assertEqual({o["symbol_id"] for o in objects}, snapshot_ids)
        self.assertTrue(semantic_index.has_symbol("billing::create_invoice"))

        active = build_row(pointer.build_id)
        self.assertEqual(active.get("status"), "active")
        self.assertEqual(active.get("neo4j_gen"), gen)
        # the registry records the collection the build produced, not the one serving at build start
        self.assertEqual(active.get("weaviate_collection"), collection)
        return gen, {"objects": objects, "symbols": symbols, "snapshot": snapshot}

    def test_full_index_rust_fixture(self) -> None:
        repo = FixtureRepo(RUST_V1)
        result, _active, _pointer = full_build(repo)

        self.assertEqual(result.files_indexed, 2)
        self.assertGreater(result.graph_nodes, 0)
        self.assertGreater(result.graph_edges, 0)
        gen, _ = self._assert_indexed()
        self.assertEqual(graph_gens(), [gen])
        snapshot = index_metadata_store.load_snapshot()
        self.assertEqual(len(snapshot.last_indexed_commit), 40, "HEAD of the fixture git repo")

    def test_full_index_rust_and_python_fixture(self) -> None:
        if not python_parsing_available():
            self.skipTest("tree-sitter python grammar unavailable in this image (requirements.txt lacks "
                          "tree-sitter-language-pack, or the grammar was not prefetched)")
        from app.core.config import settings

        self.mp.setattr(settings, "codegraph_languages", "rust,python")
        repo = FixtureRepo({**RUST_V1, **PYTHON_FILES})
        full_build(repo)

        gen, seen = self._assert_indexed()
        py_nodes = [s for s in seen["symbols"].values() if (s["file_path"] or "").endswith("pkg/service.py")]
        self.assertTrue(py_nodes, "python symbols must be in the active gen")
        self.assertTrue([o for o in seen["objects"] if o["language"] == "python"],
                        "python chunks must be in the serving Weaviate collection")
        self.assertTrue([o for o in seen["objects"] if o["language"] == "rust"])


class GenSwapRetentionTest(IntegrationTestCase):
    def test_second_and_third_build_swap_gens_and_retire_old_ones(self) -> None:
        repo = FixtureRepo(RUST_V1)
        _, build1, pointer1 = full_build(repo)
        gen1 = pointer1.neo4j_gen

        repo.commit(RUST_V2, "v2")
        _, build2, pointer2 = full_build(repo)
        gen2 = pointer2.neo4j_gen

        self.assertGreater(gen2, gen1)
        self.assertEqual(graph_index.serving_gen(), gen2)
        self.assertEqual(pointer2.build_id, build2["build_id"])
        self.assertGreater(pointer2.version, pointer1.version)
        self.assertNotEqual(pointer2.weaviate_collection, pointer1.weaviate_collection)
        # N-1 retained for rollback
        self.assertEqual(graph_gens(), [gen1, gen2])
        self.assertIn("billing::legacy_total", graph_symbols(gen1))
        self.assertNotIn("billing::legacy_total", graph_symbols(gen2))
        self.assertIn("billing::refund_invoice", graph_symbols(gen2))
        self.assertEqual(build_row(build1["build_id"])["status"], "superseded")
        self.assertEqual(build_row(build2["build_id"])["status"], "active")
        self.assertEqual(build2["parent_build_id"], build1["build_id"])
        self.assertEqual(weaviate_collections(), {pointer1.weaviate_collection, pointer2.weaviate_collection})

        repo.commit(RUST_V3, "v3")
        _, build3, pointer3 = full_build(repo)
        gen3 = pointer3.neo4j_gen

        self.assertEqual(graph_index.serving_gen(), gen3)
        self.assertEqual(graph_marker_gen(), gen3)
        self.assertEqual(pointer3.build_id, build3["build_id"])
        # gen N-2 is deleted by the post-swap cleanup thread; N-1 stays
        wait_until(lambda: graph_gens() == [gen2, gen3], timeout=90, what=f"gen {gen1} cleanup")
        self.assertIn("audit::audit_ledger", graph_symbols(gen3))
        self.assertEqual(
            [r["status"] for r in pg_rows("SELECT status FROM build_registry ORDER BY created_at")],
            ["superseded", "superseded", "active"],
        )
        # the retired gen left the rollback history too
        self.assertNotIn(gen1, [getattr(b, "_gen", None) for b in graph_index._history])
        self.assertTrue(graph_index.can_rollback())


class RollbackTest(IntegrationTestCase):
    def test_rollback_restores_previous_gen_and_collection(self) -> None:
        repo = FixtureRepo(RUST_V1)
        _, build1, pointer1 = full_build(repo)
        repo.commit(RUST_V2, "v2")
        _, build2, pointer2 = full_build(repo)
        self.assertFalse(graph_index.has_symbol("billing::legacy_total"))
        self.assertFalse(semantic_index.has_symbol("billing::legacy_total"))

        result = indexing_service.rollback_last_build(reason="integration test")

        self.assertNotIn("error", result, result)
        self.assertEqual(result["rolled_back_build"], build2["build_id"])
        self.assertEqual(result["restored_build"], build1["build_id"])
        self.assertEqual(result["restored_weaviate_collection"], pointer1.weaviate_collection)
        # serving reads the restored gen + collection
        self.assertEqual(graph_index.serving_gen(), pointer1.neo4j_gen)
        self.assertEqual(semantic_index.get_active_collection_name(), pointer1.weaviate_collection)
        self.assertTrue(graph_index.has_symbol("billing::legacy_total"))
        self.assertFalse(graph_index.has_symbol("billing::refund_invoice"))
        self.assertTrue(semantic_index.has_symbol("billing::legacy_total"))
        radius = graph_index.get_blast_radius("billing::create_invoice")
        self.assertIn("billing::save_invoice", radius.downstream)
        # persisted: marker, pointer, registry
        self.assertEqual(graph_marker_gen(), pointer1.neo4j_gen)
        pointer = index_control_store.read_pointer()
        self.assertEqual(pointer.build_id, build1["build_id"])
        self.assertEqual(pointer.neo4j_gen, pointer1.neo4j_gen)
        self.assertEqual(pointer.weaviate_collection, pointer1.weaviate_collection)
        self.assertGreater(pointer.version, pointer2.version)
        self.assertEqual(build_row(build1["build_id"])["status"], "active")
        self.assertEqual(build_row(build2["build_id"])["status"], "rolled_back")
        # the snapshot follows: v1 is active again, the pointer names it
        self.assertNotEqual(pointer1.snapshot_id, pointer2.snapshot_id)
        self.assertEqual(result["restored_snapshot_id"], pointer1.snapshot_id)
        self.assertEqual(pointer.snapshot_id, pointer1.snapshot_id)
        self.assertEqual(index_metadata_store.get_active_snapshot_id(), pointer1.snapshot_id)
        restored = {c.symbol_id for c in index_metadata_store.load_snapshot().chunks}
        self.assertIn("billing::legacy_total", restored)
        self.assertNotIn("billing::refund_invoice", restored)


class FailedBuildTest(IntegrationTestCase):
    def test_failed_build_leaves_serving_untouched(self) -> None:
        repo = FixtureRepo(RUST_V1)
        _, build1, pointer1 = full_build(repo)
        gen1 = pointer1.neo4j_gen

        # fail mid-graph: the first symbol of the new gen is written, the second raises
        real_metadata = indexing_service._chunk_graph_metadata
        calls = {"n": 0}

        def failing_metadata(chunk):
            calls["n"] += 1
            if calls["n"] >= 2:
                raise InjectedGraphFailure("injected mid-graph failure")
            return real_metadata(chunk)

        self.mp.setattr(indexing_service, "_chunk_graph_metadata", failing_metadata)
        repo.commit(RUST_V2, "v2")
        with self.assertRaises(InjectedGraphFailure):
            indexing_service.index_rust_repository(str(repo.path))
        self.mp.undo()
        self.assertGreaterEqual(calls["n"], 2)

        # serving untouched
        self.assertEqual(graph_index.serving_gen(), gen1)
        self.assertEqual(graph_marker_gen(), gen1)
        self.assertTrue(graph_index.has_symbol("billing::legacy_total"))
        self.assertFalse(graph_index.has_symbol("billing::refund_invoice"))
        pointer = index_control_store.read_pointer()
        self.assertEqual((pointer.build_id, pointer.neo4j_gen, pointer.weaviate_collection, pointer.version),
                         (pointer1.build_id, gen1, pointer1.weaviate_collection, pointer1.version))
        # partial gen deleted
        self.assertEqual(graph_gens(), [gen1])
        # registry: the failed build is 'failed', the serving one still active
        failed = pg_rows("SELECT * FROM build_registry WHERE build_id <> %s", (build1["build_id"],))
        self.assertEqual(len(failed), 1)
        self.assertEqual(failed[0]["status"], "failed")
        self.assertEqual(failed[0]["neo4j_gen"], gen1 + 1)
        self.assertEqual(build_row(build1["build_id"])["status"], "active")
        # semantic: the shadow is discarded once its embed ends, serving collection intact
        wait_until(lambda: not indexing_service.semantic_rebuild_is_in_progress(), timeout=300,
                   what="aborted semantic shadow to finish")
        self.assertEqual(semantic_index.get_active_collection_name(), pointer1.weaviate_collection)
        self.assertEqual(weaviate_collections(), {pointer1.weaviate_collection})
        self.assertTrue(semantic_index.has_symbol("billing::legacy_total"))
        # snapshot: the failed tree was staged as a candidate and discarded —
        # the active snapshot (what replay rebuilds) is still v1
        self.assertEqual(pointer.snapshot_id, pointer1.snapshot_id)
        self.assertEqual(index_metadata_store.get_active_snapshot_id(), pointer1.snapshot_id)
        self.assertEqual(pg_rows("SELECT snapshot_id FROM index_snapshots WHERE state = 'candidate'"), [])
        replayed_from = {c.symbol_id for c in index_metadata_store.load_snapshot().chunks}
        self.assertIn("billing::legacy_total", replayed_from)
        self.assertNotIn("billing::refund_invoice", replayed_from)


class SnapshotRoundTripTest(IntegrationTestCase):
    def test_snapshot_round_trip_preserves_relations_and_usage_modes(self) -> None:
        def chunk(symbol_id: str, kind: str, line: int) -> CodeChunk:
            return CodeChunk(symbol_id=symbol_id, file_path="src/shapes.rs", kind=kind,
                             content=f"// {symbol_id}\n", start_line=line, end_line=line + 1)

        chunks = [
            chunk("shapes::draw", "fn", 1),
            chunk("shapes::render", "fn", 3),
            chunk("shapes::Shape", "enum", 5),
            chunk("shapes::Canvas", "struct", 7),
            chunk("shapes::fetch_render", "fn", 9),
        ]
        edges = [
            GraphEdge(source_symbol_id="shapes::draw", target_symbol_id="shapes::render", relation="calls"),
            GraphEdge(source_symbol_id="shapes::draw", target_symbol_id="shapes::Shape", relation="uses",
                      usage_modes=["construction", "pattern_match"]),
            GraphEdge(source_symbol_id="shapes::draw", target_symbol_id="shapes::Canvas", relation="uses",
                      usage_modes=["field_declaration"]),
            GraphEdge(source_symbol_id="shapes::render", target_symbol_id="shapes::Canvas", relation="uses",
                      usage_modes=[]),
            # cross-language HTTP link: a CALLS edge that carries usage modes
            GraphEdge(source_symbol_id="shapes::fetch_render", target_symbol_id="shapes::render", relation="calls",
                      usage_modes=["http_route", "route:GET /render"]),
        ]
        index_metadata_store.replace_snapshot(IndexSnapshot(
            repository_path="/itest/shapes", files_indexed=1, chunks=chunks, graph_edges=edges,
            last_indexed_commit="0" * 40, symbol_set_hash=compute_symbol_set_hash(chunks),
        ))

        loaded = index_metadata_store.load_snapshot()
        def as_set(es):
            return {(e.source_symbol_id, e.relation, e.target_symbol_id, tuple(sorted(e.usage_modes))) for e in es}

        self.assertEqual(as_set(loaded.graph_edges), as_set(edges))
        self.assertEqual({c.symbol_id for c in loaded.chunks}, {c.symbol_id for c in chunks})

        # replay rebuilds the graph from the stored snapshot: modes survive into Neo4j
        indexing_service.replay_indexes_from_storage()
        gen = graph_index.serving_gen()
        live = graph_edges(gen)
        self.assertIn(("shapes::draw", "calls", "shapes::render", ()), live)
        self.assertIn(("shapes::draw", "uses", "shapes::Shape", ("construction", "pattern_match")), live)
        self.assertIn(("shapes::draw", "uses", "shapes::Canvas", ("field_declaration",)), live)
        # an edge stored without modes is served as "reference"
        self.assertIn(("shapes::render", "uses", "shapes::Canvas", ("reference",)), live)
        # CALLS usage modes survive into Neo4j and the blast radius
        self.assertIn(("shapes::fetch_render", "calls", "shapes::render", ("http_route", "route:GET /render")), live)
        radius = graph_index.get_blast_radius("shapes::render")
        self.assertEqual(radius.upstream_modes.get("shapes::fetch_render"), ["http_route", "route:GET /render"])
        self.assertNotIn("shapes::draw", radius.upstream_modes, "a plain call carries no modes")
        self.assertEqual(index_control_store.read_pointer().neo4j_gen, gen)


class MultiRepoTest(IntegrationTestCase):
    """CODEGRAPH_REPOS with two repos holding the SAME files: one gen, ids
    '<repo>//<id>', repo on every Neo4j node / Weaviate object / Postgres row,
    per-repo commits on the snapshot."""

    def test_two_repos_one_gen_with_repo_properties(self) -> None:
        import json

        from _itest import neo4j_rows

        from app.core import repos
        from app.core.config import settings

        alpha, beta = FixtureRepo(RUST_V1), FixtureRepo(RUST_V1)
        self.mp.setattr(settings, "codegraph_repos", json.dumps([
            {"name": "alpha", "path": str(alpha.path)}, {"name": "beta", "path": str(beta.path)},
        ]))
        repos.reset_cache()
        self.addCleanup(repos.reset_cache)

        indexing_service.index_rust_repository()
        gen = graph_index.serving_gen()
        symbols = graph_symbols(gen)
        local = {name: {s.split("//", 1)[1] for s in symbols if s.startswith(f"{name}//")} for name in ("alpha", "beta")}
        self.assertTrue(local["alpha"])
        self.assertEqual(local["alpha"], local["beta"], "same files, same local ids, no collision")
        self.assertFalse([s for s in symbols if "//" not in s])
        node_repos = neo4j_rows(
            "MATCH (n:Symbol {gen: $gen}) WHERE n.kind IS NOT NULL RETURN DISTINCT n.repo AS repo", gen=gen,
        )
        self.assertEqual({r["repo"] for r in node_repos}, {"alpha", "beta"})
        for s, _rel, t, _modes in graph_edges(gen):
            self.assertEqual(s.split("//")[0], t.split("//")[0], "only http_route links may cross repos")

        rows = pg_rows(
            "SELECT DISTINCT c.repo FROM index_code_chunks c JOIN index_snapshots s USING (snapshot_id) "
            "WHERE s.is_active"
        )
        self.assertEqual({r["repo"] for r in rows}, {"alpha", "beta"})
        snapshot = index_metadata_store.load_snapshot()
        self.assertEqual(set(snapshot.repo_commits), {"alpha", "beta"})
        self.assertTrue(all(len(c) == 40 for c in snapshot.repo_commits.values()))
        self.assertEqual({c.repo for c in snapshot.chunks}, {"alpha", "beta"})

        objects = weaviate_objects(index_control_store.read_pointer().weaviate_collection)
        self.assertEqual({o["repo"] for o in objects}, {"alpha", "beta"})
        hits = semantic_index.query_chunks("invoice", limit=10, repo="beta")
        self.assertTrue(hits)
        self.assertTrue(all(h.symbol_id.startswith("beta//") for h in hits))
