"""Index job queue + external-mode API delegation (in-memory control store).

The Postgres implementation claims with FOR UPDATE SKIP LOCKED; the
in-memory fake mirrors its contract (FIFO claim, dedupe of identical queued
jobs, terminal states, orphan cleanup) so the indexer loop and the API's
202 path are tested without any backend.
"""

import threading
import unittest
from unittest.mock import patch

from app.core.repositories.in_memory_index_control_repository import InMemoryIndexControlRepository
from app.core.repositories.index_control_repository import ServingReport


class JobQueueTestCase(unittest.TestCase):
    def setUp(self):
        self.store = InMemoryIndexControlRepository()

    def test_claim_is_fifo_and_moves_to_running(self):
        a = self.store.enqueue_job("full_rebuild", {"repository_path": "/r"})
        b = self.store.enqueue_job("incremental_ingest")
        first = self.store.claim_job("w1")
        self.assertEqual(first.id, a.id)
        self.assertEqual(first.status, "running")
        self.assertEqual(first.worker, "w1")
        self.assertEqual(self.store.claim_job("w1").id, b.id)
        self.assertIsNone(self.store.claim_job("w1"))

    def test_identical_queued_job_is_deduplicated(self):
        a = self.store.enqueue_job("incremental_ingest")
        again = self.store.enqueue_job("incremental_ingest")
        self.assertEqual(again.id, a.id)
        self.assertTrue(again.deduplicated)
        other = self.store.enqueue_job("full_rebuild", {"repository_path": "/x"})
        self.assertNotEqual(other.id, a.id)
        # once running, a new request is a NEW job (the running one may
        # predate the commit the caller wants indexed)
        self.store.claim_job("w")
        self.assertNotEqual(self.store.enqueue_job("incremental_ingest").id, a.id)

    def test_concurrent_claims_never_hand_out_a_job_twice(self):
        ids = {self.store.enqueue_job("rollback", {"reason": str(i)}).id for i in range(50)}
        claimed: list[int] = []
        lock = threading.Lock()

        def worker():
            while (job := self.store.claim_job("w")) is not None:
                with lock:
                    claimed.append(job.id)

        threads = [threading.Thread(target=worker) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(sorted(claimed), sorted(ids))

    def test_complete_and_fail_are_terminal(self):
        job = self.store.enqueue_job("replay")
        self.store.claim_job("w")
        self.store.complete_job(job.id, {"graph_nodes": 3})
        self.store.fail_job(job.id, "late failure must not overwrite done")
        got = self.store.get_job(job.id)
        self.assertEqual(got.status, "done")
        self.assertEqual(got.result, {"graph_nodes": 3})
        self.assertIsNotNone(got.finished_at)

    def test_orphaned_running_jobs_are_failed_not_retried(self):
        job = self.store.enqueue_job("full_rebuild", {"repository_path": "/r"})
        self.store.claim_job("dead-indexer")
        self.assertEqual(self.store.fail_orphaned_jobs("indexer restarted"), 1)
        got = self.store.get_job(job.id)
        self.assertEqual(got.status, "failed")
        self.assertIn("restarted", got.error)
        self.assertIsNone(self.store.claim_job("w"))

    def test_unknown_kind_rejected(self):
        with self.assertRaises(ValueError):
            self.store.enqueue_job("drop_database")

    def test_writer_lock_is_exclusive(self):
        lock = self.store.try_acquire_writer_lock()
        self.assertIsNotNone(lock)
        self.assertIsNone(self.store.try_acquire_writer_lock(), "a second indexer must not get the lock")
        lock.release()
        self.assertIsNotNone(self.store.try_acquire_writer_lock())


class ProcessOneTestCase(unittest.TestCase):
    def setUp(self):
        self.store = InMemoryIndexControlRepository()

    def test_success_records_result(self):
        from app.indexer.jobs import process_one

        job = self.store.enqueue_job("replay")
        process_one("w", self.store, runner=lambda j: {"ok": True, "kind": j.kind})
        got = self.store.get_job(job.id)
        self.assertEqual(got.status, "done")
        self.assertEqual(got.result, {"ok": True, "kind": "replay"})

    def test_failure_records_error_and_loop_survives(self):
        from app.indexer.jobs import process_one

        job = self.store.enqueue_job("full_rebuild", {"repository_path": "/r"})

        def boom(_job):
            raise RuntimeError("eval gate refused promotion: MRR dropped")

        process_one("w", self.store, runner=boom)
        got = self.store.get_job(job.id)
        self.assertEqual(got.status, "failed")
        self.assertIn("eval gate refused", got.error)
        self.assertIsNone(process_one("w", self.store, runner=boom), "empty queue -> None")

    def test_rollback_error_dict_fails_the_job(self):
        from app.indexer import jobs

        job = self.store.enqueue_job("rollback", {"reason": "r"})
        claimed = self.store.claim_job("w")
        with patch("app.rag.indexing_service.rollback_last_build", return_value={"error": "nothing to roll back"}):
            with self.assertRaises(RuntimeError):
                jobs.run_job(claimed)
        self.assertEqual(job.kind, "rollback")


class ExternalModeApiTestCase(unittest.TestCase):
    """INDEXER_MODE=external: the API process enqueues, never writes."""

    def setUp(self):
        from app.core.config import settings

        self.store = InMemoryIndexControlRepository()
        self._patches = [
            patch.object(settings, "indexer_mode", "external"),
            patch("app.core.index_store.index_control_store", self.store),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self):
        for p in reversed(self._patches):
            p.stop()

    def _client(self):
        from fastapi.testclient import TestClient

        from app.main import app

        return TestClient(app)

    def test_mutation_endpoints_return_202_and_job_is_pollable(self):
        client = self._client()
        with patch("app.api.routers.indexing.reindex_semantic_only") as build, \
             patch("app.api.routers.indexing.replay_indexes_from_storage") as replay:
            for path, kind in (("/api/index/semantic/rebuild", "semantic_rebuild"),
                               ("/api/index/replay", "replay"),
                               ("/api/index/ingest", "incremental_ingest")):
                resp = client.post(path)
                self.assertEqual(resp.status_code, 202, (path, resp.text))
                body = resp.json()
                self.assertEqual(body["kind"], kind)
                self.assertIs(body["indexer_alive"], False, "no indexer heartbeat -> visible, not silent")
                job = client.get(f"/api/index/jobs/{body['job_id']}")
                self.assertEqual(job.status_code, 200)
                self.assertEqual(job.json()["status"], "queued")
            build.assert_not_called()
            replay.assert_not_called()
        self.assertEqual(client.get("/api/index/jobs/999999").status_code, 404)

    def test_indexer_alive_reflects_heartbeat(self):
        from app.indexer.jobs import enqueue_index_job

        self.store.report_serving(ServingReport(process_id="idx:1", role="indexer", indexer_mode="external"))
        self.assertTrue(enqueue_index_job("replay", store=self.store)["indexer_alive"])

    def test_full_rebuild_validates_path_before_enqueue(self):
        client = self._client()
        resp = client.post("/api/index/repository", json={"repository_path": "/etc"})
        self.assertEqual(resp.status_code, 403)
        self.assertIsNone(self.store.claim_job("w"), "a refused path must not be queued")

    def test_direct_writes_refused_in_api_process(self):
        from app.rag import indexing_service

        with self.assertRaises(indexing_service.IndexWriteDelegatedError):
            indexing_service.index_rust_repository(None)
        with self.assertRaises(indexing_service.IndexWriteDelegatedError):
            indexing_service.replay_indexes_from_storage()
        with self.assertRaises(indexing_service.IndexWriteDelegatedError):
            indexing_service.reindex_semantic_only()
        with self.assertRaises(indexing_service.IndexWriteDelegatedError):
            indexing_service.incremental_update_symbols(["a.rs"])

    def test_rollback_is_enqueued_not_executed(self):
        from app.rag import indexing_service

        with patch.object(indexing_service, "_rollback_last_build_locked") as locked:
            out = indexing_service.rollback_last_build("bad build")
        locked.assert_not_called()
        self.assertTrue(out["queued"])
        job = self.store.claim_job("w")
        self.assertEqual((job.kind, job.args), ("rollback", {"reason": "bad build"}))

    def test_indexer_process_is_a_writer(self):
        from app.indexer import role

        self.assertFalse(role.is_index_writer())
        with patch.object(role, "_ROLE", "indexer"):
            self.assertTrue(role.is_index_writer())


class IndexerPreflightTestCase(unittest.TestCase):
    def test_refuses_unless_external_and_postgres(self):
        from app.core.config import settings
        from app.indexer.__main__ import _preflight

        self.assertEqual(_preflight(), 2, "embedded mode: the API is already the writer")
        with patch.object(settings, "indexer_mode", "external"):
            self.assertEqual(_preflight(), 2, "memory metadata backend: nothing shared")
            with patch.object(settings, "index_metadata_backend", "postgres"):
                self.assertIsNone(_preflight())

    def test_idles_while_an_embedded_api_is_alive(self):
        import threading as _t

        from app.indexer.__main__ import _wait_for_no_embedded_writer

        store = InMemoryIndexControlRepository()
        store.report_serving(ServingReport(process_id="api:1", role="api", indexer_mode="embedded"))
        stop = _t.Event()
        with patch.object(stop, "wait", side_effect=lambda _s: stop.set()):
            self.assertFalse(_wait_for_no_embedded_writer(store, stop))
        store.report_serving(ServingReport(process_id="api:1", role="api", indexer_mode="external"))
        self.assertTrue(_wait_for_no_embedded_writer(store, _t.Event()))


class EmbeddedModeUnchangedTestCase(unittest.TestCase):
    def test_embedded_api_process_is_the_writer(self):
        from app.core.config import settings
        from app.indexer.role import is_index_writer

        self.assertEqual(settings.indexer_mode, "embedded")
        self.assertTrue(is_index_writer())


if __name__ == "__main__":
    unittest.main()
