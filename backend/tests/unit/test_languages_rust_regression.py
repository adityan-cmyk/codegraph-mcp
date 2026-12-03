"""Rust regression: the multi-language refactor must leave default (rust-only)
indexing byte-for-byte identical — same chunks, symbol ids, and edges.

GOLDEN_DIGEST was computed from the pre-refactor indexing pipeline (direct
extract_rust_chunks + regex edge builder) on RUST_FIXTURE below. If this test
fails, Rust output changed: that is a behavior change for every existing
deployment, not a test to update casually.
"""

import hashlib
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from app.core.index_store import index_metadata_store
from app.rag.retrieval.graph import graph_index
from app.rag.retrieval.semantic import semantic_index

RUST_FIXTURE: dict[str, str] = {
    "crates/billing/src/lib.rs": (
        "pub mod settle;\n"
        "pub mod models;\n"
        "pub use settle::process_payment;\n"
    ),
    "crates/billing/src/models.rs": (
        "use serde::{Deserialize, Serialize};\n"
        "\n"
        "/// A ledger entry recorded per settlement.\n"
        "#[derive(Debug, Clone, Serialize, Deserialize)]\n"
        "pub struct LedgerEntry {\n"
        "    pub id: i64,\n"
        "    pub external_ref_id: String,\n"
        "    pub amount: i64,\n"
        "}\n"
        "\n"
        "pub enum PaymentStatus {\n"
        "    Pending,\n"
        "    Settled { at: i64 },\n"
        "    Failed(String),\n"
        "}\n"
        "\n"
        "pub trait Settler {\n"
        "    fn settle(&self, entry: &LedgerEntry) -> PaymentStatus;\n"
        "}\n"
    ),
    "crates/billing/src/settle.rs": (
        "use crate::models::{LedgerEntry, PaymentStatus, Settler};\n"
        "use crate::db::queries as ledger_queries;\n"
        "\n"
        "const MAX_RETRIES: u32 = 3;\n"
        "\n"
        "pub struct DefaultSettler {\n"
        "    retries: u32,\n"
        "    name: String,\n"
        "}\n"
        "\n"
        "impl Settler for DefaultSettler {\n"
        "    fn settle(&self, entry: &LedgerEntry) -> PaymentStatus {\n"
        "        let saved = ledger_queries::save_entry(entry);\n"
        "        match saved {\n"
        "            Ok(_) => PaymentStatus::Settled { at: 1 },\n"
        "            Err(e) => PaymentStatus::Failed(e.to_string()),\n"
        "        }\n"
        "    }\n"
        "}\n"
        "\n"
        "/// Entry point for settlement.\n"
        "pub async fn process_payment(entry: LedgerEntry) -> Result<PaymentStatus, String> {\n"
        "    let settler = DefaultSettler { retries: MAX_RETRIES, name: String::new() };\n"
        "    let status = settler.settle(&entry);\n"
        "    audit_payment(&entry);\n"
        "    Ok(status)\n"
        "}\n"
        "\n"
        "fn audit_payment(entry: &LedgerEntry) {\n"
        "    // TODO: send to audit sink\n"
        "    let _ = ledger_queries::save_entry(entry);\n"
        "}\n"
        "\n"
        "#[cfg(test)]\n"
        "mod tests {\n"
        "    use super::*;\n"
        "\n"
        "    #[tokio::test]\n"
        "    async fn test_process_payment_settles() {\n"
        "        let e = LedgerEntry { id: 1, external_ref_id: String::new(), amount: 5 };\n"
        "        let r = process_payment(e).await;\n"
        "        assert!(r.is_ok());\n"
        "    }\n"
        "}\n"
    ),
    "crates/billing/src/db/queries.rs": (
        "use crate::models::LedgerEntry;\n"
        "\n"
        "pub fn save_entry(entry: &LedgerEntry) -> Result<i64, String> {\n"
        "    validate_entry(entry)?;\n"
        "    Ok(entry.id)\n"
        "}\n"
        "\n"
        "pub(crate) fn validate_entry(entry: &LedgerEntry) -> Result<(), String> {\n"
        "    if entry.amount < 0 {\n"
        "        return Err(\"negative\".to_string());\n"
        "    }\n"
        "    Ok(())\n"
        "}\n"
    ),
    "crates/billing/tests/settle_tests.rs": (
        "use billing::settle::process_payment;\n"
        "\n"
        "fn helper_entry() -> i64 {\n"
        "    42\n"
        "}\n"
        "\n"
        "#[test]\n"
        "fn settles_entry() {\n"
        "    let _x = helper_entry();\n"
        "    let _ = process_payment;\n"
        "}\n"
    ),
    # a TS file in a Rust repo must be ignored under the default (rust) setting
    "web/src/App.tsx": "export function App() { return <div/>; }\n",
    "db/schemas/ledger.sql": (
        "CREATE TABLE ledger_entry (\n"
        "    id BIGINT PRIMARY KEY,\n"
        "    external_ref_id VARCHAR(64) NOT NULL,\n"
        "    amount BIGINT NOT NULL\n"
        ");\n"
    ),
}

GOLDEN_DIGEST = "6190b1b821ad6ce7619280b8b29e68d45910a0318cdd87f7e95bddd48849f43d"


def write_fixture(root: Path, files: dict[str, str]) -> None:
    for rel, text in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")


def snapshot_digest(snapshot) -> str:
    payload = {
        "files_indexed": snapshot.files_indexed,
        "chunks": [c.model_dump() for c in snapshot.chunks],
        "edges": [e.model_dump() for e in snapshot.graph_edges],
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()


def index_rust_fixture() -> str:
    from app.rag.indexing_service import index_rust_repository

    with TemporaryDirectory() as temp_dir:
        write_fixture(Path(temp_dir), RUST_FIXTURE)
        with patch("app.rag.indexing_service.settings.indexing_allowed_roots", [temp_dir]), patch(
            "app.rag.indexing_service.settings.codebase_root_path", temp_dir
        ):
            index_rust_repository(temp_dir)
    snapshot = index_metadata_store.load_snapshot()
    return snapshot_digest(snapshot)


class RustDefaultUnchangedTest(unittest.TestCase):
    def setUp(self) -> None:
        semantic_index.reset()
        graph_index.reset()
        index_metadata_store.reset()

    def test_default_rust_index_is_byte_identical(self) -> None:
        self.assertEqual(index_rust_fixture(), GOLDEN_DIGEST)
