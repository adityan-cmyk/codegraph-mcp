"""Key rotation (app/security/rotate.py) against an in-memory row store."""

import unittest
from collections import Counter

from tests.unit.test_crypto_core import make_keyring


class FakeRowStore:
    """tables: {table: {pk_value: row_dict}} — the RowStore protocol."""

    def __init__(self, tables):
        self.tables = tables
        self.updates: list[tuple[str, str, object]] = []

    def has_columns(self, table, columns):
        rows = self.tables.get(table)
        return bool(rows) and all(all(c in r for c in columns) for r in rows.values())

    def fetch(self, table, pk, columns, after, limit):
        keys = sorted(k for k in self.tables[table] if after is None or k > after)[:limit]
        return [{c: self.tables[table][k][c] for c in dict.fromkeys([pk, *columns])} for k in keys]

    def update(self, table, pk, column, kind, updates):
        for key, value in updates:
            self.tables[table][key][column] = value
            self.updates.append((table, column, key))


class RotationTestCase(unittest.TestCase):
    def setUp(self):
        old = make_keyring(active="k1", blind_active="b1")
        self.old_token = old.encrypt("old row", "feedback_issues.summary")
        self.new = make_keyring(active="k2", blind_active="b2")
        self.current_token = self.new.encrypt("current row", "feedback_issues.summary")
        self.store = FakeRowStore({
            "feedback_issues": {
                1: {"id": 1, "summary": self.old_token},
                2: {"id": 2, "summary": self.current_token},
                3: {"id": 3, "summary": "legacy plaintext"},
                4: {"id": 4, "summary": None},
            },
            "query_patterns": {
                1: {"id": 1, "query_text": old.encrypt("Payment  Flow", "query_patterns.query_text"),
                    "query_bidx": old.blind_index("payment flow", "reinforcement.query")},
            },
        })

    def test_rewrites_only_rows_not_under_active_key(self):
        from app.security.registry import encrypted_column
        from app.security.rotate import rotate_column

        spec = encrypted_column("feedback_issues", "summary")
        stats = rotate_column(self.store, self.new, spec, batch=2)
        self.assertEqual(stats.scanned, 4)
        self.assertEqual(stats.rewritten, 2, "old-key row + plaintext row")
        self.assertEqual(sorted(k for _, _, k in self.store.updates), [1, 3])
        rows = self.store.tables["feedback_issues"]
        self.assertEqual(rows[2]["summary"], self.current_token, "active-key row untouched")
        self.assertEqual(self.new.decrypt(rows[1]["summary"], spec.context), "old row")
        self.assertTrue(rows[3]["summary"].startswith("enc:v1:k2:"))
        self.assertIsNone(rows[4]["summary"])
        # idempotent: a second pass changes nothing
        again = rotate_column(self.store, self.new, spec, batch=2)
        self.assertEqual(again.rewritten, 0)

    def test_dry_run_writes_nothing(self):
        from app.security.registry import encrypted_column
        from app.security.rotate import rotate_column

        stats = rotate_column(self.store, self.new, encrypted_column("feedback_issues", "summary"), dry_run=True)
        self.assertEqual(stats.rewritten, 2)
        self.assertEqual(self.store.updates, [])

    def test_undecryptable_row_counted_not_rewritten(self):
        from app.security.crypto import Keyring
        from app.security.registry import encrypted_column
        from app.security.rotate import rotate_column

        only_k2 = Keyring(keys={"k2": b"\x02" * 32}, active_key_id="k2")
        stats = rotate_column(self.store, only_k2, encrypted_column("feedback_issues", "summary"))
        self.assertEqual(stats.failed, 1)
        self.assertEqual(self.store.tables["feedback_issues"][1]["summary"], self.old_token)

    def test_blind_index_recomputed_under_active_key(self):
        from app.security.registry import BLIND_INDEXES
        from app.security.rotate import reindex_blind

        index = next(i for i in BLIND_INDEXES if i.table == "query_patterns")
        stats = reindex_blind(self.store, self.new, index)
        self.assertEqual(stats.rewritten, 1)
        token = self.store.tables["query_patterns"][1]["query_bidx"]
        self.assertEqual(token, self.new.blind_index("payment flow", "reinforcement.query"))

    def test_report_counts_by_key(self):
        from app.security.rotate import report

        counts = report(self.store)
        self.assertEqual(counts["feedback_issues.summary"],
                         Counter({"k1": 1, "k2": 1, "<plaintext>": 1, "<null>": 1}))
        self.assertEqual(counts["query_patterns.query_bidx (blind)"], Counter({"b1": 1}))

    def test_run_rotation_sets_gauge(self):
        from app.security import crypto
        from app.security.metrics import ENCRYPTED_VALUES_BY_KEY
        from app.security.rotate import run_rotation

        crypto.set_keyring(self.new)
        try:
            out = run_rotation(store=self.store)
        finally:
            crypto.set_keyring(None)
        self.assertEqual(out["failed"], 0)
        self.assertEqual(out["report"]["feedback_issues.summary"], {"k2": 3, "<null>": 1})
        self.assertEqual(
            ENCRYPTED_VALUES_BY_KEY.labels(table_column="feedback_issues.summary", key_id="k2")._value.get(), 3
        )

    def test_rotate_keys_is_a_job_kind(self):
        from app.core.repositories.index_control_repository import JOB_KINDS

        self.assertIn("rotate_keys", JOB_KINDS)


if __name__ == "__main__":
    unittest.main()
