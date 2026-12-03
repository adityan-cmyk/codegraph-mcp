"""Retention waits for live servers to move off a gen/collection.

The writer keeps N and N-1 (_gens_to_retire); older gens are deleted only
once no live API heartbeat reports serving them — a server lagging the
pointer must never read a deleted gen (2026-10-19).
"""

import threading
import unittest
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

from app.core.repositories.in_memory_index_control_repository import InMemoryIndexControlRepository
from app.core.repositories.index_control_repository import ServingReport
from app.schemas.codebase import IndexSnapshot


class _Clock:
    def __init__(self):
        self.t = 0.0
        self.sleeps = 0

    def now(self):
        return self.t

    def sleep(self, seconds):
        self.sleeps += 1
        self.t += seconds


def _api(store, pid, gen, col="CodeChunk", age_seconds=0):
    store.report_serving(ServingReport(
        process_id=pid, role="api", indexer_mode="external", neo4j_gen=gen, weaviate_collection=col,
        last_seen=datetime.now(UTC) - timedelta(seconds=age_seconds),
    ))


class WaitUntilUnservedTestCase(unittest.TestCase):
    def setUp(self):
        self.store = InMemoryIndexControlRepository()
        self.clock = _Clock()

    def _wait(self, **kw):
        from app.indexer.retention import wait_until_unserved

        return wait_until_unserved(store=self.store, max_wait_seconds=30, poll_seconds=5,
                                   sleep=self.clock.sleep, clock=self.clock.now, **kw)

    def test_nothing_served_returns_immediately(self):
        _api(self.store, "api:1", 7)
        self.assertEqual(self._wait(gens=[3, 4]), ([3, 4], True))
        self.assertEqual(self.clock.sleeps, 0)

    def test_waits_until_server_moves(self):
        _api(self.store, "api:1", 3)
        original_sleep = self.clock.sleep

        def sleep_then_move(seconds):
            original_sleep(seconds)
            if self.clock.sleeps == 2:
                _api(self.store, "api:1", 7)  # the server followed the pointer

        self.clock.sleep = sleep_then_move
        safe, _ = self._wait(gens=[3, 4])
        self.assertEqual(safe, [3, 4])
        self.assertEqual(self.clock.sleeps, 2)

    def test_still_served_after_timeout_is_kept(self):
        _api(self.store, "api:1", 3)
        safe, _ = self._wait(gens=[3, 4])
        self.assertEqual(safe, [4], "gen 3 is still served — never deleted")
        self.assertGreaterEqual(self.clock.t, 30)

    def test_stale_heartbeats_and_indexer_rows_do_not_block(self):
        _api(self.store, "dead-api:1", 3, age_seconds=3600)
        self.store.report_serving(ServingReport(process_id="idx:1", role="indexer", indexer_mode="external", neo4j_gen=3))
        self.assertEqual(self._wait(gens=[3]), ([3], True))

    def test_unreadable_heartbeats_count_as_served(self):
        with patch.object(self.store, "live_reports", side_effect=RuntimeError("pg down")):
            self.assertEqual(self._wait(gens=[3], collection="CodeChunk"), ([], False))

    def test_collection_blocked_while_served(self):
        _api(self.store, "api:1", 7, col="CodeChunk")
        self.assertEqual(self._wait(collection="CodeChunk"), ([], False))
        self.assertEqual(self._wait(collection="CodeChunkB"), ([], True))


class _Gens:
    def __init__(self, gens):
        self.gens = set(gens)
        self.cleanups = []


class _Backend:
    def __init__(self, store, gen):
        self._store = store
        self._gen = gen

    def reset(self):
        pass

    def upsert_symbol(self, *a, **k):
        pass

    def get_stats(self):
        return {"graph_nodes": 1, "graph_edges": 0}

    def list_gens(self):
        return sorted(self._store.gens)

    def cleanup_gens(self, gens):
        self._store.cleanups.append(list(gens))
        self._store.gens -= set(gens)

    def set_active_gen(self):
        pass

    def close(self):
        pass


class BuildCleanupRespectsServersTestCase(unittest.TestCase):
    def test_gen_reported_by_live_server_survives_the_build(self):
        from app.core.config import settings
        from app.rag import indexing_service
        from app.rag.retrieval.graph import GraphIndexProxy

        control = InMemoryIndexControlRepository()
        _api(control, "api:lagging", 3)  # a server still on an old gen
        gens = _Gens({3, 4, 5})
        proxy = GraphIndexProxy(_Backend(gens, 5))

        def build(gen=0):
            gens.gens.add(gen)
            return _Backend(gens, gen)

        with patch("app.core.index_store.index_control_store", control), \
             patch.object(settings, "index_retire_wait_seconds", 0), \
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
            for t in threading.enumerate():
                if t.name.startswith("graph-cleanup"):
                    t.join(timeout=5)
        self.assertEqual(gens.cleanups, [[4]], "gen 4 retired; gen 3 kept while a live server reads it")
        self.assertEqual(sorted(gens.gens), [3, 5, 6])


class WeaviateShadowRespectsServersTestCase(unittest.TestCase):
    def test_begin_rebuild_refused_while_previous_collection_served(self):
        try:
            from app.rag.retrieval.weaviate_semantic import WeaviateSemanticIndex
        except ImportError as exc:  # pragma: no cover - optional heavy deps
            self.skipTest(f"weaviate deps unavailable: {exc}")
        from app.core.config import settings

        existing = {"CodeChunk": 10, "CodeChunkB": 12}

        class _Cols:
            def list_all(self):
                return dict.fromkeys(existing)

            def delete(self, name):
                existing.pop(name, None)

            def create(self, name, **kwargs):
                existing.setdefault(name, 0)

        idx = WeaviateSemanticIndex("http://localhost:1")
        idx._client = type("C", (), {"collections": _Cols()})()
        idx._active_collection = "CodeChunkB"
        control = InMemoryIndexControlRepository()
        _api(control, "api:lagging", 5, col="CodeChunk")
        with patch("app.core.index_store.index_control_store", control), \
             patch.object(settings, "index_retire_wait_seconds", 0):
            with self.assertRaises(RuntimeError):
                idx.begin_rebuild()
        self.assertEqual(existing["CodeChunk"], 10, "served collection not wiped")
        self.assertIsNone(idx.get_shadow_collection_name())


if __name__ == "__main__":
    unittest.main()
