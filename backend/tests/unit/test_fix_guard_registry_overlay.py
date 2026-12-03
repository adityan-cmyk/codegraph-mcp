"""test_guard opt-in (both flags), build-registry candidate collection,
PR overlay limits in Settings."""

import os
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from app.rag import indexing_service
from app.schemas.codebase import IndexSnapshot


class ResetGuardTestCase(unittest.TestCase):
    def _check(self, env: dict) -> bool:
        from app.core.test_guard import refuse_reset_under_pytest

        clean = {k: v for k, v in os.environ.items()
                 if k not in ("CODEGRAPH_TESTS_ALLOW_REAL_BACKENDS", "CODEGRAPH_INTEGRATION_EPHEMERAL")}
        with patch.dict(os.environ, {**clean, "PYTEST_CURRENT_TEST": "x", **env}, clear=True):
            try:
                refuse_reset_under_pytest("Neo4j")
                return True
            except RuntimeError:
                return False

    def test_refuses_without_both_flags(self) -> None:
        self.assertFalse(self._check({}))
        self.assertFalse(self._check({"CODEGRAPH_TESTS_ALLOW_REAL_BACKENDS": "1"}))
        self.assertFalse(self._check({"CODEGRAPH_INTEGRATION_EPHEMERAL": "1"}))
        self.assertFalse(self._check({"CODEGRAPH_TESTS_ALLOW_REAL_BACKENDS": "true",
                                      "CODEGRAPH_INTEGRATION_EPHEMERAL": "1"}))

    def test_allows_with_both_flags(self) -> None:
        self.assertTrue(self._check({"CODEGRAPH_TESTS_ALLOW_REAL_BACKENDS": "1",
                                     "CODEGRAPH_INTEGRATION_EPHEMERAL": "1"}))

    def test_integration_conftest_no_longer_patches_guard(self) -> None:
        conftest = Path(__file__).resolve().parents[1] / "integration" / "conftest.py"
        self.assertNotIn('setattr(test_guard', conftest.read_text())


class BuildCollectionRecorderTestCase(unittest.TestCase):
    def test_records_once_both_known_in_either_order(self) -> None:
        with patch("app.rag.reinforcement.build_registry.set_weaviate_collection") as setter:
            r = indexing_service._BuildCollectionRecorder()
            r.set_collection("CodeChunkB")
            setter.assert_not_called()
            r.set_build_id("b1")
            setter.assert_called_once_with("b1", "CodeChunkB")

            setter.reset_mock()
            r2 = indexing_service._BuildCollectionRecorder()
            r2.set_build_id("b2")
            r2.set_collection("CodeChunk")
            setter.assert_called_once_with("b2", "CodeChunk")

            setter.reset_mock()
            r3 = indexing_service._BuildCollectionRecorder()
            r3.set_build_id(None)
            r3.set_collection("X")
            setter.assert_not_called()

    def test_registry_errors_never_break_a_build(self) -> None:
        with patch("app.rag.reinforcement.build_registry.set_weaviate_collection", side_effect=RuntimeError("db")):
            r = indexing_service._BuildCollectionRecorder()
            r.set_build_id("b1")
            r.set_collection("CodeChunkB")  # logged, not raised

    def _semantic(self, fail: bool = False):
        sem = MagicMock()
        sem.get_shadow_collection_name.return_value = "CodeChunkB"
        sem.get_active_collection_name.return_value = "CodeChunk"
        if fail:
            sem.upsert_chunks.side_effect = RuntimeError("embed failed")
        return sem

    def test_background_rebuild_reports_shadow_then_active_on_failure(self) -> None:
        snapshot = IndexSnapshot(repository_path="/x", files_indexed=0)
        for fail, expected in ((False, ["CodeChunkB"]), (True, ["CodeChunkB", "CodeChunk"])):
            recorder = MagicMock()
            with patch.object(indexing_service, "semantic_index", self._semantic(fail)), \
                    patch.object(indexing_service, "_wait_for_weaviate_ready"), \
                    patch("app.indexer.pointer.publish_active_pointer"), \
                    patch("app.core.notifications.notify_build_completed"), \
                    patch("app.core.notifications.notify_build_failed"), \
                    patch.object(indexing_service, "_semantic_rebuild_in_progress", True):
                try:
                    indexing_service._rebuild_semantic_index(snapshot, force=True, recorder=recorder)
                except RuntimeError:
                    pass
            self.assertEqual([c.args[0] for c in recorder.set_collection.call_args_list], expected)

    def test_set_weaviate_collection_sql(self) -> None:
        from app.rag.reinforcement import build_registry

        cur = MagicMock()
        conn = MagicMock()
        conn.cursor.return_value.__enter__.return_value = cur
        with patch.object(build_registry, "_ensure_schema"), \
                patch.object(build_registry, "_connect") as connect:
            connect.return_value.__enter__.return_value = conn
            build_registry.set_weaviate_collection("b1", "CodeChunkB")
        sql, params = cur.execute.call_args.args
        self.assertIn("SET weaviate_collection", sql)
        self.assertEqual(params, ("CodeChunkB", "b1"))


class OverlayLimitsInSettingsTestCase(unittest.TestCase):
    def test_defaults_and_settings_override(self) -> None:
        from app.core.config import Settings, settings
        from app.rag.overlay import overlay_limits

        fields = Settings.model_fields
        self.assertEqual(fields["codegraph_pr_overlay_max_files"].default, 50)
        self.assertEqual(fields["codegraph_pr_overlay_max_file_bytes"].default, 1_000_000)
        self.assertEqual(fields["codegraph_pr_overlay_max_total_bytes"].default, 8_000_000)
        with patch.object(settings, "codegraph_pr_overlay_max_files", 3), \
                patch.object(settings, "codegraph_pr_overlay_max_total_bytes", 0):
            limits = overlay_limits()
        self.assertEqual(limits["max_files"], 3)
        self.assertEqual(limits["max_total_bytes"], 8_000_000, "non-positive falls back to the default")

    def test_env_var_maps_to_setting(self) -> None:
        from app.core.config import Settings

        with patch.dict(os.environ, {"CODEGRAPH_PR_OVERLAY_MAX_FILE_BYTES": "1234"}):
            self.assertEqual(Settings().codegraph_pr_overlay_max_file_bytes, 1234)

    def test_overlay_module_no_longer_reads_environ(self) -> None:
        import app.rag.overlay as overlay

        self.assertNotIn("os.environ", Path(overlay.__file__).read_text())


if __name__ == "__main__":
    unittest.main()
