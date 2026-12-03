"""Snapshot persistence is part of promotion.

A full build stages its snapshot as a CANDIDATE; only the promotion (same
transaction as the active-build pointer) activates it. A failed or
gate-refused build discards the candidate, so replay keeps rebuilding the
serving tree. Retention keeps one previous snapshot; rollback restores it.
"""

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from app.core.index_store import index_metadata_store
from app.core.repositories.in_memory_index_control_repository import InMemoryIndexControlRepository
from app.core.repositories.in_memory_index_metadata_repository import InMemoryIndexMetadataRepository
from app.rag import indexing_service
from app.rag.retrieval.graph import graph_index
from app.rag.retrieval.semantic import semantic_index
from app.schemas.codebase import CodeChunk, IndexSnapshot


def _snap(name: str) -> IndexSnapshot:
    chunk = CodeChunk(symbol_id=f"m::{name}", file_path="src/m.rs", kind="fn", content=f"fn {name}() {{}}",
                      start_line=1, end_line=1)
    return IndexSnapshot(repository_path="/x", files_indexed=1, chunks=[chunk])


def _names(snapshot: IndexSnapshot | None) -> set[str]:
    return {c.symbol_id for c in snapshot.chunks} if snapshot else set()


class InMemoryLifecycleTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.repo = InMemoryIndexMetadataRepository()

    def test_candidate_is_invisible_until_activated(self) -> None:
        self.repo.replace_snapshot(_snap("v1"))
        v1 = self.repo.get_active_snapshot_id()
        cand = self.repo.stage_snapshot(_snap("v2"))

        self.assertEqual(_names(self.repo.load_snapshot()), {"m::v1"})
        self.assertEqual(_names(self.repo.load_snapshot(cand)), {"m::v1"}, "a candidate is never loaded")
        self.assertFalse(self.repo.has_snapshot(cand))
        self.assertEqual(self.repo.get_active_snapshot_id(), v1)

        self.assertTrue(self.repo.activate_snapshot(cand))
        self.assertEqual(_names(self.repo.load_snapshot()), {"m::v2"})
        self.assertEqual(self.repo.snapshot_states(), {v1: "previous", cand: "active"})
        self.assertTrue(self.repo.activate_snapshot(cand), "idempotent")

    def test_discard_only_deletes_candidates(self) -> None:
        self.repo.replace_snapshot(_snap("v1"))
        v1 = self.repo.get_active_snapshot_id()
        cand = self.repo.stage_snapshot(_snap("v2"))
        self.repo.discard_snapshot(cand)
        self.repo.discard_snapshot(v1)
        self.assertEqual(self.repo.snapshot_states(), {v1: "active"})
        self.assertFalse(self.repo.activate_snapshot(cand))
        self.assertEqual(_names(self.repo.load_snapshot()), {"m::v1"})

    def test_retention_keeps_exactly_one_previous_and_drops_stale_candidates(self) -> None:
        self.repo.replace_snapshot(_snap("v1"))
        crashed = self.repo.stage_snapshot(_snap("crashed"))  # never promoted nor discarded
        v2 = self.repo.stage_snapshot(_snap("v2"))
        self.repo.activate_snapshot(v2)
        v3 = self.repo.stage_snapshot(_snap("v3"))
        self.repo.activate_snapshot(v3)
        self.assertEqual(self.repo.snapshot_states(), {v2: "previous", v3: "active"})
        self.assertNotIn(crashed, self.repo.snapshot_states())

    def test_restore_previous_and_explicit_target(self) -> None:
        self.repo.replace_snapshot(_snap("v1"))
        v1 = self.repo.get_active_snapshot_id()
        v2 = self.repo.stage_snapshot(_snap("v2"))
        self.repo.activate_snapshot(v2)

        self.assertEqual(self.repo.restore_previous_snapshot(), v1)
        self.assertEqual(_names(self.repo.load_snapshot()), {"m::v1"})
        self.assertEqual(self.repo.snapshot_states()[v2], "rolled_back")
        self.assertIsNone(self.repo.restore_previous_snapshot(v1), "already active: no-op")

    def test_load_by_id_returns_named_promoted_snapshot(self) -> None:
        self.repo.replace_snapshot(_snap("v1"))
        v1 = self.repo.get_active_snapshot_id()
        v2 = self.repo.stage_snapshot(_snap("v2"))
        self.repo.activate_snapshot(v2)
        self.assertEqual(_names(self.repo.load_snapshot(v1)), {"m::v1"})
        self.assertEqual(_names(self.repo.load_snapshot("missing")), {"m::v2"})

    def test_incremental_update_still_mutates_active(self) -> None:
        self.repo.replace_snapshot(_snap("v1"))
        sid = self.repo.get_active_snapshot_id()
        self.repo.update_incremental([], [], [], [], last_indexed_commit="abc")
        self.assertEqual(self.repo.load_snapshot().last_indexed_commit, "abc")
        self.assertEqual(self.repo.get_active_snapshot_id(), sid)


class FullBuildPromotionTestCase(unittest.TestCase):
    def setUp(self) -> None:
        semantic_index.reset()
        graph_index.reset()
        index_metadata_store.reset()

    def _repo(self, temp_dir: str, fn_name: str) -> None:
        root = Path(temp_dir)
        (root / "src").mkdir(exist_ok=True)
        (root / "src" / "lib.rs").write_text(f"pub fn {fn_name}() {{}}\n")

    def _ids(self) -> set[str]:
        return {c.symbol_id.split("::")[-1] for c in index_metadata_store.load_snapshot().chunks
                if c.kind != "file_summary" and not c.symbol_id.endswith("file_summary")}

    def test_failed_build_keeps_previous_snapshot_and_discards_candidate(self) -> None:
        with TemporaryDirectory() as temp_dir, \
                patch("app.rag.indexing_service.settings.codebase_root_path", temp_dir):
            self._repo(temp_dir, "alpha_v1")
            indexing_service.index_rust_repository(temp_dir)
            active_before = index_metadata_store.get_active_snapshot_id()
            self.assertIn("alpha_v1", self._ids())

            self._repo(temp_dir, "beta_v2")
            with patch.object(indexing_service, "_rebuild_graph_and_semantic_parallel",
                              side_effect=RuntimeError("boom")):
                with self.assertRaises(RuntimeError):
                    indexing_service.index_rust_repository(temp_dir)

        self.assertEqual(index_metadata_store.get_active_snapshot_id(), active_before)
        self.assertIn("alpha_v1", self._ids())
        self.assertNotIn("beta_v2", self._ids())
        self.assertNotIn("candidate", index_metadata_store.snapshot_states().values())

    def test_gate_refusal_discards_candidate(self) -> None:
        with TemporaryDirectory() as temp_dir, \
                patch("app.rag.indexing_service.settings.codebase_root_path", temp_dir):
            self._repo(temp_dir, "alpha_v1")
            indexing_service.index_rust_repository(temp_dir)
            self._repo(temp_dir, "beta_v2")
            with patch.object(indexing_service, "_rebuild_graph_and_semantic_parallel",
                              side_effect=indexing_service.EvalGateRefusedError("refused")):
                with self.assertRaises(indexing_service.EvalGateRefusedError):
                    indexing_service.index_rust_repository(temp_dir)
        self.assertEqual(self._ids(), {"alpha_v1"})
        self.assertEqual(sorted(index_metadata_store.snapshot_states().values()), ["active"])

    def test_successful_build_promotes_and_pointer_names_snapshot(self) -> None:
        control = InMemoryIndexControlRepository()
        with TemporaryDirectory() as temp_dir, \
                patch("app.rag.indexing_service.settings.codebase_root_path", temp_dir), \
                patch("app.core.index_store.index_control_store", control):
            self._repo(temp_dir, "alpha_v1")
            indexing_service.index_rust_repository(temp_dir)
            first = index_metadata_store.get_active_snapshot_id()
            self._repo(temp_dir, "beta_v2")
            indexing_service.index_rust_repository(temp_dir)

        second = index_metadata_store.get_active_snapshot_id()
        self.assertNotEqual(first, second)
        self.assertEqual(self._ids(), {"beta_v2"})
        self.assertEqual(control.read_pointer().snapshot_id, second)
        self.assertEqual(index_metadata_store.snapshot_states(), {first: "previous", second: "active"})

    def test_snapshot_not_active_while_graph_builds(self) -> None:
        seen: dict = {}

        def fake_rebuild(snapshot, *, force=False, snapshot_id=None, snapshot_staged=False):
            seen["active_during_build"] = index_metadata_store.get_active_snapshot_id()
            seen["candidate"] = snapshot_id
            seen["staged"] = snapshot_staged
            from app.indexer.pointer import complete_build_and_publish

            complete_build_and_publish(None, snapshot_id=snapshot_id)
            return {"graph_nodes": 0, "graph_edges": 0, "semantic_rebuild_started": 1}

        with TemporaryDirectory() as temp_dir, \
                patch("app.rag.indexing_service.settings.codebase_root_path", temp_dir):
            self._repo(temp_dir, "alpha_v1")
            indexing_service.index_rust_repository(temp_dir)
            before = index_metadata_store.get_active_snapshot_id()
            self._repo(temp_dir, "beta_v2")
            with patch.object(indexing_service, "_rebuild_graph_and_semantic_parallel", side_effect=fake_rebuild):
                indexing_service.index_rust_repository(temp_dir)

        self.assertEqual(seen["active_during_build"], before)
        self.assertTrue(seen["staged"])
        self.assertEqual(index_metadata_store.get_active_snapshot_id(), seen["candidate"])


class ReplayUsesPointerSnapshotTestCase(unittest.TestCase):
    def setUp(self) -> None:
        index_metadata_store.reset()

    def test_replay_reads_snapshot_named_by_pointer(self) -> None:
        from app.core.repositories.index_control_repository import ActiveBuildPointer

        index_metadata_store.replace_snapshot(_snap("v1"))
        v1 = index_metadata_store.get_active_snapshot_id()
        v2 = index_metadata_store.stage_snapshot(_snap("v2"))
        index_metadata_store.activate_snapshot(v2)
        control = InMemoryIndexControlRepository()
        control.write_pointer(ActiveBuildPointer(snapshot_id=v1))
        captured: dict = {}

        def fake_rebuild(snapshot, *, force=False, snapshot_id=None, snapshot_staged=False):
            captured.update(names=_names(snapshot), snapshot_id=snapshot_id, staged=snapshot_staged)
            return {"graph_nodes": 0, "graph_edges": 0, "semantic_rebuild_started": 1}

        with patch("app.core.index_store.index_control_store", control), \
                patch.object(indexing_service, "_rebuild_graph_and_semantic_parallel", side_effect=fake_rebuild):
            indexing_service.replay_indexes_from_storage()
        self.assertEqual(captured, {"names": {"m::v1"}, "snapshot_id": v1, "staged": False})

    def test_replay_falls_back_to_active_when_pointer_unknown(self) -> None:
        from app.core.repositories.index_control_repository import ActiveBuildPointer

        index_metadata_store.replace_snapshot(_snap("v1"))
        candidate = index_metadata_store.stage_snapshot(_snap("failed"))
        control = InMemoryIndexControlRepository()
        control.write_pointer(ActiveBuildPointer(snapshot_id=candidate))
        captured: dict = {}

        def fake_rebuild(snapshot, *, force=False, snapshot_id=None, snapshot_staged=False):
            captured.update(names=_names(snapshot), snapshot_id=snapshot_id)
            return {"graph_nodes": 0, "graph_edges": 0, "semantic_rebuild_started": 1}

        with patch("app.core.index_store.index_control_store", control), \
                patch.object(indexing_service, "_rebuild_graph_and_semantic_parallel", side_effect=fake_rebuild):
            indexing_service.replay_indexes_from_storage()
        self.assertEqual(captured, {"names": {"m::v1"}, "snapshot_id": None})


class RollbackRestoresSnapshotTestCase(unittest.TestCase):
    def setUp(self) -> None:
        index_metadata_store.reset()
        index_metadata_store.replace_snapshot(_snap("v1"))
        self.v1 = index_metadata_store.get_active_snapshot_id()
        self.v2 = index_metadata_store.stage_snapshot(_snap("v2"))
        index_metadata_store.activate_snapshot(self.v2)

    def test_parent_snapshot_id_wins(self) -> None:
        out = indexing_service._restore_parent_snapshot(
            {"metadata": {"snapshot_id": self.v2, "snapshot_staged": True}},
            {"metadata": {"snapshot_id": self.v1}},
        )
        self.assertEqual(out, self.v1)
        self.assertEqual(_names(index_metadata_store.load_snapshot()), {"m::v1"})

    def test_legacy_parent_falls_back_to_previous_only_when_staged(self) -> None:
        self.assertIsNone(indexing_service._restore_parent_snapshot(
            {"metadata": {"snapshot_id": self.v2, "snapshot_staged": False}}, {"metadata": {}}))
        self.assertEqual(index_metadata_store.get_active_snapshot_id(), self.v2)
        out = indexing_service._restore_parent_snapshot(
            {"metadata": '{"snapshot_id": "%s", "snapshot_staged": true}' % self.v2}, {"metadata": None})
        self.assertEqual(out, self.v1)

    def test_rollback_last_build_restores_snapshot(self) -> None:
        active = {"build_id": "b2", "build_type": "both", "neo4j_gen": 2, "parent_build_id": "b1",
                  "metadata": {"snapshot_id": self.v2, "snapshot_staged": True}}
        parent = {"build_id": "b1", "neo4j_gen": 1, "metadata": {"snapshot_id": self.v1}}
        with patch("app.rag.reinforcement.build_registry.get_active_build", return_value=active), \
                patch("app.rag.reinforcement.build_registry.rollback_build", return_value=parent), \
                patch.object(indexing_service, "_semantic_rebuild_in_progress", False), \
                patch.object(indexing_service, "_graph_rollback_plan", return_value=("history", 1)), \
                patch.object(indexing_service.graph_index, "rollback", return_value=None), \
                patch("app.indexer.pointer.publish_active_pointer") as publish:
            out = indexing_service._rollback_last_build_locked("test")
        self.assertNotIn("error", out, out)
        self.assertEqual(out["restored_snapshot_id"], self.v1)
        self.assertEqual(index_metadata_store.get_active_snapshot_id(), self.v1)
        publish.assert_called_once_with("b1")


class PromotionActivatesInRegistryTransactionTestCase(unittest.TestCase):
    def test_transactional_path_passes_snapshot_to_complete_build(self) -> None:
        from app.indexer import pointer as pointer_mod

        class TxStore(InMemoryIndexControlRepository):
            supports_registry_transaction = True

        with patch("app.rag.reinforcement.build_registry.complete_build") as complete:
            out = pointer_mod.complete_build_and_publish("b1", store=TxStore(), snapshot_id="snap-1",
                                                         metadata={"eval_gate": {}})
        kwargs = complete.call_args.kwargs
        self.assertEqual(kwargs["activate_snapshot_id"], "snap-1")
        self.assertEqual(kwargs["pointer"].snapshot_id, "snap-1")
        self.assertEqual(kwargs["metadata"]["snapshot_id"], "snap-1")
        self.assertEqual(out.snapshot_id, "snap-1")

    def test_activate_snapshot_sql_demotes_keeps_one_previous(self) -> None:
        from app.core.repositories.postgres_index_metadata_repository import activate_snapshot_in

        class Cursor:
            def __init__(self):
                self.sql: list[tuple[str, tuple]] = []
                self._rows: list = []

            def execute(self, sql, params=()):
                self.sql.append((" ".join(sql.split()), params))
                if sql.startswith("SELECT snapshot_id, is_active"):
                    self._rows = [{"snapshot_id": "new", "is_active": False}]
                elif "WHERE is_active = TRUE FOR UPDATE" in sql:
                    self._rows = [{"snapshot_id": "old"}]

            def fetchone(self):
                return self._rows[0] if self._rows else None

            def fetchall(self):
                return list(self._rows)

        cur = Cursor()
        self.assertTrue(activate_snapshot_in(cur, "new"))
        statements = [s for s, _ in cur.sql]
        self.assertIn("UPDATE index_snapshots SET is_active = FALSE, state = 'previous' WHERE is_active = TRUE",
                      statements)
        delete = [(s, p) for s, p in cur.sql if s.startswith("DELETE")]
        self.assertEqual(delete[0][1], (["old"],), "retention keeps only the replaced snapshot")


if __name__ == "__main__":
    unittest.main()
