"""INDEXER_MODE=external against real backends: the API process enqueues,
one iteration of the indexer's job loop runs the build in-process, and an
API-side PointerFollower (its own graph proxy + Weaviate client, as in a
separate API container) rebinds to the new gen and collection.
CI `integration` job only (see conftest.py guards)."""

import pytest

from _itest import RUST_V1, RUST_V2, FixtureRepo, IntegrationTestCase, full_build
from app.core.config import settings
from app.core.index_store import index_control_store
from app.indexer import jobs
from app.indexer import role
from app.indexer.follower import PointerFollower
from app.rag import indexing_service
from app.rag.retrieval.graph import GraphIndexProxy, _build_graph_index, graph_index
from app.rag.retrieval.weaviate_semantic import WeaviateSemanticIndex

pytestmark = pytest.mark.integration


class ExternalIndexerTest(IntegrationTestCase):
    def test_enqueued_job_runs_in_indexer_and_api_follower_rebinds(self) -> None:
        repo = FixtureRepo(RUST_V1)
        full_build(repo)  # embedded writer seeds gen 1 + the pointer
        pointer1 = index_control_store.read_pointer()

        # The "API process": its own graph proxy and Weaviate client, bound
        # from the pointer exactly like a fresh API container at startup.
        api_graph = GraphIndexProxy(backend=_build_graph_index(gen=pointer1.neo4j_gen))
        api_semantic = WeaviateSemanticIndex(url=settings.weaviate_url)
        self.addCleanup(api_semantic.close)
        self.addCleanup(api_graph.close)
        # first read connects + resolves the serving collection from the pointer
        self.assertTrue(api_semantic.has_symbol("billing::legacy_total"))
        follower = PointerFollower(graph_proxy=api_graph, semantic=api_semantic, mode="external",
                                   role="api", process_id="itest-api")
        self.assertEqual(follower.sync_once(), {}, "already on the pointer's gen/collection")
        self.assertEqual(api_semantic.get_active_collection_name(), pointer1.weaviate_collection)

        self.mp.setattr(settings, "indexer_mode", "external")
        self.mp.setattr(role, "_ROLE", "api")
        repo.commit(RUST_V2, "v2")

        # API side: direct index writes are refused, the job queue is the way in
        with self.assertRaises(indexing_service.IndexWriteDelegatedError):
            indexing_service.index_rust_repository(str(repo.path))
        queued = jobs.enqueue_index_job("full_rebuild", {"repository_path": str(repo.path)},
                                        requested_by="itest")
        self.assertEqual(queued["status"], "queued")
        self.assertFalse(queued["deduplicated"])
        again = jobs.enqueue_index_job("full_rebuild", {"repository_path": str(repo.path)},
                                       requested_by="itest")
        self.assertTrue(again["deduplicated"])
        self.assertEqual(again["job_id"], queued["job_id"])

        # Indexer side: exactly one iteration of the job loop
        self.mp.setattr(role, "_ROLE", "indexer")
        claimed = jobs.process_one("itest-indexer")
        self.assertIsNotNone(claimed)
        self.assertEqual(claimed.id, queued["job_id"])
        job = index_control_store.get_job(queued["job_id"])
        self.assertEqual(job.status, "done", job.error)
        self.assertIsNone(jobs.process_one("itest-indexer"), "queue drained")
        self.mp.setattr(role, "_ROLE", "api")

        pointer2 = index_control_store.read_pointer()
        self.assertGreater(pointer2.neo4j_gen, pointer1.neo4j_gen)
        self.assertNotEqual(pointer2.weaviate_collection, pointer1.weaviate_collection)
        self.assertEqual(graph_index.serving_gen(), pointer2.neo4j_gen, "the writer serves the new gen")
        # the API process still serves the old build until it follows
        self.assertEqual(api_graph.serving_gen(), pointer1.neo4j_gen)
        self.assertTrue(api_graph.has_symbol("billing::legacy_total"))

        changes = follower.sync_once()

        self.assertEqual(changes.get("neo4j_gen"), (pointer1.neo4j_gen, pointer2.neo4j_gen))
        self.assertEqual(changes.get("weaviate_collection"),
                         (pointer1.weaviate_collection, pointer2.weaviate_collection))
        self.assertEqual(api_graph.serving_gen(), pointer2.neo4j_gen)
        self.assertEqual(api_semantic.get_active_collection_name(), pointer2.weaviate_collection)
        self.assertTrue(api_graph.has_symbol("billing::refund_invoice"))
        self.assertFalse(api_graph.has_symbol("billing::legacy_total"))
        self.assertTrue(api_semantic.has_symbol("billing::refund_invoice"))
        self.assertTrue(api_graph.can_rollback(), "previous backend kept open for in-flight queries")
        # heartbeat reports what the API now serves (retention reads this)
        reports = {r.process_id: r for r in index_control_store.live_reports(60)}
        self.assertIn("itest-api", reports)
        self.assertEqual(reports["itest-api"].neo4j_gen, pointer2.neo4j_gen)
        self.assertEqual(reports["itest-api"].weaviate_collection, pointer2.weaviate_collection)
        self.assertEqual(reports["itest-api"].pointer_version, pointer2.version)
        # a second poll with no pointer change is a no-op
        self.assertEqual(follower.sync_once(), {})
