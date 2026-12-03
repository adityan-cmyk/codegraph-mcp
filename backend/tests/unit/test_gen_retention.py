"""Index generation retention + rollback.

Retention keeps exactly the previous graph gen (N-1) and the previous
Weaviate collection until the NEXT successful build, so rollback_last_build
can restore them. Everything runs against in-process fakes — no Neo4j,
Weaviate, or Postgres.
"""

import threading
import unittest
from unittest.mock import patch

from app.schemas.codebase import IndexSnapshot


class _FakeGenStore:
    """Shared 'Neo4j': which gens have nodes, plus call logs."""

    def __init__(self, gens):
        self.gens = set(gens)
        self.cleanups: list[list[int]] = []
        self.active_marker: int | None = None


class _FakeGenBackend:
    def __init__(self, store: _FakeGenStore, gen: int):
        self._store = store
        self._gen = gen
        self.closed = False

    def reset(self):
        pass  # a fresh gen starts empty; the fake build marks it populated

    def upsert_symbol(self, *args, **kwargs):
        self._store.gens.add(self._gen)

    def get_stats(self):
        return {"graph_nodes": 1, "graph_edges": 0}

    def list_gens(self):
        return sorted(self._store.gens)

    def cleanup_gens(self, gens):
        self._store.cleanups.append(list(gens))
        for g in gens:
            if g != self._gen:
                self._store.gens.discard(g)

    def set_active_gen(self):
        self._store.active_marker = self._gen

    def close(self):
        self.closed = True


def _join_cleanup_threads():
    for t in threading.enumerate():
        if t.name.startswith("graph-cleanup"):
            t.join(timeout=5)


class GensToRetireTestCase(unittest.TestCase):
    def test_keeps_new_and_previous_gen_only(self):
        from app.rag.indexing_service import _gens_to_retire

        # 6 = half-built gen from a crashed build; 3 = older than N-1
        self.assertEqual(_gens_to_retire([3, 5, 6, 7, None], new_gen=7, prev_gen=5), [3, 6])
        self.assertEqual(_gens_to_retire([5, 7], new_gen=7, prev_gen=5), [])

    def test_no_previous_gen_retires_everything_else(self):
        from app.rag.indexing_service import _gens_to_retire

        self.assertEqual(_gens_to_retire([1, 2, 7], new_gen=7, prev_gen=None), [1, 2])


class GraphRetentionTestCase(unittest.TestCase):
    def _run_build(self, store, proxy, *, max_gen):
        from app.rag import indexing_service

        new_backends: dict[int, _FakeGenBackend] = {}

        def build(gen=0):
            new_backends[gen] = _FakeGenBackend(store, gen)
            store.gens.add(gen)  # the build writes nodes into the new gen
            return new_backends[gen]

        snapshot = IndexSnapshot(repository_path="/x", files_indexed=0)
        with patch("app.rag.retrieval.graph._build_graph_index", side_effect=build), \
             patch("app.rag.retrieval.graph._get_gen_state", return_value=(proxy.serving_gen(), max_gen)), \
             patch("app.rag.retrieval.graph.graph_index", proxy), \
             patch.object(indexing_service, "graph_index", proxy), \
             patch.object(indexing_service, "_start_semantic_rebuild_background", return_value=False), \
             patch.object(indexing_service, "_prepare_graph_edges", return_value=({}, {}, set())), \
             patch("app.core.notifications.notify_build_started"), \
             patch("app.core.notifications.notify_build_completed"), \
             patch("app.core.query_cache.invalidate_tags"), \
             patch("app.rag.reinforcement.build_registry.get_active_build", return_value=None), \
             patch("app.rag.reinforcement.build_registry.register_build", return_value=None):
            indexing_service._rebuild_graph_and_semantic_parallel(snapshot)
            _join_cleanup_threads()
        return new_backends

    def test_swap_retains_previous_gen_for_rollback(self):
        from app.rag.retrieval.graph import GraphIndexProxy

        store = _FakeGenStore({3, 5, 6})  # 5 serving, 3 older, 6 half-built
        serving = _FakeGenBackend(store, 5)
        proxy = GraphIndexProxy(serving)

        built = self._run_build(store, proxy, max_gen=6)
        new = built[7]
        self.assertEqual(store.cleanups, [[3, 6]], "only gens other than N and N-1 are deleted")
        self.assertEqual(sorted(store.gens), [5, 7])
        self.assertIs(proxy._active(), new)
        self.assertFalse(serving.closed, "the retained N-1 backend must stay usable for rollback")
        self.assertTrue(proxy.can_rollback())
        self.assertEqual(store.active_marker, 7)

    def test_next_build_retires_the_previous_n_minus_1(self):
        from app.rag.retrieval.graph import GraphIndexProxy

        store = _FakeGenStore({5})
        first = _FakeGenBackend(store, 5)
        proxy = GraphIndexProxy(first)
        self._run_build(store, proxy, max_gen=5)       # serves 6, retains 5
        self.assertEqual(sorted(store.gens), [5, 6])
        self._run_build(store, proxy, max_gen=6)       # serves 7, retires 5
        self.assertEqual(sorted(store.gens), [6, 7])
        self.assertTrue(first.closed, "retired gen's backend is closed once its gen is gone")
        self.assertEqual([b._gen for b in proxy._history], [6])


class RollbackTestCase(unittest.TestCase):
    class _FakeSemantic:
        def __init__(self):
            self.rolled_back = False

        def rollback_collection(self):
            self.rolled_back = True
            return "CodeChunk"

    def _rollback(self, proxy, *, active, parent_gen, rebuilding=False, build=None):
        from app.rag import indexing_service

        fake_sem = self._FakeSemantic()
        with patch.object(indexing_service, "graph_index", proxy), \
             patch.object(indexing_service, "semantic_index", fake_sem), \
             patch.object(indexing_service, "semantic_rebuild_is_in_progress", return_value=rebuilding), \
             patch("app.core.query_cache.invalidate_tags"), \
             patch("app.rag.retrieval.graph._build_graph_index", side_effect=build), \
             patch("app.rag.reinforcement.build_registry.get_active_build", return_value=active), \
             patch("app.rag.reinforcement.build_registry.get_build",
                   return_value={"build_id": "b1", "neo4j_gen": parent_gen}), \
             patch("app.rag.reinforcement.build_registry.rollback_build",
                   return_value={"build_id": "b1"}) as rb:
            out = indexing_service._rollback_last_build_locked("test")
        return out, rb, fake_sem

    _ACTIVE = {"build_id": "b2", "build_type": "both", "neo4j_gen": 7, "parent_build_id": "b1"}

    def test_rollback_restores_retained_gen_from_history(self):
        from app.rag.retrieval.graph import GraphIndexProxy

        store = _FakeGenStore({5, 7})
        prev = _FakeGenBackend(store, 5)
        current = _FakeGenBackend(store, 7)
        proxy = GraphIndexProxy(prev)
        proxy.swap(current)

        out, rb, sem = self._rollback(proxy, active=self._ACTIVE, parent_gen=5)
        self.assertNotIn("error", out)
        self.assertIs(proxy._active(), prev)
        self.assertEqual(store.active_marker, 5)
        self.assertTrue(current.closed)
        self.assertTrue(sem.rolled_back)
        rb.assert_called_once()

    def test_rollback_after_restart_binds_retained_gen(self):
        from app.rag.retrieval.graph import GraphIndexProxy

        store = _FakeGenStore({5, 7})
        proxy = GraphIndexProxy(_FakeGenBackend(store, 7))  # no history (fresh process)

        out, rb, _ = self._rollback(proxy, active=self._ACTIVE, parent_gen=5,
                                    build=lambda gen=0: _FakeGenBackend(store, gen))
        self.assertNotIn("error", out)
        self.assertEqual(proxy.serving_gen(), 5)
        self.assertEqual(store.active_marker, 5)
        rb.assert_called_once()

    def test_rollback_refused_when_previous_gen_is_gone(self):
        from app.rag.retrieval.graph import GraphIndexProxy

        store = _FakeGenStore({7})
        proxy = GraphIndexProxy(_FakeGenBackend(store, 7))

        out, rb, sem = self._rollback(proxy, active=self._ACTIVE, parent_gen=5)
        self.assertIn("error", out)
        rb.assert_not_called()
        self.assertFalse(sem.rolled_back)
        self.assertEqual(proxy.serving_gen(), 7)

    def test_rollback_refused_during_semantic_rebuild(self):
        from app.rag.retrieval.graph import GraphIndexProxy

        store = _FakeGenStore({5, 7})
        proxy = GraphIndexProxy(_FakeGenBackend(store, 5))
        proxy.swap(_FakeGenBackend(store, 7))

        out, rb, sem = self._rollback(proxy, active=self._ACTIVE, parent_gen=5, rebuilding=True)
        self.assertIn("semantic rebuild", out["error"])
        rb.assert_not_called()
        self.assertEqual(proxy.serving_gen(), 7)


class WeaviateRetentionTestCase(unittest.TestCase):
    """CodeChunk / CodeChunkB alternate: the previous collection survives
    until the next rebuild's begin, and is the rollback target."""

    def _index(self, existing: dict[str, int]):
        try:
            from app.rag.retrieval.weaviate_semantic import WeaviateSemanticIndex
        except ImportError as exc:  # pragma: no cover - optional heavy deps
            self.skipTest(f"weaviate deps unavailable: {exc}")

        class _Agg:
            def __init__(self, n):
                self.total_count = n

        class _Col:
            def __init__(self, name):
                self._name = name
                outer = self

                class _A:
                    def over_all(self_inner):
                        return _Agg(existing.get(outer._name, 0))

                self.aggregate = _A()

        class _Cols:
            def list_all(self):
                return dict.fromkeys(existing)

            def delete(self, name):
                existing.pop(name, None)

            def create(self, name, **kwargs):
                existing.setdefault(name, 0)

            def get(self, name):
                return _Col(name)

        idx = WeaviateSemanticIndex("http://localhost:1")
        idx._client = type("C", (), {"collections": _Cols()})()
        return idx

    def setUp(self):
        self._persist = patch(
            "app.rag.retrieval.weaviate_semantic.WeaviateSemanticIndex._persist_active_collection"
        )
        self._persist.start()

    def tearDown(self):
        self._persist.stop()

    def test_previous_collection_kept_until_next_begin(self):
        existing = {"CodeChunk": 10}
        idx = self._index(existing)
        idx.begin_rebuild()
        existing["CodeChunkB"] = 12
        idx.commit_rebuild()
        self.assertEqual(idx.get_active_collection_name(), "CodeChunkB")
        self.assertEqual(existing.get("CodeChunk"), 10, "previous collection retained after commit")
        self.assertEqual(idx._collection_history, ["CodeChunk"])

        idx.begin_rebuild()  # next rebuild reuses (wipes) the previous one
        self.assertEqual(existing.get("CodeChunk"), 0)
        self.assertEqual(idx._collection_history, [], "wiped collection is no longer a rollback target")
        self.assertIsNone(idx.rollback_collection(), "no rollback into an in-flight shadow")
        self.assertEqual(idx.get_active_collection_name(), "CodeChunkB")

    def test_rollback_after_restart_uses_retained_collection(self):
        existing = {"CodeChunk": 10, "CodeChunkB": 12}
        idx = self._index(existing)
        idx._active_collection = "CodeChunkB"  # restored from the persisted pointer
        self.assertEqual(idx.rollback_collection(), "CodeChunk")
        self.assertEqual(idx.get_active_collection_name(), "CodeChunk")
        # a second rollback must not "roll forward" into the build just undone
        self.assertIsNone(idx.rollback_collection())
        self.assertEqual(idx.get_active_collection_name(), "CodeChunk")

    def test_rollback_skips_empty_retained_collection(self):
        idx = self._index({"CodeChunk": 0, "CodeChunkB": 12})
        idx._active_collection = "CodeChunkB"
        self.assertIsNone(idx.rollback_collection())


if __name__ == "__main__":
    unittest.main()
