"""Golden-eval gate before promoting a full graph+semantic build.

Unit: evaluate_promotion allow / refuse / skip (disabled, small set, golden
set unavailable, eval infra errors). Integration: the full build path with a
shadow-capable fake semantic index — the shadow is NOT committed and the
graph NOT swapped until the gate allows; a refusal discards both and leaves
the serving build untouched.
"""

import threading
import unittest
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from app.core.repositories.in_memory_index_control_repository import InMemoryIndexControlRepository
from app.schemas.codebase import IndexSnapshot

N = 25
GOLDEN = [{"query": f"q{i}", "symbol_id": f"crate::s{i}", "provenance": "curated"} for i in range(N)]


def _ranker(rank: int):
    """search fn that puts the expected symbol at `rank` (0 = missing)."""
    def search(query: str, limit: int) -> list[str]:
        i = int(query[1:])
        ids = [f"crate::noise{j}" for j in range(limit)]
        if rank:
            ids[rank - 1] = f"crate::s{i}"
        return ids
    return search


def _loader(golden):
    return lambda _has_symbol: list(golden)


class EvaluatePromotionTestCase(unittest.TestCase):
    def _eval(self, candidate, baseline, golden=GOLDEN, **kw):
        from app.rag.reinforcement.eval_gate import evaluate_promotion

        kw.setdefault("enabled", True)
        kw.setdefault("max_drop", 0.03)
        kw.setdefault("min_cases", 20)
        return evaluate_promotion(candidate, baseline, lambda _s: True, golden_loader=_loader(golden), **kw)

    def test_allow_when_mrr_holds(self):
        d = self._eval(_ranker(1), _ranker(1))
        self.assertEqual(d.verdict, "allow")
        self.assertEqual(d.cases, N)
        self.assertEqual(d.candidate["mrr"], 1.0)

    def test_allow_small_drop_within_budget(self):
        # 1 of 25 queries falls from rank 1 to rank 2: MRR drop 0.02 <= 0.03
        def cand(query, limit):
            return _ranker(2)(query, limit) if query == "q0" else _ranker(1)(query, limit)

        self.assertEqual(self._eval(cand, _ranker(1)).verdict, "allow")

    def test_refuse_when_mrr_drops(self):
        d = self._eval(_ranker(2), _ranker(1))
        self.assertEqual(d.verdict, "refuse")
        self.assertTrue(d.refused)
        self.assertIn("drop", d.reason)
        self.assertNotIn("misses", d.to_metadata()["candidate"])

    def test_skip_when_disabled(self):
        self.assertEqual(self._eval(_ranker(0), _ranker(1), enabled=False).verdict, "skip")

    def test_skip_when_golden_set_too_small(self):
        d = self._eval(_ranker(0), _ranker(1), golden=GOLDEN[:19])
        self.assertEqual(d.verdict, "skip")
        self.assertIn("too small", d.reason)

    def test_skip_when_golden_set_unavailable(self):
        from app.rag.reinforcement.eval_gate import evaluate_promotion

        def broken(_h):
            raise RuntimeError("postgres down")

        d = evaluate_promotion(_ranker(0), _ranker(1), lambda _s: True, golden_loader=broken,
                               enabled=True, max_drop=0.03, min_cases=20)
        self.assertEqual(d.verdict, "skip")
        self.assertIn("postgres down", d.reason)

    def test_skip_when_candidate_search_errors(self):
        def broken(_q, _l):
            raise ConnectionError("weaviate unreachable")

        d = self._eval(broken, _ranker(1))
        self.assertEqual(d.verdict, "skip", "infra failure must fail open, not refuse")
        self.assertIn("errors", d.reason)


class _ShadowSemantic:
    """Shadow-capable fake: CodeChunk serving, CodeChunkB the candidate."""

    def __init__(self, candidate_rank: int):
        self.active = "CodeChunk"
        self.shadow = None
        self.events: list[str] = []
        self._rank = {"CodeChunk": 1, "CodeChunkB": candidate_rank}

    def get_stats(self):
        return {"semantic_documents": N}

    def begin_rebuild(self):
        self.shadow = "CodeChunkB"
        self.events.append("begin")

    def get_shadow_collection_name(self):
        return self.shadow

    def get_active_collection_name(self):
        return self.active

    def upsert_chunks(self, _chunks):
        self.events.append("upsert")

    def commit_rebuild(self):
        self.active, self.shadow = self.shadow, None
        self.events.append("commit")

    def abort_rebuild(self):
        self.shadow = None
        self.events.append("abort")

    def query_chunks(self, query, limit=5, collection_name=None):
        ids = _ranker(self._rank[collection_name or self.active])(query, limit)
        return [SimpleNamespace(symbol_id=s) for s in ids]


class _Gens:
    def __init__(self, gens):
        self.gens = set(gens)
        self.marker = None


class _Backend:
    def __init__(self, gens, gen):
        self._gens = gens
        self._gen = gen
        self.was_reset = False
        self.closed = False

    def reset(self):
        if self._gen not in (5,):
            self.was_reset = True

    def upsert_symbol(self, *a, **k):
        self._gens.gens.add(self._gen)

    def get_stats(self):
        return {"graph_nodes": 3, "graph_edges": 1}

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


class GatedFullBuildTestCase(unittest.TestCase):
    def _build(self, candidate_rank: int, *, golden=GOLDEN, enabled=True):
        from app.core.config import settings
        from app.rag import indexing_service
        from app.rag.retrieval.graph import GraphIndexProxy

        control = InMemoryIndexControlRepository()
        gens = _Gens({5})
        serving = _Backend(gens, 5)
        proxy = GraphIndexProxy(serving)
        semantic = _ShadowSemantic(candidate_rank)
        built: dict[int, _Backend] = {}

        def build(gen=0):
            built[gen] = _Backend(gens, gen)
            return built[gen]

        registry = MagicMock()
        registry.get_active_build.return_value = {"build_id": "b-old"}
        registry.register_build.return_value = "b-new"
        notify_failed = MagicMock()
        snapshot = IndexSnapshot(repository_path="/x", files_indexed=0, chunks=[])
        error = None
        patches = [
            patch("app.core.index_store.index_control_store", control),
            patch.object(settings, "eval_gate_enabled", enabled),
            patch.object(settings, "eval_gate_max_drop", 0.03),
            patch.object(settings, "eval_gate_min_cases", 20),
            patch("app.rag.reinforcement.golden_eval.build_golden_set", side_effect=_loader(golden)),
            patch("app.rag.retrieval.graph._build_graph_index", side_effect=build),
            patch("app.rag.retrieval.graph._get_gen_state", return_value=(5, 5)),
            patch("app.rag.retrieval.graph.graph_index", proxy),
            patch("app.rag.retrieval.semantic.semantic_index", semantic),
            patch.object(indexing_service, "graph_index", proxy),
            patch.object(indexing_service, "semantic_index", semantic),
            patch.object(indexing_service, "_wait_for_weaviate_ready"),
            # another test may have left a (mocked) semantic rebuild "running"
            patch.object(indexing_service, "_semantic_rebuild_in_progress", False),
            patch.object(indexing_service, "_prepare_graph_edges", return_value=({}, {}, set())),
            patch("app.core.notifications.notify_build_started"),
            patch("app.core.notifications.notify_build_completed"),
            patch("app.core.notifications.notify_build_failed", notify_failed),
            patch("app.core.query_cache.invalidate_tags"),
            patch("app.rag.reinforcement.build_registry.get_active_build", registry.get_active_build),
            patch("app.rag.reinforcement.build_registry.register_build", registry.register_build),
            patch("app.rag.reinforcement.build_registry.complete_build", registry.complete_build),
            patch("app.rag.reinforcement.build_registry.fail_build", registry.fail_build),
            patch("app.rag.reinforcement.build_registry.merge_metadata", registry.merge_metadata),
        ]
        with ExitStack() as stack:
            for p in patches:
                stack.enter_context(p)
            try:
                indexing_service._rebuild_graph_and_semantic_parallel(snapshot, force=True)
            except indexing_service.EvalGateRefusedError as exc:
                error = exc
            for t in threading.enumerate():
                if t.name.startswith(("graph-cleanup", "semantic-rebuild")):
                    t.join(timeout=5)
            self.assertFalse(indexing_service.semantic_rebuild_is_in_progress(), "flag always cleared")
        return SimpleNamespace(error=error, proxy=proxy, serving=serving, built=built, semantic=semantic,
                               registry=registry, control=control, gens=gens, notify_failed=notify_failed)

    def test_refused_build_is_discarded_and_serving_untouched(self):
        r = self._build(candidate_rank=3)
        self.assertIsNotNone(r.error)
        self.assertIs(r.proxy._active(), r.serving, "graph not swapped")
        self.assertEqual(r.semantic.active, "CodeChunk", "shadow not committed")
        self.assertEqual(r.semantic.events, ["begin", "upsert", "abort"])
        self.assertTrue(r.built[6].was_reset and r.built[6].closed, "candidate gen retired")
        r.registry.fail_build.assert_called_once()
        self.assertIn("eval gate refused", r.registry.fail_build.call_args[0][1])
        meta = r.registry.merge_metadata.call_args[0][1]["eval_gate"]
        self.assertEqual(meta["verdict"], "refuse")
        r.registry.complete_build.assert_not_called()
        r.notify_failed.assert_called_once()
        self.assertIsNone(r.control.read_pointer(), "pointer not moved")
        self.assertIsNone(r.gens.marker)

    def test_allowed_build_promotes_graph_and_semantic_together(self):
        r = self._build(candidate_rank=1)
        self.assertIsNone(r.error)
        self.assertEqual(r.proxy.serving_gen(), 6)
        self.assertEqual(r.semantic.active, "CodeChunkB")
        self.assertEqual(r.semantic.events, ["begin", "upsert", "commit"])
        kwargs = r.registry.complete_build.call_args.kwargs
        self.assertEqual(kwargs["metadata"]["eval_gate"]["verdict"], "allow")
        pointer = r.control.read_pointer()
        self.assertEqual((pointer.build_id, pointer.neo4j_gen, pointer.weaviate_collection), ("b-new", 6, "CodeChunkB"))
        r.registry.fail_build.assert_not_called()

    def test_skipped_gate_proceeds_and_records_why(self):
        r = self._build(candidate_rank=3, golden=GOLDEN[:5])  # too small to judge
        self.assertIsNone(r.error)
        self.assertEqual(r.proxy.serving_gen(), 6)
        self.assertEqual(r.semantic.active, "CodeChunkB")
        meta = r.registry.complete_build.call_args.kwargs["metadata"]["eval_gate"]
        self.assertEqual(meta["verdict"], "skip")
        self.assertIn("too small", meta["reason"])

    def test_gate_disabled_keeps_historical_flow(self):
        with patch("app.rag.indexing_service._start_semantic_rebuild_background", return_value=True) as bg:
            r = self._build(candidate_rank=3, enabled=False)
        bg.assert_called_once()
        self.assertEqual(r.proxy.serving_gen(), 6)
        meta = r.registry.complete_build.call_args.kwargs["metadata"]["eval_gate"]
        self.assertEqual(meta["verdict"], "skip")
        self.assertIn("disabled", meta["reason"])


if __name__ == "__main__":
    unittest.main()
