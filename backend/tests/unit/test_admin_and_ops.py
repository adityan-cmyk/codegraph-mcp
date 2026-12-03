"""Admin control plane, admin auth path, and power-event ops alerts.

Split from the former test_rag_and_mcp.py — TestCase classes moved wholesale."""

import unittest


class AdminControlPlaneTestCase(unittest.TestCase):
    def test_cache_compression_roundtrip(self):
        from app.core import query_cache as qc

        class FakeRedis:
            def __init__(self):
                self.store = {}
            def set(self, k, v, ex=None):
                self.store[k] = v
            def get(self, k):
                return self.store.get(k)
            def ping(self):
                return True
            def sadd(self, k, m):
                pass
            def expire(self, k, t):
                pass
            def smembers(self, k):
                return set()
            def delete(self, *k):
                return 0
            def scan_iter(self, match=None, count=None):
                return iter([])
            def dbsize(self):
                return len(self.store)

        fake = FakeRedis()
        qc._CLIENT = fake
        try:
            payload = {"result": "x" * 2000}
            qc.cache_set("t", {"a": 1}, payload, ttl=100, tags=["graph"])
            raw = list(fake.store.values())[0]
            self.assertTrue(raw.startswith(b"Z1:"), "large payloads must compress")
            self.assertLess(len(raw), 2000, "compression must actually shrink")
            got = qc.cache_get("t", {"a": 1})
            self.assertEqual(got["result"], "x" * 2000, "decompression must round-trip")
        finally:
            qc._CLIENT = None
            qc._STATS.update({"hits": 0, "misses": 0, "errors": 0, "sets": 0, "tag_invalidations": 0, "bytes_stored": 0})

    def test_ttl_capped(self):
        from app.core import query_cache as qc

        captured = {}
        class FakeRedis:
            def set(self, k, v, ex=None):
                captured["ex"] = ex
            def ping(self):
                return True
            def sadd(self, *a):
                pass
            def expire(self, *a):
                pass
        qc._CLIENT = FakeRedis()
        try:
            qc.cache_set("t", {}, {}, ttl=999999)
            self.assertLessEqual(captured["ex"], qc.MAX_TTL, "TTL must be hard-capped")
        finally:
            qc._CLIENT = None

    def test_admin_token_required(self):
        from fastapi.testclient import TestClient
        from app.api.routers.admin import router
        from fastapi import FastAPI
        app = FastAPI()
        app.include_router(router)
        client = TestClient(app)
        r = client.get("/api/admin/cache")
        self.assertIn(r.status_code, (401, 503))

    def test_crate_graph_tool(self):
        from unittest.mock import patch
        from app.mcp.tools import graph_read_tools as grt
        fake_graph = {
            "common": {"path": "crates/common", "manifest_dir": "/x", "dependencies": [], "dependents": ["wallet", "uam"]},
            "wallet": {"path": "crates/wallet", "manifest_dir": "/x", "dependencies": ["common"], "dependents": []},
            "uam": {"path": "crates/uam", "manifest_dir": "/x", "dependencies": ["common"], "dependents": []},
        }
        with patch("app.rag.ingestion.crate_graph.load_crate_graph", return_value=fake_graph):
            full = grt.get_crate_graph()
            self.assertEqual(full["crate_count"], 3)
            self.assertEqual(full["internal_edges"], 2)
            self.assertTrue(any(c["crate"] == "common" and c["dependents"] == 2 for c in full["most_depended_on"]))
            self.assertIsNone(full["crate_cycles"], "DAG workspace must report no cycles")

            single = grt.get_crate_graph("common")
            self.assertEqual(single["dependent_count"], 2)
            self.assertEqual(single["cross_crate_risk"], "medium", ">5 dependents is high; 2 is medium")
            self.assertEqual(single["dependencies"], [])

            missing = grt.get_crate_graph("nope")
            self.assertIn("unknown crate", missing["error"])

    def test_hotspots_incident_factor(self):
        from unittest.mock import patch
        from types import SimpleNamespace
        from app.rag.retrieval.graph import graph_index
        # the git-ingestor's 5-min history cache survives between tests and
        # serves another test's mocked commits here — clear it for hermeticity
        from app.rag.ingestion import git_ingestor as _gi
        _gi._HISTORY_CACHE.clear()
        # same for the shared graph singleton: prior tests' symbols inflate
        # this symbol's degree otherwise
        graph_index.reset()
        graph_index.upsert_symbol("crates::x::hot", metadata={"kind": "fn", "file_path": "crates/x/hot.rs"})
        for i in range(5):
            graph_index.upsert_symbol(f"crates::x::c{i}", calls=["crates::x::hot"], metadata={"kind": "fn"})
        snap = SimpleNamespace(chunks=[
            SimpleNamespace(symbol_id="crates::x::hot", file_path="crates/x/hot.rs",
                            start_line=1, end_line=5, is_test=False, kind="fn", visibility="pub"),
        ])
        fake_churn = {"crates/x/hot.rs": 5}
        fake_history = [
            {"author": "alice", "subject": "fix: payment bug", "files": ["crates/x/hot.rs"]},
            {"author": "bob", "subject": "revert previous change", "files": ["crates/x/hot.rs"]},
            {"author": "alice", "subject": "feat: new thing", "files": ["crates/x/hot.rs"]},
            {"author": "carol", "subject": "unrelated", "files": ["other.rs"]},
        ]
        from app.mcp.tools import graph_read_tools as grt
        with patch("app.rag.ingestion.git_ingestor.get_file_churn", return_value=fake_churn), \
             patch("app.rag.ingestion.git_ingestor.get_recent_history", return_value=fake_history), \
             patch("app.core.index_store.index_metadata_store.load_snapshot", return_value=snap):
            out = grt.find_hotspots(days=30)
        h = out["hotspots"][0]
        self.assertEqual(h["components"]["fix_or_revert_commits"], 2)
        self.assertFalse(h["components"]["bus_factor"], "mixed authorship must not trigger the bus-factor penalty")
        # 5 commits x degree 5 -> 0.5 (NO floor: connectivity must scale;
        # flooring made zero-connection files rank as hotspots) x 1.5 x 1.1 x 1.0
        self.assertAlmostEqual(h["score"], 4.1, places=1)

    def test_ownership_and_cochange(self):
        from app.rag.ingestion.git_ingestor import get_ownership, get_co_change_pairs
        from unittest.mock import patch
        fake_history = [
            {"author": "alice", "subject": "s", "files": ["a.rs", "b.rs"]},
            {"author": "alice", "subject": "s", "files": ["a.rs", "b.rs"]},
            {"author": "alice", "subject": "s", "files": ["a.rs"]},
            {"author": "bob", "subject": "s", "files": ["b.rs", "c.rs"]},
        ]
        with patch("app.rag.ingestion.git_ingestor.get_recent_history", return_value=fake_history):
            own = get_ownership(days=30)
            self.assertEqual(own["a.rs"]["top_author"], "alice")
            self.assertEqual(own["a.rs"]["top_author_share"], 1.0)
            self.assertEqual(own["b.rs"]["author_count"], 2)
            pairs = get_co_change_pairs(days=30, min_count=2)
            self.assertEqual(pairs.get(("a.rs", "b.rs")), 2)
            self.assertNotIn(("b.rs", "c.rs"), pairs, "below min_count")

    def test_scip_refinement_disabled_by_default(self):
        from app.rag.indexing_service import _load_scip_refinement
        self.assertIsNone(_load_scip_refinement(None),
                          "refinement must be a no-op when disabled or index missing")

    def test_scip_edge_extraction(self):
        from types import SimpleNamespace
        from app.rag.ingestion import scip_ingestor as si

        # synthesize a minimal protobuf index
        from app.rag.ingestion.scip import scip_pb2
        idx = scip_pb2.Index()
        doc = idx.documents.add()
        doc.relative_path = "crates/x/pay.rs"
        # def occurrence for process_payment at line 10 (name span)
        d = doc.occurrences.add()
        d.symbol = "rust-analyzer cargo x 0.1.0 pay/process_payment()."
        d.symbol_roles = 1
        d.range.extend([10, 7, 23])
        # reference to settle_txn inside process_payment body (line 12)
        r = doc.occurrences.add()
        r.symbol = "rust-analyzer cargo x 0.1.0 settle/settle_txn()."
        r.symbol_roles = 0
        r.range.extend([12, 8, 18])
        # reference at line 2 (imports — outside any fn body)
        r2 = doc.occurrences.add()
        r2.symbol = "rust-analyzer cargo x 0.1.0 settle/settle_txn()."
        r2.symbol_roles = 0
        r2.range.extend([2, 4, 14])

        import tempfile, os
        with tempfile.NamedTemporaryFile(suffix=".scip", delete=False) as f:
            f.write(idx.SerializeToString())
            path = f.name
        try:
            chunks = [
                SimpleNamespace(symbol_id="crates::x::pay::process_payment",
                                file_path="crates/x/pay.rs", kind="fn",
                                start_line=10, end_line=40, is_test=False, visibility="pub"),
                SimpleNamespace(symbol_id="crates::x::settle::settle_txn",
                                file_path="crates/x/settle.rs", kind="fn",
                                start_line=1, end_line=30, is_test=False, visibility="pub"),
            ]
            edges, stats = si.build_scip_edges(path, chunks)
        finally:
            os.unlink(path)

        self.assertIn("crates::x::pay::process_payment", edges)
        edge_list = edges["crates::x::pay::process_payment"]
        self.assertIn(("crates::x::settle::settle_txn", "calls"), edge_list,
                      "fn reference inside fn body = CALLS edge")
        # import-line reference must NOT create an edge (outside fn bodies)
        self.assertEqual(len([e for e in edge_list if e[0] == "crates::x::settle::settle_txn"]), 1)


class AdminConsoleAuthPathTestCase(unittest.TestCase):
    """The outer API_AUTH_TOKEN middleware must let /api/admin/* through to
    the admin router's own ADMIN_PANEL_TOKEN check — otherwise the scoped
    admin token can never work against the live app (only against the router
    mounted standalone in tests, which is how the bug shipped)."""

    def test_admin_prefix_bypasses_outer_api_token(self):
        from fastapi.testclient import TestClient

        from app.main import app

        client = TestClient(app)
        # no API_AUTH_TOKEN supplied — must still reach the admin router's
        # own check (401 = wrong/absent admin token, 503 = admin token not
        # configured; both are router-level responses proving the outer
        # middleware did not shadow the scoped admin path)
        r = client.get("/api/admin/cache")
        self.assertIn(r.status_code, (401, 503))


class PowerEventTestCase(unittest.TestCase):
    """Power-event detection: only a recent host boot counts, deduped by
    boot_id, and the recovery email carries live stats."""

    def test_recent_boot_without_prior_alert_triggers(self):
        from unittest.mock import patch

        from app.core import power_events as pe

        with patch.object(pe, "_host_uptime_seconds", return_value=300.0), \
             patch.object(pe, "_boot_id", return_value="boot-1"), \
             patch.object(pe, "_already_alerted_for_boot", return_value=False), \
             patch.object(pe, "_mark_boot_alerted") as mark, \
             patch.object(pe, "_collect_recovery_stats", return_value=[("graph nodes", "7,509")]), \
             patch("app.core.notifications.send_email") as mail:
            pe.check_and_notify_power_event()
            mark.assert_called_once_with("boot-1")
            mail.assert_called_once()
            body = mail.call_args[0][1]
            self.assertIn("graph nodes", body)
            self.assertIn("power", mail.call_args[0][0].lower())

    def test_old_boot_is_routine_start(self):
        from unittest.mock import patch

        from app.core import power_events as pe

        with patch.object(pe, "_host_uptime_seconds", return_value=86400.0), \
             patch.object(pe, "_boot_id", return_value="boot-2"), \
             patch.object(pe, "_mark_boot_alerted") as mark, \
             patch("app.core.notifications.send_email") as mail:
            pe.check_and_notify_power_event()
            mark.assert_not_called()
            mail.assert_not_called()

    def test_same_boot_never_alerts_twice(self):
        from unittest.mock import patch

        from app.core import power_events as pe

        with patch.object(pe, "_host_uptime_seconds", return_value=120.0), \
             patch.object(pe, "_boot_id", return_value="boot-3"), \
             patch.object(pe, "_already_alerted_for_boot", return_value=True), \
             patch.object(pe, "_mark_boot_alerted") as mark, \
             patch("app.core.notifications.send_email") as mail:
            pe.check_and_notify_power_event()
            mark.assert_not_called()
            mail.assert_not_called()
