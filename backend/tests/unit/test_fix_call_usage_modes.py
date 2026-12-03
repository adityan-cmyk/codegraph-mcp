"""CALLS edges keep their usage_modes (http_route links) in the graph and
blast-radius tools surface them — they used to be dropped by the writer."""

import unittest
from unittest.mock import MagicMock, patch

from app.rag import indexing_service
from app.rag.retrieval.graph import InMemoryGraphIndex
from app.schemas.codebase import GraphEdge

HTTP = ["http_route", "route:GET /users/{}"]


class CallModesBySourceTestCase(unittest.TestCase):
    def test_only_calls_with_modes(self) -> None:
        edges = [
            GraphEdge(source_symbol_id="ui::load", target_symbol_id="api::users", relation="calls", usage_modes=HTTP),
            GraphEdge(source_symbol_id="ui::load", target_symbol_id="ui::fmt", relation="calls"),
            GraphEdge(source_symbol_id="ui::load", target_symbol_id="ui::User", relation="uses",
                      usage_modes=["construction"]),
        ]
        self.assertEqual(indexing_service._call_modes_by_source(edges), {"ui::load": {"api::users": HTTP}})


class InMemoryGraphCallModesTestCase(unittest.TestCase):
    def test_blast_radius_reports_call_modes_both_directions(self) -> None:
        g = InMemoryGraphIndex()
        g.upsert_symbol("ui::load", calls=["api::users", "ui::fmt"], call_modes={"api::users": HTTP},
                        metadata={"kind": "fn"})
        g.upsert_symbol("api::users", metadata={"kind": "fn"})
        caller_side = g.get_blast_radius("ui::load")
        self.assertEqual(caller_side.downstream_modes, {"api::users": HTTP})
        handler_side = g.get_blast_radius("api::users")
        self.assertEqual(handler_side.upstream_modes, {"ui::load": HTTP})
        g.remove_symbols(["ui::load"])
        self.assertEqual(g.get_blast_radius("api::users").upstream_modes, {})


class Neo4jWriterPersistsCallModesTestCase(unittest.TestCase):
    def test_calls_rows_carry_modes(self) -> None:
        from app.rag.retrieval.neo4j_graph import Neo4jGraphIndex

        tx = MagicMock()
        session = MagicMock()
        session.execute_write.side_effect = lambda fn: fn(tx)
        driver = MagicMock()
        driver.session.return_value.__enter__.return_value = session
        g = Neo4jGraphIndex.__new__(Neo4jGraphIndex)
        g._gen = 3
        with patch.object(Neo4jGraphIndex, "_get_driver", return_value=driver):
            g.upsert_symbol("ui::load", calls=["api::users", "ui::fmt"], call_modes={"api::users": HTTP})
        calls_runs = [c for c in tx.run.call_args_list if "MERGE (s)-[r:CALLS]->(t)" in c.args[0]]
        self.assertEqual(len(calls_runs), 1)
        self.assertIn("r.usage_modes = row.modes", calls_runs[0].args[0])
        self.assertEqual(calls_runs[0].kwargs["rows"], [
            {"target": "api::users", "modes": HTTP},
            {"target": "ui::fmt", "modes": None},
        ])

    def test_neighbors_read_call_modes(self) -> None:
        from app.rag.retrieval.neo4j_graph import Neo4jGraphIndex

        def run(query, **_kw):
            if "<-[r:CALLS" in query:
                return [{"id": "ui::load", "modes": HTTP}, {"id": "ui::other", "modes": None}]
            if "-[r:CALLS" in query:
                return [{"id": "db::q", "modes": None}]
            return []

        session = MagicMock()
        session.run.side_effect = run
        driver = MagicMock()
        driver.session.return_value.__enter__.return_value = session
        g = Neo4jGraphIndex.__new__(Neo4jGraphIndex)
        g._gen = 3
        with patch.object(Neo4jGraphIndex, "_get_driver", return_value=driver):
            hood = g.get_neighbors("api::users")
        self.assertEqual(hood.upstream, ["ui::load", "ui::other"])
        self.assertEqual(hood.upstream_modes, {"ui::load": HTTP})
        self.assertEqual(hood.downstream_modes, {})


class BlastRadiusToolsSurfaceCallModesTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.graph = InMemoryGraphIndex()
        self.graph.upsert_symbol("ui::load", calls=["api::users"], call_modes={"api::users": HTTP},
                                 metadata={"kind": "fn"})
        self.graph.upsert_symbol("ui::plain", calls=["api::users"], metadata={"kind": "fn"})
        self.graph.upsert_symbol("api::users", metadata={"kind": "fn"})
        from app.rag.retrieval.graph import GraphIndexProxy

        proxy = GraphIndexProxy(self.graph)  # production wraps backends in the proxy
        self.patches = [
            patch("app.mcp.tools.blast_radius.graph_index", proxy),
            patch("app.rag.retrieval.graph.graph_index", proxy),
            patch("app.core.query_cache.cache_get", return_value=None),
            patch("app.core.query_cache.cache_set"),
        ]
        for p in self.patches:
            p.start()
        self.addCleanup(lambda: [p.stop() for p in self.patches])

    def test_get_blast_radius(self) -> None:
        from app.mcp.tools.blast_radius import get_blast_radius

        out = get_blast_radius("api::users")
        self.assertEqual(sorted(out["upstream"]), ["ui::load", "ui::plain"])
        self.assertEqual(out["upstream_modes"], {"ui::load": HTTP})
        self.assertEqual(out["usage_mode_summary"].get("http_route"), 1)

        filtered = get_blast_radius("api::users", usage_modes_filter=["http_route"])
        self.assertEqual(sorted(filtered["upstream"]), ["ui::load", "ui::plain"], "callers are not removed")
        self.assertEqual(filtered["filtered_by_usage_modes"]["upstream_matches"], 1)
        self.assertEqual(filtered["upstream_modes"], {"ui::load": HTTP})

        none = get_blast_radius("api::users", usage_modes_filter=["pattern_match"])
        self.assertEqual(none["upstream_modes"], {})

    def test_detailed_and_traverse(self) -> None:
        from app.mcp.tools.blast_radius import get_blast_radius_detailed, traverse_graph

        detailed = get_blast_radius_detailed("api::users")
        by_id = {e["symbol_id"]: e for e in detailed["upstream"]}
        self.assertEqual(by_id["ui::load"]["usage_modes"], HTTP)
        self.assertNotIn("usage_modes", by_id["ui::plain"])

        trav = traverse_graph("api::users", depth=1, exclude_shared_state_types=False)
        root = next(n for n in trav["neighborhoods"] if n["symbol_id"] == "api::users")
        self.assertEqual(root["upstream_modes"], {"ui::load": HTTP})


if __name__ == "__main__":
    unittest.main()
