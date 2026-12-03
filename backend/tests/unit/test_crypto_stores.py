"""Stores wired to encryption at rest: query cache payloads, Redis usage
counters, feedback dedupe through the query blind index, registry helpers."""

import unittest
from unittest.mock import patch

from tests.unit.test_crypto_core import make_keyring


class _KeyringCase(unittest.TestCase):
    def setUp(self):
        from app.security import crypto

        self.keyring = make_keyring()
        crypto.set_keyring(self.keyring)

    def tearDown(self):
        from app.security import crypto

        crypto.set_keyring(None)


class FakeRedis:
    def __init__(self):
        self.store: dict = {}
        self.hashes: dict = {}

    def ping(self):
        return True

    def set(self, k, v, ex=None):
        self.store[k] = v

    def get(self, k):
        return self.store.get(k)

    def hincrby(self, key, field, amount=1):
        h = self.hashes.setdefault(key, {})
        h[field] = int(h.get(field, 0)) + amount

    def hset(self, key, field, value):
        self.hashes.setdefault(key, {})[field] = value

    def hgetall(self, key):
        return dict(self.hashes.get(key, {}))

    def expire(self, *a):
        pass

    def sadd(self, *a):
        pass

    def ttl(self, k):
        return -2


class QueryCacheEncryptionTestCase(_KeyringCase):
    def test_payload_encrypted_and_roundtrips(self):
        from app.core import query_cache as qc

        fake = FakeRedis()
        qc._CLIENT = fake
        try:
            payload = {"callers": ["crates::billing::secret_fn"] * 50}
            qc.cache_set("blast_radius", {"symbol_id": "x"}, payload)
            raw = list(fake.store.values())[0]
            self.assertTrue(raw.startswith(b"enc:v1:k1:"))
            self.assertNotIn(b"secret_fn", raw)
            self.assertEqual(qc.cache_get("blast_radius", {"symbol_id": "x"}), payload)
        finally:
            qc._CLIENT = None

    def test_undecryptable_entry_is_not_served(self):
        from app.core import query_cache as qc
        from app.security import crypto
        from app.security.crypto import Keyring

        fake = FakeRedis()
        qc._CLIENT = fake
        try:
            qc.cache_set("t", {"a": 1}, {"r": 1})
            crypto.set_keyring(Keyring(keys={"k9": b"\x09" * 32}, active_key_id="k9"))
            self.assertIsNone(qc.cache_get("t", {"a": 1}))
        finally:
            qc._CLIENT = None


class RedisUsageFieldsTestCase(_KeyringCase):
    def test_counts_survive_encryption(self):
        from app.security.redis_fields import hincr_label, read_counts

        r = FakeRedis()
        for _ in range(3):
            hincr_label(r, "mcp:queries:text:20261203", "semantic_search: refund ledger")
        hincr_label(r, "mcp:queries:text:20261203", "get_blast_radius: crates::x")
        fields = list(r.hashes["mcp:queries:text:20261203"])
        self.assertTrue(all(f.startswith("bi:v1:") for f in fields))
        self.assertNotIn("refund", repr(r.hashes))
        self.assertEqual(
            read_counts(r, "mcp:queries:text:20261203"),
            {"semantic_search: refund ledger": 3, "get_blast_radius: crates::x": 1},
        )

    def test_reads_legacy_plaintext_fields(self):
        from app.security.redis_fields import read_counts

        r = FakeRedis()
        r.hashes["k"] = {"search_symbols: Foo": "2"}
        self.assertEqual(read_counts(r, "k"), {"search_symbols: Foo": 2})


class FakeFeedbackDB:
    """Just enough of psycopg for feedback_store.record_feedback."""

    def __init__(self):
        self.search_feedback: list[dict] = []
        self.statements: list[str] = []

    def __call__(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def cursor(self):
        return self

    def commit(self):
        pass

    def execute(self, sql, params=()):
        self.statements.append(sql)
        self._result = None
        if "query_bidx = ANY" in sql and "FROM search_feedback" in sql:
            identity, symbol, tokens, _hours = params
            n = sum(1 for r in self.search_feedback
                    if r["identity"] == identity and r["symbol_id"] == symbol and r["query_bidx"] in tokens)
            self._result = {"n": n}
        elif "FROM search_feedback" in sql and "COUNT" in sql:
            self._result = {"n": sum(1 for r in self.search_feedback if r["identity"] == params[0])}
        elif "INSERT INTO search_feedback" in sql:
            keys = ("query_text", "query_bidx", "symbol_id", "original_score", "feedback", "reason", "identity")
            self.search_feedback.append(dict(zip(keys, params, strict=True)))

    def fetchone(self):
        return self._result


class FeedbackBlindIndexTestCase(_KeyringCase):
    def test_dedupe_through_blind_index(self):
        from app.rag.reinforcement import feedback_store

        db = FakeFeedbackDB()
        with patch.object(feedback_store, "_connect", db), \
             patch.object(feedback_store, "_ensure_schema", lambda: None):
            first = feedback_store.record_feedback("Payment Validation", "crates::pay::Validator", 0.5, 1,
                                                   reason="exactly what I needed", identity="key:7")
            # same query modulo case/whitespace -> same blind token -> duplicate
            dup = feedback_store.record_feedback("  payment   VALIDATION ", "crates::pay::Validator", 0.5, 1,
                                                 identity="key:7")
            other = feedback_store.record_feedback("payment refunds", "crates::pay::Validator", 0.5, 1,
                                                   identity="key:7")
        self.assertEqual((first, dup, other), ("recorded", "duplicate", "recorded"))
        row = db.search_feedback[0]
        self.assertTrue(row["query_text"].startswith("enc:v1:k1:"))
        self.assertTrue(row["reason"].startswith("enc:v1:k1:"))
        self.assertEqual(row["query_bidx"], self.keyring.blind_index("payment validation", "reinforcement.query"))
        self.assertEqual(self.keyring.decrypt(row["query_text"], "search_feedback.query_text"), "Payment Validation")
        self.assertFalse(any("LIKE" in s or "regexp_replace" in s for s in db.statements),
                         "no SQL text matching on encrypted query_text")

    def test_dedupe_matches_rows_under_previous_blind_key(self):
        from app.rag.reinforcement import feedback_store
        from app.security import crypto

        db = FakeFeedbackDB()
        with patch.object(feedback_store, "_connect", db), \
             patch.object(feedback_store, "_ensure_schema", lambda: None):
            feedback_store.record_feedback("q", "crates::a::B", 0.5, 1, identity="ip:1")
            crypto.set_keyring(make_keyring(blind_active="b2"))  # blind key rotated, rows not re-indexed yet
            self.assertEqual(feedback_store.record_feedback("q", "crates::a::B", 0.5, 1, identity="ip:1"), "duplicate")

    def test_normalizers_agree(self):
        from app.rag.reinforcement.feedback_store import normalize_query
        from app.security.registry import normalize_query as registry_normalize

        for q in ("  A  b\tC ", "x" * 300, ""):
            self.assertEqual(normalize_query(q), registry_normalize(q))


class RegistryHelpersTestCase(_KeyringCase):
    def test_encrypt_value_and_decrypt_row(self):
        import json

        from app.security.registry import decrypt_row, encrypt_value

        stored = {
            "id": 1,
            "status": "accepted",
            "pr_context": encrypt_value("ai_feedback", "pr_context", "PR #12"),
            "tools_called": json.loads(encrypt_value("ai_feedback", "tools_called", [{"tool": "x"}])),
        }
        row = decrypt_row("ai_feedback", stored)
        self.assertEqual(row, {"id": 1, "status": "accepted", "pr_context": "PR #12", "tools_called": [{"tool": "x"}]})

    def test_every_blind_index_column_is_registered(self):
        from app.security.registry import BLIND_INDEXES, ENCRYPTED_COLUMNS

        declared = {(s.table, s.blind_index_column) for s in ENCRYPTED_COLUMNS if s.blind_index_column}
        self.assertEqual(declared, {(i.table, i.column) for i in BLIND_INDEXES})


if __name__ == "__main__":
    unittest.main()
