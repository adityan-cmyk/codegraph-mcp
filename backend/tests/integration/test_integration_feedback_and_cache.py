"""Feedback vote dedupe/cap on real Postgres; Redis query cache
set/get/invalidate. CI `integration` job only (see conftest.py guards)."""

import pytest

from _itest import IntegrationTestCase, pg_rows, redis_client
import app.core.query_cache as query_cache
from app.rag.reinforcement import feedback_store

pytestmark = pytest.mark.integration


class FeedbackVoteLimitsTest(IntegrationTestCase):
    def _votes(self, identity: str) -> int:
        return pg_rows("SELECT count(*) AS n FROM search_feedback WHERE identity = %s", (identity,))[0]["n"]

    def _counts(self, symbol_id: str) -> tuple[int, int]:
        rows = pg_rows("SELECT positive_count, negative_count FROM symbol_reinforcement WHERE symbol_id = %s",
                       (symbol_id,))
        return (rows[0]["positive_count"], rows[0]["negative_count"]) if rows else (0, 0)

    def test_duplicate_votes_are_dropped_per_identity_query_and_symbol(self) -> None:
        sym = "billing::create_invoice"
        record = feedback_store.record_feedback

        self.assertEqual(record("invoice creation", sym, 0.7, 1, identity="itest-a"), "recorded")
        # same identity, same (normalized) query, same symbol -> duplicate, even with a flipped vote
        self.assertEqual(record("  Invoice   CREATION ", sym, 0.7, 1, identity="itest-a"), "duplicate")
        self.assertEqual(record("invoice creation", sym, 0.7, -1, identity="itest-a"), "duplicate")
        # a different symbol or query is a new vote; another identity is independent
        self.assertEqual(record("invoice creation", "billing::save_invoice", 0.6, 1, identity="itest-a"), "recorded")
        self.assertEqual(record("create invoice", sym, 0.7, 1, identity="itest-a"), "recorded")
        self.assertEqual(record("invoice creation", sym, 0.7, -1, identity="itest-b"), "recorded")
        # internal signals (identity None) are never deduped
        self.assertEqual(record("invoice creation", sym, 0.7, 1), "recorded")
        self.assertEqual(record("invoice creation", sym, 0.7, 1), "recorded")
        # pseudo symbols never collect votes
        self.assertEqual(record("invoice creation", "billing::file_summary", 0.7, 1, identity="itest-c"), "rejected")

        self.assertEqual(self._votes("itest-a"), 3)
        self.assertEqual(self._votes("itest-b"), 1)
        self.assertEqual(self._votes("itest-c"), 0)
        # positives on sym: itest-a (2) + internal (2) = 4; negatives: itest-b (1)
        self.assertEqual(self._counts(sym), (4, 1))
        weights = feedback_store.get_boost_weights()
        self.assertAlmostEqual(weights[sym], feedback_store.compute_boost_weight(4, 1), places=6)

    def test_daily_cap_per_identity(self) -> None:
        self.mp.setattr(feedback_store, "VOTE_DAILY_CAP", 3)
        record = feedback_store.record_feedback
        results = [record(f"query {i}", f"billing::sym_{i}", 0.5, 1, identity="itest-cap") for i in range(5)]

        self.assertEqual(results, ["recorded", "recorded", "recorded", "rate_limited", "rate_limited"])
        self.assertEqual(self._votes("itest-cap"), 3)
        self.assertEqual(self._counts("billing::sym_3"), (0, 0), "a capped vote must not move a weight")
        # the cap is per identity
        self.assertEqual(record("query 9", "billing::sym_9", 0.5, 1, identity="itest-other"), "recorded")


class RedisQueryCacheTest(IntegrationTestCase):
    def test_set_get_invalidate(self) -> None:
        self.assertIsNotNone(query_cache._get_client(), "the cache must be live, not degraded to a no-op")
        self.mp.setattr(query_cache, "_current_gen", lambda: 7)
        args = {"symbol_id": "billing::create_invoice", "depth": 2}
        payload = {"symbol_id": "billing::create_invoice", "downstream": ["billing::save_invoice"] * 50}

        self.assertIsNone(query_cache.cache_get("get_blast_radius", args))
        query_cache.cache_set("get_blast_radius", args, payload, ttl=120, tags=["graph"])
        query_cache.cache_set("search_symbols", {"q": "invoice"}, {"hits": [1]}, ttl=120, tags=["search"])

        self.assertEqual(query_cache.cache_get("get_blast_radius", args), payload)
        key = query_cache._entry_key("get_blast_radius", args)
        raw = redis_client().get(key)
        # compressed (Z1:), or sealed when ENCRYPTION_KEYS is set (enc:) — never plain JSON
        self.assertTrue(raw.startswith((b"Z1:", b"enc:")), raw[:16])
        self.assertTrue(0 < redis_client().ttl(key) <= 120)

        # entries are keyed by graph gen: a new gen misses without a flush
        self.mp.setattr(query_cache, "_current_gen", lambda: 8)
        self.assertIsNone(query_cache.cache_get("get_blast_radius", args))
        # tag invalidation spans every gen and only the given tag
        removed = query_cache.invalidate_tags("graph")
        self.assertEqual(removed, 1)
        self.mp.setattr(query_cache, "_current_gen", lambda: 7)
        self.assertIsNone(query_cache.cache_get("get_blast_radius", args))
        self.assertEqual(query_cache.cache_get("search_symbols", {"q": "invoice"}), {"hits": [1]})
        self.assertEqual(redis_client().keys("cg:tag:*:graph"), [])

    def test_ttl_is_capped(self) -> None:
        self.mp.setattr(query_cache, "_current_gen", lambda: 1)
        query_cache.cache_set("find_hotspots", {"limit": 5}, {"rows": []}, ttl=10 ** 7, tags=["graph"])
        key = query_cache._entry_key("find_hotspots", {"limit": 5})
        self.assertTrue(0 < redis_client().ttl(key) <= query_cache.MAX_TTL)
        self.assertTrue(0 < redis_client().ttl("cg:tag:1:graph") <= query_cache.MAX_TTL)
        self.assertEqual(query_cache.flush_all(), 2)
        self.assertEqual(redis_client().keys("cg:*"), [])
