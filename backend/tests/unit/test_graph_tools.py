"""Graph read tools: blast radius, batch/transitive tools, field access, warnings detectors, module drift.

Split from the former test_rag_and_mcp.py — TestCase classes moved wholesale."""

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from app.core.index_store import index_metadata_store
from app.rag.ingestion.tree_sitter import extract_rust_chunks
from app.rag.indexing_service import index_rust_repository
from app.rag.retrieval.graph import graph_index
from app.rag.retrieval.semantic import semantic_index


class ObservationsTestCase(unittest.TestCase):
    """Metal-detector extraction: TODOs, swallowed errors, stubs, dead code."""

    def _chunk(self, symbol_id, content, start, end, kind="fn"):
        from app.schemas.codebase import CodeChunk
        return CodeChunk(symbol_id=symbol_id, file_path="t.rs", kind=kind,
                         content=content, start_line=start, end_line=end)

    def test_todo_extraction(self):
        from app.rag.ingestion.observations import extract_observations
        src = "\n".join([
            "fn a() {}",
            "// TODO fix duplicate entries before settlement",
            "// normal comment",
            "fn b() {}",
        ])
        obs = extract_observations(src, "t.rs", [])
        todos = [o for o in obs if o.kind == "todo"]
        self.assertEqual(len(todos), 1)
        self.assertEqual(todos[0].line, 2)
        self.assertIn("duplicate entries", todos[0].detail)

    def test_error_swallow(self):
        from app.rag.ingestion.observations import extract_observations
        src = "fn a() {\n    let _ = credit_wallet(&mut w, amt);\n    let x = 5;\n}\n"
        obs = extract_observations(src, "t.rs", [])
        kinds = [o.kind for o in obs]
        self.assertIn("error_swallow", kinds)
        sw = next(o for o in obs if o.kind == "error_swallow")
        self.assertIn("credit_wallet", sw.detail)

    def test_fail_open_on_auth(self):
        from app.rag.ingestion.observations import extract_observations
        src = "let token = headers.get(\"Authorization\").unwrap_or_default();\n"
        obs = extract_observations(src, "t.rs", [])
        self.assertTrue(any(o.kind == "fail_open" for o in obs))

    def test_fail_open_not_flagged_off_auth(self):
        from app.rag.ingestion.observations import extract_observations
        src = "let count = list.iter().count().unwrap_or_default();\n"
        obs = extract_observations(src, "t.rs", [])
        self.assertFalse(any(o.kind == "fail_open" for o in obs))

    def test_stub_function(self):
        from app.rag.ingestion.observations import extract_observations
        content = "\n".join([
            "fn settle_dispute(code: u32) {",
            "    println!(\"settling {}\", code);",
            "    info!(\"done\");",
            "}",
        ])
        chunk = self._chunk("m::settle_dispute", content, 1, 4)
        obs = extract_observations(content, "t.rs", [chunk])
        stubs = [o for o in obs if o.kind == "stub_fn"]
        self.assertEqual(len(stubs), 1)
        self.assertEqual(stubs[0].symbol_id, "m::settle_dispute")

    def test_real_function_not_stub(self):
        from app.rag.ingestion.observations import extract_observations
        content = "\n".join([
            "fn settle(code: u32) -> Result<()> {",
            "    let tx = db.begin()?;",
            "    info!(\"settling\");",
            "    Ok(())",
            "}",
        ])
        chunk = self._chunk("m::settle", content, 1, 5)
        obs = extract_observations(content, "t.rs", [chunk])
        self.assertFalse(any(o.kind == "stub_fn" for o in obs))

    def test_commented_out_code(self):
        from app.rag.ingestion.observations import extract_observations
        src = "\n".join([
            "// if check_if_txn_exists(tx, id) {",
            "//     return Err(Duplicate);",
            "// }",
        ])
        obs = extract_observations(src, "t.rs", [])
        self.assertTrue(any(o.kind == "commented_code" for o in obs))

    def test_symbol_attachment(self):
        from app.rag.ingestion.observations import extract_observations
        src = "fn outer() {\n    // FIXME: this drifts\n    let _ = do_thing();\n}\n"
        chunk = self._chunk("m::outer", src, 1, 4)
        obs = extract_observations(src, "t.rs", [chunk])
        for o in obs:
            if o.kind in ("fixme", "error_swallow"):
                self.assertEqual(o.symbol_id, "m::outer")

    def test_error_swallow_await_chain(self):
        from app.rag.ingestion.observations import extract_observations
        src = "let _ = tx.commit().await;\nlet _ = client.send(req).await.map_err(log).await;\n"
        obs = extract_observations(src, "t.rs", [])
        self.assertEqual(len([o for o in obs if o.kind == "error_swallow"]), 2)

    def test_fail_open_context_lines(self):
        from app.rag.ingestion.observations import extract_observations
        src = "\n".join([
            "match headers.get(\"X-Auth-Token\") {",
            "    Some(v) => v,",
            "    None => default_token.clone().unwrap_or_default(),",
            "}",
        ])
        obs = extract_observations(src, "t.rs", [])
        self.assertTrue(any(o.kind == "fail_open" for o in obs))

    def test_prose_comment_not_flagged_as_code(self):
        from app.rag.ingestion.observations import extract_observations
        src = "\n".join([
            "// Resolve TLS certificates for both modes.",
            "// This is more efficient if the pool is warm.",
            "// Note: the logging for CA is common.",
        ])
        obs = extract_observations(src, "t.rs", [])
        self.assertFalse(any(o.kind == "commented_code" for o in obs))

    def test_generic_params_not_mangled_into_symbol_ids(self):
        from app.rag.ingestion.tree_sitter import extract_rust_chunks
        src = "\n".join([
            "pub async fn update_dispute_status<C: Client>(conn: &C, id: u32) -> Result<()> {",
            "    Ok(())",
            "}",
            "",
            "pub fn process<S>(s: S) -> S { s }",
        ])
        chunks = extract_rust_chunks("crates/wallet/queries.rs", src)
        ids = [c.symbol_id for c in chunks]
        self.assertIn("crates::wallet::queries::update_dispute_status", ids)
        self.assertIn("crates::wallet::queries::process", ids)
        self.assertFalse(any("_C" in i or "_S" in i for i in ids), f"mangled ids: {ids}")

    def test_hub_names_do_not_create_phantom_edges(self):
        from app.rag.indexing_service import _build_name_index, _extract_call_targets
        from app.schemas.codebase import CodeChunk
        chunks = [
            CodeChunk(symbol_id=f"m{i}::new", file_path=f"src/file{i}.rs", kind="fn",
                      content="fn new() -> Self", start_line=1, end_line=1)
            for i in range(10)
        ]
        name_index = _build_name_index(chunks)
        caller = CodeChunk(symbol_id="x::caller", file_path="src/other.rs", kind="fn",
                           content="let c = new();", start_line=1, end_line=1)
        self.assertEqual(_extract_call_targets(caller, name_index), [],
                         "hub name 'new' with 10 candidates must not resolve cross-file")

    def test_scoped_resolution_prefers_same_file(self):
        from app.rag.indexing_service import _build_name_index, _extract_call_targets
        from app.schemas.codebase import CodeChunk
        chunks = [
            CodeChunk(symbol_id="m::process", file_path="src/a.rs", kind="fn",
                      content="fn process() {}", start_line=1, end_line=1),
            CodeChunk(symbol_id="n::process", file_path="src/b.rs", kind="fn",
                      content="fn process() {}", start_line=1, end_line=1),
        ]
        name_index = _build_name_index(chunks)
        caller = CodeChunk(symbol_id="x::caller", file_path="src/a.rs", kind="fn",
                           content="process();", start_line=1, end_line=1)
        calls = _extract_call_targets(caller, name_index)
        self.assertEqual(calls, ["m::process"], "same-file candidate must win")

    def test_qualified_call_resolves_precisely(self):
        from app.rag.indexing_service import _build_name_index, _build_path_index, _extract_call_targets
        from app.schemas.codebase import CodeChunk
        chunks = [
            CodeChunk(symbol_id="inv::InventoryClient::new", file_path="src/inv.rs", kind="fn",
                      content="fn new() {}", start_line=1, end_line=1),
        ] + [
            CodeChunk(symbol_id=f"m{i}::new", file_path=f"src/f{i}.rs", kind="fn",
                      content="fn new() {}", start_line=1, end_line=1)
            for i in range(8)
        ]
        name_index = _build_name_index(chunks)
        path_index = _build_path_index(chunks)
        caller = CodeChunk(symbol_id="h::handler", file_path="src/h.rs", kind="fn",
                           content="let c = InventoryClient::new();", start_line=1, end_line=1)
        calls = _extract_call_targets(caller, name_index, path_index)
        self.assertIn("inv::InventoryClient::new", calls)
        self.assertEqual(len(calls), 1, f"qualified call must resolve to exactly one target, got {calls}")

    def test_diff_scoped_resolution(self):
        from app.rag.diff_parser import resolve_diff_symbols

        class FakeGraph:
            def search_symbols(self, name, limit=20):
                # Two same-named symbols in different modules — the phantom case
                return [
                    {"symbol_id": "crates::wallet::queries::fetch_uam_users_map"},
                    {"symbol_id": "dashboard::admin::fetch_uam_users_map"},
                    {"symbol_id": "fastag::reports::fetch_uam_users_map"},
                ][:limit]

        diff = "\n".join([
            "--- a/crates/wallet/queries.rs",
            "+++ b/crates/wallet/queries.rs",
            "@@ -10,3 +10,4 @@",
            "-fn fetch_uam_users_map() -> Map {",
            "+fn fetch_uam_users_map() -> HashMap<String, User> {",
            "     let m = load();",
            " }",
        ])
        resolved = resolve_diff_symbols(diff, FakeGraph())
        ids = [s["symbol_id"] for s in resolved["changed_symbols"]]
        self.assertEqual(ids, ["crates::wallet::queries::fetch_uam_users_map"],
                         "must resolve only within the diff's modules")


class DiffModulesBoilerplateTestCase(unittest.TestCase):
    """diff_modules 500'd live (2026-10-06 17:18) — the boilerplate exclusion
    referenced _BOILERPLATE_SYMBOL_NAMES without defining it, and no test
    exercised the code path. This test calls the real function."""

    def test_diff_modules_excludes_boilerplate(self):
        from types import SimpleNamespace
        from unittest.mock import patch

        from app.mcp.tools import graph_read_tools as grt

        chunks = [
            SimpleNamespace(symbol_id="m::a::close_tag", kind="fn"),
            SimpleNamespace(symbol_id="m::a::From", kind="impl"),
            SimpleNamespace(symbol_id="m::a::ist_day_start_utc", kind="fn"),
            SimpleNamespace(symbol_id="m::b::close_tag", kind="fn"),
            SimpleNamespace(symbol_id="m::b::process", kind="fn"),
        ]
        snap = SimpleNamespace(chunks=chunks)
        with patch("app.core.index_store.index_metadata_store.load_snapshot", return_value=snap):
            out = grt.diff_modules("m::a", "m::b")
        self.assertNotIn("error", out, f"diff_modules must not fail: {out.get('error')}")
        # From + ist_day_start_utc excluded from m::a's symbol count
        self.assertEqual(out["symbols_a"], 1)
        self.assertEqual(out["symbols_b"], 2)
        self.assertIn("from", out["boilerplate_excluded"])


class NewDetectorKindsTestCase(unittest.TestCase):
    def test_dropped_future_error_mask_constant_return(self) -> None:
        from app.rag.ingestion.observations import extract_observations

        source = (
            "async fn fire_forget(job: Job) {\n"
            "    let _ = job.run().await;\n"
            "}\n"
            "fn hide_error(r: Result<u8, E>) -> Result<u8, ()> {\n"
            "    r.map_err(|_e| ())\n"
            "}\n"
            "fn should_deduct_for_unsettled_transaction() -> bool {\n"
            "    true\n"
            "}\n"
        )
        chunks = extract_rust_chunks("src/lib.rs", source)
        obs = extract_observations(source, "src/lib.rs", chunks)
        kinds = {o.kind for o in obs}
        self.assertIn("dropped_future", kinds)
        self.assertIn("error_mask", kinds)
        self.assertIn("constant_return", kinds)
        stub = next(o for o in obs if o.kind == "constant_return")
        self.assertIn("hard-coded", stub.detail)


class FieldAccessAndStringProducersTestCase(unittest.TestCase):
    def setUp(self) -> None:
        semantic_index.reset()
        graph_index.reset()
        index_metadata_store.reset()

    def test_field_readers_and_writers(self) -> None:
        from app.mcp.tools.graph_read_tools import find_field_access

        with TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            (root / "src").mkdir()
            (root / "src" / "lib.rs").write_text(
                "pub struct ChargebackTxn {\n"
                "    pub transaction_ref_id: String,\n"
                "}\n"
                "pub fn read_it(t: &ChargebackTxn) -> &str {\n"
                "    &t.transaction_ref_id\n"
                "}\n"
                "pub fn write_it(t: &mut ChargebackTxn) {\n"
                "    t.transaction_ref_id = String::new();\n"
                "}\n"
            )
            with patch("app.rag.indexing_service.settings.codebase_root_path", temp_dir):
                index_rust_repository(temp_dir)

            out = find_field_access("ChargebackTxn", "transaction_ref_id")
            self.assertGreaterEqual(out["readers_count"], 1)
            self.assertGreaterEqual(out["writers_count"], 1)
            self.assertTrue(any("read_it" in r["symbol_id"] for r in out["readers"]))

    def test_string_producers_flag_disagreement(self) -> None:
        from app.mcp.tools.graph_read_tools import find_string_producers

        with TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            (root / "src").mkdir()
            (root / "src" / "lib.rs").write_text(
                'pub fn rust_side() -> String {\n'
                '    format!("UT-TXN-{}", 1)\n'
                '}\n'
                "pub fn sql_side() -> &'static str {\n"
                "    \"SELECT * FROM t WHERE ref LIKE 'TXN-%'\"\n"
                "}\n"
            )
            with patch("app.rag.indexing_service.settings.codebase_root_path", temp_dir):
                index_rust_repository(temp_dir)

            out = find_string_producers("TXN-")
            self.assertGreaterEqual(out["producers_count"], 2)
            self.assertIn("disagree", out["note"])


class BatchAndTransitiveToolsTestCase(unittest.TestCase):
    def setUp(self) -> None:
        semantic_index.reset()
        graph_index.reset()
        index_metadata_store.reset()

    def test_search_symbols_batch_resolves_many(self) -> None:
        from app.mcp.tools.graph_read_tools import search_symbols_batch

        with TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            (root / "src").mkdir()
            (root / "src" / "lib.rs").write_text(
                "pub fn alpha_fn() {}\n"
                "pub fn beta_fn() {}\n"
            )
            with patch("app.rag.indexing_service.settings.codebase_root_path", temp_dir):
                index_rust_repository(temp_dir)

            out = search_symbols_batch(["alpha_fn", "beta_fn", "missing_fn"])
            self.assertEqual(out["queries_resolved"], 3)
            self.assertTrue(out["results"]["alpha_fn"])
            self.assertIn("missing_fn", out["unresolved"])
            self.assertEqual(out["calls_saved"], 2)

    def test_batch_blast_radius_summary_only(self) -> None:
        from app.mcp.tools.graph_read_tools import batch_blast_radius

        with TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            (root / "src").mkdir()
            (root / "src" / "lib.rs").write_text(
                "pub fn inner_fn() {}\n"
                "pub fn outer_fn() { inner_fn(); }\n"
            )
            with patch("app.rag.indexing_service.settings.codebase_root_path", temp_dir):
                index_rust_repository(temp_dir)

            out = batch_blast_radius(["outer_fn"], summary_only=True, resolve_names=True)
            self.assertTrue(out["summary_only"])
            self.assertNotIn("upstream", out["results"][0])
            self.assertIn("total_connections", out["results"][0])

    def test_get_tests_for_symbol_transitive_depth(self) -> None:
        from app.mcp.tools.graph_read_tools import get_tests_for_symbol, search_symbols

        with TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            (root / "src").mkdir()
            # The test exercises fetch_transaction_id ONLY through
            # process_transaction — depth=1 must report zero, depth=2 finds it
            # (the vehicle_registration_tests case from the reviewer).
            (root / "src" / "lib.rs").write_text(
                "pub fn fetch_transaction_id() -> i64 { 1 }\n"
                "pub fn process_transaction() -> i64 { fetch_transaction_id() }\n"
                "\n#[cfg(test)]\nmod vehicle_registration_tests {\n"
                "    #[test]\n    fn exercises_it() {\n"
                "        let v = process_transaction();\n"
                "        assert_eq!(v, 1);\n"
                "    }\n}\n"
            )
            with patch("app.rag.indexing_service.settings.codebase_root_path", temp_dir):
                index_rust_repository(temp_dir)

                hit = search_symbols("fetch_transaction_id")["symbols"][0]["symbol_id"]
                shallow = get_tests_for_symbol(hit, depth=1)
                deep = get_tests_for_symbol(hit, depth=2)
            self.assertEqual(deep["test_count"], shallow["test_count"] + len(deep["tests_transitive"]))
            self.assertGreaterEqual(deep["test_count"], 1, deep)
            self.assertTrue(deep["tests_transitive"], deep)
            self.assertTrue(any("assert" in a.get("code", "") for a in deep["assertions"]), deep["assertions"])


class BlastRadiusDirectnessTestCase(unittest.TestCase):
    """get_blast_radius promised DIRECT callers but delegated at depth=2,
    flattening callers-of-callers into the list (2026-10-19: 8 'direct
    callers' of which 6 were 2-hop or siblings)."""

    def test_neo4j_blast_radius_queries_at_depth_1(self):
        from app.rag.retrieval.neo4j_graph import Neo4jGraphIndex

        captured = {}
        backend = Neo4jGraphIndex.__new__(Neo4jGraphIndex)

        def fake_neighbors(symbol_id, depth=1):
            captured["depth"] = depth
            from app.schemas.codebase import GraphNeighborhood

            return GraphNeighborhood(symbol_id=symbol_id)

        backend.get_neighbors = fake_neighbors
        backend.get_blast_radius("m::fn")
        self.assertEqual(captured["depth"], 1)


class GroundTruthDirectCallersTestCase(unittest.TestCase):
    """Hand-checked ground truth on walton 85c4f3f82 — the numbers both of
    today's reviews got wrong (23 'callers' inflated by 2-hop + siblings):

      fetch_transaction_id
        callers: process_transaction, handle_debit_or_credit_adjustments,
                 handle_debit_chargeback_rejection, handle_dispute_acceptance,
                 handle_dispute_rejection, handle_adjustment_for_dispute,
                 test_process_vehicle_registration_settles_unsettled_transactions
        callees: generate_ref_id, wallet::queries::transactions::find_by_ref_id,
                 unsettled_transaction_queries::find_by_ref_id

      generate_transaction_metadata_from_params
        callers: process_transaction, log_unsettled_transaction_from_params
        (generate_ref_id / send_low_and_negative_balance_notifications are
        SIBLINGS — called by process_transaction, reachable up-then-down, and
        must never appear as callers)
    """

    NETC = (
        "pub fn fetch_transaction_id() -> i64 {\n"
        "    let _ = transactions::find_by_ref_id(1);\n"
        "    let _ = unsettled_transaction_queries::find_by_ref_id(2);\n"
        "    generate_ref_id()\n"
        "}\n"
        "pub fn generate_ref_id() -> i64 { 1 }\n"
        "pub fn send_low_and_negative_balance_notifications() {}\n"
        "pub fn generate_transaction_metadata_from_params() {}\n"
        "pub fn log_unsettled_transaction_from_params() {\n"
        "    generate_transaction_metadata_from_params();\n"
        "}\n"
        "pub async fn process_transaction() {\n"
        "    match fetch_transaction_id().await { _ => {} }\n"
        "    generate_ref_id();\n"
        "    send_low_and_negative_balance_notifications();\n"
        "    generate_transaction_metadata_from_params();\n"
        "}\n"
    )
    DISPUTES = "".join(
        f"pub fn {name}() {{\n    fetch_transaction_id();\n}}\n"
        for name in [
            "handle_debit_or_credit_adjustments",
            "handle_debit_chargeback_rejection",
            "handle_dispute_acceptance",
            "handle_dispute_rejection",
            "handle_adjustment_for_dispute",
        ]
    )
    WALLET = "pub fn find_by_ref_id(id: i64) -> i64 { id }\n"
    UNSETTLED = "pub fn find_by_ref_id(id: i64) -> i64 { id + 1 }\n"
    TESTS = (
        "#[test]\n"
        "fn test_process_vehicle_registration_settles_unsettled_transactions() {\n"
        "    fetch_transaction_id();\n"
        "}\n"
    )

    def setUp(self) -> None:
        semantic_index.reset()
        graph_index.reset()
        index_metadata_store.reset()

    def _write_fixture(self, root: Path) -> None:
        (root / "src/product/core").mkdir(parents=True)
        (root / "src/scripts").mkdir(parents=True)
        (root / "src/wallet/queries").mkdir(parents=True)
        (root / "src/storage/queries").mkdir(parents=True)
        (root / "src/product/core/netc_transaction_core.rs").write_text(self.NETC)
        (root / "src/scripts/fastag_disputes_processor.rs").write_text(self.DISPUTES)
        (root / "src/wallet/queries/transactions.rs").write_text(self.WALLET)
        (root / "src/storage/queries/unsettled_transaction_queries.rs").write_text(self.UNSETTLED)
        (root / "src/product/core/vehicle_registration_tests.rs").write_text(self.TESTS)

    @staticmethod
    def _resolve(name: str) -> str:
        from app.mcp.tools.graph_read_tools import search_symbols

        hits = search_symbols(name)["symbols"]
        return next(h["symbol_id"] for h in hits if h["symbol_id"].endswith("::" + name))

    def test_fetch_transaction_id_ground_truth(self):
        from app.mcp.tools.graph_read_tools import get_blast_radius

        with TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            self._write_fixture(root)
            with patch("app.rag.indexing_service.settings.codebase_root_path", temp_dir):
                index_rust_repository(temp_dir)
                br = get_blast_radius(self._resolve("fetch_transaction_id"))

            callers = {s.split("::")[-1] for s in br["upstream"]}
            self.assertEqual(callers, {
                "process_transaction",
                "handle_debit_or_credit_adjustments",
                "handle_debit_chargeback_rejection",
                "handle_dispute_acceptance",
                "handle_dispute_rejection",
                "handle_adjustment_for_dispute",
                "test_process_vehicle_registration_settles_unsettled_transactions",
            }, br["upstream"])

            callees = br["downstream"]
            shorts = [s.split("::")[-1] for s in callees]
            self.assertIn("generate_ref_id", shorts)
            self.assertEqual(shorts.count("find_by_ref_id"), 2,
                             f"both name-collision variants required: {callees}")
            self.assertEqual(len(callees), 3, callees)

    def test_generate_metadata_callers_exact_and_siblings_stay_out(self):
        from app.mcp.tools.graph_read_tools import get_blast_radius

        with TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            self._write_fixture(root)
            with patch("app.rag.indexing_service.settings.codebase_root_path", temp_dir):
                index_rust_repository(temp_dir)
                br = get_blast_radius(self._resolve("generate_transaction_metadata_from_params"))

            callers = {s.split("::")[-1] for s in br["upstream"]}
            self.assertEqual(callers, {"process_transaction", "log_unsettled_transaction_from_params"},
                             f"2-hop and sibling pollution: {br['upstream']}")

    def test_siblings_not_in_up_cone_at_any_depth(self):
        with TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            self._write_fixture(root)
            with patch("app.rag.indexing_service.settings.codebase_root_path", temp_dir):
                index_rust_repository(temp_dir)
                # backend-level traverse: members of the direction-locked cones
                hoods = graph_index.traverse(
                    self._resolve("generate_transaction_metadata_from_params"), depth=3)

            members = {n.symbol_id.split("::")[-1] for n in hoods}
            self.assertIn("process_transaction", members)
            self.assertNotIn("generate_ref_id", members,
                             "up-then-down sibling leaked into the radius as a member")
            self.assertNotIn("send_low_and_negative_balance_notifications", members,
                             "up-then-down sibling leaked into the radius as a member")
