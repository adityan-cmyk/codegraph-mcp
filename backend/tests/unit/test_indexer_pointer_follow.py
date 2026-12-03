"""Active-build pointer: written at swap time, followed by the API process.

The indexer never touches the server's memory; the server re-reads the
singleton pointer and rebinds its graph proxy / Weaviate reads when it
moves. Everything runs against in-memory fakes.
"""

import unittest
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

from app.core.repositories.in_memory_index_control_repository import InMemoryIndexControlRepository
from app.core.repositories.index_control_repository import ActiveBuildPointer
from app.schemas.codebase import IndexSnapshot


class _Gens:
    def __init__(self, gens):
        self.gens = set(gens)
        self.marker = None


class _Backend:
    def __init__(self, gens: _Gens, gen: int):
        self._gens = gens
        self._gen = gen
        self.closed = False

    def reset(self):
        pass

    def upsert_symbol(self, *args, **kwargs):
        self._gens.gens.add(self._gen)

    def get_stats(self):
        return {"graph_nodes": 1 if self._gen in self._gens.gens else 0, "graph_edges": 0}

    def has_symbol(self, _sid):
        return True

    def list_gens(self):
        return sorted(self._gens.gens)

    def cleanup_gens(self, gens):
        self._gens.gens -= set(gens)

    def set_active_gen(self):
        self._gens.marker = self._gen

    def close(self):
        self.closed = True


class _FollowingSemantic:
    def __init__(self, active="CodeChunk", existing=("CodeChunk", "CodeChunkB")):
        self.active = active
        self.existing = set(existing)

    def get_active_collection_name(self):
        return self.active

    def follow_collection(self, name):
        if name not in self.existing:
            return False
        self.active = name
        return True


class FollowerTestCase(unittest.TestCase):
    def setUp(self):
        from app.rag.retrieval.graph import GraphIndexProxy

        self.store = InMemoryIndexControlRepository()
        self.gens = _Gens({5, 6})
        self.serving = _Backend(self.gens, 5)
        self.proxy = GraphIndexProxy(self.serving)
        self.semantic = _FollowingSemantic()
        self._inval = patch("app.core.query_cache.invalidate_tags")
        self.invalidate = self._inval.start()

    def tearDown(self):
        self._inval.stop()

    def _follower(self, mode="external", role="api"):
        from app.indexer.follower import PointerFollower

        return PointerFollower(
            store=self.store, graph_proxy=self.proxy, semantic=self.semantic,
            build_graph=lambda gen=0: _Backend(self.gens, gen), mode=mode, role=role, process_id="api:1",
        )

    def test_rebinds_when_pointer_moves(self):
        follower = self._follower()
        self.store.write_pointer(ActiveBuildPointer(build_id="b1", neo4j_gen=5, weaviate_collection="CodeChunk"))
        self.assertEqual(follower.sync_once(), {})
        self.assertEqual(self.proxy.serving_gen(), 5)

        # the indexer promotes gen 6 + CodeChunkB
        self.store.write_pointer(ActiveBuildPointer(build_id="b2", neo4j_gen=6, weaviate_collection="CodeChunkB"))
        changes = follower.sync_once()
        self.assertEqual(changes["neo4j_gen"], (5, 6))
        self.assertEqual(changes["weaviate_collection"], ("CodeChunk", "CodeChunkB"))
        self.assertEqual(self.proxy.serving_gen(), 6)
        self.assertEqual(self.semantic.active, "CodeChunkB")
        self.assertFalse(self.serving.closed, "old backend stays open for in-flight queries")
        self.invalidate.assert_called_with("graph")
        self.assertIsNone(self.gens.marker, "a follower never writes the mirrors")

    def test_heartbeat_reports_what_is_served(self):
        follower = self._follower()
        self.store.write_pointer(ActiveBuildPointer(build_id="b2", neo4j_gen=6, weaviate_collection="CodeChunkB"))
        follower.sync_once()
        [report] = self.store.live_reports(60)
        self.assertEqual((report.role, report.neo4j_gen, report.weaviate_collection), ("api", 6, "CodeChunkB"))
        self.assertEqual(report.pointer_version, self.store.read_pointer().version)

    def test_version_bump_alone_invalidates_cache(self):
        follower = self._follower()
        self.store.write_pointer(ActiveBuildPointer(build_id="b1", neo4j_gen=5, weaviate_collection="CodeChunk"))
        follower.sync_once()
        self.invalidate.reset_mock()
        # incremental ingest: same gen/collection, new build
        self.store.write_pointer(ActiveBuildPointer(build_id="b1i", neo4j_gen=5, weaviate_collection="CodeChunk"))
        changes = follower.sync_once()
        self.assertIn("version", changes)
        self.invalidate.assert_called_once_with("graph")
        self.assertEqual(self.proxy.serving_gen(), 5)

    def test_refuses_empty_gen_and_missing_collection(self):
        follower = self._follower()
        self.store.write_pointer(ActiveBuildPointer(build_id="bad", neo4j_gen=9, weaviate_collection="Nope"))
        follower.sync_once()
        self.assertEqual(self.proxy.serving_gen(), 5, "gen 9 has no nodes — keep serving 5")
        self.assertEqual(self.semantic.active, "CodeChunk")

    def test_embedded_mode_only_heartbeats(self):
        follower = self._follower(mode="embedded")
        self.store.write_pointer(ActiveBuildPointer(build_id="b2", neo4j_gen=6, weaviate_collection="CodeChunkB"))
        follower.sync_once()
        self.assertEqual(self.proxy.serving_gen(), 5)
        self.assertEqual(self.store.live_reports(60)[0].indexer_mode, "embedded")

    def test_indexer_role_never_follows(self):
        """Between the indexer's own swap and its pointer write the pointer
        is stale; following it would rebind the writer to the OLD gen."""
        follower = self._follower(role="indexer")
        self.store.write_pointer(ActiveBuildPointer(build_id="b2", neo4j_gen=6, weaviate_collection="CodeChunkB"))
        follower.sync_once()
        self.assertEqual(self.proxy.serving_gen(), 5)

    def test_pointer_read_failure_keeps_binding(self):
        follower = self._follower()
        with patch.object(self.store, "read_pointer", side_effect=RuntimeError("pg down")):
            self.assertEqual(follower.sync_once(), {})
        self.assertEqual(self.proxy.serving_gen(), 5)


class PublishAtSwapTestCase(unittest.TestCase):
    """A full build writes the pointer after the swap (writer process)."""

    def test_full_build_moves_pointer_to_new_gen(self):
        from app.rag import indexing_service
        from app.rag.retrieval.graph import GraphIndexProxy

        store = InMemoryIndexControlRepository()
        gens = _Gens({5})
        proxy = GraphIndexProxy(_Backend(gens, 5))

        def build(gen=0):
            gens.gens.add(gen)
            return _Backend(gens, gen)

        with patch("app.core.index_store.index_control_store", store), \
             patch("app.rag.retrieval.graph._build_graph_index", side_effect=build), \
             patch("app.rag.retrieval.graph._get_gen_state", return_value=(5, 5)), \
             patch("app.rag.retrieval.graph.graph_index", proxy), \
             patch.object(indexing_service, "graph_index", proxy), \
             patch.object(indexing_service, "_start_semantic_rebuild_background", return_value=False), \
             patch.object(indexing_service, "_prepare_graph_edges", return_value=({}, {}, set())), \
             patch("app.core.notifications.notify_build_started"), \
             patch("app.core.notifications.notify_build_completed"), \
             patch("app.core.query_cache.invalidate_tags"), \
             patch("app.rag.reinforcement.build_registry.get_active_build", return_value=None), \
             patch("app.rag.reinforcement.build_registry.register_build", return_value=None):
            indexing_service._rebuild_graph_and_semantic_parallel(IndexSnapshot(repository_path="/x", files_indexed=0))
        pointer = store.read_pointer()
        self.assertEqual(pointer.neo4j_gen, 6)
        self.assertEqual(gens.marker, 6, "the Neo4j marker stays as a mirror")

    def test_publish_refused_in_non_writer_process(self):
        from app.core.config import settings
        from app.indexer.pointer import publish_active_pointer

        store = InMemoryIndexControlRepository()
        with patch.object(settings, "indexer_mode", "external"):
            self.assertIsNone(publish_active_pointer("b", store=store))
        self.assertIsNone(store.read_pointer())


class StartupChoiceTestCase(unittest.TestCase):
    def test_pointer_wins_unless_mirror_is_clearly_newer(self):
        from app.indexer.pointer import choose_startup_value

        now = datetime.now(UTC)
        self.assertEqual(choose_startup_value(7, now, 6, now - timedelta(hours=1), what="g"), 7)
        self.assertEqual(choose_startup_value(7, now, 7, now, what="g"), 7)
        self.assertEqual(choose_startup_value(None, None, 6, now, what="g"), 6, "no pointer yet -> mirror")
        self.assertEqual(choose_startup_value(7, now, None, None, what="g"), 7)
        # an image without the pointer swapped after the pointer was written
        self.assertEqual(choose_startup_value(7, now, 8, now + timedelta(minutes=5), what="g"), 8)
        # within clock skew: pointer still wins
        self.assertEqual(choose_startup_value(7, now, 8, now + timedelta(seconds=1), what="g"), 7)

    def test_pointer_write_is_one_row_and_versioned(self):
        store = InMemoryIndexControlRepository()
        a = store.write_pointer(ActiveBuildPointer(build_id="b1", neo4j_gen=5, weaviate_collection="CodeChunk", snapshot_id="s1"))
        b = store.write_pointer(ActiveBuildPointer(build_id=None, neo4j_gen=6, weaviate_collection="CodeChunkB"))
        self.assertEqual(b.version, a.version + 1)
        self.assertEqual((b.build_id, b.snapshot_id), ("b1", "s1"), "None keeps the stored build/snapshot")
        self.assertEqual(store.read_pointer(), b)


if __name__ == "__main__":
    unittest.main()
