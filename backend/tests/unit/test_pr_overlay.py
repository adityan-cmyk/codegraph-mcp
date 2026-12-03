"""PR overlay for analyze_pr_diff: unified-diff applier, post-PR symbol and
edge delta (Rust + Python), context-mismatch fallback, path safety."""

import importlib.util
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from app.core.index_store import index_metadata_store
from app.rag.retrieval.graph import graph_index
from app.rag.retrieval.semantic import semantic_index

HAS_TS = importlib.util.find_spec("tree_sitter_language_pack") is not None
needs_ts = unittest.skipUnless(HAS_TS, "tree-sitter-language-pack not installed (binary wheel unavailable)")


def _write(root: Path, files: dict[str, str]) -> None:
    for rel, text in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")


def _index(root: str, languages: str = "rust") -> None:
    from app.rag.indexing_service import index_rust_repository

    with patch("app.rag.indexing_service.settings.indexing_allowed_roots", [root]), patch(
        "app.rag.indexing_service.settings.codebase_root_path", root
    ), patch("app.core.config.settings.codegraph_languages", languages):
        index_rust_repository(root)


def _analyze(diff: str, root: str | None, languages: str = "rust", **kwargs):
    from app.mcp.tools.graph_read_tools import analyze_pr_diff

    with patch("app.core.config.settings.codebase_root_path", root), patch(
        "app.core.config.settings.codegraph_languages", languages
    ):
        return analyze_pr_diff(diff, **kwargs)


class UnifiedDiffApplierTestCase(unittest.TestCase):
    def test_parse_and_apply_with_offset(self) -> None:
        from app.rag.diff_parser import apply_hunks, parse_unified_diff

        base = "a\nb\nc\nd\ne\n"
        # header says line 1 but the context sits at line 3 (offset 2)
        diff = "--- a/x.rs\n+++ b/x.rs\n@@ -1,2 +1,3 @@\n c\n+inserted\n d\n"
        (patch_,) = parse_unified_diff(diff)
        self.assertEqual((patch_.old_path, patch_.new_path), ("x.rs", "x.rs"))
        post, offset = apply_hunks(base, patch_.hunks)
        self.assertEqual(post, "a\nb\nc\ninserted\nd\ne\n")
        self.assertEqual(offset, 2)

    def test_context_mismatch_raises(self) -> None:
        from app.rag.diff_parser import PatchApplyError, apply_hunks, parse_unified_diff

        diff = "--- a/x.rs\n+++ b/x.rs\n@@ -1,2 +1,2 @@\n one\n-two\n+TWO\n"
        (patch_,) = parse_unified_diff(diff)
        with self.assertRaises(PatchApplyError):
            apply_hunks("one\nsomething else\n", patch_.hunks)

    def test_deleted_line_starting_with_dashes_is_not_a_header(self) -> None:
        from app.rag.diff_parser import apply_hunks, parse_unified_diff

        diff = (
            "diff --git a/q.sql b/q.sql\n--- a/q.sql\n+++ b/q.sql\n"
            "@@ -1,2 +1,1 @@\n--- a sql comment\n keep\n"
        )
        patches = parse_unified_diff(diff)
        self.assertEqual(len(patches), 1)
        post, _ = apply_hunks("-- a sql comment\nkeep\n", patches[0].hunks)
        self.assertEqual(post, "keep\n")

    def test_new_and_deleted_files(self) -> None:
        from app.rag.diff_parser import parse_unified_diff

        diff = (
            "diff --git a/n.rs b/n.rs\nnew file mode 100644\n--- /dev/null\n+++ b/n.rs\n@@ -0,0 +1 @@\n+fn n() {}\n"
            "diff --git a/d.rs b/d.rs\ndeleted file mode 100644\n--- a/d.rs\n+++ /dev/null\n@@ -1 +0,0 @@\n-fn d() {}\n"
        )
        new, deleted = parse_unified_diff(diff)
        self.assertTrue(new.is_new)
        self.assertIsNone(new.old_path)
        self.assertTrue(deleted.is_deleted)
        self.assertIsNone(deleted.new_path)


RUST_LIB = (
    "pub fn compute_fee(amount: i64) -> i64 {\n"
    "    amount / 100\n"
    "}\n"
    "\n"
    "pub fn settle(amount: i64) -> i64 {\n"
    "    compute_fee(amount)\n"
    "}\n"
    "\n"
    "pub fn old_helper() -> i64 {\n"
    "    0\n"
    "}\n"
)
RUST_OTHER = (
    "use crate::lib::compute_fee;\n"
    "\n"
    "pub fn legacy_path(x: i64) -> i64 {\n"
    "    compute_fee(x)\n"
    "}\n"
)
# signature change + new caller + removed fn in lib.rs; a brand-new file
# that calls an existing symbol
RUST_DIFF = (
    "diff --git a/src/lib.rs b/src/lib.rs\n"
    "--- a/src/lib.rs\n"
    "+++ b/src/lib.rs\n"
    "@@ -1,11 +1,11 @@\n"
    "-pub fn compute_fee(amount: i64) -> i64 {\n"
    "-    amount / 100\n"
    "+pub fn compute_fee(amount: i64, rate: i64) -> i64 {\n"
    "+    amount * rate / 100\n"
    " }\n"
    " \n"
    " pub fn settle(amount: i64) -> i64 {\n"
    "-    compute_fee(amount)\n"
    "+    compute_fee(amount, 1)\n"
    " }\n"
    " \n"
    "-pub fn old_helper() -> i64 {\n"
    "-    0\n"
    "+pub fn refund_flow(amount: i64) -> i64 {\n"
    "+    compute_fee(amount, 2)\n"
    " }\n"
    "diff --git a/src/payout.rs b/src/payout.rs\n"
    "new file mode 100644\n"
    "--- /dev/null\n"
    "+++ b/src/payout.rs\n"
    "@@ -0,0 +1,3 @@\n"
    "+pub fn payout_batch(x: i64) -> i64 {\n"
    "+    settle(x)\n"
    "+}\n"
)


class RustOverlayTestCase(unittest.TestCase):
    def setUp(self) -> None:
        semantic_index.reset()
        graph_index.reset()
        index_metadata_store.reset()
        from app.rag.languages import reset_caches

        reset_caches()

    def _run(self, files: dict[str, str], diff: str, *, checkout: dict[str, str] | None = None, **kwargs):
        with TemporaryDirectory() as temp_dir:
            _write(Path(temp_dir), files)
            _index(temp_dir)
            if checkout:
                _write(Path(temp_dir), checkout)
            return _analyze(diff, temp_dir, **kwargs)

    def test_new_caller_signature_change_and_blast_radius(self) -> None:
        out = self._run({"src/lib.rs": RUST_LIB, "src/other.rs": RUST_OTHER}, RUST_DIFF)
        ov = out["overlay"]
        self.assertEqual(ov["status"], "ok", ov)
        modes = {f["path"]: f["mode"] for f in ov["files"]}
        self.assertEqual(modes, {"src/lib.rs": "reconstructed", "src/payout.rs": "new_file"})

        added = {s["symbol_id"] for s in ov["added_symbols"]}
        self.assertEqual(added, {"lib::refund_flow", "payout::payout_batch"})
        self.assertEqual([s["symbol_id"] for s in ov["removed_symbols"]], ["lib::old_helper"])

        (sig,) = ov["signature_changes"]
        self.assertEqual(sig["symbol_id"], "lib::compute_fee")
        self.assertEqual(sig["old_signature"], "pub fn compute_fee(amount: i64) -> i64")
        self.assertEqual(sig["new_signature"], "pub fn compute_fee(amount: i64, rate: i64) -> i64")
        self.assertIn("lib::settle", {b["symbol_id"] for b in ov["body_changes"]})

        new_edges = {(e["source"], e["target"]) for e in ov["new_call_edges"]}
        self.assertIn(("lib::refund_flow", "lib::compute_fee"), new_edges)
        self.assertIn(("payout::payout_batch", "lib::settle"), new_edges)
        self.assertEqual(ov["new_callers_of_existing_symbols"]["lib::settle"], ["payout::payout_batch"])

        blast = {b["symbol_id"]: b for b in ov["blast_radius"]}
        fee = blast["lib::compute_fee"]
        self.assertEqual(fee["change"], "signature_change")
        self.assertEqual(set(fee["callers"]), {"lib::settle", "lib::refund_flow", "other::legacy_path"})
        self.assertEqual(fee["pr_new_callers"], ["lib::refund_flow"])
        # the untouched caller is the one that breaks on the new signature
        self.assertEqual(fee["callers_not_touched_by_pr"], ["other::legacy_path"])
        self.assertIn("warning", fee)
        self.assertEqual(blast["lib::settle"]["callers"], ["payout::payout_batch"])

        # existing fields are still there and unchanged in shape
        for key in ("changed_files", "resolved_symbols", "renamed_symbols", "new_symbols_not_in_index",
                    "deleted_symbols", "pr_breakdown", "summary", "high_risk_symbols", "change_type_breakdown"):
            self.assertIn(key, out)

    def test_context_mismatch_falls_back_to_hunk_only(self) -> None:
        drifted = RUST_LIB.replace("amount / 100", "amount / 1000")  # checkout != PR base
        out = self._run({"src/lib.rs": RUST_LIB, "src/other.rs": RUST_OTHER}, RUST_DIFF,
                        checkout={"src/lib.rs": drifted})
        ov = out["overlay"]
        self.assertEqual(ov["status"], "partial")
        fb = {f["path"]: f["reason"] for f in ov["fallback_files"]}
        self.assertIn("src/lib.rs", fb)
        self.assertIn("context mismatch", fb["src/lib.rs"])
        # the new file still overlays; lib.rs symbols are not invented
        self.assertEqual({s["symbol_id"] for s in ov["added_symbols"]}, {"payout::payout_batch"})
        self.assertEqual(ov["signature_changes"], [])
        self.assertIn("fell back to hunk-only", ov["note"])
        # hunk-only analysis still reports the change
        self.assertIn("compute_fee", {s["short_name"] for s in out["resolved_symbols"]})

    def test_no_checkout_falls_back(self) -> None:
        with TemporaryDirectory() as temp_dir:
            _write(Path(temp_dir), {"src/lib.rs": RUST_LIB})
            _index(temp_dir)
        lib_only = RUST_DIFF.split("diff --git a/src/payout.rs")[0]
        out = _analyze(lib_only, None)
        ov = out["overlay"]
        self.assertEqual(ov["status"], "fallback")
        self.assertIn("CODEBASE_ROOT_PATH", ov["fallback_files"][0]["reason"])

    def test_path_traversal_refused(self) -> None:
        diff = "--- a/../etc/x.rs\n+++ b/../etc/x.rs\n@@ -1 +1 @@\n-fn a() {}\n+fn b() {}\n"
        with TemporaryDirectory() as temp_dir:
            out = _analyze(diff, temp_dir)
        ov = out["overlay"]
        self.assertEqual(ov["status"], "fallback")
        self.assertIn("refused", ov["fallback_files"][0]["reason"])

    def test_file_limit_and_disable(self) -> None:
        with patch("app.core.config.settings.codegraph_pr_overlay_max_files", 1):
            out = self._run({"src/lib.rs": RUST_LIB, "src/other.rs": RUST_OTHER}, RUST_DIFF)
        ov = out["overlay"]
        self.assertEqual(ov["status"], "partial")
        self.assertIn("file limit", ov["fallback_files"][0]["reason"])
        self.assertEqual(_analyze(RUST_DIFF, None, overlay=False)["overlay"], {"enabled": False})

    def test_non_source_files_skipped(self) -> None:
        diff = "--- a/README.md\n+++ b/README.md\n@@ -1 +1 @@\n-x\n+y\n"
        out = _analyze(diff, None)
        self.assertEqual(out["overlay"]["status"], "empty")
        self.assertEqual(out["overlay"]["files"][0]["mode"], "skipped")


PY_FILES = {
    "src/shop/__init__.py": "",
    "src/shop/pricing.py": (
        "def price(item):\n"
        "    return item * 2\n"
        "\n"
        "\n"
        "def checkout(items):\n"
        "    return sum(price(i) for i in items)\n"
    ),
    "src/shop/report.py": (
        "from shop.pricing import price\n"
        "\n"
        "\n"
        "def daily(items):\n"
        "    return [price(i) for i in items]\n"
    ),
}
PY_DIFF = (
    "diff --git a/src/shop/pricing.py b/src/shop/pricing.py\n"
    "--- a/src/shop/pricing.py\n"
    "+++ b/src/shop/pricing.py\n"
    "@@ -1,6 +1,10 @@\n"
    "-def price(item):\n"
    "-    return item * 2\n"
    "+def price(item, currency: str):\n"
    "+    return item * 2 if currency == 'USD' else item\n"
    " \n"
    " \n"
    " def checkout(items):\n"
    "-    return sum(price(i) for i in items)\n"
    "+    return sum(price(i, 'USD') for i in items)\n"
    "+\n"
    "+\n"
    "+def quote(item):\n"
    "+    return price(item, 'EUR')\n"
)


@needs_ts
class PythonOverlayTestCase(unittest.TestCase):
    def setUp(self) -> None:
        semantic_index.reset()
        graph_index.reset()
        index_metadata_store.reset()
        from app.rag.languages import reset_caches

        reset_caches()

    def test_python_new_caller_and_signature_change(self) -> None:
        with TemporaryDirectory() as temp_dir:
            _write(Path(temp_dir), PY_FILES)
            _index(temp_dir, "python")
            out = _analyze(PY_DIFF, temp_dir, languages="python")
        ov = out["overlay"]
        self.assertEqual(ov["status"], "ok", ov)
        self.assertEqual([s["symbol_id"] for s in ov["added_symbols"]], ["shop.pricing::quote"])
        (sig,) = ov["signature_changes"]
        self.assertEqual(sig["symbol_id"], "shop.pricing::price")
        self.assertEqual(sig["old_signature"], "def price(item):")
        self.assertEqual(sig["new_signature"], "def price(item, currency: str):")
        self.assertIn(("shop.pricing::quote", "shop.pricing::price"),
                      {(e["source"], e["target"]) for e in ov["new_call_edges"]})
        blast = {b["symbol_id"]: b for b in ov["blast_radius"]}["shop.pricing::price"]
        self.assertEqual(set(blast["callers"]),
                         {"shop.pricing::checkout", "shop.pricing::quote", "shop.report::daily"})
        self.assertEqual(blast["callers_not_touched_by_pr"], ["shop.report::daily"])


if __name__ == "__main__":
    unittest.main()
