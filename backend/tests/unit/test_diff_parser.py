"""Diff parsing: rename detection and change classification.

Split from the former test_rag_and_mcp.py — TestCase classes moved wholesale."""

import unittest


class DiffRenameDetectionTestCase(unittest.TestCase):
    def test_fn_rename_pairs_old_and_new(self) -> None:
        from app.rag.diff_parser import extract_symbols_from_diff

        diff = (
            "--- a/crates/x/src/lib.rs\n+++ b/crates/x/src/lib.rs\n"
            "@@ -1,3 +1,3 @@\n"
            "-pub fn lookup_txn_for_advice(id: i64) -> Option<Txn> {\n"
            "-    db.find(id)\n"
            "-}\n"
            "+pub fn find_advised_txn(id: i64) -> Option<Txn> {\n"
            "+    db.find(id)\n"
            "+}\n"
        )
        result = extract_symbols_from_diff(diff)
        self.assertIn("lookup_txn_for_advice", result["renamed_symbols"])
        self.assertEqual(result["renamed_symbols"]["lookup_txn_for_advice"], "find_advised_txn")
        self.assertNotIn("lookup_txn_for_advice", result["deleted_symbols"])
        self.assertNotIn("find_advised_txn", result["added_symbols"])

    def test_file_rename_recorded(self) -> None:
        from app.rag.diff_parser import extract_symbols_from_diff

        diff = (
            "diff --git a/old/mod.rs b/new/mod.rs\n"
            "similarity index 90%\n"
            "rename from old/mod.rs\n"
            "rename to new/mod.rs\n"
            "--- a/old/mod.rs\n+++ b/new/mod.rs\n"
            "@@ -1 +1 @@\n- pub fn f() {}\n+ pub fn f() { let x = 1; }\n"
        )
        result = extract_symbols_from_diff(diff)
        self.assertEqual(result["renamed_files"].get("old/mod.rs"), "new/mod.rs")

    def test_pr_breakdown_buckets(self) -> None:
        from app.mcp.tools.graph_read_tools import analyze_pr_diff

        diff = (
            "--- a/src/lib.rs\n+++ b/src/lib.rs\n"
            "@@ -1,2 +1,2 @@\n"
            "-fn removed_helper() { a() }\n"
            "+fn added_helper() { a() }\n"
        )
        out = analyze_pr_diff(diff)
        self.assertIn("pr_breakdown", out)
        breakdown = out["pr_breakdown"]
        self.assertIn("removed_from_master", breakdown)
        self.assertIn("added_not_in_index", breakdown)
